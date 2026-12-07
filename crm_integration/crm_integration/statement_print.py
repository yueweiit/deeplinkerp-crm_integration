"""Customer-facing official print, rendered solely from the issued document."""

import json
from decimal import Decimal, InvalidOperation

import frappe
from frappe.utils import cint


def render_statement(doc, language=None):
	lang = (language or "en").lower().replace("_", "-").split("-")[0]
	lang = lang if lang in ("en", "es", "zh") else "en"
	data = json.loads(doc.snapshot_json)
	precision = data.get("precision")
	if precision is None:
		precision = frappe.get_precision("Customer Account Statement", "outstanding", currency=doc.currency)
	precision = 2 if precision is None else min(9, max(0, cint(precision)))

	def money(value):
		if value is None:
			return "—"
		try:
			number = Decimal(str(value))
		except ValueError, InvalidOperation:
			return "—"
		return f"{number:,.{precision}f}"

	return frappe.render_template(
		"templates/customer_statement.html",
		{
			"statement": doc,
			"data": data,
			"lang": lang,
			"t": lambda s: frappe._(s, lang=lang, context="Customer Account Statement"),
			"money": money,
		},
	)
