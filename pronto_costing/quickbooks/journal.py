"""Daily inventory and COGS journal.

ERPNext keeps perpetual inventory. Each day's stock-side ledger movement (receipts into inventory,
goods sent to and received from contract manufacturers, landed cost, cost of goods delivered,
stock adjustments) is netted per account and posted to QuickBooks as one JournalEntry, so the
QuickBooks balance sheet and P&L carry the same inventory and COGS as ERPNext without a
transaction-by-transaction copy.

A day is re-sent (updated in place) if its ledger content changes later, e.g. after a back-dated
landed cost voucher or a stock repost.
"""

import hashlib
import json

import frappe

from pronto_costing.utils import commit
from frappe.utils import add_days, cstr, flt, getdate, today

from pronto_costing.quickbooks import mapping
from pronto_costing.quickbooks.client import QuickBooksError, get_client, get_settings
from pronto_costing.quickbooks.push import log

STOCK_VOUCHERS = ("Delivery Note", "Purchase Receipt", "Stock Entry", "Stock Reconciliation",
	"Subcontracting Receipt", "Landed Cost Voucher")
# Sales invoices that also move stock: only their inventory / COGS legs belong here, the
# receivable, income and tax legs travel with the QuickBooks Invoice.
SI_STOCK_ACCOUNT_TYPES = ("Stock", "Cost of Goods Sold", "Stock Adjustment")
LOOKBACK_DAYS = 60


def day_key(date):
	return f"Inventory Journal::{getdate(date)}"


def ledger_by_day(company, from_date, to_date):
	rows = frappe.db.sql(
		f"""select gl.posting_date, gl.account, sum(gl.debit - gl.credit) amount
		from `tabGL Entry` gl join `tabAccount` a on a.name = gl.account
		where gl.company = %s and gl.is_cancelled = 0 and gl.posting_date between %s and %s
			and (gl.voucher_type in ({", ".join(["%s"] * len(STOCK_VOUCHERS))})
				or (gl.voucher_type = 'Sales Invoice' and a.account_type in ({", ".join(["%s"] * len(SI_STOCK_ACCOUNT_TYPES))})))
		group by gl.posting_date, gl.account having abs(sum(gl.debit - gl.credit)) >= 0.005
		order by gl.posting_date, gl.account""",
		(company, from_date, to_date, *STOCK_VOUCHERS, *SI_STOCK_ACCOUNT_TYPES), as_dict=True)
	days = {}
	for r in rows:
		days.setdefault(getdate(r.posting_date), []).append((r.account, flt(r.amount, 2)))
	return days


def build_journal(settings, date, entries):
	if abs(sum(a for _, a in entries)) >= 0.01:
		raise QuickBooksError(f"Inventory journal for {date} does not balance (off by {sum(a for _, a in entries):.2f}).")
	lines = [{
		"DetailType": "JournalEntryLineDetail", "Amount": abs(amount), "Description": f"ERPNext stock ledger {date} - {account}",
		"JournalEntryLineDetail": {"PostingType": "Debit" if amount > 0 else "Credit",
			"AccountRef": {"value": mapping.account_id(settings, account)}},
	} for account, amount in entries]
	return {"TxnDate": cstr(date), "DocNumber": f"ERP-INV-{getdate(date):%Y%m%d}",
		"PrivateNote": f"ERPNext inventory and COGS journal for {date}", "Line": lines}


def post_day(settings, client, date, entries):
	key = day_key(date)
	digest = hashlib.sha1(json.dumps(entries, sort_keys=True, default=str).encode()).hexdigest()
	prev = frappe.db.get_value("QuickBooks Sync Log", {"sync_key": key}, ["status", "content_hash", "qbo_id"], as_dict=True)
	if prev and prev.status == "Synced" and prev.content_hash == digest:
		return "unchanged"
	payload = None
	try:
		payload = build_journal(settings, date, entries)
		if prev and prev.qbo_id:
			current = client.get("JournalEntry", prev.qbo_id)
			payload.update({"Id": current["Id"], "SyncToken": current["SyncToken"]})
			result, action = client.update("JournalEntry", payload), "updated"
		else:
			result, action = client.create("JournalEntry", payload), "created"
		log(key, "Synced", qbo_entity="JournalEntry", qbo_id=result["Id"], content_hash=digest,
			payload=json.dumps(payload, indent=1, default=str))
		return action
	except Exception as e:
		if not isinstance(e, QuickBooksError):
			frappe.log_error(title=f"QuickBooks inventory journal failed: {date}")
		log(key, "Failed", qbo_entity="JournalEntry", error=cstr(e)[:1000],
			payload=json.dumps(payload, indent=1, default=str) if payload else None)
		return "failed"


def post_pending_days(from_date=None, to_date=None):
	"""Scheduled daily. Posts every closed day (up to yesterday) that is new or has changed."""
	s = get_settings()
	if not (s.enabled and s.push_inventory_journal and s.sync_start_date):
		return {}
	to_date = getdate(to_date or add_days(today(), -1))
	from_date = max(getdate(from_date or add_days(to_date, -LOOKBACK_DAYS)), getdate(s.sync_start_date))
	if from_date > to_date:
		return {}
	client = get_client()
	result = {}
	for date, entries in ledger_by_day(s.company, from_date, to_date).items():
		result[cstr(date)] = post_day(s, client, date, entries)
		commit()
	return result
