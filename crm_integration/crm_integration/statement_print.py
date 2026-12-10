"""Customer-facing official print, rendered solely from the issued document."""

import json
from decimal import Decimal, InvalidOperation

import frappe
from frappe.utils import cint
from frappe.utils.jinja import get_jenv, safe_render_flags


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

	env = get_jenv(restrict_globals=True)
	template = env.get_template("crm_integration/templates/customer_statement.html", globals=env.globals)
	with safe_render_flags():
		return template.render(
			statement=doc,
			data=data,
			lang=lang,
			t=lambda s: frappe._(s, lang=lang, context="Customer Account Statement"),
			money=money,
		)
