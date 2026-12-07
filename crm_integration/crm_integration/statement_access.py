"""Use the same company/customer boundaries for the Desk page and native document routes."""

import frappe
from frappe import _
from frappe.permissions import get_allowed_docs_for_doctype, get_role_permissions, get_user_permissions

DOCTYPE = "Customer Account Statement"


def allowed_context(company, customer=None, *, user=None):
	user = user or frappe.session.user
	if user == "Administrator":
		return True
	restrictions = get_user_permissions(user)
	for doctype, name in (("Company", company), ("Customer", customer)):
		if not name:
			continue
		allowed = get_allowed_docs_for_doctype(restrictions.get(doctype, []), DOCTYPE)
		if allowed and name not in allowed:
			return False
		if not frappe.has_permission(doctype, "read", doc=name, user=user):
			return False
	return True


def require_context(company, customer=None):
	if not isinstance(company, str) or not company.strip():
		frappe.throw(_("Select a company."))
	if customer is not None and (not isinstance(customer, str) or not customer.strip()):
		frappe.throw(_("Select a customer and a currency."))
	if not get_role_permissions(DOCTYPE).get("read") or not allowed_context(company, customer):
		frappe.throw(_("You do not have access to this customer statement."), frappe.PermissionError)


def document_permission(doc, user=None, **kwargs):
	if not allowed_context(doc.company, doc.customer, user=user):
		frappe.throw(_("You do not have access to this customer statement."), frappe.PermissionError)
	return True


def list_conditions(user=None, **kwargs):
	user = user or frappe.session.user
	if user == "Administrator":
		return ""
	statement = frappe.qb.DocType(DOCTYPE)
	conditions = []
	restrictions = get_user_permissions(user)
	for fieldname, master in (("company", "Company"), ("customer", "Customer")):
		allowed = get_allowed_docs_for_doctype(restrictions.get(master, []), DOCTYPE)
		query = frappe.qb.get_query(
			master,
			fields=["name"],
			filters={"name": ["in", allowed]} if allowed else {},
			order_by=None,
			ignore_permissions=False,
			user=user,
		)
		conditions.append(statement[fieldname].isin(query))
	quote = '"' if frappe.db.db_type == "postgres" else "`"
	return (conditions[0] & conditions[1]).get_sql(quote_char=quote, with_namespace=True)
