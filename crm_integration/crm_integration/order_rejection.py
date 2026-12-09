"""MES-originated cancellation and a durable FINANCE_REJECTED outbox.

Frappe authenticates callers of the MES adapter. This service checks document
permissions and the worker sends the authorized event after it is committed.
"""

import hashlib
import json
from functools import partial

import frappe
from frappe import _
from frappe.utils import add_to_date, cint, flt, get_datetime, now_datetime

from crm_integration.crm_integration.integration_log import create_crm_log
from crm_integration.crm_integration.sales_order import (
	CRM_STATUS_FINANCE_REJECTED,
	MES_REJECTED,
	PENDING_PRODUCTION,
	get_mes_integration_services,
	make_crm_trace_id,
	push_sales_order_status_to_crm,
)
from crm_integration.crm_integration.sales_order_identity import crm_sales_order_creation_lock
from crm_integration.crm_integration.settings import is_crm_integration_enabled

DOCTYPE = "CRM Order Rejection"
MAX_ATTEMPTS = 6
RETRY_MINUTES = 5
RECOVERY_BATCH_SIZE = 50


class OrderRejectionConflict(frappe.ValidationError):
	http_status_code = 409


class MESRejectionNotificationPending(frappe.ValidationError):
	"""The cancellation exists and CRM acknowledgement can still be recovered."""


def conflict(message):
	frappe.throw(message, OrderRejectionConflict)


def require_schema():
	if not frappe.db.exists("DocType", DOCTYPE):
		frappe.throw(_("MES rejection schema is not ready. Migrate the CRM integration app first."))


def parse_request(data):
	if isinstance(data, str):
		data = frappe.parse_json(data)
	if data is None and getattr(frappe.local, "request", None):
		data = frappe.request.get_json(silent=True)
		if isinstance(data, dict) and isinstance(data.get("data"), dict):
			data = data["data"]
	fields = {"requestId": 140, "externalOrderId": 140, "orderNo": 140, "reason": 2000}
	if not isinstance(data, dict) or set(data) != set(fields):
		frappe.throw(_("Provide requestId, externalOrderId, orderNo and reason for MES rejection."))
	for key, limit in fields.items():
		value = data[key]
		if not isinstance(value, str) or not value.strip() or value != value.strip() or len(value) > limit:
			frappe.throw(_("{0} must be a non-empty trimmed string of at most {1} characters.").format(key, limit))
	return data


def request_hash(payload):
	return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def read_order(name, permission="read", lock=False):
	if lock:
		# Acquire the parent row before document/permission reads establish a read view.
		frappe.db.sql("SELECT name FROM `tabSales Order` WHERE name = %s FOR UPDATE", (name,))
	doc = frappe.get_doc("Sales Order", name, for_update=lock)
	doc.check_permission("read")
	if permission == "cancel":
		doc.check_permission("write")
	if permission != "read":
		doc.check_permission(permission)
	return doc


