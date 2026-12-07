"""Reconcile posted sales and delivered goods against cash committed to those same goods."""

from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal

import frappe
from frappe.utils import flt, getdate

from crm_integration.crm_integration.shipment_statement import apportion_shipment_values
from crm_integration.crm_integration.statement_ledger import (
	DN,
	JE,
	PE,
	SI,
	SO,
	ZERO,
	_children,
	_face,
	_invoice_amount,
	_number,
	_read_parents,
)


class OrderFunding:
	"""Remaining native SO allocations, after invoice reconciliation and dated PLE adjustments."""

	def __init__(self):
		self.credits = defaultdict(dict)
		self.refunds = defaultdict(Decimal)
		self.uncertain = set()
		self.journal_refunds = defaultdict(Decimal)

	def add(self, order, currency, voucher, amount):
		if amount > 0:
			credits = self.credits[currency, order]
			credits[voucher] = credits.get(voucher, ZERO) + amount
		elif amount < 0:
			self.refunds[currency, order] -= amount
			if voucher[0] == JE:
				self.journal_refunds[currency, voucher] -= amount

	def limit_to_posted_cash(self, balances):
		by_source = defaultdict(list)
		for (currency, order), credits in self.credits.items():
			for voucher, claim in credits.items():
				by_source[currency, voucher].append((order, claim))
		for (currency, voucher), claims in by_source.items():
			liquid = max(ZERO, -balances[voucher, currency])
			booked = sum(claim for _, claim in claims)
			if booked <= liquid:
				continue
			if len(claims) > 1 and liquid:
				# An adjustment against the receipt does not identify which of several orders retained it.
				self.uncertain.update((currency, order) for order, _claim in claims)
			for order, claim in claims:
				self.credits[currency, order][voucher] = min(claim, liquid)
		for (currency, voucher), amount in self.journal_refunds.items():
			self.journal_refunds[currency, voucher] = min(amount, max(ZERO, balances[voucher, currency]))


def _batch_bindings(company, customer, cutoff, funding, events):
	"""A shipment allocation labels part of a native receipt. It cannot increase the cash available."""
	orders = {order for _currency, order in funding.credits}
	if not orders:
		return {}
	reviews = frappe.get_all(
		"Customer Shipment Review",
		filters=dict(company=company, customer=customer, sales_order=["in", sorted(orders)]),
		fields=[
			"name",
			"sales_order",
			"delivery_note",
			"currency",
			"review_status",
			"modified",
			"approved_at",
		],
		limit_page_length=0,
	)
	reviews = {r.name: r for r in reviews if r.review_status != "Voided" or getdate(r.modified) > cutoff}
	if not reviews:
		return {}
	note_names = {r.delivery_note for r in reviews.values()}
	_read_parents(DN, dict(company=company, customer=customer, name=["in", sorted(note_names)]), ["name"])
	history = defaultdict(Decimal)
	for ev in events:
		if getdate(ev.posting_date) <= cutoff:
			history[ev.currency, ev.sales_order, ev.delivery_note, ev.payment_entry] += _number(ev.amount)
	bindings = defaultdict(dict)
	for row in frappe.get_all(
		"Customer Shipment Allocation",
		filters=dict(
			parenttype="Customer Shipment Review", parentfield="allocations", parent=["in", sorted(reviews)]
		),
		fields=["parent", "payment_entry", "amount"],
		limit_page_length=0,
	):
		r = reviews[row.parent]
		amount = _number(row.amount)
		if getdate(r.modified) > cutoff and not (r.approved_at and getdate(r.approved_at) <= cutoff):
			amount = min(amount, history[r.currency, r.sales_order, r.delivery_note, row.payment_entry])
		if amount:
			bindings[r.currency, r.sales_order, (PE, row.payment_entry)][r.delivery_note] = amount
	return bindings


