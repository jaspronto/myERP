frappe.query_reports["Contract Manufacturer Cost by Order"] = {
	filters: [
		{ fieldname: "supplier", label: __("Supplier / CM"), fieldtype: "Link", options: "Supplier" },
		{ fieldname: "customer", label: __("Customer"), fieldtype: "Link", options: "Customer" },
		{ fieldname: "from_date", label: __("Order Date From"), fieldtype: "Date" },
		{ fieldname: "to_date", label: __("Order Date To"), fieldtype: "Date" },
	],
};
