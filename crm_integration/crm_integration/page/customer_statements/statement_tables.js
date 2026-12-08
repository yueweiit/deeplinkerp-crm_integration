// Table cells keep native document links, currency precision and field labels on small screens.
/* exported esc, dateText, money, right, link, deskLink, btn, tabButton, statusBadge,
   statementTable, balanceTable, ledgerTabs, ledgerTable, metricStrip, clientPreview,
   nextTableSort, sortFocus, sortLedger, showPendingCardSort */
const esc = (value) => frappe.utils.escape_html(String(value ?? ""));
const dash = "—";
const dateText = (value) => (value ? esc(frappe.datetime.str_to_user?.(value) || value) : dash);
const locale = () => (frappe.boot.lang || "en").replaceAll("_", "-");
const currencies = new Map();

function money(value, currency, recordedPrecision) {
	if (value === null || value === undefined || value === "" || !Number.isFinite(Number(value)))
		return dash;
	const key = (currency || "") + ":" + (recordedPrecision ?? "");
	if (!currencies.has(key)) {
		const configured = recordedPrecision ?? frappe.boot.sysdefaults?.currency_precision;
		let precision = 2;
		if (configured !== undefined && configured !== null && configured !== "") {
			precision = Math.max(0, Math.min(9, Number(configured) || 0));
		} else if (/^[A-Z]{3}$/.test(currency)) {
			precision = new Intl.NumberFormat(locale(), {
				style: "currency",
				currency,
			}).resolvedOptions().maximumFractionDigits;
		}
		currencies.set(
			key,
			new Intl.NumberFormat(locale(), {
				minimumFractionDigits: precision,
				maximumFractionDigits: precision,
			})
		);
	}
	const formatter = currencies.get(key);
	return window.format_number
		? window.format_number(
				Number(value),
				null,
				formatter.resolvedOptions().maximumFractionDigits
		  )
		: formatter.format(Number(value));
}

function right(doc, permission) {
	if (!doc?.permissions) return false;
	return [true, 1].includes(doc.permissions[permission]);
}

function link(doctype, name, title) {
	if (!doctype || !name) return dash;
	return `<a class="cs-link" href="${esc(frappe.utils.get_form_link(doctype, name))}">${esc(
		title || name
	)}</a>`;
}

function deskLink(parts, text) {
	const url = "/desk/customer-statements/" + parts.map(encodeURIComponent).join("/");
	return `<a class="cs-link" href="${esc(url)}">${esc(text)}</a>`;
}

function btn(action, title, { row, style = "btn-link", name = "", disabled = false } = {}) {
	const accessible = name ? __("{0} {1}", [title, name]) : title;
	return `<button type="button" class="btn btn-xs ${style} cs-action" data-action="${action}" ${
		row === undefined ? "" : `data-row="${row}"`
	}
		aria-label="${esc(accessible)}" ${disabled ? "disabled" : ""}>${esc(title)}</button>`;
}

function tabButton(key, title, active, action) {
	return `<button type="button" class="cs-tab ${
		active ? "is-current" : ""
	}" data-action="${action}" data-key="${key}"
		aria-pressed="${active}">${esc(title)}</button>`;
}

function nextTableSort(current, key) {
	const ascending = ["name", "customer", "customer_name", "currency", "status"].includes(key);
	const desc = current?.sort_by === key ? current.sort_order === "asc" : !ascending;
	return { sort_by: key, sort_order: desc ? "desc" : "asc" };
}

function sortFocus(root, target) {
	if (!target || document.activeElement !== target) return () => {};
	const selector = target.matches("select")
		? "select[data-sort-select]"
		: target.matches(".cs-sort-direction")
		? ".cs-sort-direction"
		: `.cs-sort-heading[data-key="${target.dataset.key}"]`;
	return () => root.querySelector(selector)?.focus({ preventScroll: true });
}

function sortLedger(sorts, tab, target, host, render) {
	const key = target.dataset.key || target.value;
	sorts[tab] = nextTableSort(sorts[tab], key);
	const restore = sortFocus(host, target);
	render();
	restore();
}

