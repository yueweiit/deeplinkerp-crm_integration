# ruff: noqa: RUF001 -- Chinese user-facing messages use Chinese punctuation.
"""Use submitted customer receipts to release a particular delivery, inside the native ERP transaction."""

import hashlib
import json
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from functools import wraps

import frappe
from erpnext.accounts.party import get_payment_terms_template
from frappe import _
from frappe.utils import flt, getdate, now_datetime, nowdate

from crm_integration.crm_integration.finance_release import readable_fields
from crm_integration.crm_integration.settings import is_crm_integration_enabled

REVIEW = "Customer Shipment Review"
CAPABILITY = "Customer Shipment Release Permission"
_SERVICE_WRITE = object()
INACTIVE = {"Closed", "Stopped", "Cancelled", "On Hold"}


def _refresh_on_conflict(action):
	@wraps(action)
	def run(*args, **kwargs):
		try:
			return action(*args, **kwargs)
		except (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
			# Under MariaDB snapshot isolation, a competing committed allocation can cause a
			# current read to raise 1020. Abort the request and its pending transaction.
			frappe.throw(_("另一笔发货核款正在更新收款或订单，请刷新后重试。"), frappe.TimestampMismatchError)

	return run


def _digest(data):
	return hashlib.sha256(
		json.dumps(data, sort_keys=True, default=str, separators=(",", ":")).encode()
	).hexdigest()


def check_service_write(doc):
	if doc.flags.get("shipment_review_service") is not _SERVICE_WRITE:
		frappe.throw(_("请从发货核款窗口保存财务审核。"), frappe.PermissionError)


def has_shipment_permission():
	return bool(frappe.has_permission(CAPABILITY, "read"))


def _require_finance():
	if not has_shipment_permission():
		frappe.throw(_("需要发货财务放行权限。"), frappe.PermissionError)


def _require_context(doc):
	from crm_integration.crm_integration.statement_access import require_context

	require_context(doc.company, doc.customer)


def _require_fields(doctype, fields, parent=None):
	if not set(fields.split()) <= readable_fields(doctype, parent):
		frappe.throw(_("无权读取本次发货核款所需的金额或关联字段。"), frappe.PermissionError)


def _payable(doc):
	return (
		doc.get("rounded_total")
		if doc.get("rounded_total") and not doc.get("disable_rounded_total")
		else doc.get("grand_total")
	)


def shipment_values(doc, group=None):
	values = apportion_shipment_values(doc, group)
	if values is None:
		frappe.throw(_("合并出库的金额无法分摊到销售订单，请拆分出库单。"))
	return values


def apportion_shipment_values(doc, group=None):
	"""Assign item taxes and header rounding once. A fixed total without item weights is indeterminate."""
	precision = doc.precision("grand_total")
	goods, item_order = defaultdict(float), {}
	for row in doc.get("items", []):
		key = group(row) if group else (row.get("against_sales_order") or "")
		goods[key] += flt(row.get("net_amount"))
		item_order[row.name] = key
	if not goods:
		return {}
	total = flt(_payable(doc), precision)
	if len(goods) == 1:
		return {next(iter(goods)): total}
	weights = dict(goods)
	details = doc.get("item_wise_tax_details") or []
	if not details:
		details = [
			dict(item_row=row["item"].name, amount=row["amount"])
			for row in doc.get("_item_wise_tax_details") or []
		]
	for row in details:
		if row.get("item_row") in item_order and doc.get("conversion_rate"):
			weights[item_order[row.get("item_row")]] += flt(row.get("amount")) / doc.conversion_rate
	weight_total = sum(weights.values())
	if not weight_total and total:
		return None
	result, allocated, cumulative = {}, 0, 0
	keys = sorted(weights)
	for key in keys:
		cumulative += weights[key]
		target = (
			total
			if key == keys[-1]
			else flt(total * cumulative / weight_total, precision)
			if weight_total
			else 0
		)
		result[key] = flt(target - allocated, precision)
		allocated = target
	return result


def _rule(cash, source, rows):
	cash = flt(cash, 6)
	return frappe._dict(
		mode="Cash" if cash == 100 else "Credit" if cash == 0 else "Mixed",
		cash_percent=cash,
		source=source,
		signature=_digest(rows),
	)


def shipment_terms(order, selected=None):
	# ERP generates a nameless 100% row due on order date even without any negotiated terms.
	schedule = order.get("payment_schedule") or []
	order_date = order.get("transaction_date")
	if order_date and schedule:
		rows = [
			(r.get("payment_term"), str(r.get("due_date") or ""), flt(r.get("invoice_portion"), 6))
			for r in schedule
		]
		explicit = len(rows) > 1 or any(
			term or (due and getdate(due) != getdate(order_date)) for term, due, _portion in rows
		)
		if (
			explicit
			and all(due and portion >= 0 for _, due, portion in rows)
			and flt(sum(r[2] for r in rows), 4) == 100
		):
			return _rule(
				sum(p for _, due, p in rows if getdate(due) <= getdate(order_date)), "Sales Order", rows
			)
	template = order.get("payment_terms_template")
	source = "Sales Order"
	if not template:
		template = get_payment_terms_template(order.customer, "Customer", order.get("company"))
		source = "Customer"
	if template:
		rows = [
			(
				row.get("due_date_based_on"),
				row.get("credit_days") or 0,
				row.get("credit_months") or 0,
				flt(row.get("invoice_portion"), 6),
			)
			for row in frappe.get_doc("Payment Terms Template", template).get("terms", [])
		]
		if (
			rows
			and flt(sum(r[3] for r in rows), 4) == 100
			and all(basis and p >= 0 for basis, _, _, p in rows)
		):
			return _rule(
				sum(p for basis, days, _, p in rows if basis == "Day(s) after invoice date" and days <= 0),
				source,
				[template, rows],
			)
	if selected in ("Cash", "Credit"):
		return _rule(100 if selected == "Cash" else 0, "Finance", selected)
	return frappe._dict(mode=None, cash_percent=None, source=None, signature="")


def receipt_coverage(receipts, others, own, historical=0):
	"""Assign only the unduplicated, still-backed portion of each payment to this shipment."""
	bound, free = {}, {}
	for name, native in receipts.items():
		room = max(0, native - others.get(name, 0))
		consumed = min(room, historical)
		historical -= consumed
		room -= consumed
		claimed = min(room, own.get(name, 0))
		if claimed:
			bound[name] = claimed
		if room > claimed:
			free[name] = room - claimed
	return frappe._dict(bound=bound, free=free)


def _orders(doc):
	return sorted(
		{r.get("against_sales_order") for r in doc.get("items", []) if r.get("against_sales_order")}
	)


def _lock_orders(names):
	for name in sorted(set(names)):
		frappe.db.get_value("Sales Order", name, "name", for_update=True)


class ShipmentLockMixin:
	"""Frappe locks a document in _save before its hooks. Take the same order locks as CRM first."""

	def _save(self, *args, **kwargs):
		if not self.is_new():
			previous = frappe.get_all(
				"Delivery Note Item",
				filters={"parent": self.name, "parenttype": "Delivery Note"},
				pluck="against_sales_order",
				limit_page_length=0,
			)
			_lock_orders(set(_orders(self)).union(filter(None, previous)))
		return super()._save(*args, **kwargs)


def _scope(delivery_note, sales_order, *, lock=False):
	if (
		not isinstance(delivery_note, str)
		or not delivery_note
		or (sales_order and not isinstance(sales_order, str))
	):
		frappe.throw(_("请选择已保存的销售出库单。"))
	dn = frappe.get_doc("Delivery Note", delivery_note)
	dn.check_permission("read")
	_require_context(dn)
	_require_fields("Delivery Note", "company customer currency items grand_total")
	_require_fields("Delivery Note Item", "qty net_amount against_sales_order", "Delivery Note")
	linked = _orders(dn)
	if not sales_order and len(linked) == 1:
		sales_order = linked[0]
	if sales_order not in linked:
		frappe.throw(_("请选择这张出库单实际关联的销售订单。"))
	if lock:
		identity = (dn.company, dn.customer, linked)
		_lock_orders(linked)
		dn = frappe.get_doc("Delivery Note", delivery_note, for_update=True)
		if (dn.company, dn.customer, _orders(dn)) != identity:
			frappe.throw(_("出库单关联已变动，请刷新后重试。"), frappe.TimestampMismatchError)
		dn.check_permission("read")
	order = frappe.get_doc("Sales Order", sales_order, for_update=lock)
	order.check_permission("read")
	_require_fields("Sales Order", "company customer currency payment_schedule payment_terms_template")
	_check_match(dn, order)
	return dn, order


def _check_match(dn, order):
	if dn.company != order.company or dn.customer != order.customer:
		frappe.throw(_("出库单与订单的公司或客户不一致。"))
	if dn.currency != order.currency:
		frappe.throw(_("出库单和销售订单币种不一致，请先在原生单据确认汇率和金额。"))
	if any(flt(row.get("qty")) > 0 and not row.get("against_sales_order") for row in dn.get("items", [])):
		frappe.throw(_("本单含未关联销售订单的发货行，请先补全关联或拆单。"))


def _is_outgoing(dn):
	return any(flt(row.get("qty")) > 0 for row in dn.get("items", []))


def _debit(funds, amount):
	for pe in funds:
		offset = min(funds[pe], amount)
		funds[pe] -= offset
		amount -= offset
		if amount <= 0:
			break
	return amount


def _invoice_shares(shares, payments, precision):
	"""Use tagged cash first. For mixed orders and unidentified refunds, grant only provable minima."""
	left = {name: max(0, face) for name, face in shares.items()}
	tagged = defaultdict(lambda: defaultdict(float))
	refunds = defaultdict(float)
	pooled = defaultdict(float)
	for pe, original, value in payments:
		original = original if original in left else None
		if value < 0:
			refunds[original] -= value
		elif original:
			tagged[original][pe] += value
		else:
			pooled[pe] += value
	for name in left:
		# A documented refund from order A cannot undo order B's explicitly attributed cash.
		spill = _debit(tagged[name], refunds[name])
		_debit(pooled, spill)
		for pe in tagged[name]:
			tagged[name][pe] = min(tagged[name][pe], left[name])
			left[name] -= tagged[name][pe]
	total, cash = sum(left.values()), sum(pooled.values())
	for name in sorted(left):
		guaranteed = flt(min(left[name], max(0, cash - (total - left[name]))), precision)
		for pe in pooled:
			used = min(guaranteed, pooled[pe])
			if used:
				tagged[name][pe] += used
				pooled[pe] -= used
				guaranteed = flt(guaranteed - used, precision)
			if not guaranteed:
				break
		_debit(tagged[name], refunds[None])
	return tagged


def _invoice_receipts(order, cutoff, lock):
	# Financial cash can arrive against an invoice created before the delivery. Follow actual
	# ERP item references (including the native DN detail) and all lines of a combined invoice.
	suffix = " FOR UPDATE" if lock else ""
	names = frappe.db.sql(
		"""
		SELECT si.name FROM `tabSales Invoice Item` i JOIN `tabSales Invoice` si ON si.name=i.parent
		LEFT JOIN `tabDelivery Note Item` d ON d.name=i.dn_detail
		WHERE si.company=%s AND si.customer=%s AND si.docstatus=1 AND si.posting_date<=%s AND si.is_return=0
		  AND (i.sales_order=%s OR (IFNULL(i.sales_order,'')='' AND d.against_sales_order=%s)) ORDER BY si.name
	"""
		+ suffix,
		(order.company, order.customer, cutoff, order.name, order.name),
	)
	total, by_note, unused, invoice_refs = defaultdict(float), defaultdict(lambda: defaultdict(float)), {}, {}
	for name in sorted({r[0] for r in names}):
		invoice = frappe.get_doc("Sales Invoice", name, for_update=lock)
		rows = frappe.db.sql(
			"""
			SELECT p.name, p.payment_type, p.paid_from_account_currency, p.paid_to_account_currency, p.unallocated_amount,
			       r.allocated_amount, r.advance_voucher_type, r.advance_voucher_no, target.is_return, target.name AS invoice_name
			FROM `tabPayment Entry Reference` r JOIN `tabPayment Entry` p ON p.name=r.parent
			JOIN `tabSales Invoice` target ON target.name=r.reference_name
			WHERE r.parenttype='Payment Entry' AND r.reference_doctype='Sales Invoice'
			  AND (r.reference_name=%s OR (target.is_return=1 AND target.return_against=%s))
			  AND target.docstatus=1 AND target.company=p.company AND target.customer=p.party AND target.posting_date<=%s
			  AND p.company=%s AND p.party_type='Customer' AND p.party=%s AND p.docstatus=1 AND p.posting_date<=%s
			  AND (r.reconcile_effect_on IS NULL OR r.reconcile_effect_on<=%s)
			ORDER BY p.posting_date,p.name,r.idx
		"""
			+ suffix,
			(name, name, cutoff, order.company, order.customer, cutoff, cutoff),
			as_dict=True,
		)
		if not rows:
			continue
		mapped = {}
		for line in invoice.get("items", []):
			source = line.get("sales_order") or (
				frappe.db.get_value("Delivery Note Item", line.dn_detail, "against_sales_order")
				if line.get("dn_detail")
				else None
			)
			mapped[line.name] = source or ""
		shares = shipment_values(invoice, group=lambda line: mapped[line.name])
		notenames = {r.get("delivery_note") for r in invoice.get("items", []) if mapped[r.name] == order.name}
		payments = []
		for row in rows:
			currency = (
				row.paid_from_account_currency
				if row.payment_type == "Receive"
				else row.paid_to_account_currency
			)
			if invoice.currency != order.currency or currency != order.currency:
				frappe.throw(_("已收发票与订单币种不一致，请先确认汇率和收款分配。"))
			original = row.advance_voucher_no if row.advance_voucher_type == "Sales Order" else None
			if not original and row.is_return:
				refund_orders = set(
					frappe.get_all(
						"Sales Invoice Item",
						filters={"parent": row.invoice_name, "parenttype": "Sales Invoice"},
						pluck="sales_order",
						distinct=True,
					)
				)
				if len(refund_orders) == 1:
					original = refund_orders.pop()
			value = (
				flt(row.allocated_amount)
				if row.payment_type == "Receive"
				else -abs(flt(row.allocated_amount))
			)
			payments.append((row.name, original, value))
			unused[row.name] = flt(row.unallocated_amount)
		for pe, amount in _invoice_shares(shares, payments, invoice.precision("grand_total"))[
			order.name
		].items():
			total[pe] += amount
			invoice_refs.setdefault(pe, set()).add(name)
			if len(notenames) == 1 and next(iter(notenames)):
				by_note[next(iter(notenames))][pe] += amount
	return total, by_note, unused, invoice_refs


def _receipts(order, cutoff, lock=False):
	# References keep their native advance voucher when invoicing consumes an order advance.
	query = """
		SELECT pe.name, pe.payment_type, pe.paid_from_account_currency, pe.paid_to_account_currency,
		       ref.allocated_amount, pe.unallocated_amount
		FROM `tabPayment Entry Reference` ref JOIN `tabPayment Entry` pe ON pe.name=ref.parent
		WHERE ref.parenttype='Payment Entry' AND ref.parentfield='references' AND pe.docstatus=1
		  AND pe.party_type='Customer' AND pe.party=%s AND pe.company=%s AND pe.posting_date<=%s
		  AND ((ref.reference_doctype='Sales Order' AND ref.reference_name=%s AND (ref.reconcile_effect_on IS NULL OR ref.reconcile_effect_on<=%s))
		    OR (ref.reference_doctype='Sales Invoice' AND ref.advance_voucher_type='Sales Order' AND ref.advance_voucher_no=%s
			 AND (ref.reconcile_effect_on>%s OR EXISTS(SELECT 1 FROM `tabSales Invoice` si WHERE si.name=ref.reference_name AND si.posting_date>%s))))
		ORDER BY pe.posting_date, pe.name, ref.idx
	"""
	rows = frappe.db.sql(
		query + (" FOR UPDATE" if lock else ""),
		(order.customer, order.company, cutoff, order.name, cutoff, order.name, cutoff, cutoff),
		as_dict=True,
	)
	received, billed_notes, unused, invoice_refs = _invoice_receipts(order, cutoff, lock)
	refunds = 0
	for row in rows:
		currency = (
			row.paid_from_account_currency if row.payment_type == "Receive" else row.paid_to_account_currency
		)
		if currency != order.currency:
			frappe.throw(_("订单存在其他币种的收款分配，请先在原生收款单核对后再放行。"))
		if row.payment_type == "Receive":
			received[row.name] += flt(row.allocated_amount)
			unused[row.name] = flt(row.unallocated_amount)
		elif row.payment_type == "Pay":
			refunds += abs(flt(row.allocated_amount))
	if received:
		# A separate Journal Entry or refund may also debit the original receipt directly. Its
		# free balance absorbs the debit first. Any excess reduces the backing for SO claims.
		adjustments = frappe.db.sql(
			"""
			SELECT voucher_type,voucher_no,against_voucher_no,account_type,amount_in_account_currency
			FROM `tabPayment Ledger Entry` WHERE against_voucher_type='Payment Entry'
			  AND against_voucher_no IN %s AND company=%s AND party_type='Customer' AND party=%s
			  AND delinked=0 AND posting_date<=%s AND (voucher_type!='Payment Entry' OR voucher_no!=against_voucher_no)
			ORDER BY against_voucher_no, name
		"""
			+ (" FOR UPDATE" if lock else ""),
			(tuple(received), order.company, order.customer, cutoff),
			as_dict=True,
		)
		charges = defaultdict(float)
		for row in adjustments:
			charges[row.against_voucher_no] += flt(row.amount_in_account_currency) * (
				-1 if row.account_type == "Payable" else 1
			)
		for name, charge in charges.items():
			received[name] = max(0, received[name] - max(0, charge - unused[name]))
	return received, refunds, billed_notes, invoice_refs


def _bindings(dn, order, lock=False):
	key = _digest([dn.name, order.name])
	rows = frappe.db.sql(
		"""
		SELECT r.name, r.delivery_note, a.payment_entry, a.amount FROM `tabCustomer Shipment Review` r
		LEFT JOIN `tabCustomer Shipment Allocation` a ON a.parent=r.name AND a.parenttype='Customer Shipment Review'
		WHERE r.sales_order=%s AND r.company=%s AND r.customer=%s AND r.review_status!='Voided'
		ORDER BY r.name, a.idx
	"""
		+ (" FOR UPDATE" if lock else ""),
		(order.name, order.company, order.customer),
		as_dict=True,
	)
	own, others, reviewed = defaultdict(float), defaultdict(lambda: defaultdict(float)), set()
	for row in rows:
		reviewed.add(row.delivery_note)
		if row.payment_entry:
			totals = own if row.name == key else others[row.delivery_note]
			totals[row.payment_entry] += flt(row.amount)
	record = frappe.get_doc(REVIEW, key, for_update=lock) if dn.name in reviewed else None
	return record, own, others, reviewed


def _returned_goods(order, cutoff):
	rows = frappe.db.sql(
		"""
		SELECT n.name,n.return_against,i.name AS item,COALESCE(NULLIF(i.against_sales_order,''),source.against_sales_order) AS sales_order
		FROM `tabDelivery Note` n JOIN `tabDelivery Note Item` i ON i.parent=n.name
		LEFT JOIN `tabDelivery Note Item` source ON source.name=i.dn_detail
		WHERE n.is_return=1 AND n.docstatus=1 AND n.return_against IS NOT NULL
		  AND n.company=%s AND n.customer=%s AND n.posting_date<=%s
		  AND (i.against_sales_order=%s OR source.against_sales_order=%s)
	""",
		(order.company, order.customer, cutoff, order.name, order.name),
		as_dict=True,
	)
	origins, item_orders, returned = {}, {}, defaultdict(float)
	for row in rows:
		origins[row.name] = row.return_against
		item_orders[row.item] = row.sales_order
	for name, original in origins.items():
		credit = frappe.get_doc("Delivery Note", name)
		if credit.currency != order.currency:
			frappe.throw(_("历史退货与订单币种不一致，请先核对原单。"))
		shares = shipment_values(
			credit, group=lambda row: item_orders.get(row.name) or row.get("against_sales_order") or ""
		)
		returned[original] += max(0, -shares.get(order.name, 0))
	return returned


def _historical(dn, order, reviewed, billed_notes, terms, returned, lock=False):
	# Older submitted batches have no receipt binding. Reserve their value before reusing an order advance.
	rows = frappe.db.sql(
		"""
		SELECT n.name FROM `tabDelivery Note Item` i JOIN `tabDelivery Note` n ON n.name=i.parent
		WHERE i.against_sales_order=%s AND n.company=%s AND n.customer=%s AND n.docstatus=1 AND n.name!=%s
		AND n.is_return=0 AND n.posting_date<=%s ORDER BY n.name
	"""
		+ (" FOR UPDATE" if lock else ""),
		(order.name, order.company, order.customer, dn.name, _receipt_cutoff(dn)),
	)
	total = 0
	for name in sorted({r[0] for r in rows} - reviewed):
		old = frappe.get_doc("Delivery Note", name, for_update=lock)
		if old.currency != order.currency:
			frappe.throw(_("历史发货币种与订单不一致，请先核对原单。"))
		face = shipment_values(old).get(order.name, 0)
		# Only the contractual cash portion was due on a legacy shipment. Without a historical
		# agreement, reserve its remaining value until Accounts can document the settlement.
		face -= returned.get(name, 0)
		percent = terms.cash_percent if terms.source in ("Sales Order", "Customer") else 100
		total += max(
			0,
			flt(face * percent / 100, old.precision("grand_total"))
			- sum(billed_notes.get(name, {}).values()),
		)
	return total


def _receipt_fields():
	return {
		"company",
		"party_type",
		"party",
		"payment_type",
		"posting_date",
		"paid_from_account_currency",
		"unallocated_amount",
		"references",
	} <= readable_fields("Payment Entry") and {
		"reference_doctype",
		"reference_name",
		"allocated_amount",
	} <= readable_fields("Payment Entry Reference", "Payment Entry")


def _can_read_receipts():
	return frappe.has_permission("Payment Entry", "read") and _receipt_fields()


def _receipt_cutoff(dn):
	return min(getdate(nowdate()), getdate(dn.get("posting_date") or nowdate()))


def _general_advances(order, financials):
	if not _can_read_receipts():
		return []
	ledger = {r["payment_entry"]: r for r in financials["advances"] if r["currency"] == order.currency}
	if not ledger:
		return []
	rows = frappe.get_list(
		"Payment Entry",
		filters=dict(
			name=["in", list(ledger)],
			company=order.company,
			party_type="Customer",
			party=order.customer,
			docstatus=1,
			payment_type="Receive",
			paid_from_account_currency=order.currency,
			unallocated_amount=[">", 0],
		),
		fields=["name", "posting_date", "unallocated_amount"],
		order_by="posting_date asc, name asc",
		limit_page_length=0,
	)
	return [
		dict(
			payment_entry=r.name,
			available_amount=min(flt(r.unallocated_amount), ledger[r.name]["available_amount"]),
			currency=order.currency,
			posting_date=r.posting_date,
		)
		for r in rows
		if frappe.has_permission("Payment Entry", "read", doc=r.name)
	]


def _financials(dn, order):
	from crm_integration.crm_integration.statement_ledger import get_shipment_financials

	return get_shipment_financials(order.company, order.customer, _receipt_cutoff(dn))


def _version(state, advances, financials):
	permission = _can_read_receipts()
	visible = sorted(
		name
		for name in set(state.pool.free) | set(state.pool.bound)
		if permission and frappe.has_permission("Payment Entry", "read", doc=name)
	)
	return _digest(
		[
			state.version,
			visible,
			[(r["payment_entry"], r["available_amount"]) for r in advances],
			financials["overdue"],
			financials.get("customer_balances", []),
		]
	)


def _commercial_key(dn, order, terms, amount):
	rows = [
		(
			r.get("so_detail"),
			r.get("item_code"),
			flt(r.get("qty"), 9),
			r.get("uom"),
			flt(r.get("rate"), 9),
			flt(r.get("net_amount"), 9),
		)
		for r in dn.get("items", [])
		if r.get("against_sales_order") == order.name
	]
	return _digest(
		[
			dn.name,
			order.name,
			dn.company,
			dn.customer,
			dn.currency,
			str(dn.get("posting_date") or ""),
			amount,
			rows,
			terms.mode,
			terms.source,
			terms.signature,
		]
	)


def _eligible(dn, order):
	if dn.docstatus != 0 or not _is_outgoing(dn):
		return _("只能审核已保存且待提交的发货草稿。")
	if order.docstatus != 1 or order.get("status") in INACTIVE:
		return _("销售订单已关闭、暂停、取消或尚未提交。")
	if is_crm_integration_enabled(order.company) and order.get("custom_process_status") not in (
		"Pending Production",
		"Pending Final Payment",
		"Deliverable",
		"Partially Delivered",
	):
		return _("销售订单尚未完成生产放行，或已结束发货。")
	return ""


def _facts(dn, order, mode=None, *, lock=False):
	record, own, others, reviewed = _bindings(dn, order, lock)
	previous = record.mode if record and record.terms_source == "Finance" else None
	terms = shipment_terms(order, mode or previous)
	if mode and (mode not in ("Cash", "Credit") or mode != terms.mode):
		frappe.throw(_("选择的方式与已约定付款条件不符。"))
	amount = shipment_values(dn).get(order.name, 0)
	if amount < 0:
		frappe.throw(_("负数发货金额须通过原生退货流程处理。"))
	precision = dn.precision("grand_total")
	required = flt(amount * terms.cash_percent / 100, precision) if terms.mode else None
	receipts, refunds, billed_notes, invoice_refs = _receipts(order, _receipt_cutoff(dn), lock)
	returned = _returned_goods(order, _receipt_cutoff(dn)) if receipts else {}
	history = _historical(dn, order, reviewed, billed_notes, terms, returned, lock) if receipts else 0
	for note, amounts in billed_notes.items():
		claim = own if note == dn.name else others[note]
		for pe, value in amounts.items():
			claim[pe] = max(claim[pe], value)
	reserved = defaultdict(float)
	for note, claim in others.items():
		remaining = 1
		if returned.get(note):
			old = frappe.get_doc("Delivery Note", note)
			face = shipment_values(old).get(order.name, 0)
			if face > 0:
				remaining = max(0, (face - returned[note]) / face)
		total, retained = 0, 0
		for pe, value in sorted(claim.items()):
			total += value
			target = flt(total * remaining, precision)
			reserved[pe] += target - retained
			retained = target
	pool = receipt_coverage(receipts, reserved, own, history + refunds)
	bound = flt(sum(pool.bound.values()), precision)
	free = flt(sum(pool.free.values()), precision)
	received = flt(min(amount, bound + free), precision)
	missing = max(0, flt(required - received, precision)) if required is not None else None
	fingerprint = _commercial_key(dn, order, terms, amount)
	released = bool(
		record
		and record.review_status == "Released"
		and record.approved_fingerprint == fingerprint
		and required is not None
		and bound >= required
	)
	version = _digest(
		[
			fingerprint,
			record.modified if record else None,
			receipts,
			reserved,
			own,
			history,
			refunds,
			returned,
			pool.bound,
			pool.free,
		]
	)
	return frappe._dict(
		record=record,
		own=own,
		terms=terms,
		amount=amount,
		required=required,
		pool=pool,
		bound=bound,
		free=free,
		received=received,
		missing=missing,
		fingerprint=fingerprint,
		released=released,
		version=version,
		precision=precision,
		invoice_refs=invoice_refs,
	)


def _public(dn, order, state):
	authorized = has_shipment_permission()
	reason = _eligible(dn, order)
	editable = authorized and not reason and not state.released
	if not authorized:
		reason = _("需要发货财务放行权限。")
	elif not reason and not state.terms.mode:
		reason = _("订单与客户尚无明确付款条件，请财务选择本批的放行方式。")
	elif not reason and state.missing:
		reason = _("本批发货前应收款尚未收足。")
	can_read_payments = _can_read_receipts()
	visible = {
		name
		for name in state.pool.bound
		if can_read_payments and frappe.has_permission("Payment Entry", "read", doc=name)
	}
	financials = _financials(dn, order)
	advances = _general_advances(order, financials) if can_read_payments else []
	balances = list(financials.get("customer_balances", []))
	if not any(row["currency"] == dn.currency for row in balances):
		balances.append(dict(currency=dn.currency, outstanding=0, overdue=0, advance=0))
	return dict(
		delivery_note=dn.name,
		sales_order=order.name,
		company=order.company,
		customer=order.customer,
		currency=dn.currency,
		shipment_amount=state.amount,
		required_before_delivery=state.required,
		received_amount=state.received,
		remaining_amount=state.missing,
		order_unassigned_amount=state.free,
		mode=state.terms.mode,
		terms_source=state.terms.source,
		needs_mode=not state.terms.mode,
		can_choose_mode=editable and (not state.terms.mode or state.terms.source == "Finance"),
		released=state.released,
		can_release=bool(editable and not reason),
		version=_version(state, advances, financials),
		can_apply=bool(
			editable
			and advances
			and state.received < state.amount
			and frappe.has_permission("Payment Entry", "write")
			and frappe.has_permission("Payment Entry", "submit")
		),
		reason=reason,
		advances=advances,
		allocations=[dict(payment_entry=n, amount=a) for n, a in state.pool.bound.items() if n in visible],
		overdue=financials["overdue"],
		customer_balances=balances,
	)


@frappe.whitelist()
def get_shipment_review(delivery_note, sales_order=None):
	dn, order = _scope(delivery_note, sales_order)
	return _public(dn, order, _facts(dn, order))


@frappe.whitelist()
def get_shipment_drafts(sales_order):
	order = frappe.get_doc("Sales Order", sales_order)
	order.check_permission("read")
	_require_context(order)
	_require_fields("Delivery Note", "company customer currency items grand_total")
	_require_fields("Delivery Note Item", "qty net_amount against_sales_order", "Delivery Note")
	names = frappe.get_all(
		"Delivery Note Item",
		filters={"against_sales_order": order.name, "parenttype": "Delivery Note", "docstatus": 0},
		pluck="parent",
		distinct=True,
		limit_page_length=0,
	)
	result = []
	if names:
		for dn in frappe.get_list(
			"Delivery Note",
			filters={
				"name": ["in", names],
				"docstatus": 0,
				"company": order.company,
				"customer": order.customer,
			},
			pluck="name",
			order_by="creation asc",
			limit_page_length=0,
		):
			doc = frappe.get_doc("Delivery Note", dn)
			if doc.has_permission("read") and _is_outgoing(doc):
				result.append(
					dict(
						delivery_note=dn,
						posting_date=doc.posting_date,
						currency=doc.currency,
						shipment_amount=shipment_values(doc).get(order.name, 0),
					)
				)
	return result


def _save(dn, order, state, bindings, **changes):
	record = state.record
	if not record:
		key = _digest([dn.name, order.name])
		# A deleted and recreated draft must never inherit its old approval.
		record = (
			frappe.get_doc(REVIEW, key, for_update=True)
			if frappe.db.exists(REVIEW, key)
			else frappe.new_doc(REVIEW)
		)
		record.update(
			dict(
				review_key=key,
				delivery_note=dn.name,
				sales_order=order.name,
				company=order.company,
				customer=order.customer,
				currency=dn.currency,
				review_status="Pending",
				approved_fingerprint=None,
				approved_at=None,
				approved_by=None,
				last_application=None,
			)
		)
	record.flags.shipment_review_service = _SERVICE_WRITE
	record.update(changes)
	record.set("allocations", [dict(payment_entry=n, amount=a) for n, a in sorted(bindings.items()) if a > 0])
	record.save(ignore_permissions=True)
	return record


def _check_version(state, advances, financials, expected):
	if not expected or expected != _version(state, advances, financials):
		frappe.throw(
			_("发货金额、付款条件或收款分配已有变动，请刷新核款后重试。"), frappe.TimestampMismatchError
		)


def _amount(value, precision):
	try:
		amount = Decimal(str(value))
		if not amount.is_finite() or amount <= 0 or amount != amount.quantize(Decimal(1).scaleb(-precision)):
			raise ValueError
	except (ValueError, InvalidOperation):
		frappe.throw(_("请输入大于零且符合币种精度的分配金额。"))
	return float(amount)


def _term_splits(order, amount, precision):
	if not order.get("payment_terms_template") or not frappe.db.get_value(
		"Payment Terms Template", order.payment_terms_template, "allocate_payment_based_on_payment_terms"
	):
		return [(None, amount)]
	left, parts = amount, []
	for row in sorted(order.get("payment_schedule", []), key=lambda r: (str(r.get("due_date") or ""), r.idx)):
		part = flt(min(left, max(0, flt(row.get("outstanding")))), precision)
		if part and row.get("payment_term"):
			parts.append((row.payment_term, part))
			left = flt(left - part, precision)
	if left:
		frappe.throw(_("订单付款条件的可分配余额不足，请核对付款计划。"))
	return parts


def _allocate_native(payment, order, amount):
	from erpnext.accounts.doctype.payment_entry.payment_entry import get_reference_details
	from erpnext.accounts.general_ledger import process_debit_credit_difference
	from erpnext.accounts.utils import (
		_delete_adv_pl_entries,
		_delete_pl_entries,
		create_payment_ledger_entry,
		get_payment_ledger_entries,
		update_reference_in_payment_entry,
		update_voucher_outstanding,
	)

	currency = payment.paid_from_account_currency
	if order.get("advance_paid") and order.get("party_account_currency") != currency:
		frappe.throw(_("收款账户与订单预收币种不一致，请先在原生单据确认。"))
	precision = payment.precision("unallocated_amount")
	details = get_reference_details("Sales Order", order.name, currency, "Customer", order.customer)
	if (
		flt(payment.unallocated_amount, precision) < amount
		or flt(details.outstanding_amount, precision) < amount
		or flt(order.get("per_billed"), 2) >= 100
	):
		frappe.throw(_("收款单未分配余额或销售订单可分配余额不足。"))
	before = flt(payment.unallocated_amount, precision)
	increments = []
	for term, part in _term_splits(order, amount, precision):
		existing = next(
			(
				r
				for r in payment.references
				if r.reference_doctype == "Sales Order"
				and r.reference_name == order.name
				and (r.payment_term or None) == term
				and not r.payment_request
			),
			None,
		)
		entry = frappe._dict(
			against_voucher_type="Sales Order",
			against_voucher=order.name,
			allocated_amount=part,
			grand_total=details.total_amount,
			outstanding_amount=details.outstanding_amount,
			account=payment.paid_from,
			exchange_rate=details.exchange_rate,
		)
		row = update_reference_in_payment_entry(entry, payment, do_not_save=True)
		row.payment_term = term
		increments.append(row)
		if existing:
			existing.allocated_amount = flt(existing.allocated_amount + part, precision)
			payment.remove(row)
	payment.set_amounts()
	if flt(before - payment.unallocated_amount, precision) != amount:
		frappe.throw(_("原生收款单重算后的分配金额不一致，请核对。"))
	payment.save()  # Native reconciliation set the after-submit flags. Document permissions still apply.
	if any(r.payment_term for r in increments):
		all_refs = payment.references
		try:
			payment.references = increments
			payment.update_payment_schedule()
		finally:
			payment.references = all_refs
	gl_map = payment.build_gl_map()
	process_debit_credit_difference(gl_map)
	if payment.book_advance_payments_in_separate_party_account:
		# An SO assignment leaves the original bank and customer advance GL accounts untouched.
		# Keep existing invoice settlement ledger entries and post just the new SO advance attribution.
		template = next(
			(
				r
				for r in get_payment_ledger_entries(gl_map)
				if r.doctype == "Advance Payment Ledger Entry"
				and r.against_voucher_type == "Sales Order"
				and r.against_voucher_no == order.name
				and r.event == "Submit"
			),
			None,
		)
		if not template:
			frappe.throw(_("原生预收科目未生成订单分配，请核对收款科目。"))
		template.amount = amount if template.amount > 0 else -amount
		ledger = frappe.get_doc(template)
		ledger.flags.ignore_permissions = True
		ledger.flags.adv_adj = 1
		ledger.submit()
	else:
		# The same ledger rebuild used by ERPNext payment reconciliation; this preserves bank GL.
		_delete_pl_entries("Payment Entry", payment.name)
		_delete_adv_pl_entries("Payment Entry", payment.name)
		create_payment_ledger_entry(gl_map, update_outstanding="No", adv_adj=1)
	update_voucher_outstanding("Sales Order", order.name, payment.paid_from, "Customer", order.customer)


@frappe.whitelist(methods=["POST"])
@_refresh_on_conflict
def apply_shipment_advance(delivery_note, sales_order, payment_entry, amount, expected_version):
	_require_finance()
	dn, order = _scope(delivery_note, sales_order, lock=True)
	if not isinstance(payment_entry, str) or not payment_entry or not _receipt_fields():
		frappe.throw(_("无权分配本笔收款。"), frappe.PermissionError)
	state = _facts(dn, order, lock=True)
	payment = frappe.get_doc("Payment Entry", payment_entry, for_update=True)
	for perm in ("read", "write", "submit"):
		payment.check_permission(perm)
	if (
		payment.docstatus != 1
		or payment.payment_type != "Receive"
		or payment.party_type != "Customer"
		or payment.company != order.company
		or payment.party != order.customer
	):
		frappe.throw(_("仅可分配本公司、本客户的已提交收款单。"))
	if payment.paid_from_account_currency != order.currency:
		frappe.throw(_("收款账户与订单币种不一致，请先在原生单据确认。"))
	amount = _amount(amount, state.precision)
	request_key = _digest([expected_version, payment_entry, amount])
	past = {
		"name": request_key,
		"company": order.company,
		"customer": order.customer,
		"delivery_note": dn.name,
		"sales_order": order.name,
		"payment_entry": payment.name,
	}
	if (state.record and state.record.last_application == request_key) or frappe.db.exists(
		"Customer Shipment Advance Use", past
	):
		return _public(dn, order, state)
	if reason := _eligible(dn, order):
		frappe.throw(reason)
	financials = _financials(dn, order)
	advances = _general_advances(order, financials)
	_check_version(state, advances, financials, expected_version)
	available = next((r["available_amount"] for r in advances if r["payment_entry"] == payment.name), 0)
	if amount > available:
		frappe.throw(_("收款单在账簿中的可用预收余额不足。"))
	if state.released or amount > flt(state.amount - state.received, state.precision):
		frappe.throw(_("本次分配超过该批尚未覆盖的货款，或该批已放行。"))
	_allocate_native(payment, order, amount)
	bound = dict(state.pool.bound)
	bound[payment.name] = flt(bound.get(payment.name, 0) + amount, state.precision)
	record = _save(dn, order, state, bound, last_application=request_key, review_status="Pending")
	after = _facts(dn, order, lock=True)
	if (
		flt(after.pool.bound.get(payment.name, 0) - state.pool.bound.get(payment.name, 0), state.precision)
		!= amount
	):
		frappe.throw(_("该笔款项已被历史发货或退款占用，请核对原始分配后重试。"))
	from crm_integration.crm_integration.statement_ledger import record_advance_application

	record_advance_application(record, payment.name, amount, request_key)
	return _public(dn, order, after)


def _reserve(state):
	bound, left = {}, state.amount
	for name, value in state.pool.bound.items():
		used = flt(min(left, value), state.precision)
		if used:
			bound[name] = used
			left = flt(left - used, state.precision)
	needed = flt(state.required - sum(bound.values()), state.precision)
	for name, value in state.pool.free.items():
		if needed <= 0:
			break
		used = min(needed, value)
		bound[name] = flt(bound.get(name, 0) + used, state.precision)
		needed = flt(needed - used, state.precision)
	if needed > 0:
		frappe.throw(_("本批发货前应收款尚未收足。"))
	return bound


@frappe.whitelist(methods=["POST"])
@_refresh_on_conflict
def release_shipment(delivery_note, sales_order, mode=None, expected_version=None):
	_require_finance()
	dn, order = _scope(delivery_note, sales_order, lock=True)
	if reason := _eligible(dn, order):
		frappe.throw(reason)
	state = _facts(dn, order, lock=True)
	if state.released and (not mode or mode == state.terms.mode):
		return _public(dn, order, state)
	financials = _financials(dn, order)
	_check_version(state, _general_advances(order, financials), financials, expected_version)
	if mode:
		state = _facts(dn, order, mode, lock=True)
	if state.required is None:
		frappe.throw(_("请财务明确本批采用现款或账期。"))
	if state.missing:
		frappe.throw(_("本批发货前应收款尚未收足。"))
	bound = _reserve(state)
	for name in bound:
		if any(
			not frappe.has_permission("Sales Invoice", "read", doc=invoice)
			for invoice in state.invoice_refs.get(name, [])
		):
			frappe.throw(_("无权核验本批收款所关联的销售发票。"), frappe.PermissionError)
		if not _receipt_fields() or not frappe.has_permission("Payment Entry", "read", doc=name):
			frappe.throw(_("无权核验该批实际使用的收款单。"), frappe.PermissionError)
	_save(
		dn,
		order,
		state,
		bound,
		review_status="Released",
		approved_fingerprint=state.fingerprint,
		mode=state.terms.mode,
		terms_source=state.terms.source,
		approved_by=frappe.session.user,
		approved_at=now_datetime(),
		shipment_amount=state.amount,
		required_amount=state.required,
	)
	if is_crm_integration_enabled(order.company):
		from crm_integration.crm_integration.sales_order import record_shipment_release_milestone

		record_shipment_release_milestone(order)
	refresh_draft_readiness(dn)
	return _public(dn, order, _facts(dn, order, lock=True))


def validate_shipment_submission(doc):
	orders = _orders(doc)
	if not _is_outgoing(doc):
		return
	if not orders:
		if any(r.get("so_detail") for r in doc.get("items", [])) or frappe.db.exists(
			REVIEW, {"delivery_note": doc.name}
		):
			frappe.throw(_("本发货草稿曾关联销售订单，请补全发货行的订单关联再提交。"))
		return
	for name in orders:
		order = frappe.get_doc("Sales Order", name, for_update=True)
		_check_match(doc, order)
		if order.docstatus != 1 or order.get("status") in INACTIVE:
			frappe.throw(_("销售订单已关闭、暂停、取消或尚未提交。"))
		if is_crm_integration_enabled(order.company) and order.get("custom_process_status") not in (
			"Deliverable",
			"Partially Delivered",
		):
			frappe.throw(_("销售订单当前流程尚未允许发货。"))
		state = _facts(doc, order, lock=True)
		if not state.released:
			frappe.throw(
				_(
					"销售出库 {0} 的订单 {1} 尚未完成本批财务放行，或货款、付款条件、已收款已变动，请重新核款。"
				).format(doc.name, name)
			)


def invalidate_shipment_reviews(doc):
	# Retain historical approval and allocation evidence while releasing the cancelled batch's claims.
	names = frappe.get_all(
		REVIEW, filters={"delivery_note": doc.name, "review_status": ["!=", "Voided"]}, pluck="name"
	)
	for name in names:
		_void_review(name)


def _void_review(name):
	record = frappe.get_doc(REVIEW, name, for_update=True)
	record.flags.shipment_review_service = _SERVICE_WRITE
	record.review_status = "Voided"
	record.save(ignore_permissions=True)


def refresh_draft_readiness(doc, method=None):
	if doc.docstatus != 0:
		return
	orders = set(_orders(doc))
	current = frappe.get_all(
		REVIEW,
		filters={"delivery_note": doc.name, "review_status": ["!=", "Voided"]},
		fields=["name", "company", "customer", "sales_order", "review_status"],
	)
	released = set()
	for row in current:
		if row.company != doc.company or row.customer != doc.customer or row.sales_order not in orders:
			_void_review(row.name)
			continue
		if row.review_status == "Released":
			order = frappe.get_doc("Sales Order", row.sales_order, for_update=True)
			state = _facts(doc, order, lock=True)
			if state.released:
				released.add(row.sales_order)
			else:
				_save(doc, order, state, state.own, review_status="Pending")
	if (
		orders
		and _is_outgoing(doc)
		and frappe.db.has_column("Delivery Note", "custom_delivery_readiness_status")
	):
		value = "Ready to Deliver" if orders == released else "Pending Release"
		if doc.get("custom_delivery_readiness_status") != value:
			doc.db_set("custom_delivery_readiness_status", value, update_modified=False)


def lock_related_draft_orders(order_name):
	drafts = frappe.get_all(
		"Delivery Note Item",
		filters={"against_sales_order": order_name, "docstatus": 0, "parenttype": "Delivery Note"},
		pluck="parent",
		distinct=True,
		limit_page_length=0,
	)
	if drafts:
		orders = frappe.get_all(
			"Delivery Note Item",
			filters={"parent": ["in", drafts], "parenttype": "Delivery Note"},
			pluck="against_sales_order",
			distinct=True,
			limit_page_length=0,
		)
		_lock_orders(filter(None, orders))


def refresh_order_draft_readiness(order_name):
	if not frappe.db.has_column("Delivery Note", "custom_delivery_readiness_status"):
		return
	names = frappe.get_all(
		"Delivery Note Item",
		filters={"against_sales_order": order_name, "docstatus": 0, "parenttype": "Delivery Note"},
		pluck="parent",
		distinct=True,
	)
	for name in sorted(names):
		refresh_draft_readiness(frappe.get_doc("Delivery Note", name))
