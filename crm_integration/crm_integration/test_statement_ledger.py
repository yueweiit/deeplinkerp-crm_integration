from datetime import date
from unittest import TestCase
from unittest.mock import patch

import frappe

from crm_integration.crm_integration import statement_ledger as ledger

D = frappe._dict
JAN = date(2026, 1, 1)
FEB = date(2026, 2, 1)
MAR = date(2026, 3, 1)


def bill(name, currency="USD", rate=20, amount=100, **values):
	return D(
		dict(
			dict(
				name=name,
				posting_date=JAN,
				due_date=FEB,
				currency=currency,
				conversion_rate=rate,
				grand_total=amount,
				rounding_adjustment=0,
				party_account_currency="MXN",
				is_return=0,
			),
			**values,
		)
	)


def ple(dt, name, against_dt, against, amount, when=JAN, currency="MXN"):
	return D(
		voucher_type=dt,
		voucher_no=name,
		against_voucher_type=against_dt,
		against_voucher_no=against,
		posting_date=when,
		amount_in_account_currency=amount,
		amount=amount,
		account_currency=currency,
		account=currency + " AR",
	)


def financial(invoices, entries, **kwargs):
	sources = {(ledger.SI, row.name): row for row in invoices}
	sources[(ledger.SO, "SO")] = D(transaction_date=JAN)
	sources.update(kwargs.pop("sources", {}))
	return ledger._financial_rows(entries, sources, "MXN", MAR, **kwargs)


