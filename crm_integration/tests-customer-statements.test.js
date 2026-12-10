const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const dir = path.join(__dirname, "crm_integration/page/customer_statements");

const read = (file) => (fs.existsSync(file) ? fs.readFileSync(file, "utf8") : "");
const clone = (object) => JSON.parse(JSON.stringify(object));
const escape = (s) =>
	String(s)
		.replaceAll("&", "&amp;")
		.replaceAll("<", "&lt;")
		.replaceAll(">", "&gt;")
		.replaceAll('"', "&quot;");

function fixture(granted = true) {
	const forms = {};
	const calls = [];
	const routes = [];
	const context = {
		frappe: {
			pages: { "customer-statements": {} },
			ui: { form: { on: (name, handlers) => (forms[name] = handlers) } },
			provide: () => {},
			model: {},
			defaults: { get_user_default: () => "MX" },
			utils: {
				escape_html: escape,
				get_form_link: (type, name) =>
					"/desk/" +
					type.toLowerCase().replaceAll(" ", "-") +
					"/" +
					encodeURIComponent(name),
			},
			set_route: (...route) => routes.push(clone(route)),
			new_doc: (doctype, values) => calls.push(clone([doctype, values])),
			msgprint: (text) => calls.push(text),
			call: async (args) => {
				calls.push(args);
				return { message: {} };
			},
			datetime: { get_today: () => "2026-12-07" },
			boot: { lang: "en", sysdefaults: { currency_precision: "2" } },
		},
		__: (value, args = []) => value.replace(/\{(\d+)\}/g, (_, id) => args[id]),
		crm_integration: { customer_statements: {} },
		document: {},
		$: () => ({ ready() {}, on() {} }),
		Intl,
		URLSearchParams,
		requestAnimationFrame: () => {},
		setTimeout,
		clearTimeout,
	};
	for (const right of ["read", "write", "create", "cancel", "submit", "delete"]) {
		context.frappe.model["can_" + right] = () => granted;
	}
	context.window = context;
	vm.createContext(context);
	const pause = (filename) => vm.runInContext(read(filename), context, { filename });
	pause(path.join(__dirname, "public/js/customer_statement_entry.js"));
	pause(path.join(__dirname, "public/js/customer.js"));
	const main = read(path.join(dir, "customer_statements.js")).replace(
		/\{% include "crm_integration\/crm_integration\/page\/customer_statements\/([^"]+)" %\}/g,
		(_, filename) => read(path.join(dir, filename))
	);
	vm.runInContext(main, context);
	return { context, forms, calls, routes, ui: context.crm_integration.customer_statements };
}

test("Customer form opens the scoped balances and a native unallocated receipt", () => {
	const { forms, calls, routes } = fixture();
	assert.equal(typeof forms.Customer?.refresh, "function");
	const buttons = new Map();
	forms.Customer.refresh({
		doc: { doctype: "Customer", name: "C-A" },
		add_custom_button: (label, fn) => buttons.set(label, fn),
	});
	buttons.get("Customer Balance")();
	assert.deepEqual(routes[0].flat(), ["customer-statements", "balances", "MX", "C-A"]);
	buttons.get("Record Advance")();
	assert.deepEqual(calls[0], [
		"Payment Entry",
		{ company: "MX", payment_type: "Receive", party_type: "Customer", party: "C-A" },
	]);
});

test("Customer with no statement or receipt rights sees neither action", () => {
	const { forms } = fixture(false);
	assert.equal(typeof forms.Customer?.refresh, "function");
	const buttons = [];
	forms.Customer.refresh({
		doc: { doctype: "Customer", name: "A" },
		add_custom_button: (label) => buttons.push(label),
	});
	assert.deepEqual(buttons, []);
});

test("Pending Final Payment enters this order's shipment review and permits preparing a draft", () => {
	const { context, routes } = fixture();
	vm.runInContext(read(path.join(__dirname, "public/js/sales_order.js")), context);
	const buttons = new Map();
	context.cleanup_reject_cancel_button = () => {};
	context.can_replace_cancel_with_reject = () => false;
	const frm = {
		doc: {
			doctype: "Sales Order",
			name: "SO-1",
			docstatus: 1,
			company: "MX",
			customer: "C-A",
			currency: "MXN",
			custom_process_status: "Pending Final Payment",
		},
		_crm_integration_enabled: true,
		add_custom_button: (label, fn) => buttons.set(label, fn),
	};
	context.add_production_flow_buttons(frm);
	assert.ok(buttons.has("Review Shipment"));
	buttons.get("Review Shipment")();
	assert.deepEqual(routes[0].flat(), [
		"customer-statements",
		"balance",
		"MX",
		"C-A",
		"MXN",
		"Sales Order",
		"SO-1",
	]);
	assert.equal(context.can_create_delivery_note(frm), true);
});

