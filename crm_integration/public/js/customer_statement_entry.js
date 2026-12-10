/* global crm_integration */
frappe.provide("crm_integration.customer_statements");

(() => {
	const statements = crm_integration.customer_statements;
	const doctype = "Customer Account Statement";
	const receiptDefaults = new WeakMap();
	const defaultCompany = () => frappe.defaults.get_user_default("Company") || "";
	function openBalance(company, customer, currency, ...source) {
		if (!company || !currency) return openBalances(company, customer);
		return frappe.set_route(
			"customer-statements",
			"balance",
			company,
			customer,
			currency,
			...source
		);
	}
	function openBalances(company, customer) {
		const route = ["customer-statements", "balances"];
		if (company || customer) route.push(company || "~");
		if (customer) route.push(customer);
		return frappe.set_route(route);
	}
	function recordAdvance(company, customer) {
		if (!customer || !frappe.model.can_create("Payment Entry")) return;
		const values = { payment_type: "Receive", party_type: "Customer", party: customer };
		if (company) values.company = company;
		return frappe.new_doc("Payment Entry", values, (doc) => {
			if (doc.doctype === "Payment Entry") receiptDefaults.set(doc, { customer, company });
		});
	}
	function applyReceiptParty(frm) {
		// Native Payment Entry resets party when its party_type link initializes.
		const doc = frm.doc;
		const source = receiptDefaults.get(doc);
		if (!source) return;
		receiptDefaults.delete(doc);
		if (
			doc.__islocal &&
			doc.payment_type === "Receive" &&
			doc.party_type === "Customer" &&
			!doc.party &&
			(!source.company || source.company === doc.company)
		) {
			return frm.set_value("party", source.customer);
		}
	}
	function addBalanceButton(frm) {
		const doc = frm.doc;
		if (doc.__islocal || !frappe.model.can_read(doctype)) return;
		const customer = doc.doctype === "Customer" ? doc.name : doc.customer;
		if (!customer) return;
		frm.add_custom_button(__("Customer Balance"), () =>
			doc.doctype === "Customer"
				? openBalances(defaultCompany(), customer)
				: openBalance(doc.company, customer, doc.currency)
		);
	}
	function addShipmentButton(frm) {
		const doc = frm.doc;
		if (!frappe.model.can_read(doctype) || !doc.customer) return;
		if (doc.doctype === "Sales Order") {
			if (
				doc.docstatus !== 1 ||
				["Closed", "Completed", "On Hold", "Cancelled"].includes(doc.status)
			)
				return;
		} else if (
			doc.docstatus !== 0 ||
			!(doc.items || []).some((row) => row.against_sales_order && Number(row.qty) > 0)
		) {
			return;
		}
		frm.add_custom_button(__("Review Shipment"), () => reviewShipment(frm));
	}
	function reviewShipment(frm) {
		const doc = frm.doc;
		if (doc.__islocal || doc.__unsaved) {
			return frappe.msgprint(__("Save the document before reviewing this shipment."));
		}
		if (doc.doctype === "Sales Order") {
			return openBalance(doc.company, doc.customer, doc.currency, "Sales Order", doc.name);
		}
		const orders = [
			...new Set((doc.items || []).map((row) => row.against_sales_order).filter(Boolean)),
		];
		const open = (order) =>
			openBalance(doc.company, doc.customer, doc.currency, "Delivery Note", doc.name, order);
		if (orders.length === 1) return open(orders[0]);
		if (orders.length > 1) {
			return frappe.prompt(
				{
					fieldname: "order",
					fieldtype: "Select",
					label: __("Sales Order"),
					reqd: 1,
					options: ["", ...orders],
				},
				({ order }) => open(order),
				__("Review Shipment"),
				__("Review")
			);
		}
	}
	Object.assign(statements, {
		doctype,
		defaultCompany,
		openBalance,
		openBalances,
		recordAdvance,
		applyReceiptParty,
		addBalanceButton,
		addShipmentButton,
		reviewShipment,
	});
})();
