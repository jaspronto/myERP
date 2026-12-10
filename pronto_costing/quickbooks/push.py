"""ERPNext -> QuickBooks: sales invoices, purchase invoices and (optionally) manual journal entries.

QuickBooks is the general ledger. ERPNext documents become:
  Sales Invoice            -> Invoice        (return -> CreditMemo)
  Purchase Invoice         -> Bill           (return -> VendorCredit), one line per ERPNext GL account
  Journal Entry (optional) -> JournalEntry
Stock movements are not pushed one by one; see journal.py.
"""

import json

import frappe
from frappe.utils import cstr, flt, getdate, now_datetime

from pronto_costing.quickbooks import mapping
from pronto_costing.quickbooks.client import QuickBooksError, get_client, get_settings

TOGGLE = {
	"Sales Invoice": "push_sales_invoices",
	"Purchase Invoice": "push_purchase_invoices",
	"Journal Entry": "push_journal_entries",
}


# ---------------------------------------------------------------- sync log
def log(sync_key, status, **kw):
	name = frappe.db.get_value("QuickBooks Sync Log", {"sync_key": sync_key})
	doc = frappe.get_doc("QuickBooks Sync Log", name) if name else frappe.new_doc("QuickBooks Sync Log")
	doc.update({"sync_key": sync_key, "status": status, "direction": kw.pop("direction", "Push"), **kw})
	if status == "Synced":
		doc.synced_on = now_datetime()
		doc.error = None
	doc.flags.ignore_permissions = True
	doc.save()
	return doc


def doc_key(doctype, name):
	return f"{doctype}::{name}"


# ---------------------------------------------------------------- hooks
def should_push(doc, settings=None):
	s = settings or get_settings()
	if not s.enabled or not s.sync_start_date or not s.get(TOGGLE.get(doc.doctype, "")):
		return False
	if doc.company != s.company or getdate(doc.posting_date) < getdate(s.sync_start_date):
		return False
	if doc.get("custom_qbo_id"):
		return False
	if doc.doctype == "Journal Entry" and doc.voucher_type in ("Opening Entry", "Exchange Rate Revaluation", "Exchange Gain Or Loss"):
		return False
	return True


def on_submit(doc, method=None):
	if frappe.flags.in_install or frappe.flags.in_migrate or not should_push(doc):
		return
	log(doc_key(doc.doctype, doc.name), "Queued", reference_doctype=doc.doctype, reference_name=doc.name)
	if not getattr(frappe, "in_test", False):
		frappe.enqueue(push_document, queue="default", doctype=doc.doctype, name=doc.name, enqueue_after_commit=True)


def on_cancel(doc, method=None):
	if frappe.flags.in_install or frappe.flags.in_migrate or not doc.get("custom_qbo_id"):
		return
	if not get_settings().enabled:
		return
	if getattr(frappe, "in_test", False):
		return
	frappe.enqueue(remove_document, queue="default", doctype=doc.doctype, name=doc.name,
		qbo_ref=doc.custom_qbo_id, enqueue_after_commit=True)


def retry_failed():
	"""Hourly: push anything still queued or failed in the last 14 days."""
	if not get_settings().enabled:
		return
	for row in frappe.get_all("QuickBooks Sync Log",
			{"status": ["in", ["Queued", "Failed"]], "direction": "Push", "reference_doctype": ["in", list(TOGGLE)],
			 "modified": [">", frappe.utils.add_days(now_datetime(), -14)]},
			["reference_doctype", "reference_name"], limit=200):
		push_document(row.reference_doctype, row.reference_name)


