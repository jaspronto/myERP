"""QuickBooks connector checks against a fake API client (no network).

These prove the payloads ERPNext would send and how pulled payments are applied. They do not
prove behaviour of the live Intuit API.
"""

import json

import frappe
from erpnext.tests.utils import ERPNextTestSuite
from frappe.utils import add_days, flt, nowdate

from pronto_costing.migration import matching, staging
from pronto_costing.quickbooks import journal, pull, push
from pronto_costing.tests.test_costing import (COMPANY, bill, deliver, enable_perpetual_inventory, invoice,
	make_item, make_po, make_so, make_supplier, receive)


class FakeQBO:
	def __init__(self):
		self.created, self.updated, self.deleted, self.queries = [], [], [], {}
		self.seq = 100

	def query(self, statement):
		for prefix, rows in self.queries.items():
			if statement.startswith(prefix):
				return rows
		return []

	def create(self, entity, payload):
		self.seq += 1
		self.created.append((entity, payload))
		return {**payload, "Id": str(self.seq), "SyncToken": "0"}

	def get(self, entity, qbo_id):
		return {"Id": qbo_id, "SyncToken": "3"}

	def update(self, entity, payload):
		self.updated.append((entity, payload))
		return payload

	def delete(self, entity, qbo_id, operation="delete"):
		self.deleted.append((entity, qbo_id, operation))

	def of(self, entity):
		return [p for e, p in self.created if e == entity]


def configure(**extra):
	s = frappe.get_single("QuickBooks Settings")
	s.update({"enabled": 1, "company": COMPANY, "sync_start_date": add_days(nowdate(), -1), "environment": "Sandbox",
		"push_sales_invoices": 1, "push_purchase_invoices": 1, "push_inventory_journal": 1, "pull_payments": 1,
		"default_bank_account": frappe.db.get_value("Account", {"company": COMPANY, "account_type": "Bank", "is_group": 0}),
		"realm_id": "1", **extra})
	s.set("account_map", [])
	for i, acc in enumerate(frappe.get_all("Account", {"company": COMPANY, "is_group": 0}, pluck="name", order_by="name")):
		s.append("account_map", {"erpnext_account": acc, "qbo_account_id": str(1000 + i), "qbo_account_name": acc})
	s.save()
	return s


def qbo_account(settings, erp):
	return next(r.qbo_account_id for r in settings.account_map if r.erpnext_account == erp)