def reject_from_mes(data=None):
	"""Cancel and persist the notification atomically; never call CRM in this transaction."""
	require_schema()
	payload = parse_request(data)
	initial = read_order(payload["externalOrderId"], "cancel")
	if not initial.get("custom_crm_order_no") or initial.custom_crm_order_no != payload["orderNo"]:
		conflict(_("The CRM order number does not match this ERP order."))
	with crm_sales_order_creation_lock(initial.custom_crm_order_no):
		# This API owns its transaction. Preflight is read-only; discard its
		# REPEATABLE READ snapshot after waiting for the identity lock.
		frappe.db.rollback()
		try:
			doc = read_order(initial.name, "cancel", lock=True)
			if doc.custom_crm_order_no != payload["orderNo"]:
				conflict(_("The CRM order number does not match this ERP order."))
			existing = frappe.db.get_value(DOCTYPE, {"request_id": payload["requestId"]}, "name")
			if existing:
				record = frappe.get_doc(DOCTYPE, existing)
				if record.request_hash != request_hash(payload):
					conflict(_("This requestId was already used with different rejection content."))
				result = public_result(record, replay=True)
				frappe.db.commit()
				return result
			if frappe.db.exists(DOCTYPE, {"sales_order": doc.name}):
				conflict(_("This ERP order already has a MES rejection. Query or retry the original requestId."))
			validate_rejection(doc)
			doc.cancel()
			doc.db_set("custom_process_status", MES_REJECTED, update_modified=True)
			record = frappe.get_doc({
				"doctype": DOCTYPE, "request_id": payload["requestId"],
				"request_hash": request_hash(payload), "sales_order": doc.name,
				"company": doc.company, "crm_order_no": doc.custom_crm_order_no,
				"crm_approval_round": cint(doc.get("custom_crm_approval_round")),
				"reason": payload["reason"], "requested_by": frappe.session.user,
				"crm_remark": _("Rejected by MES: {0}").format(payload["reason"]),
				"trace_id": make_crm_trace_id(doc.name, CRM_STATUS_FINANCE_REJECTED),
				"status": "Pending", "attempt_count": 0, "retry_after": now_datetime(),
			})
			try:
				record = record.insert(ignore_permissions=True)
			except (frappe.DuplicateEntryError, frappe.UniqueValidationError):
				# Different CRM orders can race for the same site-wide requestId.
				conflict(_("This requestId was already used with different rejection content."))
			except frappe.QueryDeadlockError:
				# MariaDB may report a concurrent key insert as an invalidated snapshot.
				frappe.db.rollback()
				if frappe.db.get_value(DOCTYPE, payload["requestId"], "name", for_update=True):
					conflict(_("This requestId was already used with different rejection content."))
				raise
			doc.notify_update()
			queue_after_commit(record.name)
			# The CRM identity lock must cover both cancellation and outbox durability.
			frappe.db.commit()
			return public_result(record)
		except Exception:
			frappe.db.rollback()
			raise


def validate_rejection(doc):
	from crm_integration.crm_integration.order_revision import linked_facts, order_names
	from crm_integration.crm_integration.production_routing import MES, get_effective_production_route

	if not is_crm_integration_enabled(doc.company) or not get_mes_integration_services().is_enabled(doc.company):
		conflict(_("CRM and MES integration must both be enabled for this company."))
	if (doc.docstatus != 1 or doc.get("custom_process_status") != PENDING_PRODUCTION
		or doc.status in {"Closed", "Cancelled", "Stopped", "On Hold"}):
		conflict(_("Only a submitted order awaiting production can be rejected by MES."))
	if get_effective_production_route(doc) != MES:
		conflict(_("This order has no confirmed MES fulfillment route."))
	history = order_names(doc.custom_crm_order_no)
	active = [row.name for row in history if row.docstatus == 1]
	if active != [doc.name]:
		conflict(_("This is not the unique active ERP order for the CRM order number."))
	if history[-1].name != doc.name:
		conflict(_("A newer ERP order exists for this CRM order number. Resolve it before rejecting the order."))
	if not frappe.db.has_column("Stock Entry", "custom_sales_order"):
		frappe.throw(_("The Stock Entry Sales Order field is missing. Migrate the MES integration app first."))
	facts = linked_facts(doc)
	# Do not detach production/purchase facts via native cancellation side effects.
	if any(facts.get(key) for key in (
		"deliveryNotes", "workOrders", "productionPlans", "purchaseOrders", "stockEntries", "salesInvoices"
	)) or any(flt(row.get(key)) for row in doc.items for key in (
		"delivered_qty", "produced_qty", "work_order_qty", "ordered_qty", "billed_amt"
	)):
		conflict(_("This order has downstream production, stock, purchase, delivery or invoice records."))
	# Receipts follow native cancellation settings; no refund or reassignment here.


