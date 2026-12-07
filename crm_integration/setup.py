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

		# The editor returns translated labels. Round-trip the source labels when updating a site menu.
		language = frappe.local.lang
		try:
			frappe.local.lang = ""
			current = get_sidebar_layer(layer="site", module="Selling")
			rows = _statement_sidebar_items(current["items"], site_layer=True)
			if rows is not None:
				save_site_sidebar(module="Selling", items=rows, modified=current["modified"])
		finally:
			frappe.local.lang = language
	elif frappe.db.exists("Workspace Sidebar", "Selling"):
		sidebar = frappe.get_doc("Workspace Sidebar", "Selling", for_update=True)
		if ensure_statement_sidebar_link(sidebar):
			# Legacy Desk exports a standard sidebar to its owning app in developer mode.
			in_import = frappe.flags.in_import
			try:
				frappe.flags.in_import = True
				sidebar.save(ignore_permissions=True)
			finally:
				frappe.flags.in_import = in_import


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
		(row for row in items if not row.get("child") and _plain_sidebar_link(row, "DocType", "Sales Order")),
		None,
	)
	if anchor is None:
		return None
	matches = [row for row in items if _plain_sidebar_link(row, "Page", page)]
	link = matches[0] if matches else dict(type="Link", link_type="Page", link_to=page, icon="book-open")
	kept = [row for row in items if row not in matches]
	kept.insert(kept.index(anchor) + 1, link)
	if kept == items and link.get("label") and not link.get("child"):
		return None
	link.update(dict(label=link.get("label") or "Customer Statements", child=0))
	if site_layer and not matches:
		link["added"] = 1
	return kept


def _plain_sidebar_link(row, kind, target):
	"""A filtered list, routed shortcut or named custom link is a separate menu item."""
	key = row.get("key")
	return (
		row.get("type") in (None, "", "Link")
		and (row.get("item_type") or row.get("link_type")) == kind
		and row.get("link_to") == target
		and (not key or "|" in key)
		and not any(row.get(field) for field in ("url", "filters", "route"))
		and (key or not any(row.get(field) for field in ("route_options", "navigate_to_tab", "tab")))
	)
