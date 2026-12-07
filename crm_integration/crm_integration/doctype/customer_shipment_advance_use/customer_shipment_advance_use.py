"""Immutable evidence of a confirmed use of a customer receipt for a shipment."""

import frappe
from frappe import _
from frappe.model.document import Document


class CustomerShipmentAdvanceUse(Document):
	def validate(self):
		frappe.throw(_("Shipment advance history is read-only."), frappe.PermissionError)

	on_trash = validate