def public_result(record, replay=False):
	return {
		"requestId": record.request_id, "externalOrderId": record.sales_order,
		"orderNo": record.crm_order_no, "status": record.status,
		"erpCancelled": True, "crmNotified": record.status == "Notified",
		"reason": record.reason, "error": record.last_error or None,
		"attemptCount": cint(record.attempt_count), "idempotentReplay": replay,
	}


def get_rejection_result(request_id):
	require_schema()
	validate_request_id(request_id)
	# Frappe's native permission diagnostics can include the linked order number.
	previous_mute = frappe.flags.mute_messages
	previous_error = frappe.flags.error_message
	frappe.flags.mute_messages = True
	try:
		record = frappe.get_doc(DOCTYPE, request_id)
		if record.sales_order:
			read_order(record.sales_order)
		else:
			record = None
	except (frappe.DoesNotExistError, frappe.PermissionError):
		record = None
	finally:
		frappe.flags.mute_messages = previous_mute
		frappe.flags.error_message = previous_error

	if record is None:
		frappe.flags.disable_traceback = True
		frappe.throw(_("MES rejection result not found."), frappe.DoesNotExistError)
	return public_result(record)


def validate_request_id(request_id):
	if (not isinstance(request_id, str) or not request_id.strip()
		or request_id != request_id.strip() or len(request_id) > 140):
		frappe.throw(_("{0} must be a non-empty trimmed string of at most {1} characters.").format("request_id", 140))


@frappe.whitelist(methods=["GET", "POST"])
def get_order_rejection(sales_order):
	read_order(sales_order)
	if not frappe.db.exists("DocType", DOCTYPE):
		return None
	name = frappe.db.get_value(DOCTYPE, {"sales_order": sales_order}, "name")
	return public_result(frappe.get_doc(DOCTYPE, name)) if name else None


def queue_after_commit(name):
	frappe.db.after_commit.add(partial(enqueue_notification, name))


def enqueue_notification(name):
	try:
		# Frappe normalizes colons in job IDs; hash the opaque request ID to avoid collisions.
		job_id = "crm-mes-rejection-" + hashlib.sha256(name.encode()).hexdigest()
		frappe.enqueue(
			"crm_integration.crm_integration.order_rejection.notify_crm",
			queue="short", timeout=120, job_id=job_id,
			deduplicate=True, rejection_name=name,
		)
	except Exception:
		# The outbox is already committed. The bounded recovery scan will enqueue it.
		frappe.logger().error("Could not enqueue CRM MES rejection notification; recovery scan will retry")


def lock_record(name):
	return frappe.get_doc(DOCTYPE, name, for_update=True)


def validate_notification_identity(doc, record):
	from crm_integration.crm_integration.order_revision import order_names

	history = order_names(record.crm_order_no)
	if (doc.docstatus != 2 or doc.get("custom_process_status") != MES_REJECTED
		or doc.company != record.company
		or doc.get("custom_crm_order_no") != record.crm_order_no
		or cint(doc.get("custom_crm_approval_round")) != cint(record.crm_approval_round)
		or not history or history[-1].name != doc.name):
		conflict(_("The rejected order identity or approval round changed. CRM notification was stopped."))


