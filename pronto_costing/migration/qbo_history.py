"""Load QuickBooks Online history into the staging table.

    bench --site <site> execute pronto_costing.migration.qbo_history.load --kwargs "{'from_date': '2019-01-01'}"

Nothing is posted to the ERPNext ledger. Run pronto_costing.migration.matching.match_all afterwards
to link staged invoices and bills to the ERPNext documents that already exist.
"""

import json

import frappe

from pronto_costing.utils import commit

from pronto_costing.migration.staging import upsert
from pronto_costing.quickbooks.client import get_client

ENTITIES = {
	# entity: (party ref field, date filter field)
	"Invoice": "CustomerRef", "CreditMemo": "CustomerRef", "Payment": "CustomerRef", "SalesReceipt": "CustomerRef",
	"Bill": "VendorRef", "VendorCredit": "VendorRef", "BillPayment": "VendorRef", "Purchase": "EntityRef",
	"PurchaseOrder": "VendorRef", "JournalEntry": None, "Deposit": None,
}


def load(from_date="2000-01-01", to_date=None, entities=None):
	client, counts = get_client(), {}
	for entity in entities or ENTITIES:
		where = f"where TxnDate >= '{from_date}'" + (f" and TxnDate <= '{to_date}'" if to_date else "")
		rows = client.query(f"select * from {entity} {where}")
		for txn in rows:
			party_ref = ENTITIES.get(entity)
			upsert("QuickBooks", entity, txn["Id"],
				doc_number=txn.get("DocNumber") or txn.get("PaymentRefNum"),
				txn_date=txn.get("TxnDate"), due_date=txn.get("DueDate"),
				party_name=(txn.get(party_ref) or {}).get("name") if party_ref else None,
				currency=(txn.get("CurrencyRef") or {}).get("value"),
				amount=txn.get("TotalAmt"), balance=txn.get("Balance"),
				raw=json.dumps(txn, default=str))
		counts[entity] = len(rows)
		commit()
	return counts
