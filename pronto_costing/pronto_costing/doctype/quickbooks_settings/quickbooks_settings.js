frappe.ui.form.on("QuickBooks Settings", {
	refresh(frm) {
		frm.add_custom_button(__("Connect to QuickBooks"), () => {
			frappe.call("pronto_costing.quickbooks.oauth.get_authorization_url").then((r) => {
				if (r.message) window.location.href = r.message;
			});
		});
		if (!frm.doc.realm_id) return;
		frm.add_custom_button(__("Fetch and Map Accounts"), () => {
			frappe.call({ method: "pronto_costing.quickbooks.oauth.fetch_and_map_accounts", freeze: true }).then((r) => {
				const m = r.message || {};
				frappe.msgprint(__("{0} accounts mapped. {1} ERPNext accounts still unmapped.", [m.mapped_now, (m.still_unmapped || []).length]));
				frm.reload_doc();
			});
		});
		frm.add_custom_button(__("Sync Now"), () => {
			frappe.call({ method: "pronto_costing.pronto_costing.doctype.quickbooks_settings.quickbooks_settings.sync_now", freeze: true })
				.then((r) => frappe.msgprint("<pre>" + JSON.stringify(r.message, null, 1) + "</pre>"));
		});
	},
});
