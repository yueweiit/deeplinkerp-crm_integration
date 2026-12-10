"""Real posted vouchers for the customer balance shared by list and detail."""

from unittest import TestCase

import frappe
from erpnext.selling.doctype.sales_order.sales_order import make_delivery_note
from erpnext.stock.doctype.delivery_note.delivery_note import make_sales_invoice
from frappe.utils import add_days, nowdate

from crm_integration.crm_integration import customer_statement, shipment_statement, statement_ledger
from crm_integration.crm_integration.test_shipment_statement import ensure_native_shipment_fixtures


class TestActualDue(TestCase):
	@classmethod
	def setUpClass(cls):
		ensure_native_shipment_fixtures()

	def setUp(self):
		frappe.db.savepoint("statement_actual_due")
		self.addCleanup(lambda: frappe.db.rollback(save_point="statement_actual_due"))
		frappe.db.set_single_value("Stock Settings", "allow_negative_stock", 1)
		self.company = "_Test Company"
		self.customer = (
			frappe.get_doc(
				dict(
					doctype="Customer",
					customer_name="_Actual Due Native Test Customer",
					customer_type="Individual",
				)
			)
			.insert()
			.name
		)
		self.today = nowdate()
		self.order = self.order_for_test()

	def order_for_test(self, taxes=None, *, currency="INR", rate=10000, conversion_rate=1):
		return (
			frappe.get_doc(
				dict(
					doctype="Sales Order",
					company=self.company,
					customer=self.customer,
					transaction_date=self.today,
					delivery_date=add_days(self.today, 1),
					currency=currency,
					conversion_rate=conversion_rate,
					disable_rounded_total=1,
					selling_price_list="Standard Selling",
					items=[dict(item_code="_Test Item", qty=5, rate=rate, warehouse="_Test Warehouse - _TC")],
					taxes=taxes or [],
				)
			)
			.insert()
			.submit()
		)

	def draft(self, order, qty=1):
		doc = make_delivery_note(order.name)
		doc.items[0].qty = qty
		return doc.insert()

	def ship(self, draft):
		view = shipment_statement.get_shipment_review(draft.name)
		shipment_statement.release_shipment(draft.name, view["sales_order"], "Credit", view["version"])
		return draft.reload().submit()

	def pay(self, amount, target=None, allocated=None, refund=False):
		return (
			frappe.get_doc(
				dict(
					doctype="Payment Entry",
					company=self.company,
					posting_date=self.today,
					payment_type="Pay" if refund else "Receive",
					party_type="Customer",
					party=self.customer,
					paid_from="_Test Bank - _TC" if refund else "Debtors - _TC",
					paid_to="Debtors - _TC" if refund else "_Test Bank - _TC",
					paid_amount=amount,
					received_amount=amount,
					reference_no="Actual due test",
					reference_date=self.today,
					references=[
						dict(
							reference_doctype=target.doctype,
							reference_name=target.name,
							allocated_amount=allocated if allocated is not None else amount,
						)
					]
					if target
					else [],
				)
			)
			.insert()
			.submit()
		)

	def apply(self, draft, receipt, amount):
		view = shipment_statement.get_shipment_review(draft.name)
		shipment_statement.apply_shipment_advance(
			draft.name, view["sales_order"], receipt.name, amount, view["version"]
		)

	def due(self):
		report = customer_statement.preview_statement(
			self.company, self.customer, "INR", self.today, self.today
		)
		row = statement_ledger.get_customer_balances(self.company, self.customer, "INR")["rows"][0]
		self.assertEqual(row["actual_due"], report["totals"]["actual_due"])
		return row["actual_due"]

	def test_shipment_invoice_and_reconciled_cash_are_counted_once(self):
		draft = self.draft(self.order)
		receipt = self.pay(8000, self.order, allocated=3000)
		self.apply(draft, receipt, 2000)
		self.assertEqual(self.due(), 0)
		self.ship(draft)
		self.assertEqual(self.due(), 5000)
		invoice = make_sales_invoice(draft.name)
		invoice.set("advances", [])
		invoice.insert().submit()
		self.assertEqual(self.due(), 5000)
		self.pay(1000, invoice)
		self.assertEqual(self.due(), 4000)

	def test_future_named_batch_another_order_and_unallocated_cash_stay_separate(self):
		first = self.ship(self.draft(self.order))
		self.pay(10000)
		self.pay(6000, self.order_for_test())
		reserved = self.draft(self.order)
		receipt = self.pay(9000)
		self.apply(reserved, receipt, 4000)
		self.assertEqual(self.due(), 10000)
		other = self.pay(3000, self.order)
		self.assertEqual(self.due(), 7000)
		self.pay(1000, self.order, refund=True)
		self.assertEqual(self.due(), 8000)
		self.ship(reserved)
		self.assertEqual(self.due(), 14000)
		other.cancel()
		self.assertEqual(self.due(), 17000)
		self.assertEqual(first.docstatus, 1)

	def test_one_receipt_split_between_actual_invoice_and_so_with_later_partial_bill(self):
		draft = self.ship(self.draft(self.order, 2))
		receipt = self.pay(8000, self.order)
		self.assertEqual(self.due(), 12000)
		invoice = make_sales_invoice(draft.name)
		invoice.items[0].qty = 1
		invoice.calculate_taxes_and_totals()
		invoice.only_include_allocated_payments = 1
		invoice.set_advances()
		self.assertTrue(invoice.advances)
		for advance in invoice.advances:
			advance.allocated_amount = 3000 if advance.reference_name == receipt.name else 0
		invoice.insert().submit()
		receipt.reload()
		self.assertEqual(
			sorted((r.reference_doctype, r.allocated_amount) for r in receipt.references),
			[("Sales Invoice", 3000), ("Sales Order", 5000)],
		)
		self.assertEqual(self.due(), 12000)
		self.pay(7000, invoice)
		self.assertEqual(self.due(), 5000)
		second = make_sales_invoice(draft.name)
		second.set("advances", [])
		second.insert().submit()
		self.assertEqual(self.due(), 5000)
		self.pay(10000, second)
		self.assertEqual(self.due(), 0)
		self.ship(self.draft(self.order))
		self.assertEqual(self.due(), 5000)

	def test_unbilled_and_partly_invoiced_goods_include_tax_after_discount(self):
		tax_account = frappe.get_doc(
			dict(
				doctype="Account",
				company=self.company,
				account_name="_Statement Actual Tax",
				parent_account="Current Liabilities - _TC",
				account_type="Tax",
			)
		).insert()
		order = self.order_for_test(
			[
				dict(
					charge_type="On Net Total",
					account_head=tax_account.name,
					description="Actual tax",
					rate=10,
				)
			]
		)
		note = make_delivery_note(order.name)
		note.items[0].qty = 2
		note.apply_discount_on = "Net Total"
		note.additional_discount_percentage = 5
		note.insert()
		self.ship(note)
		self.assertEqual(note.grand_total, 20900)
		self.assertEqual(self.due(), 20900)
		inv = make_sales_invoice(note.name)
		inv.items[0].qty = 1
		inv.insert().submit()
		self.assertEqual(self.due(), 10450 + inv.grand_total)
		self.pay(450, order)
		self.assertEqual(self.due(), 10000 + inv.grand_total)

	def test_part_paid_combined_invoice_without_order_proof_is_unavailable_until_settled(self):
		other = self.order_for_test()
		self.pay(5000, self.order)
		one, two = self.ship(self.draft(self.order)), self.ship(self.draft(other))
		invoice = make_sales_invoice(two.name, target_doc=make_sales_invoice(one.name))
		invoice.set("advances", [])
		invoice.insert().submit()
		self.assertEqual(self.due(), 15000)
		self.pay(10000, invoice)
		self.assertIsNone(self.due())
		self.pay(10000, invoice)
		self.assertEqual(self.due(), 0)

	def test_returned_shipment_and_cancelled_draft_remove_only_their_own_obligation(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		first = self.ship(self.draft(self.order, 2))
		receipt = self.pay(5000, self.order)
		self.assertEqual(self.due(), 15000)
		ret = make_return_doc("Delivery Note", first.name)
		ret.items[0].qty = -1
		ret.insert().submit()
		self.assertEqual(self.due(), 5000)
		future = self.draft(self.order)
		general = self.pay(7000)
		self.apply(future, general, 4000)
		self.assertEqual(self.due(), 5000)
		future.delete()
		self.assertEqual(self.due(), 1000)
		receipt.cancel()
		self.assertEqual(self.due(), 6000)

	def test_sales_role_sees_its_customer_due_and_cannot_request_another_customer(self):
		self.ship(self.draft(self.order))
		self.pay(3000, self.order)
		user = frappe.get_doc(
			dict(
				doctype="User",
				email=f"actual-due-{frappe.generate_hash(length=6)}@example.test",
				first_name="Statement sales",
				send_welcome_email=0,
				roles=[dict(role="Sales User")],
			)
		).insert()
		other = frappe.get_doc(
			dict(doctype="Customer", customer_name="_Test Other Due Customer", customer_type="Individual")
		).insert()
		allowed_customer = self.customer
		self.customer = other.name
		self.ship(self.draft(self.order_for_test(), 2))
		self.customer = allowed_customer
		frappe.get_doc(
			dict(
				doctype="User Permission",
				user=user.name,
				allow="Customer",
				for_value=self.customer,
				apply_to_all_doctypes=1,
			)
		).insert()
		frappe.set_user(user.name)
		try:
			for language in ("zh", "es-MX"):
				with self.subTest(language=language):
					frappe.local.lang = language
					self.assertFalse(frappe.has_permission("Payment Entry", "read"))
					self.assertEqual(self.due(), 7000)
					allowed = statement_ledger.get_customer_balances(self.company, sort_by="actual_due")
					self.assertEqual((allowed["count"], allowed["totals"][0]["actual_due"]), (1, 7000))
					self.assertEqual([r["customer"] for r in allowed["rows"]], [self.customer])
					with self.assertRaises(frappe.PermissionError):
						customer_statement.preview_statement(
							self.company, other.name, "INR", self.today, self.today
						)
		finally:
			frappe.set_user("Administrator")

	def test_transferred_earmark_does_not_lock_the_remaining_order_receipt_on_a_settled_batch(self):
		draft = self.draft(self.order)
		receipt = self.pay(8000, self.order, allocated=3000)
		self.apply(draft, receipt, 2000)
		self.ship(draft)
		invoice = make_sales_invoice(draft.name)
		invoice.only_include_allocated_payments = 1
		invoice.set_advances()
		for row in invoice.advances:
			row.allocated_amount = 2000 if row.reference_name == receipt.name else 0
		invoice.insert().submit()
		self.pay(8000, invoice)
		self.assertEqual(self.due(), 0)
		self.ship(self.draft(self.order))
		self.assertEqual(self.due(), 7000)

	def test_legacy_credit_with_only_original_invoice_and_order_line_reopens_unbilled_goods(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		note = self.ship(self.draft(self.order, 2))
		invoice = make_sales_invoice(note.name).insert().submit()
		credit = make_return_doc("Sales Invoice", invoice.name)
		credit.update_stock = 0
		credit.update_billed_amount_in_delivery_note = 1
		credit.items[0].qty = -1
		credit.items[0].dn_detail = None
		credit.items[0].sales_invoice_item = None
		credit.insert().submit()
		credit.reload()
		self.assertEqual(
			(credit.return_against, credit.items[0].so_detail), (invoice.name, self.order.items[0].name)
		)
		self.assertFalse(credit.items[0].sales_invoice_item or credit.items[0].dn_detail)
		report = customer_statement.preview_statement(
			self.company, self.customer, "INR", self.today, self.today
		)
		self.assertEqual(
			(report["totals"]["outstanding"], report["totals"]["unbilled"], self.due()), (10000, 10000, 20000)
		)

	def test_list_and_detail_give_native_three_decimal_precision_separately_by_currency(self):
		previous = frappe.db.get_default("currency_precision")
		frappe.db.set_default("currency_precision", "3")
		self.addCleanup(lambda: frappe.db.set_default("currency_precision", previous))
		self.ship(self.draft(self.order))
		self.pay(3000, self.order)
		usd = self.order_for_test(currency="USD", rate=143.625, conversion_rate=80)
		note = self.draft(usd)
		self.ship(note)
		rows = statement_ledger.get_customer_balances(self.company, self.customer)["rows"]
		self.assertEqual(
			{r["currency"]: (r["actual_due"], r["precision"]) for r in rows},
			{"INR": (7000, 3), "USD": (143.625, 3)},
		)
		pages = [
			statement_ledger.get_customer_balances(
				self.company,
				self.customer,
				start=start,
				page_length=1,
				sort_by="actual_due",
				sort_order="asc",
			)
			for start in (0, 1)
		]
		self.assertEqual([p["rows"][0]["currency"] for p in pages], ["USD", "INR"])
		self.assertEqual(pages[0]["totals"], pages[1]["totals"])
		self.assertEqual(
			[(r["currency"], r["actual_due"], r["precision"]) for r in pages[0]["totals"]],
			[("INR", 7000, 3), ("USD", 143.625, 3)],
		)
		report = customer_statement.preview_statement(
			self.company, self.customer, "USD", self.today, self.today
		)
		self.assertEqual((report["totals"]["actual_due"], report["precision"]), (143.625, 3))

	def test_part_delivered_prebill_does_not_assume_which_lines_received_a_converted_order_advance(self):
		from erpnext.selling.doctype.sales_order.sales_order import make_sales_invoice as invoice_from_order

		self.ship(self.draft(self.order, 2))
		pe = self.pay(35000, self.order)
		invoice = invoice_from_order(self.order.name)
		invoice.only_include_allocated_payments = 1
		invoice.set_advances()
		for row in invoice.advances:
			row.allocated_amount = 20000 if row.reference_name == pe.name else 0
		invoice.insert().submit()
		self.assertEqual(invoice.outstanding_amount, 30000)
		self.assertIsNone(self.due())

	def test_order_refund_after_full_native_invoice_reconciliation_reopens_only_collected_cash(self):
		batch = self.ship(self.draft(self.order))
		pe = self.pay(3000, self.order)
		invoice = make_sales_invoice(batch.name)
		invoice.only_include_allocated_payments = 1
		invoice.set_advances()
		invoice.insert().submit()
		pe.reload()
		self.assertEqual(
			[(r.reference_doctype, r.allocated_amount) for r in pe.references], [("Sales Invoice", 3000)]
		)
		self.assertEqual(self.due(), 7000)
		self.pay(1000, self.order, refund=True)
		self.assertEqual(self.due(), 8000)


class TestUncertainActualDue(TestCase):
	def test_independent_charge_without_item_weights_does_not_blank_another_currency(self):
		from collections import defaultdict
		from datetime import date
		from unittest.mock import patch

		from crm_integration.crm_integration import statement_actual_due as due

		def row(name, note, amount):
			return frappe._dict(
				parent=note, name=name, stock_qty=1, net_amount=amount, against_sales_order="SO"
			)

		a, b, c = row("a", "A", 0), row("b", "A", 0), row("c", "C", 50)
		docs = {
			name: frappe._dict(name=name, currency=currency, grand_total=amount, conversion_rate=1)
			for name, currency, amount in [("A", "CNY", 20), ("C", "USD", 50)]
		}
		finance = dict(cutoff=date(2026, 1, 1), advance_uses=[], entries=[], payment_refs=[])
		books = defaultdict(statement_ledger._bucket)
		with patch.object(due, "_children", return_value=[]):
			result = due.actual_due(
				"Company",
				"Customer",
				finance,
				books,
				due.OrderFunding(),
				[],
				docs,
				[a, b, c],
				{},
				[],
				[(a, 1, {}), (b, 0, {}), (c, 1, {})],
				lambda c: 2,
			)
		self.assertEqual(result, {"CNY": None, "USD": 50})

	def test_legacy_tax_without_line_evidence_handles_equal_and_unequal_billing_ratios(self):
		from collections import defaultdict
		from datetime import date
		from unittest.mock import patch

		from crm_integration.crm_integration import statement_actual_due as due

		a, b = [
			frappe._dict(parent="DN", name=name, stock_qty=1, net_amount=100, against_sales_order="SO")
			for name in ("a", "b")
		]
		docs = {"DN": frappe._dict(name="DN", currency="CNY", grand_total=220, conversion_rate=1)}
		finance = dict(cutoff=date(2026, 1, 1), advance_uses=[], entries=[], payment_refs=[])
		for fractions, expected in [((1, 0), None), ((1, 1), 220), ((0.5, 0.5), 110)]:
			with self.subTest(fractions=fractions), patch.object(due, "_children", return_value=[]):
				from decimal import Decimal

				result = due.actual_due(
					"Company",
					"Customer",
					finance,
					defaultdict(statement_ledger._bucket),
					due.OrderFunding(),
					[],
					docs,
					[a, b],
					{},
					[],
					[(a, Decimal(str(fractions[0])), {}), (b, Decimal(str(fractions[1])), {})],
					lambda _cur: 2,
				)
				self.assertEqual(result["CNY"], expected)

	def test_order_journal_refund_excludes_only_amount_present_as_positive_receivable(self):
		from collections import defaultdict
		from datetime import date
		from decimal import Decimal

		from crm_integration.crm_integration import statement_actual_due as due

		for debit, expected in ((0, 100), (3, 100), (12, 102)):
			with self.subTest(journal_open=debit):
				book = defaultdict(statement_ledger._bucket)
				book["CNY"]["receivables"] = [
					dict(doctype=statement_ledger.SI, name="I", outstanding=100),
					dict(doctype=statement_ledger.JE, name="J", outstanding=debit),
				]
				funding = due.OrderFunding()
				je = (statement_ledger.JE, "J")
				funding.add("SO", "CNY", je, Decimal(-10))
				funding.limit_to_posted_cash(defaultdict(Decimal, {(je, "CNY"): Decimal(debit)}))
				finance = dict(cutoff=date(2026, 1, 1), advance_uses=[], entries=[], payment_refs=[])
				self.assertEqual(
					due.actual_due(
						"Company", "Customer", finance, book, funding, [], {}, [], {}, [], [], lambda cur: 2
					)["CNY"],
					expected,
				)

	def test_unidentified_credit_across_different_delivery_rows_marks_only_the_affected_currency(self):
		from datetime import date

		when = date(2026, 1, 1)
		notes = {
			name: frappe._dict(name=name, posting_date=when, currency=cur)
			for name, cur in [("D1", "USD"), ("D2", "USD"), ("D3", "CNY")]
		}
		dns = [
			frappe._dict(name=name + "-i", parent=name, stock_qty=1, net_amount=100, so_detail=line)
			for name, line in [("D1", "SO-I"), ("D2", "SO-I"), ("D3", "OTH")]
		]
		invoices = {
			"I": frappe._dict(name="I", posting_date=when, currency="USD"),
			"CR": frappe._dict(
				name="CR",
				posting_date=when,
				currency="USD",
				is_return=1,
				return_against="I",
				update_billed_amount_in_delivery_note=1,
			),
		}
		lines = [
			frappe._dict(name="s" + str(idx), parent="I", stock_qty=1, so_detail="SO-I", dn_detail=dn.name)
			for idx, dn in enumerate(dns[:2])
		]
		lines.append(frappe._dict(name="c", parent="CR", stock_qty=-1, so_detail="SO-I"))
		affected = set()
		statement_ledger._delivery_billing(notes, dns, invoices, lines, uncertain=affected)
		self.assertEqual(affected, {"USD"})

	def test_actual_item_tax_can_identify_the_gross_amount_of_one_unbilled_line(self):
		from collections import defaultdict
		from datetime import date
		from unittest.mock import patch

		from crm_integration.crm_integration import statement_actual_due as due

		items = [
			frappe._dict(name=name, parent="DN", stock_qty=1, net_amount=100, against_sales_order="SO")
			for name in ("a", "b")
		]
		doc = frappe._dict(name="DN", currency="CNY", grand_total=220, conversion_rate=1)

		def evidence(_doctype, _names, table, *args):
			if not _names:
				return []
			if table == "taxes":
				return [frappe._dict(name="VAT", parent="DN", tax_amount_after_discount_amount=20)]
			return [frappe._dict(parent="DN", tax_row="VAT", item_row="a", amount=20)]

		finance = dict(cutoff=date(2026, 1, 1), advance_uses=[], entries=[], payment_refs=[])
		with patch.object(due, "_children", side_effect=evidence):
			v = due.actual_due(
				"C",
				"P",
				finance,
				defaultdict(statement_ledger._bucket),
				due.OrderFunding(),
				[],
				{"DN": doc},
				items,
				{},
				[],
				[(items[0], 1, {}), (items[1], 0, {})],
				lambda cur: 2,
			)
			self.assertEqual(v, {"CNY": 120})
