"""End-to-end checks of the order cost engine on real ERPNext documents.

Two flows, matching how Pronto buys:
  A. Turnkey:   CM buys the parts, Pronto buys finished units (PO -> receipt -> landed cost -> delivery).
  B. Consigned: Pronto buys components, ships them to the CM, pays a service charge per unit
                (component receipt -> subcontract PO -> subcontracting order -> transfer -> receipt -> delivery).
"""

import frappe
from erpnext.tests.utils import ERPNextTestSuite  # importing this bootstraps ERPNext's _Test master data
from frappe.utils import add_days, flt, nowdate

from pronto_costing.costing.engine import rebuild

COMPANY = "_Test Company"
WH = "_Test Warehouse - _TC"
CM_WH = "_Test Warehouse 1 - _TC"


def enable_perpetual_inventory():
	"""Perpetual inventory with the standard clearing accounts, as a production company would run."""
	frappe.db.set_value("Company", COMPANY, {
		"enable_perpetual_inventory": 1,
		"default_inventory_account": "Stock In Hand - _TC",
		"stock_received_but_not_billed": "Stock Received But Not Billed - _TC",
		"stock_adjustment_account": "Stock Adjustment - _TC",
	})
	frappe.local.enable_perpetual_inventory = {COMPANY: 1}   # ERPNext caches this flag per process
	frappe.clear_document_cache("Company", COMPANY)


def make_item(code, **props):
	if frappe.db.exists("Item", code):
		return frappe.get_doc("Item", code)
	doc = frappe.get_doc({"doctype": "Item", "item_code": code, "item_name": code, "item_group": frappe.db.get_value("Item Group", {"is_group": 0}),
		"stock_uom": "Nos", "is_stock_item": 1, "valuation_method": "FIFO", **props})
	if props.get("has_batch_no"):
		doc.create_new_batch = 1
		doc.batch_number_series = code + "-B.#####"
	doc.insert()
	return doc


def make_supplier(name, is_cm=0):
	if not frappe.db.exists("Supplier", name):
		frappe.get_doc({"doctype": "Supplier", "supplier_name": name, "supplier_group": frappe.db.get_value("Supplier Group", {"is_group": 0}) or frappe.db.get_value("Supplier Group", {}),
			"custom_is_contract_manufacturer": is_cm}).insert()
	return name


def make_so(item, qty, rate):
	so = frappe.get_doc({"doctype": "Sales Order", "company": COMPANY, "customer": "_Test Customer", "currency": "INR",
		"transaction_date": nowdate(), "delivery_date": add_days(nowdate(), 10), "po_no": "CUST-PO-" + frappe.generate_hash(length=6),
		"items": [{"item_code": item, "qty": qty, "rate": rate, "warehouse": WH}]})
	so.insert(); so.submit()
	return so


def make_po(supplier, rows, **header):
	po = frappe.get_doc({"doctype": "Purchase Order", "company": COMPANY, "supplier": supplier, "currency": "INR",
		"schedule_date": add_days(nowdate(), 5), "items": [dict(warehouse=WH, schedule_date=add_days(nowdate(), 5), **r) for r in rows],
		**header})
	po.insert(); po.submit()
	return po


def receive(po):
	from erpnext.buying.doctype.purchase_order.purchase_order import make_purchase_receipt
	pr = make_purchase_receipt(po.name)
	pr.insert(); pr.submit()
	return pr


def bill(po):
	from erpnext.buying.doctype.purchase_order.purchase_order import make_purchase_invoice
	pi = make_purchase_invoice(po.name)
	pi.bill_no = "SUP-" + po.name
	pi.insert(); pi.submit()
	return pi


def deliver(so, qty=None):
	from erpnext.selling.doctype.sales_order.sales_order import make_delivery_note
	dn = make_delivery_note(so.name)
	if qty:
		dn.items[0].qty = qty
	dn.insert(); dn.submit()
	return dn


def invoice(dn):
	from erpnext.stock.doctype.delivery_note.delivery_note import make_sales_invoice
	si = make_sales_invoice(dn.name)
	si.insert(); si.submit()
	return si


def sheet(so):
	return rebuild(so.name)


def cost_by_category(s):
	out = {}
	for line in s.lines:
		if line.is_cost:
			out[line.category] = flt(out.get(line.category, 0) + line.amount, 2)
	return out


