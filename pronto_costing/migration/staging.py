"""Staging table for records loaded from QuickBooks and Bill.com (DocType: External Transaction)."""

import frappe
from frappe.utils import flt, getdate


def upsert(source, txn_type, external_id, **values):
	key = f"{source}:{txn_type}:{external_id}"
	name = frappe.db.get_value("External Transaction", {"external_key": key})
	doc = frappe.get_doc("External Transaction", name) if name else frappe.new_doc("External Transaction")
	for date_field in ("txn_date", "due_date"):
		if values.get(date_field):
			values[date_field] = getdate(str(values[date_field])[:10])
	for num in ("amount", "balance"):
		if values.get(num) is not None:
			values[num] = flt(values[num])
	doc.update({"source": source, "txn_type": txn_type, "external_id": str(external_id), "external_key": key,
		**{k: v for k, v in values.items() if v is not None}})
	doc.flags.ignore_permissions = True
	doc.save()
	return doc
