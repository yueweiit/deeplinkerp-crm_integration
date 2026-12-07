"""Batch pricing, allocation ownership and final revalidation."""

import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import TestCase, skipUnless
from unittest.mock import patch
from uuid import uuid4

import frappe

from crm_integration.crm_integration import delivery_note, shipment_statement


def ensure_native_shipment_fixtures():
	"""Populate only the ERPNext master data used by the native accounting tests."""
	from erpnext.setup.setup_wizard.operations.install_fixtures import create_bank_account
	from erpnext.setup.setup_wizard.setup_wizard import setup_complete
	from frappe.tests.utils import make_test_objects
	from frappe.utils import getdate

	company, warehouse, bank = "_Test Company", "_Test Warehouse - _TC", "_Test Bank - _TC"
	records = (
		(
			"Price List",
			"Standard Selling",
			dict(price_list_name="Standard Selling", selling=1, currency="INR"),
		),
		("Warehouse", warehouse, dict(warehouse_name="_Test Warehouse", company=company)),
		(
			"Item",
			"_Test Item",
			dict(
				item_code="_Test Item",
				item_name="_Test Item",
				item_group="Products",
				stock_uom="Nos",
				is_stock_item=1,
				allow_negative_stock=1,
				valuation_rate=100,
				item_defaults=[dict(company=company, default_warehouse=warehouse)],
			),
		),
	)
	if (
		frappe.db.exists("Company", company)
		and frappe.db.exists("Account", bank)
		and all(frappe.db.exists(doctype, name) for doctype, name, _fields in records)
	):
		return
	# The native setup wizard localizes master names. Tests address the standard English chart.
	with patch.object(frappe.local, "lang", "en"):
		for hook in frappe.get_hooks("before_tests", app_name="erpnext"):
			frappe.get_attr(hook)()
		args = frappe._dict(
			country="India",
			currency="INR",
			company_name=company,
			company_abbr="_TC",
			fy_start_date=getdate().replace(month=1, day=1),
			fy_end_date=getdate().replace(month=12, day=31),
			chart_of_accounts="Standard",
			domain="Manufacturing",
			bank_account="_Test Bank",
		)
		if not frappe.db.exists("Company", company):
			setup_complete(args)
		if not frappe.db.exists("Account", bank):
			create_bank_account(args)
		for doctype, name, fields in records:
			if not frappe.db.exists(doctype, name):
				make_test_objects(f"Shipment Statement {doctype}", {doctype: [fields]}, commit=True)


