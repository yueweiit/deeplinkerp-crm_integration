import json
from unittest import TestCase
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from crm_integration.crm_integration import customer_statement as api
from crm_integration.crm_integration.customer_statement import statement_period
from crm_integration.crm_integration.doctype.customer_account_statement.customer_account_statement import (
	encode_snapshot,
)
from crm_integration.crm_integration.statement_access import DOCTYPE
from crm_integration.crm_integration.statement_print import render_statement


class TestStatementContract(TestCase):
	def test_reviewed_data_compares_independent_of_dictionary_order(self):
		self.assertEqual(encode_snapshot({"a": 1, "b": []}), encode_snapshot({"b": [], "a": 1}))
		self.assertNotEqual(encode_snapshot({"amount": 0}), encode_snapshot({"amount": 1}))

	def test_missing_or_reversed_dates_rejected(self):
		for dates in [("", "2026-01-01"), ("2026-01-02", "2026-01-01")]:
			with self.subTest(dates=dates), self.assertRaises(frappe.ValidationError):
				statement_period(*dates)

	def test_customer_print_escapes_names_and_excludes_internal_notes(self):
		doc = frappe._dict(
			name="CS-01",
			customer="<Acme>",
			company="Example",
			currency="MXN",
			from_date="2026-01-01",
			to_date="2026-01-31",
			notes="internal-only",
			snapshot_json=json.dumps(
				{
					"receivables": [],
					"advances": [],
					"deliveries": [],
					"totals": {"outstanding": 100, "overdue": 50, "unbilled": 20, "advance": 0},
				}
			),
		)
		html = render_statement(doc, "es-MX")
		self.assertIn("&lt;Acme&gt;", html)
		self.assertIn("Cuentas por cobrar", html)
		self.assertIn("100.00", html)
		self.assertNotIn("internal-only", html)


