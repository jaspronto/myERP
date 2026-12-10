import frappe
from frappe import _

CATS = {
	"Turnkey CM purchase": "turnkey",
	"Pronto-supplied components": "components",
	"CM service charge": "service",
	"Freight, duty and landed cost": "landed",
	"Other purchased goods": "other",
}


def execute(filters=None):
	f = frappe._dict(filters or {})
	cond, vals = ["l.is_cost = 1", "ifnull(l.party, '') != ''"], {}
	if f.supplier:
		cond.append("l.party = %(supplier)s"); vals["supplier"] = f.supplier
	if f.customer:
		cond.append("s.customer = %(customer)s"); vals["customer"] = f.customer
	if f.from_date:
		cond.append("s.transaction_date >= %(from_date)s"); vals["from_date"] = f.from_date
	if f.to_date:
		cond.append("s.transaction_date <= %(to_date)s"); vals["to_date"] = f.to_date
	raw = frappe.db.sql(
		f"""select l.party supplier, s.name sales_order, s.customer, l.category, sum(l.amount) amount
		from `tabOrder Cost Line` l join `tabOrder Cost Sheet` s on s.name = l.parent
		where {" and ".join(cond)} group by l.party, s.name, l.category order by l.party, s.name""", vals, as_dict=True)
	out = {}
	for r in raw:
		row = out.setdefault((r.supplier, r.sales_order), frappe._dict(supplier=r.supplier, sales_order=r.sales_order,
			customer=r.customer, total=0.0, **{v: 0.0 for v in CATS.values()}))
		row[CATS.get(r.category, "other")] += r.amount
		row.total += r.amount

	def money(field, label):
		return {"fieldname": field, "label": _(label), "fieldtype": "Currency", "width": 140}

	columns = [
		{"fieldname": "supplier", "label": _("Supplier / CM"), "fieldtype": "Link", "options": "Supplier", "width": 180},
		{"fieldname": "sales_order", "label": _("Sales Order"), "fieldtype": "Link", "options": "Sales Order", "width": 150},
		{"fieldname": "customer", "label": _("Customer"), "fieldtype": "Link", "options": "Customer", "width": 160},
		money("turnkey", "Turnkey Purchases"), money("components", "Pronto-supplied Components"),
		money("service", "CM Service Charges"), money("landed", "Freight / Duty"), money("other", "Other Goods"),
		money("total", "Total Cost in Delivered Units"),
	]
	return columns, list(out.values())
