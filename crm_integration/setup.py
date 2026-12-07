"""Idempotent schema synchronization for CRM integration fields."""


def sync_custom_fields():
	from crm_integration.patches.add_company_integration_switches import execute as add_company_fields
	from crm_integration.patches.add_crm_custom_fields import execute as add_crm_fields
	from crm_integration.patches.add_item_tax_amount_field import execute as add_tax_fields
	from crm_integration.patches.add_direct_fulfillment_products import execute as add_direct_products
	from crm_integration.patches.add_product_source_fields import execute as add_product_source_fields

	add_company_fields()
	add_crm_fields()
	add_tax_fields()
	add_direct_products()
	add_product_source_fields()


def after_install():
	sync_custom_fields()
	sync_statement_sidebar()


def after_migrate():
	sync_custom_fields()
	sync_statement_sidebar()


def sync_statement_sidebar():
	"""Place the shared statement list next to Sales Order while preserving other links."""
	import frappe

	if not frappe.db.exists("Workspace Sidebar", "Selling"):
		return
	sidebar = frappe.get_doc("Workspace Sidebar", "Selling", for_update=True)
	if ensure_statement_sidebar_link(sidebar):
		sidebar.save(ignore_permissions=True)


def ensure_statement_sidebar_link(sidebar, method=None):
	"""Keep the shared link in place when ERPNext creates or regenerates its sales menu."""
	import frappe

	if (sidebar.name or sidebar.title) != "Selling" or not frappe.db.exists("Page", "customer-statements"):
		return False
	items = list(sidebar.items)
	anchor = next(
		(
			row
			for row in items
			if not row.child and row.link_type == "DocType" and row.link_to == "Sales Order"
		),
		None,
	)
	if not anchor:
		return False
	page = "customer-statements"
	matches = [row for row in items if row.link_type == "Page" and row.link_to == page]
	link = (
		matches[0]
		if matches
		else sidebar.append(
			"items",
			{
				"type": "Link",
				"link_type": "Page",
				"link_to": page,
				"label": "Customer Statements",
				"icon": "book-open",
				"child": 0,
			},
		)
	)
	kept = [row for row in items if row not in matches]
	kept.insert(kept.index(anchor) + 1, link)
	if kept == items and link.label == "Customer Statements" and not link.child:
		return False
	link.label, link.child = "Customer Statements", 0
	for index, row in enumerate(kept, start=1):
		row.idx = index
	sidebar.set("items", kept)
	return True