def _line_values(doctype, docs, items, precision):
	by_doc, taxes, declared = defaultdict(list), defaultdict(list), defaultdict(list)
	for row in items:
		by_doc[row.parent].append(row)
	multiple = [name for name, lines in by_doc.items() if len(lines) > 1]
	for row in _children(
		doctype,
		multiple,
		"item_wise_tax_details",
		"Item Wise Tax Detail",
		["parent", "item_row", "tax_row", "amount"],
	):
		taxes[row.parent].append(row)
	for tax in _children(
		doctype,
		multiple,
		"taxes",
		"Sales Taxes and Charges",
		["name", "parent", "tax_amount_after_discount_amount"],
	):
		declared[tax.parent].append(tax)
	values = {}
	for name, rows in by_doc.items():
		doc = docs[name]
		if len(rows) == 1:
			values[rows[0].name] = _face(doc)
			continue
		# Historical transactions can have a header tax without item-wise evidence. A mix of
		# taxable and exempt lines cannot be apportioned by their net prices alone.
		rate = _number(doc.conversion_rate)
		line_names = {r.name for r in rows}
		assigned = defaultdict(Decimal)
		for tax in taxes[name]:
			if tax.item_row in line_names and rate > 0:
				assigned[tax.tax_row] += _number(tax.amount) / rate
		digits = precision(doc.currency)
		complete = not flt(
			sum(_number(r.net_amount) for r in rows) + sum(assigned.values()) - _number(doc.grand_total),
			digits,
		)
		complete = complete and all(
			not flt(assigned[r.name] - _number(r.tax_amount_after_discount_amount), digits)
			for r in declared[name]
		)
		if not complete:
			values.update(dict.fromkeys(line_names))
			continue
		valuation = frappe._dict(
			doc,
			items=rows,
			item_wise_tax_details=taxes[name],
			precision=lambda field: precision(doc.currency),
		)
		parts = apportion_shipment_values(valuation, group=lambda r: r.name)
		values.update({r.name: _number(parts[r.name]) if parts is not None else None for r in rows})
	return values


@dataclass
class DeliveryClaims:
	pending: dict = field(default_factory=lambda: defaultdict(Decimal))
	billed: dict = field(default_factory=lambda: defaultdict(lambda: defaultdict(Decimal)))
	invoice_orders: dict = field(default_factory=lambda: defaultdict(lambda: defaultdict(Decimal)))
	unknown_pending: set = field(default_factory=set)
	unknown_orders: set = field(default_factory=set)
	unknown_invoice: set = field(default_factory=set)


def _document_claims(notes, delivery_items, invoices, invoice_items, matches, precision):
	"""Retain both the gross unbilled DN portion and the invoice covering each delivered quantity."""
	dn_values = _line_values(DN, notes, delivery_items, precision)
	si_values = _line_values(SI, invoices, invoice_items, precision)
	invoice_lines = {r.name: r for r in invoice_items}
	delivery_orders = {r.name: r.against_sales_order for r in delivery_items}
	claims = DeliveryClaims()
	fixed_charge = defaultdict(set)
	for row, remaining, links in matches:
		order = row.against_sales_order or ""
		scope = (order, row.parent)
		qty = _number(row.stock_qty)
		if qty > 0:
			fraction = remaining / qty
			if dn_values[row.name] is None:
				fixed_charge[row.parent].add((order, fraction))
			else:
				claims.pending[notes[row.parent].currency, *scope] += dn_values[row.name] * fraction
		for line, matched in links.items():
			sale = invoice_lines[line]
			if matched and _number(sale.stock_qty) > 0:
				if si_values[line] is None:
					claims.unknown_invoice.add(sale.parent)
				else:
					claims.billed[sale.parent][scope] += si_values[line] * matched / _number(sale.stock_qty)
	for name, portions in fixed_charge.items():
		doc = notes[name]
		if len(portions) == 1:
			order, fraction = next(iter(portions))
			claims.pending[doc.currency, order, name] += _face(doc) * fraction
		elif len(ratios := {fraction for _order, fraction in portions}) == 1:
			fraction = next(iter(ratios))
			claims.pending[doc.currency, "", name] += _face(doc) * fraction
			if fraction:
				claims.unknown_orders.update((doc.currency, order) for order, _ratio in portions)
		else:
			claims.unknown_pending.add(doc.currency)
	for row in invoice_items:
		doc = invoices[row.parent]
		order = row.sales_order or delivery_orders.get(row.dn_detail) or ""
		if si_values[row.name] is not None:
			claims.invoice_orders[row.parent][order] += si_values[row.name]
		if doc.update_stock and not doc.is_return and not row.dn_detail:
			if si_values[row.name] is None:
				claims.unknown_invoice.add(row.parent)
			else:
				claims.billed[row.parent][order, row.parent] += si_values[row.name]
	return claims


