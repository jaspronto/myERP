frappe.query_reports["Order Profitability"] = {
	filters: [
		{ fieldname: "company", label: __("Company"), fieldtype: "Link", options: "Company", default: frappe.defaults.get_user_default("Company") },
		{ fieldname: "customer", label: __("Customer"), fieldtype: "Link", options: "Customer" },
		{ fieldname: "from_date", label: __("Order Date From"), fieldtype: "Date" },
		{ fieldname: "to_date", label: __("Order Date To"), fieldtype: "Date" },
		{ fieldname: "group_by_customer", label: __("Group by Customer"), fieldtype: "Check" },
	],
};