test("statement rows use versioned record rights, links, nullable money and escaped labels", () => {
	const { ui } = fixture();
	assert.equal(typeof ui.statementTable, "function");
	const writable = {
		read: true,
		write: true,
		delete: true,
		submit: true,
		cancel: true,
		create: true,
	};
	const base = {
		name: "ST-001",
		customer: "<Z>",
		company: "MX",
		currency: "MXN",
		from_date: "2026-12-01",
		to_date: "2026-12-07",
		outstanding: 0,
		overdue: null,
		unbilled: 1100,
		advance: 0,
		modified: "v1",
		permissions: writable,
	};
	const html = String(ui.statementTable([{ ...base, status: "Draft" }]));
	assert.match(html, /ST-001/);
	assert.match(html, /&lt;Z&gt;/);
	assert.doesNotMatch(html, /<Z>/);
	assert.match(html, /aria-label="Edit/);
	assert.match(html, /aria-label="Delete/);
	assert.match(html, /0\.00/);
	assert.match(html, /—/);
	for (const [status, allowed, blocked] of [
		["Issued", "Download PDF", "Delete"],
		["Void", "Reissue", "Download PDF"],
	]) {
		const row = ui.statementTable([{ ...base, status }]);
		assert.ok(row.includes(allowed));
		assert.ok(!row.includes('aria-label="' + blocked));
	}
	const restricted = ui.statementTable([
		{ ...base, status: "Draft", permissions: { read: true } },
	]);
	assert.match(restricted, /aria-label="View/);
	assert.doesNotMatch(restricted, /aria-label="(?:Edit|Delete)/);
});

test("detail tabs link to source documents, including settled historical orders", () => {
	const { ui } = fixture();
	assert.equal(typeof ui.ledgerTable, "function");
	const data = {
		orders: [{ name: "SO-100", date: "2026-11-02", amount: 2300, status: "Completed" }],
		receivables: [
			{
				doctype: "Sales Invoice",
				name: "SI-1",
				order: "SO-100",
				due_date: "2026-12-01",
				amount: 60,
				settled: 20,
				outstanding: 40,
			},
		],
	};
	assert.match(ui.ledgerTable("orders", data, "MXN"), /href="\/desk\/sales-order\/SO-100"/);
	assert.match(ui.ledgerTable("orders", data, "MXN"), /Completed/);
	assert.match(ui.ledgerTable("receivables", data, "MXN"), /href="\/desk\/sales-invoice\/SI-1"/);
});

test("late filtered results cannot replace the newer statement list", async () => {
	const { ui, context } = fixture();
	assert.equal(typeof ui.StatementDesk, "function");
	const arrivals = [];
	const callbacks = [];
	context.frappe.call = () => new Promise((resolve) => callbacks.push(resolve));
	const desk = Object.create(ui.StatementDesk.prototype);
	Object.assign(desk, {
		listSequence: 0,
		tab: "statements",
		filterValues: () => ({ company: "MX" }),
		start: 0,
		listStatus() {},
		renderRows(result) {
			arrivals.push(result.items[0].name);
		},
	});
	const first = desk.loadList();
	const second = desk.loadList();
	callbacks[1]({ message: { items: [{ name: "NEW" }], total: 1 } });
	await second;
	callbacks[0]({ message: { items: [{ name: "OLD" }], total: 1 } });
	await first;
	assert.deepEqual(arrivals, ["NEW"]);
});

test("shipment actions are locked to the reviewed version and cannot be double-submitted", async () => {
	const { ui, context } = fixture();
	assert.equal(typeof ui.ShipmentPanel, "function");
	const panel = Object.create(ui.ShipmentPanel.prototype);
	const review = { delivery_note: "DN-3", sales_order: "SO-2", version: "v1" };
	let accept;
	let count = 0;
	context.frappe.call = ({ args }) => {
		count++;
		assert.deepEqual(clone(args), {
			delivery_note: "DN-3",
			sales_order: "SO-2",
			expected_version: "v1",
			mode: "Credit",
		});
		return new Promise((resolve) => {
			accept = resolve;
		});
	};
	Object.assign(panel, {
		review,
		active: () => true,
		render() {},
		refreshLedger() {},
		setBusy() {},
		updateProposal() {},
		notice() {},
		sequence: 0,
	});
	const one = panel.mutate("release_shipment", { mode: "Credit" }, review);
	const two = panel.mutate("release_shipment", { mode: "Credit" }, review);
	assert.equal(count, 1);
	accept({ message: { ...review, version: "v2", released: true } });
	await Promise.all([one, two]);
	assert.equal(panel.review.version, "v2");
	await panel.mutate("release_shipment", { mode: "Credit" }, review);
	assert.equal(count, 1);
});

test("a proposed cash advance cannot release an unpaid batch until the server confirms application", () => {
	const { ui } = fixture();
	const panel = Object.create(ui.ShipmentPanel.prototype);
	panel.review = {
		currency: "MXN",
		mode: "Cash",
		can_apply: true,
		can_release: false,
		can_choose_mode: false,
		shipment_amount: 30000,
		required_before_delivery: 30000,
		received_amount: 10000,
		remaining_amount: 20000,
		advances: [
			{ payment_entry: "PE-1", available_amount: 8000 },
			{ payment_entry: "PE-2", available_amount: 30000 },
		],
	};
	const values = { payment: "0", amount: "8000", mode: null };
	panel.root = {
		querySelector: (selector) => ({ value: values[selector.match(/="([^"]+)"/)[1]] }),
	};
	assert.equal(panel.proposal().missing, 20000);
	assert.equal(panel.proposal().valid, true);
	assert.equal(panel.proposal().release, false);
	values.amount = "20000";
	assert.equal(panel.proposal().valid, false);
	values.payment = "1";
	assert.equal(panel.proposal().valid, true);
	assert.equal(panel.proposal().release, false);
	panel.review.received_amount = 30000;
	panel.review.can_release = true;
	values.amount = "";
	assert.equal(panel.proposal().release, true);
});

test("choosing contractual credit is available only to an authorized reviewer", () => {
	const { ui } = fixture();
	const panel = Object.create(ui.ShipmentPanel.prototype);
	panel.review = {
		mode: null,
		can_release: false,
		can_choose_mode: false,
		shipment_amount: 150,
		required_before_delivery: null,
		received_amount: 0,
	};
	const input = { mode: "Credit", payment: "", amount: "" };
	panel.root = {
		querySelector: (selector) => ({ value: input[selector.match(/="([^"]+)"/)[1]] }),
	};
	assert.equal(panel.proposal().release, false);
	panel.review.can_choose_mode = true;
	assert.equal(panel.proposal().release, true);
	input.mode = "Cash";
	assert.equal(panel.proposal().release, false);
});

test("deleting a draft confirms its number and customer and sends the displayed version once", async () => {
	const { ui, context } = fixture();
	const desk = Object.create(ui.StatementDesk.prototype);
	const doc = {
		name: "ST-300",
		modified: "v7",
		customer: "<Acme>",
		status: "Draft",
		permissions: { delete: true },
	};
	let yes,
		submitted = 0,
		finish;
	let prompt = "";
	context.frappe.confirm = (message, accept) => {
		prompt = message;
		yes = accept;
	};
	context.frappe.get_route = () => ["customer-statements"];
	context.frappe.show_alert = () => {};
	context.frappe.call = ({ method, args }) => {
		submitted++;
		assert.match(method, /delete_draft$/);
		assert.deepEqual(clone(args), { name: "ST-300", expected_version: "v7" });
		return new Promise((resolve) => {
			finish = resolve;
		});
	};
	Object.assign(desk, { pending: new Set(), docSequence: 0, tab: "statements", loadList() {} });
	desk.rowAction("delete", { ...doc, status: "Issued" });
	assert.equal(yes, undefined);
	desk.rowAction("delete", doc);
	assert.match(prompt, /ST-300/);
	assert.match(prompt, /&lt;Acme&gt;/);
	const one = yes();
	const two = yes();
	assert.equal(submitted, 1);
	finish({ message: { name: doc.name, deleted: true } });
	await Promise.all([one, two]);
});

test("stale draft saves keep the operator's form open with their input", async () => {
	const { ui, context } = fixture();
	const desk = Object.create(ui.StatementDesk.prototype);
	const doc = { name: "ST-1", modified: "v3", status: "Draft" };
	const feedback = [];
	const drawer = {
		setBusy: () => {},
		notice: (msg) => feedback.push(msg),
		dialog: {
			hide() {
				throw Error("A rejected save must keep the input");
			},
		},
	};
	Object.assign(desk, { pending: new Set(), drawer, docSequence: 0, tab: "statements" });
	context.frappe.call = async ({ args }) => {
		assert.equal(args.notes, "Entered adjustment");
		assert.equal(args.expected_version, "v3");
		throw { status: 409 };
	};
	await desk.documentMutation("save_draft", doc, { notes: "Entered adjustment" }, drawer);
	assert.equal(desk.drawer, drawer);
	assert.match(feedback[0], /changed/);
});

test("delivery notes with multiple source orders require a choice before reviewing the batch", () => {
	const { ui, routes, context } = fixture();
	let accept;
	context.frappe.prompt = (field, fn) => {
		assert.deepEqual(clone(field.options), ["", "SO-A", "SO-B"]);
		accept = fn;
	};
	const doc = {
		doctype: "Delivery Note",
		name: "DN-9",
		company: "MX",
		customer: "C",
		currency: "MXN",
		items: [
			{ against_sales_order: "SO-A" },
			{ against_sales_order: "SO-A" },
			{ against_sales_order: "SO-B" },
		],
	};
	ui.reviewShipment({ doc });
	assert.equal(routes.length, 0);
	accept({ order: "SO-B" });
	assert.deepEqual(routes[0].flat(), [
		"customer-statements",
		"balance",
		"MX",
		"C",
		"MXN",
		"Delivery Note",
		"DN-9",
		"SO-B",
	]);
	doc.__unsaved = true;
	ui.reviewShipment({ doc });
	assert.equal(routes.length, 1);
});

test("ERPNext clearing the party while initializing a receipt restores only its originating customer", async () => {
	const { ui, context, forms } = fixture();
	vm.runInContext(read(path.join(__dirname, "public/js/payment_entry.js")), context);
	let receipt;
	context.frappe.new_doc = (doctype, opts, init) => {
		receipt = { doctype, __islocal: 1, ...opts };
		init?.(receipt);
	};
	ui.recordAdvance("MX", "C-A");
	receipt.party = null;
	const frm = {
		doc: receipt,
		set_value: async (key, value) => {
			receipt[key] = value;
		},
	};
	await forms["Payment Entry"].party_type?.(frm);
	assert.equal(receipt.party, "C-A");
	receipt.party = null;
	await forms["Payment Entry"].party_type?.(frm);
	assert.equal(receipt.party, null);
});

test("a statement snapshot retains its recorded precision for detail rows and totals", () => {
	const { ui } = fixture();
	const data = {
		precision: 3,
		receivables: [
			{
				doctype: "Sales Invoice",
				name: "SI-12",
				amount: 1.005,
				settled: 0,
				outstanding: 1.005,
			},
		],
	};
	const html = ui.ledgerTable("receivables", data, "USD");
	assert.match(html, /1\.005/);
	assert.match(html, /<tfoot>[\s\S]*1\.005/);
});

test("choosing cash terms keeps the same batch proposal through a partial advance", () => {
	const { ui } = fixture();
	const panel = Object.create(ui.ShipmentPanel.prototype);
	panel.review = {
		mode: null,
		can_choose_mode: true,
		delivery_note: "DN-1",
		sales_order: "SO-1",
	};
	panel.updateProposal = () => {};
	panel.change({ target: { dataset: { field: "mode" }, value: "Cash" } });
	assert.equal(panel.selectedMode(panel.review), "Cash");
	assert.equal(panel.selectedMode({ ...panel.review, delivery_note: "DN-2" }), null);
	assert.equal(
		panel.selectedMode({ ...panel.review, mode: "Credit", can_choose_mode: false }),
		"Credit"
	);
});

function listDesk(ui) {
	const elements = {};
	const desk = Object.create(ui.StatementDesk.prototype);
	Object.assign(desk, {
		start: 0,
		tab: "balances",
		filters: { company: "MX" },
		previousStarts: [],
		root: {
			querySelector: (selector) =>
				(elements[selector] ||= {
					innerHTML: "",
					setAttribute() {},
					removeAttribute() {},
				}),
		},
		loadList() {
			this.loaded = this.start;
		},
	});
	return {
		desk,
		results: () => elements[".cs-list-results"].innerHTML,
		nav: () => elements[".cs-pagination"].innerHTML,
	};
}

test("unverifiable balances stay on their page with a reason and no misleading figures or detail action", () => {
	const { ui } = fixture();
	const { desk, results, nav } = listDesk(ui);
	desk.renderRows({
		rows: [
			{
				customer: "C-A",
				currency: "MXN",
				outstanding: 50,
				overdue: 0,
				unbilled: 0,
				advance: 0,
			},
			{
				customer: "C-B",
				customer_name: "Secret & Co.",
				currency: "USD",
				unavailable: true,
				outstanding: 999,
				overdue: 0,
				advance: 0,
				unbilled: 0,
			},
		],
		has_more: true,
		next_start: 31,
	});
	const second = results().split('data-index="1"')[1];
	assert.match(second, /Secret &amp; Co\./);
	assert.match(second, /Balance unavailable/);
	assert.equal((second.match(/>—</g) || []).length, 4);
	assert.doesNotMatch(second, /999|href="\/desk\/customer-statements\//);
	assert.match(results(), /href="\/desk\/customer-statements\/balance\/MX\/C-A\/MXN"/);
	assert.match(nav(), /data-action="next"/);
	assert.equal(desk.nextStart, 31);
});

test("live balances show the verified amount still due first and keep currencies, zero and unknown distinct", async () => {
	const { ui, context } = fixture();
	const { desk, results } = listDesk(ui);
	const figures = { customer: "C-A", outstanding: 121, overdue: 77, advance: 36, unbilled: 3 };
	const rows = [
		{ ...figures, currency: "MXN", actual_due: 143.625, precision: 3 },
		{ ...figures, currency: "USD", actual_due: 0 },
		{ ...figures, currency: "CAD" },
		{ ...figures, currency: "EUR", actual_due: null },
		{ ...figures, currency: "BRL", actual_due: 999, unavailable: true },
	];
	desk.renderRows({ rows, has_more: false });
	const list = results();
	const headers = [...list.matchAll(/<th [^>]*scope="col"[^>]*>([\s\S]*?)<\/th>/g)].map(
		(match) =>
			match[1].replace(/<span aria-hidden="true">.*?<\/span>/g, "").replace(/<[^>]+>/g, "")
	);
	assert.deepEqual(headers.slice(0, 4), [
		"Customer",
		"Currency",
		"Amount Still Due",
		"Outstanding Receivables",
	]);
	const listRows = [...list.matchAll(/<tr data-index="\d+">([\s\S]*?)<\/tr>/g)].map(
		(match) => match[1]
	);
	const value = (markup) =>
		markup.match(/data-label="Amount Still Due">([\s\S]*?)<\/td>/)?.[1] || "";
	assert.match(value(listRows[0]), />143\.625</);
	assert.match(value(listRows[1]), />0\.00</);
	for (const row of listRows.slice(2)) {
		assert.match(value(row), /Not verified/);
		assert.doesNotMatch(value(row), /999|0\.00/);
	}
	assert.match(listRows[0], /balance\/MX\/C-A\/MXN/);
	assert.match(listRows[1], /balance\/MX\/C-A\/USD/);
	desk.detailSequence = 0;
	desk.renderLedger = () => {};
	for (const row of rows.slice(0, 4)) {
		desk.scope = { company: "MX", customer: row.customer, currency: row.currency };
		context.frappe.call = async () => ({ message: { totals: row, precision: row.precision } });
		await ui.StatementDesk.prototype.loadBalance.call(desk);
		const summary = desk.root.querySelector(".cs-totals").innerHTML;
		assert.equal(summary.match(/<dt>([^<]+)<\/dt>/)?.[1], "Amount Still Due");
		const first = summary.match(/<dd>([\s\S]*?)<\/dd>/)?.[1] || "";
		const text = (html) => html.replace(/<[^>]+>/g, "").trim();
		assert.equal(text(first), text(value(listRows[rows.indexOf(row)])));
	}
	const archived = ui.statementTable([{ ...figures, status: "Issued", currency: "MXN" }]);
	assert.doesNotMatch(archived, /Amount Still Due|143\.625/);
});

test("an empty unfiltered statement list opens this company's live balances without creating a statement", () => {
	const { ui, routes, calls } = fixture();
	const { desk, results } = listDesk(ui);
	desk.tab = "statements";
	desk.filters = { company: "Norte & Cía.", period: "all", customer: "Previous customer" };
	const empty = { items: [], total: 0, permissions: { read: true, create: false } };
	desk.renderRows(empty);
	assert.match(results(), /No saved statements to show for Norte &amp; Cía\./);
	assert.match(results(), />View Customer Balances<\/button>/);
	desk.dispatch({ target: { closest: () => ({ dataset: { action: "view-balances" } }) } });
	assert.deepEqual(routes[0].flat(), ["customer-statements", "balances", "Norte & Cía."]);
	assert.deepEqual(calls, []);
	for (const filter of [{ query: "ST-002" }, { status: "Issued" }, { period: "month" }]) {
		desk.filters = { company: "Norte & Cía.", period: "all", ...filter };
		desk.renderRows(empty);
		assert.match(results(), /No statements match these filters/);
		assert.doesNotMatch(results(), /View Customer Balances/);
	}
	desk.filters = { company: "Norte & Cía.", period: "all" };
	desk.renderRows({ ...empty, permissions: { read: false } });
	assert.doesNotMatch(results(), /View Customer Balances/);
	desk.tab = "balances";
	desk.renderRows({ rows: [], has_more: false });
	assert.match(results(), /No balances match these filters/);
	assert.doesNotMatch(results(), /View Customer Balances/);
});

test("balance pagination remembers the server cursors when one page contains only unverifiable customers", () => {
	const { ui } = fixture();
	const { desk } = listDesk(ui);
	const click = (action) =>
		desk.dispatch({ target: { closest: () => ({ dataset: { action } }) } });
	const unavailable = { customer: "C-B", currency: "MXN", unavailable: true };
	desk.renderRows({ rows: [unavailable], has_more: true, next_start: 31 });
	click("next");
	assert.equal(desk.loaded, 31);
	desk.renderRows({ rows: [unavailable], has_more: true, next_start: 90 });
	click("next");
	assert.equal(desk.loaded, 90);
	desk.renderRows({ rows: [unavailable], has_more: false, next_start: 91 });
	click("previous");
	assert.equal(desk.loaded, 31);
	click("previous");
	assert.equal(desk.loaded, 0);
});

test("default company entry replaces an empty archive with live balances while an explicit archive stays put", async () => {
	const { ui, context } = fixture();
	const { desk, results } = listDesk(ui);
	delete desk.loadList;
	const visits = [];
	let route = ["customer-statements"];
	context.frappe.get_route = () => route;
	context.frappe.route_flags = {};
	context.frappe.set_route = (...parts) => {
		visits.push([parts.flat(), !!context.frappe.route_flags.replace_route]);
	};
	let balanceReads = 0;
	context.frappe.call = async ({ method }) => {
		if (method.endsWith("get_customer_balances")) {
			balanceReads++;
			return {
				message: {
					rows: [{ customer: "C-77", currency: "MXN", actual_due: 58 }],
					has_more: false,
				},
			};
		}
		return { message: { items: [], total: 0, permissions: { read: true } } };
	};
	Object.assign(desk, {
		listSequence: 0,
		docSequence: 0,
		detailSequence: 0,
		listStatus() {},
		setHeading() {},
		renderFilters() {},
	});
	const visit = async (parts) => {
		route = parts;
		desk.show();
		await new Promise((resolve) => setImmediate(resolve));
	};
	await visit(["customer-statements"]);
	assert.deepEqual(visits, [[["customer-statements", "balances", "MX"], true]]);
	assert.equal(balanceReads, 1);
	await visit(["customer-statements", "balances", "MX"]);
	assert.equal(balanceReads, 1);
	assert.match(results(), /C-77/);
	desk.dispatch({
		target: { closest: () => ({ dataset: { action: "list-tab", key: "statements" } }) },
	});
	assert.deepEqual(visits.at(-1), [["customer-statements", "statements", "MX"], false]);
	await visit(["customer-statements", "statements", "MX"]);
	await visit(["customer-statements", "statements", "MX"]);
	assert.equal(visits.length, 2);
	assert.match(results(), /View Customer Balances/);
	await visit(["customer-statements", "company", "MX Norte"]);
	assert.deepEqual(visits.at(-1), [["customer-statements", "balances", "MX Norte"], true]);
});

test("company discovery only redirects on a successful unrestricted zero count for the current request", async () => {
	const { ui, context, routes } = fixture();
	const { desk } = listDesk(ui);
	delete desk.loadList;
	Object.assign(desk, { listSequence: 0, tab: "statements", listStatus() {}, renderRows() {} });
	context.frappe.route_flags = {};
	const empty = { items: [], total: 0, permissions: { read: true } };
	for (const [filters, result] of [
		[{}, { ...empty, items: [{ name: "CST-1" }], total: 1 }],
		[{ query: "CST-1" }, empty],
		[{ status: "Issued" }, empty],
		[{ period: "custom" }, empty],
		[{}, { ...empty, permissions: { read: false } }],
		[{}, {}],
		[{}, null],
	]) {
		desk.filters = { company: "MX", period: "all", ...filters };
		context.frappe.call = async () => {
			if (!result) throw Error("denied");
			return { message: result };
		};
		await desk.loadList(true);
	}
	desk.filters = { company: "MX", period: "all" };
	context.frappe.call = async ({ method }) => {
		if (method.endsWith("get_customer_balances")) throw Error("Ledger inaccessible");
		return { message: empty };
	};
	await desk.loadList(true);
	let old;
	context.frappe.call = () => new Promise((resolve) => (old = resolve));
	const first = desk.loadList(true);
	context.frappe.call = async () => ({ message: empty });
	await desk.loadList();
	old({ message: empty });
	await first;
	assert.deepEqual(routes, []);
});

test("landing reuses only balances fetched for the current sort and activity filter", async () => {
	const { ui, context } = fixture();
	const { desk, results } = listDesk(ui);
	delete desk.loadList;
	Object.assign(desk, {
		tab: "statements",
		listSequence: 0,
		listStatus() {},
		listSorts: { balances: { sort_by: "outstanding", sort_order: "asc" } },
	});
	desk.filters.only_with_activity = 1;
	context.frappe.route_flags = {};
	const balanceArgs = [];
	context.frappe.call = async ({ method, args }) => {
		if (method.endsWith("list_statements"))
			return { message: { items: [], total: 0, permissions: { read: true } } };
		balanceArgs.push(clone(args));
		return {
			message: {
				rows: [{ customer: "C-" + balanceArgs.length, currency: "MXN" }],
				totals: [{ currency: "MXN", actual_due: balanceArgs.length * 200 }],
			},
		};
	};
	await desk.loadList(true);
	assert.equal(balanceArgs[0].only_with_activity, 1);
	assert.equal(balanceArgs[0].sort_by, "outstanding");
	assert.equal(balanceArgs[0].sort_order, "asc");
	desk.tab = "balances";
	desk.listSorts.balances.sort_order = "desc";
	await desk.loadList();
	assert.equal(balanceArgs.length, 2);
	assert.equal(balanceArgs[1].sort_order, "desc");
	assert.match(results().split("<tfoot>")[1], /400\.00/);
	desk.tab = "statements";
	await desk.loadList(true);
	desk.tab = "balances";
	desk.filters.only_with_activity = 0;
	await desk.loadList();
	assert.equal(balanceArgs.length, 4);
	assert.equal(balanceArgs[3].only_with_activity, 0);
	assert.match(results().split("<tfoot>")[1], /800\.00/);
});

test("advance details identify every applied shipment and preserve old customer previews", () => {
	const { ui } = fixture();
	const data = {
		advances: [
			{
				doctype: "Payment Entry",
				name: "PE-1",
				amount: 500,
				allocated: 120,
				available: 380,
				applications: [
					{ delivery_note: "DN-1", sales_order: "SO-A", amount: 45, date: "2026-12-01" },
					{ delivery_note: "DN-2", sales_order: "SO-B", amount: 75, date: "2026-12-02" },
				],
			},
		],
	};
	const html = ui.ledgerTable("advances", data, "MXN");
	assert.match(html, /Applied Shipments/);
	assert.match(html, /href="\/desk\/delivery-note\/DN-1"/);
	assert.match(html, /href="\/desk\/delivery-note\/DN-2"/);
	assert.match(html, /href="\/desk\/sales-order\/SO-B"/);
	assert.match(html, /45\.00/);
	assert.match(html, /75\.00/);
	assert.match(html, /2026-12-02/);
	assert.doesNotMatch(ui.ledgerTable("advances", data, "MXN", false), /DN-1|DN-2/);
	assert.doesNotThrow(() =>
		ui.ledgerTable("advances", { advances: [{ name: "PE-OLD", amount: 10 }] }, "MXN")
	);
});

test("only affected advances show their recorded refunds or cancellations in staff and customer views", () => {
	const { ui } = fixture();
	const advances = [
		{ name: "PE-OLD", amount: 100, allocated: 20, available: 80 },
		{
			name: "PE-PART",
			amount: 100,
			allocated: 25.125,
			available: 40,
			refunded: 34.875,
			status: "Partially Refunded",
		},
		{
			name: "PE-FULL",
			amount: 70,
			allocated: 0,
			available: 0,
			refunded: 70,
			status: "Refunded",
		},
		{
			name: "PE-VOID",
			amount: 80,
			allocated: 12.375,
			available: 0,
			cancelled_amount: 80,
			status: "Cancelled",
		},
		{
			name: "PE-NEW",
			amount: 20,
			allocated: 0,
			available: 20,
			refunded: 0,
			cancelled_amount: 0,
		},
	];
	for (const withLinks of [true, false]) {
		const html = ui.ledgerTable("advances", { precision: 3, advances }, "MXN", withLinks);
		const rows = [...html.matchAll(/<tr data-index="\d+">([\s\S]*?)<\/tr>/g)].map(
			(match) => match[1]
		);
		for (const index of [0, 4]) assert.doesNotMatch(rows[index], /Refunded|Cancelled/);
		assert.match(rows[1], /Partially Refunded/);
		assert.match(rows[1], /Refunded Amount[\s\S]*34\.875/);
		assert.match(rows[1], /data-label="Allocated"[\s\S]*?>25\.125</);
		assert.match(rows[2], />Refunded</);
		assert.match(rows[2], /Refunded Amount[\s\S]*70\.000/);
		assert.match(rows[3], />Cancelled</);
		assert.match(rows[3], /Cancelled Amount[\s\S]*80\.000/);
		assert.match(rows[3], /data-label="Allocated"[\s\S]*?>12\.375</);
		assert.doesNotMatch(rows[3], /Refunded Amount/);
		assert.equal(rows[1].includes("/desk/payment-entry/PE-PART"), withLinks);
	}
});

test("non-cash shipment activity links both documents without adding the movements to a cash total", () => {
	const { ui } = fixture();
	const rows = [
		{
			doctype: "Delivery Note",
			name: "DN-1",
			date: "2026-12-07",
			description: "Shipment",
			amount: 50,
			is_cash_movement: false,
		},
		{
			doctype: "Payment Entry",
			name: "PE-8",
			date: "2026-12-07",
			description: "Advance Applied",
			amount: 20,
			is_cash_movement: false,
			reference_doctype: "Delivery Note",
			reference_name: "DN-2",
		},
		{
			doctype: "Payment Entry",
			name: "PE-9",
			date: "2026-11-26",
			description: "Receipt",
			amount: 200,
		},
	];
	const html = ui.ledgerTable("transactions", { transactions: rows }, "MXN");
	assert.match(html, /href="\/desk\/payment-entry\/PE-8"/);
	assert.match(html, /href="\/desk\/delivery-note\/DN-2"/);
	assert.equal((html.match(/Non-cash movement/g) || []).length, 2);
	assert.match(html, /200\.00/);
	assert.doesNotMatch(html, /<tfoot>/);
});

test("the shipment review displays independently verified receivables, overdue balance and advances per currency", () => {
	const { ui } = fixture();
	const panel = Object.create(ui.ShipmentPanel.prototype);
	Object.assign(panel, {
		scope: { source: "Delivery Note" },
		drafts: [],
		delivery: "DN-1",
		order: "SO-1",
		root: { innerHTML: "" },
		updateProposal() {},
		review: {
			delivery_note: "DN-1",
			sales_order: "SO-1",
			currency: "MXN",
			mode: "Cash",
			released: true,
			shipment_amount: 100,
			required_before_delivery: 100,
			received_amount: 100,
			customer_balances: [
				{ currency: "MXN", outstanding: 900, overdue: 25, advance: 80 },
				{ currency: "USD", outstanding: 50, overdue: 0, advance: null },
			],
			overdue: [{ currency: "MXN", amount: 25 }],
		},
	});
	panel.render();
	const html = panel.root.innerHTML;
	assert.match(html, /Customer Balances/);
	assert.match(html, /Outstanding Receivables/);
	assert.match(html, /Available Advances/);
	assert.match(html, /USD/);
	assert.match(html, /900\.00/);
	assert.match(html, /80\.00/);
	assert.match(html, /50\.00/);
	assert.equal((html.match(/25\.00/g) || []).length, 1);
	assert.doesNotMatch(html, /950\.00/);
	panel.review.customer_balances = undefined;
	panel.render();
	assert.match(panel.root.innerHTML, /25\.00 MXN/);
});

test("filtered totals use the server's complete per-currency figures on both list pages", () => {
	const { ui } = fixture();
	const { desk, results } = listDesk(ui);
	const customer = {
		customer: "QA",
		currency: "MXN",
		actual_due: 1,
		outstanding: 1,
		unbilled: null,
	};
	const totals = [
		{
			currency: "MXN",
			precision: 3,
			actual_due: 123.456,
			outstanding: 38,
			overdue: 0,
			unbilled: null,
			advance: 16,
		},
		{
			currency: "USD",
			precision: 2,
			actual_due: null,
			outstanding: null,
			overdue: 0,
			unbilled: 48,
			advance: 0,
		},
	];
	const footer = () => {
		const html = results().match(/<tfoot>([\s\S]*?)<\/tfoot>/)?.[1] || "";
		return [...html.matchAll(/<tr\b[^>]*>([\s\S]*?)<\/tr>/g)].map((match) => match[1]);
	};
	const unverifiedRow = () => {
		const body = results().match(/<tbody>([\s\S]*?)<\/tbody>/)[1];
		assert.match(
			body,
			/data-label="Delivered, Unbilled">[^<]*<span[^>]*><span[^>]*>Not verified/
		);
	};
	for (const start of [0, 25]) {
		desk.start = start;
		desk.renderRows({ rows: [customer], totals, has_more: true, next_start: start + 25 });
		unverifiedRow();
		assert.equal(footer().length, 2);
		assert.match(footer()[0], /<th [^>]*scope="row"[^>]*>[\s\S]*?Balance total[\s\S]*?MXN/);
		assert.match(footer()[0], /123\.456/);
		assert.match(footer()[0], /38\.000/);
		assert.match(footer()[0], /0\.000/);
		assert.match(footer()[0], /Not verified/);
		assert.match(footer()[1], /USD/);
		assert.match(footer()[1], /Not verified/);
		assert.match(footer()[1], /48\.00/);
	}
	desk.tab = "statements";
	desk.renderRows({
		items: [{ ...customer, name: "ST-1", status: "Issued" }],
		total: 42,
		totals,
	});
	assert.match(footer()[0], /Statement amount total/);
	unverifiedRow();
	assert.doesNotMatch(footer()[0], /123\.456|Amount Still Due/);
	assert.match(footer()[0], /38\.000/);
	assert.match(footer()[1], /USD/);
	desk.renderRows({ items: [customer], total: 1 });
	assert.equal(footer().length, 0);
});

test("sorting uses the server for the entire filtered list, resets the cursor and keeps each tab's sort", async () => {
	const { ui, context } = fixture();
	const { desk, results } = listDesk(ui);
	delete desk.loadList;
	Object.assign(desk, {
		listSequence: 0,
		listStatus() {},
		filters: {
			company: "MX",
			customer: "QA",
			only_with_activity: 1,
			status: "Issued",
			query: "ST",
			period: "all",
		},
	});
	const requests = [];
	context.frappe.call = (req) => new Promise((resolve) => requests.push({ ...req, resolve }));
	const reply = (i, marker) =>
		requests[i].resolve({
			message:
				desk.tab === "balances"
					? {
							rows: [{ customer: marker, currency: "MXN" }],
							has_more: true,
							next_start: 26,
					  }
					: {
							items: [
								{
									name: marker,
									customer: "QA",
									currency: "MXN",
									status: "Issued",
								},
							],
							total: 100,
					  },
		});
	const click = (action, key) =>
		desk.dispatch({ target: { closest: () => ({ dataset: { action, key } }) } });
	const scope = (i) => [
		requests[i].args.sort_by,
		requests[i].args.sort_order,
		requests[i].args.start,
	];
	const initial = desk.loadList();
	assert.deepEqual(scope(0), ["actual_due", "desc", 0]);
	reply(0, "Initial");
	await initial;
	assert.match(results(), /aria-sort="descending"[^>]*>[\s\S]*?data-key="actual_due"/);
	desk.start = 26;
	desk.previousStarts = [0];
	const first = click("sort-list", "customer_name");
	const second = click("sort-list", "customer_name");
	assert.deepEqual(scope(1), ["customer_name", "asc", 0]);
	assert.deepEqual(scope(2), ["customer_name", "desc", 0]);
	assert.equal(requests[2].args.only_with_activity, 1);
	assert.equal(requests[2].args.customer, "QA");
	assert.deepEqual(Array.from(desk.previousStarts), []);
	reply(2, "Newest");
	await second;
	reply(1, "Late");
	await first;
	assert.match(results(), /Newest/);
	assert.doesNotMatch(results(), /Late/);
	const next = click("next");
	assert.deepEqual(scope(3), ["customer_name", "desc", 26]);
	reply(3, "Next");
	await next;
	const amount = click("sort-list", "outstanding");
	assert.deepEqual(scope(4), ["outstanding", "desc", 0]);
	reply(4, "Amount");
	await amount;
	desk.tab = "statements";
	const archive = desk.loadList();
	assert.deepEqual(scope(5), ["modified", "desc", 0]);
	reply(5, "Archive");
	await archive;
	const date = click("sort-list", "to_date");
	assert.deepEqual(scope(6), ["to_date", "desc", 0]);
	assert.equal(requests[6].args.status, "Issued");
	assert.equal(requests[6].args.query, "ST");
	reply(6, "Date");
	await date;
	const name = click("sort-list", "customer");
	assert.deepEqual(scope(7), ["customer", "asc", 0]);
	reply(7, "Name");
	await name;
	desk.tab = "balances";
	const again = desk.loadList();
	assert.deepEqual(scope(8), ["outstanding", "desc", 0]);
	reply(8, "Back");
	await again;
});

test("ledger sorts for dates and numerical amounts preserve original rows, document links and sensible totals", () => {
	const { ui } = fixture();
	const orders = [
		{ name: "SO-M", date: "2025-12-01", amount: "110.5" },
		{ name: "SO-N", date: null, amount: null },
		{ name: "SO-A", date: "2026-02-02", amount: "8.25" },
	];
	const data = { orders };
	const names = (html) =>
		[...html.matchAll(/href="\/desk\/sales-order\/([^"]+)"/g)].map((m) => m[1]);
	const render = (by, order) =>
		ui.ledgerTable("orders", data, "MXN", true, { sort_by: by, sort_order: order });
	assert.deepEqual(names(render("amount", "asc")), ["SO-A", "SO-M", "SO-N"]);
	assert.deepEqual(names(render("amount", "desc")), ["SO-M", "SO-A", "SO-N"]);
	assert.deepEqual(names(render("date", "desc")), ["SO-A", "SO-M", "SO-N"]);
	assert.deepEqual(
		data.orders.map((x) => x.name),
		["SO-M", "SO-N", "SO-A"]
	);
	assert.match(
		render("amount", "asc").split("<tfoot>")[1],
		/Order amount total[\s\S]*?Not verified/
	);
	const known = ui.ledgerTable("orders", { orders: [orders[0], orders[2]] }, "MXN");
	assert.match(known.split("<tfoot>")[1], /118\.75/);
	assert.doesNotMatch(
		ui.ledgerTable(
			"transactions",
			{ transactions: [{ name: "MOV", date: "2024-01-01", amount: 100 }] },
			"MXN"
		),
		/<tfoot>/
	);
	assert.doesNotMatch(
		ui.ledgerTable("orders", data, "MXN", false),
		/data-action="sort-|data-sort-select|href=/
	);
	for (const [tab, fields] of Object.entries({
		receivables: ["due_date", "outstanding"],
		deliveries: ["date", "amount"],
		advances: ["date", "available"],
		transactions: ["date", "amount"],
	})) {
		const html = ui.ledgerTable(tab, { [tab]: [{}] }, "MXN");
		for (const key of fields)
			assert.match(html, new RegExp('data-action="sort-ledger" data-key="' + key + '"'));
	}
});

test("reversing the mobile sort before the requested column arrives uses the selected column", () => {
	const { ui } = fixture();
	const { desk } = listDesk(ui);
	const button = {
		dataset: { action: "sort-list", key: "actual_due" },
		classList: { contains: (name) => name === "cs-sort-direction" },
	};
	desk.sortTable("sort-list", { dataset: {}, value: "customer_name" });
	desk.sortTable("sort-list", button);
	assert.deepEqual(clone(desk.listSort()), { sort_by: "customer_name", sort_order: "desc" });
});
