"""
pharma/api/inventory.py

Whitelisted API methods for inventory operations.
Called from Frappe Desk forms, the POS page, and reports.
"""

import frappe
from frappe import _
from frappe.utils import flt, cint, today

from pharma.utils.stock import (
    get_fefo_batches,
    get_stock_balance,
    get_all_batches_for_drug,
    get_near_expiry_batches,
    get_drugs_below_reorder,
    get_bin_qty,
    validate_stock_available,
)
from pharma.utils.common import get_settings, days_until


# ── Drug & Stock Search ───────────────────────────────────────────────────────

@frappe.whitelist()
def search_drug(query, warehouse=None):
    """
    POS drug search. Single query joining Drug Master + Bin + best FEFO batch.
    Returns top 10 matches with everything the POS cart needs in one round-trip.
    Indexed on: drug_name, drug_code, brand_name.
    """
    warehouse = warehouse or get_settings().default_warehouse
    like = f"%{query}%"

    rows = frappe.db.sql(
        """
        SELECT
            dm.name                     AS name,
            dm.drug_name                AS drug_name,
            dm.drug_code                AS drug_code,
            dm.brand_name,
            dm.dosage_form,
            dm.strength,
            dm.standard_rate            AS rate,
            dm.mrp,
            dm.requires_prescription,
            dm.is_controlled,
            dm.schedule_class,
            dm.uom,
            COALESCE(bin.actual_qty, 0) AS qty_available,
            COALESCE(bin.actual_qty, 0) AS stock_qty,
            b.name                      AS batch_no,
            b.expiry_date
        FROM
            `tabDrug Master` dm
            LEFT JOIN `tabBin` bin
                ON  bin.drug_code = dm.drug_code
                AND bin.warehouse = %(warehouse)s
            LEFT JOIN `tabBatch` b
                ON  b.drug_code   = dm.drug_code
                AND b.disabled    = 0
                AND (b.expiry_date IS NULL OR b.expiry_date > CURDATE())
                AND b.name = (
                    SELECT name FROM `tabBatch`
                    WHERE  drug_code   = dm.drug_code
                      AND  disabled    = 0
                      AND  (expiry_date IS NULL OR expiry_date > CURDATE())
                    ORDER BY expiry_date ASC
                    LIMIT 1
                )
        WHERE
            dm.disabled = 0
            AND (
                dm.drug_name   LIKE %(like)s
                OR dm.brand_name LIKE %(like)s
                OR dm.drug_code  LIKE %(like)s
                OR dm.name       LIKE %(like)s
            )
        ORDER BY
            COALESCE(bin.actual_qty, 0) DESC,
            dm.drug_name ASC
        LIMIT 10
        """,
        {"like": like, "warehouse": warehouse},
        as_dict=True,
    )
    return rows


@frappe.whitelist()
def get_drug_stock_summary(drug_code):
    """
    Return all batches across all warehouses for a drug with current qty.
    Used on the Drug Master form's 'Current Stock' button.
    """
    return frappe.db.sql(
        """
        SELECT
            sle.warehouse,
            sle.batch_no,
            b.expiry_date,
            b.manufacturing_date,
            b.disabled,
            COALESCE(SUM(sle.qty_change), 0) AS qty
        FROM
            `tabStock Ledger Entry` sle
            LEFT JOIN `tabBatch` b ON b.name = sle.batch_no
        WHERE
            sle.drug_code    = %s
            AND sle.is_cancelled = 0
        GROUP BY sle.warehouse, sle.batch_no, b.expiry_date, b.manufacturing_date, b.disabled
        HAVING COALESCE(SUM(sle.qty_change), 0) != 0
        ORDER BY sle.warehouse, b.expiry_date ASC
        """,
        drug_code,
        as_dict=True,
    )


@frappe.whitelist()
def get_batch_balance(batch_no):
    """Return qty per warehouse for a single batch. Used on Batch form."""
    return frappe.db.sql(
        """
        SELECT
            warehouse,
            COALESCE(SUM(qty_change), 0) AS qty
        FROM `tabStock Ledger Entry`
        WHERE  batch_no     = %s
          AND  is_cancelled = 0
        GROUP BY warehouse
        HAVING COALESCE(SUM(qty_change), 0) != 0
        """,
        batch_no,
        as_dict=True,
    )


@frappe.whitelist()
def get_fefo_batch_for_drug(drug_code, warehouse=None, qty=1):
    """
    Return FEFO batch allocation for a drug. Called from POS when adding to cart.
    Returns list of {batch_no, expiry_date, available_qty, allocated_qty}.
    """
    warehouse = warehouse or get_settings().default_warehouse
    return get_fefo_batches(drug_code, warehouse, flt(qty))


@frappe.whitelist()
def get_stock_balance_api(drug_code, warehouse=None, batch_no=None):
    """General-purpose stock balance query. Used in forms and reports."""
    return get_stock_balance(drug_code, warehouse, batch_no)


# ── Expiry Management ─────────────────────────────────────────────────────────