function tableHeading(col, sorting) {
	let label = esc(col.title);
	let aria = "";
	if (sorting && col.key) {
		const active = sorting.sort?.sort_by === col.key;
		const desc = sorting.sort?.sort_order === "desc";
		if (active) aria = ` aria-sort="${desc ? "descending" : "ascending"}"`;
		label = `<button type="button" class="cs-sort-heading" data-action="${
			sorting.action
		}" data-key="${col.key}">${label}<span aria-hidden="true">${
			active ? (desc ? "↓" : "↑") : "↕"
		}</span></button>`;
	}
	return `<th class="${col.cls || ""}" scope="col" aria-label="${esc(
		col.title
	)}"${aria}>${label}</th>`;
}

function cardDirection(order) {
	const desc = order === "desc";
	const text = desc ? __("Descending") : __("Ascending");
	return { text: (desc ? "↓ " : "↑ ") + text, label: __("Reverse sort order ({0})", [text]) };
}

function showPendingCardSort(target, sort) {
	const card = target.closest?.(".cs-card-sort");
	if (!card) return;
	const direction = cardDirection(sort.sort_order);
	const button = card.querySelector(".cs-sort-direction");
	button.textContent = direction.text;
	button.setAttribute("aria-label", direction.label);
}

function cardSort(columns, { sort, action, extra }) {
	const choices = [...(extra || []), ...columns.filter((col) => col.key)];
	const { sort_by, sort_order } = sort || {};
	const label = __("Sort by", null, "Customer Account Statement");
	const direction = cardDirection(sort_order);
	const options = choices.map(
		(col) =>
			`<option value="${col.key}"${col.key === sort_by ? " selected" : ""}>${esc(
				col.title
			)}</option>`
	);
	return `<div class="cs-card-sort"><label><span>${esc(
		label
	)}</span><select class="form-control input-xs" data-sort-select="${action}">${
		sort_by ? "" : '<option value="" disabled selected>—</option>'
	}${options.join("")}</select></label>
		<button type="button" class="btn btn-default btn-xs cs-sort-direction" data-action="${action}" data-key="${
		sort_by || ""
	}" aria-label="${esc(direction.label)}"${sort_by ? "" : " hidden disabled"}>
			${esc(direction.text)}</button></div>`;
}

function markupTable(columns, rows, css, footers = [], sorting = null) {
	const th = columns.map((col) => tableHeading(col, sorting)).join("");
	const td = (values, footer = false) => {
		const span = footer ? values.findIndex((value, i) => i > 0 && value !== "") : 1;
		return values
			.map((value, i) => {
				if (i > 0 && i < span) return "";
				const col = columns[i];
				const tag = footer && i === 0 ? "th" : "td";
				const scope = tag === "th" ? ' scope="row"' : "";
				const colspan = tag === "th" && span > 1 ? ` colspan="${span}"` : "";
				return `<${tag} class="${col.cls || ""}"${scope}${colspan} data-label="${esc(
					col.title
				)}"><span class="cs-value">${value}</span></${tag}>`;
			})
			.join("");
	};
	const body = rows.map((row, i) => `<tr data-index="${i}">${td(row)}</tr>`).join("");
	const total = footers.length
		? `<tfoot>${footers.map((row) => `<tr>${td(row, true)}</tr>`).join("")}</tfoot>`
		: "";
	return (
		(sorting ? cardSort(columns, sorting) : "") +
		`<table class="cs-table ${css}"><thead><tr>${th}</tr></thead><tbody>${body}</tbody>${total}</table>`
	);
}

const totalsColumns = () => [
	{ key: "outstanding", title: __("Outstanding Receivables"), cls: "cs-money" },
	{ key: "overdue", title: __("Of Which Overdue"), cls: "cs-money" },
	{ key: "unbilled", title: __("Delivered, Unbilled"), cls: "cs-money" },
	{ key: "advance", title: __("Available Advances"), cls: "cs-money" },
];

function statusBadge(status) {
	const colors = { Draft: "orange", Issued: "green", Void: "gray" };
	return `<span class="indicator-pill ${colors[status] || "gray"}">${esc(
		__(status || dash)
	)}</span>`;
}