# ---------------------------------------------------------------- push
def push_document(doctype, name):
	doc = frappe.get_doc(doctype, name)
	key = doc_key(doctype, name)
	if doc.docstatus != 1 or doc.get("custom_qbo_id"):
		return log(key, "Skipped", reference_doctype=doctype, reference_name=name)
	payload = None
	try:
		settings, client = get_settings(), get_client()
		entity, payload = BUILDERS[doctype](doc, settings, client)
		created = client.create(entity, payload)
		ref = f"{entity}:{created['Id']}"
		frappe.db.set_value(doctype, name, "custom_qbo_id", ref, update_modified=False)
		return log(key, "Synced", reference_doctype=doctype, reference_name=name, qbo_entity=entity,
			qbo_id=created["Id"], payload=json.dumps(payload, indent=1, default=str))
	except Exception as e:
		if not isinstance(e, QuickBooksError):
			frappe.log_error(title=f"QuickBooks push failed: {doctype} {name}")
		return log(key, "Failed", reference_doctype=doctype, reference_name=name, error=cstr(e)[:1000],
			payload=json.dumps(payload, indent=1, default=str) if payload else None)


def remove_document(doctype, name, qbo_ref):
	"""Cancelled in ERPNext: void the invoice / delete the bill in QuickBooks. Fails (and is logged)
	if QuickBooks already has payments applied; that needs a human decision."""
	key = doc_key(doctype, name)
	try:
		entity, qbo_id = qbo_ref.split(":", 1)
		get_client().delete(entity, qbo_id, operation="void" if entity == "Invoice" else "delete")
		frappe.db.set_value(doctype, name, "custom_qbo_id", None, update_modified=False)
		log(key, "Synced", reference_doctype=doctype, reference_name=name, qbo_entity=entity, qbo_id=qbo_id,
			error=None, payload="Removed from QuickBooks after cancellation in ERPNext")
	except Exception as e:
		log(key, "Failed", reference_doctype=doctype, reference_name=name,
			error=f"Cancelled in ERPNext but still in QuickBooks: {cstr(e)[:900]}")


# ---------------------------------------------------------------- payload builders
def _header(doc, settings, number):
	h = {"TxnDate": cstr(doc.posting_date), "DocNumber": cstr(number)[:21], "PrivateNote": f"ERPNext {doc.doctype} {doc.name}"}
	company_currency = frappe.get_cached_value("Company", doc.company, "default_currency")
	if doc.get("currency") and doc.currency != company_currency:
		h["CurrencyRef"] = {"value": doc.currency}
		h["ExchangeRate"] = flt(doc.conversion_rate)
	return h


def build_sales_invoice(si, settings, client):
	sign = -1 if si.is_return else 1
	lines = []
	for it in si.items:
		qty, amount = flt(it.qty) * sign, flt(flt(it.net_amount) * sign, 2)
		lines.append({
			"DetailType": "SalesItemLineDetail", "Amount": amount, "Description": cstr(it.item_name)[:1000],
			"SalesItemLineDetail": {
				"ItemRef": {"value": mapping.ensure_item(client, settings, it.item_code, it.income_account)},
				"Qty": qty, "UnitPrice": flt(amount / qty, 7) if qty else amount, "TaxCodeRef": {"value": "NON"},
			},
		})
	for tax in si.get("taxes") or []:
		amount = flt(flt(tax.tax_amount_after_discount_amount) * sign, 2)
		if amount:
			lines.append({
				"DetailType": "SalesItemLineDetail", "Amount": amount, "Description": cstr(tax.description)[:1000],
				"SalesItemLineDetail": {"ItemRef": {"value": mapping.ensure_charge_item(client, settings, tax.account_head)},
					"Qty": 1, "UnitPrice": amount, "TaxCodeRef": {"value": "NON"}},
			})
	total = flt(sum(line["Amount"] for line in lines), 2)
	expected = flt(flt(si.grand_total) * sign, 2)
	if abs(total - expected) >= 0.01:
		raise QuickBooksError(f"{si.name}: lines add up to {total} but the invoice total is {expected}. "
			"Rounding or write-off rows need an account mapping decision before this can be sent.")
	payload = {**_header(si, settings, si.name), "CustomerRef": {"value": mapping.ensure_customer(client, si.customer)}, "Line": lines}
	if si.due_date and not si.is_return:
		payload["DueDate"] = cstr(si.due_date)
	return ("CreditMemo" if si.is_return else "Invoice"), payload


