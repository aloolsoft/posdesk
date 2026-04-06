"""
pharma/api/pos_controller.py

Whitelisted API methods called exclusively by pharma_pos.js.
All sale submission logic is atomic — any failure rolls back everything.
"""

import frappe
from frappe import _
from frappe.utils import flt, today, now_datetime, nowtime
import json

from pharma.utils.common import get_settings, get_tax_rate, round_currency
from pharma.utils.stock import (
    validate_stock_available,
    validate_batch_expiry,
    validate_batch_belongs_to_drug,
)
from pharma.utils.validators import (
    validate_prescription_validity,
    validate_discount_authorisation,
    validate_rx_required_for_controlled,
)

@frappe.whitelist()
def get_pos_settings():
    """
    Return Pharma POS Settings as a plain dict so the React app
    can load them in one call via useFrappePostCall / call.post().
    
    Whitelisted so frappe-react-sdk can call it without authentication tricks.
    """
    settings = frappe.get_single("Pharma POS Settings")
    return {
        "default_warehouse":      settings.default_warehouse or "",
        "tax_rate":               float(settings.tax_rate or 16),
        "enable_rx_enforcement":  bool(settings.enable_rx_enforcement),
        "allow_discount":         bool(settings.allow_discount),
        "max_discount_pct":       float(settings.max_discount_pct or 100),
        "scanner_threshold_ms":   int(settings.scanner_threshold_ms or 300),
        "receipt_header":         settings.receipt_header or "Pharmacy Receipt",
        "receipt_footer":         settings.receipt_footer or "Thank you",
        "currency":               frappe.defaults.get_global_default("currency") or "ETB",
    }

# ── Sale Submission ───────────────────────────────────────────────────────────

@frappe.whitelist()
def submit_sale(items, payment_mode, tendered=0, rx_ref=None,
                warehouse=None, cashier=None, discount_pct=0,
                mpesa_code=None, insurance_ref=None):
    """
    Create POS Sale atomically.
    On success: stock_controller and finance_controller fire via hooks.
    On any error: full rollback — no partial state.
    """
    items       = json.loads(items) if isinstance(items, str) else items
    tendered    = flt(tendered)
    discount_pct = flt(discount_pct)
    warehouse   = warehouse or get_settings().default_warehouse
    cashier     = cashier   or frappe.session.user
    rx_ref      = rx_ref or None

    # ── Pre-flight validation (nothing written yet) ───────────────────────────
    if not items:
        frappe.throw(_("Cart is empty."))

    # Validate prescription if linked
    if rx_ref:
        validate_prescription_validity(rx_ref)

    # Validate every item before touching the DB
    for item in items:
        validate_batch_expiry(item["batch_no"])
        validate_batch_belongs_to_drug(item["batch_no"], item["drug_code"])
        validate_stock_available(item["drug_code"], warehouse, item["batch_no"], flt(item["qty"]))
        if flt(item.get("rate", 0)) > 0:
            mrp = frappe.db.get_value("Drug Master", item["drug_code"], "mrp")
            if mrp and flt(item["rate"]) > flt(mrp):
                frappe.throw(_(f"{item['drug_name']}: rate {item['rate']} exceeds MRP {mrp}."))
        if frappe.db.get_value("Drug Master", item["drug_code"], "is_controlled"):
            validate_rx_required_for_controlled(item["drug_code"], rx_ref)

    # ── Build totals ──────────────────────────────────────────────────────────
    subtotal  = round_currency(sum(flt(i["rate"]) * flt(i["qty"]) for i in items))
    disc_amt  = round_currency(subtotal * discount_pct / 100)
    total_tax = round_currency(sum(flt(i.get("tax_amount", 0)) for i in items))
    grand     = round_currency(subtotal - disc_amt + total_tax)
    change    = round_currency(max(0, tendered - grand)) if payment_mode == "Cash" else 0

    try:
        # ── Create POS Sale ───────────────────────────────────────────────────
        sale = frappe.new_doc("POS Sale")
        sale.cashier        = cashier
        sale.warehouse      = warehouse
        sale.posting_date   = today()
        sale.posting_time   = nowtime()
        sale.payment_mode   = payment_mode
        sale.tendered_amt   = tendered
        sale.change_amt     = change
        sale.rx_ref         = rx_ref or ""
        sale.discount_pct   = discount_pct
        sale.discount_amt   = disc_amt
        sale.subtotal       = subtotal
        sale.total_tax      = total_tax
        sale.grand_total    = grand
        sale.status         = "Completed"
        sale.mpesa_code     = mpesa_code or ""
        sale.insurance_ref  = insurance_ref or ""

        for item in items:
            sale.append("items", {
                "drug_code":   item["drug_code"],
                "drug_name":   item["drug_name"],
                "batch_no":    item["batch_no"],
                "expiry_date": item.get("expiry_date", ""),
                "qty":         flt(item["qty"]),
                "rate":        flt(item["rate"]),
                "amount":      round_currency(flt(item["rate"]) * flt(item["qty"])),
                "tax_amount":  flt(item.get("tax_amount", 0)),
            })

        sale.insert(ignore_permissions=True)
        sale.submit()

        frappe.db.commit()

        return {
            "status":      "success",
            "sale_name":   sale.name,
            "grand_total": grand,
            "change":      change,
        }

    except Exception as e:
        frappe.db.rollback()
        frappe.log_error(frappe.get_traceback(), "POS Sale Submission Failed")
        frappe.throw(_("Sale failed: {0}").format(str(e)))