class TestQuickBooks(ERPNextTestSuite):
	def setUp(self):
		enable_perpetual_inventory()
		self.settings = configure()
		self.qbo = frappe.flags.qbo_client = FakeQBO()

	def tearDown(self):
		frappe.flags.qbo_client = None
		super().tearDown()

	def flow(self):
		cm = make_supplier("Turnkey CM Ltd", is_cm=1)
		make_item("TK-ROUTER", has_batch_no=1)
		so = make_so("TK-ROUTER", 10, 100)
		po = make_po(cm, [{"item_code": "TK-ROUTER", "qty": 10, "rate": 60, "sales_order": so.name}])
		receive(po)
		pi = bill(po)
		si = invoice(deliver(so))
		return so, pi, si

	def test_push_invoice_and_bill(self):
		so, pi, si = self.flow()
		# submitting queued both documents
		for doc in (si, pi):
			self.assertEqual(frappe.db.get_value("QuickBooks Sync Log", {"sync_key": push.doc_key(doc.doctype, doc.name)}, "status"), "Queued")

		log = push.push_document("Sales Invoice", si.name)
		self.assertEqual(log.status, "Synced", log.error)
		inv = self.qbo.of("Invoice")[0]
		self.assertEqual(inv["DocNumber"], si.name[:21])
		self.assertEqual(flt(sum(line["Amount"] for line in inv["Line"]), 2), flt(si.grand_total, 2))
		self.assertEqual(inv["Line"][0]["SalesItemLineDetail"]["Qty"], 10)
		self.assertTrue(frappe.db.get_value("Sales Invoice", si.name, "custom_qbo_id").startswith("Invoice:"))
		self.assertEqual(len(self.qbo.of("Customer")), 1)
		item = self.qbo.of("Item")[0]
		self.assertEqual(item["Type"], "NonInventory")   # stock stays in ERPNext
		self.assertEqual(item["IncomeAccountRef"]["value"], qbo_account(self.settings, si.items[0].income_account))

		log = push.push_document("Purchase Invoice", pi.name)
		self.assertEqual(log.status, "Synced", log.error)
		qb_bill = self.qbo.of("Bill")[0]
		self.assertEqual(qb_bill["DocNumber"], pi.bill_no[:21])
		self.assertEqual(flt(sum(line["Amount"] for line in qb_bill["Line"]), 2), flt(pi.grand_total, 2))
		# goods were received first, so the bill clears Stock Received But Not Billed
		accounts = {line["AccountBasedExpenseLineDetail"]["AccountRef"]["value"] for line in qb_bill["Line"]}
		self.assertIn(qbo_account(self.settings, "Stock Received But Not Billed - _TC"), accounts)
		self.assertEqual(qb_bill["APAccountRef"]["value"], qbo_account(self.settings, pi.credit_to))

		# pushing again is a no-op
		before = len(self.qbo.created)
		self.assertEqual(push.push_document("Sales Invoice", si.name).status, "Skipped")
		self.assertEqual(len(self.qbo.created), before)

	def test_unmapped_account_fails_cleanly(self):
		so, pi, si = self.flow()
		self.settings.set("account_map", [])
		self.settings.save()
		log = push.push_document("Purchase Invoice", pi.name)
		self.assertEqual(log.status, "Failed")
		self.assertIn("not mapped", log.error)
		self.assertFalse(frappe.db.get_value("Purchase Invoice", pi.name, "custom_qbo_id"))

	def test_documents_before_cutover_are_not_pushed(self):
		self.settings.sync_start_date = add_days(nowdate(), 5)
		self.settings.save()
		so, pi, si = self.flow()
		self.assertFalse(frappe.db.exists("QuickBooks Sync Log", {"sync_key": push.doc_key("Sales Invoice", si.name)}))

	def test_daily_inventory_journal(self):
		so, pi, si = self.flow()
		result = journal.post_pending_days(from_date=nowdate(), to_date=nowdate())
		self.assertEqual(result, {nowdate(): "created"})
		je = self.qbo.of("JournalEntry")[0]
		debit = sum(l["Amount"] for l in je["Line"] if l["JournalEntryLineDetail"]["PostingType"] == "Debit")
		credit = sum(l["Amount"] for l in je["Line"] if l["JournalEntryLineDetail"]["PostingType"] == "Credit")
		self.assertEqual(flt(debit, 2), flt(credit, 2))
		by_acct = {l["JournalEntryLineDetail"]["AccountRef"]["value"]: (l["JournalEntryLineDetail"]["PostingType"], l["Amount"]) for l in je["Line"]}
		# received 600 and delivered 600 on the same day: inventory nets to zero, COGS 600, clearing 600
		self.assertEqual(by_acct[qbo_account(self.settings, "Cost of Goods Sold - _TC")], ("Debit", 600))
		self.assertEqual(by_acct[qbo_account(self.settings, "Stock Received But Not Billed - _TC")], ("Credit", 600))
		self.assertNotIn(qbo_account(self.settings, "Stock In Hand - _TC"), by_acct)

		self.assertEqual(journal.post_pending_days(from_date=nowdate(), to_date=nowdate()), {nowdate(): "unchanged"})
		# more stock activity on the same day -> the same QuickBooks journal is updated, not duplicated
		receive(make_po("Turnkey CM Ltd", [{"item_code": "TK-ROUTER", "qty": 1, "rate": 60}]))
		self.assertEqual(journal.post_pending_days(from_date=nowdate(), to_date=nowdate()), {nowdate(): "updated"})
		self.assertEqual(len(self.qbo.of("JournalEntry")), 1)
		self.assertEqual(self.qbo.updated[0][1]["SyncToken"], "3")

	def test_pull_payments(self):
		so, pi, si = self.flow()
		frappe.db.set_value("Sales Invoice", si.name, "custom_qbo_id", "Invoice:501")
		frappe.db.set_value("Purchase Invoice", pi.name, "custom_qbo_id", "Bill:601")
		self.qbo.queries = {
			"select * from Payment ": [{"Id": "9001", "TxnDate": nowdate(), "TotalAmt": 400, "PaymentRefNum": "WIRE-77",
				"CustomerRef": {"value": "1", "name": "_Test Customer"},
				"Line": [{"Amount": 400, "LinkedTxn": [{"TxnId": "501", "TxnType": "Invoice"}]},
					{"Amount": 50, "LinkedTxn": [{"TxnId": "999", "TxnType": "Invoice"}]}]}],
			"select * from BillPayment ": [{"Id": "9002", "TxnDate": nowdate(), "TotalAmt": 600, "DocNumber": "BDC-1",
				"VendorRef": {"value": "2", "name": "Turnkey CM Ltd"}, "CheckPayment": {"BankAccountRef": {"value": "nope"}},
				"Line": [{"Amount": 600, "LinkedTxn": [{"TxnId": "601", "TxnType": "Bill"}]}]}],
		}
		stats = pull.pull_payments()
		self.assertEqual(stats, {"created": 2, "skipped": 0, "unmatched": 1, "failed": 0})
		self.assertEqual(flt(frappe.db.get_value("Sales Invoice", si.name, "outstanding_amount"), 2), flt(si.grand_total - 400, 2))
		self.assertEqual(flt(frappe.db.get_value("Purchase Invoice", pi.name, "outstanding_amount"), 2), flt(pi.grand_total - 600, 2))
		pe = frappe.get_doc("Payment Entry", {"custom_qbo_id": "Payment:9001:501"})
		self.assertEqual((pe.payment_type, pe.reference_no, pe.docstatus), ("Receive", "WIRE-77", 1))
		# the unknown invoice is parked for review, not dropped
		self.assertTrue(frappe.db.exists("External Transaction", {"external_key": "QuickBooks:Payment:9001"}))
		# the order's cost sheet sees the cash
		self.assertEqual(frappe.get_doc("Order Cost Sheet", so.name).amount_collected, 400)
		# pulling the same payments again creates nothing
		self.assertEqual(pull.pull_payments()["created"], 0)

	def test_history_matching(self):
		so, pi, si = self.flow()
		staging.upsert("QuickBooks", "Invoice", "777", doc_number=si.name, txn_date=nowdate(), party_name="_Test Customer", amount=si.grand_total)
		staging.upsert("QuickBooks", "Bill", "888", doc_number=pi.bill_no, txn_date=nowdate(), party_name="Turnkey CM Ltd.", amount=pi.grand_total)
		staging.upsert("Bill.com", "Bill", "00n01ABC", doc_number=pi.bill_no, txn_date=nowdate(), party_name="TURNKEY CM LTD", amount=pi.grand_total, external_status="PAID")
		staging.upsert("QuickBooks", "Bill", "889", doc_number="NOPE-1", txn_date=nowdate(), party_name="Somebody Else", amount=12.5)
		stats = matching.match_all()
		self.assertEqual(stats, {"matched": 3, "ambiguous": 0, "unmatched": 1})
		self.assertEqual(frappe.db.get_value("Sales Invoice", si.name, "custom_qbo_id"), "Invoice:777")
		self.assertEqual(frappe.db.get_value("Purchase Invoice", pi.name, ["custom_qbo_id", "custom_billcom_id", "custom_billcom_status"]),
			("Bill:888", "00n01ABC", "PAID"))
		# a matched historical invoice is never pushed again
		self.assertEqual(push.push_document("Sales Invoice", si.name).status, "Skipped")
		self.assertEqual(self.qbo.of("Invoice"), [])

	def test_history_loaders(self):
		import os
		import tempfile

		from pronto_costing.migration import billcom, qbo_history
		from pronto_costing.quickbooks import client, oauth  # noqa: F401  (import check)

		self.qbo.queries = {"select * from Bill ": [{"Id": "42", "DocNumber": "INV-9", "TxnDate": "2024-03-01", "DueDate": "2024-03-31",
			"VendorRef": {"value": "7", "name": "Accton"}, "TotalAmt": 1250.5, "Balance": 0, "CurrencyRef": {"value": "USD"}}]}
		self.assertEqual(qbo_history.load(from_date="2024-01-01", entities=["Bill"]), {"Bill": 1})
		self.assertEqual(qbo_history.load(from_date="2024-01-01", entities=["Bill"]), {"Bill": 1})   # reload is an upsert
		rows = frappe.get_all("External Transaction", {"external_key": "QuickBooks:Bill:42"}, ["party_name", "amount", "txn_date", "match_status"])
		self.assertEqual(len(rows), 1)
		self.assertEqual((rows[0].party_name, rows[0].amount, str(rows[0].txn_date), rows[0].match_status), ("Accton", 1250.5, "2024-03-01", "Unmatched"))

		with tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False) as f:
			f.write('Vendor Name,Invoice Number,Invoice Date,Due Date,Amount,Payment Status\n"VVDN Technologies",VV-1001,2024-05-02,2024-06-01,"$12,400.00",Paid\n')
		try:
			self.assertEqual(billcom.load_csv(f.name), 1)
		finally:
			os.unlink(f.name)
		row = frappe.get_all("External Transaction", {"source": "Bill.com", "doc_number": "VV-1001"}, ["party_name", "amount", "external_status"])[0]
		self.assertEqual((row.party_name, row.amount, row.external_status), ("VVDN Technologies", 12400.0, "Paid"))
