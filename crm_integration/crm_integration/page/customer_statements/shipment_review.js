// A proposal stays local until finance confirms the receipt, batch, amount and reviewed version.
/* exported ShipmentPanel */
const shipmentModule = "crm_integration.crm_integration.shipment_statement";
const modeLabel = (mode) =>
	({
		Cash: __("Payment Before Shipment"),
		Credit: __("On Credit"),
		Mixed: __("Mixed Payment Terms"),
	}[mode] || __("Payment Terms"));
class ShipmentPanel {
	constructor(desk, scope) {
		this.desk = desk;
		this.scope = scope;
		this.root = desk.root.querySelector(".cs-shipment");
		this.root.hidden = false;
		this.sequence = 0;
		this.drafts = [];
		this.order = scope.source === "Sales Order" ? scope.name : scope.order;
		this.delivery = scope.source === "Delivery Note" ? scope.name : "";
		this.root.addEventListener("change", (event) => this.change(event));
		this.root.addEventListener("input", (event) => {
			if (event.target.matches('[data-field="amount"]')) this.updateProposal();
		});
		this.root.addEventListener("click", (event) => this.click(event));
	}
	active() {
		return this.desk.shipment === this && pageActive();
	}
	notice(text) {
		const target = this.root.querySelector(".cs-shipment-notice");
		if (target) {
			target.textContent = text || "";
			target.hidden = !text;
		}
	}
	setBusy(value) {
		this.root.setAttribute("aria-busy", String(value));
		this.root.querySelectorAll("button,select,input").forEach((el) => (el.disabled = value));
	}
	refreshLedger() {
		return this.desk.loadBalance();
	}
	async load() {
		const seq = ++this.sequence;
		this.proposedMode = null;
		this.review = null;
		this.loadError = false;
		this.loading = true;
		this.render();
		try {
			if (this.scope.source === "Sales Order") {
				const drafts = await call(shipmentModule, "get_shipment_drafts", {
					sales_order: this.order,
				});
				if (seq !== this.sequence || !this.active()) return;
				this.drafts = drafts || [];
				if (!this.drafts.some((d) => d.delivery_note === this.delivery))
					this.delivery = this.drafts.length === 1 ? this.drafts[0].delivery_note : "";
			}
			if (this.delivery) {
				const review = await call(shipmentModule, "get_shipment_review", {
					delivery_note: this.delivery,
					sales_order: this.order,
				});
				if (seq !== this.sequence || !this.active()) return;
				this.review = review;
			}
		} catch {
			if (seq === this.sequence && this.active()) this.loadError = true;
		} finally {
			if (seq === this.sequence && this.active()) {
				this.loading = false;
				this.render();
			}
		}
	}
	render() {
		const r = this.review;
		let doc = "";
		if (this.scope.source === "Sales Order" && this.drafts.length > 1) {
			doc = `<label>${esc(
				__("Delivery Note")
			)} <select class="form-control input-xs" data-field="batch">
				<option value="">${esc(__("Select a delivery note"))}</option>${this.drafts
				.map(
					(d) => `<option value="${esc(d.delivery_note)}"
				${this.delivery === d.delivery_note ? "selected" : ""}>${esc(d.delivery_note)} · ${money(
						d.shipment_amount,
						d.currency
					)} ${esc(d.currency)}</option>`
				)
				.join("")}</select></label>`;
		} else if (this.delivery) doc = link("Delivery Note", this.delivery);
		const heading = `<div class="cs-ship-heading"><h4>${esc(__("Shipment Review"))}</h4>${doc}
			${this.order ? link("Sales Order", this.order) : ""}</div>`;
		if (!r) {
			let message = "";
			if (this.loading) message = esc(__("Loading…"));
			else if (this.loadError)
				message =
					esc(__("Could not load the shipment review.")) +
					" " +
					btn("reload-shipment", __("Retry"));
			else if (!this.drafts.length) {
				message = esc(__("Prepare and save a delivery note to review this shipment."));
				if (frappe.model.can_create("Delivery Note"))
					message +=
						" " +
						btn("prepare-shipment", __("Prepare Delivery Note"), {
							style: "btn-default",
						});
			}
			this.root.innerHTML = heading + (message ? `<p class="cs-note">${message}</p>` : "");
			return;
		}
		const mode = r.can_choose_mode
			? `<label class="cs-choice">${esc(__("Payment Terms"))}
			<select data-field="mode" class="form-control input-xs"><option value="">${esc(
				__("Select payment terms")
			)}</option>
			${["Cash", "Credit"]
				.map(
					(value) =>
						`<option value="${value}" ${
							this.selectedMode(r) === value ? "selected" : ""
						}>${esc(modeLabel(value))}</option>`
				)
				.join("")}</select></label>`
			: `<span>${esc(modeLabel(r.mode))}</span>`;
		const controls = r.can_apply
			? `<div class="cs-proposal"><label>${esc(__("Advance Receipt"))}
			<select class="form-control input-xs" data-field="payment"><option value="">${esc(
				__("Select a receipt")
			)}</option>
			${(r.advances || [])
				.map(
					(p, i) =>
						`<option value="${i}">${esc(p.payment_entry)} · ${money(
							p.available_amount,
							p.currency
						)} ${esc(p.currency)}</option>`
				)
				.join("")}</select></label>
			<label>${esc(
				__("Proposed Advance")
			)}<input type="number" class="form-control input-xs" data-field="amount" min="0" step="any" inputmode="decimal"></label>
			${btn("apply", __("Apply Advance"), { style: "btn-default", disabled: true })}</div>`
			: "";
		const released = r.released
			? `<span class="indicator-pill green">${esc(__("Released"))}</span>`
			: btn("release", __("Release Shipment"), { style: "btn-primary", disabled: true });
		const metric = (title, value, attr = "") =>
			`<div><dt>${esc(title)}</dt><dd ${attr}>${money(value, r.currency)}</dd></div>`;
		const balances = this.customerBalances(r);
		const bound = (r.allocations || [])
			.map(
				(a) =>
					`${link("Payment Entry", a.payment_entry)} · ${money(
						a.amount,
						r.currency
					)} ${esc(r.currency)}`
			)
			.join(", ");
		this.root.innerHTML =
			heading +
			`<div class="cs-ship-policy">${mode}<span>${esc(r.currency)}</span>${released}</div>
			<dl class="cs-metrics cs-ship-amounts">${metric(
				__("Shipment Amount", null, "Customer Shipment Review"),
				r.shipment_amount
			)}
				${metric(__("Required Before Shipment"), r.required_before_delivery, 'data-value="required"')}
				${metric(__("Received for Shipment"), r.received_amount)}
				${metric(__("Due After Application"), r.remaining_amount, 'data-value="remaining"')}</dl>
			${controls}${bound ? `<p class="cs-note">${esc(__("Applied Receipts"))} · ${bound}</p>` : ""}
			${balances}
			<p class="cs-note cs-reason" data-reason></p><p class="cs-notice cs-shipment-notice" role="status" hidden></p>`;
		this.updateProposal();
		if (this.busy) this.setBusy(true);
	}
	customerBalances(review) {
		if (!review.customer_balances?.length) {
			const overdue = (review.overdue || [])
				.map((row) => `${money(row.amount, row.currency)} ${esc(row.currency)}`)
				.join(" · ");
			return overdue
				? `<p class="cs-note cs-overdue">${esc(
						__("Overdue Receivables")
				  )} · ${overdue}</p>`
				: "";
		}
		const rows = review.customer_balances.map((row) => {
			const figure = (title, field) =>
				`<span>${esc(title)} <b>${money(
					row[field],
					row.currency,
					row.precision
				)}</b></span>`;
			return `<div class="cs-ship-currency"><strong>${esc(row.currency)}</strong>
				${figure(__("Outstanding Receivables"), "outstanding")}${figure(__("Of Which Overdue"), "overdue")}
				${figure(__("Available Advances"), "advance")}</div>`;
		});
		return `<div class="cs-ship-balances"><span>${esc(
			__("Customer Balances")
		)}</span>${rows.join("")}</div>`;
	}
	selectedMode(review) {
		const choice = this.proposedMode;
		if (
			review.can_choose_mode &&
			choice?.delivery === review.delivery_note &&
			choice.order === review.sales_order
		)
			return choice.mode;
		return review.mode;
	}
	proposal() {
		const r = this.review;
		const selected = this.root.querySelector('[data-field="payment"]')?.value;
		const payment = selected !== "" && selected != null ? r.advances[Number(selected)] : null;
		const amount = Number(this.root.querySelector('[data-field="amount"]')?.value || 0);
		const mode = this.root.querySelector('[data-field="mode"]')?.value || r.mode;
		let required = r.required_before_delivery;
		if (r.can_choose_mode && mode) required = mode === "Cash" ? r.shipment_amount : 0;
		const missing = required == null ? null : Math.max(0, required - r.received_amount);
		const limit = Math.min(
			Number(payment?.available_amount) || 0,
			Math.max(0, r.shipment_amount - r.received_amount)
		);
		const valid =
			!!r.can_apply && !!payment && amount > 0 && amount <= limit && Number.isFinite(amount);
		const mayRelease =
			r.can_release || (r.can_choose_mode && mode && (!r.mode || mode !== r.mode));
		const release = !r.released && !!mayRelease && missing != null && missing <= 0 && !amount;
		return { payment, amount, mode, required, missing, limit, valid, release };
	}
	updateProposal() {
		const r = this.review;
		if (!r) return;
		const p = this.proposal();
		const displayRemaining =
			p.missing == null ? null : Math.max(0, p.missing - (p.valid ? p.amount : 0));
		this.root.querySelector('[data-value="required"]').textContent = money(
			p.required,
			r.currency
		);
		this.root.querySelector('[data-value="remaining"]').textContent = money(
			displayRemaining,
			r.currency
		);
		const apply = this.root.querySelector('[data-action="apply"]');
		if (apply) apply.disabled = !p.valid || this.busy;
		const release = this.root.querySelector('[data-action="release"]');
		if (release) release.disabled = !p.release || this.busy;
		const reason = this.root.querySelector("[data-reason]");
		const amountError = p.amount && !p.valid;
		reason.textContent = amountError
			? __(
					"Select a receipt and enter an amount within its available balance and the uncovered shipment amount."
			  )
			: p.valid
			? __("Confirm the proposed advance to apply it.")
			: !p.release && !r.released
			? r.reason || ""
			: "";
		reason.hidden = !reason.textContent;
	}
	change(event) {
		const field = event.target.dataset.field;
		if (field === "mode")
			this.proposedMode = {
				delivery: this.review.delivery_note,
				order: this.review.sales_order,
				mode: event.target.value,
			};
		if (field === "batch") {
			this.delivery = event.target.value;
			return this.load();
		}
		if (field === "payment") {
			const p = this.proposal();
			const amount = this.root.querySelector('[data-field="amount"]');
			amount.value =
				p.payment && p.limit ? Math.min(p.limit, p.missing > 0 ? p.missing : p.limit) : "";
		}
		this.updateProposal();
	}
	click(event) {
		const button = event.target.closest("button[data-action]");
		if (!button || button.disabled || this.busy) return;
		const action = button.dataset.action;
		if (action === "reload-shipment") return this.load();
		if (action === "prepare-shipment")
			return frappe.model.open_mapped_doc({
				method: "erpnext.selling.doctype.sales_order.sales_order.make_delivery_note",
				source_name: this.order,
			});
		const r = this.review;
		if (!r || !r.version) return;
		const p = this.proposal();
		if (action === "apply" && p.valid) {
			return frappe.confirm(
				__("Apply {0} {1} from {2} to shipment {3} for order {4}?", [
					money(p.amount, r.currency),
					esc(r.currency),
					esc(p.payment.payment_entry),
					esc(r.delivery_note),
					esc(r.sales_order),
				]),
				() =>
					this.mutate(
						"apply_shipment_advance",
						{ payment_entry: p.payment.payment_entry, amount: p.amount },
						r
					)
			);
		}
		if (action === "release" && p.release) {
			const mode = r.can_choose_mode ? p.mode : null;
			return frappe.confirm(
				__("Release shipment {0} for order {1} under {2}?", [
					esc(r.delivery_note),
					esc(r.sales_order),
					esc(modeLabel(p.mode)),
				]),
				() => this.mutate("release_shipment", { mode }, r)
			);
		}
	}
	async mutate(method, extra, review) {
		if (this.busy || this.review !== review || !this.active()) return;
		this.busy = true;
		this.setBusy(true);
		try {
			const next = await call(shipmentModule, method, {
				delivery_note: review.delivery_note,
				sales_order: review.sales_order,
				expected_version: review.version,
				...extra,
			});
			if (!this.active() || this.review !== review) return;
			this.review = next;
			this.render();
			this.refreshLedger();
			this.notice(
				method === "release_shipment" ? __("Shipment released.") : __("Advance applied.")
			);
		} catch {
			if (this.active() && this.review === review) {
				await this.load();
				if (this.active())
					this.notice(__("Review the latest shipment figures before trying again."));
			}
		} finally {
			this.busy = false;
			if (this.active()) {
				this.setBusy(false);
				if (this.review) this.updateProposal();
			}
		}
	}
}
