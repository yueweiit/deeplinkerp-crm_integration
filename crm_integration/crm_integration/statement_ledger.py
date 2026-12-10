"""Read a customer's ERPNext vouchers at their accounting date and in their document currency."""

from collections import defaultdict
from datetime import date
from decimal import Decimal
from functools import lru_cache
from itertools import groupby

import frappe
from frappe import _
from frappe.permissions import (
	get_allowed_docs_for_doctype,
	get_user_permissions,
	has_controller_permissions,
	has_user_permission,
)
from frappe.utils import cint, flt, getdate, today

from crm_integration.crm_integration.doctype.customer_account_statement.customer_account_statement import (
	AMOUNTS,
)
from crm_integration.crm_integration.finance_release import readable_fields
from crm_integration.crm_integration.statement_access import DOCTYPE, require_context

SI, DN, SO = "Sales Invoice", "Delivery Note", "Sales Order"
PE, JE, PLE = "Payment Entry", "Journal Entry", "Payment Ledger Entry"
ZERO = Decimal(0)
BALANCE_AMOUNTS = ("actual_due", *AMOUNTS)


def _number(value):
	return Decimal(str(value or 0))


def _denied():
	frappe.throw(
		_("You need access to all source records and amounts for this customer statement."),
		frappe.PermissionError,
	)


class StatementSourceMismatch(frappe.ValidationError):
	pass


def _incomplete():
	frappe.throw(
		_("The source records for this statement do not reconcile. Ask Accounts to review them."),
		StatementSourceMismatch,
	)


def _require_fields(doctype, fields, parenttype=None):
	if not set(fields).issubset(readable_fields(doctype, parenttype)):
		_denied()


def _read_parents(doctype, filters, fields):
	"""Only the fixed transaction facts in this statement may cross native role boundaries.

	A Sales User can read their customer's issued statement without being able
	to open Accounts' voucher. Respect explicit native record restrictions and
	never sum a partially visible result. No raw document is returned by the API.
	"""
	native_read = frappe.has_permission(doctype, "read")
	if native_read:
		_require_fields(doctype, fields)
	elif (
		doctype not in (SI, DN, SO, PE, JE, PLE)
		or not filters.get("company")
		or not (filters.get("customer") or filters.get("party") or filters.get("name"))
	):
		_denied()
	select = frappe.get_list if native_read else frappe.get_all
	rows = select(doctype, filters=filters, fields=fields, limit_page_length=0, order_by="name asc")
	if native_read and len(rows) != frappe.db.count(doctype, filters):
		_denied()

	# Native lists do not evaluate controller rules or link permissions on every
	# child line. Check them before projecting a customer's financial facts.
	user = frappe.session.user
	restrictions = get_user_permissions(user)
	hooks = frappe.get_hooks("has_permission", {})
	if (
		hooks.get(doctype)
		or hooks.get("*")
		or any(get_allowed_docs_for_doctype(perms, doctype) for perms in restrictions.values())
	):
		for row in rows:
			doc = frappe.get_doc(doctype, row.name)
			if not has_user_permission(doc, user, ptype="read") or not has_controller_permissions(
				doc, "read", user
			):
				_denied()
	return rows


def _children(parenttype, parents, field, childtype, fields, **filters):
	if not parents:
		return []
	if frappe.has_permission(parenttype, "read"):
		_require_fields(parenttype, [field])
		_require_fields(childtype, fields, parenttype)
	# The parent names have already passed _read_parents, including per-document permissions.
	return frappe.get_all(
		childtype,
		fields=fields,
		filters=dict(filters, parenttype=parenttype, parentfield=field, parent=["in", sorted(parents)]),
		limit_page_length=0,
		order_by="parent, idx",
	)


def _period(from_date, to_date):
	if not all(isinstance(value, (str, date)) and value for value in (from_date, to_date)):
		frappe.throw(_("Choose a statement start date and end date."))
	start, end = getdate(from_date), getdate(to_date)
	if start > end:
		frappe.throw(_("The statement start date must be on or before the end date."))
	return start, end


def _require_customer(company, customer):
	if not isinstance(customer, str) or not customer.strip():
		frappe.throw(_("Select a customer and a currency."))
	require_context(company, customer)
	if not frappe.db.exists("Customer", customer) or not frappe.db.exists("Company", company):
		_incomplete()


def _currency(value):
	if not isinstance(value, str) or not frappe.db.exists("Currency", value):
		frappe.throw(_("Choose a valid statement currency."))
	return value


def _face(invoice):
	value = (
		invoice.rounded_total
		if invoice.rounding_adjustment and invoice.rounded_total
		else invoice.grand_total
	)
	return _number(value)


def _invoice_amount(entry, invoice, base_currency):
	value = _number(entry.amount_in_account_currency)
	if entry.account_currency == invoice.currency:
		return value
	if invoice.currency == base_currency:
		return _number(entry.amount)
	if entry.account_currency != base_currency or _number(invoice.conversion_rate) <= 0:
		_incomplete()
	return value / _number(invoice.conversion_rate)


def _invoice_target(target, sources):
	if target[0] == SI:
		inv = sources[target]
		if inv.is_return and inv.return_against and not inv.update_outstanding_for_self:
			return (SI, inv.return_against)
	return target


def _installments(source, face, balance, schedule, paid_terms):
	"""Use the contractual schedule and *dated* PLE payments, not current schedule.paid_amount."""
	if face <= 0 or balance <= 0 or not schedule or balance > face:
		return [(source.due_date, face, balance)]
	terms = [[term.due_date, _number(term.payment_amount), ZERO, term.payment_term] for term in schedule]
	terms.sort(key=lambda term: (getdate(term[0]), term[3] or ""))
	# The last installment absorbs native invoice/currency rounding.
	terms[-1][1] += face - sum(term[1] for term in terms)
	remaining = face - balance
	explicit = dict(paid_terms)
	for term in terms:
		allocated = min(max(explicit.get(term[3], ZERO), ZERO), max(term[1], ZERO), remaining)
		term[2] += allocated
		explicit[term[3]] = explicit.get(term[3], ZERO) - allocated
		remaining -= allocated
	for term in terms:
		allocated = min(max(term[1] - term[2], ZERO), remaining)
		term[2] += allocated
		remaining -= allocated
	return [(due, amount, amount - paid) for due, amount, paid, _label in terms if amount != paid]