function currencyFooters(columns, totals, title) {
	return (totals || []).map((total) =>
		columns.map((col, index) => {
			if (index === 0)
				return `${esc(title)}<span class="sr-only"> · ${esc(total.currency)}</span>`;
			if (col.key === "currency") return esc(total.currency);
			if (col.cls?.includes("cs-money"))
				return verifiedMoney(total[col.key], total.currency, total.precision);
			return "";
		})
	);
}

function statementTable(items, totals, sort) {
	const columns = [
		{ key: "name", title: __("Statement No."), cls: "cs-number" },
		{ key: "customer", title: __("Customer"), cls: "cs-customer" },
		{ key: "to_date", title: __("Statement Period"), cls: "cs-period" },
		{ key: "currency", title: __("Currency"), cls: "cs-currency" },
		...totalsColumns(),
		{ key: "status", title: __("Status"), cls: "cs-status" },
		{ title: __("Actions"), cls: "cs-actions" },
	];
	const rows = items.map((doc, i) => {
		const canEdit = doc.status === "Draft" && right(doc, "write");
		const primary = btn("open", canEdit ? __("Edit") : __("View"), { row: i, name: doc.name });
		const actions = [];
		const extra = (action, title) =>
			btn(action, title, {
				row: i,
				name: doc.name,
				style: "btn-link" + (action === "void" ? " cs-danger" : ""),
			});
		if (doc.status === "Issued") {
			actions.push(extra("pdf", __("Download PDF")));
			if (right(doc, "cancel")) actions.push(extra("void", __("Void Statement")));
		}
		if (doc.status === "Void" && right(doc, "create"))
			actions.push(extra("reissue", __("Reissue")));
		let secondary = "";
		if (doc.status === "Draft" && right(doc, "delete")) {
			secondary = btn("delete", __("Delete"), {
				row: i,
				name: doc.name,
				style: "btn-link cs-danger",
			});
		} else if (actions.length) {
			secondary = `<details class="cs-more"><summary>${esc(
				__("More")
			)}</summary><div>${actions.join("")}</div></details>`;
		}
		return [
			deskLink(["statement", doc.name], doc.name),
			deskLink(
				["balance", doc.company, doc.customer, doc.currency],
				doc.customer_name || doc.customer
			),
			`<span>${dateText(
				doc.from_date
			)}</span><span class="cs-date-separator"> – </span><span>${dateText(
				doc.to_date
			)}</span>`,
			esc(doc.currency),
			...totalsColumns().map((col) =>
				verifiedMoney(doc[col.key], doc.currency, doc.precision)
			),
			statusBadge(doc.status),
			primary + secondary,
		];
	});
	return markupTable(
		columns,
		rows,
		"cs-statement-table",
		currencyFooters(columns, totals, __("Statement amount total")),
		{
			action: "sort-list",
			sort,
			extra: [{ key: "modified", title: __("Last Modified") }],
		}
	);
}

function balanceTable(items, company, totals, sort) {
	const columns = [
		{ key: "customer_name", title: __("Customer") },
		{ key: "currency", title: __("Currency"), cls: "cs-currency" },
		{ key: "actual_due", title: __("Amount Still Due"), cls: "cs-money cs-actual-due" },
		...totalsColumns(),
	];
	const rows = items.map((row) => {
		const customer = row.customer_name || row.customer;
		const identity = row.unavailable
			? `${esc(customer)}<small class="cs-unavailable">${esc(
					__("Balance unavailable")
			  )}</small>`
			: deskLink(["balance", company, row.customer, row.currency], customer);
		return [
			identity,
			esc(row.currency),
			actualDueValue(row, row.currency, row.precision),
			...totalsColumns().map((col) =>
				row.unavailable ? dash : verifiedMoney(row[col.key], row.currency, row.precision)
			),
		];
	});
	return markupTable(
		columns,
		rows,
		"cs-balance-table",
		currencyFooters(columns, totals, __("Balance total (all results)")),
		{ action: "sort-list", sort }
	);
}

function ledgerTabs() {
	return [
		["receivables", __("Open Receivables")],
		["deliveries", __("Delivered, Unbilled")],
		["advances", __("Advance Details")],
		["transactions", __("Transactions", null, "Customer Account Statement")],
		["orders", __("Historical Sales Orders")],
	];
}

