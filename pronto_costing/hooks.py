app_name = "pronto_costing"
app_title = "Pronto Costing"
app_publisher = "Pronto Networks"
app_description = "Order-level actual cost accounting and QuickBooks Online integration for ERPNext"
app_email = ""
app_license = "GPL-3.0"
required_apps = ["erpnext"]

after_install = "pronto_costing.install.after_install"
after_migrate = "pronto_costing.install.after_migrate"

doctype_js = {"Sales Order": "public/js/sales_order.js"}

_COSTING = "pronto_costing.costing.triggers.on_change"
_QBO = "pronto_costing.quickbooks.push.on_submit"
_QBO_CANCEL = "pronto_costing.quickbooks.push.on_cancel"

doc_events = {
	dt: {"on_submit": [_COSTING], "on_cancel": [_COSTING], "on_update_after_submit": [_COSTING]}
	for dt in (
		"Sales Order", "Purchase Order", "Purchase Receipt", "Subcontracting Order", "Subcontracting Receipt",
		"Stock Entry", "Landed Cost Voucher", "Delivery Note", "Payment Entry", "Journal Entry",
	)
}
for _dt in ("Sales Invoice", "Purchase Invoice"):
	doc_events[_dt] = {
		"on_submit": [_COSTING, _QBO],
		"on_cancel": [_COSTING, _QBO_CANCEL],
		"on_update_after_submit": [_COSTING],
	}
doc_events["Journal Entry"]["on_submit"] = [_COSTING, _QBO]
doc_events["Journal Entry"]["on_cancel"] = [_COSTING, _QBO_CANCEL]

scheduler_events = {
	"daily": [
		"pronto_costing.costing.engine.rebuild_recent",
		"pronto_costing.quickbooks.journal.post_pending_days",
	],
	"hourly": [
		"pronto_costing.quickbooks.pull.pull_payments",
		"pronto_costing.quickbooks.push.retry_failed",
	],
}