def _bucket():
	return {"receivables": [], "advances": [], "transactions": [], "overdue": ZERO}


def _receipt_refunds(payment_refs, sources, cutoff):
	"""Attribute refunds only through an explicit original receipt or a uniquely funded native target."""
	paid, refunds, by_receipt = (
		defaultdict(lambda: defaultdict(Decimal)),
		defaultdict(Decimal),
		defaultdict(Decimal),
	)
	for ref in payment_refs:
		doc = sources.get((PE, ref.parent))
		if (
			not doc
			or getdate(doc.posting_date) > cutoff
			or (ref.reconcile_effect_on and getdate(ref.reconcile_effect_on) > cutoff)
		):
			continue
		target = (ref.reference_doctype, ref.reference_name)
		if target[0] == SO and target in sources and getdate(sources[target].transaction_date) > cutoff:
			continue
		if target[0] == SI and target in sources:
			invoice = sources[target]
			if getdate(invoice.posting_date) > cutoff:
				continue
			if invoice.is_return and invoice.return_against:
				target = (SI, invoice.return_against)
		amount = _number(ref.allocated_amount)
		if doc.payment_type == "Receive" and amount > 0:
			currency = doc.get("paid_from_account_currency")
			paid[target, currency][ref.parent] += amount
			if ref.advance_voucher_type == SO and ref.advance_voucher_no and target[0] != SO:
				paid[(SO, ref.advance_voucher_no), currency][ref.parent] += amount
		elif doc.payment_type == "Pay":
			currency = doc.get("paid_to_account_currency")
			if target[0] == PE:
				by_receipt[target[1], currency] += abs(amount)
			else:
				refunds[target, currency] += abs(amount)
	for key, value in refunds.items():
		receipts = paid[key]
		if len(receipts) == 1:
			name, original = next(iter(receipts.items()))
			by_receipt[name, key[1]] += min(value, original)
	return by_receipt


def _mark_refunds(row, refunded, precision):
	refunded = flt(min(max(ZERO, _number(row["amount"]) - _number(row["available"])), refunded), precision)
	if refunded:
		row["refunded"] = refunded
		row["allocated"] = flt(max(0, row["amount"] - row["available"] - refunded), precision)
		row["status"] = "Refunded" if refunded == row["amount"] else "Partially Refunded"