class TestShipmentPolicy(TestCase):
	def note(self, **extra):
		values = dict(
			name="DN-1",
			currency="CNY",
			grand_total=40000,
			conversion_rate=1,
			company="A",
			customer="C",
			docstatus=0,
			items=[
				frappe._dict(
					name="I1",
					so_detail="S1",
					item_code="Goods",
					net_amount=40000,
					qty=4,
					against_sales_order="SO",
				)
			],
			precision=lambda _: 2,
		)
		return frappe._dict({**values, **extra})

	def test_current_batch_uses_native_gross_total(self):
		self.assertEqual(shipment_statement.shipment_values(self.note()), {"SO": 40000})

	def test_mixed_orders_keep_item_specific_taxes_and_rounding(self):
		doc = self.note(
			grand_total=223,
			items=[
				frappe._dict(name="I1", against_sales_order="A", net_amount=101, qty=1),
				frappe._dict(name="I2", against_sales_order="B", net_amount=102, qty=1),
			],
			item_wise_tax_details=[frappe._dict(item_row="I2", amount=20)],
		)
		self.assertEqual(shipment_statement.shipment_values(doc), {"A": 101, "B": 122})

	def test_invoiced_credit_schedule_with_partial_deposit(self):
		order = frappe._dict(
			transaction_date="2026-12-01",
			payment_schedule=[
				frappe._dict(payment_term="Deposit", due_date="2026-12-01", invoice_portion=30),
				frappe._dict(payment_term="Net 30", due_date="2026-12-31", invoice_portion=70),
			],
		)
		terms = shipment_statement.shipment_terms(order)
		self.assertEqual((terms.mode, terms.cash_percent, terms.source), ("Mixed", 30, "Sales Order"))

	def test_default_schedule_defers_to_customer_then_finance(self):
		order = frappe._dict(
			customer="C",
			transaction_date="2026-12-01",
			payment_schedule=[frappe._dict(due_date="2026-12-01", invoice_portion=100)],
		)
		with patch.object(shipment_statement, "get_payment_terms_template", return_value=None):
			self.assertIsNone(shipment_statement.shipment_terms(order).mode)
			self.assertEqual(shipment_statement.shipment_terms(order, "Credit").source, "Finance")

	def test_native_order_advances_are_used_once_and_legacy_shipments_take_precedence(self):
		pool = shipment_statement.receipt_coverage(
			{"PE1": 40000, "PE2": 20000}, {"PE1": 30000}, {"PE2": 10000}, historical=20000
		)
		self.assertEqual(pool.bound, {"PE2": 10000})
		self.assertEqual(pool.free, {})
		self.assertEqual(shipment_statement.receipt_coverage({"PE1": 30000}, {"PE1": 40000}, {}).free, {})

	def test_full_refund_consumes_receipt_before_even_a_previously_bound_batch(self):
		pool = shipment_statement.receipt_coverage({"PE": 100}, {}, {"PE": 100}, historical=100)
		self.assertEqual((pool.bound, pool.free), ({}, {}))

	def test_legacy_readiness_does_not_bypass_this_shipment(self):
		policy = shipment_statement
		with (
			patch.object(delivery_note, "is_crm_integration_enabled", return_value=True),
			patch.object(delivery_note, "is_delivery_note_marked_ready_to_deliver", return_value=True),
			patch.object(
				policy, "validate_shipment_submission", side_effect=frappe.ValidationError("unreleased")
			) as gate,
			self.assertRaisesRegex(frappe.ValidationError, "unreleased"),
		):
			delivery_note.validate_sales_order_deliverable_before_submit(self.note())
		gate.assert_called_once()

	def test_client_historical_replay_flag_cannot_bypass_finance(self):
		policy = shipment_statement
		doc = self.note(custom_crm_historical_replay=1, custom_crm_shipment_no="S", flags=frappe._dict())
		with (
			patch.object(
				frappe,
				"get_doc",
				return_value=frappe._dict(name="SO", company="A", customer="C", currency="CNY", docstatus=1),
			),
			patch.object(policy, "_facts", return_value=frappe._dict(released=False)),
			self.assertRaises(frappe.ValidationError),
		):
			policy.validate_shipment_submission(doc)

	def test_only_first_order_milestone_emits_callbacks(self):
		from crm_integration.crm_integration import sales_order as flow

		order = frappe._dict(name="SO-1", custom_process_status=flow.DELIVERABLE)
		with (
			patch.object(flow, "enqueue_sales_order_status_to_crm") as crm,
			patch.object(flow, "enqueue_mes_sales_order_status_callback") as mes,
		):
			flow.record_shipment_release_milestone(order)
			order.custom_process_status = "Partially Delivered"
			flow.record_shipment_release_milestone(order)
		crm.assert_not_called()
		mes.assert_not_called()


