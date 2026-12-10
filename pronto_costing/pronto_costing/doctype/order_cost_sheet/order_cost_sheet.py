import frappe
from frappe.model.document import Document


class OrderCostSheet(Document):
	pass


@frappe.whitelist()
def refresh(sales_order: str):
	"""Rebuild the sheet for one order on demand (button on Sales Order and on the sheet)."""
	frappe.has_permission("Sales Order", "read", sales_order, throw=True)
	from pronto_costing.costing.engine import rebuild

	sheet = rebuild(sales_order)
	return sheet.name if sheet else None