class TestStatementLedger(TestCase):
	def test_activity_filter_pages_after_all_five_balances(self):
		def select(doctype, **options):
			if doctype == "Customer":
				return [D(name=c, customer_name=c) for c in "ABCDE"]
			if doctype == ledger.SO:
				return [D(customer=c, currency="MXN") for c in "ABCDE"]
			return []

		def book(_company, party, _cutoff):
			bucket = ledger._bucket()
			if party == "B":
				bucket["actual_due"] = None
			if party == "D":
				bucket["receivables"].append(dict(outstanding=-2, due_date=None, name="J"))
			return {"MXN": bucket}, {}, {}, lambda _currency: 2

		with (
			patch.object(ledger, "require_context"),
			patch.object(ledger, "get_user_permissions", return_value={}),
			patch.object(frappe, "get_list", side_effect=select),
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(ledger, "_book", side_effect=book),
		):
			first = ledger.get_customer_balances("MX", page_length=1, only_with_activity="1")
			last = ledger.get_customer_balances(
				"MX", start=first["next_start"], page_length=1, only_with_activity=1
			)
			all_rows = ledger.get_customer_balances("MX", only_with_activity="0")
		self.assertEqual([r["customer"] for r in first["rows"] + last["rows"]], ["B", "D"])
		self.assertTrue(first["has_more"])
		self.assertFalse(last["has_more"])
		self.assertEqual([r["customer"] for r in all_rows["rows"]], list("ABCDE"))

	def test_filtered_totals_and_sorting_cover_all_visible_currencies_and_pages(self):
		# actual_due, outstanding, overdue, unbilled, advance
		values = {
			("A", "MXN"): (20, 12.004, 3, 8, 0),
			("B", "MXN"): (20, 15.004, 4, 5, 1),
			("B", "USD"): (143.625, 101.125, 9, 42.5, 0),
			("C", "MXN"): (None, -2, 0, None, 4),
			("D", "USD"): (900, 900, 900, 900, 900),
			("E", "MXN"): (0, 0, 0, 0, 0),
		}
		names = dict(A="Zulu", B="Alpha", C="Beta", D="Denied", E="Zero")

		def select(doctype, **options):
			if doctype == "Customer":
				return [D(name=k, customer_name=v) for k, v in names.items()]
			if doctype == ledger.SO:
				return [
					D(customer=k, currency=c) for k, c in values if options["filters"].get("currency", c) == c
				]
			return []

		def check(_company, party=None):
			if party == "D":
				raise frappe.PermissionError

		def book(_company, party, _cutoff):
			self.assertNotEqual(party, "D")
			financial, deliveries = {}, {}
			for (customer, cur), (due, out, over, unbilled, advance) in values.items():
				if customer != party:
					continue
				bucket = ledger._bucket()
				bucket.update(actual_due=due, overdue=over, unbilled_unavailable=unbilled is None)
				bucket["receivables"] = [dict(name="I", due_date=None, outstanding=out)]
				bucket["advances"] = [dict(available=advance)]
				financial[cur] = bucket
				deliveries[cur] = [dict(amount=unbilled or 0)]
			return financial, deliveries, {}, lambda cur: 3 if cur == "USD" else 2

		with (
			patch.object(ledger, "require_context", side_effect=check),
			patch.object(ledger, "get_user_permissions", return_value={}),
			patch.object(frappe, "get_list", side_effect=select),
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(ledger, "_book", side_effect=book) as fetch,
			patch.object(ledger, "_precision", return_value=lambda cur: 3 if cur == "USD" else 2),
		):

			def query(**args):
				return ledger.get_customer_balances("MX", only_with_activity=1, **args)

			one = query(sort_by="actual_due", sort_order="desc", page_length=2)
			self.assertEqual(fetch.call_count, 4)
			two = query(sort_by="actual_due", sort_order="desc", page_length=2, start=one["next_start"])
			ascending = query(sort_by="actual_due", sort_order="asc")
			label = query(sort_by="customer_name", sort_order="asc")
			pesos = query(currency="MXN", sort_by="outstanding", sort_order="desc")
			for bad in (dict(sort_by="customer"), dict(sort_order="sideways")):
				with self.subTest(bad=bad), self.assertRaises(frappe.ValidationError):
					query(**bad)
		self.assertEqual(
			[(r["customer"], r["currency"]) for r in one["rows"] + two["rows"]],
			[("B", "USD"), ("A", "MXN"), ("B", "MXN"), ("C", "MXN")],
		)
		self.assertEqual([r["customer"] for r in ascending["rows"]], ["A", "B", "B", "C"])
		self.assertEqual([r["customer"] for r in label["rows"]], ["B", "B", "C", "A"])
		self.assertEqual([r["customer"] for r in pesos["rows"]], ["B", "A", "C"])
		self.assertEqual([r["outstanding"] for r in pesos["rows"]], [15.004, 12.004, -2])
		self.assertEqual(
			one["totals"],
			[
				dict(
					currency="MXN",
					precision=2,
					actual_due=None,
					outstanding=25.01,
					overdue=7,
					unbilled=None,
					advance=5,
				),
				dict(
					currency="USD",
					precision=3,
					actual_due=143.625,
					outstanding=101.125,
					overdue=9,
					unbilled=42.5,
					advance=0,
				),
			],
		)
		self.assertEqual(two["totals"], one["totals"])
		self.assertEqual(pesos["totals"], one["totals"][:1])
		self.assertEqual((one["count"], pesos["count"], two["has_more"]), (4, 3, False))

	def test_as_of_ledger_converts_foreign_invoice_once_and_splits_settled_terms(self):
		si, pe = "Sales Invoice", "Payment Entry"
		payments = {(pe, "PE"): D(name="PE", posting_date=FEB, payment_type="Receive")}
		terms = [
			D(parent="INV", payment_term="First", due_date=FEB, payment_amount=40),
			D(parent="INV", payment_term="Second", due_date=MAR, payment_amount=60),
		]
		refs = [
			D(
				parent="PE",
				reference_doctype=si,
				reference_name="INV",
				payment_term="Second",
				allocated_amount=400,
			)
		]
		rows = financial(
			[bill("INV")],
			[ple(si, "INV", si, "INV", 2000), ple(pe, "PE", si, "INV", -400, FEB)],
			sources=payments,
			schedules=terms,
			payment_refs=refs,
		)
		self.assertEqual(
			[(r["due_date"], r["outstanding"]) for r in rows["USD"]["receivables"]],
			[(FEB.isoformat(), 40), (MAR.isoformat(), 40)],
		)
		self.assertEqual(rows["USD"]["overdue"], 40)
		self.assertEqual(rows["USD"]["transactions"][-1]["amount"], -20)

	def test_credit_notes_refunds_and_receipts_allocated_to_orders_stay_distinct(self):
		si, pe = "Sales Invoice", "Payment Entry"
		inv = bill("I", "MXN", 1)
		credit = bill("CR", "MXN", 1, -30, is_return=1, return_against="I")
		standalone = bill("NOTE", "MXN", 1, -7, is_return=1, update_outstanding_for_self=1)
		sources = {
			(pe, p): D(name=p, posting_date=JAN, payment_type=k) for p, k in (("R", "Receive"), ("RF", "Pay"))
		}
		rows = financial(
			[inv, credit, standalone],
			[
				ple(si, "I", si, "I", 100),
				ple(si, "CR", si, "I", -30),
				ple(pe, "RF", si, "CR", 10),
				ple(si, "NOTE", si, "NOTE", -7),
				ple(pe, "R", si, "I", -25),
				ple(pe, "R", pe, "R", -75),
			],
			sources=sources,
			payment_refs=[
				D(parent="R", reference_doctype="Sales Order", reference_name="SO", allocated_amount=35)
			],
		)
		self.assertEqual(
			{r["name"]: r["outstanding"] for r in rows["MXN"]["receivables"]}, {"I": 55, "NOTE": -7}
		)
		self.assertEqual(
			[(r["name"], r["amount"], r["allocated"], r["available"]) for r in rows["MXN"]["advances"]],
			[("R", 100, 60, 40)],
		)

	def test_prepaid_future_invoice_is_available_but_original_order_reservation_is_not(self):
		si, pe = "Sales Invoice", "Payment Entry"
		later = bill("NEXT", posting_date=date(2026, 5, 1))
		sources = {(pe, p): D(name=p, posting_date=JAN, payment_type="Receive") for p in ("CASH", "BOOKED")}
		refs = [
			D(
				parent="BOOKED",
				reference_doctype=si,
				reference_name="NEXT",
				allocated_amount=10,
				advance_voucher_type="Sales Order",
				advance_voucher_no="SO",
			)
		]
		rows = financial(
			[later],
			[ple(pe, "CASH", si, "NEXT", -20), ple(pe, "BOOKED", si, "NEXT", -10)],
			sources=sources,
			payment_refs=refs,
		)
		self.assertEqual([(r["name"], r["available"]) for r in rows["MXN"]["advances"]], [("CASH", 20)])
		self.assertFalse(rows.get("USD", {}).get("receivables"))

	def test_delivery_refs_returns_and_order_fifo_count_only_remaining_quantities(self):
		notes = {
			n: D(name=n, posting_date=d, is_return=ret, currency=currency)
			for n, d, ret, currency in (
				("D1", JAN, 0, "USD"),
				("D2", FEB, 0, "USD"),
				("RET", FEB, 1, "USD"),
				("UNLINKED", FEB, 0, "MXN"),
			)
		}

		def item(name, parent, qty, net, **kwargs):
			return D(name=name, parent=parent, stock_qty=qty, net_amount=net, **kwargs)

		delivery_items = [
			item("a", "D1", 10, 100, so_detail="so-i", against_sales_order="SO"),
			item("b", "D2", 10, 200, so_detail="so-i", against_sales_order="SO"),
			item("r", "RET", -2, -20, dn_detail="a"),
			item("x", "UNLINKED", 1, 50),
		]
		invoices = {
			n: bill(n, update_billed_amount_in_delivery_note=1, is_return=n == "CR")
			for n in ("S1", "S2", "CR", "S3")
		}
		invoice_items = [
			item("s1", "S1", 4, 35, dn_detail="a"),
			item("s2", "S2", 7, 100, so_detail="so-i"),
			item("sc", "CR", -1, -10, dn_detail="r"),
			item("unrelated", "S3", 99, 999),
		]
		rows = ledger._unbilled_rows(notes, delivery_items, invoices, invoice_items, {"SO"})
		self.assertEqual([(r["name"], r["amount"]) for r in rows["USD"]], [("D2", 160)])
		self.assertEqual([(r["name"], r["amount"]) for r in rows["MXN"]], [("UNLINKED", 50)])

	def test_invoice_first_shipment_is_allocated_once_and_stock_invoices_do_not_consume_other_notes(self):
		notes = {"D": D(name="D", currency="USD", posting_date=JAN)}
		invoice = {"ADV": bill("ADV"), "WITH-STOCK": bill("WITH-STOCK", update_stock=1)}
		details = [
			D(name="dn1", parent="D", so_detail="item", si_detail="advi", stock_qty=3, net_amount=30),
			D(name="dn2", parent="D", so_detail="item", stock_qty=8, net_amount=80),
		]
		sales = [
			D(name="advi", parent="ADV", so_detail="item", stock_qty=5),
			D(name="stock", parent="WITH-STOCK", so_detail="item", stock_qty=8),
		]
		self.assertEqual(ledger._unbilled_rows(notes, details, invoice, sales, set())["USD"][0]["amount"], 60)

	def test_restricted_parent_and_missing_exchange_rate_fail_closed(self):
		with (
			patch.object(ledger, "_require_fields"),
			patch.object(frappe, "get_list", return_value=[]),
			patch.object(frappe.db, "count", return_value=1),
		):
			with self.assertRaises(frappe.PermissionError):
				ledger._read_parents("Sales Invoice", {"company": "A", "customer": "C"}, ["name", "currency"])
		with self.assertRaises(frappe.ValidationError):
			financial([bill("I", rate=0)], [ple("Sales Invoice", "I", "Sales Invoice", "I", 55)])

	def test_journal_advance_already_applied_to_invoice_does_not_turn_an_unrelated_credit_into_cash(self):
		je, si = ledger.JE, ledger.SI
		journal = {(je, "J"): D(name="J", posting_date=JAN)}
		lines = [
			D(
				parent="J",
				is_advance="Yes",
				account_currency="MXN",
				credit_in_account_currency=20,
				reference_type=si,
				reference_name="I",
			),
			D(parent="J", is_advance="No", account_currency="MXN", credit_in_account_currency=10),
		]
		rows = financial(
			[bill("I", "MXN", 1)],
			[ple(si, "I", si, "I", 100), ple(je, "J", si, "I", -20), ple(je, "J", je, "J", -10)],
			sources=journal,
			journal_lines=lines,
		)
		self.assertEqual(rows["MXN"]["advances"], [])
		self.assertEqual(
			{row["name"]: row["outstanding"] for row in rows["MXN"]["receivables"]}, {"I": 80, "J": -10}
		)

	def test_order_reserved_after_cutoff_is_free_at_prior_accounting_date(self):
		pe, so = ledger.PE, ledger.SO
		sources = {
			(pe, "P"): D(payment_type="Receive", posting_date=JAN),
			(so, "FUTURE"): D(transaction_date=date(2026, 4, 1)),
		}
		refs = [D(parent="P", reference_doctype=so, reference_name="FUTURE", allocated_amount=30)]
		rows = financial([], [ple(pe, "P", pe, "P", -30)], sources=sources, payment_refs=refs)
		self.assertEqual(rows["MXN"]["advances"][0]["available"], 30)

	def test_linked_source_line_restrictions_apply_to_native_and_projected_reads(self):
		for native in (False, True):
			with (
				self.subTest(native=native),
				patch.object(frappe, "has_permission", return_value=native),
				patch.object(ledger, "_require_fields"),
				patch.object(frappe, "get_list", return_value=[D(name="I")]),
				patch.object(frappe, "get_all", return_value=[D(name="I")]),
				patch.object(frappe.db, "count", return_value=1),
				patch.object(
					ledger,
					"get_user_permissions",
					return_value={"Warehouse": [D(doc="Allowed", applicable_for=ledger.SI)]},
				),
				patch.object(frappe, "get_doc", return_value=D(name="I")),
				patch.object(ledger, "has_user_permission", return_value=False),
				self.assertRaises(frappe.PermissionError),
			):
				ledger._read_parents(ledger.SI, {"company": "C", "customer": "A"}, ["name"])

	def test_fully_blocked_customer_does_not_leak_identity_or_stall_cursor(self):
		def select(doctype, **options):
			if doctype == "Customer":
				return [D(name=c, customer_name=c) for c in "AB"]
			if doctype == ledger.SO:
				return [D(customer=c, currency="USD") for c in "AB"]
			return []

		def check(company, party=None):
			if party == "A":
				raise frappe.PermissionError

		with (
			patch.object(ledger, "require_context", side_effect=check),
			patch.object(ledger, "get_user_permissions", return_value={}),
			patch.object(frappe, "get_list", side_effect=select),
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(ledger, "_book", return_value=({}, {}, {}, lambda c: 2)),
		):
			first = ledger.get_customer_balances("C", page_length=1)
			second = ledger.get_customer_balances("C", start=first["next_start"], page_length=1)
		self.assertEqual((first["rows"], first["has_more"], first["next_start"]), ([], True, 1))
		self.assertEqual((first["count"], first["totals"]), (1, second["totals"]))
		self.assertEqual(second["rows"][0]["customer"], "B")

	def test_direct_order_allocation_takes_effect_on_its_reconciliation_date(self):
		pe = ledger.PE
		receipt = {(pe, "P"): D(payment_type="Receive", posting_date=JAN)}
		ref = D(parent="P", reference_doctype=ledger.SO, reference_name="SO", allocated_amount=40)
		for effective, available in ((date(2026, 3, 2), 100), (MAR, 60), (None, 60)):
			with self.subTest(effective=effective):
				ref.reconcile_effect_on = effective
				rows = financial([], [ple(pe, "P", pe, "P", -100)], sources=receipt, payment_refs=[ref])
				self.assertEqual(rows["MXN"]["advances"][0]["available"], available)

	def test_incomplete_customer_does_not_hide_permitted_customers_or_next_page(self):
		def select(doctype, **options):
			if doctype == "Customer":
				return [D(name=c, customer_name=c) for c in "ABC"]
			if doctype == ledger.SO:
				return [D(customer=c, currency="MXN") for c in "ABC"]
			return []

		for error in (frappe.PermissionError, ledger.StatementSourceMismatch):

			def lookup(_company, party, _cutoff):
				if party == "A":
					raise error()
				return {}, {}, {}, lambda _currency: 2

			with (
				self.subTest(error=error),
				patch.object(ledger, "require_context"),
				patch.object(ledger, "get_user_permissions", return_value={}),
				patch.object(frappe, "get_list", side_effect=select),
				patch.object(frappe, "has_permission", return_value=True),
				patch.object(
					ledger,
					"_book",
					side_effect=lookup,
				),
			):
				page = ledger.get_customer_balances("MX", page_length=2)
				more = ledger.get_customer_balances("MX", start=page["next_start"], page_length=2)
				self.assertTrue(page["rows"][0]["unavailable"])
				self.assertIsNone(page["rows"][0]["outstanding"])
				self.assertEqual(
					page["totals"],
					[
						dict(
							currency="MXN",
							precision=2,
							actual_due=None,
							outstanding=None,
							overdue=None,
							unbilled=None,
							advance=None,
						)
					],
				)
				self.assertEqual(page["totals"], more["totals"])
				self.assertEqual(page["rows"][1]["outstanding"], 0)
				self.assertEqual(more["rows"][0]["customer"], "C")
				self.assertFalse(more["has_more"])

	def test_shipment_receipt_candidates_match_statement_and_exclude_journal_credits(self):
		pe, je, si = ledger.PE, ledger.JE, ledger.SI
		data = dict(
			sources={
				(pe, "P"): D(payment_type="Receive", posting_date=JAN),
				(je, "J"): D(posting_date=JAN),
				(si, "I"): bill("I", "MXN", 1),
			},
			entries=[ple(pe, "P", pe, "P", -25), ple(je, "J", je, "J", -10), ple(si, "I", si, "I", 100)],
			base_currency="MXN",
			cutoff=MAR,
			journal_lines=[
				D(parent="J", is_advance="Yes", account_currency="MXN", credit_in_account_currency=10)
			],
		)
		with (
			patch.object(ledger, "_require_customer"),
			patch.object(ledger, "_finance_data", return_value=([], data)),
			patch.object(ledger, "_precision", return_value=lambda _c: 2),
		):
			snapshot = ledger.get_shipment_financials("A", "C", MAR)
		self.assertEqual(
			snapshot,
			{
				"overdue": [{"currency": "MXN", "amount": 100}],
				"customer_balances": [{"currency": "MXN", "outstanding": 100, "overdue": 100, "advance": 35}],
				"advances": [
					{
						"payment_entry": "P",
						"currency": "MXN",
						"available_amount": 25,
						"posting_date": JAN.isoformat(),
					}
				],
			},
		)

	def test_company_and_customer_denial_stops_before_reading_a_ledger(self):
		with (
			patch.object(ledger, "require_context", side_effect=frappe.PermissionError),
			patch.object(ledger, "_book") as read,
			self.assertRaises(frappe.PermissionError),
		):
			ledger.build_statement("Other company", "Private customer", "USD", JAN, MAR)
		read.assert_not_called()

	def test_balance_search_pages_currencies_and_checks_each_customer(self):
		def select(doctype, **options):
			if doctype == "Customer":
				self.assertEqual(options["or_filters"]["customer_name"], ["like", "%part%"])
				return [D(name="AC", customer_name="Spare parts")]
			if doctype == ledger.SO:
				self.assertEqual(options["filters"]["company"], "MX")
				self.assertEqual(options["filters"]["customer"], ["in", ["AC"]])
				return [D(customer="AC", currency="MXN"), D(customer="AC", currency="USD")]
			return []

		with (
			patch.object(ledger, "require_context") as check,
			patch.object(ledger, "get_user_permissions", return_value={}),
			patch.object(frappe, "get_list", side_effect=select),
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(ledger, "_book", return_value=({}, {}, {}, lambda _c: 2)),
		):
			page = ledger.get_customer_balances("MX", "part", page_length=1)
			next_page = ledger.get_customer_balances("MX", "part", start=page["next_start"], page_length=1)
		self.assertEqual((page["rows"][0]["currency"], page["has_more"]), ("MXN", True))
		self.assertEqual((next_page["rows"][0]["currency"], next_page["has_more"]), ("USD", False))
		self.assertEqual(
			[call.args for call in check.call_args_list], [("MX",), ("MX", "AC"), ("MX",), ("MX", "AC")]
		)