class TestNativeShipmentPayment(TestCase):
	@classmethod
	def setUpClass(cls):
		ensure_native_shipment_fixtures()

	def setUp(self):
		from frappe.utils import add_days, nowdate

		from crm_integration.crm_integration import shipment_statement

		self.api = shipment_statement
		self.point = "shipment_statement_native"
		frappe.db.savepoint(self.point)
		self.addCleanup(lambda: frappe.db.rollback(save_point=self.point))
		self.customer = (
			frappe.get_doc(
				dict(
					doctype="Customer",
					customer_name="_Test Shipment Statement Customer",
					customer_type="Individual",
				)
			)
			.insert()
			.name
		)
		self.order = frappe.get_doc(
			dict(
				doctype="Sales Order",
				customer=self.customer,
				company="_Test Company",
				currency="INR",
				transaction_date=nowdate(),
				delivery_date=add_days(nowdate(), 2),
				selling_price_list="Standard Selling",
				items=[dict(item_code="_Test Item", qty=10, rate=10000, warehouse="_Test Warehouse - _TC")],
			)
		).insert()
		self.order.submit()
		self.dn = self.draft(4)
		self.pe = frappe.get_doc(
			dict(
				doctype="Payment Entry",
				company=self.order.company,
				payment_type="Receive",
				party_type="Customer",
				party=self.customer,
				posting_date=nowdate(),
				paid_from="Debtors - _TC",
				paid_to="_Test Bank - _TC",
				paid_amount=60000,
				received_amount=60000,
				reference_date=nowdate(),
				reference_no="Shipment test",
			)
		).insert()
		self.pe.submit()

	def draft(self, qty):
		from erpnext.selling.doctype.sales_order.sales_order import make_delivery_note

		dn = make_delivery_note(self.order.name)
		dn.items[0].qty = qty
		dn.insert()
		return dn

	def test_partial_delivery_uses_native_reconciled_receipt_once(self):
		first = self.api.get_shipment_review(self.dn.name)
		self.assertEqual(first["shipment_amount"], 40000)
		self.assertFalse(first["released"])
		with self.assertRaises(frappe.ValidationError):
			self.api.release_shipment(self.dn.name, self.order.name, "Cash", first["version"])
		args = (self.dn.name, self.order.name, self.pe.name, 40000, first["version"])
		allocated = self.api.apply_shipment_advance(*args)
		self.assertEqual(self.api.apply_shipment_advance(*args)["version"], allocated["version"])
		self.pe.reload()
		self.order.reload()
		self.assertEqual(self.pe.unallocated_amount, 20000)
		self.assertEqual(self.order.advance_paid, 40000)
		self.assertEqual(
			[(r.reference_name, r.allocated_amount) for r in self.pe.references], [(self.order.name, 40000)]
		)
		from frappe.utils import nowdate

		from crm_integration.crm_integration.statement_ledger import build_statement

		report = build_statement(self.order.company, self.customer, self.order.currency, nowdate(), nowdate())
		advance = next(row for row in report["advances"] if row["name"] == self.pe.name)
		self.assertEqual(
			(advance["amount"], advance["available"], report["totals"]["advance"]), (60000, 20000, 20000)
		)
		self.assertEqual(
			advance["applications"],
			[dict(date=nowdate(), amount=40000, delivery_note=self.dn.name, sales_order=self.order.name)],
		)
		self.assertEqual(frappe.db.count("Customer Shipment Advance Use", {"delivery_note": self.dn.name}), 1)
		final = self.api.release_shipment(self.dn.name, self.order.name, "Cash", allocated["version"])
		self.assertTrue(final["released"])
		self.assertTrue(
			self.api.release_shipment(self.dn.name, self.order.name, "Cash", allocated["version"])["released"]
		)
		sibling = self.draft(6)
		self.assertEqual(self.api.get_shipment_review(sibling.name)["received_amount"], 0)
		with self.assertRaises(frappe.ValidationError):
			self.api.validate_shipment_submission(sibling)
		frappe.db.set_single_value("Stock Settings", "allow_negative_stock", 1)
		self.dn.reload()
		self.dn.submit()
		self.assertEqual(self.dn.docstatus, 1)
		self.assertEqual(self.api.get_shipment_review(sibling.name)["received_amount"], 0)

	def test_changed_goods_and_cancelled_receipt_invalidate_approval(self):
		version = self.api.get_shipment_review(self.dn.name)["version"]
		state = self.api.apply_shipment_advance(self.dn.name, self.order.name, self.pe.name, 40000, version)
		self.api.release_shipment(self.dn.name, self.order.name, "Cash", state["version"])
		self.dn.items[0].qty = 3
		self.dn.save()
		with self.assertRaises(frappe.ValidationError):
			self.api.validate_shipment_submission(self.dn)
		self.dn.items[0].qty = 4
		self.dn.save()
		self.pe.reload()
		self.pe.cancel()
		state = self.api.get_shipment_review(self.dn.name)
		self.assertFalse(state["released"])
		self.assertEqual(state["remaining_amount"], 40000)
		with self.assertRaises(frappe.ValidationError):
			self.api.validate_shipment_submission(self.dn)

	def test_crm_new_shipment_waits_with_saved_draft_and_no_stock_movement(self):
		data = delivery_note.pending_shipment_finance(self.dn, self.order, "CRM-TEST")
		self.assertEqual(data["status"], "pending_finance")
		self.assertEqual((data["name"], data["docstatus"], data["stock_updated"]), (self.dn.name, 0, False))
		version = self.api.get_shipment_review(self.dn.name)["version"]
		self.api.release_shipment(self.dn.name, self.order.name, "Credit", version)
		self.assertIsNone(delivery_note.pending_shipment_finance(self.dn, self.order, "CRM-TEST"))

	def test_removing_order_from_draft_returns_its_reservation_to_that_order(self):
		first = self.api.get_shipment_review(self.dn.name)
		self.api.apply_shipment_advance(self.dn.name, self.order.name, self.pe.name, 40000, first["version"])
		sibling = self.draft(4)
		self.assertEqual(self.api.get_shipment_review(sibling.name)["received_amount"], 0)
		self.dn.items[0].against_sales_order = None
		self.dn.items[0].so_detail = None
		self.dn.save()
		self.assertEqual(self.api.get_shipment_review(sibling.name)["received_amount"], 40000)

	def test_second_application_updates_same_native_reference(self):
		first = self.api.get_shipment_review(self.dn.name)
		initial = (self.dn.name, self.order.name, self.pe.name, 15000, first["version"])
		first = self.api.apply_shipment_advance(*initial)
		first = self.api.apply_shipment_advance(
			self.dn.name, self.order.name, self.pe.name, 25000, first["version"]
		)
		self.assertEqual(self.api.apply_shipment_advance(*initial)["version"], first["version"])
		self.assertEqual(frappe.db.count("Customer Shipment Advance Use", {"delivery_note": self.dn.name}), 2)
		self.pe.reload()
		self.assertEqual(
			[(r.reference_name, r.allocated_amount) for r in self.pe.references], [(self.order.name, 40000)]
		)
		self.assertEqual(first["allocations"], [{"payment_entry": self.pe.name, "amount": 40000}])

	def test_reconciles_native_separate_customer_advance_liability_account(self):
		from frappe.utils import nowdate

		account = frappe.get_doc(
			dict(
				doctype="Account",
				company=self.order.company,
				account_type="Payable",
				account_name="_Test Shipment Customer Advances",
				parent_account="Current Liabilities - _TC",
			)
		).insert()
		frappe.db.set_value(
			"Company",
			self.order.company,
			{
				"book_advance_payments_in_separate_party_account": 1,
				"default_advance_received_account": account.name,
			},
		)
		frappe.clear_document_cache("Company", self.order.company)
		pe = frappe.get_doc(
			dict(
				doctype="Payment Entry",
				company=self.order.company,
				party_type="Customer",
				party=self.customer,
				payment_type="Receive",
				paid_from=account.name,
				paid_to="_Test Bank - _TC",
				posting_date=nowdate(),
				reference_no="Separate advance",
				reference_date=nowdate(),
				paid_amount=40000,
				received_amount=40000,
			)
		).insert()
		pe.submit()
		self.assertTrue(pe.book_advance_payments_in_separate_party_account)
		first = self.api.get_shipment_review(self.dn.name)
		self.assertIn(pe.name, [r["payment_entry"] for r in first["advances"]])
		state = self.api.apply_shipment_advance(
			self.dn.name, self.order.name, pe.name, 40000, first["version"]
		)
		pe.reload()
		self.order.reload()
		self.assertEqual((pe.unallocated_amount, self.order.advance_paid), (0, 40000))
		self.assertTrue(
			self.api.release_shipment(self.dn.name, self.order.name, "Cash", state["version"])["released"]
		)

	def test_finance_capability_is_independent_of_reading(self):
		state = self.api.get_shipment_review(self.dn.name)
		with (
			patch.object(self.api, "has_shipment_permission", return_value=False),
			self.assertRaises(frappe.PermissionError),
		):
			self.api.release_shipment(self.dn.name, self.order.name, "Credit", state["version"])
		self.assertFalse(self.api.get_shipment_review(self.dn.name)["released"])

	def test_released_cash_batch_cannot_submit_after_native_refund(self):
		from frappe.utils import nowdate

		state = self.api.get_shipment_review(self.dn.name)
		state = self.api.apply_shipment_advance(
			self.dn.name, self.order.name, self.pe.name, 40000, state["version"]
		)
		self.assertTrue(
			self.api.release_shipment(self.dn.name, self.order.name, "Cash", state["version"])["released"]
		)
		refund = frappe.get_doc(
			dict(
				doctype="Payment Entry",
				company=self.order.company,
				payment_type="Pay",
				party_type="Customer",
				party=self.customer,
				posting_date=nowdate(),
				paid_from="_Test Bank - _TC",
				paid_to="Debtors - _TC",
				paid_amount=40000,
				received_amount=40000,
				reference_date=nowdate(),
				reference_no="Customer refund",
				references=[
					dict(
						reference_doctype="Sales Order",
						reference_name=self.order.name,
						allocated_amount=40000,
					)
				],
			)
		)
		refund.insert().submit()
		state = self.api.get_shipment_review(self.dn.name)
		self.assertEqual(state["remaining_amount"], 40000)
		self.assertFalse(state["released"])
		with self.assertRaises(frappe.ValidationError):
			self.dn.submit()

	def paid_invoice(self):
		from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry
		from erpnext.selling.doctype.sales_order.sales_order import make_sales_invoice
		from frappe.utils import nowdate

		invoice = make_sales_invoice(self.order.name)
		invoice.insert().submit()
		entry = get_payment_entry(
			"Sales Invoice", invoice.name, party_amount=40000, bank_account="_Test Bank - _TC"
		)
		entry.paid_amount = entry.received_amount = 40000
		entry.references[0].allocated_amount = 40000
		entry.reference_date = nowdate()
		entry.reference_no = "Prebilled customer installment"
		entry.insert().submit()
		self.order.reload()
		self.assertEqual(self.order.per_billed, 100)
		return invoice

	def test_invoice_first_receipt_funds_only_one_partial_shipment(self):
		self.paid_invoice()
		state = self.api.get_shipment_review(self.dn.name)
		self.assertEqual(state["received_amount"], 40000)
		self.assertTrue(
			self.api.release_shipment(self.dn.name, self.order.name, "Cash", state["version"])["released"]
		)
		self.assertEqual(self.api.get_shipment_review(self.draft(6).name)["received_amount"], 0)

	def test_confirmed_batch_partial_return_funds_replacement_before_refund(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		first = self.api.get_shipment_review(self.dn.name)
		state = self.api.apply_shipment_advance(
			self.dn.name, self.order.name, self.pe.name, 40000, first["version"]
		)
		self.api.release_shipment(self.dn.name, self.order.name, "Cash", state["version"])
		frappe.db.set_single_value("Stock Settings", "allow_negative_stock", 1)
		self.dn.reload().submit()
		returned = make_return_doc("Delivery Note", self.dn.name)
		returned.items[0].qty = -2
		returned.insert().submit()
		replacement = self.draft(2)
		view = self.api.get_shipment_review(replacement.name)
		self.assertEqual(view["received_amount"], 20000)
		self.assertTrue(
			self.api.release_shipment(replacement.name, self.order.name, "Cash", view["version"])["released"]
		)

	def test_unproven_partial_multi_order_invoice_cash_is_not_reused(self):
		caps = {"A": 40000, "B": 60000}
		parts = self.api._invoice_shares(caps, [("PE1", None, 50000)], 2)
		self.assertEqual(sum(parts["A"].values()), 0)
		self.assertEqual(sum(parts["B"].values()), 10000)
		full = self.api._invoice_shares(caps, [("PE1", None, 50000), ("PE2", None, 50000)], 2)
		self.assertEqual(full["A"], {"PE1": 40000})
		self.assertEqual(full["B"], {"PE1": 10000, "PE2": 50000})

	def test_cash_bound_against_invoice_is_revoked_by_native_credit_note_refund(self):
		from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry
		from erpnext.controllers.sales_and_purchase_return import make_return_doc
		from frappe.utils import nowdate

		invoice = self.paid_invoice()
		state = self.api.get_shipment_review(self.dn.name)
		self.api.release_shipment(self.dn.name, self.order.name, "Cash", state["version"])
		credit = make_return_doc("Sales Invoice", invoice.name)
		credit.items[0].qty = -4
		credit.update_outstanding_for_self = 1
		credit.insert().submit()
		refund = get_payment_entry("Sales Invoice", credit.name, bank_account="_Test Bank - _TC")
		refund.reference_date = nowdate()
		refund.reference_no = "Invoice refund"
		refund.insert().submit()
		self.assertEqual((refund.payment_type, refund.references[0].allocated_amount), ("Pay", -40000))
		state = self.api.get_shipment_review(self.dn.name)
		self.assertEqual((state["received_amount"], state["released"]), (0, False))
		with self.assertRaises(frappe.ValidationError):
			self.dn.submit()

	def test_native_contract_reserves_only_due_portion_for_legacy_shipment(self):
		from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry
		from frappe.utils import nowdate

		terms = []
		for days, percent in ((0, 30), (30, 70)):
			label = f"_Test Shipment Contract {days}"
			frappe.get_doc(
				dict(
					doctype="Payment Term",
					payment_term_name=label,
					invoice_portion=percent,
					due_date_based_on="Day(s) after invoice date",
					credit_days=days,
				)
			).insert()
			terms.append(
				dict(
					payment_term=label,
					invoice_portion=percent,
					due_date_based_on="Day(s) after invoice date",
					credit_days=days,
				)
			)
		template = frappe.get_doc(
			dict(doctype="Payment Terms Template", template_name="_Test Shipment Installments", terms=terms)
		).insert()
		self.order.db_set("payment_terms_template", template.name)
		frappe.db.set_single_value("Stock Settings", "allow_negative_stock", 1)
		with patch.object(self.api, "validate_shipment_submission"):
			self.dn.submit()  # An older submitted DN predates per-batch financial evidence.
		entry = get_payment_entry(
			"Sales Order", self.order.name, party_amount=24000, bank_account="_Test Bank - _TC"
		)
		entry.paid_amount = entry.received_amount = 24000
		entry.references[0].allocated_amount = 24000
		entry.reference_no = "Legacy order receipt"
		entry.reference_date = nowdate()
		entry.insert().submit()
		second = self.draft(4)
		state = self.api.get_shipment_review(second.name)
		self.assertEqual(
			(state["mode"], state["required_before_delivery"], state["received_amount"]),
			("Mixed", 12000, 12000),
		)
		self.assertTrue(
			self.api.release_shipment(second.name, self.order.name, expected_version=state["version"])[
				"released"
			]
		)

	def test_native_future_order_reconciliation_date_is_not_current_funding(self):
		from frappe.utils import add_days, nowdate

		first = self.api.get_shipment_review(self.dn.name)
		self.api.apply_shipment_advance(self.dn.name, self.order.name, self.pe.name, 40000, first["version"])
		self.pe.reload()
		self.pe.references[0].db_set("reconcile_effect_on", add_days(nowdate(), 2))
		self.assertEqual(self.api.get_shipment_review(self.dn.name)["received_amount"], 0)

	def test_sales_summary_hides_unreadable_receipt_but_retains_coverage(self):
		state = self.api.get_shipment_review(self.dn.name)
		self.api.apply_shipment_advance(self.dn.name, self.order.name, self.pe.name, 40000, state["version"])
		native = frappe.has_permission

		def sales_access(doctype, *args, **kwargs):
			return False if doctype == "Payment Entry" else native(doctype, *args, **kwargs)

		with patch.object(frappe, "has_permission", side_effect=sales_access):
			result = self.api.get_shipment_review(self.dn.name)
		self.assertEqual(
			(result["received_amount"], result["allocations"], result["advances"], result["can_apply"]),
			(40000, [], [], False),
		)

	def test_multi_order_invoice_refunds_respect_known_order_or_each_provable_minimum(self):
		paid = [("A-PE", "A", 40), ("B-PE", "B", 60)]
		known = self.api._invoice_shares({"A": 40, "B": 60}, [*paid, ("Refund", "B", -50)], 2)
		self.assertEqual((sum(known["A"].values()), sum(known["B"].values())), (40, 10))
		unknown = self.api._invoice_shares({"A": 40, "B": 60}, [*paid, ("Refund", None, -20)], 2)
		self.assertEqual((sum(unknown["A"].values()), sum(unknown["B"].values())), (20, 40))


@skipUnless(
	os.environ.get("RUN_SHIPMENT_STATEMENT_RACE") == "1",
	"Opt-in committed race fixtures on a disposable ERPNext test site",
)
class TestConcurrentShipmentRelease(TestCase):
	def setUp(self):
		self.site, self.sites = frappe.local.site, os.path.abspath(frappe.local.sites_path)
		if not frappe.conf.allow_tests or "test" not in self.site:
			self.skipTest("Committed concurrency fixtures require a disposable test site")
		ensure_native_shipment_fixtures()
		self.key = f"Shipment race {uuid4().hex[:12]}"
		self.customer = frappe.get_doc(
			dict(doctype="Customer", customer_name=self.key, customer_type="Individual")
		).insert()

	def make_order(self):
		from frappe.utils import add_days, nowdate

		return (
			frappe.get_doc(
				dict(
					doctype="Sales Order",
					customer=self.customer.name,
					company="_Test Company",
					currency="INR",
					transaction_date=nowdate(),
					delivery_date=add_days(nowdate(), 2),
					selling_price_list="Standard Selling",
					items=[
						dict(item_code="_Test Item", qty=10, rate=10000, warehouse="_Test Warehouse - _TC")
					],
				)
			)
			.insert()
			.submit()
		)

	def make_receipt(self, order, *, general):
		from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry
		from frappe.utils import nowdate

		entry = get_payment_entry(
			"Sales Order", order.name, party_amount=40000, bank_account="_Test Bank - _TC"
		)
		entry.paid_amount = entry.received_amount = entry.references[0].allocated_amount = 40000
		if general:
			entry.set("references", [])
		entry.reference_date, entry.reference_no = nowdate(), self.key
		return entry.insert().submit()

	def preview(self, order):
		from erpnext.selling.doctype.sales_order.sales_order import make_delivery_note

		dn = make_delivery_note(order.name)
		dn.items[0].qty = 4
		dn.insert()
		return dn.name, order.name, shipment_statement.get_shipment_review(dn.name)["version"]

	def race(self, previews, action):
		frappe.db.commit()
		barrier = Barrier(2, timeout=15)

		def worker(batch):
			frappe.init(site=self.site, sites_path=self.sites)
			frappe.connect()
			frappe.set_user("Administrator")
			try:
				barrier.wait()
				action(*batch)
				frappe.db.commit()
				return batch, True
			except (frappe.TimestampMismatchError, frappe.ValidationError):
				frappe.db.rollback()
				return batch, False
			finally:
				frappe.destroy()

		with ThreadPoolExecutor(max_workers=2) as workers:
			results = list(workers.map(worker, previews))
		self.assertEqual(sum(accepted for _, accepted in results), 1)
		return next(batch for batch, accepted in results if accepted)

	def test_two_connections_cannot_consume_same_order_cash(self):
		order = self.make_order()
		self.make_receipt(order, general=False)
		previews = [self.preview(order), self.preview(order)]

		def release(dn, so, version):
			return shipment_statement.release_shipment(dn, so, "Cash", version)

		winner = self.race(previews, release)
		self.assertTrue(release(*winner)["released"])
		self.assertEqual(
			frappe.db.count(
				shipment_statement.REVIEW, {"sales_order": order.name, "review_status": "Released"}
			),
			1,
		)

	def test_two_orders_racing_for_general_receipt_only_allocate_once(self):
		one, two = self.make_order(), self.make_order()
		payment = self.make_receipt(one, general=True)
		previews = [self.preview(one), self.preview(two)]

		def apply(dn, so, version):
			return shipment_statement.apply_shipment_advance(dn, so, payment.name, 40000, version)

		winner = self.race(previews, apply)
		self.assertEqual(apply(*winner)["received_amount"], 40000)
		payment.reload()
		self.assertEqual(payment.unallocated_amount, 0)
		self.assertEqual(
			[(r.reference_name, r.allocated_amount) for r in payment.references], [(winner[1], 40000)]
		)
		self.assertEqual(frappe.db.count("Customer Shipment Advance Use", {"payment_entry": payment.name}), 1)
