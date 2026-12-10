frappe.query_reports["Order to Cash Trace"] = {
	filters: [
		{ fieldname: "sales_order", label: __("Sales Order"), fieldtype: "Link", options: "Sales Order" },
		{ fieldname: "customer", label: __("Customer"), fieldtype: "Link", options: "Customer" },
		{ fieldname: "from_date", label: __("Order Date From"), fieldtype: "Date" },
		{ fieldname: "to_date", label: __("Order Date To"), fieldtype: "Date" },
		{ fieldname: "cost_lines_only", label: __("Cost Lines Only"), fieldtype: "Check" },
	],
};