function sortedLedgerRows(rows, columns, sort) {
	const col = columns.find((column) => column.key && column.key === sort?.sort_by);
	if (!col) return rows;
	const value = (row) => {
		const raw = row[col.key];
		if (!col.field) return raw || null;
		return numericAmount(raw);
	};
	return [...rows].sort((a, b) => {
		const left = value(a),
			right = value(b);
		if (left === right) return 0;
		if (left === null) return 1;
		if (right === null) return -1;
		return (left < right ? -1 : 1) * (sort.sort_order === "desc" ? -1 : 1);
	});
}

function ledgerTable(key, data, currency, withLinks = true, sort) {
	const docLink = (type, name) => (withLinks ? link(type, name) : esc(name || dash));
	const text = (title, fn) => ({ title, cell: fn });
	const amount = (title, field) => ({
		title,
		key: field,
		cls: "cs-money",
		cell: (row) => money(row[field], currency, data?.precision),
		field,
	});
	const source = (title, doctype) =>
		text(title, (row) => docLink(row.doctype || doctype, row.name));
	const order = text(__("Sales Order"), (row) => {
		const names = Array.isArray(row.orders) ? row.orders : [row.order];
		return (
			names
				.filter(Boolean)
				.map((name) => docLink("Sales Order", name))
				.join(", ") || dash
		);
	});
	const date = (title, key) => ({ title, key, cell: (row) => dateText(row[key]) });
	const advanceReceipt = text(__("Payment Entry"), (row) => {
		const name = docLink(row.doctype || "Payment Entry", row.name);
		return row.status
			? `${name}<small class="cs-advance-detail">${esc(
					__(row.status, null, "Customer Account Statement")
			  )}</small>`
			: name;
	});
	const received = amount(__("Received Amount", null, "Customer Account Statement"), "amount");
	const receivedDetails = (row) => {
		const adjustments = [
			[row.refunded, __("Refunded Amount", null, "Customer Account Statement")],
			[row.cancelled_amount, __("Cancelled Amount", null, "Customer Account Statement")],
		];
		return (
			received.cell(row) +
			adjustments
				.filter(([value]) => Number(value) > 0)
				.map(
					([value, label]) =>
						`<small class="cs-advance-detail">${esc(label)} <b>${money(
							value,
							currency,
							data.precision
						)}</b></small>`
				)
				.join("")
		);
	};
	const applications = (row) => {
		const entries = (row.applications || []).filter(
			(application) => application?.delivery_note
		);
		return (
			entries
				.map((application) => {
					const order = application.sales_order
						? docLink("Sales Order", application.sales_order)
						: "";
					const details = [
						order,
						dateText(application.date),
						money(application.amount, currency, data.precision),
					].filter(Boolean);
					return `<div class="cs-application">${docLink(
						"Delivery Note",
						application.delivery_note
					)}
				<small>${details.join(" · ")}</small></div>`;
				})
				.join("") || dash
		);
	};
	const movement = (row) => {
		const kind = row.description
			? esc(__(row.description, null, "Customer Account Statement"))
			: dash;
		return row.is_cash_movement === false
			? `${kind}<small class="cs-movement-type">${esc(__("Non-cash movement"))}</small>`
			: kind;
	};
	const definitions = {
		receivables: [
			source(__("Receivable", null, "Customer Account Statement"), "Sales Invoice"),
			order,
			date(__("Due Date"), "due_date"),
			amount(__("Amount"), "amount"),
			amount(__("Settled", null, "Customer Account Statement"), "settled"),
			amount(__("Outstanding", null, "Customer Account Statement"), "outstanding"),
		],
		deliveries: [
			source(__("Delivery Note"), "Delivery Note"),
			order,
			date(__("Date"), "date"),
			amount(__("Unbilled Amount"), "amount"),
		],
		advances: [
			advanceReceipt,
			date(__("Date"), "date"),
			{ ...received, cell: receivedDetails },
			amount(__("Allocated", null, "Customer Account Statement"), "allocated"),
			amount(__("Available", null, "Customer Account Statement"), "available"),
		],
		transactions: [
			source(__("Source Document")),
			date(__("Date"), "date"),
			text(__("Description"), movement),
			amount(__("Amount"), "amount"),
		],
		orders: [
			source(__("Sales Order"), "Sales Order"),
			date(__("Date"), "date"),
			amount(__("Order Amount", null, "Customer Account Statement"), "amount"),
			text(__("Status"), (row) => esc(__(row.status || dash))),
		],
	};
	const columns = definitions[key];
	const rows = data?.[key] || [];
	if (key === "advances" && withLinks) {
		columns.push({
			title: __("Applied Shipments"),
			cls: "cs-applications",
			cell: applications,
		});
	}
	if (
		key === "transactions" &&
		rows.some((row) => row.reference_doctype && row.reference_name)
	) {
		columns.splice(
			1,
			0,
			text(__("Related Document"), (row) =>
				docLink(row.reference_doctype, row.reference_name)
			)
		);
	}
	if (!rows.length) return `<p class="cs-empty">${esc(__("No entries for this period."))}</p>`;
	// Transaction amounts include both cash and non-cash movements.
	const footer =
		key !== "transactions"
			? columns.map((col, i) => {
					if (!i) return esc(key === "orders" ? __("Order amount total") : __("Total"));
					if (!col.field) return "";
					const amounts = rows.map((row) => numericAmount(row[col.field]));
					const sum = amounts.includes(null) ? null : amounts.reduce((a, b) => a + b, 0);
					return verifiedMoney(sum, currency, data?.precision);
			  })
			: null;
	return markupTable(
		columns,
		sortedLedgerRows(rows, columns, sort).map((row) => columns.map((col) => col.cell(row))),
		"cs-ledger-table",
		footer ? [footer] : [],
		withLinks ? { action: "sort-ledger", sort } : null
	);
}

