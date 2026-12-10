"""OAuth 2.0 connect flow for QuickBooks Online."""

from urllib.parse import urlencode

import frappe
import requests
from frappe.utils import get_url

from pronto_costing.quickbooks import client as qb

CALLBACK = "/api/method/pronto_costing.quickbooks.oauth.callback"


def redirect_uri():
	return get_url(CALLBACK)


@frappe.whitelist()
def get_authorization_url():
	frappe.only_for(("System Manager", "Accounts Manager"))
	s = qb.get_settings()
	if not (s.client_id and s.get_password("client_secret", raise_exception=False)):
		frappe.throw("Enter the Intuit app Client ID and Client Secret and save first.")
	state = frappe.generate_hash(length=32)
	frappe.db.set_single_value("QuickBooks Settings", {"oauth_state": state, "redirect_uri": redirect_uri()})
	return qb.AUTH_URL + "?" + urlencode({
		"client_id": s.client_id, "response_type": "code", "scope": qb.SCOPE,
		"redirect_uri": redirect_uri(), "state": state,
	})


@frappe.whitelist()
def callback(code=None, state=None, realmId=None, error=None, **kwargs):
	frappe.only_for(("System Manager", "Accounts Manager"))
	s = qb.get_settings()
	if error or not code or not state or state != s.oauth_state:
		frappe.throw(f"QuickBooks authorization failed: {error or 'state mismatch'}")
	r = requests.post(qb.TOKEN_URL, timeout=30,
		headers={"Authorization": qb.basic_auth(s), "Accept": "application/json"},
		data={"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri()})
	if r.status_code != 200:
		frappe.throw(f"QuickBooks token exchange failed ({r.status_code}).")
	s.realm_id = realmId
	s.oauth_state = None
	qb.store_tokens(s, r.json())
	frappe.local.response["type"] = "redirect"
	frappe.local.response["location"] = "/app/quickbooks-settings"


@frappe.whitelist()
def fetch_and_map_accounts():
	"""Read the QuickBooks chart of accounts and map ERPNext ledgers that match by number or name."""
	frappe.only_for(("System Manager", "Accounts Manager"))
	s = qb.get_settings()
	accounts = qb.get_client().query("select * from Account where Active = true")
	by_number = {a["AcctNum"].strip(): a for a in accounts if a.get("AcctNum")}
	by_name = {a["Name"].strip().lower(): a for a in accounts}
	mapped = {row.erpnext_account for row in s.account_map}
	added, unmapped = 0, []
	for acc in frappe.get_all("Account", {"company": s.company, "is_group": 0, "disabled": 0},
			["name", "account_name", "account_number"], order_by="name"):
		if acc.name in mapped:
			continue
		hit = (acc.account_number and by_number.get(acc.account_number.strip())) or by_name.get(acc.account_name.strip().lower())
		if hit:
			s.append("account_map", {"erpnext_account": acc.name, "qbo_account_id": hit["Id"],
				"qbo_account_name": hit.get("FullyQualifiedName") or hit["Name"]})
			added += 1
		else:
			unmapped.append(acc.name)
	s.save()
	return {"quickbooks_accounts": len(accounts), "mapped_now": added, "still_unmapped": unmapped}
