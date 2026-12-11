"""Order cost engine.

Builds one Order Cost Sheet per Sales Order from submitted ERPNext documents. Nothing here
posts to the ledger: the sheet is a read-only projection that can be rebuilt at any time.

Actual cost of an order =
    stock-ledger cost of the units delivered against it (the same number ERPNext books to COGS)
  + purchase cost of drop-shipped lines
  + non-stock purchase invoice lines and journal lines tagged to the order (direct expenses).

Where the delivered units are batch- or serial-tracked, the ledger cost is decomposed back to
the receipts that created those units: turnkey CM purchases, Pronto-supplied components consumed
by a CM, CM service charges and landed cost. Any gap between that decomposition and the ledger
(FIFO / moving-average effects, revaluations) is shown as its own line, so the sheet always
reconciles to the stock ledger.
"""

from collections import defaultdict

import frappe

from pronto_costing.utils import commit
from frappe.utils import flt, now_datetime

RECEIPT_DOCTYPES = ("Purchase Receipt", "Subcontracting Receipt")

CAT_TURNKEY = "Turnkey CM purchase"
CAT_COMPONENT = "Pronto-supplied components"
CAT_SERVICE = "CM service charge"
CAT_OTHER = "Other purchased goods"
CAT_LANDED = "Freight, duty and landed cost"
CAT_DIRECT = "Direct order expense"
CAT_DROPSHIP = "Drop-ship purchase"
CAT_UNTRACED = "Untraced inventory cost"
CAT_DIFF = "Valuation difference (ledger vs trace)"

SUMMARY_FIELD = {
	CAT_TURNKEY: "cost_turnkey",
	CAT_COMPONENT: "cost_components",
	CAT_SERVICE: "cost_cm_service",
	CAT_OTHER: "cost_other_purchase",
	CAT_DROPSHIP: "cost_other_purchase",
	CAT_LANDED: "cost_landed",
	CAT_DIRECT: "cost_direct_expense",
	CAT_UNTRACED: "cost_untraced",
	CAT_DIFF: "cost_untraced",
}


def _in(values):
	"""SQL IN-list placeholder string for a non-empty sequence."""
	return ", ".join(["%s"] * len(values))


def rebuild(sales_order: str):
	"""Create or refresh the Order Cost Sheet for one Sales Order."""
	docstatus = frappe.db.get_value("Sales Order", sales_order, "docstatus")
	if docstatus != 1:
		if frappe.db.exists("Order Cost Sheet", sales_order):
			frappe.delete_doc("Order Cost Sheet", sales_order, ignore_permissions=True, force=True)
		return None

	data = OrderCostBuilder(sales_order).build()
	if frappe.db.exists("Order Cost Sheet", sales_order):
		sheet = frappe.get_doc("Order Cost Sheet", sales_order)
	else:
		sheet = frappe.new_doc("Order Cost Sheet")
		sheet.sales_order = sales_order
	sheet.update(data["summary"])
	sheet.set("lines", [])
	for line in sorted(data["lines"], key=lambda r: (r["stage"], str(r.get("posting_date") or ""), r.get("reference_name") or "")):
		sheet.append("lines", line)
	sheet.last_built = now_datetime()
	sheet.flags.ignore_permissions = True
	sheet.save()
	return sheet


def rebuild_many(sales_orders):
	for so in set(filter(None, sales_orders)):
		rebuild(so)


def rebuild_recent(days: int = 120):
	"""Scheduled job: refresh sheets for every order that is still open or recently touched."""
	names = frappe.db.sql_list(
		"""select name from `tabSales Order`
		where docstatus = 1 and (status not in ('Completed', 'Closed') or modified >= date_sub(now(), interval %s day))""",
		days,
	)
	for i, name in enumerate(names):
		try:
			rebuild(name)
		except Exception:
			frappe.log_error(title=f"Order Cost Sheet rebuild failed: {name}")
		if i % 50 == 49:
			commit()


def rebuild_all():
	"""One-off backfill, e.g. after restoring historical data."""
	rebuild_recent(days=100000)