@frappe.whitelist()
def get_near_expiry_drugs(days=None, warehouse=None):
    """
    Return drugs with batches expiring within `days` days.
    Used in the Expiry Report and dashboard.
    """
    threshold = cint(days) or cint(get_settings().expiry_alert_days) or 90
    return get_near_expiry_batches(days=threshold, warehouse=warehouse)


@frappe.whitelist()
def acknowledge_expiry_alert(alert_name):
    """Mark an Expiry Alert as acknowledged by the current user."""
    doc = frappe.get_doc("Expiry Alert", alert_name)
    doc.acknowledge()
    return {"status": "acknowledged"}


@frappe.whitelist()
def resolve_expiry_alert(alert_name):
    """Mark an Expiry Alert as resolved (stock quarantined/disposed)."""
    doc = frappe.get_doc("Expiry Alert", alert_name)
    doc.resolve()
    return {"status": "resolved"}


@frappe.whitelist()
def get_expiry_alerts(status=None, warehouse=None):
    """Return open expiry alerts for the dashboard."""
    filters = {}
    if status:
        filters["status"] = status
    else:
        filters["status"] = ["in", ["Active", "Acknowledged"]]
    if warehouse:
        filters["warehouse"] = warehouse

    return frappe.get_list(
        "Expiry Alert",
        filters=filters,
        fields=[
            "name", "drug_name", "batch_no", "expiry_date",
            "days_to_expiry", "alert_level", "stock_qty",
            "warehouse", "status", "acknowledged_by",
        ],
        order_by="days_to_expiry asc",
    )


# ── Reorder ───────────────────────────────────────────────────────────────────

@frappe.whitelist()
def get_reorder_items(warehouse=None):
    """Return drugs at or below reorder level. Used for the reorder report."""
    return get_drugs_below_reorder(warehouse=warehouse)


# ── Stock Ledger ──────────────────────────────────────────────────────────────

@frappe.whitelist()
def get_stock_ledger(drug_code=None, warehouse=None, batch_no=None,
                     from_date=None, to_date=None):
    """
    Paginated stock ledger query for the Stock Ledger report.
    All parameters are optional filters.
    """
    conditions = ["sle.is_cancelled = 0"]
    values = {}

    if drug_code:
        conditions.append("sle.drug_code = %(drug_code)s")
        values["drug_code"] = drug_code
    if warehouse:
        conditions.append("sle.warehouse = %(warehouse)s")
        values["warehouse"] = warehouse
    if batch_no:
        conditions.append("sle.batch_no = %(batch_no)s")
        values["batch_no"] = batch_no
    if from_date:
        conditions.append("sle.posting_date >= %(from_date)s")
        values["from_date"] = from_date
    if to_date:
        conditions.append("sle.posting_date <= %(to_date)s")
        values["to_date"] = to_date

    where = " AND ".join(conditions)

    return frappe.db.sql(
        f"""
        SELECT
            sle.name,
            sle.posting_date,
            sle.posting_time,
            sle.drug_code,
            dm.drug_name,
            sle.warehouse,
            sle.batch_no,
            b.expiry_date,
            sle.qty_change,
            sle.qty_after_transaction,
            sle.valuation_rate,
            sle.voucher_type,
            sle.voucher_no,
            sle.remarks
        FROM
            `tabStock Ledger Entry` sle
            LEFT JOIN `tabDrug Master` dm ON dm.drug_code = sle.drug_code
            LEFT JOIN `tabBatch` b ON b.name = sle.batch_no
        WHERE {where}
        ORDER BY sle.posting_date DESC, sle.posting_time DESC
        LIMIT 500
        """,
        values,
        as_dict=True,
    )


# ── Warehouse Transfer ────────────────────────────────────────────────────────

@frappe.whitelist()
def create_stock_transfer(drug_code, batch_no, qty, from_warehouse, to_warehouse, reason=""):
    """
    Create and submit a Material Transfer Stock Entry.
    Used for moving stock between warehouses from Desk.
    """
    from pharma.utils.validators import validate_warehouse_active, validate_transfer_warehouses
    from pharma.utils.stock import validate_stock_available, validate_batch_expiry

    validate_warehouse_active(from_warehouse)
    validate_warehouse_active(to_warehouse)
    validate_transfer_warehouses(from_warehouse, to_warehouse)
    validate_batch_expiry(batch_no)
    validate_stock_available(drug_code, from_warehouse, batch_no, flt(qty))

    drug_name = frappe.db.get_value("Drug Master", drug_code, "drug_name")

    se = frappe.new_doc("Stock Entry")
    se.stock_entry_type = "Material Transfer"
    se.posting_date     = today()
    se.remarks          = reason or f"Transfer: {drug_name} from {from_warehouse} to {to_warehouse}"
    se.append("items", {
        "drug_code":   drug_code,
        "drug_name":   drug_name,
        "batch_no":    batch_no,
        "qty":         flt(qty),
        "s_warehouse": from_warehouse,
        "t_warehouse": to_warehouse,
    })
    se.insert(ignore_permissions=True)
    se.submit()

    return {"stock_entry": se.name, "status": "transferred"}
