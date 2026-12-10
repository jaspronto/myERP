import frappe
from frappe import _
from frappe.utils import flt

MONEY = ["revenue_ordered", "revenue_delivered", "total_actual_cost", "gross_margin", "revenue_invoiced",
	"amount_collected", "amount_outstanding", "committed_purchases", "projected_margin"]


def execute(filters=None):
	f = frappe._dict(filters or {})
	cond, vals = ["1 = 1"], {}
	if f.company:
		cond.append("company = %(company)s"); vals["company"] = f.company
	if f.customer:
		cond.append("customer = %(customer)s"); vals["customer"] = f.customer
	if f.from_date:
		cond.append("transaction_date >= %(from_date)s"); vals["from_date"] = f.from_date
	if f.to_date:
		cond.append("transaction_date <= %(to_date)s"); vals["to_date"] = f.to_date
	rows = frappe.db.sql(
		f"""select name sales_order, customer, customer_po, transaction_date, flow_status, {", ".join(MONEY)},
			gross_margin_pct, projected_margin_pct
		from `tabOrder Cost Sheet` where {" and ".join(cond)} order by transaction_date desc, name desc""",
		vals, as_dict=True)

	if f.group_by_customer:
		grouped = {}
		for r in rows:
			g = grouped.setdefault(r.customer, frappe._dict(customer=r.customer, orders=0, **{m: 0.0 for m in MONEY}))
			g.orders += 1
			for m in MONEY:
				g[m] += flt(r[m])
		rows = sorted(grouped.values(), key=lambda g: -g.gross_margin)
		for g in rows:
			g.gross_margin_pct = flt(g.gross_margin / g.revenue_delivered * 100, 2) if g.revenue_delivered else 0
			g.projected_margin_pct = flt(g.projected_margin / g.revenue_ordered * 100, 2) if g.revenue_ordered else 0

	def money(field, label):
		return {"fieldname": field, "label": _(label), "fieldtype": "Currency", "width": 130}

	columns = [{"fieldname": "customer", "label": _("Customer"), "fieldtype": "Link", "options": "Customer", "width": 180}]
	if f.group_by_customer:
		columns.append({"fieldname": "orders", "label": _("Orders"), "fieldtype": "Int", "width": 70})
	else:
		columns = [
			{"fieldname": "sales_order", "label": _("Order Cost Sheet"), "fieldtype": "Link", "options": "Order Cost Sheet", "width": 150},
			*columns,
			{"fieldname": "customer_po", "label": _("Customer PO"), "fieldtype": "Data", "width": 110},
			{"fieldname": "transaction_date", "label": _("Order Date"), "fieldtype": "Date", "width": 100},
			{"fieldname": "flow_status", "label": _("Status"), "fieldtype": "Data", "width": 170},
		]
	columns += [
		money("revenue_ordered", "Ordered"), money("revenue_delivered", "Delivered"),
		money("total_actual_cost", "Actual Cost"), money("gross_margin", "Gross Margin"),
		{"fieldname": "gross_margin_pct", "label": _("GM %"), "fieldtype": "Percent", "width": 80},
		money("revenue_invoiced", "Invoiced"), money("amount_collected", "Collected"),
		money("amount_outstanding", "Receivable Open"), money("committed_purchases", "Open Purchase Commitments"),
		money("projected_margin", "Projected Margin"),
		{"fieldname": "projected_margin_pct", "label": _("Projected %"), "fieldtype": "Percent", "width": 90},
	]
	return columns, rows
