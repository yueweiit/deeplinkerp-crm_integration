// A native Desk dialog keeps tab order, dismissal and link pickers consistent with forms.
/* exported StatementDrawer */
const scopeFields = ["company", "customer", "currency", "from_date", "to_date"];
const sameScope = (a, b) =>
	!!a && !!b && scopeFields.every((key) => (a[key] || "") === (b[key] || ""));

class StatementDrawer {
	constructor(desk, doc, data) {
		this.desk = desk;
		this.doc = doc;
		this.data = data;
		this.dataScope = data ? doc : null;
		this.tab = "receivables";
		this.ledgerSorts = {};
		this.sequence = 0;
		this.editable =
			doc.status === "Draft" &&
			(doc.name ? right(doc, "write") : frappe.model.can_create(api.doctype));
		const fields = [{ fieldname: "identity", fieldtype: "HTML" }];
		const field = (type, key, title, options) => ({
			fieldname: key,
			fieldtype: type,
			label: title,
			options,
			default: doc[key] || "",
			reqd: key !== "notes",
			read_only: !!doc.amended_from && ["company", "currency", "customer"].includes(key),
			onchange: () => this.changed(),
		});
		if (this.editable)
			fields.push(
				{ fieldtype: "Section Break" },
				field("Link", "company", __("Company"), "Company"),
				{ fieldtype: "Column Break" },
				field("Link", "currency", __("Currency"), "Currency"),
				{ fieldtype: "Section Break" },
				field("Link", "customer", __("Customer"), "Customer"),
				{ fieldtype: "Section Break" },
				field("Date", "from_date", __("From Date")),
				{ fieldtype: "Column Break" },
				field("Date", "to_date", __("To Date")),
				{ fieldtype: "Section Break" },
				field("Small Text", "notes", __("Notes"))
			);
		fields.push({ fieldtype: "Section Break" }, { fieldtype: "HTML", fieldname: "ledger" });
		const title = this.editable
			? doc.name
				? __("Edit Statement Draft")
				: __("New Statement")
			: __("Customer Statement");
		this.dialog = new frappe.ui.Dialog({
			title,
			fields,
			size: "large",
			no_submit_on_enter: true,
			secondary_action_label: __("Close"),
			secondary_action: () => this.dialog.hide(),
			...(this.editable
				? { primary_action_label: __("Save Draft"), primary_action: () => this.save() }
				: {}),
		});
		this.dialog.$wrapper.addClass("cs-drawer");
		this.dialog.$wrapper.find(".modal-body").addClass("cs-workbench");
		this.identity = this.dialog.fields_dict.identity.$wrapper[0];
		this.ledger = this.dialog.fields_dict.ledger.$wrapper[0];
		this.identity.innerHTML = this.identityHtml();
		this.identity.addEventListener("click", (e) => this.dispatch(e));
		this.ledger.addEventListener("click", (e) => this.dispatch(e));
		this.ledger.addEventListener("change", (event) => {
			const select = event.target.closest("[data-sort-select]");
			if (select && !this.busy) this.sortDetail(select);
		});
		this.dialog.$wrapper.on("input.cs_statement", "input,textarea", () => this.changed());
		this.dialog.onhide = () => {
			this.sequence++;
			if (desk.drawer === this) desk.drawer = null;
			desk.root.classList.remove("cs-drawer-open");
		};
		desk.root.classList.add("cs-drawer-open");
		this.render();
		this.dialog.show();
	}
	identityHtml() {
		const doc = this.doc;
		let identity = `<div class="cs-identity"><span>${
			doc.name ? esc(doc.name) : ""
		}</span>${statusBadge(doc.status)}</div>`;
		if (!this.editable) {
			identity += `<dl class="cs-doc-meta"><div><dt>${esc(__("Company"))}</dt><dd>${esc(
				doc.company
			)}</dd></div>
				<div><dt>${esc(__("Customer"))}</dt><dd>${link("Customer", doc.customer)}</dd></div>
				<div><dt>${esc(__("Currency"))}</dt><dd>${esc(doc.currency)}</dd></div>
				<div><dt>${esc(__("Statement Period"))}</dt><dd>${dateText(doc.from_date)} – ${dateText(
				doc.to_date
			)}</dd></div></dl>`;
			if (doc.notes)
				identity += `<p class="cs-note"><strong>${esc(__("Notes"))}</strong> ${esc(
					doc.notes
				)}</p>`;
			if (doc.void_reason)
				identity += `<p class="cs-note"><strong>${esc(
					__("Reason for Voiding")
				)}</strong> ${esc(doc.void_reason)}</p>`;
		}
		if (doc.amended_from)
			identity += `<p class="cs-note">${esc(__("Reissued From"))} ${deskLink(
				["statement", doc.amended_from],
				doc.amended_from
			)}</p>`;
		return identity + '<p class="cs-notice" role="status" hidden></p>';
	}
	fields() {
		if (!this.editable) return this.doc;
		const values = {};
		for (const key of [...scopeFields, "notes"])
			values[key] = this.dialog.get_value(key) || "";
		return values;
	}
	notice(text) {
		const p = this.identity.querySelector(".cs-notice");
		p.hidden = !text;
		p.textContent = text || "";
	}
	changed() {
		if (!this.ledger) return;
		this.sequence++;
		this.notice("");
		this.render();
	}
	render() {
		const values = this.fields();
		const doc = this.doc;
		const hasData = sameScope(values, this.dataScope) && !!this.data;
		const dirty = !sameScope(values, doc) || (values.notes || "") !== (doc.notes || "");
		const actions = [];
		if (this.editable)
			actions.push(btn("refresh", __("Refresh Details"), { style: "btn-default" }));
		if (hasData) actions.push(btn("preview", __("Customer Preview")));
		if (doc.status === "Draft" && doc.name && right(doc, "submit"))
			actions.push(btn("issue", __("Issue Statement"), { disabled: dirty }));
		if (doc.status === "Draft" && doc.name && right(doc, "delete"))
			actions.push(btn("delete", __("Delete Draft"), { style: "btn-link cs-danger" }));
		if (doc.status === "Issued") {
			actions.push(btn("pdf", __("Download PDF"), { style: "btn-default" }));
			if (right(doc, "cancel"))
				actions.push(btn("void", __("Void Statement"), { style: "btn-link cs-danger" }));
		}
		if (doc.status === "Void" && right(doc, "create"))
			actions.push(btn("reissue", __("Reissue"), { style: "btn-default" }));
		let content = `<div class="cs-drawer-tools">${actions.join("")}</div>`;
		if (hasData) {
			content +=
				metricStrip(this.data.totals, values.currency, this.data.precision) +
				`<nav class="cs-tabs" aria-label="${esc(__("Account Details"))}">${ledgerTabs()
					.map(([key, title]) => tabButton(key, title, this.tab === key, "ledger-tab"))
					.join("")}</nav>` +
				ledgerTable(
					this.tab,
					this.data,
					values.currency,
					true,
					this.ledgerSorts[this.tab]
				);
		} else {
			content += `<p class="cs-empty">${esc(
				__("Select the customer, currency and period, then refresh the details.")
			)}</p>`;
		}
		this.ledger.innerHTML = content;
		if (this.busy) this.setBusy(true);
	}
	setBusy(busy) {
		this.busy = busy;
		this.dialog.get_primary_btn().prop("disabled", busy);
		if (busy)
			this.ledger.querySelectorAll("button").forEach((button) => (button.disabled = true));
		else this.render();
	}
	async refresh() {
		const values = this.fields();
		if (scopeFields.some((key) => !values[key]))
			return this.notice(__("Select company, customer, currency and both dates."));
		if (values.to_date < values.from_date)
			return this.notice(__("End date must be on or after start date."));
		const seq = ++this.sequence;
		this.notice(__("Loading…"));
		try {
			const args = Object.fromEntries(scopeFields.map((key) => [key, values[key]]));
			const data = await call(statementModule, "preview_statement", args);
			if (seq !== this.sequence || !sameScope(values, this.fields())) return;
			this.dataScope = values;
			this.data = data;
			this.notice("");
			this.render();
		} catch {
			if (seq === this.sequence) this.notice(__("Could not refresh statement details."));
		}
	}
	save() {
		const v = this.fields();
		if (v.from_date > v.to_date)
			return this.notice(__("End date must be on or after start date."));
		return this.desk.documentMutation("save_draft", this.doc, v, this);
	}
	sortDetail(target) {
		sortLedger(this.ledgerSorts, this.tab, target, this.ledger, () => this.render());
	}
	dispatch(event) {
		const target = event.target.closest("[data-action]");
		if (!target || target.disabled || this.busy) return;
		switch (target.dataset.action) {
			case "sort-ledger":
				return this.sortDetail(target);
			case "refresh":
				return this.refresh();
			case "ledger-tab":
				this.tab = target.dataset.key;
				return this.render();
			case "preview":
				return clientPreview(this.fields(), this.data);
			default:
				return this.desk.rowAction(target.dataset.action, this.doc, this);
		}
	}
}
