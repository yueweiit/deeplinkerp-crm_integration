import json

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import getdate, now_datetime

from crm_integration.crm_integration.statement_access import DOCTYPE, require_context

AMOUNTS = ("outstanding", "overdue", "unbilled", "advance")


def encode_snapshot(value):
	return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def statement_period(from_date, to_date):
	if not from_date or not to_date or getdate(from_date) > getdate(to_date):
		frappe.throw(_("Choose a valid statement period."))
	return getdate(from_date), getdate(to_date)


class CustomerAccountStatement(Document):
	def validate(self):
		from crm_integration.crm_integration.statement_ledger import build_statement

		require_context(self.company, self.customer)
		if not self.customer or not self.currency:
			frappe.throw(_("Select a customer and a currency."))
		self.from_date, self.to_date = statement_period(self.from_date, self.to_date)
		prior = self.get_doc_before_save()
		if prior and prior.amended_from != self.amended_from:
			frappe.throw(_("The original statement cannot be changed."))
		if self.amended_from:
			original = frappe.get_doc(DOCTYPE, self.amended_from, for_update=True)
			original.check_permission("read")
			if original.docstatus != 2 or (original.company, original.customer, original.currency) != (
				self.company,
				self.customer,
				self.currency,
			):
				frappe.throw(_("Reissue the void statement for the same company, customer and currency."))
		self.issued_by = None
		self.issued_at = None
		self.void_reason = None
		self.status = "Draft"
		data = build_statement(self.company, self.customer, self.currency, self.from_date, self.to_date)
		self.snapshot_json = encode_snapshot(data)
		for key in AMOUNTS:
			self.set(key, data["totals"][key])

	def before_submit(self):
		prior = self.get_doc_before_save()
		if not prior or prior.snapshot_json != self.snapshot_json or prior.notes != self.notes:
			frappe.throw(_("The statement changed. Save and review the draft before issuing it."))
		self.status = "Issued"
		self.issued_at = now_datetime()
		self.issued_by = frappe.session.user

	def before_cancel(self):
		prior = self.get_doc_before_save()
		reason = (self.void_reason or "").strip()
		if not reason or not prior:
			frappe.throw(_("Enter a reason for voiding this statement."))
		# The native cancel route accepts a document payload. Restore the entire issued record.
		for field in self.meta.fields:
			if field.fieldname not in ("status", "void_reason"):
				self.set(field.fieldname, prior.get(field.fieldname))
		require_context(self.company, self.customer)
		self.void_reason = reason
		self.status = "Void"

	def before_update_after_submit(self):
		frappe.throw(_("Issued statements are frozen. Void and reissue to make a correction."))

	def on_trash(self):
		if self.docstatus != 0:
			frappe.throw(_("Only draft statements can be deleted."))

	def validate_share(self, share):
		# Frappe DocShare overrides User Permissions. Statement access follows the customer and company.
		frappe.throw(
			_("Manage statement access through company and customer permissions."), frappe.PermissionError
		)

	def before_discard(self):
		frappe.throw(_("Only draft statements can be deleted."))