function numericAmount(raw) {
	const value = typeof raw === "string" ? raw.trim() : raw;
	if (typeof value !== "number" && typeof value !== "string") return null;
	return value !== "" && Number.isFinite(Number(value)) ? Number(value) : null;
}

function verifiedMoney(raw, currency, precision) {
	const value = numericAmount(raw);
	if (value !== null) return money(value, currency, precision);
	return `<span class="cs-unverified">${esc(
		__("Not verified", null, "Customer Account Statement")
	)}</span>`;
}

function actualDueValue(balance, currency, precision) {
	return verifiedMoney(balance?.unavailable ? null : balance?.actual_due, currency, precision);
}

function metricStrip(totals, currency, precision, { liveBalance = false } = {}) {
	const primary = liveBalance
		? `<div class="cs-actual-due"><dt>${esc(__("Amount Still Due"))}</dt><dd>${actualDueValue(
				totals,
				currency,
				precision
		  )}</dd></div>`
		: "";
	return `<dl class="cs-metrics${
		liveBalance ? " cs-live-metrics" : ""
	}">${primary}${totalsColumns()
		.map(
			(col) => `<div class="${
				col.key === "overdue" && Number(totals?.overdue) > 0 ? "cs-overdue" : ""
			}">
		<dt>${esc(col.title)}</dt><dd>${money(totals?.[col.key], currency, precision)}</dd></div>`
		)
		.join("")}</dl>`;
}

function clientPreview(scope, data) {
	const dialog = new frappe.ui.Dialog({
		title: __("Customer Preview"),
		size: "extra-large",
		fields: [{ fieldname: "preview", fieldtype: "HTML" }],
	});
	const $area = dialog.fields_dict.preview.$wrapper;
	$area.addClass("cs-workbench cs-preview").html(`<h4>${esc(scope.customer)}</h4><p>${esc(
		scope.company
	)} · ${esc(scope.currency)}
		· ${dateText(scope.from_date)} – ${dateText(scope.to_date)}</p>${metricStrip(
		data.totals,
		scope.currency,
		data.precision
	)}
		${ledgerTabs()
			.filter(([key]) => ["receivables", "deliveries", "advances"].includes(key))
			.map(
				([key, title]) =>
					`<h5>${esc(title)}</h5>${ledgerTable(key, data, scope.currency, false)}`
			)
			.join("")}`);
	dialog.show();
}
