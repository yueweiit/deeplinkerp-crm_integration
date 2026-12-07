import hashlib
import json
from contextlib import contextmanager, nullcontext
from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import UnitTestCase

from crm_integration.crm_integration.api import get_crm_order_operation_result
from crm_integration.crm_integration.order_revision import (
	CRMOrderConflict,
	apply_items,
	check_version,
	current_order,
	describe_order,
	execute_revoke,
	execute_resubmit,
	execute_update,
	get_order_state,
	get_operation_result,
	assert_editable,
	assert_revokeable,
	eligibility,
	linked_facts,
	lock_expected_order,
	order_names,
	production_milestone,
	normalize_revision_date,
	run_operation,
	sync_header_delivery_date,
	validate_financial_revision,
	validate_operation,
	validate_sales_team_revision,
)
from crm_integration.crm_integration.sales_order import protect_crm_order_identity


class TestCRMOrderRevision(UnitTestCase):
	def test_r5_api_is_whitelisted_and_forwards_operation_identity(self):
		with patch("crm_integration.crm_integration.order_revision.get_operation_result",
			return_value={"operationStatus": "SUCCEEDED"}) as get_result:
			result = get_crm_order_operation_result("OP-001", "CRM-001")

		self.assertEqual(result["operationStatus"], "SUCCEEDED")
		get_result.assert_called_once_with("OP-001", "CRM-001")
		self.assertIn(get_crm_order_operation_result, frappe.whitelisted)
		# Frappe v16 can register QUERY as an additional read-only alias for GET.
		allowed = set(frappe.allowed_http_methods_for_whitelisted_func[get_crm_order_operation_result])
		self.assertIn(allowed, ({"GET", "POST"}, {"GET", "POST", "QUERY"}))

	def make_revoke_payload(self):
		return {
			"operationId": "OP-001", "operationType": "ORDER_REVOKE",
			"crmOrderNo": "CRM-001", "crmOrderId": "CRM-ID", "erpOrderId": "SO-001",
			"crmApprovalRound": 1, "expectedErpVersion": "ERP-V1",
			"operator": {"id": "USER-1"}, "reason": "撤回审批",
		}

	def test_new_operation_commits_result_with_business_change(self):
		op = MagicMock()
		with (
			patch("crm_integration.crm_integration.order_revision.validate_crm_api_user"),
			patch("crm_integration.crm_integration.order_revision.crm_sales_order_creation_lock", return_value=nullcontext()),
			patch.object(frappe.db, "get_value", return_value=None),
			patch.object(frappe.db, "savepoint"),
			patch.object(frappe.db, "commit") as commit,
			patch.object(frappe, "get_doc", return_value=op),
		):
			result = run_operation(self.make_revoke_payload(), "ORDER_REVOKE",
				lambda _: {"operationStatus": "SUCCEEDED", "revokedErpOrderId": "SO-001"})
		self.assertEqual(op.status, "SUCCEEDED")
		self.assertEqual(result["operationId"], "OP-001")
		op.insert.assert_called_once()
		op.save.assert_called_once()
		commit.assert_called_once()

	def test_transaction_failure_does_not_use_lost_savepoint_or_commit_operation(self):
		for error_type in (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
			with (self.subTest(error_type=error_type),
				patch("crm_integration.crm_integration.order_revision.validate_crm_api_user"),
				patch("crm_integration.crm_integration.order_revision.crm_sales_order_creation_lock", return_value=nullcontext()),
				patch.object(frappe.db, "get_value", return_value=None),
				patch.object(frappe.db, "savepoint"),
				patch.object(frappe.db, "rollback") as rollback,
				patch.object(frappe.db, "commit") as commit,
				patch.object(frappe, "get_doc") as get_doc):
				error = error_type("transaction invalidated by logging")
				with self.assertRaises(error_type) as caught:
					run_operation(self.make_revoke_payload(), "ORDER_REVOKE", MagicMock(side_effect=error))
				self.assertIs(caught.exception, error)
				rollback.assert_called_once_with()
				commit.assert_not_called()
				get_doc.return_value.save.assert_not_called()

	def test_rejected_operation_rolls_back_business_and_persists_result(self):
		op = MagicMock()
		with (
			patch("crm_integration.crm_integration.order_revision.validate_crm_api_user"),
			patch("crm_integration.crm_integration.order_revision.crm_sales_order_creation_lock", return_value=nullcontext()),
			patch.object(frappe.db, "get_value", return_value=None),
			patch.object(frappe.db, "savepoint"),
			patch.object(frappe.db, "rollback") as rollback,
			patch.object(frappe.db, "commit") as commit,
			patch.object(frappe, "get_doc", return_value=op),
		):
			def reject(_):
				raise CRMOrderConflict("订单已出库")

			result = run_operation(self.make_revoke_payload(), "ORDER_REVOKE", reject)
		self.assertEqual(result["operationStatus"], "REJECTED")
		self.assertFalse(result["sideEffects"])
		rollback.assert_called_once_with(save_point="crm_order_business")
		commit.assert_called_once()

	def test_current_order_ignores_cancelled_history(self):
		rows = [
			frappe._dict(name="SO-OLD", docstatus=2, custom_crm_order_id="CRM-ID"),
			frappe._dict(name="SO-NEW", docstatus=1, custom_crm_order_id="CRM-ID"),
		]
		with (
			patch("crm_integration.crm_integration.order_revision.order_names", return_value=rows),
			patch.object(frappe, "get_doc", return_value=frappe._dict(name="SO-NEW")),
		):
			current, history = current_order("CRM-001", "SO-NEW", "CRM-ID")
		self.assertEqual(current.name, "SO-NEW")
		self.assertEqual(len(history), 2)

	def test_history_uses_creation_order_with_a_stable_tiebreaker(self):
		with patch.object(frappe, "get_all", return_value=[]) as get_all:
			order_names("CRM-001")
		self.assertEqual(get_all.call_args.kwargs["order_by"], "creation asc, name asc")
		self.assertEqual(get_all.call_args.kwargs["limit_page_length"], 0)

	def test_current_order_rejects_two_active_orders(self):
		rows = [frappe._dict(name=name, docstatus=1) for name in ("SO-A", "SO-B")]
		with patch("crm_integration.crm_integration.order_revision.order_names", return_value=rows):
			with self.assertRaises(CRMOrderConflict):
				current_order("CRM-001")

	def test_operation_id_cannot_be_reused_with_different_payload(self):
		payload = {
			"operationId": "OP-001", "operationType": "ORDER_REVOKE",
			"crmOrderNo": "CRM-001", "crmOrderId": "CRM-ID", "erpOrderId": "SO-001",
			"crmApprovalRound": 1, "expectedErpVersion": "2026-10-09 12:00:00",
			"operator": {"id": "USER-1"}, "reason": "撤回审批",
		}
		with (
			patch("crm_integration.crm_integration.order_revision.validate_crm_api_user"),
			patch("crm_integration.crm_integration.order_revision.crm_sales_order_creation_lock", return_value=nullcontext()),
			patch.object(frappe.db, "get_value", return_value=("another-hash", "{}", "SUCCEEDED")),
			self.assertRaises(CRMOrderConflict),
		):
			run_operation(payload, "ORDER_REVOKE", MagicMock())

	def test_stale_erp_version_is_rejected_under_row_lock(self):
		with patch.object(frappe.db, "get_value", return_value="newer-version") as get_value:
			with self.assertRaises(CRMOrderConflict):
				lock_expected_order({"erpOrderId": "SO-001", "expectedErpVersion": "older-version"})
		get_value.assert_called_once_with("Sales Order", "SO-001", "modified", for_update=True)

	def test_structural_edit_after_mes_push_is_rejected(self):
		row = frappe._dict(name="ROW-1", item_code="ITEM-1", qty=10,
			custom_crm_order_item_id="LINE-1", delivered_qty=0, work_order_qty=0,
			billed_amt=0, produced_qty=0)
		row.set = lambda field, value: row.__setitem__(field, value)
		doc = MagicMock(items=[row], custom_process_status="Pending Production")
		facts = {"workOrders": [], "productionPlans": [], "stockEntries": [], "stockReservations": []}
		with self.assertRaisesRegex(CRMOrderConflict, "STRUCTURAL_CHANGE_BLOCKED"):
				apply_items(doc, [{"action": "UPDATE", "crmOrderItemId": "LINE-1",
					"erpOrderItemId": "ROW-1", "qty": 12}], facts)

	def test_all_revisions_after_mes_push_are_rejected(self):
		doc = MagicMock(company="Company", status="Submitted", custom_process_status="Pending Production",
			items=[frappe._dict(delivered_qty=0)])
		doc.get.return_value = None
		facts = {"deliveryNotes": [], "mesPush": {"lastPushStatus": "Success"}}
		with patch("crm_integration.crm_integration.order_revision.is_crm_integration_enabled", return_value=True):
			self.assertEqual(eligibility(doc, facts)[0], "MES_PUSHED")
			with self.assertRaisesRegex(CRMOrderConflict, "MES_PUSHED"):
				assert_editable(doc, facts)

	def test_e3_acknowledgement_blocks_revision_after_status_rollback(self):
		doc = MagicMock(company="Company", status="Submitted",
			custom_process_status="Pending Deposit Confirmation",
			items=[frappe._dict(delivered_qty=0)])
		doc.get.side_effect = lambda field: 1 if field == "custom_crm_production_started" else None
		facts = {"deliveryNotes": [], "mesPush": {"lastPushStatus": None}}
		with patch("crm_integration.crm_integration.order_revision.is_crm_integration_enabled", return_value=True):
			self.assertEqual(eligibility(doc, facts)[0], "PRODUCTION_STARTED")
			with self.assertRaisesRegex(CRMOrderConflict, "PRODUCTION_STARTED"):
				assert_editable(doc, facts)

	def test_r1_marks_new_preproduction_order_editable_and_not_started(self):
		doc = MagicMock(company="Company", status="Submitted",
			custom_process_status="Pending Deposit Confirmation",
			items=[frappe._dict(delivered_qty=0)])
		doc.get.side_effect = lambda field: "NOT_STARTED" if field == "custom_crm_production_milestone" else None
		facts = {"deliveryNotes": [], "stockEntries": [], "mesPush": {"lastPushStatus": None},
			"workOrders": [], "productionPlans": [], "advancePaid": 0,
			"paymentEntries": [], "salesInvoices": []}
		with (
			patch("crm_integration.crm_integration.order_revision.is_crm_integration_enabled", return_value=True),
			patch("crm_integration.crm_integration.order_revision.linked_facts", return_value=facts),
		):
			state = describe_order(doc, [])
		self.assertTrue(state["canEdit"])
		self.assertTrue(state["canRevoke"])
		self.assertIs(state["productionMilestone"]["reached"], False)
		doc.custom_process_status = "Pending Final Payment"
		with patch("crm_integration.crm_integration.order_revision.linked_facts", return_value=facts):
			later_state = describe_order(doc, [])
		self.assertIsNone(later_state["productionMilestone"]["reached"])

	def test_r1_reports_trade_order_as_not_produced_after_finance_approval(self):
		doc = MagicMock(company="Company", status="Submitted",
			custom_process_status="Pending Final Payment",
			items=[frappe._dict(delivered_qty=0)])
		doc.get.side_effect = lambda field: {
			"custom_crm_production_milestone": "NOT_STARTED",
			"custom_crm_fulfillment_route": "DIRECT",
		}.get(field)
		facts = {"deliveryNotes": [], "stockEntries": [], "mesPush": {"lastPushStatus": None},
			"workOrders": [], "productionPlans": [], "advancePaid": 0,
			"paymentEntries": [], "salesInvoices": []}
		with patch("crm_integration.crm_integration.order_revision.is_crm_integration_enabled", return_value=True):
			self.assertEqual(eligibility(doc, facts)[0], "STAGE_LOCKED")
		self.assertEqual(production_milestone(doc, facts),
			{"reached": False, "source": "ERP direct fulfillment", "time": None})

	def test_unconfirmed_trade_finance_callback_blocks_revision_after_status_restored(self):
		doc = MagicMock(company="Company", status="Submitted",
			custom_process_status="Pending Deposit Confirmation",
			items=[frappe._dict(delivered_qty=0)])
		doc.get.side_effect = lambda field: {
			"custom_crm_production_milestone": "NOT_STARTED",
			"custom_crm_finance_approval_state": "ATTEMPTED",
		}.get(field)
		facts = {"deliveryNotes": [], "stockEntries": [], "mesPush": {"lastPushStatus": None}}
		with patch("crm_integration.crm_integration.order_revision.is_crm_integration_enabled", return_value=True):
			self.assertEqual(eligibility(doc, facts)[0], "FINANCE_APPROVAL_UNKNOWN")

	def test_r1_unknown_production_blocks_edit_but_allows_revoke(self):
		doc = MagicMock(company="Company", status="Submitted",
			custom_process_status="Pending Deposit Confirmation",
			items=[frappe._dict(delivered_qty=0)])
		doc.get.return_value = None
		facts = {"deliveryNotes": [], "stockEntries": [], "mesPush": {"lastPushStatus": None},
			"workOrders": [], "productionPlans": [], "advancePaid": 0,
			"paymentEntries": [], "salesInvoices": []}
		with (
			patch("crm_integration.crm_integration.order_revision.is_crm_integration_enabled", return_value=True),
			patch("crm_integration.crm_integration.order_revision.linked_facts", return_value=facts),
		):
			state = describe_order(doc, [])
			self.assertEqual(eligibility(doc, facts)[0], "PRODUCTION_UNKNOWN")
			assert_revokeable(doc, facts)
			with self.assertRaisesRegex(CRMOrderConflict, "PRODUCTION_UNKNOWN"):
				assert_editable(doc, facts)
		self.assertFalse(state["canEdit"])
		self.assertTrue(state["canRevoke"])
		self.assertIsNone(state["productionMilestone"]["reached"])

	def test_reached_milestone_blocks_edit_even_if_legacy_flag_is_missing(self):
		doc = MagicMock(company="Company", status="Submitted",
			custom_process_status="Pending Deposit Confirmation",
			items=[frappe._dict(delivered_qty=0)])
		doc.get.side_effect = lambda field: "REACHED" if field == "custom_crm_production_milestone" else None
		facts = {"deliveryNotes": [], "stockEntries": [], "mesPush": {"lastPushStatus": None}}
		with patch("crm_integration.crm_integration.order_revision.is_crm_integration_enabled", return_value=True):
			self.assertEqual(eligibility(doc, facts)[0], "PRODUCTION_STARTED")

	def test_delivery_blocks_revoke_even_after_production_started(self):
		doc = MagicMock(company="Company", status="Submitted",
			custom_process_status="Pending Production",
			items=[frappe._dict(name="ROW-1", delivered_qty=0)])
		doc.get.side_effect = lambda field: 1 if field == "custom_crm_production_started" else None
		facts = {"deliveryNotes": ["DN-001"], "mesPush": {"lastPushStatus": "Success"},
			"workOrders": [], "productionPlans": [], "stockEntries": [],
			"advancePaid": 0, "paymentEntries": [], "salesInvoices": []}
		with patch("crm_integration.crm_integration.order_revision.is_crm_integration_enabled", return_value=True):
			for delivery_notes, delivered_qty in ((["DN-001"], 0), ([], 1)):
				facts["deliveryNotes"] = delivery_notes
				doc.items[0].delivered_qty = delivered_qty
				self.assertEqual(eligibility(doc, facts)[0], "DELIVERED")
				with self.assertRaisesRegex(CRMOrderConflict, "DELIVERED"):
					assert_revokeable(doc, facts)
				with patch("crm_integration.crm_integration.order_revision.linked_facts", return_value=facts):
					state = describe_order(doc, [])
				self.assertFalse(state["canRevoke"])
				self.assertEqual(state["reasonCode"], "DELIVERED")

	def test_add_item_requires_explicit_finite_nonnegative_rate(self):
		doc = MagicMock(items=[], name="SO-001", custom_process_status="Pending Deposit Confirmation")
		facts = {"workOrders": [], "productionPlans": [], "stockEntries": [], "stockReservations": []}
		change = {"action": "ADD", "crmOrderItemId": "LINE-2", "item_code": "ITEM-2", "qty": 2}
		with patch("erpnext.controllers.accounts_controller.set_order_defaults") as defaults:
			for rate in (None, "bad", "NaN", "Infinity", -1, True):
				request = {**change, **({} if rate is None else {"rate": rate})}
				with self.assertRaisesRegex(frappe.ValidationError, "rate"):
					apply_items(doc, [request], facts)
			defaults.assert_not_called()
			defaults.return_value = frappe._dict(item_code="ITEM-2")
			self.assertEqual(apply_items(doc, [{**change, "rate": 0}], facts), (True, True))
		doc.append.assert_called_once()

	def test_r2_add_and_update_preserve_explicit_item_source(self):
		order = frappe.get_doc({"doctype": "Sales Order", "custom_process_status": "Pending Deposit Confirmation",
			"items": [{"item_code": "ITEM-1", "custom_crm_order_item_id": "LINE-1",
				"custom_product_source": "EXTERNAL_PURCHASE"}]})
		order.name = "SO-001"
		facts = {"workOrders": [], "productionPlans": [], "stockEntries": [], "stockReservations": []}
		with patch("erpnext.controllers.accounts_controller.set_order_defaults",
			return_value=frappe._dict(item_code="ITEM-2", delivery_date="2026-10-21")):
			self.assertEqual(apply_items(order, [{"action": "ADD", "crmOrderItemId": "LINE-2",
				"item_code": "ITEM-2", "qty": 1, "rate": 0,
				"custom_product_source": "EXTERNAL_PURCHASE"}], facts), (True, True))
		self.assertEqual(order.items[-1].custom_product_source, "EXTERNAL_PURCHASE")
		self.assertEqual(apply_items(order, [{"action": "UPDATE", "crmOrderItemId": "LINE-2",
			"custom_product_source": "SELF_DEVELOPED"}], facts), (True, False))
		self.assertEqual(order.items[-1].custom_product_source, "SELF_DEVELOPED")

	def test_r2_rejects_source_mismatch_before_saving_trade_order(self):
		row = frappe._dict(name="ROW-1", item_code="ITEM-1", qty=1,
			custom_product_source="EXTERNAL_PURCHASE", custom_crm_order_item_id="LINE-1")
		doc = MagicMock(name="SO-001", items=[row], custom_crm_revision=1,
			custom_product_source="EXTERNAL_PURCHASE", custom_process_status="Pending Deposit Confirmation",
			flags=frappe._dict())
		doc.get.side_effect = lambda field: getattr(doc, field, None)
		payload = {"crmOrderNo": "CRM-001", "erpOrderId": "SO-001", "crmOrderId": "CRM-ID",
			"expectedCrmRevision": 1, "targetCrmRevision": 2, "crmApprovalRound": 1,
			"items": [{"action": "ADD", "crmOrderItemId": "LINE-2", "item_code": "ITEM-2",
				"qty": 1, "rate": 0}]}
		facts = {"purchaseOrders": [], "workOrders": [], "productionPlans": [],
			"stockEntries": [], "stockReservations": [], "advancePaid": 0,
			"paymentEntries": [], "salesInvoices": [], "mesPush": {}}
		def append_missing_row(_doc, _changes, _facts):
			_doc.items.append(frappe._dict(name="ROW-2", item_code="ITEM-2", qty=1))
			return True, True
		with (patch("crm_integration.crm_integration.order_revision.lock_expected_order"),
			patch("crm_integration.crm_integration.order_revision.current_order", return_value=(doc, [])),
			patch("crm_integration.crm_integration.order_revision.check_version"),
			patch("crm_integration.crm_integration.order_revision.linked_facts", return_value=facts),
			patch("crm_integration.crm_integration.order_revision.assert_editable"),
			patch("crm_integration.crm_integration.order_revision.apply_items", side_effect=append_missing_row)):
			with self.assertRaisesRegex(frappe.ValidationError, "订单头产品来源"):
				execute_update(payload)
			doc.save.assert_not_called()

	def test_r2_blocks_header_source_change_after_production_started(self):
		doc = MagicMock(items=[frappe._dict(item_code="ITEM-1", qty=1,
			custom_product_source="SELF_DEVELOPED")], custom_crm_revision=1,
			custom_product_source="SELF_DEVELOPED", custom_process_status="Pending Production",
			flags=frappe._dict())
		doc.get.side_effect = lambda field: getattr(doc, field, None)
		doc.set.side_effect = lambda field, value: setattr(doc, field, value)
		payload = {"crmOrderNo": "CRM-001", "erpOrderId": "SO-001", "crmOrderId": "CRM-ID",
			"expectedCrmRevision": 1, "targetCrmRevision": 2, "crmApprovalRound": 1,
			"header": {"custom_product_source": "EXTERNAL_PURCHASE"}}
		facts = {"purchaseOrders": [], "workOrders": [], "productionPlans": [],
			"stockEntries": [], "stockReservations": [], "advancePaid": 0,
			"paymentEntries": [], "salesInvoices": [], "mesPush": {"lastPushStatus": "Success"}}
		with (patch("crm_integration.crm_integration.order_revision.lock_expected_order"),
			patch("crm_integration.crm_integration.order_revision.current_order", return_value=(doc, [])),
			patch("crm_integration.crm_integration.order_revision.check_version"),
			patch("crm_integration.crm_integration.order_revision.linked_facts", return_value=facts),
			patch("crm_integration.crm_integration.order_revision.assert_editable"),
			patch.object(frappe.db, "has_column", return_value=True)):
			with self.assertRaisesRegex(CRMOrderConflict, "STRUCTURAL_CHANGE_BLOCKED"):
				execute_update(payload)
			doc.save.assert_not_called()

	def test_add_and_update_item_dates_pass_erp_delivery_date_validation(self):
		order = frappe.get_doc({
			"doctype": "Sales Order", "order_type": "Sales", "skip_delivery_note": 0,
			"transaction_date": date(2026, 10, 20), "delivery_date": date(2026, 10, 20),
			"custom_process_status": "Pending Deposit Confirmation",
			"items": [{"item_code": "ITEM-1", "delivery_date": date(2026, 10, 20),
				"custom_crm_order_item_id": "LINE-1"}],
		})
		order.name = "SO-001"
		facts = {"workOrders": [], "productionPlans": [], "stockEntries": [], "stockReservations": []}
		with patch("erpnext.controllers.accounts_controller.set_order_defaults",
			return_value=frappe._dict(item_code="ITEM-2", delivery_date="2026-10-21")):
			apply_items(order, [{"action": "ADD", "crmOrderItemId": "LINE-2",
				"item_code": "ITEM-2", "qty": 1, "rate": 0, "delivery_date": "2026-10-21"}], facts)
		self.assertEqual(order.items[-1].delivery_date, date(2026, 10, 21))
		order.validate_delivery_date()
		apply_items(order, [{"action": "UPDATE", "crmOrderItemId": "LINE-1",
			"delivery_date": "2026-10-22"}], facts)
		self.assertEqual(order.items[0].delivery_date, date(2026, 10, 22))
		order.validate_delivery_date()
		self.assertEqual(order.delivery_date, date(2026, 10, 22))

	def test_revision_dates_reject_invalid_values_without_using_today(self):
		self.assertEqual(normalize_revision_date("2026-10-21", "header.delivery_date"), date(2026, 10, 21))
		self.assertIsNone(normalize_revision_date(None, "header.po_date"))
		for value in ("2026-02-30", "21/10/2026", 20261021, True):
			with self.subTest(value=value), self.assertRaisesRegex(frappe.ValidationError, "YYYY-MM-DD"):
				normalize_revision_date(value, "items[].delivery_date")

	def test_add_item_normalizes_default_delivery_date_when_request_omits_it(self):
		order = frappe.get_doc({
			"doctype": "Sales Order", "order_type": "Sales", "skip_delivery_note": 0,
			"transaction_date": date(2026, 10, 20),
			"items": [{"item_code": "ITEM-1", "delivery_date": date(2026, 10, 20),
				"custom_crm_order_item_id": "LINE-1"}],
		})
		order.name = "SO-001"
		order.custom_process_status = "Pending Deposit Confirmation"
		facts = {"workOrders": [], "productionPlans": [], "stockEntries": [], "stockReservations": []}
		with patch("erpnext.controllers.accounts_controller.set_order_defaults",
			return_value=frappe._dict(item_code="ITEM-2", delivery_date="2026-10-21")):
			apply_items(order, [{"action": "ADD", "crmOrderItemId": "LINE-2",
				"item_code": "ITEM-2", "qty": 1, "rate": 0}], facts)
		self.assertEqual(order.items[-1].delivery_date, date(2026, 10, 21))
		order.validate_delivery_date()

	def test_header_delivery_date_updates_existing_and_defaulted_new_items(self):
		order = frappe.get_doc({
			"doctype": "Sales Order", "order_type": "Sales", "skip_delivery_note": 0,
			"transaction_date": date(2026, 10, 20), "delivery_date": date(2026, 10, 20),
			"custom_process_status": "Pending Deposit Confirmation",
			"items": [{"item_code": "ITEM-1", "delivery_date": date(2026, 10, 20),
				"custom_crm_order_item_id": "LINE-1"}],
		})
		order.name = "SO-001"
		old_date = order.delivery_date
		order.delivery_date = date(2026, 10, 30)
		changes = [{"action": "ADD", "crmOrderItemId": "LINE-2", "item_code": "ITEM-2", "qty": 1, "rate": 0}]
		facts = {"workOrders": [], "productionPlans": [], "stockEntries": [], "stockReservations": []}
		with patch("erpnext.controllers.accounts_controller.set_order_defaults",
			return_value=frappe._dict(item_code="ITEM-2", delivery_date="2026-10-20")):
			apply_items(order, changes, facts)
		sync_header_delivery_date(order, {"delivery_date": date(2026, 10, 30)}, changes, old_date)
		order.validate_delivery_date()
		self.assertEqual(order.delivery_date, date(2026, 10, 30))
		self.assertEqual([row.delivery_date for row in order.items], [date(2026, 10, 30)] * 2)

	def test_header_only_delivery_date_updates_existing_items(self):
		order = frappe.get_doc({
			"doctype": "Sales Order", "order_type": "Sales", "skip_delivery_note": 0,
			"transaction_date": date(2026, 10, 20), "delivery_date": date(2026, 10, 20),
			"items": [{"item_code": "ITEM-1", "delivery_date": date(2026, 10, 20)}],
		})
		old_date = order.delivery_date
		order.delivery_date = date(2026, 10, 30)
		sync_header_delivery_date(order, {"delivery_date": order.delivery_date}, None, old_date)
		order.validate_delivery_date()
		self.assertEqual(order.delivery_date, date(2026, 10, 30))
		self.assertEqual(order.items[0].delivery_date, date(2026, 10, 30))

	def test_header_delivery_date_rejects_conflicting_explicit_item_date(self):
		order = frappe.get_doc({
			"doctype": "Sales Order", "order_type": "Sales", "skip_delivery_note": 0,
			"delivery_date": date(2026, 10, 20),
			"items": [{"item_code": "ITEM-1", "delivery_date": date(2026, 10, 20),
				"custom_crm_order_item_id": "LINE-1"}],
		})
		order.delivery_date = date(2026, 10, 30)
		order.items[0].delivery_date = date(2026, 11, 1)
		changes = [{"action": "UPDATE", "crmOrderItemId": "LINE-1", "delivery_date": "2026-11-01"}]
		with self.assertRaisesRegex(CRMOrderConflict, "必须等于修订后明细的最晚交期"):
			sync_header_delivery_date(order, {"delivery_date": date(2026, 10, 30)}, changes,
				date(2026, 10, 20))

	def test_header_dates_are_normalized_before_saving(self):
		doc = MagicMock(items=[], custom_crm_revision=1, order_type="Sales", skip_delivery_note=0,
			delivery_date=date(2026, 10, 20),
			custom_process_status="Pending Deposit Confirmation", flags=frappe._dict(),
			payment_terms_template=None, payment_schedule=[],
			currency="USD", conversion_rate=1, grand_total=100, base_grand_total=100)
		doc.get.side_effect = lambda field: getattr(doc, field, None)
		doc.set.side_effect = lambda field, value: setattr(doc, field, value)
		payload = {"crmOrderNo": "CRM-001", "erpOrderId": "SO-001", "crmOrderId": "CRM-ID",
			"expectedCrmRevision": 1, "targetCrmRevision": 2, "crmApprovalRound": 1,
			"header": {"delivery_date": "2026-10-21", "po_date": "2026-10-20"}}
		facts = {"purchaseOrders": [], "workOrders": [], "productionPlans": [],
			"stockEntries": [], "stockReservations": [], "advancePaid": 0,
			"paymentEntries": [], "salesInvoices": [], "mesPush": {}}
		with (
			patch("crm_integration.crm_integration.order_revision.lock_expected_order"),
			patch("crm_integration.crm_integration.order_revision.current_order", return_value=(doc, [])),
			patch("crm_integration.crm_integration.order_revision.check_version"),
			patch("crm_integration.crm_integration.order_revision.linked_facts", return_value=facts),
			patch("crm_integration.crm_integration.order_revision.assert_editable"),
			patch("crm_integration.crm_integration.order_revision.describe_order", return_value={}),
		):
			execute_update(payload)
		self.assertEqual(doc.delivery_date, date(2026, 10, 21))
		self.assertEqual(doc.po_date, date(2026, 10, 20))

	def test_header_delivery_date_rejects_saved_date_mismatch(self):
		doc = MagicMock(items=[], custom_crm_revision=1, order_type="Sales", skip_delivery_note=0,
			delivery_date=date(2026, 10, 20), custom_process_status="Pending Deposit Confirmation",
			flags=frappe._dict(), payment_terms_template=None, payment_schedule=[],
			currency="USD", conversion_rate=1, grand_total=100, base_grand_total=100)
		doc.get.side_effect = lambda field: getattr(doc, field, None)
		doc.set.side_effect = lambda field, value: setattr(doc, field, value)
		doc.reload.side_effect = lambda: setattr(doc, "delivery_date", date(2026, 10, 20))
		payload = {"crmOrderNo": "CRM-001", "erpOrderId": "SO-001", "crmOrderId": "CRM-ID",
			"expectedCrmRevision": 1, "targetCrmRevision": 2, "crmApprovalRound": 1,
			"header": {"delivery_date": "2026-10-30"}}
		facts = {"purchaseOrders": [], "workOrders": [], "productionPlans": [],
			"stockEntries": [], "stockReservations": [], "advancePaid": 0,
			"paymentEntries": [], "salesInvoices": [], "mesPush": {}}
		with (
			patch("crm_integration.crm_integration.order_revision.lock_expected_order"),
			patch("crm_integration.crm_integration.order_revision.current_order", return_value=(doc, [])),
			patch("crm_integration.crm_integration.order_revision.check_version"),
			patch("crm_integration.crm_integration.order_revision.linked_facts", return_value=facts),
			patch("crm_integration.crm_integration.order_revision.assert_editable"),
			self.assertRaisesRegex(CRMOrderConflict, "保存后的表头交期与请求不一致"),
		):
			execute_update(payload)

	def test_sales_team_revision_validates_members_and_percentage(self):
		rows = [{"sales_person": "Alice", "allocated_percentage": 60},
			{"sales_person": "Bob", "allocated_percentage": 40}]
		with (
			patch.object(frappe.db, "get_value", return_value=frappe._dict(enabled=1, is_group=0)),
			patch.object(frappe, "get_precision", return_value=3),
			patch.object(frappe, "get_system_settings", return_value="Commercial Rounding"),
		):
			validate_sales_team_revision(rows)
			validate_sales_team_revision([])
			with self.assertRaisesRegex(frappe.ValidationError, "合计必须为 100"):
				validate_sales_team_revision([{**rows[0], "allocated_percentage": 50}, rows[1]])
			with self.assertRaisesRegex(frappe.ValidationError, "按 ERP 精度舍入后合计必须为 100"):
				validate_sales_team_revision([
					{"sales_person": "Alice", "allocated_percentage": 33.3335},
					{"sales_person": "Bob", "allocated_percentage": 33.3335},
					{"sales_person": "Carol", "allocated_percentage": 33.333},
				])
			with self.assertRaisesRegex(frappe.ValidationError, "重复"):
				validate_sales_team_revision([rows[0], rows[0]])
			with self.assertRaisesRegex(frappe.ValidationError, "allocated_percentage"):
				validate_sales_team_revision([{**rows[0], "allocated_percentage": "NaN"}, rows[1]])
			with self.assertRaisesRegex(frappe.ValidationError, "每行只需"):
				validate_sales_team_revision([{**rows[0], "allocated_amount": 60}, rows[1]])
		with (
			patch.object(frappe.db, "get_value", return_value=frappe._dict(enabled=0, is_group=0)),
			patch.object(frappe, "get_precision", return_value=3),
			patch.object(frappe, "get_system_settings", return_value="Commercial Rounding"),
		):
			with self.assertRaisesRegex(frappe.ValidationError, "未启用"):
				validate_sales_team_revision(rows)
		with (
			patch.object(frappe.db, "get_value", return_value=frappe._dict(enabled=1, is_group=1)),
			patch.object(frappe, "get_precision", return_value=3),
			patch.object(frappe, "get_system_settings", return_value="Commercial Rounding"),
		):
			with self.assertRaisesRegex(frappe.ValidationError, "是分组"):
				validate_sales_team_revision(rows)

	def test_sales_team_revision_rejects_existing_invoice(self):
		doc = MagicMock(custom_crm_revision=1)
		doc.get.side_effect = lambda field: getattr(doc, field, None)
		payload = {"crmOrderNo": "CRM-001", "erpOrderId": "SO-001", "crmOrderId": "CRM-ID",
			"expectedCrmRevision": 1, "targetCrmRevision": 2, "crmApprovalRound": 1,
			"header": {"sales_team": [{"sales_person": "Alice", "allocated_percentage": 100}]}}
		facts = {"advancePaid": 0, "paymentEntries": [], "salesInvoices": ["INV-001"]}
		with (
			patch("crm_integration.crm_integration.order_revision.lock_expected_order"),
			patch("crm_integration.crm_integration.order_revision.current_order", return_value=(doc, [])),
			patch("crm_integration.crm_integration.order_revision.check_version"),
			patch("crm_integration.crm_integration.order_revision.linked_facts", return_value=facts),
			patch("crm_integration.crm_integration.order_revision.assert_editable"),
			self.assertRaisesRegex(CRMOrderConflict, "销售发票"),
		):
			execute_update(payload)
		doc.save.assert_not_called()

	def test_r2_replaces_sales_team_without_changing_order_items(self):
		row = frappe._dict(name="ROW-1", item_code="ITEM-1", warehouse="WH-1", ordered_qty=0)
		doc = MagicMock(items=[row], custom_crm_revision=1,
			custom_process_status="Pending Deposit Confirmation", flags=frappe._dict(),
			currency="USD", conversion_rate=1, grand_total=100, base_grand_total=100,
			payment_terms_template=None, payment_schedule=[])
		doc.get.side_effect = lambda field: getattr(doc, field, None)
		doc.set.side_effect = lambda field, value: setattr(doc, field, value)
		team = [{"sales_person": "Alice", "allocated_percentage": 100}]
		payload = {"crmOrderNo": "CRM-001", "erpOrderId": "SO-001", "crmOrderId": "CRM-ID",
			"expectedCrmRevision": 1, "targetCrmRevision": 2, "crmApprovalRound": 1,
			"header": {"sales_team": team}}
		facts = {"purchaseOrders": [], "workOrders": [], "productionPlans": [],
			"stockEntries": [], "stockReservations": [], "advancePaid": 0,
			"paymentEntries": [], "salesInvoices": [], "mesPush": {}}
		with (
			patch("crm_integration.crm_integration.order_revision.lock_expected_order"),
			patch("crm_integration.crm_integration.order_revision.current_order", return_value=(doc, [])),
			patch("crm_integration.crm_integration.order_revision.check_version"),
			patch("crm_integration.crm_integration.order_revision.linked_facts", return_value=facts),
			patch("crm_integration.crm_integration.order_revision.assert_editable"),
			patch("crm_integration.crm_integration.order_revision.describe_order", return_value={}),
			patch.object(frappe.db, "get_value", return_value=frappe._dict(enabled=1, is_group=0)),
			patch.object(frappe, "get_precision", return_value=3),
			patch.object(frappe, "get_system_settings", return_value="Commercial Rounding"),
		):
			result = execute_update(payload)
		self.assertEqual(result["operationStatus"], "SUCCEEDED")
		self.assertEqual(doc.sales_team, team)
		self.assertEqual(doc.items, [row])
		doc.save.assert_called_once_with(ignore_permissions=True)

	def test_route_revision_is_structural_and_tax_amount_accepts_zero(self):
		row = frappe._dict(name="ROW-1", item_code="ITEM-1", custom_crm_order_item_id="LINE-1",
			custom_mes_route_scenario="OLD")
		row.set = lambda field, value: row.__setitem__(field, value)
		doc = MagicMock(items=[row], custom_process_status="Pending Deposit Confirmation")
		changes = [{"action": "UPDATE", "crmOrderItemId": "LINE-1", "erpOrderItemId": "ROW-1",
			"custom_item_tax_amount": 0, "custom_mes_route_scenario": "ROUTE-A"}]
		facts = {"workOrders": [], "productionPlans": [], "stockEntries": [],
			"stockReservations": [], "mesPush": {}}
		self.assertEqual(apply_items(doc, changes, facts), (True, False))
		self.assertEqual(row.custom_item_tax_amount, 0)
		self.assertEqual(row.custom_mes_route_scenario, "ROUTE-A")
		facts["workOrders"] = ["WO-001"]
		with self.assertRaisesRegex(CRMOrderConflict, "STRUCTURAL_CHANGE_BLOCKED"):
			apply_items(doc, changes, facts)

	def test_route_only_revision_does_not_rebuild_stock_structure(self):
		row = frappe._dict(name="ROW-1", item_code="ITEM-1", warehouse="WH-1",
			custom_crm_order_item_id="LINE-1", amount=100, ordered_qty=0)
		row.set = lambda field, value: row.__setitem__(field, value)
		doc = MagicMock(items=[row], custom_crm_revision=1,
			custom_process_status="Pending Deposit Confirmation", flags=frappe._dict(),
			currency="USD", conversion_rate=1, grand_total=100, base_grand_total=100,
			payment_terms_template=None, payment_schedule=[])
		doc.get.side_effect = lambda field: getattr(doc, field, None)
		payload = {"crmOrderNo": "CRM-001", "erpOrderId": "SO-001", "crmOrderId": "CRM-ID",
			"expectedCrmRevision": 1, "targetCrmRevision": 2, "crmApprovalRound": 1,
			"items": [{"action": "UPDATE", "crmOrderItemId": "LINE-1", "erpOrderItemId": "ROW-1",
				"custom_mes_route_scenario": "ROUTE-A"}]}
		facts = {"purchaseOrders": [], "workOrders": [], "productionPlans": [],
			"stockEntries": [], "stockReservations": [], "advancePaid": 0,
			"paymentEntries": [], "salesInvoices": [], "mesPush": {}}
		with (
			patch("crm_integration.crm_integration.order_revision.lock_expected_order"),
			patch("crm_integration.crm_integration.order_revision.current_order", return_value=(doc, [])),
			patch("crm_integration.crm_integration.order_revision.check_version"),
			patch("crm_integration.crm_integration.order_revision.linked_facts", return_value=facts),
			patch("crm_integration.crm_integration.order_revision.assert_editable"),
			patch("crm_integration.crm_integration.order_revision.describe_order", return_value={}),
			patch("erpnext.stock.doctype.packed_item.packed_item.make_packing_list") as packing,
			patch("erpnext.stock.stock_balance.update_bin_qty") as update_bin,
		):
			result = execute_update(payload)
		self.assertEqual(result["operationStatus"], "SUCCEEDED")
		self.assertEqual(row.custom_mes_route_scenario, "ROUTE-A")
		packing.assert_not_called()
		update_bin.assert_not_called()
		doc.update_reserved_qty.assert_not_called()
		doc.update_prevdoc_status.assert_not_called()

	def test_r1_returns_sales_team_and_item_extensions(self):
		row = frappe._dict(name="ROW-1", item_code="ITEM-1", qty=1, uom="Nos",
			custom_crm_order_item_id="LINE-1", custom_item_tax_amount=0,
			custom_mes_route_scenario="ROUTE-A")
		doc = MagicMock(items=[row], sales_team=[frappe._dict(sales_person="Alice",
			allocated_percentage=100, allocated_amount=50)])
		doc.get.side_effect = lambda field: getattr(doc, field, None)
		facts = {"workOrders": [], "productionPlans": [], "stockEntries": [],
			"advancePaid": 0, "paymentEntries": [], "salesInvoices": [],
			"mesPush": {"lastPushStatus": None}}
		with (
			patch("crm_integration.crm_integration.order_revision.linked_facts", return_value=facts),
			patch("crm_integration.crm_integration.order_revision.eligibility", return_value=(None, None)),
		):
			state = describe_order(doc, [])
		self.assertEqual(state["salesTeam"][0]["sales_person"], "Alice")
		self.assertEqual(state["items"][0]["custom_item_tax_amount"], 0)
		self.assertEqual(state["items"][0]["custom_mes_route_scenario"], "ROUTE-A")

	def test_financial_revision_requires_valid_rate_and_actual_tax(self):
		doc = MagicMock(company="Company", currency="USD", conversion_rate=1,
			items=[frappe._dict(billed_amt=0)])
		facts = {"advancePaid": 0, "paymentEntries": [], "salesInvoices": []}
		with patch.object(frappe, "get_cached_value", return_value="USD"):
			validate_financial_revision(doc, {"currency": "EUR", "conversion_rate": 1.2},
				[{"charge_type": "Actual", "account_head": "Tax - Co", "tax_amount": 10}], facts)
			with self.assertRaisesRegex(frappe.ValidationError, "conversion_rate"):
				validate_financial_revision(doc, {"currency": "EUR"}, None, facts)
			with self.assertRaisesRegex(frappe.ValidationError, "Actual"):
				validate_financial_revision(doc, {},
					[{"charge_type": "On Net Total", "account_head": "Tax - Co", "tax_amount": 10}], facts)
		facts["paymentEntries"] = ["PE-001"]
		with self.assertRaisesRegex(CRMOrderConflict, "收款或开票"):
			validate_financial_revision(doc, {}, [], facts)

	def test_financial_revision_applies_currency_and_replaces_actual_taxes(self):
		doc = MagicMock(name="SO-001", company="Company", currency="USD",
			conversion_rate=1, custom_crm_revision=1,
			custom_product_source=None,
			custom_process_status="Pending Deposit Confirmation", flags=frappe._dict(), items=[])
		doc.get.side_effect = lambda field: getattr(doc, field, None)
		doc.grand_total = 110
		payload = {"crmOrderNo": "CRM-001", "erpOrderId": "SO-001", "crmOrderId": "CRM-ID",
			"expectedCrmRevision": 1, "targetCrmRevision": 2, "crmApprovalRound": 1,
			"header": {"currency": "EUR", "conversion_rate": 1.2},
			"taxes": [{"charge_type": "Actual", "account_head": "Tax - Co", "tax_amount": 10}]}
		facts = {"purchaseOrders": [], "workOrders": [], "productionPlans": [],
			"stockEntries": [], "stockReservations": [], "advancePaid": 0,
			"paymentEntries": [], "salesInvoices": [], "mesPush": {}}
		with (
			patch("crm_integration.crm_integration.order_revision.lock_expected_order"),
			patch("crm_integration.crm_integration.order_revision.current_order", return_value=(doc, [])),
			patch("crm_integration.crm_integration.order_revision.check_version"),
			patch("crm_integration.crm_integration.order_revision.linked_facts", return_value=facts),
			patch("crm_integration.crm_integration.order_revision.assert_editable"),
			patch("crm_integration.crm_integration.order_revision.describe_order", return_value={}),
			patch.object(frappe, "get_cached_value", return_value="USD"),
		):
			result = execute_update(payload)
		self.assertEqual(result["grandTotal"], 110)
		doc.set.assert_any_call("currency", "EUR")
		doc.set.assert_any_call("conversion_rate", 1.2)
		doc.set.assert_any_call("taxes_and_charges", None)
		doc.set.assert_any_call("taxes", payload["taxes"])
		doc.calculate_taxes_and_totals.assert_called_once()
		self.assertEqual(doc.ignore_pricing_rule, 1)

	def test_payment_template_change_rebuilds_schedule(self):
		doc = MagicMock(company="Company", currency="USD", conversion_rate=1,
			payment_terms_template="OLD", grand_total=100, base_grand_total=100,
			custom_crm_revision=1, custom_process_status="Pending Deposit Confirmation",
			flags=frappe._dict(), items=[])
		doc.get.side_effect = lambda field: getattr(doc, field, None)
		doc.set.side_effect = lambda field, value: setattr(doc, field, value)
		payload = {"crmOrderNo": "CRM-001", "erpOrderId": "SO-001", "crmOrderId": "CRM-ID",
			"expectedCrmRevision": 1, "targetCrmRevision": 2, "crmApprovalRound": 1,
			"header": {"payment_terms_template": "NEW"}}
		facts = {"purchaseOrders": [], "workOrders": [], "productionPlans": [],
			"stockEntries": [], "stockReservations": [], "advancePaid": 0,
			"paymentEntries": [], "salesInvoices": [], "mesPush": {}}
		with (
			patch("crm_integration.crm_integration.order_revision.lock_expected_order"),
			patch("crm_integration.crm_integration.order_revision.current_order", return_value=(doc, [])),
			patch("crm_integration.crm_integration.order_revision.check_version"),
			patch("crm_integration.crm_integration.order_revision.linked_facts", return_value=facts),
			patch("crm_integration.crm_integration.order_revision.assert_editable"),
			patch("crm_integration.crm_integration.order_revision.describe_order", return_value={}),
		):
			execute_update(payload)
		doc.set.assert_any_call("payment_schedule", [])
		doc.set_payment_schedule.assert_called_once()

	def test_fixed_payment_amount_rejects_total_change(self):
		doc = MagicMock(company="Company", currency="USD", conversion_rate=1,
			payment_terms_template="FIXED", payment_schedule=[frappe._dict(invoice_portion=0)],
			grand_total=100, base_grand_total=100, rounded_total=0, base_rounded_total=0,
			custom_crm_revision=1,
			custom_process_status="Pending Deposit Confirmation", flags=frappe._dict(), items=[])
		doc.get.side_effect = lambda field: getattr(doc, field, None)
		doc.calculate_taxes_and_totals.side_effect = lambda: setattr(doc, "grand_total", 120)
		payload = {"crmOrderNo": "CRM-001", "erpOrderId": "SO-001", "crmOrderId": "CRM-ID",
			"expectedCrmRevision": 1, "targetCrmRevision": 2, "crmApprovalRound": 1,
			"header": {"custom_remark": "updated"}}
		facts = {"purchaseOrders": [], "workOrders": [], "productionPlans": [],
			"stockEntries": [], "stockReservations": [], "advancePaid": 0,
			"paymentEntries": [], "salesInvoices": [], "mesPush": {}}
		with (
			patch("crm_integration.crm_integration.order_revision.lock_expected_order"),
			patch("crm_integration.crm_integration.order_revision.current_order", return_value=(doc, [])),
			patch("crm_integration.crm_integration.order_revision.check_version"),
			patch("crm_integration.crm_integration.order_revision.linked_facts", return_value=facts),
			patch("crm_integration.crm_integration.order_revision.assert_editable"),
			self.assertRaisesRegex(CRMOrderConflict, "固定金额付款计划"),
		):
			execute_update(payload)
		doc.save.assert_not_called()

	def test_revoke_after_mes_push_is_allowed_without_downstream_facts(self):
		doc = MagicMock(company="Company", status="Submitted", custom_process_status="Pending Production",
			items=[frappe._dict(delivered_qty=0)])
		facts = {
			"deliveryNotes": [], "mesPush": {"lastPushStatus": "Success"},
			"workOrders": [], "productionPlans": [], "stockEntries": [],
			"advancePaid": 0, "paymentEntries": [], "salesInvoices": [],
		}
		with patch("crm_integration.crm_integration.order_revision.is_crm_integration_enabled", return_value=True):
			assert_revokeable(doc, facts)

	def test_execute_revoke_after_mes_push_cancels_erp_order(self):
		doc = MagicMock(
			company="Company", status="Submitted",
			custom_process_status="Pending Production", docstatus=1,
			items=[frappe._dict(delivered_qty=0)],
		)
		doc.name = "SO-001"
		doc.get.side_effect = lambda field: {
			"custom_crm_order_id": "CRM-ID", "custom_crm_approval_round": 1,
		}.get(field)
		facts = {
			"deliveryNotes": [], "mesPush": {"lastPushStatus": "Success"},
			"workOrders": [], "productionPlans": [], "stockEntries": [],
			"advancePaid": 0, "paymentEntries": [], "salesInvoices": [],
		}
		with (
			patch("crm_integration.crm_integration.order_revision.lock_expected_order"),
			patch("crm_integration.crm_integration.order_revision.current_order", return_value=(doc, [])),
			patch("crm_integration.crm_integration.order_revision.check_version"),
			patch("crm_integration.crm_integration.order_revision.linked_facts", return_value=facts),
			patch("crm_integration.crm_integration.order_revision.is_crm_integration_enabled", return_value=True),
		):
			result = execute_revoke(self.make_revoke_payload())
		self.assertEqual(result["revokedErpOrderId"], "SO-001")
		doc.cancel.assert_called_once()

	def test_resubmit_accepts_new_approval_round_after_revocation(self):
		old_doc = frappe._dict(name="SO-OLD", modified="ERP-V1", company="Company",
			customer="Customer", transaction_date="2026-10-09", custom_crm_order_id="CRM-ID",
			custom_crm_approval_round=1, custom_crm_revision=2)
		new_doc = MagicMock(name="SO-NEW", modified="ERP-V2", docstatus=1,
			custom_crm_revision=3, items=[frappe._dict(name="ROW-NEW", custom_crm_order_item_id="LINE-1")])
		new_doc.name = "SO-NEW"
		payload = {**self.make_revoke_payload(), "operationType": "ORDER_RESUBMIT",
			"erpOrderId": "SO-OLD", "crmApprovalRound": 2, "targetCrmRevision": 3,
			"salesOrder": {"customer": "Customer", "company": "Company",
				"custom_crm_order_no": "CRM-001", "custom_product_source": "EXTERNAL_PURCHASE", "items": [
					{"item_code": "ITEM-1", "qty": 1, "custom_crm_order_item_id": "LINE-1",
					 "custom_product_source": "EXTERNAL_PURCHASE"}]}}
		with (
			patch("crm_integration.crm_integration.order_revision.lock_expected_order"),
			patch("crm_integration.crm_integration.order_revision.current_order", return_value=(None,
				[frappe._dict(name="SO-OLD", docstatus=2)])),
			patch("crm_integration.crm_integration.order_revision.is_crm_integration_enabled", return_value=True),
			patch.object(frappe.db, "exists", return_value=True),
			patch.object(frappe.db, "has_column", return_value=True),
			patch.object(frappe, "get_doc", side_effect=[old_doc, new_doc]),
			patch("crm_integration.crm_integration.api.create_sales_order", return_value={"name": "SO-NEW"}) as create,
		):
			result = execute_resubmit(payload)
		self.assertEqual(result["effectiveErpOrderId"], "SO-NEW")
		self.assertEqual(create.call_args.args[0]["custom_crm_approval_round"], 2)
		self.assertEqual(create.call_args.args[0]["custom_product_source"], "EXTERNAL_PURCHASE")
		self.assertEqual(create.call_args.args[0]["items"][0]["custom_product_source"], "EXTERNAL_PURCHASE")
		old_doc.modified = "ERP-V2"
		with self.assertRaisesRegex(CRMOrderConflict, "ERP 版本已改变"):
			check_version(old_doc, payload, require_same_approval_round=False)
		old_doc.modified = "ERP-V1"
		with self.assertRaisesRegex(CRMOrderConflict, "CRM 稳定订单 ID 不匹配"):
			check_version(old_doc, {**payload, "crmOrderId": "OTHER-ID"}, require_same_approval_round=False)

	@contextmanager
	def resubmission_case(self, *, process_status="Rejected", old_round=0, r3_record=False):
		old_doc = frappe._dict(name="SO-OLD", modified="ERP-V1", docstatus=2, company="Company",
			customer="Customer", transaction_date="2026-10-09", custom_process_status=process_status,
			custom_crm_order_id=None, custom_crm_approval_round=old_round, custom_crm_revision=0)
		new_doc = MagicMock(modified="ERP-V2", docstatus=1, custom_crm_revision=1,
			items=[frappe._dict(name="ROW-NEW", custom_crm_order_item_id="LINE-1")])
		new_doc.name = "SO-NEW"
		payload = {**self.make_revoke_payload(), "operationType": "ORDER_RESUBMIT",
			"erpOrderId": "SO-OLD", "crmApprovalRound": 1, "targetCrmRevision": 1,
			"salesOrder": {"customer": "Customer", "company": "Company", "transaction_date": "2026-10-09",
				"custom_crm_order_no": "CRM-001", "items": [
					{"item_code": "ITEM-1", "qty": 1, "rate": 10, "custom_crm_order_item_id": "LINE-1"}]}}
		with (
			patch("crm_integration.crm_integration.order_revision.lock_expected_order"),
			patch("crm_integration.crm_integration.order_revision.current_order", return_value=(None,
				[frappe._dict(name="SO-OLD", docstatus=2)])),
			patch("crm_integration.crm_integration.order_revision.is_crm_integration_enabled", return_value=True),
			patch.object(frappe.db, "exists", return_value=r3_record) as revoke_record,
			patch.object(frappe, "get_doc", side_effect=[old_doc, new_doc]),
			patch("crm_integration.crm_integration.api.validate_sales_order_payload"),
			patch("crm_integration.crm_integration.api.create_sales_order", return_value={"name": "SO-NEW"}) as create,
		):
			yield old_doc, payload, create, revoke_record

	def test_finance_rejected_legacy_order_resubmits_from_round_zero_without_r3(self):
		for old_round in (0, None):
			with self.subTest(old_round=old_round), self.resubmission_case(old_round=old_round) as case:
				old_doc, payload, create, revoke_record = case
				validate_operation(payload, "ORDER_RESUBMIT")
				result = execute_resubmit(payload)
				self.assertEqual(result["operationStatus"], "SUCCEEDED")
				self.assertEqual((result["previousErpOrderId"], result["effectiveErpOrderId"], result["docstatus"]),
					("SO-OLD", "SO-NEW", 1))
				created = create.call_args.args[0]
				self.assertEqual(created["custom_crm_order_no"], "CRM-001")
				self.assertEqual(created["custom_crm_order_id"], "CRM-ID")
				self.assertEqual(created["custom_crm_approval_round"], 1)
				self.assertEqual(created["custom_crm_revision"], 1)
				self.assertEqual(created["amended_from"], old_doc.name)
				self.assertEqual(created["transaction_date"], old_doc.transaction_date)
				self.assertTrue(create.call_args.kwargs["resubmission"])
				revoke_record.assert_not_called()

	def test_r3_cancelled_legacy_round_zero_also_accepts_round_one(self):
		with self.resubmission_case(process_status="Cancelled", r3_record=True) as case:
			_, payload, create, revoke_record = case
			self.assertEqual(execute_resubmit(payload)["operationStatus"], "SUCCEEDED")
			revoke_record.assert_called_once_with("CRM Order Operation", {
				"operation_type": "ORDER_REVOKE", "status": "SUCCEEDED", "erp_order_id": "SO-OLD"})
			create.assert_called_once()

	def test_legacy_round_zero_does_not_allow_a_nonpositive_request_round(self):
		for round_value in (0, -1, None):
			with self.subTest(round_value=round_value), self.resubmission_case() as case:
				_, payload, create, _ = case
				with self.assertRaises(frappe.ValidationError):
					validate_operation({**payload, "crmApprovalRound": round_value}, "ORDER_RESUBMIT")
				create.assert_not_called()

	def test_successful_resubmission_operation_replay_never_creates_another_order(self):
		with self.resubmission_case() as case:
			_, payload, create, _ = case
			canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
			digest = hashlib.sha256(canonical.encode()).hexdigest()
			receipt = {"operationStatus": "SUCCEEDED", "effectiveErpOrderId": "SO-NEW", "previousErpOrderId": "SO-OLD"}
			with (
				patch("crm_integration.crm_integration.order_revision.validate_crm_api_user"),
				patch("crm_integration.crm_integration.order_revision.crm_sales_order_creation_lock", return_value=nullcontext()),
				patch.object(frappe.db, "get_value", return_value=(digest, json.dumps(receipt), "SUCCEEDED")),
			):
				result = run_operation(payload, "ORDER_RESUBMIT", execute_resubmit)
			self.assertTrue(result["idempotentReplay"])
			self.assertEqual(result["effectiveErpOrderId"], "SO-NEW")
			create.assert_not_called()

	def test_manual_cancellation_without_rejection_or_r3_cannot_resubmit(self):
		for process_status in ("Cancelled", None, "Pending Deposit Confirmation"):
			with self.subTest(process_status=process_status), self.resubmission_case(process_status=process_status) as case:
				_, payload, create, _ = case
				with self.assertRaisesRegex(CRMOrderConflict, "未通过 CRM 审批撤回或财务驳回取消"):
					execute_resubmit(payload)
				create.assert_not_called()

	def test_resubmit_rejects_ancestor_after_a_newer_order_is_cancelled(self):
		for latest_status in ("Rejected", "Cancelled"):
			for round_value, revision in ((1, 1), (5, 10)):
				with self.subTest(latest_status=latest_status, round=round_value), self.resubmission_case() as case:
					old_doc, payload, create, _ = case
					history = [frappe._dict(name=old_doc.name, docstatus=2),
						frappe._dict(name="SO-OLD-1", docstatus=2, custom_process_status=latest_status)]
					with patch("crm_integration.crm_integration.order_revision.current_order", return_value=(None, history)):
						with self.assertRaisesRegex(CRMOrderConflict, "不是该 CRM 号的最新单据"):
							execute_resubmit({**payload, "crmApprovalRound": round_value, "targetCrmRevision": revision})
					create.assert_not_called()

	def test_resubmit_does_not_skip_a_newer_draft(self):
		with self.resubmission_case() as case:
			old_doc, payload, create, _ = case
			history = [frappe._dict(name=old_doc.name, docstatus=2), frappe._dict(name="NEW-DRAFT", docstatus=0)]
			with patch("crm_integration.crm_integration.order_revision.current_order", return_value=(None, history)):
				with self.assertRaisesRegex(CRMOrderConflict, "不是该 CRM 号的最新单据"):
					execute_resubmit(payload)
			create.assert_not_called()

	@contextmanager
	def multiple_rejection_case(self, *, process_status="Rejected"):
		with self.resubmission_case(process_status=process_status, old_round=4) as case:
			old_doc, payload, create, _ = case
			old_doc.update(name="SO-OLD-1", modified="LATEST-V4", custom_crm_revision=9)
			payload.update(erpOrderId=old_doc.name, expectedErpVersion=old_doc.modified,
				crmApprovalRound=5, targetCrmRevision=10)
			history = [frappe._dict(name="SO-OLD", docstatus=2), frappe._dict(name=old_doc.name, docstatus=2)]
			with patch("crm_integration.crm_integration.order_revision.current_order", return_value=(None, history)):
				yield old_doc, payload, create

	def test_latest_rejected_order_preserves_native_amendment_chain(self):
		from frappe.model.naming import _set_amended_name

		with self.multiple_rejection_case() as (old_doc, payload, create):
			result = execute_resubmit(payload)
			self.assertEqual(result["previousErpOrderId"], "SO-OLD-1")
			created = create.call_args.args[0]
			self.assertEqual(created["amended_from"], old_doc.name)
			self.assertEqual((created["custom_crm_approval_round"], created["custom_crm_revision"]), (5, 10))
			# Exercise native amendment naming without inserting a business document.
			draft = SimpleNamespace(doctype="Sales Order", amended_from=created["amended_from"], name=None)
			with (
				patch.object(frappe.db, "get_value", side_effect=[None, "SO-OLD"]),
				patch.object(frappe, "get_single_value", return_value="Amend Counter"),
			):
				_set_amended_name(draft)
			self.assertEqual(draft.name, "SO-OLD-2")

	def test_latest_resubmission_checks_latest_versions_and_rounds(self):
		for field, value in (("expectedErpVersion", "ERP-V1"), ("crmApprovalRound", 4), ("targetCrmRevision", 9)):
			with self.subTest(field=field), self.multiple_rejection_case() as (_, payload, create):
				with self.assertRaises(CRMOrderConflict):
					execute_resubmit({**payload, field: value})
				create.assert_not_called()

	def test_latest_manual_cancellation_still_requires_an_r3_record(self):
		with self.multiple_rejection_case(process_status="Cancelled") as (_, payload, create):
			with self.assertRaisesRegex(CRMOrderConflict, "未通过 CRM 审批撤回或财务驳回取消"):
				execute_resubmit(payload)
			create.assert_not_called()

	def test_rejection_does_not_skip_active_order_or_native_cancel_checks(self):
		for current, history in ((MagicMock(), []), (None, [frappe._dict(name="SO-OLD", docstatus=1)])):
			with self.subTest(current=bool(current)), self.resubmission_case() as case:
				_, payload, create, _ = case
				with patch("crm_integration.crm_integration.order_revision.current_order", return_value=(current, history)):
					with self.assertRaises(CRMOrderConflict):
						execute_resubmit(payload)
				create.assert_not_called()

	def test_rejected_orders_require_increasing_round_and_revision(self):
		for new_round, revision in ((2, 1), (1, 1), (3, 0)):
			with self.subTest(new_round=new_round, revision=revision), self.resubmission_case(old_round=2) as case:
				_, payload, create, _ = case
				with self.assertRaises(CRMOrderConflict):
					execute_resubmit({**payload, "crmApprovalRound": new_round, "targetCrmRevision": revision})
				create.assert_not_called()
		with self.resubmission_case(old_round=2) as case:
			_, payload, create, _ = case
			self.assertEqual(execute_resubmit({**payload, "crmApprovalRound": 3})["operationStatus"], "SUCCEEDED")
			create.assert_called_once()

	def test_rejected_legacy_resubmit_preserves_identity_and_version_guards(self):
		for field, value in (("expectedErpVersion", "STALE"), ("customer", "OTHER"), ("company", "OTHER"),
			("custom_crm_order_no", "OTHER"), ("transaction_date", "2026-10-10"), ("crmOrderId", "OTHER-ID")):
			with self.subTest(field=field), self.resubmission_case() as case:
				old_doc, payload, create, _ = case
				old_doc.custom_crm_order_id = "CRM-ID"
				if field in ("expectedErpVersion", "crmOrderId"):
					payload[field] = value
				else:
					payload["salesOrder"][field] = value
				with self.assertRaises(CRMOrderConflict):
					execute_resubmit(payload)
				create.assert_not_called()

	def test_r1_exposes_cancelled_history_version_without_marking_it_effective(self):
		rows = [frappe._dict(name="SO-OLD", docstatus=2, modified="CANCELLED-V2", custom_process_status="Rejected")]
		with (
			patch("crm_integration.crm_integration.order_revision.validate_crm_api_user"),
			patch("crm_integration.crm_integration.order_revision.current_order", return_value=(None, rows)),
		):
			state = get_order_state("CRM-001", "CRM-ID", "SO-OLD")
		self.assertIsNone(state["effectiveErpOrderId"])
		self.assertIsNone(state["erpVersion"])
		self.assertFalse(state["canEdit"])
		self.assertFalse(state["canRevoke"])
		self.assertEqual(state["history"], [{"erpOrderId": "SO-OLD", "docstatus": 2, "active": False,
			"erpVersion": "CANCELLED-V2", "processStatus": "Rejected"}])

	def test_draft_purchase_order_is_reported_as_structural_link(self):
		doc = MagicMock(name="SO-001", items=[frappe._dict(name="ROW-1")])
		doc.name = "SO-001"
		doc.get.return_value = 0
		with (
			patch.object(frappe, "get_all", side_effect=lambda doctype, **kwargs:
				["PO-001"] if doctype == "Purchase Order Item" else []) as get_all,
			patch("crm_integration.crm_integration.order_revision.mes_push_state", return_value={}),
			patch.object(frappe.db, "has_column", return_value=False),
		):
			facts = linked_facts(doc)
		self.assertEqual(facts["purchaseOrders"], ["PO-001"])
		purchase_calls = [call for call in get_all.call_args_list if call.args[0] == "Purchase Order Item"]
		self.assertTrue(all(call.kwargs["filters"]["docstatus"] == ["!=", 2] for call in purchase_calls))

	def test_purchase_order_or_ordered_qty_blocks_structural_edit(self):
		row = frappe._dict(name="ROW-1", item_code="ITEM-1", warehouse="WH-1", ordered_qty=0)
		doc = MagicMock(items=[row], custom_crm_revision=1,
			custom_process_status="Pending Deposit Confirmation")
		doc.get.side_effect = lambda field: getattr(doc, field, None)
		payload = {"crmOrderNo": "CRM-001", "erpOrderId": "SO-001", "crmOrderId": "CRM-ID",
			"expectedCrmRevision": 1, "targetCrmRevision": 2, "crmApprovalRound": 1,
			"items": [{"action": "UPDATE", "crmOrderItemId": "LINE-1", "qty": 12}]}
		facts = {"purchaseOrders": ["PO-001"], "workOrders": [], "productionPlans": [],
			"stockEntries": [], "stockReservations": [], "advancePaid": 0,
			"paymentEntries": [], "salesInvoices": [], "mesPush": {}}
		with (
			patch("crm_integration.crm_integration.order_revision.lock_expected_order"),
			patch("crm_integration.crm_integration.order_revision.current_order", return_value=(doc, [])),
			patch("crm_integration.crm_integration.order_revision.check_version"),
			patch("crm_integration.crm_integration.order_revision.linked_facts", return_value=facts),
			patch("crm_integration.crm_integration.order_revision.assert_editable"),
			patch("crm_integration.crm_integration.order_revision.apply_items", return_value=(True, True)),
		):
			with self.assertRaisesRegex(CRMOrderConflict, "采购关联"):
				execute_update(payload)
			facts["purchaseOrders"] = []
			row.ordered_qty = 3
			with self.assertRaisesRegex(CRMOrderConflict, "采购关联"):
				execute_update(payload)
			row.ordered_qty = 0
			facts["purchaseOrders"] = ["PO-001"]
			payload.pop("items")
			payload["header"] = {"set_warehouse": "WH-2"}
			with self.assertRaisesRegex(CRMOrderConflict, "采购关联"):
				execute_update(payload)

	def test_billed_item_cannot_be_replaced(self):
		row = frappe._dict(name="ROW-1", item_code="ITEM-1", qty=10,
			custom_crm_order_item_id="LINE-1", delivered_qty=0, work_order_qty=0,
			ordered_qty=0, billed_amt=200, produced_qty=0)
		doc = MagicMock(items=[row], custom_process_status="Pending Deposit Confirmation")
		facts = {"workOrders": [], "productionPlans": [], "stockEntries": [], "stockReservations": []}
		with self.assertRaisesRegex(CRMOrderConflict, "下游数量"):
			apply_items(doc, [{"action": "UPDATE", "crmOrderItemId": "LINE-1",
				"erpOrderItemId": "ROW-1", "item_code": "ITEM-2"}], facts)

	def test_qty_only_revision_cannot_drop_below_billed_amount(self):
		row = frappe._dict(name="ROW-1", item_code="ITEM-1", qty=10, rate=100, amount=1000,
			warehouse="WH-1", custom_crm_order_item_id="LINE-1", billed_amt=800,
			ordered_qty=0, delivered_qty=0)
		row.set = lambda field, value: row.__setitem__(field, value)
		doc = MagicMock(items=[row], custom_crm_revision=1,
			custom_process_status="Pending Deposit Confirmation", flags=frappe._dict())
		doc.calculate_taxes_and_totals = lambda: row.__setitem__("amount", row.qty * row.rate)
		doc.get.side_effect = lambda field: getattr(doc, field, None)
		payload = {"crmOrderNo": "CRM-001", "erpOrderId": "SO-001", "crmOrderId": "CRM-ID",
			"expectedCrmRevision": 1, "targetCrmRevision": 2, "crmApprovalRound": 1,
			"items": [{"action": "UPDATE", "crmOrderItemId": "LINE-1", "erpOrderItemId": "ROW-1", "qty": 5}]}
		facts = {"purchaseOrders": [], "workOrders": [], "productionPlans": [],
			"stockEntries": [], "stockReservations": [], "advancePaid": 0,
			"paymentEntries": [], "salesInvoices": [], "mesPush": {}}
		with (
			patch("crm_integration.crm_integration.order_revision.lock_expected_order"),
			patch("crm_integration.crm_integration.order_revision.current_order", return_value=(doc, [])),
			patch("crm_integration.crm_integration.order_revision.check_version"),
			patch("crm_integration.crm_integration.order_revision.linked_facts", return_value=facts),
			patch("crm_integration.crm_integration.order_revision.assert_editable"),
		):
			with self.assertRaisesRegex(CRMOrderConflict, "低于已开票金额"):
				execute_update(payload)

	def test_nonstructural_revision_keeps_purchase_and_existing_billing_links(self):
		row = frappe._dict(name="ROW-1", item_code="ITEM-1", qty=5, rate=100,
			amount=500, billed_amt=800, warehouse="WH-1", ordered_qty=3,
			custom_crm_order_item_id="LINE-1")
		doc = MagicMock(items=[row], custom_crm_revision=1,
			custom_process_status="Pending Deposit Confirmation", flags=frappe._dict(), grand_total=500)
		doc.get.side_effect = lambda field: getattr(doc, field, None)
		payload = {"crmOrderNo": "CRM-001", "erpOrderId": "SO-001", "crmOrderId": "CRM-ID",
			"expectedCrmRevision": 1, "targetCrmRevision": 2, "crmApprovalRound": 1,
			"header": {"custom_remark": "仅更新备注"}}
		facts = {"purchaseOrders": ["PO-001"], "workOrders": [], "productionPlans": [],
			"stockEntries": [], "stockReservations": [], "advancePaid": 0,
			"paymentEntries": [], "salesInvoices": [], "mesPush": {}}
		with (
			patch("crm_integration.crm_integration.order_revision.lock_expected_order"),
			patch("crm_integration.crm_integration.order_revision.current_order", return_value=(doc, [])),
			patch("crm_integration.crm_integration.order_revision.check_version"),
			patch("crm_integration.crm_integration.order_revision.linked_facts", return_value=facts),
			patch("crm_integration.crm_integration.order_revision.assert_editable"),
			patch("crm_integration.crm_integration.order_revision.describe_order", return_value={}),
		):
			result = execute_update(payload)
		self.assertEqual(result["operationStatus"], "SUCCEEDED")
		doc.set.assert_called_once_with("custom_remark", "仅更新备注")

	def test_update_requires_consecutive_crm_revision(self):
		payload = {
			"operationId": "OP-001", "operationType": "ORDER_UPDATE",
			"crmOrderNo": "CRM-001", "crmOrderId": "CRM-ID", "erpOrderId": "SO-001",
			"crmApprovalRound": 1, "expectedErpVersion": "ERP-V1",
			"expectedCrmRevision": 2, "targetCrmRevision": 4,
			"operator": {"id": "USER-1"}, "reason": "修改数量", "items": [{"action": "UPDATE"}],
		}
		with self.assertRaises(frappe.ValidationError):
			validate_operation(payload, "ORDER_UPDATE")

	def test_crm_identity_cannot_be_changed_by_generic_save(self):
		before = frappe._dict(custom_crm_order_no="CRM-001", custom_crm_revision=1, items=[])
		doc = frappe._dict(custom_crm_order_no="CRM-001", custom_crm_revision=2,
			flags=frappe._dict(), items=[])
		doc.get_doc_before_save = lambda: before
		with self.assertRaisesRegex(frappe.ValidationError, "CRM 订单身份与版本"):
			protect_crm_order_identity(doc)

	def test_crm_identity_cannot_be_cleared_or_assigned_by_generic_save(self):
		for old_number, new_number in (("CRM-001", ""), ("CRM-001", None), (None, "CRM-001")):
			with self.subTest(old_number=old_number, new_number=new_number):
				before = frappe._dict(custom_crm_order_no=old_number, items=[])
				doc = frappe._dict(custom_crm_order_no=new_number, flags=frappe._dict(), items=[])
				doc.get_doc_before_save = lambda: before
				with self.assertRaisesRegex(frappe.ValidationError, "custom_crm_order_no"):
					protect_crm_order_identity(doc)

	def test_failed_operation_retries_same_payload_and_id(self):
		payload = {
			"operationId": "OP-RETRY", "operationType": "ORDER_REVOKE",
			"crmOrderNo": "CRM-001", "crmOrderId": "CRM-ID", "erpOrderId": "SO-001",
			"crmApprovalRound": 1, "expectedErpVersion": "ERP-V1",
			"operator": {"id": "USER-1"}, "reason": "撤回审批",
		}
		canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
		digest = hashlib.sha256(canonical.encode()).hexdigest()
		op = MagicMock(attempt_count=1)
		with (
			patch("crm_integration.crm_integration.order_revision.validate_crm_api_user"),
			patch("crm_integration.crm_integration.order_revision.crm_sales_order_creation_lock", return_value=nullcontext()),
			patch.object(frappe.db, "get_value", return_value=(digest, "{}", "FAILED")),
			patch.object(frappe.db, "savepoint"),
			patch.object(frappe.db, "commit"),
			patch.object(frappe, "get_doc", return_value=op),
		):
			result = run_operation(payload, "ORDER_REVOKE", lambda _: {"operationStatus": "SUCCEEDED"})
		self.assertEqual(result["operationStatus"], "SUCCEEDED")
		self.assertEqual(op.attempt_count, 2)

	def test_retry_trace_id_does_not_change_business_hash(self):
		payload = {
			"operationId": "OP-TRACE", "operationType": "ORDER_REVOKE",
			"crmOrderNo": "CRM-001", "crmOrderId": "CRM-ID", "erpOrderId": "SO-001",
			"crmApprovalRound": 1, "expectedErpVersion": "ERP-V1",
			"operator": {"id": "USER-1"}, "reason": "撤回审批", "traceId": "ATTEMPT-2",
		}
		business = {key: value for key, value in payload.items() if key != "traceId"}
		canonical = json.dumps(business, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
		digest = hashlib.sha256(canonical.encode()).hexdigest()
		with (
			patch("crm_integration.crm_integration.order_revision.validate_crm_api_user"),
			patch("crm_integration.crm_integration.order_revision.crm_sales_order_creation_lock", return_value=nullcontext()),
			patch.object(frappe.db, "get_value", return_value=(digest, '{"operationStatus":"SUCCEEDED"}', "SUCCEEDED")),
		):
			result = run_operation(payload, "ORDER_REVOKE", MagicMock())
		self.assertTrue(result["idempotentReplay"])

	def test_operation_result_survives_current_order_conflict(self):
		row = frappe._dict(crm_order_no="CRM-001", status="SUCCEEDED", request_hash="hash",
			result_payload='{"operationStatus":"SUCCEEDED"}', operation_type="ORDER_REVOKE")
		with (
			patch("crm_integration.crm_integration.order_revision.validate_crm_api_user"),
			patch.object(frappe.db, "get_value", return_value=row),
			patch("crm_integration.crm_integration.order_revision.current_order",
				side_effect=CRMOrderConflict("两个有效单")),
		):
			result = get_operation_result("OP-001", "CRM-001")
		self.assertEqual(result["operationStatus"], "SUCCEEDED")
		self.assertEqual(result["currentOrderError"], "两个有效单")
