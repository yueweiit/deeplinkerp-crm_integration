from contextlib import ExitStack, nullcontext
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import UnitTestCase

from crm_integration.crm_integration import order_rejection as service
from crm_integration.crm_integration.sales_order import crm_status_acknowledged

MODULE = "crm_integration.crm_integration.order_rejection."


class Record(frappe._dict):
	def db_set(self, values, value=None, **kwargs):
		self.update(values if isinstance(values, dict) else {values: value})


class TestMESOrderRejection(UnitTestCase):
	def setUp(self):
		self.payload = {"requestId": "MES-R-1", "externalOrderId": "SO-1", "orderNo": "CRM-1", "reason": "Wrong SKU"}
		self.record = Record(name="MES-R-1", request_id="MES-R-1", request_hash=service.request_hash(self.payload),
			sales_order="SO-1", company="Company", crm_order_no="CRM-1", crm_approval_round=1, reason="Wrong SKU",
			trace_id="erp-SO-1-FINANCE_REJECTED",
			crm_remark="MES: Wrong SKU", status="Pending", attempt_count=0, retry_after=None)
		self.doc = MagicMock(name="SalesOrder")
		self.doc.name = "SO-1"
		self.doc.custom_crm_order_no = "CRM-1"
		self.doc.company = "Company"
		self.doc.get.side_effect = lambda key, default=None: {
			"custom_crm_order_no": "CRM-1", "custom_crm_approval_round": 1,
			"custom_process_status": "MES Rejected",
		}.get(key, default)
		self.enterContext(patch(MODULE + "now_datetime", return_value=datetime(2026, 12, 4, 10)))

	def context(self, **overrides):
		stack = ExitStack()
		self.addCleanup(stack.close)
		defaults = {
			"require_schema": {}, "read_order": {"return_value": self.doc},
			"crm_sales_order_creation_lock": {"return_value": nullcontext()},
			"validate_rejection": {}, "queue_after_commit": {},
		}
		defaults.update(overrides)
		mocks = {key: stack.enter_context(patch(MODULE + key, **kwargs)) for key, kwargs in defaults.items()}
		mocks["commit"] = stack.enter_context(patch.object(frappe.db, "commit"))
		mocks["rollback"] = stack.enter_context(patch.object(frappe.db, "rollback"))
		mocks["get_value"] = stack.enter_context(patch.object(frappe.db, "get_value", return_value=None))
		mocks["exists"] = stack.enter_context(patch.object(frappe.db, "exists", return_value=False))
		mocks["get_doc"] = stack.enter_context(patch.object(frappe, "get_doc", return_value=self.record))
		return mocks

	def test_input_rejects_missing_extra_empty_or_overlong_values(self):
		invalid = [{}, {**self.payload, "extra": 1}, {**self.payload, "reason": " "},
			{**self.payload, "requestId": "x" * 141}, {**self.payload, "reason": "x" * 2001},
			{**self.payload, "externalOrderId": 123}, {**self.payload, "orderNo": " CRM-1"}]
		for payload in invalid:
			with self.subTest(payload=payload), self.assertRaises(frappe.ValidationError):
				service.parse_request(payload)

	def test_hash_covers_order_and_reason(self):
		for key in self.payload:
			self.assertNotEqual(service.request_hash(self.payload), service.request_hash({**self.payload, key: "different"}))

	def test_exact_replay_has_no_second_cancellation_or_enqueue(self):
		mocks = self.context()
		mocks["get_value"].return_value = self.record.name
		result = service.reject_from_mes(self.payload)
		self.assertTrue(result["idempotentReplay"])
		self.assertFalse(result["crmNotified"])
		self.doc.cancel.assert_not_called()
		mocks["queue_after_commit"].assert_not_called()

	def test_request_content_conflict_does_not_cancel(self):
		mocks = self.context()
		mocks["get_value"].return_value = self.record.name
		with self.assertRaises(service.OrderRejectionConflict):
			service.reject_from_mes({**self.payload, "reason": "Changed reason"})
		self.doc.cancel.assert_not_called()
		self.assertEqual(mocks["rollback"].call_count, 2)

	def test_new_id_for_already_rejected_order_does_not_send_again(self):
		mocks = self.context()
		mocks["exists"].return_value = True
		with self.assertRaises(service.OrderRejectionConflict):
			service.reject_from_mes(self.payload)
		self.doc.cancel.assert_not_called()

	def test_request_id_collision_during_insert_rolls_back_cancellation_and_reports_conflict(self):
		for error in (frappe.DuplicateEntryError, frappe.UniqueValidationError):
			with self.subTest(error=error):
				mocks = self.context()
				mocks["get_doc"].return_value = MagicMock(insert=MagicMock(side_effect=error))
				with self.assertRaises(service.OrderRejectionConflict) as raised:
					service.reject_from_mes(self.payload)
				self.assertEqual(raised.exception.http_status_code, 409)
				mocks["commit"].assert_not_called()
				mocks["queue_after_commit"].assert_not_called()
				self.assertEqual(mocks["rollback"].call_args_list, [(), ()])

	def test_native_cancellation_failure_rolls_back_before_creating_outbox(self):
		mocks = self.context()
		self.doc.cancel.side_effect = frappe.LinkExistsError("receipt linked")
		with self.assertRaises(frappe.LinkExistsError):
			service.reject_from_mes(self.payload)
		self.assertEqual(mocks["rollback"].call_args_list, [(), ()])
		mocks["commit"].assert_not_called()
		mocks["get_doc"].assert_not_called()
		mocks["queue_after_commit"].assert_not_called()

	def test_database_deadlock_uses_full_rollback(self):
		mocks = self.context()
		self.doc.cancel.side_effect = frappe.QueryDeadlockError("deadlock")
		with self.assertRaises(frappe.QueryDeadlockError):
			service.reject_from_mes(self.payload)
		self.assertEqual(mocks["rollback"].call_args_list, [(), ()])

	def test_success_persists_cancellation_before_dispatch(self):
		mocks = self.context()
		events = []
		self.doc.cancel.side_effect = lambda: events.append("cancel")
		insert = MagicMock()
		insert.insert.side_effect = lambda **kwargs: events.append("outbox") or self.record
		mocks["get_doc"].return_value = insert
		mocks["queue_after_commit"].side_effect = lambda name: events.append("after_commit")
		mocks["commit"].side_effect = lambda: events.append("commit")
		with patch(MODULE + "push_sales_order_status_to_crm") as send:
			result = service.reject_from_mes(self.payload)
		self.assertEqual(events, ["cancel", "outbox", "after_commit", "commit"])
		self.assertTrue(result["erpCancelled"])
		self.assertFalse(result["crmNotified"])
		send.assert_not_called()

	def test_cancellation_checks_native_read_write_and_cancel_permissions(self):
		with patch.object(frappe, "get_doc", return_value=self.doc):
			service.read_order("SO-1", "cancel")
		self.assertEqual([call.args for call in self.doc.check_permission.call_args_list],
			[("read",), ("write",), ("cancel",)])

	def test_result_query_returns_existing_result_for_a_readable_order(self):
		mocks = self.context()
		self.assertEqual(service.get_rejection_result(self.record.name), service.public_result(self.record))
		mocks["read_order"].assert_called_once_with(self.record.sales_order)

	def test_result_query_hides_missing_and_unreadable_orders(self):
		mocks = self.context()
		message = frappe._("MES rejection result not found.")

		def cannot_read_order(_name):
			frappe.msgprint(f"Permission denied for {self.record.sales_order}")
			frappe.flags.error_message = f"No read permission for {self.record.sales_order}"
			raise frappe.PermissionError

		def document_not_found(*_args):
			frappe.throw(f"{self.record.name} not found", frappe.DoesNotExistError)

		cases = (
			("missing rejection", document_not_found, None),
			("unreadable order", None, cannot_read_order),
			("missing order", None, document_not_found),
		)
		for case, rejection_lookup, order_lookup in cases:
			mocks["get_doc"].side_effect = rejection_lookup
			mocks["read_order"].side_effect = order_lookup
			mocks["read_order"].reset_mock()
			with (
				self.subTest(case=case),
				patch.object(frappe.local, "message_log", []),
				patch.dict(frappe.flags, {"mute_messages": False, "error_message": None, "disable_traceback": False}),
			):
				with self.assertRaises(frappe.DoesNotExistError) as error:
					service.get_rejection_result(self.record.name)
				self.assertEqual(error.exception.http_status_code, 404)
				self.assertEqual(str(error.exception), message)
				self.assertEqual([entry.message for entry in frappe.local.message_log], [message])
				self.assertIsNone(frappe.flags.error_message)
				self.assertFalse(frappe.flags.mute_messages)
				self.assertTrue(frappe.flags.disable_traceback)
				if order_lookup:
					mocks["read_order"].assert_called_once_with(self.record.sales_order)
				else:
					mocks["read_order"].assert_not_called()

	def test_result_query_requires_a_valid_request_id(self):
		self.context()
		for request_id in (None, {}, "", " REQ", "x" * 141):
			with self.subTest(request_id=request_id), self.assertRaises(frappe.ValidationError):
				service.get_rejection_result(request_id)

	def validation_context(self):
		self.doc.docstatus = 1
		self.doc.status = "To Deliver and Bill"
		self.doc.items = [frappe._dict()]
		self.doc.get.side_effect = lambda key, default=None: {
			"custom_process_status": "Pending Production"
		}.get(key, default)
		self.enterContext(patch(MODULE + "is_crm_integration_enabled", return_value=True))
		self.enterContext(patch(MODULE + "get_mes_integration_services",
			return_value=frappe._dict(is_enabled=lambda company: True)))
		self.enterContext(patch.object(frappe.db, "has_column", return_value=True))
		route = self.enterContext(patch("crm_integration.crm_integration.production_routing.get_effective_production_route", return_value="MES"))
		history = self.enterContext(patch("crm_integration.crm_integration.order_revision.order_names",
			return_value=[frappe._dict(name="SO-1", docstatus=1)]))
		facts = self.enterContext(patch("crm_integration.crm_integration.order_revision.linked_facts", return_value={}))
		return route, history, facts

	def test_wrong_stage_and_inactive_native_status_are_rejected(self):
		self.validation_context()
		for status in ("Pending Deposit Confirmation", "Deposit Confirmation Processing", "Pending Final Payment", "Deliverable", "Completed"):
			self.doc.get.side_effect = lambda key, default=None: status if key == "custom_process_status" else default
			with self.subTest(status=status), self.assertRaises(service.OrderRejectionConflict):
				service.validate_rejection(self.doc)
		self.doc.get.side_effect = lambda key, default=None: "Pending Production" if key == "custom_process_status" else default
		for status in ("Closed", "Cancelled", "On Hold"):
			self.doc.status = status
			with self.subTest(status=status), self.assertRaises(service.OrderRejectionConflict):
				service.validate_rejection(self.doc)

	def test_direct_or_unknown_routes_are_rejected(self):
		route, _, _ = self.validation_context()
		for value in ("DIRECT", "UNKNOWN", "MIXED"):
			route.return_value = value
			with self.subTest(route=value), self.assertRaises(service.OrderRejectionConflict):
				service.validate_rejection(self.doc)

	def test_nonunique_active_crm_order_is_rejected(self):
		_, history, _ = self.validation_context()
		history.return_value.append(frappe._dict(name="SO-2", docstatus=1))
		with self.assertRaises(service.OrderRejectionConflict):
			service.validate_rejection(self.doc)

	def test_newer_draft_blocks_rejection_before_cancellation(self):
		_, history, facts = self.validation_context()
		history.return_value.append(frappe._dict(name="SO-2", docstatus=0))
		with self.assertRaises(service.OrderRejectionConflict):
			service.validate_rejection(self.doc)
		facts.assert_not_called()

	def test_downstream_facts_and_quantities_block_cancellation(self):
		_, _, facts = self.validation_context()
		for key in ("deliveryNotes", "workOrders", "productionPlans", "purchaseOrders", "stockEntries", "salesInvoices"):
			facts.return_value = {key: ["DOWNSTREAM-1"]}
			with self.subTest(fact=key), self.assertRaises(service.OrderRejectionConflict):
				service.validate_rejection(self.doc)
		facts.return_value = {}
		for key in ("delivered_qty", "produced_qty", "work_order_qty", "ordered_qty", "billed_amt"):
			self.doc.items = [frappe._dict({key: 1})]
			with self.subTest(quantity=key), self.assertRaises(service.OrderRejectionConflict):
				service.validate_rejection(self.doc)

	def test_receipts_are_left_to_native_cancellation_rules(self):
		_, _, facts = self.validation_context()
		facts.return_value = {"paymentEntries": ["PE-1"], "advancePaid": 100}
		service.validate_rejection(self.doc)

	def worker_context(self):
		mocks = self.context(lock_record={"return_value": self.record}, validate_notification_identity={})
		mocks["get_doc"].side_effect = [self.record, self.doc]
		mocks["send"] = self.enterContext(patch(MODULE + "push_sales_order_status_to_crm"))
		mocks["log"] = self.enterContext(patch(MODULE + "create_crm_log"))
		return mocks

	def test_notification_acknowledges_only_after_success(self):
		mocks = self.worker_context()
		service.notify_crm(self.record.name)
		self.assertEqual(self.record.status, "Notified")
		self.assertEqual(self.record.attempt_count, 1)
		self.assertIsNone(self.record.retry_after)
		mocks["send"].assert_called_once_with(self.doc, "FINANCE_REJECTED", remark="MES: Wrong SKU",
			require_business_ack=True, trace_id=self.record.trace_id)

	def test_failed_http_keeps_cancelled_order_and_persists_retry(self):
		mocks = self.worker_context()
		error = frappe.ValidationError("failure")
		error.crm_status_failure = {"error_message": "redacted failure", "event": "Sales Order Rejected"}
		mocks["send"].side_effect = error
		service.notify_crm(self.record.name)
		self.assertEqual(self.record.status, "Failed")
		self.assertIsNotNone(self.record.retry_after)
		self.assertEqual(self.record.last_error, "redacted failure")
		self.doc.cancel.assert_not_called()
		self.assertEqual(mocks["rollback"].call_args_list, [(), ()])
		mocks["log"].assert_called_once()

	def test_notification_retry_limit_does_not_send(self):
		mocks = self.worker_context()
		self.record.attempt_count = service.MAX_ATTEMPTS
		service.notify_crm(self.record.name)
		self.assertEqual(self.record.status, "Failed")
		self.assertIsNone(self.record.retry_after)
		mocks["send"].assert_not_called()

	def test_successful_notification_is_not_repeated(self):
		mocks = self.worker_context()
		self.record.status = "Notified"
		service.notify_crm(self.record.name)
		mocks["send"].assert_not_called()

	def test_terminal_failure_needs_explicit_admin_retry(self):
		mocks = self.worker_context()
		self.record.status = "Failed"
		self.record.retry_after = None
		service.notify_crm(self.record.name)
		mocks["send"].assert_not_called()

	def test_crash_retry_deadline_prevents_concurrent_repeated_sends(self):
		mocks = self.worker_context()
		self.record.retry_after = datetime.now() + timedelta(days=1)
		service.notify_crm(self.record.name)
		mocks["send"].assert_not_called()

	def test_newer_order_blocks_late_notification(self):
		self.doc.docstatus = 2
		with patch("crm_integration.crm_integration.order_revision.order_names",
			return_value=[frappe._dict(name="SO-1"), frappe._dict(name="SO-NEW")]):
			with self.assertRaises(service.OrderRejectionConflict):
				service.validate_notification_identity(self.doc, self.record)

	def test_resubmission_requires_acknowledged_mes_rejection(self):
		with patch(MODULE + "require_schema"), patch.object(frappe.db, "get_value") as lookup:
			for status in ("Pending", "Failed"):
				lookup.return_value = status
				with self.subTest(status=status), self.assertRaises(service.MESRejectionNotificationPending):
					service.assert_mes_rejection_notified(self.doc)
			lookup.return_value = None
			with self.assertRaises(service.OrderRejectionConflict):
				service.assert_mes_rejection_notified(self.doc)
			lookup.return_value = "Notified"
			self.assertTrue(service.assert_mes_rejection_notified(self.doc))
		self.assertEqual(lookup.call_args.args[1]["company"], self.doc.company)
		self.assertTrue(lookup.call_args.kwargs["for_update"])

	def test_ordinary_financial_rejection_keeps_existing_resubmission_rules(self):
		self.doc.get.side_effect = lambda key, default=None: "Rejected" if key == "custom_process_status" else default
		with patch.object(frappe.db, "exists") as exists:
			self.assertFalse(service.assert_mes_rejection_notified(self.doc))
			exists.assert_not_called()

	def test_crm_acknowledgement_requires_positive_business_outcome(self):
		for payload in (
			None, "OK", [], {}, {"code": 200}, {"success": "true"}, {"success": True, "data": None},
			{"success": True, "data": {"code": 200}}, {"success": True, "data": {"success": False}},
			{"success": False, "data": {"success": True}},
			{"code": 200, "data": {"success": True, "code": "ORDER_LOCKED"}},
			{"code": 409, "data": {"success": True, "code": 0}},
			{"code": 100200, "success": True},
			{"code": 100200, "data": {"code": "0"}},
			{"code": 100200, "data": {"success": False, "code": "0"}},
			{"code": 100200, "data": {"success": True, "code": "ORDER_LOCKED"}},
			{"code": 100200, "data": {"success": True, "code": 100200}},
		):
			with self.subTest(payload=payload):
				self.assertFalse(crm_status_acknowledged(payload))
		for payload in (
			{"success": True}, {"success": True, "code": 200},
			{"code": 200, "data": {"success": True, "code": 0}},
			{"success": True, "data": {"success": True, "code": "200"}},
			{"code": 100200, "data": {"success": True, "code": "0"}},
			{"code": "100200", "data": {"success": True, "code": 0}},
		):
			with self.subTest(payload=payload):
				self.assertTrue(crm_status_acknowledged(payload))

	def test_recovery_is_bounded(self):
		with patch.object(frappe.db, "exists", return_value=True), patch.object(frappe, "get_all", return_value=["REQ-1"]) as query, patch(MODULE + "enqueue_notification") as enqueue:
			service.recover_notifications()
		self.assertEqual(query.call_args.kwargs["limit_page_length"], service.RECOVERY_BATCH_SIZE)
		enqueue.assert_called_once_with("REQ-1")

	def test_queue_ids_are_stable_and_do_not_collide_after_frappe_normalization(self):
		with patch.object(frappe, "enqueue") as enqueue:
			for name in ("REQ:1", "REQ|1", "REQ:1"):
				service.enqueue_notification(name)
		options = [call.kwargs for call in enqueue.call_args_list]
		self.assertEqual(options[0]["job_id"], options[2]["job_id"])
		self.assertNotEqual(options[0]["job_id"], options[1]["job_id"])
		self.assertTrue(all(row["deduplicate"] and row["queue"] == "short" for row in options))

	def test_queue_unavailability_preserves_the_committed_outbox(self):
		with patch.object(frappe, "enqueue", side_effect=ConnectionError), patch.object(frappe, "logger"), \
			patch.object(frappe.db, "rollback") as rollback:
			service.enqueue_notification("REQ-1")
		rollback.assert_not_called()

	def test_retry_requires_administrator(self):
		with patch.object(frappe, "only_for", side_effect=frappe.PermissionError):
			with self.assertRaises(frappe.PermissionError):
				service.retry_notification("MES-R-1")
