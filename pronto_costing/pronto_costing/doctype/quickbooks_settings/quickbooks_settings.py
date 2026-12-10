import frappe
from frappe.model.document import Document


class QuickBooksSettings(Document):
	def validate(self):
		from pronto_costing.quickbooks.oauth import redirect_uri

		self.redirect_uri = redirect_uri()
		if self.enabled and not (self.company and self.sync_start_date):
			frappe.throw("Set the ERPNext Company and the sync start (cut-over) date before enabling the sync.")
		seen = set()
		for row in self.account_map:
			if row.erpnext_account in seen:
				frappe.throw(f"Account {row.erpnext_account} is mapped twice.")
			seen.add(row.erpnext_account)


@frappe.whitelist()
def sync_now():
	frappe.only_for(("System Manager", "Accounts Manager"))
	from pronto_costing.quickbooks import journal, pull, push

	push.retry_failed()
	return {"journal": journal.post_pending_days(), "payments": pull.pull_payments()}
