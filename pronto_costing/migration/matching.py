"""Link staged QuickBooks / Bill.com records to existing ERPNext documents.

A match stamps the ERPNext invoice with its QuickBooks (or Bill.com) id. That does two things:
the invoice is never pushed to QuickBooks a second time, and payments pulled from QuickBooks can
be applied to it.

    bench --site <site> execute pronto_costing.migration.matching.match_all
"""

import re

import frappe

from pronto_costing.utils import commit
from frappe.utils import add_days, flt


def norm(name):
	"""Company-name comparison key: case, punctuation and legal suffixes removed."""
	s = re.sub(r"[^a-z0-9 ]", " ", (name or "").lower())
	s = re.sub(r"\b(inc|llc|ltd|limited|corp|corporation|co|company|pvt|gmbh|plc)\b", " ", s)
	return re.sub(r"\s+", "", s)


def _candidates(doctype, party_field, party_name_field, number_field, ext):
	"""ERPNext invoices that could be this external record, best evidence first."""
	fields = ["name", party_field, "grand_total", "posting_date"]
	party_dt = "Customer" if doctype == "Sales Invoice" else "Supplier"
	out = []

	def party_ok(row):
		erp_name = frappe.get_cached_value(party_dt, row[party_field], party_name_field)
		return norm(erp_name) == norm(ext.party_name) or not ext.party_name

	if ext.doc_number:
		for filt, basis in (({"name": ext.doc_number}, "document number = ERPNext name"),
				({number_field: ext.doc_number}, f"document number = {number_field}")):
			for row in frappe.get_all(doctype, {"docstatus": 1, **filt}, fields):
				if party_ok(row):
					out.append((row, basis))
	if not out and ext.amount and ext.txn_date and ext.party_name:
		for row in frappe.get_all(doctype, {"docstatus": 1, "grand_total": ["between", [flt(ext.amount) - 0.01, flt(ext.amount) + 0.01]],
				"posting_date": ["between", [add_days(ext.txn_date, -7), add_days(ext.txn_date, 7)]]}, fields):
			if norm(frappe.get_cached_value(party_dt, row[party_field], party_name_field)) == norm(ext.party_name):
				out.append((row, "party + amount + date within 7 days"))
	return out


RULES = {
	# (source, txn_type): (doctype, party field, party name field, number field, id field, id prefix, status field)
	("QuickBooks", "Invoice"): ("Sales Invoice", "customer", "customer_name", "po_no", "custom_qbo_id", "Invoice:", None),
	("QuickBooks", "CreditMemo"): ("Sales Invoice", "customer", "customer_name", "po_no", "custom_qbo_id", "CreditMemo:", None),
	("QuickBooks", "Bill"): ("Purchase Invoice", "supplier", "supplier_name", "bill_no", "custom_qbo_id", "Bill:", None),
	("QuickBooks", "VendorCredit"): ("Purchase Invoice", "supplier", "supplier_name", "bill_no", "custom_qbo_id", "VendorCredit:", None),
	("Bill.com", "Bill"): ("Purchase Invoice", "supplier", "supplier_name", "bill_no", "custom_billcom_id", "", "custom_billcom_status"),
}


def match_all():
	stats = {"matched": 0, "ambiguous": 0, "unmatched": 0}
	for (source, txn_type), (doctype, pf, pnf, nf, id_field, prefix, status_field) in RULES.items():
		for ext in frappe.get_all("External Transaction", {"source": source, "txn_type": txn_type, "match_status": "Unmatched"},
				["name", "external_id", "doc_number", "txn_date", "party_name", "amount", "external_status"]):
			found = _candidates(doctype, pf, pnf, nf, ext)
			names = {row.name for row, _ in found}
			if len(names) != 1:
				stats["ambiguous" if names else "unmatched"] += 1
				if names:
					frappe.db.set_value("External Transaction", ext.name, "match_basis",
						"Ambiguous: " + ", ".join(sorted(names))[:120])
				continue
			row, basis = found[0]
			current = frappe.db.get_value(doctype, row.name, id_field)
			if current and current != prefix + ext.external_id:
				frappe.db.set_value("External Transaction", ext.name, "match_basis", f"Conflict: {row.name} already linked to {current}"[:140])
				stats["ambiguous"] += 1
				continue
			values = {id_field: prefix + ext.external_id}
			if status_field and ext.external_status:
				values[status_field] = ext.external_status
			frappe.db.set_value(doctype, row.name, values, update_modified=False)
			frappe.db.set_value("External Transaction", ext.name, {"match_status": "Matched", "matched_doctype": doctype,
				"matched_name": row.name, "match_basis": basis})
			stats["matched"] += 1
		commit()
	return stats