def _financial_rows(
	entries,
	sources,
	base_currency,
	cutoff,
	*,
	payment_refs=(),
	advance_uses=(),
	journal_lines=(),
	schedules=(),
	invoice_orders=None,
	order_funding=None,
	precision_for=lambda _currency: 2,
):
	"""Mirror PLE against-voucher semantics while preserving invoice currency and separately reserved advances."""
	balances, own, gross, movement = (defaultdict(Decimal) for _ in range(4))
	paid_on_invoice = defaultdict(Decimal)
	due_dates = {}
	for entry in entries:
		if not entry.account_currency or entry.amount_in_account_currency is None:
			_incomplete()
		origin = (entry.voucher_type, entry.voucher_no)
		against = (entry.against_voucher_type, entry.against_voucher_no)
		# A payment may have been reconciled retrospectively against an invoice
		# that did not yet exist on the cutoff. ERPNext then treats it as open on the payment.
		if against[0] == SO or getdate(sources[against].posting_date) > cutoff:
			against = origin
		target = _invoice_target(against, sources)
		invoice = sources[target] if target[0] == SI else None
		currency = invoice.currency if invoice else entry.account_currency
		value = (
			_invoice_amount(entry, invoice, base_currency)
			if invoice
			else _number(entry.amount_in_account_currency)
		)
		balances[target, currency] += value
		gross[origin, entry.account_currency] += _number(entry.amount_in_account_currency)
		if origin == target:
			own[target, currency] += value
		if entry.due_date and origin == target:
			due_dates[target] = entry.due_date
		if origin[0] == PE and target[0] == SI:
			paid_on_invoice[origin[1], target[1]] -= _number(entry.amount_in_account_currency)
		# An invoice can book both the sale and a POS settlement. Keep both dated entries.
		kind = origin[0]
		if origin[0] == SI:
			kind = (
				("Credit Note" if sources[origin].is_return else "Receipt / adjustment")
				if value < 0
				else ("Refund / adjustment" if sources[origin].is_return else "Sales Invoice")
			)
		elif origin[0] == PE:
			kind = "Receipt" if sources[origin].payment_type == "Receive" else "Refund"
		movement[currency, getdate(entry.posting_date), origin, kind] += value

	reserved, journal_advances, open_journal_advances = (defaultdict(Decimal) for _ in range(3))
	paid_terms = defaultdict(lambda: defaultdict(Decimal))
	order_reserved, native_deferred, later_uses = (defaultdict(Decimal) for _ in range(3))
	for use in advance_uses:
		if getdate(use.posting_date) > cutoff:
			later_uses[use.payment_entry, use.sales_order] += _number(use.amount)
	for ref in payment_refs:
		amount = _number(ref.allocated_amount)
		invoice_name = ref.reference_name
		if (
			ref.reference_doctype == SO
			and ref.reconcile_effect_on
			and getdate(ref.reconcile_effect_on) > cutoff
		):
			native_deferred[ref.parent, ref.reference_name] += amount
			continue
		future = ref.reference_doctype == SI and (
			getdate(sources[SI, invoice_name].posting_date) > cutoff
			or (ref.reconcile_effect_on and getdate(ref.reconcile_effect_on) > cutoff)
		)
		order_name = (
			ref.reference_name
			if ref.reference_doctype == SO
			else ref.advance_voucher_no
			if future and ref.advance_voucher_type == SO
			else None
		)
		if order_name and getdate(sources[SO, order_name].transaction_date) <= cutoff:
			order_reserved[ref.parent, order_name] += amount
		if ref.reference_doctype == SI and ref.payment_term and not future:
			invoice = sources[SI, invoice_name]
			applied = min(max(paid_on_invoice[ref.parent, invoice_name], ZERO), max(amount, ZERO))
			paid_on_invoice[ref.parent, invoice_name] -= applied
			if applied:
				if invoice.party_account_currency != invoice.currency:
					if (
						invoice.party_account_currency != base_currency
						or _number(invoice.conversion_rate) <= 0
					):
						_incomplete()
					applied /= _number(invoice.conversion_rate)
				paid_terms[invoice_name][ref.payment_term] += applied
	# ERPNext merges repeated general-advance allocations into one SO reference. A native
	# undated reference includes later actions; leave unaudited native allocations in place.
	for (payment_name, order_name), held in order_reserved.items():
		key = (payment_name, order_name)
		later = max(ZERO, later_uses[key] - native_deferred[key])
		effective = held - min(max(ZERO, held), later)
		reserved[PE, payment_name] += effective
		if order_funding is not None:
			doc = sources[PE, payment_name]
			currency = (
				doc.paid_from_account_currency
				if doc.payment_type == "Receive"
				else doc.paid_to_account_currency
			)
			order_funding.add(
				order_name,
				currency,
				(PE, payment_name),
				effective if doc.payment_type == "Receive" else -abs(effective),
			)
	for row in journal_lines:
		if row.is_advance != "Yes":
			continue
		key = (JE, row.parent)
		amount = _number(row.credit_in_account_currency) - _number(row.debit_in_account_currency)
		future = (
			row.reference_type in (SI, PE, JE)
			and getdate(sources[row.reference_type, row.reference_name].posting_date) > cutoff
		)
		order_name = (
			row.reference_name
			if row.reference_type == SO
			else row.advance_voucher_no
			if future and row.advance_voucher_type == SO
			else None
		)
		if order_name and getdate(sources[SO, order_name].transaction_date) <= cutoff:
			reserved[key, row.account_currency] += amount
			if order_funding is not None:
				order_funding.add(order_name, row.account_currency, key, amount)
		if (
			not row.reference_type
			or row.reference_type == SO
			or future
			or (row.reference_type, row.reference_name) == key
		):
			open_journal_advances[key, row.account_currency] += amount
		journal_advances[key, row.account_currency] += amount

	if order_funding is not None:
		order_funding.limit_to_posted_cash(balances)
	terms_by_invoice = defaultdict(list)
	for term in schedules:
		terms_by_invoice[term.parent].append(term)
	rows = defaultdict(_bucket)
	for (key, currency), raw in sorted(balances.items()):
		doctype, name = key
		precision = precision_for(currency)
		balance = _number(flt(raw, precision))
		if not balance:
			continue
		doc = sources[key]
		date_string = getdate(doc.posting_date).isoformat()
		if balance < 0 and (
			(doctype == PE and doc.payment_type == "Receive") or open_journal_advances[key, currency] > 0
		):
			credit = min(-balance, open_journal_advances[key, currency]) if doctype == JE else -balance
			held = reserved[key, currency] if doctype == JE else reserved[key]
			available = max(ZERO, credit - max(ZERO, held))
			if flt(available, precision):
				amount = max(
					credit, journal_advances[key, currency] if doctype == JE else -gross[key, currency]
				)
				rows[currency]["advances"].append(
					dict(
						doctype=doctype,
						name=name,
						date=date_string,
						amount=flt(amount, precision),
						allocated=flt(amount - available, precision),
						available=flt(available, precision),
					)
				)
			balance += credit  # The reserved part is neither an open invoice nor freely available.
			if not balance:
				continue
		face = _face(doc) if doctype == SI else own[key, currency]
		installments = _installments(
			doc, face, balance, terms_by_invoice[name] if doctype == SI else [], paid_terms[name]
		)
		to_distribute = balance
		order_names = (invoice_orders or {}).get(name, []) if doctype == SI else []
		for index, (due, amount, outstanding) in enumerate(installments):
			due = due or due_dates.get(key)
			outstanding = flt(to_distribute if index == len(installments) - 1 else outstanding, precision)
			to_distribute -= _number(outstanding)
			if not outstanding:
				continue
			rows[currency]["receivables"].append(
				dict(
					doctype=doctype,
					name=name,
					order=", ".join(order_names),
					orders=order_names,
					due_date=getdate(due).isoformat() if due else None,
					amount=flt(amount, precision),
					settled=flt(amount - _number(outstanding), precision),
					outstanding=outstanding,
				)
			)
			if due and getdate(due) < cutoff and outstanding > 0:
				rows[currency]["overdue"] += _number(outstanding)
	refunds = _receipt_refunds(payment_refs, sources, cutoff)
	known_advances = {use.payment_entry for use in advance_uses if getdate(use.posting_date) <= cutoff} | {
		r.parent for r in payment_refs if r.reference_doctype == SO or r.advance_voucher_type == SO
	}
	advance_rows = {
		(row["name"], cur): row
		for cur, bucket in rows.items()
		for row in bucket["advances"]
		if row["doctype"] == PE
	}
	for (name, currency), refunded in refunds.items():
		if not currency or not refunded or (PE, name) not in sources:
			continue
		visible = advance_rows.get((name, currency))
		if visible is None:
			# A normal invoice-only payment and its credit note are not a general advance.
			if name not in known_advances and own[(PE, name), currency] >= 0:
				continue
			amount = flt(-gross[(PE, name), currency], precision_for(currency))
			if amount <= 0:
				continue
			visible = dict(
				doctype=PE,
				name=name,
				date=getdate(sources[PE, name].posting_date).isoformat(),
				amount=amount,
				allocated=amount,
				available=0,
			)
			rows[currency]["advances"].append(visible)
		_mark_refunds(visible, refunded, precision_for(currency))
	for (currency, posting_date, origin, kind), value in sorted(movement.items()):
		amount = flt(value, precision_for(currency))
		if amount:
			rows[currency]["transactions"].append(
				dict(
					doctype=origin[0],
					name=origin[1],
					date=posting_date.isoformat(),
					description=kind,
					amount=amount,
				)
			)
	return rows


