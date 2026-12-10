import frappe


def commit():
	"""Commit between independent units of background work. Tests run inside one rolled-back transaction."""
	if not getattr(frappe, "in_test", False):
		frappe.db.commit()
