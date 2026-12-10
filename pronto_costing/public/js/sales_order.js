frappe.ui.form.on("Sales Order", {
	refresh(frm) {
		if (frm.doc.docstatus !== 1) return;
		frm.add_custom_button(__("Order Cost Sheet"), () => {
			frappe.call({
				method: "pronto_costing.pronto_costing.doctype.order_cost_sheet.order_cost_sheet.refresh",
				args: { sales_order: frm.doc.name },
				freeze: true,
				callback: (r) => r.message && frappe.set_route("Form", "Order Cost Sheet", r.message),
			});
		}, __("View"));
	},
});