def _delivery_billing(notes, delivery_items, invoices, invoice_items, *, uncertain=None):
	"""Match quantities once by direct DN line, invoice-first link, then native SO-line FIFO."""
	items = {row.name: row for row in delivery_items}
	invoice_lines = {row.name: row for row in invoice_items}
	returned, invoice_qty = defaultdict(Decimal), defaultdict(Decimal)
	billed = defaultdict(lambda: defaultdict(Decimal))
	credit_quantities = defaultdict(list)
	outbound = []
	for row in delivery_items:
		if notes[row.parent].is_return:
			if row.dn_detail in items:
				returned[row.dn_detail] -= _number(row.stock_qty)
			elif notes[row.parent].return_against in notes:
				_incomplete()
		else:
			outbound.append(row)
	by_original = defaultdict(list)
	for row in invoice_items:
		if not invoices[row.parent].is_return and row.so_detail:
			by_original[row.parent, row.so_detail].append(row)

	for row in sorted(invoice_items, key=lambda r: bool(invoices[r.parent].is_return)):
		doc = invoices[row.parent]
		if doc.is_return and not doc.update_billed_amount_in_delivery_note:
			continue
		original = invoice_lines.get(row.sales_invoice_item, row) if doc.is_return else row
		if doc.is_return and original is row and not row.dn_detail and doc.return_against and row.so_detail:
			candidates = by_original[doc.return_against, row.so_detail]
			if len(candidates) == 1:
				original = candidates[0]
			elif candidates:
				# A credit can carry only the original invoice and SO line. Several source rows may
				# cover different DNs at different prices. Never choose one of those DNs by name.
				sources = [(c, billed[c.dn_detail] if c.dn_detail else invoice_qty) for c in candidates]
				remaining = -_number(row.stock_qty)
				locations = {c.dn_detail for c in candidates}
				if len(locations) > 1 and remaining < sum(max(ZERO, pool[c.name]) for c, pool in sources):
					if uncertain is None:
						_incomplete()
					uncertain.add(doc.currency)
					uncertain.update(
						notes[r.parent].currency for r in outbound if r.so_detail == row.so_detail
					)
					continue
				for candidate, pool in sources:
					undo = min(remaining, max(ZERO, pool[candidate.name]))
					pool[candidate.name] -= undo
					remaining -= undo
				continue
		dn_line = row.dn_detail or original.dn_detail
		if dn_line in items:
			if notes[items[dn_line].parent].is_return:
				dn_line = items[dn_line].dn_detail
			if dn_line:
				if doc.is_return and original is row:
					credit_quantities[dn_line].append((doc.return_against, -_number(row.stock_qty)))
				else:
					billed[dn_line][original.name] += _number(row.stock_qty)
				if doc.is_return and doc.update_stock and row.dn_detail == dn_line:
					returned[dn_line] -= _number(row.stock_qty)
		elif not doc.update_stock and not dn_line:
			invoice_qty[original.name] += _number(row.stock_qty)

	# Older credits can link only to a DN row. Undo billing on that row before matching order-wide invoices.
	for dn_line, returns in credit_quantities.items():
		for original_invoice, quantity in returns:
			for key in billed[dn_line]:
				if original_invoice and invoice_lines[key].parent != original_invoice:
					continue
				undo = min(quantity, max(ZERO, billed[dn_line][key]))
				billed[dn_line][key] -= undo
				quantity -= undo
				if not quantity:
					break

	def delivery_key(row):
		note = notes[row.parent]
		return note.posting_date, str(note.posting_time or ""), row.parent, row.idx or 0

	outbound.sort(key=delivery_key)
	pending = {r.name: max(ZERO, _number(r.stock_qty) - returned[r.name]) for r in outbound}
	allocations = defaultdict(dict)
	for row in outbound:
		for inv_item, qty in billed[row.name].items():
			used = min(pending[row.name], max(ZERO, qty))
			allocations[row.name][inv_item] = used
			pending[row.name] -= used

	def match(row, inv_item):
		used = min(pending[row.name], max(ZERO, invoice_qty[inv_item]))
		if used:
			allocations[row.name][inv_item] = allocations[row.name].get(inv_item, ZERO) + used
			pending[row.name] -= used
			invoice_qty[inv_item] -= used

	for row in outbound:
		if row.si_detail in invoice_qty:
			match(row, row.si_detail)
	by_order_line = defaultdict(list)
	for key in sorted(
		invoice_qty,
		key=lambda k: (
			invoices[invoice_lines[k].parent].posting_date,
			invoice_lines[k].parent,
			invoice_lines[k].idx or 0,
			k,
		),
	):
		if invoice_qty[key] > 0 and invoice_lines[key].so_detail:
			by_order_line[invoice_lines[key].so_detail].append(key)
	for row in outbound:
		for key in by_order_line.get(row.so_detail, ()):
			if not pending[row.name]:
				break
			match(row, key)
	return [(r, pending[r.name], allocations[r.name]) for r in outbound]