# ── Hold / Restore ────────────────────────────────────────────────────────────

@frappe.whitelist()
def hold_sale(items, cashier=None, note=""):
    items   = json.loads(items) if isinstance(items, str) else items
    cashier = cashier or frappe.session.user

    held = frappe.new_doc("Held Sale")
    held.cashier  = cashier
    held.held_at  = now_datetime()
    held.note     = note
    held.status   = "Held"
    for item in items:
        held.append("items", item)
    held.insert(ignore_permissions=True)
    frappe.db.commit()
    return {"held_sale": held.name}


@frappe.whitelist()
def get_held_sales(cashier=None):
    cashier = cashier or frappe.session.user
    return frappe.get_list(
        "Held Sale",
        filters={"cashier": cashier, "status": "Held"},
        fields=["name", "held_at", "note"],
        order_by="held_at desc",
    )


# @frappe.whitelist()
# def restore_held_sale(held_sale_name):
#     doc   = frappe.get_doc("Held Sale", held_sale_name)
#     items = doc.restore()
#     frappe.db.commit()
#     return items

@frappe.whitelist()
def restore_held_sale(held_sale_name):
    """Fetches items from a Held Sale and marks it as restored."""
    doc = frappe.get_doc("Held Sale", held_sale_name)
    items = [
        {
            "drug_code":  row.drug_code,
            "drug_name":  row.drug_name,
            "batch_no":   row.batch_no,
            "qty":        row.qty,
            "rate":       row.rate,
            "tax_amount": row.tax_amount,
        }
        for row in doc.items
    ]
    frappe.db.set_value("Held Sale", held_sale_name, "status", "Restored")
    frappe.db.commit()
    return items

@frappe.whitelist()
def cancel_held_sale(held_sale_name):
    doc = frappe.get_doc("Held Sale", held_sale_name)
    doc.cancel_hold()
    frappe.db.commit()
    return {"status": "cancelled"}


# ── Discount ──────────────────────────────────────────────────────────────────

@frappe.whitelist()
def apply_discount(discount_pct, authorised_by, reason):
    validate_discount_authorisation(flt(discount_pct), authorised_by)
    return {"approved": True, "discount_pct": flt(discount_pct)}


