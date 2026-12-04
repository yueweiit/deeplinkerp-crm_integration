const assert = require("node:assert/strict");
const test = require("node:test");
const fs = require("node:fs");
const vm = require("node:vm");

function fixture(admin = false) {
	const calls = [];
	const context = {
		document: {},
		$: () => ({ ready() {}, on() {} }),
		__: (value) => value,
		frappe: {
			ui: { form: { on() {} } },
			user: { has_role: () => admin },
			utils: { escape_html: (value) => String(value).replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;") },
			call: async (args) => { calls.push(args); return { message: context.result }; },
		},
		result: { status: "Pending", crmNotified: false, requestId: "REQ-1", reason: "Wrong SKU" },
	};
	vm.createContext(context);
	vm.runInContext(fs.readFileSync(`${__dirname}/public/js/sales_order.js`, "utf8"), context);
	const frm = {
		doc: { name: "SO-1", custom_process_status: "MES Rejected" },
		intros: [], buttons: [],
		set_intro(...args) { this.intros.push(args); },
		add_custom_button(label, callback) { this.buttons.push({ label, callback }); },
		reload_doc() { this.reloaded = true; },
	};
	return { context, frm, calls };
}

test("MES rejection shows cancellation separately from CRM acknowledgement and escapes content", async () => {
	const { context, frm } = fixture();
	context.result.reason = "<img onerror=alert(1)>";
	context.result.error = "<script>unsafe</script>";
	await context.render_mes_rejection(frm);
	assert.match(frm.intros[0][0], /awaiting CRM notification/);
	assert.ok(!frm.intros[0][0].includes("<img"));
	assert.ok(!frm.intros[0][0].includes("<script"));
	assert.equal(frm.buttons.length, 0);
});

test("administrator retry uses the original request ID and refreshes persisted status", async () => {
	const { context, frm, calls } = fixture(true);
	await context.render_mes_rejection(frm);
	await frm.buttons[0].callback();
	assert.match(calls[1].method, /retry_notification$/);
	assert.equal(calls[1].args.request_id, "REQ-1");
	assert.equal(frm.reloaded, true);
});

test("successful notification has no retry action", async () => {
	const { context, frm } = fixture(true);
	context.result.status = "Notified";
	context.result.crmNotified = true;
	await context.render_mes_rejection(frm);
	assert.match(frm.intros[0][0], /waiting for revision and reapproval/);
	assert.equal(frm.buttons.length, 0);
});

test("late responses cannot replace the next order's intro", async () => {
	const { context, frm } = fixture();
	let resolve;
	context.frappe.call = () => new Promise((done) => { resolve = done; });
	const pending = context.render_mes_rejection(frm);
	frm.doc.name = "SO-2";
	resolve({ message: context.result });
	await pending;
	assert.equal(frm.intros.length, 0);
});

test("late errors are ignored after the order leaves the rejected state", async () => {
	const { context, frm } = fixture();
	let reject;
	context.frappe.call = () => new Promise((_, fail) => { reject = fail; });
	const pending = context.render_mes_rejection(frm);
	frm.doc.custom_process_status = "Pending Deposit Confirmation";
	reject(new Error("offline"));
	await pending;
	assert.equal(frm.intros.length, 0);
});