def _tagged_invoice_payments(finance, invoices):
	"""Native allocations already posted against an invoice can identify which order was settled."""
	ledger_paid = defaultdict(Decimal)
	for e in finance["entries"]:
		if e.voucher_type == PE and e.against_voucher_type == SI and e.against_voucher_no in invoices:
			inv = invoices[e.against_voucher_no]
			if e.account_currency == inv.currency:
				ledger_paid[e.voucher_no, inv.name] -= _number(e.amount_in_account_currency)
	paid = defaultdict(Decimal)
	for r in finance["payment_refs"]:
		if r.reference_doctype != SI or r.advance_voucher_type != SO or not r.advance_voucher_no:
			continue
		key = r.parent, r.reference_name
		amount = min(max(ZERO, ledger_paid[key]), max(ZERO, _number(r.allocated_amount)))
		if amount:
			paid[r.reference_name, r.advance_voucher_no, r.parent] += amount
			ledger_paid[key] -= amount
	return paid


def _net_batch_bindings(bindings, payments, invoices, claims, funding):
	"""An earmark transferred from this SO to this batch's invoice is no longer part of the SO remainder."""
	paid_by_order = defaultdict(Decimal)
	for (invoice, order, receipt), received in payments.items():
		paid_by_order[invoice, order] += received
		currency = invoices[invoice].currency
		labels = bindings.get((currency, order, (PE, receipt)), {})
		if not labels:
			continue
		order_face = claims.invoice_orders[invoice].get(order) or _face(invoices[invoice])
		for (source, dn), value in claims.billed[invoice].items():
			if source != order or dn not in labels:
				continue
			minimum = max(ZERO, received - (order_face - value))
			maximum = min(received, value)
			if min(labels[dn], minimum) != min(labels[dn], maximum):
				funding.uncertain.add((currency, order))
			labels[dn] -= min(labels[dn], minimum)
	return paid_by_order


def _invoice_bounds(invoice, outstanding, groups, paid, order_faces):
	"""Prove each shipped scope's unpaid range after tagged and untagged native invoice payments."""
	face = _face(invoice)
	if face <= 0 or outstanding <= 0:
		return {}, {}
	caps = {group: amount for group, amount in groups.items() if amount > 0}
	by_order = defaultdict(Decimal)
	for (order, _note), cap in caps.items():
		by_order[order] += cap
	# An invoice can include more of an order than has shipped. Those lines can already
	# have received native invoice cash, but cannot absorb remaining SO-only deposits.
	for order, shipped in list(by_order.items()):
		by_order[order] = max(shipped, order_faces.get(order, ZERO))
	settled = max(ZERO, face - outstanding)
	known = {
		order: min(max(ZERO, amount), paid.get((invoice.name, order), ZERO))
		for order, amount in order_faces.items()
	}
	excess = max(ZERO, sum(known.values()) - settled)
	known = {key: max(ZERO, value - excess) for key, value in known.items()}
	untagged = max(ZERO, settled - sum(known.values()))
	low, high = {}, {}
	for group, cap in caps.items():
		order = group[0]
		order_total = by_order[order]
		minimum_paid = max(known.get(order, ZERO), settled - (face - order_total))
		maximum_paid = min(order_total, known.get(order, ZERO) + untagged)
		low[group] = max(ZERO, cap - maximum_paid)
		high[group] = min(cap, max(ZERO, order_total - minimum_paid))
	return low, high


def _refunded_invoice_cash(finance, invoices, claims, funding, paid):
	"""A refund on the SO can return cash already reconciled to an invoice. Reopen that cash only once."""
	excess = {
		key: amount - sum(funding.credits.get(key, {}).values())
		for key, amount in funding.refunds.items()
		if amount > sum(funding.credits.get(key, {}).values())
	}
	if not excess:
		return {}
	cash = defaultdict(Decimal)
	for row in finance["entries"]:
		if row.voucher_type != PE or row.against_voucher_type != SI or row.against_voucher_no not in invoices:
			continue
		inv = invoices[row.against_voucher_no]
		name = inv.return_against if inv.is_return and inv.return_against else inv.name
		cash[name] -= _invoice_amount(row, inv, finance["base_currency"])
	paid_ranges = defaultdict(lambda: [ZERO, ZERO])
	for name, received in cash.items():
		if received <= 0 or name not in invoices:
			continue
		inv = invoices[name]
		shipped = defaultdict(Decimal)
		for (order, _note), face in claims.billed[name].items():
			shipped[order, ""] += face
		low, high = _invoice_bounds(
			inv, max(ZERO, _face(inv) - received), shipped, paid, claims.invoice_orders[name]
		)
		for group, face in shipped.items():
			key = inv.currency, group[0]
			if key in excess:
				paid_ranges[key][0] += max(ZERO, face - high.get(group, ZERO))
				paid_ranges[key][1] += max(ZERO, face - low.get(group, ZERO))
	by_currency = defaultdict(lambda: [ZERO, ZERO])
	for (cur, order), amount in excess.items():
		for i, value in enumerate(paid_ranges[cur, order]):
			by_currency[cur][i] += min(amount, value)
	return by_currency