def _unbilled_rows(
	notes,
	delivery_items,
	invoices,
	invoice_items,
	visible_orders,
	precision_for=lambda _currency: 2,
	*,
	matches=None,
):
	"""Preserve the statement's net unbilled subtotal and its original document links."""
	amounts = defaultdict(Decimal)
	if matches is None:
		matches = _delivery_billing(notes, delivery_items, invoices, invoice_items)
	for row, pending, _billed in matches:
		qty = _number(row.stock_qty)
		if not qty:
			if _number(row.net_amount):
				_incomplete()
			continue
		order = row.against_sales_order if row.against_sales_order in visible_orders else ""
		amounts[row.parent, order] += _number(row.net_amount) * pending / qty
	by_currency = defaultdict(list)
	for (name, order), total in sorted(amounts.items(), key=lambda x: (notes[x[0][0]].posting_date, *x[0])):
		doc = notes[name]
		amount = flt(total, precision_for(doc.currency))
		if amount:
			by_currency[doc.currency].append(
				dict(name=name, order=order, date=getdate(doc.posting_date).isoformat(), amount=amount)
			)
	return by_currency


INVOICE_FIELDS = (
	"name",
	"posting_date",
	"due_date",
	"currency",
	"conversion_rate",
	"party_account_currency",
	"disable_rounded_total",
	"grand_total",
	"rounded_total",
	"rounding_adjustment",
	"is_return",
	"return_against",
	"update_outstanding_for_self",
	"update_stock",
	"update_billed_amount_in_delivery_note",
	"is_internal_customer",
	"represents_company",
)
PLE_FIELDS = (
	"name",
	"posting_date",
	"account",
	"account_currency",
	"amount_in_account_currency",
	"amount",
	"due_date",
	"voucher_type",
	"voucher_no",
	"against_voucher_type",
	"against_voucher_no",
)
VOUCHER_FIELDS = {
	SI: INVOICE_FIELDS,
	SO: ("name", "transaction_date"),
	PE: ("name", "posting_date", "payment_type", "paid_from_account_currency", "paid_to_account_currency"),
	JE: ("name", "posting_date", "due_date"),
}


def _load_vouchers(sources, keys, company, customer):
	missing = defaultdict(set)
	for doctype, name in set(keys) - sources.keys():
		if doctype not in VOUCHER_FIELDS or not name:
			_incomplete()
		missing[doctype].add(name)
	for doctype, names in missing.items():
		filters = {"company": company, "name": ["in", sorted(names)], "docstatus": ["in", [1, 2]]}
		if doctype in (SI, SO):
			filters["customer"] = customer
		elif doctype == PE:
			filters.update(party_type="Customer", party=customer)
		rows = _read_parents(doctype, filters, list(VOUCHER_FIELDS[doctype]))
		if len(rows) != len(names):
			_incomplete()
		sources.update({(doctype, doc.name): doc for doc in rows})


def _finance_data(company, customer, cutoff):
	filters = {"company": company, "docstatus": 1, "posting_date": ["<=", cutoff]}
	invoices = _read_parents(SI, {**filters, "customer": customer}, list(INVOICE_FIELDS))
	entries = _read_parents(
		PLE,
		{**filters, "party_type": "Customer", "party": customer, "account_type": "Receivable", "delinked": 0},
		list(PLE_FIELDS),
	)
	# ERPNext posts a customer advance booked in a separate liability account as
	# credit minus debit in the PLE. Retain both legs of later invoice reconciliation.
	separate = _read_parents(
		PE,
		{
			**filters,
			"party_type": "Customer",
			"party": customer,
			"book_advance_payments_in_separate_party_account": 1,
		},
		["name", "payment_type", "paid_from", "paid_to"],
	)
	party_accounts = {p.name: (p.paid_from if p.payment_type == "Receive" else p.paid_to) for p in separate}
	if party_accounts:
		liability = _read_parents(
			PLE,
			{
				**filters,
				"party_type": "Customer",
				"party": customer,
				"account_type": "Payable",
				"delinked": 0,
				"voucher_type": PE,
				"voucher_no": ["in", sorted(party_accounts)],
			},
			list(PLE_FIELDS),
		)
		for row in liability:
			if row.account != party_accounts[row.voucher_no]:
				continue
			if row.amount is None or row.amount_in_account_currency is None:
				_incomplete()
			row.amount = -_number(row.amount)
			row.amount_in_account_currency = -_number(row.amount_in_account_currency)
			entries.append(row)
	sources = {(SI, doc.name): doc for doc in invoices}
	keys = {(line.voucher_type, line.voucher_no) for line in entries}
	if any(
		_face(doc)
		and (SI, doc.name) not in keys
		and not (doc.is_internal_customer and doc.represents_company == company)
		for doc in invoices
	):
		_incomplete()
	keys.update((line.against_voucher_type, line.against_voucher_no) for line in entries)
	_load_vouchers(sources, keys, company, customer)
	payments = [name for dt, name in keys if dt == PE]
	journals = [name for dt, name in keys if dt == JE]
	refs = _children(
		PE,
		payments,
		"references",
		"Payment Entry Reference",
		[
			"parent",
			"reference_doctype",
			"reference_name",
			"allocated_amount",
			"payment_term",
			"reconcile_effect_on",
			"advance_voucher_type",
			"advance_voucher_no",
		],
	)
	accounts = _children(
		JE,
		journals,
		"accounts",
		"Journal Entry Account",
		[
			"parent",
			"account_currency",
			"is_advance",
			"reference_type",
			"reference_name",
			"advance_voucher_type",
			"advance_voucher_no",
			"credit_in_account_currency",
			"debit_in_account_currency",
		],
		party_type="Customer",
		party=customer,
	)
	refs_to_check = {
		(row.reference_doctype, row.reference_name) for row in refs if row.reference_doctype in (SI, SO)
	}
	refs_to_check.update(
		(row.reference_type, row.reference_name) for row in accounts if row.reference_type in (SI, SO, PE, JE)
	)
	refs_to_check.update(
		(SO, row.advance_voucher_no) for row in [*refs, *accounts] if row.advance_voucher_type == SO
	)
	refs_to_check.update(
		(SI, doc.return_against)
		for key, doc in sources.items()
		if key[0] == SI and doc.is_return and doc.return_against
	)
	_load_vouchers(sources, refs_to_check, company, customer)
	schedules = _children(
		SI,
		[inv.name for inv in invoices],
		"payment_schedule",
		"Payment Schedule",
		["parent", "due_date", "payment_term", "payment_amount"],
	)
	uses = frappe.get_all(
		"Customer Shipment Advance Use",
		filters=dict(company=company, customer=customer),
		fields=[
			"payment_entry",
			"delivery_note",
			"sales_order",
			"currency",
			"posting_date",
			"amount",
			"receipt_amount",
		],
		order_by="posting_date, creation, name",
		limit_page_length=0,
	)
	return invoices, dict(
		advance_uses=uses,
		entries=entries,
		sources=sources,
		base_currency=frappe.get_cached_value("Company", company, "default_currency"),
		cutoff=cutoff,
		payment_refs=refs,
		journal_lines=accounts,
		schedules=schedules,
	)