# ── Refund ────────────────────────────────────────────────────────────────────

@frappe.whitelist()
def refund_sale(sale_name):
    """
    Cancel a submitted POS Sale and return stock.
    Requires Pharmacy Manager role.
    """
    from pharma.utils.common import require_role
    require_role("Pharmacy Manager", "System Manager")

    sale = frappe.get_doc("POS Sale", sale_name)
    if sale.status != "Completed":
        frappe.throw(_(f"Only Completed sales can be refunded (current: {sale.status})."))
    if sale.docstatus != 1:
        frappe.throw(_("Sale is not submitted."))

    sale.cancel()
    frappe.db.set_value("POS Sale", sale_name, "status", "Refunded")
    frappe.db.commit()
    return {"status": "success", "message": f"Sale {sale_name} refunded and stock returned."}


# ── Receipt Data ──────────────────────────────────────────────────────────────

@frappe.whitelist()
def get_receipt_data(sale_name):
    """Return HTML receipt string for printing."""
    sale = frappe.get_doc("POS Sale", sale_name)
    settings = get_settings()

    rows = "".join(
        f"<tr><td>{i.drug_name}</td><td style='text-align:right'>{i.qty}</td>"
        f"<td style='text-align:right'>{frappe.utils.fmt_money(i.rate)}</td>"
        f"<td style='text-align:right'>{frappe.utils.fmt_money(i.amount)}</td></tr>"
        for i in sale.items
    )

    return f"""
<!DOCTYPE html><html><head><title>Receipt</title>
<style>
  body{{font-family:monospace;font-size:12px;width:288px;margin:auto;padding:8px}}
  h2{{text-align:center;font-size:14px;margin:0 0 4px}}
  .sub{{text-align:center;font-size:11px;color:#555;margin-bottom:8px}}
  table{{width:100%;border-collapse:collapse}}
  td,th{{padding:2px 4px;font-size:12px}}
  .div{{border-top:1px dashed #000;margin:6px 0}}
  .tot{{font-weight:bold}}
  .footer{{text-align:center;font-size:11px;margin-top:8px;color:#555}}
</style></head><body>
<h2>{settings.receipt_header or "Pharmacy Receipt"}</h2>
<div class="sub">{sale.posting_date} {sale.posting_time}</div>
<div class="sub">Cashier: {sale.cashier}</div>
<div class="sub">{sale.name}</div>
<div class="div"></div>
<table>
  <thead><tr><th>Item</th><th>Qty</th><th>Rate</th><th>Amt</th></tr></thead>
  <tbody>{rows}</tbody>
</table>
<div class="div"></div>
<table>
  <tr><td>Subtotal</td><td style="text-align:right">{frappe.utils.fmt_money(sale.subtotal)}</td></tr>
  {"<tr><td>Discount</td><td style='text-align:right'>-" + frappe.utils.fmt_money(sale.discount_amt) + "</td></tr>" if flt(sale.discount_amt) else ""}
  <tr><td>VAT</td><td style="text-align:right">{frappe.utils.fmt_money(sale.total_tax)}</td></tr>
  <tr class="tot"><td>TOTAL</td><td style="text-align:right">{frappe.utils.fmt_money(sale.grand_total)}</td></tr>
  {f"<tr><td>Cash</td><td style='text-align:right'>{frappe.utils.fmt_money(sale.tendered_amt)}</td></tr>" if sale.payment_mode == "Cash" else ""}
  {f"<tr><td>Change</td><td style='text-align:right'>{frappe.utils.fmt_money(sale.change_amt)}</td></tr>" if flt(sale.change_amt) else ""}
</table>
<div class="div"></div>
<div class="footer">{sale.payment_mode}</div>
{f'<div class="footer">Rx: {sale.rx_ref}</div>' if sale.rx_ref else ""}
<div class="footer">{settings.receipt_footer or "Thank you"}</div>
</body></html>"""
