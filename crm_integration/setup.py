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
	"""Place the statement list beside Sales Order in the site's active navigation model."""
	import frappe

	if not frappe.db.exists("Page", "customer-statements"):
		return
	if frappe.db.exists("DocType", "Custom Sidebar") and frappe.db.exists("DocType", "Sidebar"):
		from frappe.desk.doctype.custom_sidebar.custom_sidebar import get_sidebar_layer, save_site_sidebar

		current = get_sidebar_layer(layer="site", module="Selling")
		rows = _statement_sidebar_items(current["items"], site_layer=True)
		if rows is not None:
			save_site_sidebar(module="Selling", items=rows, modified=current["modified"])
	elif frappe.db.exists("Workspace Sidebar", "Selling"):
		sidebar = frappe.get_doc("Workspace Sidebar", "Selling", for_update=True)
		if ensure_statement_sidebar_link(sidebar):
			sidebar.save(ignore_permissions=True)


def ensure_statement_sidebar_link(sidebar, method=None):
	"""Keep the link in place when a legacy Desk regenerates its sales menu."""
	import frappe

	if (sidebar.name or sidebar.title) != "Selling" or not frappe.db.exists("Page", "customer-statements"):
		return False
	if frappe.db.exists("DocType", "Sidebar"):
		return False
	rows = _statement_sidebar_items(sidebar.items)
	if rows is None:
		return False
	sidebar.set("items", rows)
	for index, row in enumerate(sidebar.items, start=1):
		row.idx = index
	return True


def _statement_sidebar_items(items, *, site_layer=False):
	page = "customer-statements"
	anchor = next(
		(
			row
			for row in items
			if not row.get("child")
			and (row.get("item_type") or row.get("link_type")) == "DocType"
			and row.get("link_to") == "Sales Order"
		),
		None,
	)
	if anchor is None:
		return None
	matches = [
		row
		for row in items
		if (row.get("item_type") or row.get("link_type")) == "Page" and row.get("link_to") == page
	]
	link = matches[0] if matches else dict(type="Link", link_type="Page", link_to=page, icon="book-open")
	kept = [row for row in items if row not in matches]
	kept.insert(kept.index(anchor) + 1, link)
	if kept == items and link.get("label") == "Customer Statements" and not link.get("child"):
		return None
	link.update(dict(label="Customer Statements", child=0))
	if site_layer and not matches:
		link["added"] = 1
	return kept
