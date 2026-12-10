"""Thin QuickBooks Online Accounting API client (OAuth 2.0, v3 REST)."""

import base64
import json
from urllib.parse import quote

import frappe
import requests
from frappe.utils import add_to_date, get_datetime, now_datetime

API_BASE = {
	"Production": "https://quickbooks.api.intuit.com",
	"Sandbox": "https://sandbox-quickbooks.api.intuit.com",
}
AUTH_URL = "https://appcenter.intuit.com/connect/oauth2"
TOKEN_URL = "https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer"
SCOPE = "com.intuit.quickbooks.accounting"
MINOR_VERSION = "75"
PAGE = 500


class QuickBooksError(Exception):
	pass


def get_settings():
	return frappe.get_single("QuickBooks Settings")


def get_client():
	"""Tests inject a fake through frappe.flags.qbo_client."""
	return frappe.flags.get("qbo_client") or QuickBooksClient()


def qstr(value) -> str:
	"""Quote a string literal for the QuickBooks query language."""
	return "'" + str(value).replace("\\", "\\\\").replace("'", "\\'") + "'"


def basic_auth(settings) -> str:
	raw = f"{settings.client_id}:{settings.get_password('client_secret')}"
	return "Basic " + base64.b64encode(raw.encode()).decode()


def store_tokens(settings, token: dict):
	settings.access_token = token["access_token"]
	settings.refresh_token = token["refresh_token"]
	settings.access_token_expires_at = add_to_date(now_datetime(), seconds=int(token.get("expires_in", 3600)))
	settings.connection_status = "Connected"
	settings.flags.ignore_permissions = True
	settings.save()
	frappe.db.commit()


class QuickBooksClient:
	def __init__(self):
		self.settings = get_settings()
		if not self.settings.realm_id:
			raise QuickBooksError("QuickBooks is not connected. Open QuickBooks Settings and click Connect.")
		self.base = f"{API_BASE[self.settings.environment or 'Sandbox']}/v3/company/{self.settings.realm_id}"

	# -- auth
	def token(self) -> str:
		s = self.settings
		expires = s.access_token_expires_at
		if not expires or get_datetime(expires) <= add_to_date(now_datetime(), minutes=5):
			r = requests.post(TOKEN_URL, timeout=30,
				headers={"Authorization": basic_auth(s), "Accept": "application/json"},
				data={"grant_type": "refresh_token", "refresh_token": s.get_password("refresh_token")})
			if r.status_code != 200:
				frappe.db.set_single_value("QuickBooks Settings", "connection_status", "Reconnect required")
				frappe.db.commit()
				raise QuickBooksError(f"QuickBooks token refresh failed ({r.status_code}). Reconnect in QuickBooks Settings.")
			store_tokens(s, r.json())
			self.settings = s = get_settings()
		return s.get_password("access_token")

	# -- transport
	def request(self, method, path, params=None, body=None):
		params = dict(params or {}, minorversion=MINOR_VERSION)
		headers = {"Authorization": f"Bearer {self.token()}", "Accept": "application/json"}
		if body is not None:
			headers["Content-Type"] = "application/json"
		r = requests.request(method, f"{self.base}/{path}", params=params, headers=headers,
			data=json.dumps(body) if body is not None else None, timeout=60)
		if r.status_code >= 400:
			try:
				errors = r.json().get("Fault", {}).get("Error", [])
				detail = "; ".join(f"{e.get('Message')}: {e.get('Detail')}" for e in errors) or r.text[:500]
			except ValueError:
				detail = r.text[:500]
			raise QuickBooksError(f"QuickBooks {method} {path} failed ({r.status_code}): {detail}")
		return r.json()

	# -- operations
	def query(self, statement: str):
		"""Run a query, following pagination. `statement` must not contain STARTPOSITION / MAXRESULTS."""
		out, start = [], 1
		while True:
			res = self.request("GET", "query", {"query": f"{statement} STARTPOSITION {start} MAXRESULTS {PAGE}"})
			rows = []
			for key, value in (res.get("QueryResponse") or {}).items():
				if isinstance(value, list):
					rows = value
			out.extend(rows)
			if len(rows) < PAGE:
				return out
			start += PAGE

	def get(self, entity: str, qbo_id: str):
		return self.request("GET", f"{entity.lower()}/{quote(str(qbo_id))}")[entity]

	def create(self, entity: str, payload: dict):
		return self.request("POST", entity.lower(), body=payload)[entity]

	def update(self, entity: str, payload: dict):
		"""Full update: payload must carry Id and SyncToken."""
		return self.request("POST", entity.lower(), body=payload)[entity]

	def delete(self, entity: str, qbo_id: str, operation="delete"):
		current = self.get(entity, qbo_id)
		return self.request("POST", entity.lower(), {"operation": operation},
			{"Id": current["Id"], "SyncToken": current["SyncToken"]})