def _precision():
	return lru_cache(maxsize=None)(
		lambda currency: frappe.get_precision(SI, "grand_total", currency=currency)
	)


def get_shipment_financials(company, customer, as_of=None):
	"""Shipment review uses the same dated installments and available native receipt balances."""
	_require_customer(company, customer)
	cutoff = getdate(as_of or today())
	_invoices, data = _finance_data(company, customer, cutoff)
	values = _financial_rows(**data, precision_for=_precision())
	overdue, advances, customer_balances = [], [], []
	for currency, rows in sorted(values.items()):
		customer_balances.append(
			dict(
				currency=currency,
				outstanding=float(sum((_number(r["outstanding"]) for r in rows["receivables"]), ZERO)),
				overdue=float(rows["overdue"]),
				advance=float(sum((_number(r["available"]) for r in rows["advances"]), ZERO)),
			)
		)
		if rows["overdue"] > 0:
			overdue.append({"currency": currency, "amount": float(rows["overdue"])})
		for advance in rows["advances"]:
			if advance["doctype"] == PE and advance["available"] > 0:
				advances.append(
					dict(
						payment_entry=advance["name"],
						available_amount=advance["available"],
						currency=currency,
						posting_date=advance["date"],
					)
				)
	return {"overdue": overdue, "advances": advances, "customer_balances": customer_balances}


def get_customer_overdue(company, customer, as_of=None):
	return get_shipment_financials(company, customer, as_of)["overdue"]


def record_advance_application(review, payment_entry, amount, request_key):
	"""Append once in the same transaction as the native receipt allocation."""
	doc = frappe.get_doc(
		{
			"doctype": "Customer Shipment Advance Use",
			"name": request_key,
			"request_key": request_key,
			"company": review.company,
			"customer": review.customer,
			"currency": review.currency,
			"posting_date": today(),
			"delivery_note": review.delivery_note,
			"sales_order": review.sales_order,
			"payment_entry": payment_entry,
			"amount": amount,
			"receipt_amount": frappe.db.get_value(PE, payment_entry, "paid_amount"),
		}
	)
	doc.db_insert()


def _add_shipment_history(financial, company, customer, cutoff, notes, orders, precision, advance_uses):
	# These non-cash events explain the sequence without changing posted AR or cash totals.
	for note in notes:
		financial[note.currency]["transactions"].append(
			dict(
				doctype=DN,
				name=note.name,
				date=getdate(note.posting_date).isoformat(),
				description="Shipment Return" if note.is_return else "Shipment",
				amount=flt(_face(note), precision(note.currency)),
				is_cash_movement=False,
			)
		)
	uses = [u for u in advance_uses if getdate(u.posting_date) <= cutoff]
	if not uses:
		return
	# Enforce the same per-voucher restrictions as the rest of the statement, including draft DNs.
	receipt_ids = {u.payment_entry for u in uses}
	receipts = _read_parents(
		PE,
		dict(company=company, party_type="Customer", party=customer, name=["in", sorted(receipt_ids)]),
		["name", "posting_date", "docstatus", "total_allocated_amount"],
	)
	receipts = {r.name: r for r in receipts}
	if receipt_ids != set(receipts):
		_incomplete()
	later = defaultdict(Decimal)
	for event in advance_uses:
		if getdate(event.posting_date) > cutoff:
			later[event.payment_entry] += _number(event.amount)
	note_ids = {u.delivery_note for u in uses}
	_read_parents(DN, dict(company=company, customer=customer, name=["in", sorted(note_ids)]), ["name"])
	order_ids = {u.sales_order for u in uses} - orders
	if order_ids:
		_read_parents(SO, dict(company=company, customer=customer, name=["in", sorted(order_ids)]), ["name"])
	advances = {
		(cur, entry["name"]): entry
		for cur, bucket in financial.items()
		for entry in bucket["advances"]
		if entry["doctype"] == PE
	}
	for use in uses:
		bucket = financial[use.currency]
		key = (use.currency, use.payment_entry)
		if key not in advances:
			receipt = receipts[use.payment_entry]
			# A cancelled receipt keeps its original native reference amounts and audit history.
			# Its unused portion was voided, not applied to a shipment.
			row = dict(
				doctype=PE,
				name=use.payment_entry,
				date=getdate(receipt.posting_date).isoformat(),
				amount=use.receipt_amount,
				allocated=flt(
					max(ZERO, _number(receipt.total_allocated_amount) - later[use.payment_entry]),
					precision(use.currency),
				),
				available=0,
			)
			if receipt.docstatus == 2:
				row.update(status="Cancelled", cancelled_amount=use.receipt_amount)
			advances[key] = row
			bucket["advances"].append(row)
		when = getdate(use.posting_date).isoformat()
		advances[key].setdefault("applications", []).append(
			dict(date=when, amount=use.amount, delivery_note=use.delivery_note, sales_order=use.sales_order)
		)
		bucket["transactions"].append(
			dict(
				doctype=PE,
				name=use.payment_entry,
				date=when,
				description="Advance Applied",
				reference_doctype=DN,
				reference_name=use.delivery_note,
				amount=use.amount,
				is_cash_movement=False,
			)
		)