def notify_crm(rejection_name):
	"""Serialize each send with R4 and use a persisted retry deadline after crashes."""
	initial = frappe.get_doc(DOCTYPE, rejection_name)
	with crm_sales_order_creation_lock(initial.crm_order_no):
		# The initial lookup must not pin a snapshot from before a competing job.
		frappe.db.rollback()
		try:
			frappe.db.get_value("Sales Order", initial.sales_order, "name", for_update=True)
			record = lock_record(initial.name)
			if record.status == "Notified":
				frappe.db.commit()
				return
			if record.status == "Failed" and not record.retry_after:
				# A queued duplicate must not restart a terminal/manual-review failure.
				frappe.db.commit()
				return
			if record.retry_after and get_datetime(record.retry_after) > now_datetime():
				frappe.db.commit()
				return
			if cint(record.attempt_count) >= MAX_ATTEMPTS:
				record.db_set({"status": "Failed", "retry_after": None,
					"last_error": _("CRM notification retry limit reached. An administrator can retry it.")})
				frappe.db.commit()
				return
			doc = frappe.get_doc("Sales Order", record.sales_order)
			validate_notification_identity(doc, record)
			record.db_set({"attempt_count": cint(record.attempt_count) + 1,
				"status": "Pending", "retry_after": add_to_date(now_datetime(), minutes=RETRY_MINUTES)})
			# Preserve the attempt and retry time even if HTTP succeeds and this worker dies.
			frappe.db.commit()
			push_sales_order_status_to_crm(
				doc, CRM_STATUS_FINANCE_REJECTED, remark=record.crm_remark,
				require_business_ack=True, trace_id=record.trace_id,
			)
			record.db_set({"status": "Notified", "notified_at": now_datetime(),
				"retry_after": None, "last_error": None})
			frappe.db.commit()
		except Exception as exc:
			# A deadlock may have invalidated every savepoint. Never use a partial rollback.
			frappe.db.rollback()
			record = lock_record(initial.name)
			if record.status == "Notified":
				frappe.db.commit()
				return
			evidence = getattr(exc, "crm_status_failure", None)
			terminal = isinstance(exc, OrderRejectionConflict) or cint(record.attempt_count) >= MAX_ATTEMPTS
			record.db_set({"status": "Failed",
				"retry_after": None if terminal else add_to_date(now_datetime(), minutes=RETRY_MINUTES),
				"last_error": (str(exc) if isinstance(exc, OrderRejectionConflict) else
					(evidence or {}).get("error_message") or
					_("CRM rejection notification failed. Check the integration logs before retrying."))})
			frappe.db.commit()
			# Optional diagnostics cannot roll back the durable recovery state.
			if evidence:
				try:
					create_crm_log(**{**evidence, "source": "MES Rejection"})
					frappe.db.commit()
				except Exception:
					frappe.db.rollback()
			frappe.logger().warning("CRM MES rejection notification failed; inspect its persisted status")


def recover_notifications():
	if not frappe.db.exists("DocType", DOCTYPE):
		return
	names = frappe.get_all(DOCTYPE,
		filters={"status": ["in", ["Pending", "Failed"]], "retry_after": ["<=", now_datetime()]},
		pluck="name", order_by="retry_after asc", limit_page_length=RECOVERY_BATCH_SIZE)
	for name in names:
		enqueue_notification(name)


@frappe.whitelist(methods=["POST"])
def retry_notification(request_id):
	frappe.only_for("System Manager")
	require_schema()
	validate_request_id(request_id)
	initial = frappe.get_doc(DOCTYPE, request_id)
	read_order(initial.sales_order)
	with crm_sales_order_creation_lock(initial.crm_order_no):
		frappe.db.rollback()
		try:
			doc = read_order(initial.sales_order, lock=True)
			record = lock_record(initial.name)
			if record.status != "Notified":
				validate_notification_identity(doc, record)
				record.add_comment("Info", _("CRM notification retry requested by an administrator."))
				record.db_set({"status": "Pending", "attempt_count": 0,
					"retry_after": now_datetime(), "last_error": None})
				queue_after_commit(record.name)
			frappe.db.commit()
			return public_result(record)
		except Exception:
			frappe.db.rollback()
			raise


def assert_mes_rejection_notified(doc):
	if doc.get("custom_process_status") != MES_REJECTED:
		return False
	require_schema()
	status = frappe.db.get_value(
		DOCTYPE, {"sales_order": doc.name, "company": doc.company, "crm_order_no": doc.custom_crm_order_no,
			"crm_approval_round": cint(doc.get("custom_crm_approval_round"))}, "status", for_update=True,
	)
	if status is None:
		conflict(_("The MES rejection record is missing or does not match this ERP order."))
	if status != "Notified":
		frappe.throw(
			_("The MES rejection has not been acknowledged by CRM. Retry its notification before resubmitting."),
			MESRejectionNotificationPending,
		)
	return True
