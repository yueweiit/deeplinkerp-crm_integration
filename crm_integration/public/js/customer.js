/* global crm_integration */
frappe.ui.form.on("Customer", {
	refresh(frm) {
		if (!frm.doc.name || frm.doc.__islocal) return;
		const statements = crm_integration.customer_statements;
		statements.addBalanceButton(frm);
		if (frappe.model.can_create("Payment Entry")) {
			frm.add_custom_button(__("Record Advance"), () =>
				statements.recordAdvance(statements.defaultCompany(), frm.doc.name)
			);
		}
	},
});
