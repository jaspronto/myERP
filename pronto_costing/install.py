import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

QBO_ID = dict(fieldtype="Data", label="QuickBooks ID", read_only=1, no_copy=1, print_hide=1, allow_on_submit=1)
SO_LINK = dict(fieldname="custom_sales_order", fieldtype="Link", options="Sales Order", label="Charge to Sales Order",
	description="Tags this line as a direct cost of a customer order (Order Cost Sheet).", allow_on_submit=1)

CUSTOM_FIELDS = {
	"Supplier": [
		dict(fieldname="custom_is_contract_manufacturer", fieldtype="Check", label="Is Contract Manufacturer",
			insert_after="supplier_group"),
		dict(fieldname="custom_qbo_id", insert_after="custom_is_contract_manufacturer", **QBO_ID),
	],
	"Customer": [dict(fieldname="custom_qbo_id", insert_after="customer_group", **QBO_ID)],
	"Item": [dict(fieldname="custom_qbo_id", insert_after="item_group", **QBO_ID)],
	"Sales Invoice": [dict(fieldname="custom_qbo_id", insert_after="remarks", **QBO_ID)],
	"Purchase Invoice": [
		dict(fieldname="custom_qbo_id", insert_after="remarks", **QBO_ID),
		dict(fieldname="custom_billcom_id", fieldtype="Data", label="Bill.com ID", read_only=1, no_copy=1,
			print_hide=1, allow_on_submit=1, insert_after="custom_qbo_id"),
		dict(fieldname="custom_billcom_status", fieldtype="Data", label="Bill.com Status", read_only=1, no_copy=1,
			print_hide=1, allow_on_submit=1, insert_after="custom_billcom_id"),
	],
	"Payment Entry": [dict(fieldname="custom_qbo_id", insert_after="remarks", unique=1, **QBO_ID)],
	"Journal Entry": [dict(fieldname="custom_qbo_id", insert_after="user_remark", **QBO_ID)],
	"Purchase Invoice Item": [dict(insert_after="project", **SO_LINK)],
	"Journal Entry Account": [dict(insert_after="project", **SO_LINK)],
}


def after_install():
	create_custom_fields(CUSTOM_FIELDS, update=True)


def after_migrate():
	create_custom_fields(CUSTOM_FIELDS, update=True)