def _deduction(currency, claims, funding, bindings):
	used = ZERO
	debts = defaultdict(dict)
	for (order, dn), amount in claims.items():
		if amount > 0:
			debts[order][dn] = amount
	for (cur, order), receipts in funding.credits.items():
		if cur != currency:
			continue
		due = debts.get(order)
		if not due:
			continue
		if (cur, order) in funding.uncertain:
			return None
		reserved = defaultdict(Decimal)
		general = ZERO
		for voucher, amount in receipts.items():
			labels = bindings.get((cur, order, voucher), {})
			# Unshipped or fully settled earmarks remain reserved. A native refund caps the backing.
			for dn in sorted(labels, key=lambda n: (n in due, n)):
				hold = min(amount, labels[dn])
				reserved[dn] += hold
				amount -= hold
			general += amount
		earmarked = sum(min(hold, due.get(dn, ZERO)) for dn, hold in reserved.items())
		eligible = earmarked + min(general, sum(due.values()) - earmarked)
		refund = funding.refunds[cur, order]
		used += min(eligible, max(ZERO, earmarked + general - refund))
	return used


def actual_due(
	company,
	customer,
	finance,
	financial,
	funding,
	orders,
	notes,
	delivery_items,
	invoices,
	invoice_items,
	matches,
	precision,
):
	"""Posted receivables plus gross shipped/unbilled stock, after eligible same-order payments."""
	claims = _document_claims(notes, delivery_items, invoices, invoice_items, matches, precision)
	bindings = _batch_bindings(company, customer, finance["cutoff"], funding, finance["advance_uses"])
	paid = _net_batch_bindings(
		bindings, _tagged_invoice_payments(finance, invoices), invoices, claims, funding
	)
	refunded_invoice_cash = _refunded_invoice_cash(finance, invoices, claims, funding, paid)
	order_currency = {order.name: order.currency for order in orders}
	denominations = set(financial) | {key[0] for key in claims.pending} | claims.unknown_pending
	result = {}
	for currency in denominations:
		if currency in claims.unknown_pending or any(
			key in funding.credits for key in claims.unknown_orders if key[0] == currency
		):
			result[currency] = None
			continue
		data = financial[currency]
		base = ZERO
		invoice_open = defaultdict(Decimal)
		for r in data["receivables"]:
			# A standalone cash refund is a cash movement, not another sale of goods.
			if r["doctype"] != PE:
				value = _number(r["outstanding"])
				base += value
				if r["doctype"] == SI:
					invoice_open[r["name"]] += value
		base -= sum(value for (cur, _voucher), value in funding.journal_refunds.items() if cur == currency)
		named = {
			(order, dn)
			for (cur, order, _voucher), labels in bindings.items()
			if cur == currency
			for dn in labels
		}

		def group(order, dn):
			return (order, dn if (order, dn) in named else "")

		low, high = defaultdict(Decimal), defaultdict(Decimal)
		for (cur, order, dn), value in claims.pending.items():
			if cur == currency:
				base += value
				low[group(order, dn)] += value
				high[group(order, dn)] += value
		if any(invoice_open[name] > 0 for name in claims.unknown_invoice) and any(
			cur == currency for cur, _order in funding.credits
		):
			result[currency] = None
			continue
		for inv_name, outstanding in invoice_open.items():
			if outstanding <= 0 or not claims.billed[inv_name]:
				continue
			groups = defaultdict(Decimal)
			for (order, dn), value in claims.billed[inv_name].items():
				groups[group(order, dn)] += value
			minima, maxima = _invoice_bounds(
				invoices[inv_name], outstanding, groups, paid, claims.invoice_orders[inv_name]
			)
			for key, val in minima.items():
				low[key] += val
			for key, val in maxima.items():
				high[key] += val
		if any(
			cur != currency
			and order_currency.get(order) == currency
			and any(o == order and due > 0 for (o, _dn), due in high.items())
			for cur, order in funding.credits
		):
			result[currency] = None
			continue
		bounds = [_deduction(currency, values, funding, bindings) for values in (low, high)]
		if None in bounds:
			result[currency] = None
			continue
		reopened = refunded_invoice_cash.get(currency, (ZERO, ZERO))
		possible = {
			flt(max(ZERO, base + returned - value), precision(currency))
			for returned, value in zip(reopened, reversed(bounds), strict=True)
		}
		result[currency] = possible.pop() if len(possible) == 1 else None
	return result
