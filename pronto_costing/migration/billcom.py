"""Load Bill.com (BILL) history into the staging table, by API or from CSV exports.

API (v3):  bench --site <site> execute pronto_costing.migration.billcom.load_api
CSV:       bench --site <site> execute pronto_costing.migration.billcom.load_csv \
               --kwargs "{'path': '/path/bills.csv', 'txn_type': 'Bill'}"
"""

import csv
import json

import frappe

from pronto_costing.utils import commit
import requests

from pronto_costing.migration.staging import upsert

BASE = {"Production": "https://gateway.prod.bill.com/connect", "Sandbox": "https://gateway.stage.bill.com/connect"}
RESOURCES = {"Bill": "bills", "BillPayment": "payments", "Vendor": "vendors"}


class BillClient:
	def __init__(self):
		s = frappe.get_single("QuickBooks Settings")
		self.base = BASE[s.environment or "Sandbox"]
		self.dev_key = s.get_password("billcom_dev_key")
		r = requests.post(f"{self.base}/v3/login", timeout=30, json={
			"username": s.billcom_username, "password": s.get_password("billcom_password"),
			"organizationId": s.billcom_org_id, "devKey": self.dev_key})
		r.raise_for_status()
		self.session_id = r.json()["sessionId"]

	def list(self, resource):
		page, out = None, []
		while True:
			params = {"max": 100}
			if page:
				params["page"] = page
			r = requests.get(f"{self.base}/v3/{resource}", params=params, timeout=60,
				headers={"sessionId": self.session_id, "devKey": self.dev_key, "content-type": "application/json"})
			r.raise_for_status()
			body = r.json()
			out.extend(body.get("results") or [])
			page = body.get("nextPage")
			if not page:
				return out


def load_api(resources=None):
	client, counts = BillClient(), {}
	vendors = {v["id"]: v.get("name") for v in client.list("vendors")}
	for txn_type, resource in RESOURCES.items():
		if txn_type == "Vendor" or (resources and txn_type not in resources):
			continue
		rows = client.list(resource)
		for row in rows:
			inv = row.get("invoice") or {}
			upsert("Bill.com", txn_type, row["id"],
				doc_number=inv.get("invoiceNumber") or row.get("confirmationNumber"),
				txn_date=inv.get("invoiceDate") or row.get("processDate") or row.get("createdTime"),
				due_date=row.get("dueDate"), party_name=vendors.get(row.get("vendorId")) or row.get("vendorName"),
				amount=row.get("amount"), balance=row.get("dueAmount"),
				external_status=row.get("paymentStatus") or row.get("status") or row.get("approvalStatus"),
				raw=json.dumps(row, default=str))
		counts[txn_type] = len(rows)
		commit()
	return counts


# column aliases seen in Bill.com CSV exports; first match wins
ALIASES = {
	"external_id": ["id", "bill id", "payment id", "bill.com id"],
	"doc_number": ["invoice number", "invoice #", "bill number", "invoice no", "confirmation number"],
	"txn_date": ["invoice date", "bill date", "process date", "payment date", "date"],
	"due_date": ["due date"],
	"party_name": ["vendor name", "vendor", "payee"],
	"amount": ["amount", "invoice amount", "bill amount", "payment amount", "total amount"],
	"balance": ["amount due", "balance due", "open balance", "due amount"],
	"external_status": ["payment status", "status", "approval status"],
}


def load_csv(path, txn_type="Bill"):
	count = 0
	with open(path, newline="", encoding="utf-8-sig") as f:
		for i, row in enumerate(csv.DictReader(f)):
			low = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
			vals = {field: next((low[a] for a in names if low.get(a)), None) for field, names in ALIASES.items()}
			for num in ("amount", "balance"):
				if vals[num]:
					vals[num] = vals[num].replace("$", "").replace(",", "")
			ext = vals.pop("external_id") or f"{vals.get('party_name')}|{vals.get('doc_number')}|{vals.get('txn_date')}|{i}"
			upsert("Bill.com", txn_type, ext, raw=json.dumps(row), **vals)
			count += 1
	commit()
	return count
