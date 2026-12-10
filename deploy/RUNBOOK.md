# Self-hosting and migration runbook

Not executed end to end by the author: the app and its tests were run on a bare bench
(ERPNext v16.63.0, MariaDB 10.11), not in Docker, and without access to the live Frappe Cloud
site, QuickBooks company or Bill.com account. Rehearse every step on a staging server first.

## A. Server

* Ubuntu 24.04 LTS, 4 vCPU / 16 GB RAM / 200 GB SSD is comfortable for this size of company.
* Docker Engine + compose v2, a DNS name (e.g. erp.example.com) pointing at the server.
* Off-server backups (S3 or similar). ERPNext becomes the system of record for orders,
  inventory and cost, so treat it like the finance system it feeds.

## B. Build the image (official frappe_docker)

1. Put this app in a private Git repository (`git init` is already done in the app folder).
2. On the server:

       git clone https://github.com/frappe/frappe_docker && cd frappe_docker
       cp /path/to/pronto_costing/deploy/apps.json apps.json      # fill in repo URL + token
       docker build --no-cache \
         --build-arg=FRAPPE_PATH=https://github.com/frappe/frappe \
         --build-arg=FRAPPE_BRANCH=version-16 \
         --secret=id=apps_json,src=apps.json \
         --tag=pronto-erp:16 --file=images/layered/Containerfile .

3. Configure and start:

       cp /path/to/pronto_costing/deploy/custom.env.example custom.env   # edit
       docker compose --env-file custom.env -f compose.yaml \
         -f overrides/compose.mariadb.yaml -f overrides/compose.redis.yaml \
         -f overrides/compose.https.yaml config > compose.custom.yaml
       docker compose -p pronto -f compose.custom.yaml up -d

## C. Bring the existing ERPNext site across from Frappe Cloud

The cleanest route is backup → restore → migrate; it keeps every document, attachment and
custom field.

1. Check the Frappe Cloud site's version (Help → About).
   * v15 or v16: restore straight onto this v16 stack; `bench migrate` upgrades the schema.
   * v14 or older: restore onto a temporary bench of the next major version, migrate, back up,
     and repeat until v16. Do not skip major versions.
   * Any other apps installed on the cloud site (HRMS, India Compliance, ...) must be in
     `apps.json` too, or removed from the site before restoring.
2. Frappe Cloud dashboard → site → Backups → *Schedule a backup with files*; download the
   database, public files, private files and site config (it holds the encryption key).
3. Restore:

       docker compose -p pronto exec backend bench new-site erp.example.com \
         --mariadb-user-host-login-scope='%' --db-root-password <DB_PASSWORD> --admin-password <pw>
       docker compose -p pronto cp ./backup backend:/tmp/backup
       docker compose -p pronto exec backend bench --site erp.example.com restore \
         /tmp/backup/<db>.sql.gz --with-public-files /tmp/backup/<public>.tar \
         --with-private-files /tmp/backup/<private>.tar --db-root-password <DB_PASSWORD>
       # copy "encryption_key" from the cloud site_config.json into the new site_config.json
       docker compose -p pronto exec backend bench --site erp.example.com migrate
       docker compose -p pronto exec backend bench --site erp.example.com install-app pronto_costing

4. Reconcile before going further: trial balance, stock balance and open AR/AP on the new
   site must equal the cloud site as of the backup time.

## D. Prepare master data for costing

* Supplier → tick *Is Contract Manufacturer* for each CM.
* Items → batch or serial tracking on finished goods (ERPNext only allows switching this on
  for an item with no stock ledger entries; for existing items create successor item codes or
  plan a stock-zero cut-over).
* Company → perpetual inventory enabled, with Stock Received But Not Billed, Stock
  Adjustment and default inventory accounts set.

## E. QuickBooks

1. QuickBooks Settings → credentials → Connect → Fetch and Map Accounts → finish mapping.
2. Load and match history (links old invoices/bills so they are never re-sent):

       bench --site erp.example.com execute pronto_costing.migration.qbo_history.load --kwargs "{'from_date': '2019-01-01'}"
       bench --site erp.example.com execute pronto_costing.migration.matching.match_all

   Review *External Transaction* filtered on Match Status = Unmatched. Those are QuickBooks
   records with no ERPNext counterpart; they stay in staging and are not posted anywhere.
3. Agree the cut-over date with your accountant (start of a month, after that month is closed
   in QuickBooks). Set it as *Sync Documents Posted On or After*, enable the sync in Sandbox
   first, then switch Environment to Production and reconnect.
4. On the cut-over date, book one opening journal in QuickBooks so its inventory, SRBNB and
   COGS-related balances equal ERPNext's. From then on the daily journal keeps them equal.
5. In QuickBooks, stop anything else that posts inventory or COGS (QuickBooks inventory
   items, manual month-end COGS journals), or the two sources will double count.

## F. Bill.com

    bench --site erp.example.com execute pronto_costing.migration.billcom.load_api      # needs a developer key
    # or export Bills / Payments as CSV from Bill.com:
    bench --site erp.example.com execute pronto_costing.migration.billcom.load_csv --kwargs "{'path': '/tmp/bills.csv', 'txn_type': 'Bill'}"
    bench --site erp.example.com execute pronto_costing.migration.matching.match_all

Matched Purchase Invoices get their Bill.com id and status. Going forward Bill.com keeps
working through its QuickBooks sync; no direct connection is required.

## G. Finish

    bench --site erp.example.com execute pronto_costing.costing.engine.rebuild_all
    bench --site erp.example.com enable-scheduler

Then check three known orders by hand against the Order Cost Sheet before relying on the
margin reports.