class TestStatementLifecycle(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		# These tests exercise the real document lifecycle and permissions without installing an accounting chart.
		suffix = frappe.generate_hash(length=7)
		self.company, self.customer, self.currency = "CS Co " + suffix, "CS Customer " + suffix, "MXN"
		frappe.get_doc(
			dict(
				doctype="Company",
				name=self.company,
				company_name=self.company,
				abbr=suffix,
				country="Mexico",
				default_currency=self.currency,
			)
		).db_insert()
		frappe.get_doc(
			dict(doctype="Customer", name=self.customer, customer_name=self.customer, customer_type="Company")
		).db_insert()
		self.args = (self.company, self.customer, self.currency, "2026-01-01", "2026-01-31")
		self.amount = 70
		mock = patch(
			"crm_integration.crm_integration.statement_ledger.build_statement", side_effect=self._ledger
		)
		mock.start()
		self.addCleanup(mock.stop)

	def _ledger(self, company, customer, currency, from_date, to_date):
		return dict(
			company=company,
			customer=customer,
			currency=currency,
			from_date=str(from_date),
			to_date=str(to_date),
			totals=dict(outstanding=self.amount, overdue=10, unbilled=8, advance=5),
			receivables=[],
			advances=[],
			deliveries=[],
			transactions=[],
			orders=[],
		)

	def draft(self):
		return frappe._dict(api.save_draft(*self.args, "Internal margin")["document"])

	def test_frozen_issue_void_and_linked_reissue(self):
		first = self.draft()
		issued = frappe._dict(api.issue_statement(first.name, first.modified)["document"])
		self.assertEqual(issued.status, "Issued")
		self.amount = 99
		self.assertEqual(api.get_statement(first.name)["data"]["totals"]["outstanding"], 70)
		with self.assertRaises(frappe.ValidationError):
			api.void_statement(issued.name, issued.modified, "  ")
		void = frappe._dict(
			api.void_statement(issued.name, issued.modified, "Revised references")["document"]
		)
		replacement = frappe._dict(api.reissue_statement(void.name, void.modified)["document"])
		self.assertEqual((void.status, void.outstanding), ("Void", 70))
		self.assertEqual(
			(replacement.status, replacement.amended_from, replacement.outstanding), ("Draft", first.name, 99)
		)
		self.assertEqual(
			api.reissue_statement(void.name, void.modified)["document"]["name"], replacement.name
		)

	def test_stale_edits_and_new_financial_evidence_require_review(self):
		draft = self.draft()
		with self.assertRaises(frappe.TimestampMismatchError):
			api.delete_draft(draft.name, "old-version")
		self.amount = 71
		with self.assertRaises(frappe.ValidationError):
			api.issue_statement(draft.name, draft.modified)
		self.assertEqual(api.get_statement(draft.name)["document"]["status"], "Draft")
		new = api.save_draft(*self.args, name=draft.name, expected_version=draft.modified)["document"]
		self.assertEqual(new["outstanding"], 71)
		api.delete_draft(draft.name, new["modified"])
		self.assertFalse(frappe.db.exists(DOCTYPE, draft.name))

	def test_native_saves_recompute_amounts_and_cancel_preserves_source(self):
		draft = self.draft()
		doc = frappe.get_doc(DOCTYPE, draft.name)
		doc.outstanding, doc.snapshot_json, doc.status = 10000000, "{}", "Issued"
		doc.save()
		self.assertEqual((doc.status, doc.outstanding), ("Draft", 70))
		doc.submit()
		doc.snapshot_json, doc.outstanding, doc.void_reason = "{}", 1, "Correction"
		doc.cancel()
		self.assertEqual(doc.outstanding, 70)
		self.assertEqual(json.loads(doc.snapshot_json)["totals"]["outstanding"], 70)
		with self.assertRaises(frappe.ValidationError):
			doc.delete()

	def test_native_selling_sidebar_keeps_the_statement_next_to_sales_order(self):
		from crm_integration.setup import sync_statement_sidebar

		if frappe.db.exists("DocType", "Sidebar"):
			from frappe.desk.doctype.custom_sidebar.custom_sidebar import (
				get_resolved_sidebar_items,
				get_sidebar_layer,
			)

			if not frappe.db.exists("Sidebar", "Selling"):
				frappe.reload_doc("selling", "sidebar", "selling")

			def items():
				return get_resolved_sidebar_items("Selling")

			def stamp():
				return get_sidebar_layer(layer="site", module="Selling")["modified"]
		else:
			if not frappe.db.exists("Workspace Sidebar", "Selling"):
				frappe.get_doc(
					{
						"doctype": "Workspace Sidebar",
						"title": "Selling",
						"app": "erpnext",
						"items": [
							{
								"type": "Link",
								"label": "Sales Order",
								"link_type": "DocType",
								"link_to": "Sales Order",
							}
						],
					}
				).insert()

			def items():
				return frappe.get_doc("Workspace Sidebar", "Selling").items

			def stamp():
				return frappe.db.get_value("Workspace Sidebar", "Selling", "modified")

		def other_links(rows):
			return [
				(r.get("link_to"), r.get("label"), r.get("child"))
				for r in rows
				if r.get("link_to") != "customer-statements"
			]

		before = other_links(items())
		sync_statement_sidebar()
		rows = items()
		anchor = next(
			i for i, row in enumerate(rows) if row.get("link_to") == "Sales Order" and not row.get("child")
		)
		self.assertEqual(
			[i for i, row in enumerate(rows) if row.get("link_to") == "customer-statements"], [anchor + 1]
		)
		self.assertFalse(rows[anchor + 1].get("child"))
		self.assertEqual(other_links(rows), before)
		first_stamp = stamp()
		sync_statement_sidebar()
		self.assertEqual(stamp(), first_stamp)

	def test_list_search_count_and_company_customer_permissions(self):
		first, second = self.draft(), self.draft()
		results = api.list_statements(self.company, self.customer, "Draft", *self.args[-2:], page_length=1)
		self.assertEqual((len(results["items"]), results["total"]), (1, 2))
		self.assertEqual(api.list_statements(self.company, first.name)["items"][0].name, first.name)
		email = f"statement-{frappe.generate_hash(length=8)}@example.test"
		user = frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": "Statement",
				"send_welcome_email": 0,
				"roles": [{"role": "Sales User"}],
			}
		).insert()
		allowed_name = self.customer + " Allowed"
		allowed_customer = frappe.get_doc(
			dict(doctype="Customer", name=allowed_name, customer_name=allowed_name, customer_type="Company")
		)
		allowed_customer.db_insert()
		frappe.get_doc(
			{
				"doctype": "User Permission",
				"user": user.name,
				"allow": "Customer",
				"for_value": allowed_customer.name,
				"apply_to_all_doctypes": 1,
			}
		).insert()
		from frappe.share import add_docshare

		with self.assertRaises(frappe.PermissionError):
			add_docshare(DOCTYPE, first.name, user=email)
		with self.assertRaises(frappe.PermissionError):
			add_docshare(DOCTYPE, first.name, everyone=1)
		frappe.set_user(email)
		try:
			self.assertEqual(api.list_statements(self.company, first.name)["total"], 0)
			with self.assertRaises(frappe.PermissionError):
				api.get_statement(second.name)
			with self.assertRaises(frappe.PermissionError):
				api.save_draft(self.company, allowed_customer.name, *self.args[2:])
		finally:
			frappe.set_user("Administrator")
