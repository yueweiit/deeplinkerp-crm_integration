"""Opt-in tests on an isolated, ERPNext-initialized QA site.

These APIs commit, so uniquely numbered QA documents are intentionally retained.
Never run on dev/production. See README for the explicit environment opt-in.
"""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from unittest import SkipTest, TestCase
from unittest.mock import patch

import frappe
from frappe.utils import add_days, add_to_date, now_datetime, today
from requests import Response

from crm_integration.crm_integration import api, order_rejection as service, order_revision, sales_order


class TestMESOrderRejectionIntegration(TestCase):
	@classmethod
	def setUpClass(cls):
		if os.environ.get("RUN_MES_REJECTION_INTEGRATION") != "1":
			raise SkipTest("Requires explicit RUN_MES_REJECTION_INTEGRATION=1 on an isolated QA site")
		if not any(part in frappe.local.site for part in ("qa-", "qa.", "test-", "test.")):
			raise SkipTest("Refusing to commit test orders outside a QA/test site")
		if not {"erpnext", "crm_integration", "mes_integration"} <= set(frappe.get_installed_apps()):
			raise SkipTest("Install ERPNext, CRM and MES integration on the isolated site first")
		if not frappe.db.exists("UOM", "Nos") or not frappe.db.exists("Price List", "Standard Selling"):
			raise SkipTest("Complete ERPNext setup on the isolated site first")
		frappe.set_user("Administrator")
		cls.company = "MES Rejection QA"
		if not frappe.db.exists("Company", cls.company):
			frappe.get_doc({"doctype": "Company", "company_name": cls.company, "abbr": "MRQA",
				"default_currency": "USD", "country": "United States",
				"create_chart_of_accounts_based_on": "Standard Template", "chart_of_accounts": "Standard"}).insert()
		frappe.db.set_value("Company", cls.company, {
			"custom_enable_crm_integration": 1, "custom_enable_mes_integration": 1,
		})
		cls.customer = "MES Rejection QA Customer"
		if not frappe.db.exists("Customer", cls.customer):
			frappe.get_doc({"doctype": "Customer", "customer_name": cls.customer,
				"customer_type": "Company", "customer_group": "Commercial", "territory": "All Territories"}).insert()
		cls.item = "MES-REJECT-QA-ITEM"
		if not frappe.db.exists("Item", cls.item):
			frappe.get_doc({"doctype": "Item", "item_code": cls.item, "item_name": cls.item,
				"item_group": "Products", "stock_uom": "Nos", "is_stock_item": 0}).insert()
		frappe.db.commit()

	def setUp(self):
		frappe.set_user("Administrator")
		self.enterContext(patch.object(frappe, "enqueue"))
		self.enqueue = self.enterContext(patch.object(service, "enqueue_notification"))
		self.enterContext(patch("requests.sessions.Session.request", side_effect=AssertionError("Unexpected external HTTP")))
		self.enterContext(patch.object(sales_order, "get_crm_status_api_url", return_value="https://crm.invalid/status"))
		self.enterContext(patch.object(sales_order, "get_crm_status_api_key", return_value="qa-placeholder"))
		self.enterContext(patch.object(sales_order, "get_crm_status_api_verify_ssl", return_value=True))
		self.enterContext(patch.object(order_revision, "validate_crm_api_user"))
		self.addCleanup(frappe.db.rollback)
		self.site = frappe.local.site
		self.sites_path = os.path.abspath(frappe.local.sites_path)
		self.uid = frappe.generate_hash(length=12)
		self.order_payload = {
			"doctype": "Sales Order", "company": self.company, "customer": self.customer,
			"currency": "USD", "selling_price_list": "Standard Selling",
			"transaction_date": today(), "delivery_date": add_days(today(), 10),
			"custom_crm_order_no": f"MRQA-{self.uid}", "custom_crm_order_id": f"MRQA-ID-{self.uid}",
			"custom_crm_approval_round": 1, "custom_crm_revision": 1,
			"items": [{"item_code": self.item, "qty": 1, "rate": 100,
				"delivery_date": add_days(today(), 10), "custom_crm_order_item_id": "ROW-1"}],
		}
		self.order = self.make_released_order(self.order_payload)
		self.payload = {"requestId": f"MRQA-{self.uid}", "externalOrderId": self.order.name,
			"orderNo": self.order.custom_crm_order_no, "reason": "Incorrect material - integration test"}

	def make_released_order(self, payload):
		response = api.create_sales_order(payload)
		order = frappe.get_doc("Sales Order", response["name"])
		# Simulate the completed CRM/MES release, without contacting either system.
		order.db_set({"custom_process_status": "Pending Production", "custom_crm_fulfillment_route": "MES",
			"custom_crm_production_started": 1, "custom_crm_production_milestone": "REACHED"})
		frappe.db.commit()
		return order

	def in_qa_connection(self, action):
		frappe.init(site=self.site, sites_path=self.sites_path)
		frappe.connect()
		frappe.set_user("Administrator")
		frappe.flags.in_test = True
		try:
			return action()
		finally:
			frappe.db.rollback()
			frappe.destroy()

	def response(self, success=True):
		response = Response()
		response.status_code = 200
		response.url = "https://crm.invalid/status"
		response.headers["Content-Type"] = "application/json"
		response._content = json.dumps({"success": success}).encode()
		return response

	def tearDown(self):
		frappe.db.rollback()
		# Retain audit fixtures but never leave a future scheduler run to contact CRM.
		name = self.payload["requestId"]
		if frappe.db.exists(service.DOCTYPE, name) and frappe.db.get_value(service.DOCTYPE, name, "status") != "Notified":
			frappe.db.set_value(service.DOCTYPE, name, {
				"status": "Failed", "retry_after": None,
				"last_error": "QA test finished; external notification disabled.",
			})
			frappe.db.commit()

	def resubmit_payload(self, suffix):
		old = frappe.get_doc("Sales Order", self.order.name)
		order = dict(self.order_payload)
		order.pop("custom_crm_approval_round")
		order.pop("custom_crm_revision")
		order["items"] = [{**self.order_payload["items"][0], "qty": 2}]
		return {
			"operationId": f"MRQA-R4-{self.uid}-{suffix}", "operationType": "ORDER_RESUBMIT",
			"crmOrderNo": old.custom_crm_order_no, "crmOrderId": old.custom_crm_order_id,
			"erpOrderId": old.name, "expectedErpVersion": str(old.modified), "crmApprovalRound": 2,
			"targetCrmRevision": 2, "operator": {"id": "QA"}, "reason": "Corrected and reapproved",
			"salesOrder": order,
		}

	def test_native_cancel_is_durable_before_dispatch_and_replay_is_idempotent(self):
		def check_durable(name):
			self.assertEqual(frappe.db.get_value("Sales Order", self.order.name, "docstatus"), 2)
			self.assertTrue(frappe.db.exists(service.DOCTYPE, name))
		self.enqueue.side_effect = check_durable
		result = service.reject_from_mes(self.payload)
		self.assertFalse(result["crmNotified"])
		self.assertEqual(frappe.db.get_value("Sales Order", self.order.name, "custom_process_status"), "MES Rejected")
		self.assertTrue(service.reject_from_mes(self.payload)["idempotentReplay"])
		self.assertEqual(self.enqueue.call_count, 1)
		with self.assertRaises(service.OrderRejectionConflict):
			service.reject_from_mes({**self.payload, "reason": "Changed"})
		self.assertEqual(frappe.db.count(service.DOCTYPE, {"sales_order": self.order.name}), 1)

	def test_configured_mes_actor_uses_native_order_permissions(self):
		from mes_integration import api as mes_api

		user = frappe.get_doc({
			"doctype": "User", "email": f"mrqa-{self.uid}@example.invalid",
			"first_name": "MES Rejection QA", "enabled": 1, "send_welcome_email": 0,
			"roles": [{"role": "Sales User"}],
		}).insert()
		frappe.db.commit()

		def disable_qa_user():
			frappe.db.set_value("User", user.name, "enabled", 0)
			frappe.db.commit()

		self.addCleanup(disable_qa_user)
		exists = frappe.db.exists

		def check_api_key(doctype, filters=None, *args, **kwargs):
			# Simulate Frappe's authenticated key without storing credentials on the site.
			if doctype == "User" and isinstance(filters, dict) and "api_key" in filters:
				return user.name if filters == {"name": user.name, "enabled": 1, "api_key": "qa-key"} else None
			return exists(doctype, filters, *args, **kwargs)

		frappe.set_user(user.name)
		try:
			with (
				patch.dict(frappe.conf, {"mes_api_user": user.name}),
				patch.object(frappe, "get_request_header", side_effect={"Authorization": "token qa-key:qa-secret"}.get),
				patch.object(frappe.db, "exists", side_effect=check_api_key),
			):
				result = mes_api.reject_sales_order(data=self.payload)
				self.assertTrue(result["erpCancelled"])
				self.assertEqual(mes_api.get_sales_order_rejection_result(self.payload["requestId"])["status"], "Pending")
		finally:
			frappe.set_user("Administrator")
		self.assertEqual(frappe.db.get_value(service.DOCTYPE, self.payload["requestId"], "requested_by"), user.name)

	def test_business_failure_retry_and_r4_keep_old_and_new_order_identities(self):
		service.reject_from_mes(self.payload)
		r4 = self.resubmit_payload("same-operation")
		blocked = order_revision.resubmit_order(r4)
		self.assertEqual(blocked["operationStatus"], "FAILED")
		self.assertEqual(blocked["reasonCode"], "MES_REJECTION_NOTIFICATION_PENDING")
		self.assertTrue(blocked["retryable"])
		self.assertFalse(blocked["sideEffects"])
		with patch.object(sales_order.requests, "post", side_effect=[self.response(False), self.response(True)]) as post:
			service.notify_crm(self.payload["requestId"])
			failed = service.get_rejection_result(self.payload["requestId"])
			self.assertEqual(failed["status"], "Failed")
			self.assertFalse(failed["crmNotified"])
			self.assertEqual(frappe.db.get_value("Sales Order", self.order.name, "docstatus"), 2)
			frappe.db.set_value(service.DOCTYPE, self.payload["requestId"], "retry_after", add_to_date(now_datetime(), minutes=-1))
			frappe.db.commit()
			service.notify_crm(self.payload["requestId"])
			acknowledged = service.get_rejection_result(self.payload["requestId"])
			self.assertTrue(acknowledged["crmNotified"])
			self.assertEqual(acknowledged["attemptCount"], 2)
			payloads = [call.kwargs["json"] for call in post.call_args_list]
			self.assertEqual(payloads[0], payloads[1])
			self.assertEqual(payloads[0]["externalStatus"], "FINANCE_REJECTED")
			self.assertEqual(payloads[0]["erpOrderId"], self.order.name)
			self.assertEqual(payloads[0]["crmApprovalRound"], 1)
			result = order_revision.resubmit_order(r4)
			self.assertEqual(result["operationStatus"], "SUCCEEDED", result)
			new = frappe.get_doc("Sales Order", result["effectiveErpOrderId"])
			self.assertNotEqual(new.name, self.order.name)
			self.assertEqual(new.amended_from, self.order.name)
			self.assertEqual(new.custom_crm_order_no, self.order.custom_crm_order_no)
			self.assertEqual((new.docstatus, new.custom_crm_approval_round, new.items[0].qty), (1, 2, 2))
			self.assertEqual(new.custom_process_status, "Pending Deposit Confirmation")
			self.assertTrue(order_revision.resubmit_order(r4)["idempotentReplay"])
			service.notify_crm(self.payload["requestId"])
			self.assertEqual(post.call_count, 2)

	def test_wrong_stage_keeps_native_order_submitted(self):
		self.order.db_set("custom_process_status", "Pending Final Payment")
		frappe.db.commit()
		with self.assertRaises(service.OrderRejectionConflict):
			service.reject_from_mes(self.payload)
		self.assertEqual(frappe.db.get_value("Sales Order", self.order.name, "docstatus"), 1)
		self.assertFalse(frappe.db.exists(service.DOCTYPE, self.payload["requestId"]))
		self.enqueue.assert_not_called()

	def test_failed_acknowledgement_write_is_recovered_with_the_same_trace(self):
		from crm_integration.crm_integration.doctype.crm_order_rejection.crm_order_rejection import CRMOrderRejection

		service.reject_from_mes(self.payload)
		original_set = CRMOrderRejection.db_set
		fail_once = True

		def fail_ack(record, field, value=None, **kwargs):
			nonlocal fail_once
			result = original_set(record, field, value, **kwargs)
			if fail_once and isinstance(field, dict) and field.get("status") == "Notified":
				fail_once = False
				raise frappe.QueryDeadlockError("QA: local acknowledgement could not commit")
			return result

		with patch.object(CRMOrderRejection, "db_set", fail_ack), patch.object(
			sales_order.requests, "post", return_value=self.response()
		) as post:
			service.notify_crm(self.payload["requestId"])
			self.assertEqual(service.get_rejection_result(self.payload["requestId"])["status"], "Failed")
			frappe.db.set_value(service.DOCTYPE, self.payload["requestId"], "retry_after", add_to_date(now_datetime(), minutes=-1))
			frappe.db.commit()
			service.notify_crm(self.payload["requestId"])
			self.assertTrue(service.get_rejection_result(self.payload["requestId"])["crmNotified"])
			self.assertEqual(post.call_args_list[0].kwargs["json"], post.call_args_list[1].kwargs["json"])

	def test_administrator_restarts_exhausted_record_without_recancelling(self):
		service.reject_from_mes(self.payload)
		frappe.db.set_value(service.DOCTYPE, self.payload["requestId"], {
			"status": "Failed", "attempt_count": service.MAX_ATTEMPTS, "retry_after": None,
		})
		frappe.db.commit()
		result = service.retry_notification(self.payload["requestId"])
		self.assertEqual((result["status"], result["attemptCount"]), ("Pending", 0))
		self.assertEqual(frappe.db.count(service.DOCTYPE, {"sales_order": self.order.name}), 1)
		self.assertEqual(frappe.db.get_value("Sales Order", self.order.name, "docstatus"), 2)
		self.assertTrue(frappe.db.exists("Comment", {
			"reference_doctype": service.DOCTYPE, "reference_name": self.payload["requestId"], "comment_type": "Info",
		}))
		self.assertEqual(self.enqueue.call_count, 2)

	def test_draft_purchase_link_blocks_native_detachment(self):
		supplier = "MES Rejection QA Supplier"
		if not frappe.db.exists("Supplier", supplier):
			frappe.get_doc({"doctype": "Supplier", "supplier_name": supplier, "supplier_group": "All Supplier Groups"}).insert()
		purchase = frappe.get_doc({"doctype": "Purchase Order", "company": self.company,
			"supplier": supplier, "transaction_date": today(), "schedule_date": add_days(today(), 10),
			"currency": "USD", "buying_price_list": "Standard Buying",
			"items": [{"item_code": self.item, "qty": 1, "rate": 50,
				"schedule_date": add_days(today(), 10), "sales_order": self.order.name,
				"sales_order_item": self.order.items[0].name}]}).insert()
		frappe.db.commit()
		with self.assertRaises(service.OrderRejectionConflict):
			service.reject_from_mes(self.payload)
		self.assertEqual(frappe.db.get_value("Sales Order", self.order.name, "docstatus"), 1)
		self.assertEqual(frappe.db.get_value("Purchase Order Item", purchase.items[0].name, "sales_order"), self.order.name)

	def test_concurrent_duplicate_requests_commit_one_cancellation_and_one_outbox(self):
		barrier = Barrier(2)
		original_read = service.read_order

		def synchronized_read(*args, **kwargs):
			doc = original_read(*args, **kwargs)
			if not kwargs.get("lock"):
				barrier.wait(timeout=20)
			return doc

		with patch.object(service, "read_order", side_effect=synchronized_read), ThreadPoolExecutor(max_workers=2) as pool:
			futures = [pool.submit(self.in_qa_connection, lambda: service.reject_from_mes(dict(self.payload))) for _ in range(2)]
			results = [future.result(timeout=30) for future in futures]
		frappe.db.rollback()
		self.assertEqual(sorted(row["idempotentReplay"] for row in results), [False, True])
		self.assertEqual(self.enqueue.call_count, 1)
		self.assertEqual(frappe.db.count(service.DOCTYPE, {"sales_order": self.order.name}), 1)
		self.assertEqual(frappe.db.get_value("Sales Order", self.order.name, "docstatus"), 2)

	def test_same_request_id_on_two_orders_rolls_back_one_with_http_conflict(self):
		from crm_integration.crm_integration.doctype.crm_order_rejection.crm_order_rejection import CRMOrderRejection

		second = self.make_released_order({
			**self.order_payload, "custom_crm_order_no": f"MRQA-OTHER-{self.uid}",
			"custom_crm_order_id": f"MRQA-OTHER-ID-{self.uid}",
		})
		second_payload = {**self.payload, "externalOrderId": second.name, "orderNo": second.custom_crm_order_no}
		barrier = Barrier(2)
		original_insert = CRMOrderRejection.insert

		def concurrent_insert(record, *args, **kwargs):
			barrier.wait(timeout=10)
			return original_insert(record, *args, **kwargs)

		def reject(payload):
			try:
				service.reject_from_mes(payload)
			except service.OrderRejectionConflict as exc:
				return exc.http_status_code
			return 200

		with patch.object(CRMOrderRejection, "insert", concurrent_insert), ThreadPoolExecutor(max_workers=2) as pool:
			futures = [pool.submit(self.in_qa_connection, lambda data=data: reject(data))
				for data in (self.payload, second_payload)]
			self.assertEqual(sorted(future.result(timeout=20) for future in futures), [200, 409])
		frappe.db.rollback()
		self.assertEqual(sorted(frappe.db.get_value("Sales Order", name, "docstatus") for name in (
			self.order.name, second.name,
		)), [1, 2])
		self.assertEqual(frappe.db.count(service.DOCTYPE, {"request_id": self.payload["requestId"]}), 1)
		self.assertEqual(self.enqueue.call_count, 1)

	def stock_receipt_payload(self):
		code = "MES-REJECT-QA-STOCK"
		if not frappe.db.exists("Item", code):
			frappe.get_doc({"doctype": "Item", "item_code": code, "item_name": code,
				"item_group": "Products", "stock_uom": "Nos", "is_stock_item": 1}).insert()
			frappe.db.commit()
		warehouse = frappe.db.get_value("Warehouse", {"company": self.company, "is_group": 0, "disabled": 0}, "name")
		self.assertTrue(warehouse)
		return {
			"company": self.company, "sales_order": self.order.name, "stock_entry_type": "Material Receipt",
			"custom_stock_entry_no": f"MRQA-RECEIPT-{self.uid}",
			"items": [{"item_code": code, "qty": 1, "basic_rate": 1, "t_warehouse": warehouse}],
		}

	def receive_stock(self, payload):
		from mes_integration.mes_integration import stock_entry

		with patch.dict(frappe.conf, {"mes_receipt_requires_review": 0}):
			return stock_entry.create_and_submit_stock_entry_from_mes(data=payload)

	def test_rejection_waiting_on_receipt_sees_the_committed_stock_entry(self):
		from mes_integration.mes_integration import stock_entry

		payload = self.stock_receipt_payload()
		receipt_ready = Event()
		rejection_trying_order_lock = Event()
		read_order = service.read_order

		def observe_read(*args, **kwargs):
			if kwargs.get("lock"):
				rejection_trying_order_lock.set()
			return read_order(*args, **kwargs)

		def receive():
			result = self.receive_stock(payload)
			receipt_ready.set()
			self.assertTrue(rejection_trying_order_lock.wait(timeout=10))
			frappe.db.commit()
			return result

		with patch.object(stock_entry, "is_mes_api_user", return_value=True), patch.object(
			service, "read_order", side_effect=observe_read
		), ThreadPoolExecutor(max_workers=2) as pool:
			receipt = pool.submit(self.in_qa_connection, receive)
			self.assertTrue(receipt_ready.wait(timeout=10))
			rejection = pool.submit(self.in_qa_connection, lambda: service.reject_from_mes(self.payload))
			self.assertTrue(receipt.result(timeout=20)["submitted"])
			with self.assertRaises(service.OrderRejectionConflict):
				rejection.result(timeout=20)
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("Sales Order", self.order.name, "docstatus"), 1)
		self.assertFalse(frappe.db.exists(service.DOCTYPE, self.payload["requestId"]))

	def test_receipt_with_stale_order_snapshot_cannot_post_after_rejection(self):
		from mes_integration.mes_integration import stock_entry

		payload = self.stock_receipt_payload()
		rejection_ready = Event()
		receipt_read_order = Event()
		validate_rejection = service.validate_rejection
		get_order = stock_entry.get_sales_order_by_reference

		def hold_order(doc):
			validate_rejection(doc)
			rejection_ready.set()
			self.assertTrue(receipt_read_order.wait(timeout=10))

		def read_stale_order(*args, **kwargs):
			doc = get_order(*args, **kwargs)
			self.assertEqual(doc.docstatus, 1)
			receipt_read_order.set()
			return doc

		with patch.object(stock_entry, "is_mes_api_user", return_value=True), patch.object(
			service, "validate_rejection", side_effect=hold_order
		), patch.object(stock_entry, "get_sales_order_by_reference", side_effect=read_stale_order), ThreadPoolExecutor(max_workers=2) as pool:
			rejection = pool.submit(self.in_qa_connection, lambda: service.reject_from_mes(self.payload))
			self.assertTrue(rejection_ready.wait(timeout=10))
			receipt = pool.submit(self.in_qa_connection, lambda: self.receive_stock(payload))
			self.assertTrue(rejection.result(timeout=20)["erpCancelled"])
			with self.assertRaises(stock_entry.MESStockEntryIdentityConflict):
				receipt.result(timeout=20)
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("Sales Order", self.order.name, "docstatus"), 2)
		self.assertFalse(frappe.db.exists("Stock Entry", {"custom_stock_entry_no": payload["custom_stock_entry_no"]}))
