import frappe
from frappe import _


def execute(filters=None):
	f = frappe._dict(filters or {})
	if not (f.sales_order or f.customer):
		frappe.msgprint(_("Choose a Sales Order or a Customer."))
		return [], []
	cond, vals = ["1 = 1"], {}
	if f.sales_order:
		cond.append("s.name = %(sales_order)s"); vals["sales_order"] = f.sales_order
	if f.customer:
		cond.append("s.customer = %(customer)s"); vals["customer"] = f.customer
	if f.from_date:
		cond.append("s.transaction_date >= %(from_date)s"); vals["from_date"] = f.from_date
	if f.to_date:
		cond.append("s.transaction_date <= %(to_date)s"); vals["to_date"] = f.to_date
	if f.cost_lines_only:
		cond.append("l.is_cost = 1")
	rows = frappe.db.sql(
		f"""select s.name sales_order, s.customer, l.stage, l.category, l.posting_date, l.reference_doctype,
			l.reference_name, l.party, l.item_code, l.qty, l.amount,
			case when l.is_cost = 1 then l.amount else 0 end actual_cost, l.basis, l.remarks
		from `tabOrder Cost Line` l join `tabOrder Cost Sheet` s on s.name = l.parent
		where {" and ".join(cond)} order by s.transaction_date, s.name, l.idx""", vals, as_dict=True)
	columns = [
		{"fieldname": "sales_order", "label": _("Sales Order"), "fieldtype": "Link", "options": "Sales Order", "width": 140},
		{"fieldname": "customer", "label": _("Customer"), "fieldtype": "Link", "options": "Customer", "width": 140},
		{"fieldname": "stage", "label": _("Stage"), "fieldtype": "Data", "width": 120},
		{"fieldname": "category", "label": _("Category"), "fieldtype": "Data", "width": 190},
		{"fieldname": "posting_date", "label": _("Date"), "fieldtype": "Date", "width": 95},
		{"fieldname": "reference_doctype", "label": _("Document Type"), "fieldtype": "Data", "width": 150},
		{"fieldname": "reference_name", "label": _("Document"), "fieldtype": "Dynamic Link", "options": "reference_doctype", "width": 160},
		{"fieldname": "party", "label": _("Supplier / Customer"), "fieldtype": "Data", "width": 150},
		{"fieldname": "item_code", "label": _("Item"), "fieldtype": "Link", "options": "Item", "width": 130},
		{"fieldname": "qty", "label": _("Qty"), "fieldtype": "Float", "width": 80},
		{"fieldname": "amount", "label": _("Amount"), "fieldtype": "Currency", "width": 120},
		{"fieldname": "actual_cost", "label": _("Counted as Cost"), "fieldtype": "Currency", "width": 120},
		{"fieldname": "basis", "label": _("Link Basis"), "fieldtype": "Data", "width": 130},
		{"fieldname": "remarks", "label": _("Remarks"), "fieldtype": "Data", "width": 280},
	]
	return columns, rows