def build_purchase_invoice(pi, settings, client):
	"""One bill line per ERPNext GL account hit by the invoice (inventory clearing, expenses, taxes...)."""
	sign = -1 if pi.is_return else 1
	rows = frappe.db.sql(
		"""select account, sum(debit - credit) base_amount,
			sum(debit_in_transaction_currency - credit_in_transaction_currency) txn_amount
		from `tabGL Entry` where voucher_type = 'Purchase Invoice' and voucher_no = %s and is_cancelled = 0
			and account != %s group by account""", (pi.name, pi.credit_to), as_dict=True)
	foreign = pi.currency != frappe.get_cached_value("Company", pi.company, "default_currency")
	lines = []
	for r in rows:
		amount = r.txn_amount if (foreign and r.txn_amount is not None) else r.base_amount
		if foreign and r.txn_amount is None:
			amount = flt(r.base_amount) / (flt(pi.conversion_rate) or 1)
		amount = flt(flt(amount) * sign, 2)
		if amount:
			lines.append({"DetailType": "AccountBasedExpenseLineDetail", "Amount": amount, "Description": f"{pi.name} - {r.account}",
				"AccountBasedExpenseLineDetail": {"AccountRef": {"value": mapping.account_id(settings, r.account)}}})
	if not lines:
		raise QuickBooksError(f"{pi.name} has no ledger entries to send.")
	expected = flt(flt(pi.grand_total) * sign, 2)
	diff = flt(expected - sum(line["Amount"] for line in lines), 2)
	if abs(diff) > 0.05 * len(lines):
		raise QuickBooksError(f"{pi.name}: ledger lines differ from the invoice total by {diff}.")
	if diff:  # currency rounding: put the cents on the largest line
		big = max(lines, key=lambda line: abs(line["Amount"]))
		big["Amount"] = flt(big["Amount"] + diff, 2)
	payload = {**_header(pi, settings, pi.bill_no or pi.name), "VendorRef": {"value": mapping.ensure_vendor(client, pi.supplier)}, "Line": lines}
	ap = mapping.account_id(settings, pi.credit_to, fallback="")
	if ap:
		payload["APAccountRef"] = {"value": ap}
	if pi.due_date and not pi.is_return:
		payload["DueDate"] = cstr(pi.due_date)
	return ("VendorCredit" if pi.is_return else "Bill"), payload


def build_journal_entry(je, settings, client):
	lines = []
	for a in je.accounts:
		amount = flt(a.debit) - flt(a.credit)
		if not amount:
			continue
		detail = {"PostingType": "Debit" if amount > 0 else "Credit", "AccountRef": {"value": mapping.account_id(settings, a.account)}}
		if a.party_type == "Customer" and a.party:
			detail["Entity"] = {"Type": "Customer", "EntityRef": {"value": mapping.ensure_customer(client, a.party)}}
		elif a.party_type == "Supplier" and a.party:
			detail["Entity"] = {"Type": "Vendor", "EntityRef": {"value": mapping.ensure_vendor(client, a.party)}}
		lines.append({"DetailType": "JournalEntryLineDetail", "Amount": flt(abs(amount), 2),
			"Description": cstr(a.user_remark or je.user_remark)[:1000], "JournalEntryLineDetail": detail})
	h = _header(je, settings, je.name)
	h.pop("CurrencyRef", None); h.pop("ExchangeRate", None)
	return "JournalEntry", {**h, "Line": lines}


BUILDERS = {
	"Sales Invoice": build_sales_invoice,
	"Purchase Invoice": build_purchase_invoice,
	"Journal Entry": build_journal_entry,
}
