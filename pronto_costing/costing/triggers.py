"""Work out which Sales Orders a submitted / cancelled document touches and refresh their cost sheets."""

import frappe

from pronto_costing.costing import engine


def _so_from_po_items(names):
	names = [n for n in names if n]
	if not names:
		return []
	return frappe.db.sql_list(
		f"select distinct sales_order from `tabPurchase Order Item` where name in ({engine._in(names)}) and ifnull(sales_order, '') != ''",
		names)


def _so_from_pos(names):
	names = [n for n in names if n]
	if not names:
		return []
	return frappe.db.sql_list(
		f"select distinct sales_order from `tabPurchase Order Item` where parent in ({engine._in(names)}) and ifnull(sales_order, '') != ''",
		names)


def _so_from_receipt(doctype, name):
	"""Orders that received deliveries of the batches / serials created by a receipt (cost may have changed)."""
	return frappe.db.sql_list(
		"""select distinct dni.against_sales_order
		from `tabSerial and Batch Bundle` inb
		join `tabSerial and Batch Entry` ine on ine.parent = inb.name
		join `tabSerial and Batch Entry` oute on (oute.batch_no = ine.batch_no and ine.batch_no is not null)
			or (oute.serial_no = ine.serial_no and ine.serial_no is not null)
		join `tabSerial and Batch Bundle` outb on outb.name = oute.parent and outb.voucher_type = 'Delivery Note'
			and outb.is_cancelled = 0
		join `tabDelivery Note Item` dni on dni.name = outb.voucher_detail_no
		where inb.voucher_type = %s and inb.voucher_no = %s and ifnull(dni.against_sales_order, '') != ''""",
		(doctype, name))


def affected_sales_orders(doc):
	dt, out = doc.doctype, set()
	items = doc.get("items") or []
	if dt == "Sales Order":
		out.add(doc.name)
	elif dt == "Purchase Order":
		out.update(d.sales_order for d in items)
	elif dt == "Purchase Receipt":
		out.update(d.sales_order for d in items)
		out.update(_so_from_po_items([d.purchase_order_item for d in items]))
		out.update(_so_from_receipt(dt, doc.name))
	elif dt == "Subcontracting Receipt":
		out.update(_so_from_po_items([d.purchase_order_item for d in items]))
		out.update(_so_from_receipt(dt, doc.name))
	elif dt == "Subcontracting Order":
		out.update(_so_from_pos([doc.purchase_order]))
	elif dt == "Stock Entry":
		out.update(_so_from_pos([doc.get("purchase_order")]))
		if doc.get("subcontracting_order"):
			out.update(_so_from_pos([frappe.db.get_value("Subcontracting Order", doc.subcontracting_order, "purchase_order")]))
	elif dt == "Purchase Invoice":
		out.update(d.get("custom_sales_order") for d in items)
		out.update(_so_from_po_items([d.po_detail for d in items]))
	elif dt == "Landed Cost Voucher":
		for r in doc.get("purchase_receipts") or []:
			rdoc = frappe.get_doc(r.receipt_document_type, r.receipt_document)
			if r.receipt_document_type == "Purchase Receipt":
				out.update(d.sales_order for d in rdoc.items)
			out.update(_so_from_po_items([d.get("purchase_order_item") for d in rdoc.items]))
			out.update(_so_from_receipt(r.receipt_document_type, r.receipt_document))
	elif dt == "Delivery Note":
		out.update(d.against_sales_order for d in items)
	elif dt == "Sales Invoice":
		out.update(d.sales_order for d in items)
	elif dt == "Payment Entry":
		for r in doc.get("references") or []:
			if r.reference_doctype == "Sales Order":
				out.add(r.reference_name)
			elif r.reference_doctype == "Sales Invoice":
				out.update(frappe.db.sql_list(
					"select distinct sales_order from `tabSales Invoice Item` where parent = %s", r.reference_name))
	elif dt == "Journal Entry":
		out.update(d.get("custom_sales_order") for d in doc.get("accounts") or [])
	return {so for so in out if so}


def on_change(doc, method=None):
	"""doc_events hook for on_submit / on_cancel / on_update_after_submit."""
	if frappe.flags.in_install or frappe.flags.in_migrate or frappe.flags.in_patch:
		return
	try:
		orders = affected_sales_orders(doc)
	except Exception:
		frappe.log_error(title=f"Order cost trigger failed for {doc.doctype} {doc.name}")
		return
	for so in orders:
		if getattr(frappe, "in_test", False) or frappe.flags.costing_sync:
			engine.rebuild(so)
		else:
			frappe.enqueue(engine.rebuild, queue="short", sales_order=so, enqueue_after_commit=True,
				deduplicate=True, job_id=f"order_cost_sheet::{so}")
