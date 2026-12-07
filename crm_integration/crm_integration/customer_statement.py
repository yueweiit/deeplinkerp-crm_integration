import json

import frappe
from frappe import _
from frappe.utils import cint, getdate

from crm_integration.crm_integration.doctype.customer_account_statement.customer_account_statement import (
	AMOUNTS,
	statement_period,
)
from crm_integration.crm_integration.statement_access import DOCTYPE, require_context

HEADER = (
	"name",
	"company",
	"customer",
	"currency",
	"from_date",
	"to_date",
	"notes",
	"status",
	"modified",
	"docstatus",
	"owner",
	"issued_at",
	"issued_by",
	"void_reason",
	"amended_from",
	*AMOUNTS,
)


def _permissions(doc=None):
	return {
		action: bool(frappe.has_permission(DOCTYPE, action, doc=doc))
		for action in ("read", "write", "delete", "submit", "cancel", "create")
	}


def _result(doc):
	doc.check_permission("read")
	header = {key: doc.get(key) for key in HEADER}
	header["permissions"] = _permissions(doc)
	return {"document": header, "data": json.loads(doc.snapshot_json)}


def _locked(name, action, expected_version):
	doc = frappe.get_doc(DOCTYPE, name, for_update=True)
	doc.check_permission(action)
	require_context(doc.company, doc.customer)
	if not expected_version or str(doc.modified) != str(expected_version):
		frappe.throw(
			_("This statement was changed by another user. Reload it to continue."),
			frappe.TimestampMismatchError,
		)
	return doc


@frappe.whitelist()
def list_statements(
	company: str,
	query: str | None = None,
	status: str | None = None,
	from_date=None,
	to_date=None,
	start=0,
	page_length=25,
):
	require_context(company)
	filters = {"company": company}
	if status:
		if status not in ("Draft", "Issued", "Void"):
			frappe.throw(_("Invalid statement status."))
		filters["status"] = status
	if from_date:
		filters["to_date"] = [">=", getdate(from_date)]
	if to_date:
		filters["from_date"] = ["<=", getdate(to_date)]
	if from_date and to_date:
		statement_period(from_date, to_date)
	options = dict(filters=filters)
	if query:
		options["or_filters"] = [
			[key, "like", "%" + str(query).strip() + "%"] for key in ("name", "customer")
		]
	items = frappe.get_list(
		DOCTYPE,
		fields=list(HEADER),
		order_by="modified desc, name desc",
		start=max(0, cint(start)),
		limit=max(1, min(100, cint(page_length))),
		**options,
	)
	count = frappe.get_list(DOCTYPE, fields=[{"COUNT": "name", "as": "total"}], order_by=None, **options)
	permissions = _permissions()
	for item in items:
		item["permissions"] = _permissions(frappe.get_doc({"doctype": DOCTYPE, **item}))
	return {"items": items, "total": count[0].total if count else 0, "permissions": permissions}


@frappe.whitelist()
def get_statement(name: str):
	doc = frappe.get_doc(DOCTYPE, name)
	require_context(doc.company, doc.customer)
	return _result(doc)


@frappe.whitelist()
def preview_statement(company, customer, currency, from_date, to_date):
	from crm_integration.crm_integration.statement_ledger import build_statement

	require_context(company, customer)
	period = statement_period(from_date, to_date)
	if not customer or not currency:
		frappe.throw(_("Select a customer and a currency."))
	return build_statement(company, customer, currency, *period)


@frappe.whitelist(methods=["POST"])
def save_draft(company, customer, currency, from_date, to_date, notes="", name=None, expected_version=None):
	doc = _locked(name, "write", expected_version) if name else frappe.new_doc(DOCTYPE)
	if doc.docstatus != 0:
		frappe.throw(_("Only draft statements can be edited."))
	require_context(company, customer)
	doc.update(
		dict(
			company=company,
			customer=customer,
			currency=currency,
			from_date=from_date,
			to_date=to_date,
			notes=notes or "",
		)
	)
	doc.save()
	return _result(doc)


@frappe.whitelist(methods=["POST"])
def issue_statement(name: str, expected_version):
	doc = _locked(name, "submit", expected_version)
	if doc.docstatus != 0:
		frappe.throw(_("Only draft statements can be issued."))
	doc.submit()
	return _result(doc)


@frappe.whitelist(methods=["POST"])
def void_statement(name: str, expected_version, reason: str):
	doc = _locked(name, "cancel", expected_version)
	if doc.docstatus != 1:
		frappe.throw(_("Only issued statements can be voided."))
	doc.void_reason = (reason or "").strip()
	doc.cancel()
	return _result(doc)


@frappe.whitelist(methods=["POST"])
def reissue_statement(name: str, expected_version):
	doc = _locked(name, "read", expected_version)
	frappe.has_permission(DOCTYPE, "create", throw=True)
	if doc.docstatus != 2:
		frappe.throw(_("Only void statements can be reissued."))
	existing = frappe.db.get_value(DOCTYPE, {"amended_from": name}, "name", for_update=True)
	if existing:
		return get_statement(existing)
	replacement = frappe.new_doc(DOCTYPE)
	for key in ("company", "customer", "currency", "from_date", "to_date", "notes"):
		replacement.set(key, doc.get(key))
	replacement.amended_from = doc.name
	replacement.insert()
	return _result(replacement)


@frappe.whitelist(methods=["POST"])
def delete_draft(name: str, expected_version):
	doc = _locked(name, "delete", expected_version)
	if doc.docstatus != 0:
		frappe.throw(_("Only draft statements can be deleted."))
	doc.delete()
	return {"name": name, "deleted": True}


@frappe.whitelist()
def download_pdf(name: str, language: str | None = None):
	from frappe.utils.pdf import get_pdf

	from crm_integration.crm_integration.statement_print import render_statement

	doc = frappe.get_doc(DOCTYPE, name)
	doc.check_permission("read")
	require_context(doc.company, doc.customer)
	if doc.docstatus != 1:
		frappe.throw(_("Issue the statement before downloading its official PDF."))
	frappe.local.response.filename = f"{doc.name}.pdf"
	frappe.local.response.filecontent = get_pdf(render_statement(doc, language or frappe.local.lang))
	frappe.local.response.type = "pdf"
