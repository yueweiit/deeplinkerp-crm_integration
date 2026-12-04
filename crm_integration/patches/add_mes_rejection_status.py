import frappe

from crm_integration.patches.add_crm_custom_fields import PROCESS_STATUS_OPTIONS


def execute():
	name = frappe.db.get_value("Custom Field", {"dt": "Sales Order", "fieldname": "custom_process_status"}, "name")
	if name:
		frappe.db.set_value("Custom Field", name, "options", PROCESS_STATUS_OPTIONS)
		frappe.clear_cache(doctype="Sales Order")
