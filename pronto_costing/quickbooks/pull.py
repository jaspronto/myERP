"""QuickBooks -> ERPNext: customer payments and bill payments.

Cash is handled in QuickBooks (bank feeds) and Bill.com (which syncs bill payments into
QuickBooks). ERPNext mirrors those payments as Payment Entries against the matching invoices so
that order-to-cash and supplier-payment status are visible per order. Pulled Payment Entries are
never pushed back.
"""

import json

import frappe

from pronto_costing.utils import commit
from frappe.utils import cstr, flt, get_datetime, getdate, now_datetime

from pronto_costing.quickbooks import mapping
from pronto_costing.quickbooks.client import get_client, get_settings
from pronto_costing.quickbooks.push import log

KINDS = {
	# entity: (linked QuickBooks txn type, ERPNext doctype, id prefix stored on the ERPNext invoice)
	"Payment": ("Invoice", "Sales Invoice", "Invoice"),
	"BillPayment": ("Bill", "Purchase Invoice", "Bill"),
}


def pull_payments(since=None):
	s = get_settings()
	if not (s.enabled and s.pull_payments and s.sync_start_date):
		return {}
	started = now_datetime()
	# one day of overlap covers clock and time-zone differences; pairs already mirrored are skipped
	since = frappe.utils.add_days(get_datetime(since or s.last_pull or s.sync_start_date), -1)
	stamp = since.strftime("%Y-%m-%dT%H:%M:%S")
	client, stats = get_client(), {"created": 0, "skipped": 0, "unmatched": 0, "failed": 0}
	for entity in KINDS:
		for txn in client.query(f"select * from {entity} where MetaData.LastUpdatedTime > '{stamp}'"):
			for outcome in apply_payment(s, entity, txn):
				stats[outcome] += 1
		commit()
	frappe.db.set_single_value("QuickBooks Settings", "last_pull", started)
	return stats


def bank_account(settings, entity, txn):
	if entity == "Payment":
		qbo = (txn.get("DepositToAccountRef") or {}).get("value")
	else:
		qbo = ((txn.get("CheckPayment") or {}).get("BankAccountRef") or (txn.get("CreditCardPayment") or {}).get("CCAccountRef") or {}).get("value")
	return mapping.erp_account(settings, qbo) or settings.default_bank_account


def apply_payment(settings, entity, txn):
	"""Create one Payment Entry per (QuickBooks payment, invoice) pair. Yields an outcome per pair."""
	from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

	linked_type, doctype, prefix = KINDS[entity]
	for line in txn.get("Line") or []:
		for link in line.get("LinkedTxn") or []:
			if link.get("TxnType") != linked_type:
				continue
			key = f"{entity}:{txn['Id']}:{link['TxnId']}"
			if frappe.db.exists("Payment Entry", {"custom_qbo_id": key, "docstatus": ["!=", 2]}):
				yield "skipped"
				continue
			invoice = frappe.db.get_value(doctype, {"custom_qbo_id": f"{prefix}:{link['TxnId']}", "docstatus": 1},
				["name", "outstanding_amount"], as_dict=True)
			if not invoice:
				stage_unmatched(entity, txn, f"No ERPNext {doctype} carries QuickBooks {prefix} {link['TxnId']}")
				yield "unmatched"
				continue
			frappe.db.savepoint("qbo_payment")
			try:
				amount = min(flt(line.get("Amount")), flt(invoice.outstanding_amount))
				if amount <= 0:
					log(key, "Skipped", direction="Pull", reference_doctype=doctype, reference_name=invoice.name,
						qbo_entity=entity, qbo_id=txn["Id"], error="Invoice already settled in ERPNext")
					yield "skipped"
					continue
				bank = bank_account(settings, entity, txn)
				if not bank:
					raise frappe.ValidationError("Set a default bank / clearing account in QuickBooks Settings.")
				pe = get_payment_entry(doctype, invoice.name, party_amount=amount, bank_account=bank)
				pe.posting_date = getdate(txn.get("TxnDate"))
				pe.reference_no = cstr(txn.get("PaymentRefNum") or txn.get("DocNumber") or f"QBO-{txn['Id']}")[:140]
				pe.reference_date = pe.posting_date
				pe.custom_qbo_id = key
				pe.remarks = f"Mirrored from QuickBooks {entity} {txn['Id']}"
				pe.flags.ignore_permissions = True
				pe.insert()
				pe.submit()
				log(key, "Synced", direction="Pull", reference_doctype="Payment Entry", reference_name=pe.name,
					qbo_entity=entity, qbo_id=txn["Id"])
				yield "created"
			except Exception as e:
				frappe.db.rollback(save_point="qbo_payment")
				log(key, "Failed", direction="Pull", reference_doctype=doctype, reference_name=invoice.name,
					qbo_entity=entity, qbo_id=txn["Id"], error=cstr(e)[:1000])
				commit()
				yield "failed"


def stage_unmatched(entity, txn, reason):
	from pronto_costing.migration.staging import upsert

	party = (txn.get("CustomerRef") or txn.get("VendorRef") or {}).get("name")
	upsert("QuickBooks", entity, txn["Id"], doc_number=txn.get("PaymentRefNum") or txn.get("DocNumber"),
		txn_date=txn.get("TxnDate"), party_name=party, amount=txn.get("TotalAmt"),
		currency=(txn.get("CurrencyRef") or {}).get("value"), external_status=reason, raw=json.dumps(txn, default=str))
