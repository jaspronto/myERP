frappe.ui.form.on("Order Cost Sheet", {
	refresh(frm) {
		frm.disable_save();
		frm.add_custom_button(__("Rebuild from Ledger"), () => {
			frappe.call({
				method: "pronto_costing.pronto_costing.doctype.order_cost_sheet.order_cost_sheet.refresh",
				args: { sales_order: frm.doc.sales_order },
				freeze: true,
				callback: () => frm.reload_doc(),
			});
		});
		frm.add_custom_button(__("Sales Order"), () => frappe.set_route("Form", "Sales Order", frm.doc.sales_order));
	},
});