class TestOrderCosting(ERPNextTestSuite):
	def setUp(self):
		enable_perpetual_inventory()

	def test_turnkey_flow(self):
		cm = make_supplier("Turnkey CM Ltd", is_cm=1)
		make_item("TK-ROUTER", has_batch_no=1)
		so = make_so("TK-ROUTER", 10, 100)

		po = make_po(cm, [{"item_code": "TK-ROUTER", "qty": 10, "rate": 60, "sales_order": so.name,
			"sales_order_item": so.items[0].name}])
		s = sheet(so)
		self.assertEqual(s.flow_status, "In supply")
		self.assertEqual(s.committed_purchases, 600)
		self.assertEqual(s.est_cost_to_complete, 600)   # linked PO price
		self.assertEqual(s.projected_margin, 400)

		pr = receive(po)
		lcv = frappe.get_doc({"doctype": "Landed Cost Voucher", "company": COMPANY, "distribute_charges_based_on": "Qty",
			"purchase_receipts": [{"receipt_document_type": "Purchase Receipt", "receipt_document": pr.name,
				"supplier": cm, "grand_total": pr.grand_total}],
			"taxes": [{"description": "Ocean freight and duty", "expense_account": "Expenses Included In Valuation - _TC", "amount": 50}]})
		lcv.get_items_from_purchase_receipts()
		lcv.insert(); lcv.submit()
		bill(po)

		dn = deliver(so)
		si = invoice(dn)
		from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry
		pe = get_payment_entry("Sales Invoice", si.name, party_amount=400)
		pe.reference_no = "WIRE-1"; pe.reference_date = nowdate()
		pe.insert(); pe.submit()

		s = sheet(so)
		self.assertEqual(cost_by_category(s), {"Turnkey CM purchase": 600, "Freight, duty and landed cost": 50})
		self.assertEqual(s.cost_turnkey, 600)
		self.assertEqual(s.cost_landed, 50)
		self.assertEqual(s.total_actual_cost, 650)
		self.assertEqual(s.ledger_cogs, 650)            # reconciles to the stock ledger
		self.assertEqual(s.revenue_delivered, 1000)
		self.assertEqual(s.gross_margin, 350)
		self.assertEqual(s.gross_margin_pct, 35)
		self.assertEqual(s.revenue_invoiced, 1000)
		self.assertEqual(s.amount_collected, 400)
		self.assertEqual(s.amount_outstanding, flt(si.grand_total - 400, 2))   # receivable includes any sales tax
		self.assertEqual(s.committed_purchases, 0)
		self.assertEqual(s.est_cost_to_complete, 0)
		self.assertEqual(s.flow_status, "Invoiced, awaiting payment")
		stages = {line.stage for line in s.lines}
		self.assertTrue({"1 Order", "2 Purchase", "4 Receipt", "5 Supplier Bill", "6 Delivery", "7 Invoice", "8 Payment", "9 Cost"} <= stages)

		# cancelling the delivery removes the cost again (doc event path)
		frappe.flags.costing_sync = True
		try:
			pe.cancel(); si.reload(); si.cancel(); dn.reload(); dn.cancel()
		finally:
			frappe.flags.costing_sync = False
		s = frappe.get_doc("Order Cost Sheet", so.name)
		self.assertEqual(s.total_actual_cost, 0)
		self.assertEqual(s.revenue_delivered, 0)

	def test_consigned_flow(self):
		from erpnext.buying.doctype.purchase_order.purchase_order import make_subcontracting_order
		from erpnext.controllers.subcontracting_controller import make_rm_stock_entry
		from erpnext.subcontracting.doctype.subcontracting_order.subcontracting_order import make_subcontracting_receipt

		cm = make_supplier("Consigned CM Ltd", is_cm=1)
		vendor = make_supplier("Modem Vendor Inc")
		make_item("CS-MODEM", has_batch_no=1)
		make_item("CS-CHIP")
		make_item("CS-ROUTER", has_batch_no=1, is_sub_contracted_item=1)
		make_item("CS-ASSEMBLY-SERVICE", is_stock_item=0)
		make_item("CS-EXPEDITE-FREIGHT", is_stock_item=0)
		if not frappe.db.exists("BOM", {"item": "CS-ROUTER", "docstatus": 1}):
			bom = frappe.get_doc({"doctype": "BOM", "item": "CS-ROUTER", "company": COMPANY, "quantity": 1, "currency": "INR",
				"is_active": 1, "is_default": 1,
				"items": [{"item_code": "CS-MODEM", "qty": 1, "rate": 20}, {"item_code": "CS-CHIP", "qty": 2, "rate": 5}]})
			bom.insert(); bom.submit()
		if not frappe.db.exists("Subcontracting BOM", {"finished_good": "CS-ROUTER"}):
			frappe.get_doc({"doctype": "Subcontracting BOM", "finished_good": "CS-ROUTER", "finished_good_qty": 1,
				"service_item": "CS-ASSEMBLY-SERVICE", "service_item_qty": 1, "is_active": 1}).insert()

		so = make_so("CS-ROUTER", 10, 120)

		# Pronto buys the components (tagged to the order)
		comp_po = make_po(vendor, [
			{"item_code": "CS-MODEM", "qty": 10, "rate": 20, "sales_order": so.name},
			{"item_code": "CS-CHIP", "qty": 20, "rate": 5, "sales_order": so.name}])
		receive(comp_po)

		# service PO to the CM, then subcontracting order, transfer of components, receipt of finished goods
		po = make_po(cm, [{"item_code": "CS-ASSEMBLY-SERVICE", "qty": 10, "rate": 15, "fg_item": "CS-ROUTER",
			"fg_item_qty": 10, "sales_order": so.name}], is_subcontracted=1, supplier_warehouse=CM_WH)
		sco = make_subcontracting_order(po.name)
		sco.insert(); sco.submit()
		self.assertEqual(sheet(so).flow_status, "In supply")

		ste = frappe.get_doc(make_rm_stock_entry(sco.name))
		ste.insert(); ste.submit()
		scr = make_subcontracting_receipt(sco.name)
		scr.insert(); scr.submit()
		self.assertEqual(flt(scr.items[0].rate, 2), 45)   # 20 modem + 2 x 5 chips + 15 service

		bill(po)   # CM service invoice: must not be counted a second time
		pi = frappe.get_doc({"doctype": "Purchase Invoice", "company": COMPANY, "supplier": vendor, "currency": "INR",
			"posting_date": nowdate(), "bill_no": "EXP-1",
			"items": [{"item_code": "CS-EXPEDITE-FREIGHT", "qty": 1, "rate": 30, "custom_sales_order": so.name,
				"expense_account": "_Test Account Cost for Goods Sold - _TC"}]})
		pi.insert(); pi.submit()

		deliver(so, qty=6)
		s = sheet(so)
		self.assertEqual(cost_by_category(s), {
			"Pronto-supplied components": 180,   # 6 x (20 + 10)
			"CM service charge": 90,             # 6 x 15
			"Direct order expense": 30,
		})
		self.assertEqual(s.ledger_cogs, 270)
		self.assertEqual(s.total_actual_cost, 300)
		self.assertEqual(s.revenue_delivered, 720)
		self.assertEqual(s.gross_margin, 420)
		self.assertEqual(s.unbilled_delivered, 720)
		self.assertEqual(s.est_cost_to_complete, 180)    # 4 units left at 45 valuation
		self.assertEqual(s.committed_purchases, 0)       # components and CM build fully received
		self.assertEqual(s.projected_margin, 1200 - 300 - 180)
		self.assertEqual(s.flow_status, "Partly delivered")

		consumed = {line.item_code: line for line in s.lines if line.category == "Component consumed"}
		self.assertEqual(flt(consumed["CS-MODEM"].qty), 6)
		self.assertEqual(flt(consumed["CS-CHIP"].qty), 12)
		self.assertIn("Modem Vendor Inc", consumed["CS-MODEM"].remarks)   # batch-tracked component traced to its vendor

		# reports run and agree with the sheet
		from pronto_costing.pronto_costing.report.contract_manufacturer_cost_by_order.contract_manufacturer_cost_by_order import execute as cm_report
		from pronto_costing.pronto_costing.report.order_profitability.order_profitability import execute as profit
		from pronto_costing.pronto_costing.report.order_to_cash_trace.order_to_cash_trace import execute as trace
		rows = [r for r in cm_report({"supplier": cm})[1] if r.sales_order == so.name]
		self.assertEqual((rows[0].components, rows[0].service, rows[0].total), (180, 90, 270))
		prow = [r for r in profit({"customer": "_Test Customer"})[1] if r.sales_order == so.name][0]
		self.assertEqual(prow.gross_margin, 420)
		self.assertTrue(trace({"sales_order": so.name})[1])
