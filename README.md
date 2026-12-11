# Pronto Costing

A custom app for **ERPNext v16** (built and tested against ERPNext v16.63.0 / Frappe v16.65.0).
ERPNext itself is not modified, so normal ERPNext upgrades keep working.

It adds two things:

1. **Order-level actual cost accounting** – one *Order Cost Sheet* per Sales Order showing the
   whole chain (order → purchase orders → components sent to the contract manufacturer →
   receipts → supplier bills → delivery → invoice → payment) and the actual cost and margin.
2. **QuickBooks Online integration** – QuickBooks stays the general ledger. ERPNext sends
   invoices, bills and a daily inventory/COGS journal; payments recorded in QuickBooks
   (including Bill.com bill payments) are mirrored back.

## 1. How cost is measured

Actual cost of an order =

| Part | Source |
|---|---|
| Inventory cost of delivered units | Stock ledger value of the Delivery Note lines (the same amount booked to COGS) |
| Drop-shipped lines | Supplier invoice lines of the linked purchase order |
| Direct order expenses | Non-stock Purchase Invoice lines and Journal Entry lines with **Charge to Sales Order** set |

When the delivered item is **batch or serial tracked**, the inventory cost is split back to the
receipts that created those units:

| Category | Meaning |
|---|---|
| Turnkey CM purchase | Finished units bought from a supplier flagged *Is Contract Manufacturer* |
| Pronto-supplied components | Components Pronto bought and the CM consumed (Subcontracting Receipt) |
| CM service charge | The CM's per-unit charge on a consigned build |
| Freight, duty and landed cost | Landed Cost Vouchers and additional costs on receipts |
| Other purchased goods | Goods from suppliers that are not contract manufacturers |
| Valuation difference | Ledger cost minus traced cost, so the sheet always ties to the stock ledger |

Items that are not batch/serial tracked still get the correct total cost, shown as one
*Untraced inventory cost* line.

### What users must do for the trace to work

* Tick **Is Contract Manufacturer** on CM suppliers (Accton, VVDN, ...).
* In **Stock Settings**, tick **Activate Serial / Batch No for Item** (off by default in ERPNext v16).
* Turn on **Has Batch No** or **Has Serial No** on finished goods (and on components whose
  vendor you want to see per order).
* Turnkey build: ordinary Purchase Order to the CM. Fill **Sales Order** on the PO line when
  the purchase is for a specific order (optional for build-to-stock; cost still follows the batch).
* Consigned build: Purchase Order with **Is Subcontracted**, then Subcontracting Order →
  *Send to Subcontractor* stock entry → Subcontracting Receipt (standard ERPNext flow).
* Freight/duty: Landed Cost Voucher against the receipt.
* One-off order costs (NRE, expedite freight): set **Charge to Sales Order** on the Purchase
  Invoice line or Journal Entry line.

### Where to look

* Sales Order → **View → Order Cost Sheet**
* Reports: **Order Profitability** (per order or grouped by customer), **Order to Cash Trace**,
  **Contract Manufacturer Cost by Order**

Sheets refresh in the background whenever a related document is submitted or cancelled, and
nightly. Backfill everything once after loading history:

    bench --site <site> execute pronto_costing.costing.engine.rebuild_all

## 2. QuickBooks Online

| ERPNext | QuickBooks | Direction |
|---|---|---|
| Sales Invoice / return | Invoice / Credit Memo | push on submit |
| Purchase Invoice / return | Bill / Vendor Credit (one line per ERPNext ledger account) | push on submit |
| Stock ledger movement | one Journal Entry per day (`ERP-INV-YYYYMMDD`), updated if the day changes | daily |
| Manual Journal Entry | Journal Entry | optional, off by default |
| Payment Entry | Payment / Bill Payment | **pull** hourly (cash is mastered in QuickBooks / Bill.com) |

Items are created in QuickBooks as *non-inventory* items: inventory quantity and value live in
ERPNext only, and reach QuickBooks through the daily journal.

Setup (QuickBooks Settings):

1. Create an app at developer.intuit.com (scope *Accounting*), add the **Redirect URI** shown
   on the settings page, and paste the Client ID / Secret.
2. **Connect to QuickBooks**, then **Fetch and Map Accounts**; map whatever is left by hand.
   A document whose account is unmapped fails with a clear message in *QuickBooks Sync Log*
   and is retried hourly.
3. Set the **cut-over date** (nothing posted before it is ever pushed) and tick **Enable**.

Bill.com is not called at run time: bills go ERPNext → QuickBooks → Bill.com through Bill.com's
own QuickBooks sync, and its payments come back the same way.

## 3. Loading history

See `deploy/RUNBOOK.md` for the full sequence. In short:

    # QuickBooks history into the staging table (External Transaction)
    bench --site <site> execute pronto_costing.migration.qbo_history.load --kwargs "{'from_date': '2019-01-01'}"
    # Bill.com history: API, or CSV exports
    bench --site <site> execute pronto_costing.migration.billcom.load_api
    bench --site <site> execute pronto_costing.migration.billcom.load_csv --kwargs "{'path': '/tmp/bills.csv'}"
    # link staged records to existing ERPNext invoices
    bench --site <site> execute pronto_costing.migration.matching.match_all

## 4. Tests

    bench --site <test-site> run-tests --app pronto_costing

`test_costing.py` runs the turnkey and consigned flows on real ERPNext documents with perpetual
inventory. `test_quickbooks.py` uses a fake API client: it checks payloads and payment
application, not the live Intuit or Bill.com APIs.

## 5. Known limits

* Product-bundle (packed) items and returns are costed from the ledger but not split by source.
* Sales invoices whose lines do not add up to the grand total (rounding / write-off rows) are
  not sent until an account decision is made; they show as Failed in the sync log.
* Sales tax is sent as separate invoice lines to the mapped liability account, not through
  QuickBooks Automated Sales Tax.
* Pulled payments are applied in the invoice currency; multi-currency payments with a
  different settlement currency need manual entry.
* Editing a document in QuickBooks after it was pushed is not copied back to ERPNext.