class OrderCostBuilder:
	def __init__(self, sales_order: str):
		self.so = frappe.get_doc("Sales Order", sales_order)
		self.rate = flt(self.so.conversion_rate) or 1.0
		self.lines = []
		self.cost = defaultdict(float)
		self.ledger_cogs = 0.0
		self._cm = {}

	# ------------------------------------------------------------------ helpers
	def add(self, stage, category, amount, is_cost=0, **kw):
		amount = flt(amount, 2)
		row = {"stage": stage, "category": category, "amount": amount, "is_cost": is_cost}
		row.update(kw)
		self.lines.append(row)
		if is_cost:
			self.cost[category] += amount

	def is_cm(self, supplier):
		if supplier not in self._cm:
			self._cm[supplier] = bool(
				supplier and frappe.db.get_value("Supplier", supplier, "custom_is_contract_manufacturer")
			)
		return self._cm[supplier]

	# ------------------------------------------------------------------ build
	def build(self):
		so = self.so
		self.add("1 Order", "Sales order", so.base_net_total, posting_date=so.transaction_date,
			reference_doctype="Sales Order", reference_name=so.name, party=so.customer, qty=so.total_qty)

		self.po_items = self.linked_po_items()
		self.purchase_side()
		delivered, unbilled = self.delivery_and_cost()
		invoiced, outstanding, collected = self.invoice_and_cash()
		self.direct_expenses()

		total_cost = sum(self.cost.values())
		margin = delivered - total_cost
		committed = self.open_commitments()
		etc = self.estimate_to_complete()
		projected = flt(so.base_net_total) - total_cost - etc

		summary = {
			"customer": so.customer,
			"customer_po": so.po_no,
			"company": so.company,
			"transaction_date": so.transaction_date,
			"revenue_ordered": flt(so.base_net_total, 2),
			"revenue_delivered": flt(delivered, 2),
			"revenue_invoiced": flt(invoiced, 2),
			"amount_collected": flt(collected, 2),
			"amount_outstanding": flt(outstanding, 2),
			"unbilled_delivered": flt(unbilled, 2),
			"total_actual_cost": flt(total_cost, 2),
			"ledger_cogs": flt(self.ledger_cogs, 2),
			"gross_margin": flt(margin, 2),
			"gross_margin_pct": flt(margin / delivered * 100, 2) if delivered else 0,
			"committed_purchases": flt(committed, 2),
			"est_cost_to_complete": flt(etc, 2),
			"projected_margin": flt(projected, 2),
			"projected_margin_pct": flt(projected / so.base_net_total * 100, 2) if so.base_net_total else 0,
			"flow_status": self.flow_status(delivered, invoiced, outstanding),
		}
		for field in set(SUMMARY_FIELD.values()):
			summary[field] = 0.0
		for category, amount in self.cost.items():
			summary[SUMMARY_FIELD[category]] += flt(amount, 2)
		return {"summary": summary, "lines": self.lines}

	def flow_status(self, delivered, invoiced, outstanding):
		so = self.so
		if so.status == "Closed":
			return "Closed"
		if flt(so.per_delivered) >= 99.99 and flt(so.per_billed) >= 99.99:
			return "Paid" if outstanding < 0.01 else "Invoiced, awaiting payment"
		if delivered:
			return "Delivered, not fully invoiced" if flt(so.per_delivered) >= 99.99 else "Partly delivered"
		if invoiced:
			return "Invoiced, not delivered"
		return "In supply" if self.po_items else "Ordered"

	# ------------------------------------------------------------------ purchasing chain
	def linked_po_items(self):
		return frappe.db.sql(
			"""select poi.name, poi.parent, poi.item_code, poi.qty, poi.stock_qty, poi.received_qty,
				poi.base_net_amount, poi.base_net_rate, poi.conversion_factor, poi.delivered_by_supplier,
				poi.fg_item, poi.sales_order_item,
				po.supplier, po.transaction_date, po.is_subcontracted, po.status
			from `tabPurchase Order Item` poi join `tabPurchase Order` po on po.name = poi.parent
			where poi.sales_order = %s and po.docstatus = 1""",
			self.so.name, as_dict=True,
		)

	def purchase_category(self, supplier, is_subcontracted):
		if is_subcontracted:
			return CAT_SERVICE
		return CAT_TURNKEY if self.is_cm(supplier) else CAT_OTHER

	def purchase_side(self):
		"""Informational lines: what was bought, sent to the CM, received and billed for this order."""
		if not self.po_items:
			return
		by_po = defaultdict(list)
		for r in self.po_items:
			by_po[r.parent].append(r)
		for po, rows in by_po.items():
			h = rows[0]
			self.add("2 Purchase", self.purchase_category(h.supplier, h.is_subcontracted),
				sum(flt(r.base_net_amount) for r in rows), posting_date=h.transaction_date,
				reference_doctype="Purchase Order", reference_name=po, party=h.supplier,
				qty=sum(flt(r.qty) for r in rows), basis="Sales order link",
				remarks="Consigned build: CM service PO" if h.is_subcontracted else None)

		pos = list(by_po)
		poi_names = [r.name for r in self.po_items]

		# components Pronto supplies to the CM
		for r in frappe.db.sql(
			f"""select sco.name, sco.supplier, sco.transaction_date, si.rm_item_code, si.required_qty,
				si.supplied_qty, si.consumed_qty, greatest(ifnull(si.amount, 0), ifnull(si.rate, 0) * si.required_qty) amount
			from `tabSubcontracting Order` sco
			join `tabSubcontracting Order Supplied Item` si on si.parent = sco.name
			where sco.docstatus = 1 and sco.purchase_order in ({_in(pos)})""", pos, as_dict=True):
			self.add("3 Supplied to CM", CAT_COMPONENT, r.amount, posting_date=r.transaction_date,
				reference_doctype="Subcontracting Order", reference_name=r.name, party=r.supplier,
				item_code=r.rm_item_code, qty=r.required_qty, basis="Sales order link",
				remarks=f"Required {flt(r.required_qty):g}, supplied {flt(r.supplied_qty):g}, consumed {flt(r.consumed_qty):g}")

		# receipts
		for r in frappe.db.sql(
			f"""select pr.name, pr.supplier, pr.posting_date, sum(pri.stock_qty) qty,
				sum(pri.base_net_amount) amount, sum(pri.landed_cost_voucher_amount) landed
			from `tabPurchase Receipt Item` pri join `tabPurchase Receipt` pr on pr.name = pri.parent
			where pr.docstatus = 1 and pri.purchase_order_item in ({_in(poi_names)})
			group by pr.name""", poi_names, as_dict=True):
			self.add("4 Receipt", self.purchase_category(r.supplier, 0), r.amount, posting_date=r.posting_date,
				reference_doctype="Purchase Receipt", reference_name=r.name, party=r.supplier, qty=r.qty,
				basis="Sales order link", remarks=f"Landed cost applied: {flt(r.landed, 2):,.2f}" if flt(r.landed) else None)
		for r in frappe.db.sql(
			f"""select scr.name, scr.supplier, scr.posting_date, sum(i.qty) qty, sum(i.amount) amount,
				sum(i.rm_supp_cost) rm_cost, sum(i.service_cost_per_qty * i.qty) service_cost
			from `tabSubcontracting Receipt Item` i join `tabSubcontracting Receipt` scr on scr.name = i.parent
			where scr.docstatus = 1 and i.purchase_order_item in ({_in(poi_names)})
			group by scr.name""", poi_names, as_dict=True):
			self.add("4 Receipt", "Finished goods from CM", r.amount, posting_date=r.posting_date,
				reference_doctype="Subcontracting Receipt", reference_name=r.name, party=r.supplier, qty=r.qty,
				basis="Sales order link",
				remarks=f"Components {flt(r.rm_cost, 2):,.2f} + CM service {flt(r.service_cost, 2):,.2f}")

		# supplier bills
		for r in frappe.db.sql(
			f"""select pi.name, pi.supplier, pi.posting_date, pi.bill_no, sum(pii.base_net_amount) amount,
				pi.outstanding_amount, pi.base_grand_total
			from `tabPurchase Invoice Item` pii join `tabPurchase Invoice` pi on pi.name = pii.parent
			where pi.docstatus = 1 and pii.po_detail in ({_in(poi_names)})
			group by pi.name""", poi_names, as_dict=True):
			paid = "paid" if flt(r.outstanding_amount) < 0.01 else f"open {flt(r.outstanding_amount, 2):,.2f}"
			self.add("5 Supplier Bill", "Supplier bill", r.amount, posting_date=r.posting_date,
				reference_doctype="Purchase Invoice", reference_name=r.name, party=r.supplier,
				basis="Sales order link", remarks=f"Supplier invoice {r.bill_no or '-'}; {paid}")

	def open_commitments(self):
		"""Value of linked purchase order lines not yet received (or, for drop-ship, not yet billed)."""
		# a consigned-build (subcontracted) PO line is received through its Subcontracting Order,
		# not on the PO line itself, so take its received share from there
		sub_lines = [r.name for r in self.po_items if r.is_subcontracted]
		sub_done = {}
		if sub_lines:
			for row in frappe.db.sql(
				f"""select i.purchase_order_item, sum(i.qty) qty, sum(i.received_qty) received
				from `tabSubcontracting Order Item` i join `tabSubcontracting Order` o on o.name = i.parent
				where o.docstatus = 1 and i.purchase_order_item in ({_in(sub_lines)})
				group by i.purchase_order_item""", sub_lines, as_dict=True):
				sub_done[row.purchase_order_item] = min(flt(row.received) / flt(row.qty), 1.0) if flt(row.qty) else 0.0
		total = 0.0
		for r in self.po_items:
			if r.status in ("Closed", "Completed") or not flt(r.qty):
				continue
			if r.is_subcontracted:
				open_share = 1.0 - sub_done.get(r.name, 0.0)
			else:
				open_share = max(flt(r.qty) - flt(r.received_qty), 0) / flt(r.qty)
			total += open_share * flt(r.base_net_amount)
		return total

	def estimate_to_complete(self):
		"""Expected cost of the quantity not yet delivered: linked PO price when there is one,
		otherwise the item's current valuation rate."""
		po_rate = {}
		for r in self.po_items:
			if r.is_subcontracted or not r.sales_order_item or not flt(r.stock_qty):
				continue
			po_rate[r.sales_order_item] = flt(r.base_net_amount) / flt(r.stock_qty)
		total = 0.0
		for d in self.so.items:
			open_qty = (flt(d.qty) - flt(d.delivered_qty)) * flt(d.conversion_factor or 1)
			if open_qty <= 0:
				continue
			unit = po_rate.get(d.name)
			if unit is None:
				unit = flt(frappe.db.get_value("Bin", {"item_code": d.item_code, "warehouse": d.warehouse}, "valuation_rate"))
			if not unit:
				unit = flt(frappe.db.get_value("Item", d.item_code, "valuation_rate")) or flt(
					frappe.db.get_value("Item", d.item_code, "last_purchase_rate"))
			total += open_qty * unit
		return total

	# ------------------------------------------------------------------ delivery and actual cost
	def delivery_and_cost(self):
		so = self.so.name
		rows = frappe.db.sql(
			"""select 'Delivery Note' dt, dn.name parent, dn.posting_date, dni.name, dni.item_code, dni.stock_qty,
				dni.base_net_amount, dni.serial_and_batch_bundle, dni.billed_amt, dn.conversion_rate
			from `tabDelivery Note Item` dni join `tabDelivery Note` dn on dn.name = dni.parent
			where dn.docstatus = 1 and dni.against_sales_order = %s
			union all
			select 'Sales Invoice', si.name, si.posting_date, sii.name, sii.item_code, sii.stock_qty,
				sii.base_net_amount, sii.serial_and_batch_bundle, sii.base_net_amount, 1
			from `tabSales Invoice Item` sii join `tabSales Invoice` si on si.name = sii.parent
			where si.docstatus = 1 and sii.sales_order = %s and ifnull(sii.delivery_note, '') = ''""",
			(so, so), as_dict=True,
		)
		delivered = unbilled = 0.0
		by_doc = defaultdict(lambda: {"amount": 0.0, "qty": 0.0, "date": None, "dt": None})
		for r in rows:
			delivered += flt(r.base_net_amount)
			if r.dt == "Delivery Note":
				unbilled += flt(r.base_net_amount) - flt(r.billed_amt) * flt(r.conversion_rate or 1)
				d = by_doc[r.parent]
				d["amount"] += flt(r.base_net_amount); d["qty"] += flt(r.stock_qty)
				d["date"] = r.posting_date; d["dt"] = r.dt
		for name, d in by_doc.items():
			self.add("6 Delivery", "Delivery", d["amount"], posting_date=d["date"], reference_doctype=d["dt"],
				reference_name=name, party=self.so.customer, qty=d["qty"])

		if rows:
			self.inventory_cost(rows)
		self.dropship_cost()
		return delivered, max(unbilled, 0.0)

	def inventory_cost(self, rows):
		"""Stock-ledger cost of each delivered line, decomposed by batch / serial where possible."""
		names = [r.name for r in rows]
		svd = dict(frappe.db.sql(
			f"""select voucher_detail_no, sum(stock_value_difference) from `tabStock Ledger Entry`
			where is_cancelled = 0 and voucher_detail_no in ({_in(names)}) group by voucher_detail_no""", names))
		for r in rows:
			cogs = -flt(svd.get(r.name))
			if not cogs:
				continue
			self.ledger_cogs += cogs
			# returns are not traced: they simply reverse cost at the ledger value
			traced = self.trace_bundle(r) if r.serial_and_batch_bundle and flt(r.stock_qty) > 0 else 0.0
			common = dict(posting_date=r.posting_date, reference_doctype=r.dt, reference_name=r.parent,
				item_code=r.item_code, qty=r.stock_qty)
			if not traced:
				self.add("9 Cost", CAT_UNTRACED, cogs, is_cost=1, basis="Stock ledger",
					remarks="Return or untracked item: cost taken from the stock ledger without a source split.", **common)
			elif abs(cogs - traced) >= 0.01:
				self.add("9 Cost", CAT_DIFF, cogs - traced, is_cost=1, basis="Stock ledger",
					remarks="Ledger cost of the delivery minus cost traced to source receipts.", **common)

	def trace_bundle(self, row):
		"""Split one delivered line across the receipts that created its batches / serial numbers.
		Returns the total amount traced."""
		entries = frappe.db.sql(
			"""select batch_no, serial_no, abs(qty) qty from `tabSerial and Batch Entry` where parent = %s""",
			row.serial_and_batch_bundle, as_dict=True)
		traced = 0.0
		for e in entries:
			key, col = (e.serial_no, "serial_no") if e.serial_no else (e.batch_no, "batch_no")
			if not key:
				continue
			sources = frappe.db.sql(
				f"""select b.voucher_type, b.voucher_no, b.voucher_detail_no, sum(abs(en.qty)) qty
				from `tabSerial and Batch Entry` en join `tabSerial and Batch Bundle` b on b.name = en.parent
				where en.{col} = %s and b.docstatus = 1 and b.is_cancelled = 0 and b.type_of_transaction = 'Inward'
					and b.voucher_type in ('Purchase Receipt', 'Subcontracting Receipt') and b.item_code = %s
				group by b.voucher_type, b.voucher_no, b.voucher_detail_no""", (key, row.item_code), as_dict=True)
			total_in = sum(flt(s.qty) for s in sources)
			if not total_in:
				continue
			for s in sources:
				share_qty = flt(e.qty) * flt(s.qty) / total_in
				traced += self.cost_from_receipt(s, share_qty, row, "Serial trace" if e.serial_no else f"Batch {key}")
		return traced

	def cost_from_receipt(self, src, qty, row, basis):
		"""Add cost lines for `qty` stock units that came in on receipt line `src`."""
		common = dict(is_cost=1, reference_doctype=src.voucher_type, reference_name=src.voucher_no,
			item_code=row.item_code, qty=qty, basis=basis)
		total = 0.0
		if src.voucher_type == "Purchase Receipt":
			d = frappe.db.get_value("Purchase Receipt Item", src.voucher_detail_no,
				["stock_qty", "base_net_amount", "landed_cost_voucher_amount", "parent"], as_dict=True)
			if not d or not flt(d.stock_qty):
				return 0.0
			supplier, date = frappe.db.get_value("Purchase Receipt", d.parent, ["supplier", "posting_date"])
			buy = qty * flt(d.base_net_amount) / flt(d.stock_qty)
			landed = qty * flt(d.landed_cost_voucher_amount) / flt(d.stock_qty)
			self.add("9 Cost", self.purchase_category(supplier, 0), buy, party=supplier, posting_date=date, **common)
			total += flt(buy, 2)
			if landed:
				self.add("9 Cost", CAT_LANDED, landed, party=supplier, posting_date=date, **common)
				total += flt(landed, 2)
			return total

		d = frappe.db.get_value("Subcontracting Receipt Item", src.voucher_detail_no,
			["qty", "rm_cost_per_qty", "service_cost_per_qty", "additional_cost_per_qty",
			 "landed_cost_voucher_amount", "parent", "name"], as_dict=True)
		if not d or not flt(d.qty):
			return 0.0
		supplier, date = frappe.db.get_value("Subcontracting Receipt", d.parent, ["supplier", "posting_date"])
		parts = [
			(CAT_COMPONENT, qty * flt(d.rm_cost_per_qty), "Components consumed by the CM for this build"),
			(CAT_SERVICE, qty * flt(d.service_cost_per_qty), None),
			(CAT_LANDED, qty * (flt(d.additional_cost_per_qty) + flt(d.landed_cost_voucher_amount) / flt(d.qty)), None),
		]
		for category, amount, remarks in parts:
			if amount:
				self.add("9 Cost", category, amount, party=supplier, posting_date=date, remarks=remarks, **common)
				total += flt(amount, 2)
		# informational breakdown of the components, with their own purchase source where batch-tracked
		share = qty / flt(d.qty)
		for c in frappe.db.sql(
			"""select rm_item_code, consumed_qty, amount, serial_and_batch_bundle
			from `tabSubcontracting Receipt Supplied Item` where parent = %s and reference_name = %s""",
			(d.parent, d.name), as_dict=True):
			self.add("3 Supplied to CM", "Component consumed", flt(c.amount) * share, posting_date=date,
				reference_doctype="Subcontracting Receipt", reference_name=d.parent, party=supplier,
				item_code=c.rm_item_code, qty=flt(c.consumed_qty) * share, basis=basis,
				remarks=self.component_source(c))
		return total

	def component_source(self, comp):
		"""Where a consumed component was bought, when it is batch / serial tracked."""
		if not comp.serial_and_batch_bundle:
			return "Component source not traceable (item not batch or serial tracked)"
		src = frappe.db.sql(
			"""select distinct pr.supplier, pr.name
			from `tabSerial and Batch Entry` used
			join `tabSerial and Batch Entry` en on (en.batch_no = used.batch_no and used.batch_no is not null)
				or (en.serial_no = used.serial_no and used.serial_no is not null)
			join `tabSerial and Batch Bundle` b on b.name = en.parent
			join `tabPurchase Receipt` pr on pr.name = b.voucher_no
			where used.parent = %s and b.voucher_type = 'Purchase Receipt' and b.type_of_transaction = 'Inward'
				and b.docstatus = 1 and b.is_cancelled = 0 and b.item_code = %s""",
			(comp.serial_and_batch_bundle, comp.rm_item_code))
		return "Bought from " + "; ".join(f"{s[0]} ({s[1]})" for s in src) if src else "Component source not found"

	def dropship_cost(self):
		names = [r.name for r in self.po_items if r.delivered_by_supplier]
		if not names:
			return
		for r in frappe.db.sql(
			f"""select pi.name, pi.supplier, pi.posting_date, pii.item_code, sum(pii.stock_qty) qty,
				sum(pii.base_net_amount) amount
			from `tabPurchase Invoice Item` pii join `tabPurchase Invoice` pi on pi.name = pii.parent
			where pi.docstatus = 1 and pii.po_detail in ({_in(names)}) group by pi.name, pii.item_code""",
			names, as_dict=True):
			self.add("9 Cost", CAT_DROPSHIP, r.amount, is_cost=1, posting_date=r.posting_date,
				reference_doctype="Purchase Invoice", reference_name=r.name, party=r.supplier,
				item_code=r.item_code, qty=r.qty, basis="Sales order link")

	# ------------------------------------------------------------------ invoices and cash
	def invoice_and_cash(self):
		so = self.so.name
		invoices = frappe.db.sql(
			"""select si.name, si.posting_date, si.base_net_total, si.base_grand_total, si.outstanding_amount,
				si.conversion_rate, sum(sii.base_net_amount) so_amount
			from `tabSales Invoice Item` sii join `tabSales Invoice` si on si.name = sii.parent
			where si.docstatus = 1 and sii.sales_order = %s group by si.name""", so, as_dict=True)
		invoiced = outstanding = collected = 0.0
		share_of = {}
		for inv in invoices:
			share = flt(inv.so_amount) / flt(inv.base_net_total) if flt(inv.base_net_total) else 1.0
			share_of[inv.name] = (share, flt(inv.conversion_rate) or 1.0)
			open_amt = flt(inv.outstanding_amount) * (flt(inv.conversion_rate) or 1.0) * share
			invoiced += flt(inv.so_amount)
			outstanding += open_amt
			collected += flt(inv.base_grand_total) * share - open_amt
			self.add("7 Invoice", "Sales invoice", inv.so_amount, posting_date=inv.posting_date,
				reference_doctype="Sales Invoice", reference_name=inv.name, party=self.so.customer,
				remarks=f"Open receivable {open_amt:,.2f}" if open_amt >= 0.01 else "Paid in full")

		refs = [so] + list(share_of)
		for p in frappe.db.sql(
			f"""select pe.name, pe.posting_date, pe.reference_no, per.reference_doctype, per.reference_name,
				sum(per.allocated_amount) allocated
			from `tabPayment Entry Reference` per join `tabPayment Entry` pe on pe.name = per.parent
			where pe.docstatus = 1 and per.reference_name in ({_in(refs)})
				and per.reference_doctype in ('Sales Invoice', 'Sales Order')
			group by pe.name, per.reference_doctype, per.reference_name""", refs, as_dict=True):
			share, rate = share_of.get(p.reference_name, (1.0, self.rate))
			self.add("8 Payment", "Customer payment" if p.reference_doctype == "Sales Invoice" else "Customer advance",
				flt(p.allocated) * rate * share, posting_date=p.posting_date, reference_doctype="Payment Entry",
				reference_name=p.name, party=self.so.customer,
				remarks=f"Against {p.reference_name}; ref {p.reference_no or '-'}")

		# advances received against the order that have not yet been applied to an invoice
		applied = 0.0
		if share_of:
			applied = flt(frappe.db.sql(
				f"""select sum(allocated_amount) from `tabSales Invoice Advance`
				where parent in ({_in(list(share_of))})""", list(share_of))[0][0])
		collected += max(flt(self.so.advance_paid) - applied, 0.0) * self.rate
		return invoiced, outstanding, collected

	# ------------------------------------------------------------------ direct expenses
	def direct_expenses(self):
		so = self.so.name
		# service lines of consigned-build POs are already inside the receipt valuation (CM service charge)
		poi = [r.name for r in self.po_items if not r.is_subcontracted] or [""]
		for r in frappe.db.sql(
			f"""select pi.name, pi.supplier, pi.posting_date, pii.item_code, pii.item_name,
				sum(pii.base_net_amount) amount
			from `tabPurchase Invoice Item` pii
			join `tabPurchase Invoice` pi on pi.name = pii.parent
			left join `tabItem` it on it.name = pii.item_code
			where pi.docstatus = 1 and ifnull(it.is_stock_item, 0) = 0 and ifnull(pii.is_fixed_asset, 0) = 0
				and (pii.custom_sales_order = %s or pii.po_detail in ({_in(poi)}))
			group by pi.name, pii.item_code, pii.item_name""", [so, *poi], as_dict=True):
			self.add("9 Cost", CAT_DIRECT, r.amount, is_cost=1, posting_date=r.posting_date,
				reference_doctype="Purchase Invoice", reference_name=r.name, party=r.supplier,
				item_code=r.item_code, remarks=r.item_name, basis="Sales order link")
		for r in frappe.db.sql(
			"""select je.name, je.posting_date, jea.account, sum(jea.debit - jea.credit) amount, je.user_remark
			from `tabJournal Entry Account` jea
			join `tabJournal Entry` je on je.name = jea.parent
			join `tabAccount` a on a.name = jea.account
			where je.docstatus = 1 and jea.custom_sales_order = %s and a.root_type = 'Expense'
			group by je.name, jea.account""", so, as_dict=True):
			self.add("9 Cost", CAT_DIRECT, r.amount, is_cost=1, posting_date=r.posting_date,
				reference_doctype="Journal Entry", reference_name=r.name,
				remarks=f"{r.account}: {r.user_remark or ''}".strip(": "), basis="Sales order link")