def _book(company, customer, cutoff):
	invoices, finance = _finance_data(company, customer, cutoff)
	filters = {"company": company, "customer": customer, "docstatus": 1}
	orders = _read_parents(
		SO,
		{**filters, "transaction_date": ["<=", cutoff]},
		[
			"name",
			"transaction_date",
			"currency",
			"grand_total",
			"rounded_total",
			"rounding_adjustment",
			"status",
		],
	)
	notes = _read_parents(
		DN,
		{**filters, "posting_date": ["<=", cutoff]},
		[
			"name",
			"posting_date",
			"posting_time",
			"currency",
			"is_return",
			"return_against",
			"conversion_rate",
			"disable_rounded_total",
			"grand_total",
			"rounding_adjustment",
			"rounded_total",
		],
	)
	visible_orders = {doc.name for doc in orders}
	delivery_items = _children(
		DN,
		[doc.name for doc in notes],
		"items",
		"Delivery Note Item",
		[
			"name",
			"parent",
			"idx",
			"stock_qty",
			"net_amount",
			"dn_detail",
			"so_detail",
			"si_detail",
			"against_sales_order",
		],
	)
	invoice_items = _children(
		SI,
		[doc.name for doc in invoices],
		"items",
		"Sales Invoice Item",
		[
			"name",
			"parent",
			"idx",
			"stock_qty",
			"net_amount",
			"dn_detail",
			"so_detail",
			"sales_order",
			"sales_invoice_item",
		],
	)
	links = defaultdict(set)
	for row in invoice_items:
		if row.sales_order in visible_orders:
			links[row.parent].add(row.sales_order)
	from crm_integration.crm_integration.statement_actual_due import OrderFunding, actual_due

	precision = _precision()
	funding = OrderFunding()
	financial = _financial_rows(
		**finance,
		order_funding=funding,
		invoice_orders={name: sorted(names) for name, names in links.items()},
		precision_for=precision,
	)
	_add_shipment_history(
		financial, company, customer, cutoff, notes, visible_orders, precision, finance["advance_uses"]
	)
	note_map = {doc.name: doc for doc in notes}
	invoice_map = {doc.name: doc for doc in invoices}
	uncertain_billing = set()
	matched = _delivery_billing(
		note_map, delivery_items, invoice_map, invoice_items, uncertain=uncertain_billing
	)
	deliveries = _unbilled_rows(
		note_map,
		delivery_items,
		invoice_map,
		invoice_items,
		visible_orders,
		precision_for=precision,
		matches=matched,
	)
	for denomination, amount in actual_due(
		company,
		customer,
		finance,
		financial,
		funding,
		orders,
		note_map,
		delivery_items,
		invoice_map,
		invoice_items,
		matched,
		precision,
	).items():
		financial[denomination]["actual_due"] = amount
	for denomination in uncertain_billing:
		financial[denomination]["actual_due"] = None
		financial[denomination]["unbilled_unavailable"] = True
		deliveries.pop(denomination, None)
	order_history = defaultdict(list)
	for doc in sorted(orders, key=lambda row: (row.transaction_date, row.name), reverse=True):
		order_history[doc.currency].append(
			dict(
				name=doc.name,
				date=getdate(doc.transaction_date).isoformat(),
				amount=flt(_face(doc), precision(doc.currency)),
				status=doc.status,
			)
		)
	return financial, deliveries, order_history, precision


def _balance_amounts(data, open_deliveries):
	def total(rows, key):
		return float(sum((_number(row[key]) for row in rows), ZERO))

	return dict(
		actual_due=data.get("actual_due", 0.0),
		outstanding=total(data["receivables"], "outstanding"),
		overdue=float(data["overdue"]),
		unbilled=None if data.get("unbilled_unavailable") else total(open_deliveries, "amount"),
		advance=total(data["advances"], "available"),
	)


def _statement(company, customer, currency, start, end, book):
	financial, deliveries, orders, precision = book
	data = financial.get(currency, _bucket())
	receivables = sorted(data["receivables"], key=lambda r: (r["due_date"] or "9999", r["name"]))
	open_deliveries = deliveries.get(currency, [])
	advances = data["advances"]
	start, end = start.isoformat(), end.isoformat()

	return dict(
		company=company,
		customer=customer,
		currency=currency,
		precision=precision(currency),
		from_date=start,
		to_date=end,
		totals=_balance_amounts(data, open_deliveries),
		receivables=receivables,
		deliveries=open_deliveries,
		advances=advances,
		orders=orders.get(currency, []),
		transactions=sorted(
			(row for row in data["transactions"] if start <= row["date"] <= end),
			key=lambda row: (row["date"], row["name"]),
		),
	)


def build_statement(company, customer, currency, from_date, to_date):
	_require_customer(company, customer)
	currency = _currency(currency)
	start, end = _period(from_date, to_date)
	return _statement(company, customer, currency, start, end, _book(company, customer, end))


def list_order(sort_by, sort_order, allowed, default_field, default_order):
	field = default_field if sort_by is None or sort_by == "" else sort_by
	if field is not None and (not isinstance(field, str) or field not in allowed):
		frappe.throw(_("Invalid sort field."))
	direction = default_order if sort_order is None or sort_order == "" else sort_order
	if not isinstance(direction, str) or direction.lower() not in ("asc", "desc"):
		frappe.throw(_("Invalid sort direction."))
	return field, direction.lower()


