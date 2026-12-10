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
	def test_selling_menu_preserves_filtered_orders_and_named_statement_shortcuts(self):
		from crm_integration.setup import _statement_sidebar_items

		order = dict(type="Link", link_type="DocType", link_to="Sales Order", label="Sales Order")
		filtered = dict(order, filters='{"status":"On Hold"}', label="Orders on hold")
		page = dict(type="Link", link_type="Page", link_to="customer-statements")
		shortcut = dict(page, route="balance/Company/Customer/MXN", label="Issued", hidden=1)
		named = dict(page, key="team-overview", label="Team overview")
		rows = [filtered, shortcut, order, named]
		result = _statement_sidebar_items(rows, site_layer=True)
		self.assertEqual(result[:3] + result[4:], rows)
		self.assertEqual(
			result[3], dict(page, icon="book-open", label="Customer Statements", child=0, added=1)
		)
		self.assertIsNone(_statement_sidebar_items(result, site_layer=True))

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

	def test_legacy_menu_in_developer_mode_updates_only_the_site(self):
		if frappe.db.exists("DocType", "Sidebar"):
			self.skipTest("This Desk uses the site sidebar layer")
		from frappe.desk.doctype.workspace_sidebar import workspace_sidebar

		from crm_integration.setup import sync_statement_sidebar

		if not frappe.db.exists("Workspace Sidebar", "Selling"):
			order = dict(type="Link", label="Sales Order", link_type="DocType", link_to="Sales Order")
			frappe.get_doc(dict(doctype="Workspace Sidebar", title="Selling", items=[order])).insert()
		frappe.db.set_value("Workspace Sidebar", "Selling", {"standard": 1, "app": "erpnext"})
		filters = dict(
			parent="Selling",
			parenttype="Workspace Sidebar",
			parentfield="items",
			link_type="Page",
			link_to="customer-statements",
		)
		frappe.db.delete("Workspace Sidebar Item", filters)
		frappe.clear_document_cache("Workspace Sidebar", "Selling")
		with (
			patch.dict(frappe.conf, developer_mode=1),
			patch.dict(frappe.flags, in_import=False),
			patch.object(
				workspace_sidebar,
				"create_directory_on_app_path",
				side_effect=AssertionError("Core menu export"),
			),
		):
			sync_statement_sidebar()
			self.assertFalse(frappe.flags.in_import)
			self.assertTrue(frappe.db.exists("Workspace Sidebar Item", filters))

	def test_site_menu_upgrade_preserves_custom_labels_hidden_links_and_personal_arrangement(self):
		if not frappe.db.exists("DocType", "Sidebar"):
			self.skipTest("This Desk stores the Selling menu in Workspace Sidebar")
		from frappe.desk.doctype.custom_sidebar.custom_sidebar import get_sidebar_layer, save_site_sidebar

		from crm_integration.setup import sync_statement_sidebar

		def layer(level="site"):
			return get_sidebar_layer(layer=level, module="Selling")

		def custom_rows():
			with patch.object(frappe.local, "lang", ""):
				return [
					row
					for row in layer()["items"]
					if row.get("link_to") != "customer-statements" or row.get("route")
				]

		if not frappe.db.exists("Sidebar", "Selling"):
			frappe.reload_doc("selling", "sidebar", "selling")
		with patch.object(frappe.local, "lang", ""):
			state = layer()
			rows = [row for row in state["items"] if row.get("link_to") != "customer-statements"]
			rows.insert(
				0,
				dict(
					type="Link",
					link_type="Page",
					link_to="customer-statements",
					label="Sales Invoice",
					route="balance/Company/Customer/MXN",
					hidden=1,
					added=1,
				),
			)
			save_site_sidebar(module="Selling", items=rows, modified=state["modified"])
		original = custom_rows()
		self.assertEqual((original[0]["label"], original[0]["hidden"]), ("Sales Invoice", 1))
		user_version = layer("user")["modified"]
		for language in ("zh", "es"):
			with patch.object(frappe.local, "lang", language):
				sync_statement_sidebar()
				self.assertEqual(frappe.local.lang, language)
				stamp = layer()["modified"]
				sync_statement_sidebar()
				self.assertEqual(layer()["modified"], stamp)
				self.assertEqual(layer("user")["modified"], user_version)
			self.assertEqual(custom_rows(), original)

	def test_sorted_saved_statement_totals_cover_filtered_documents_beyond_the_page(self):
		previous = frappe.db.get_default("currency_precision")
		frappe.db.set_default("currency_precision", "3")
		self.addCleanup(frappe.db.set_default, "currency_precision", previous)
		self.amount = 30
		low = self.draft()
		self.amount = 70
		high = self.draft()
		self.amount = 21.234
		other = api.save_draft(self.company, self.customer, "USD", *self.args[-2:])["document"]
		self.amount = 400
		voided = self.draft()
		issued = api.issue_statement(voided.name, voided.modified)["document"]
		api.void_statement(voided.name, issued["modified"], "Superseded")

		def page(start=0):
			return api.list_statements(
				self.company,
				self.customer,
				"Draft",
				*self.args[-2:],
				start=start,
				page_length=1,
				sort_by="outstanding",
				sort_order="desc",
			)

		first, second, third = page(), page(1), page(2)
		self.assertEqual(
			[item["items"][0].name for item in (first, second, third)], [high.name, low.name, other["name"]]
		)
		self.assertEqual(first["total"], 3)
		self.assertEqual(first["totals"], second["totals"])
		self.assertEqual(
			[
				(r["currency"], r["outstanding"], r["overdue"], r["unbilled"], r["advance"])
				for r in first["totals"]
			],
			[("MXN", 100, 20, 16, 10), ("USD", 21.234, 10, 8, 5)],
		)
		self.assertEqual((third["items"][0].outstanding, third["items"][0].precision), (21.234, 3))
		for row in first["totals"]:
			self.assertEqual(
				row["precision"],
				frappe.get_precision("Sales Invoice", "grand_total", currency=row["currency"]),
			)
		match = api.list_statements(self.company, query=high.name, status="Draft")
		self.assertEqual((match["total"], match["totals"][0]["outstanding"]), (1, 70))
		for bad in (dict(sort_by="owner"), dict(sort_order="sideways"), dict(sort_by=["currency"])):
			with self.subTest(bad=bad), self.assertRaises(frappe.ValidationError):
				api.list_statements(self.company, **bad)

	def test_frozen_unknowns_sort_last_and_affect_only_their_own_currency_and_amount(self):
		def issue(currency="MXN", **amounts):
			args = (self.company, self.customer, currency, *self.args[-2:])
			data = self._ledger(*args)
			data["totals"].update(amounts)
			with patch("crm_integration.crm_integration.statement_ledger.build_statement", return_value=data):
				draft = frappe._dict(api.save_draft(*args)["document"])
				return frappe._dict(api.issue_statement(draft.name, draft.modified)["document"])

		unknown = issue(unbilled=None, advance=None)
		zero = issue(unbilled=0)
		credit = issue(unbilled=-3)
		legacy = issue(unbilled=4)
		dollars = issue("USD", unbilled=7)
		self.assertEqual(frappe.db.get_value(DOCTYPE, unknown.name, "unbilled"), 0)
		self.assertIsNone(api.get_statement(unknown.name)["data"]["totals"]["unbilled"])
		legacy_data = api.get_statement(legacy.name)["data"]
		del legacy_data["totals"]["unbilled"]
		frappe.db.set_value(DOCTYPE, legacy.name, "snapshot_json", encode_snapshot(legacy_data))

		for direction, expected in (
			("asc", [credit, zero, legacy, dollars, unknown]),
			("desc", [dollars, legacy, zero, credit, unknown]),
		):
			pages = [
				api.list_statements(
					self.company,
					self.customer,
					"Issued",
					start=start,
					page_length=2,
					sort_by="unbilled",
					sort_order=direction,
				)
				for start in (0, 2, 4)
			]
			rows = [row for page in pages for row in page["items"]]
			self.assertEqual([row.name for row in rows], [doc.name for doc in expected])
			self.assertEqual((rows[-1].unbilled, rows[-1].advance), (None, None))
			self.assertNotIn("snapshot_json", rows[-1])
			self.assertEqual(next(row.unbilled for row in rows if row.name == legacy.name), 4)
			self.assertTrue(
				all(page["total"] == 5 and page["totals"] == pages[0]["totals"] for page in pages)
			)
			pesos, usd = pages[0]["totals"]
			self.assertEqual((pesos["outstanding"], pesos["unbilled"], pesos["advance"]), (280, None, None))
			self.assertEqual((usd["outstanding"], usd["unbilled"], usd["advance"]), (70, 7, 5))

	def test_masked_archive_values_do_not_participate_in_totals_or_sorting(self):
		self.draft()
		meta = frappe.get_meta(DOCTYPE)
		for field, query_field in (
			("advance", "advance"),
			("snapshot_json", "outstanding"),
			("customer", "customer"),
			("currency", "modified"),
		):
			masked = [frappe._dict(fieldname=field, fieldtype=meta.get_field(field).fieldtype)]
			with self.subTest(field=field), patch.object(meta, "get_masked_fields", return_value=masked):
				with self.assertRaises(frappe.PermissionError):
					api.list_statements(self.company, sort_by=query_field)
				if field in ("advance", "snapshot_json"):
					result = api.list_statements(self.company)
					check = ("advance",) if field == "advance" else api.AMOUNTS
					for key in check:
						self.assertIsNone(result["items"][0][key])
						self.assertIsNone(result["totals"][0][key])
					if field == "advance":
						self.assertEqual(result["totals"][0]["outstanding"], self.amount)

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
			blocked = api.list_statements(self.company, first.name)
			self.assertEqual((blocked["total"], blocked["totals"]), (0, []))
			with self.assertRaises(frappe.PermissionError):
				api.get_statement(second.name)
			with self.assertRaises(frappe.PermissionError):
				api.save_draft(self.company, allowed_customer.name, *self.args[2:])
		finally:
			frappe.set_user("Administrator")