class TestDatedAdvanceApplications(TestCase):
	@classmethod
	def setUpClass(cls):
		from crm_integration.crm_integration.test_shipment_statement import ensure_native_shipment_fixtures

		ensure_native_shipment_fixtures()

	def setUp(self):
		from erpnext.selling.doctype.sales_order.sales_order import make_delivery_note
		from frappe.utils import add_days, nowdate

		self.today = nowdate()
		self.start = add_days(self.today, -7)
		self.c1, self.c2 = add_days(self.today, -3), add_days(self.today, -1)
		self.company = "_Test Company"
		frappe.db.savepoint("statement_dated_advance")
		self.addCleanup(lambda: frappe.db.rollback(save_point="statement_dated_advance"))
		self.customer = (
			frappe.get_doc(
				dict(
					doctype="Customer",
					customer_name="_Test Statement Advance History",
					customer_type="Individual",
				)
			)
			.insert()
			.name
		)
		self.order = (
			frappe.get_doc(
				dict(
					doctype="Sales Order",
					customer=self.customer,
					company=self.company,
					currency="INR",
					transaction_date=self.start,
					delivery_date=self.today,
					selling_price_list="Standard Selling",
					items=[
						dict(item_code="_Test Item", qty=10, rate=10000, warehouse="_Test Warehouse - _TC")
					],
				)
			)
			.insert()
			.submit()
		)
		self.dn = make_delivery_note(self.order.name)
		self.dn.items[0].qty = 4
		self.dn.insert()
		self.pe = (
			frappe.get_doc(
				dict(
					doctype="Payment Entry",
					company=self.company,
					payment_type="Receive",
					party_type="Customer",
					party=self.customer,
					posting_date=self.start,
					paid_from="Debtors - _TC",
					paid_to="_Test Bank - _TC",
					paid_amount=60000,
					received_amount=60000,
					reference_date=self.start,
					reference_no="Dated advance",
					references=[
						dict(
							reference_doctype="Sales Order",
							reference_name=self.order.name,
							allocated_amount=5000,
						)
					],
				)
			)
			.insert()
			.submit()
		)

	def apply(self, amount, day):
		from crm_integration.crm_integration import shipment_statement as service

		version = service.get_shipment_review(self.dn.name)["version"]
		with patch.object(ledger, "today", return_value=day):
			service.apply_shipment_advance(self.dn.name, self.order.name, self.pe.name, amount, version)

	def row(self, cutoff):
		data = ledger.build_statement(self.company, self.customer, "INR", self.start, cutoff)
		return next(row for row in data["advances"] if row["name"] == self.pe.name)

	def test_same_ref_keeps_legacy_allocation_and_only_dated_shipment_uses(self):
		from frappe.utils import add_days

		self.apply(15000, add_days(self.today, -2))
		self.apply(20000, self.today)
		self.pe.reload()
		self.assertEqual(len(self.pe.references), 1)
		for cutoff, allocated, available, parts in (
			(self.c1, 5000, 55000, []),
			(self.c2, 20000, 40000, [15000]),
			(self.today, 40000, 20000, [15000, 20000]),
		):
			with self.subTest(cutoff=cutoff):
				row = self.row(cutoff)
				self.assertEqual((row["allocated"], row["available"]), (allocated, available))
				self.assertEqual([item["amount"] for item in row.get("applications", [])], parts)

	def test_cancelled_receipt_keeps_actual_prior_allocations_and_zero_spendable_credit(self):
		self.apply(35000, self.today)
		self.pe.reload().cancel()
		row = self.row(self.today)
		self.assertEqual((row["amount"], row["allocated"], row["available"]), (60000, 40000, 0))
		self.assertEqual((row["status"], row["cancelled_amount"]), ("Cancelled", 60000))
		self.assertEqual([u["amount"] for u in row["applications"]], [35000])

	def refund(self, amount):
		frappe.get_doc(
			dict(
				doctype="Payment Entry",
				company=self.company,
				posting_date=self.today,
				payment_type="Pay",
				party_type="Customer",
				party=self.customer,
				paid_from="_Test Bank - _TC",
				paid_to="Debtors - _TC",
				paid_amount=amount,
				received_amount=amount,
				reference_no="Statement order refund",
				reference_date=self.today,
				references=[
					dict(
						reference_doctype="Sales Order",
						reference_name=self.order.name,
						allocated_amount=amount,
					)
				],
			)
		).insert().submit()

	def test_uniquely_funded_order_refund_is_separate_from_actual_applied_amount(self):
		self.apply(35000, self.today)
		self.refund(10000)
		row = self.row(self.today)
		self.assertEqual(
			(row["amount"], row["allocated"], row["refunded"], row["available"]), (60000, 30000, 10000, 20000)
		)
		self.assertEqual(row["status"], "Partially Refunded")
		self.assertEqual(row["applications"][0]["amount"], 35000)

	def test_fully_allocated_then_fully_refunded_retains_both_batch_events(self):
		from erpnext.selling.doctype.sales_order.sales_order import make_delivery_note

		self.apply(35000, self.today)
		self.dn = make_delivery_note(self.order.name)
		self.dn.items[0].qty = 3
		self.dn.insert()
		self.apply(20000, self.today)
		before = self.row(self.today)
		self.assertEqual((before["allocated"], before["available"]), (60000, 0))
		self.refund(30000)
		self.refund(30000)
		row = self.row(self.today)
		self.assertEqual(
			(row["allocated"], row["refunded"], row["available"], row["status"]), (0, 60000, 0, "Refunded")
		)
		self.assertEqual([r["amount"] for r in row["applications"]], [35000, 20000])