def _balance_totals(indexed_rows):
	totals = {}
	for _index, row in indexed_rows:
		currency = row["currency"]
		if currency not in totals:
			totals[currency] = dict(
				currency=currency, precision=row["precision"], **dict.fromkeys(BALANCE_AMOUNTS, ZERO)
			)
		total = totals[currency]
		for key in BALANCE_AMOUNTS:
			if row[key] is None:
				total[key] = None
			elif total[key] is not None:
				total[key] += _number(row[key])
	for total in totals.values():
		for key in BALANCE_AMOUNTS:
			if total[key] is not None:
				total[key] = flt(total[key], total["precision"])
	return [totals[currency] for currency in sorted(totals)]


def _balance_page(indexed_rows, candidate_count, start, page_length, filter_activity, sort_by, descending):
	if sort_by:
		# Preserve the original (customer ID, currency) order for ties in both directions.
		def sort_key(entry):
			value = entry[1][sort_by]
			present = value is not None
			return (
				present if descending else not present,
				value.casefold() if isinstance(value, str) else value,
			)

		ordered = sorted(indexed_rows, key=sort_key, reverse=descending)
		page = [row for _, row in ordered[start : start + page_length]]
		next_start = start + len(page)
		has_more = next_start < len(ordered)
	else:
		# Existing callers advance through raw candidate positions, including hidden/inactive rows.
		stop = candidate_count if filter_activity else min(candidate_count, start + page_length)
		page, next_start = [], max(start, stop)
		for index, row in indexed_rows:
			if index < start:
				continue
			if index >= stop:
				break
			if len(page) == page_length:
				next_start = index
				break
			page.append(row)
		has_more = next_start < candidate_count
	return dict(rows=page, has_more=has_more, next_start=next_start)


@frappe.whitelist()
def get_customer_balances(
	company,
	customer=None,
	currency=None,
	start=0,
	page_length=25,
	only_with_activity=0,
	sort_by=None,
	sort_order=None,
):
	require_context(company)
	sort_by, sort_order = list_order(
		sort_by,
		sort_order,
		("customer_name", "currency", *BALANCE_AMOUNTS),
		"customer_name" if sort_order else None,
		"asc",
	)
	filter_activity = bool(cint(only_with_activity))
	if customer is not None and not isinstance(customer, str):
		frappe.throw(_("Enter a customer ID or name."))
	if currency:
		currency = _currency(currency)
	start, page_length = max(0, int(start)), max(1, min(int(page_length), 100))
	cutoff = getdate(today())
	search = (
		{"name": ["like", f"%{customer}%"], "customer_name": ["like", f"%{customer}%"]} if customer else None
	)
	allowed_customers = get_allowed_docs_for_doctype(
		get_user_permissions(frappe.session.user).get("Customer", []), DOCTYPE
	)
	customers = frappe.get_list(
		"Customer",
		filters={"name": ["in", allowed_customers]} if allowed_customers else {},
		or_filters=search,
		fields=["name", "customer_name"],
		order_by="name asc",
		limit_page_length=0,
	)
	names = {row.name: row.customer_name for row in customers}
	pairs = set()
	for dt, party, denomination, date_field in (
		(SI, "customer", "currency", "posting_date"),
		(DN, "customer", "currency", "posting_date"),
		(SO, "customer", "currency", "transaction_date"),
		(PLE, "party", "account_currency", "posting_date"),
		(PE, "party", "paid_from_account_currency", "posting_date"),
		(PE, "party", "paid_to_account_currency", "posting_date"),
	):
		if not names:
			break
		filters = {
			"company": company,
			"docstatus": 1,
			party: ["in", sorted(names)],
			date_field: ["<=", cutoff],
		}
		if currency:
			filters[denomination] = currency
		if dt == PLE:
			filters.update(
				party_type="Customer", account_type="Receivable", delinked=0, voucher_type=["!=", SI]
			)
		if dt == PE:
			filters.update(
				party_type="Customer",
				book_advance_payments_in_separate_party_account=1,
				payment_type="Receive" if denomination == "paid_from_account_currency" else "Pay",
			)
		read = frappe.get_list if frappe.has_permission(dt, "read") else frappe.get_all
		for row in read(
			dt,
			filters=filters,
			fields=[party, denomination],
			distinct=True,
			order_by=party,
			limit_page_length=0,
		):
			if row[party] in names and row[denomination]:
				pairs.add((row[party], row[denomination]))
	candidates = sorted(pairs)
	indexed_rows = []
	precision_for = _precision()
	for party, party_pairs in groupby(enumerate(candidates), key=lambda indexed: indexed[1][0]):
		mute_before = frappe.flags.mute_messages
		try:
			frappe.flags.mute_messages = True
			try:
				require_context(company, party)
			except frappe.PermissionError:
				continue
			book = _book(company, party, cutoff)
		except frappe.PermissionError, StatementSourceMismatch:
			book = None
		finally:
			frappe.flags.mute_messages = mute_before
		for index, (_party, denomination) in party_pairs:
			row = dict(customer=party, customer_name=names[party], currency=denomination)
			if book is None:
				amounts = dict.fromkeys(BALANCE_AMOUNTS)
				row["unavailable"] = True
			else:
				financial, deliveries, _orders, _book_precision = book
				amounts = _balance_amounts(
					financial.get(denomination, _bucket()), deliveries.get(denomination, [])
				)
			row.update(amounts, precision=precision_for(denomination))
			if not filter_activity or _has_activity(row):
				indexed_rows.append((index, row))
	page = _balance_page(
		indexed_rows, len(candidates), start, page_length, filter_activity, sort_by, sort_order == "desc"
	)
	return dict(**page, totals=_balance_totals(indexed_rows), count=len(indexed_rows))


def _has_activity(row):
	values = (row[key] for key in BALANCE_AMOUNTS)
	return any(value is None or flt(value, row["precision"]) != 0 for value in values)
