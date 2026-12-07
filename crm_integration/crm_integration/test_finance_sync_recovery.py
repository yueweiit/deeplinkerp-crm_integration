"""Exercise engine-level rollback, including loss of writes before a log deadlock."""
import json
import traceback
from contextlib import nullcontext
from copy import deepcopy
from unittest import TestCase
from unittest.mock import MagicMock, patch

import frappe
from requests import Response

from crm_integration.crm_integration import finance_release, sales_order as flow


class TestFinanceSyncRecovery(TestCase):
	def setUp(self):
		self.durable = {
			"order": dict(name="SO-RECOVERY", company="TEST", docstatus=1,
				custom_crm_order_no="CRM-RECOVERY", custom_process_status=flow.DEPOSIT_CONFIRMATION_PROCESSING,
				custom_crm_approval_round=0, custom_crm_production_started=1,
				custom_crm_production_milestone="REACHED", custom_crm_finance_approval_state="ATTEMPTED"),
			"audit": dict(name="AUDIT-RECOVERY", status="Pending"), "logs": [],
		}
		self.working = deepcopy(self.durable)
		self.log_failures = 0
		self.log_failure_event = "Confirmed Deposit Push Production"
		self.audit_failures = 0
		self.audit_error_type = frappe.QueryDeadlockError
		self.commit_snapshots = []
		self.enterContext(patch.object(frappe, "db", MagicMock()))
		self.enterContext(patch.object(frappe, "get_doc", side_effect=self.get_doc))
		self.latest = self.enterContext(patch.object(frappe.db, "get_value",
			side_effect=lambda *a, **kw: frappe._dict(deepcopy(self.working["audit"]))))
		self.enterContext(patch.object(flow, "crm_sales_order_creation_lock", side_effect=lambda *a: nullcontext()))
		self.enterContext(patch.object(flow, "is_crm_integration_enabled", return_value=True))
		self.enterContext(patch.object(flow, "get_crm_status_api_url", return_value="https://crm.invalid/status"))
		self.enterContext(patch.object(flow, "get_crm_status_api_key", return_value="not-a-real-key"))
		self.enterContext(patch.object(flow, "get_crm_status_api_verify_ssl", return_value=True))
		self.enterContext(patch.object(flow.time, "sleep"))
		self.enterContext(patch.object(frappe, "log_error"))
		self.logger = self.enterContext(patch.object(frappe, "logger"))
		self.rollback = self.enterContext(patch.object(frappe.db, "rollback", side_effect=self.rollback_transaction))
		self.commit = self.enterContext(patch.object(frappe.db, "commit", side_effect=self.commit_transaction))
		self.create_log = self.enterContext(patch.object(flow, "create_crm_log", side_effect=self.write_log))
		self.update_log = self.enterContext(patch.object(flow, "update_crm_log"))
		self.audit = self.enterContext(patch.object(finance_release, "update_finance_audit", side_effect=self.write_audit))
		self.post = self.enterContext(patch.object(flow.requests, "post", return_value=self.crm_response()))
		self.sync = self.enterContext(patch.object(flow, "run_confirm_deposit_sync", side_effect=lambda doc:
			flow.push_sales_order_status_to_crm(doc, flow.CRM_STATUS_CONFIRMED_DEPOSIT_PUSH_PRODUCTION)))

	def crm_response(self):
		response = Response()
		response.status_code = 409
		response.url = "https://crm.invalid/status"
		response.headers["Content-Type"] = "application/json"
		response._content = json.dumps({"code": 100200, "data": {"success": False, "message": "CRM订单不存在"}}).encode()
		return response

	def get_doc(self, doctype, name, **kwargs):
		self.assertEqual((doctype, name), ("Sales Order", "SO-RECOVERY"))
		doc = frappe._dict(deepcopy(self.working["order"]))
		doc.db_set = lambda field, value, **kw: self.working["order"].update({field: value})
		doc.notify_update = MagicMock()
		return doc

	def rollback_transaction(self):
		self.working = deepcopy(self.durable)

	def commit_transaction(self):
		self.durable = deepcopy(self.working)
		self.commit_snapshots.append(deepcopy(self.durable))

	def write_log(self, **values):
		if self.log_failures and values["status"] == "Failed" and values["event"] == self.log_failure_event:
			self.log_failures -= 1
			# InnoDB rolls back BEFORE raising; no explicit application rollback is needed.
			self.rollback_transaction()
			raise frappe.QueryDeadlockError("deadlock while allocating CRM log number")
		self.working["logs"].append(deepcopy(values))
		return frappe._dict(name="TEST-LOG")

	def write_audit(self, name, order_name, status, process_status, *, reason_code=None):
		self.assertEqual((name, order_name), ("AUDIT-RECOVERY", "SO-RECOVERY"))
		if self.audit_failures:
			self.audit_failures -= 1
			if self.audit_error_type is frappe.QueryDeadlockError:
				self.rollback_transaction()
			raise self.audit_error_type("audit lock conflict")
		self.working["audit"].update(status=status, process_status=process_status)
		if reason_code:
			self.working["audit"]["reason_code"] = reason_code

	def run_failed_job(self, error_type=frappe.ValidationError):
		with self.assertRaises(error_type) as caught:
			flow.confirm_deposit_and_push_to_mes_job("SO-RECOVERY", "AUDIT-RECOVERY")
		self.sync.assert_called_once()
		self.post.assert_called_once()
		return caught.exception

	def assert_recovered(self):
		self.assertEqual(self.durable["order"]["custom_process_status"], flow.PENDING_DEPOSIT_CONFIRMATION)
		self.assertEqual(self.durable["audit"]["status"], "Failed")
		self.assertEqual(self.durable["order"]["custom_crm_production_started"], 1)
		self.assertEqual(self.durable["order"]["custom_crm_production_milestone"], "REACHED")
		self.assertEqual(self.durable["order"]["custom_crm_finance_approval_state"], "ATTEMPTED")
		# The first commit contains both business writes and no optional diagnostic rows.
		first = self.commit_snapshots[0]
		self.assertEqual(first["order"]["custom_process_status"], flow.PENDING_DEPOSIT_CONFIRMATION)
		self.assertEqual(first["audit"]["status"], "Failed")
		self.assertFalse(first["logs"])

	def test_zero_order_recovery_commits_waiting_state_and_reason_together(self):
		self.sync.side_effect = flow.ZeroOrderTotalError(flow.zero_order_total_message(self.durable["order"]))
		with self.assertRaises(flow.ZeroOrderTotalError):
			flow.confirm_deposit_and_push_to_mes_job("SO-RECOVERY", "AUDIT-RECOVERY")
		self.assert_recovered()
		self.assertEqual(self.commit_snapshots[0]["audit"]["reason_code"], flow.ZERO_ORDER_TOTAL)
		self.post.assert_not_called()

	def test_log_deadlock_cannot_undo_committed_order_and_audit(self):
		self.log_failures = 1
		self.run_failed_job()
		self.assert_recovered()
		self.assertEqual(len(self.durable["logs"]), 2)
		self.assertTrue(all(log["http_status_code"] == 409 for log in self.durable["logs"]))

	def test_second_log_deadlock_retries_both_logs_without_duplicates(self):
		self.log_failure_event = "Confirm Deposit External Sync"
		self.log_failures = 1
		self.run_failed_job()
		self.assert_recovered()
		self.assertEqual(len(self.durable["logs"]), 2)

	def test_persistent_log_deadlocks_leave_order_retryable_and_preserve_http_error(self):
		self.log_failures = 10
		error = self.run_failed_job()
		self.assert_recovered()
		self.assertEqual(self.log_failures, 7)
		self.assertFalse(self.durable["logs"])
		self.assertEqual(error.crm_status_failure["http_status_code"], 409)
		self.logger.return_value.error.assert_called_once()

	def test_audit_deadlock_retries_entire_local_recovery_without_another_http_request(self):
		self.audit_failures = 1
		self.run_failed_job()
		self.assert_recovered()
		self.assertEqual(self.audit.call_count, 2)

	def test_audit_timeout_rolls_back_partial_order_write_before_retry(self):
		self.audit_error_type = frappe.QueryTimeoutError
		self.audit_failures = 1
		self.run_failed_job()
		self.assert_recovered()
		self.assertEqual(self.audit.call_count, 2)

	def test_exhausted_recovery_is_explicit_failure_and_does_not_commit_partial_state(self):
		self.audit_failures = 10
		self.run_failed_job(frappe.QueryDeadlockError)
		self.assertEqual(self.audit.call_count, 3)
		self.commit.assert_not_called()
		self.assertEqual(self.durable["order"]["custom_process_status"], flow.DEPOSIT_CONFIRMATION_PROCESSING)
		self.assertEqual(self.durable["audit"]["status"], "Pending")

	def test_commit_response_loss_is_not_retried(self):
		def ambiguous_commit():
			self.commit_transaction()
			raise ConnectionError("commit response lost")
		self.commit.side_effect = ambiguous_commit
		self.run_failed_job(ConnectionError)
		self.assert_recovered()
		self.audit.assert_called_once()
		self.commit.assert_called_once()

	def test_late_job_cannot_reset_newer_confirmation(self):
		self.working["audit"]["name"] = "NEWER-AUDIT"
		self.commit_transaction()
		self.assertFalse(flow.persist_deposit_confirmation_failure("SO-RECOVERY", "AUDIT-RECOVERY", "CRM-RECOVERY"))
		self.audit.assert_not_called()
		self.commit.assert_not_called()
		self.assertEqual(self.durable["audit"]["status"], "Pending")

	def test_cancelled_or_advanced_order_is_not_reset(self):
		original = deepcopy(self.working["order"])
		for changes in ({"docstatus": 2}, {"custom_process_status": flow.PENDING_PRODUCTION},
			{"custom_crm_order_no": "ANOTHER-CRM-ORDER"}):
			with self.subTest(changes=changes):
				self.working["order"] = deepcopy(original)
				self.working["order"].update(changes)
				self.commit_transaction()
				self.assertFalse(flow.persist_deposit_confirmation_failure("SO-RECOVERY", "AUDIT-RECOVERY", "CRM-RECOVERY"))
				self.audit.assert_not_called()
				self.commit.assert_not_called()

	def test_already_resolved_audit_is_not_rewritten(self):
		self.working["audit"]["status"] = "Success"
		self.commit_transaction()
		self.assertFalse(flow.persist_deposit_confirmation_failure("SO-RECOVERY", "AUDIT-RECOVERY", "CRM-RECOVERY"))
		self.audit.assert_not_called()
		self.commit.assert_not_called()

	def test_recovery_is_noop_when_repeated(self):
		self.assertTrue(flow.persist_deposit_confirmation_failure("SO-RECOVERY", "AUDIT-RECOVERY", "CRM-RECOVERY"))
		self.assertFalse(flow.persist_deposit_confirmation_failure("SO-RECOVERY", "AUDIT-RECOVERY", "CRM-RECOVERY"))
		self.audit.assert_called_once()
		self.commit.assert_called_once()

	def test_legacy_job_without_audit_cannot_reset_a_new_audited_attempt(self):
		self.assertFalse(flow.persist_deposit_confirmation_failure("SO-RECOVERY", None, "CRM-RECOVERY"))
		self.commit.assert_not_called()

	def test_legacy_job_without_any_audit_still_recovers(self):
		self.latest.side_effect = lambda *a, **kw: None
		self.assertTrue(flow.persist_deposit_confirmation_failure("SO-RECOVERY", None, "CRM-RECOVERY"))
		self.assertEqual(self.durable["order"]["custom_process_status"], flow.PENDING_DEPOSIT_CONFIRMATION)
		self.audit.assert_not_called()

	def test_deadlock_recording_http_failure_preserves_sanitized_crm_evidence(self):
		self.update_log.side_effect = frappe.QueryDeadlockError("log update deadlock")
		self.post.return_value.url = "https://crm.invalid/status?token=private-value"
		error = self.run_failed_job(frappe.QueryDeadlockError)
		self.assert_recovered()
		self.assertEqual(error.crm_status_failure["response_payload"]["data"]["message"], "CRM订单不存在")
		self.assertNotIn("private-value", "".join(traceback.format_exception(error)))
		self.assertNotIn("private-value", json.dumps(self.durable["logs"]))
