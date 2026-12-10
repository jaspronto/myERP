"""Lookups shared by the push, journal and pull code."""

import re

import frappe

from pronto_costing.quickbooks.client import QuickBooksError, qstr


def account_id(settings, erp_account: str, fallback: str | None = None) -> str:
	for row in settings.account_map:
		if row.erpnext_account == erp_account:
			return row.qbo_account_id
	if fallback:
		return fallback
	raise QuickBooksError(f"ERPNext account '{erp_account}' is not mapped to a QuickBooks account (QuickBooks Settings > Account Mapping).")


def erp_account(settings, qbo_account_id: str | None):
	for row in settings.account_map:
		if qbo_account_id and str(row.qbo_account_id) == str(qbo_account_id):
			return row.erpnext_account
	return None


def clean_name(name: str, limit: int = 100) -> str:
	"""QuickBooks names may not contain colons, tabs or newlines."""
	return re.sub(r"\s+", " ", str(name).replace(":", "-")).strip()[:limit]


def _ensure(client, doctype, name, entity, name_field, display, payload):
	existing = frappe.db.get_value(doctype, name, "custom_qbo_id") if doctype else None
	if existing:
		return existing
	found = client.query(f"select Id from {entity} where {name_field} = {qstr(display)}")
	qbo_id = found[0]["Id"] if found else client.create(entity, payload)["Id"]
	if doctype:
		frappe.db.set_value(doctype, name, "custom_qbo_id", qbo_id, update_modified=False)
	return qbo_id


def ensure_customer(client, customer: str) -> str:
	display = clean_name(frappe.db.get_value("Customer", customer, "customer_name") or customer)
	return _ensure(client, "Customer", customer, "Customer", "DisplayName", display,
		{"DisplayName": display, "CompanyName": display})


def ensure_vendor(client, supplier: str) -> str:
	display = clean_name(frappe.db.get_value("Supplier", supplier, "supplier_name") or supplier)
	return _ensure(client, "Supplier", supplier, "Vendor", "DisplayName", display,
		{"DisplayName": display, "CompanyName": display})


def ensure_item(client, settings, item_code: str, income_account: str) -> str:
	"""Sales items live in QuickBooks as non-inventory items: stock is valued in ERPNext and
	reaches QuickBooks only through the daily inventory and COGS journal."""
	name = clean_name(item_code)
	payload = {
		"Name": name, "Sku": str(item_code)[:100], "Type": "NonInventory",
		"IncomeAccountRef": {"value": account_id(settings, income_account, settings.default_qbo_income_account_id)},
	}
	if settings.default_qbo_expense_account_id:
		payload["ExpenseAccountRef"] = {"value": settings.default_qbo_expense_account_id}
	return _ensure(client, "Item", item_code, "Item", "Name", name, payload)


def ensure_charge_item(client, settings, account: str) -> str:
	"""Service item used to put a tax / freight / charge row of a sales invoice on its own account."""
	name = clean_name(f"ERPNext charge - {account}")
	return _ensure(client, None, None, "Item", "Name", name,
		{"Name": name, "Type": "Service", "IncomeAccountRef": {"value": account_id(settings, account)}})
