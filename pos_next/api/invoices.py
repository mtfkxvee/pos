# -*- coding: utf-8 -*-
# Copyright (c) 2025, BrainWise and contributors
# For license information, please see license.txt

from __future__ import unicode_literals
import json
import math
import frappe
from frappe import _
from frappe.utils import flt, cint, nowdate, nowtime, get_datetime, cstr, getdate
from pos_next.api.utilities import round_discounted_total_enabled
from erpnext.stock.doctype.batch.batch import get_batch_qty, get_batch_no
from erpnext.accounts.doctype.sales_invoice.sales_invoice import get_bank_cash_account

try:
    from erpnext.accounts.doctype.pricing_rule.pricing_rule import (
        apply_pricing_rule as erpnext_apply_pricing_rule,
    )
    from erpnext.accounts.doctype.pricing_rule.utils import (
        get_applied_pricing_rules as erpnext_get_applied_pricing_rules,
    )
except Exception:  # pragma: no cover - ERPNext not installed in some environments
    erpnext_apply_pricing_rule = None
    erpnext_get_applied_pricing_rules = None


# ==========================================
# Helper Functions
# ==========================================


def _get_return_validity_days(pos_profile):
    """Get return_validity_days from POS Settings for a given POS Profile."""
    if not pos_profile:
        return 0
    return cint(
        frappe.db.get_value(
            "POS Settings",
            {"pos_profile": pos_profile},
            "return_validity_days",
        ) or 0
    )


def standardize_pricing_rules(items):
    """
    Standardize pricing_rules field on invoice items.
    ERPNext expects a comma-separated string, but frontend/offline may send:
    - Python list: ["PRLE-0001", "PRLE-0002"]
    - JSON string: '["PRLE-0001"]' or '[\\n "PRLE-0001"\\n]'

    Args:
        items: List of item dicts to standardize (modified in place)
    """
    for item in items or []:
        pricing_rules = item.get("pricing_rules")
        if not pricing_rules:
            continue

        item["pricing_rules"] = _pricing_rule_to_string(pricing_rules)


def _pricing_rule_to_string(value):
    """
    Convert pricing_rules value to comma-separated string.
    Returns empty string if value is invalid/unparseable.
    """
    if not value:
        return ""

    # Already a list - join it
    if isinstance(value, list):
        return ",".join(str(r) for r in value if r)

    # Must be a string at this point
    if not isinstance(value, str):
        return ""

    stripped = value.strip()

    # Not JSON-like - return as-is (already a string like "PRLE-0001,PRLE-0002")
    if not stripped.startswith("["):
        return stripped

    # Try to parse JSON array
    try:
        parsed = json.loads(stripped)
        if isinstance(parsed, list):
            return ",".join(str(r) for r in parsed if r)
    except (json.JSONDecodeError, TypeError, ValueError):
        # Malformed JSON that looks like array - clear it to prevent issues
        frappe.log_error(
            f"Invalid pricing_rules JSON: {stripped[:100]}",
            "Pricing Rules Normalization"
        )
        return ""

    return ""


def get_payment_account(mode_of_payment, company):
    """
    Get account for mode of payment.
    Tries multiple fallback methods to find a suitable account.
    """
    # Try 1: Mode of Payment Account table
    account = frappe.db.get_value(
        "Mode of Payment Account",
        {"parent": mode_of_payment, "company": company},
        "default_account",
    )
    if account:
        return {"account": account}

    # Try 2: POS Payment Method from POS Profile
    account = frappe.db.sql(
        """
		SELECT ppm.default_account
		FROM `tabPOS Payment Method` ppm
		INNER JOIN `tabPOS Profile` pp ON ppm.parent = pp.name
		WHERE ppm.mode_of_payment = %s
		AND pp.company = %s
		AND ppm.default_account IS NOT NULL
		LIMIT 1
	""",
        (mode_of_payment, company),
        as_dict=1,
    )

    if account and account[0].default_account:
        return {"account": account[0].default_account}

    # Try 3: Company default cash account (for cash payments)
    if "cash" in mode_of_payment.lower():
        account = frappe.get_value("Company", company, "default_cash_account")
        if account:
            return {"account": account}

    # Try 4: Company default bank account
    account = frappe.get_value("Company", company, "default_bank_account")
    if account:
        return {"account": account}

    # Try 5: Any Cash/Bank account for the company
    account = frappe.db.get_value(
        "Account",
        {"company": company, "account_type": ["in", ["Cash", "Bank"]], "is_group": 0},
        "name",
    )
    if account:
        return {"account": account}

    # No account found - throw error
    frappe.throw(
        _(
            "Please set default Cash or Bank account in Mode of Payment {0} or set default accounts in Company {1}"
        ).format(mode_of_payment, company),
        title=_("Missing Account"),
    )


# ==========================================
# Stock Validation Functions
# ==========================================


def _get_available_stock(item):
    """Return available stock qty for an item row."""
    warehouse = item.get("warehouse")
    batch_no = item.get("batch_no")
    item_code = item.get("item_code")

    if not item_code or not warehouse:
        return 0

    if batch_no:
        return get_batch_qty(batch_no, warehouse) or 0

    # Get stock from Bin
    bin_qty = frappe.db.get_value(
        "Bin", {"item_code": item_code, "warehouse": warehouse}, "actual_qty"
    )
    return flt(bin_qty) or 0


def _collect_stock_errors(items):
    """Return list of items exceeding available stock."""
    errors = []
    for d in items:
        if flt(d.get("qty")) < 0:
            continue

        available = _get_available_stock(d)
        requested = flt(
            d.get("stock_qty")
            or (flt(d.get("qty")) * flt(d.get("conversion_factor") or 1))
        )

        if requested > available:
            errors.append(
                {
                    "item_code": d.get("item_code"),
                    "warehouse": d.get("warehouse"),
                    "requested_qty": requested,
                    "available_qty": available,
                }
            )

    return errors


def _should_block(pos_profile):
    """Check if sale should be blocked for insufficient stock."""
    # First check global ERPNext Stock Settings
    allow_negative = cint(
        frappe.db.get_single_value("Stock Settings", "allow_negative_stock") or 0
    )
    if allow_negative:
        return False

    # Check POS Settings for the specific profile
    if pos_profile:
        # Check if POS Settings allows negative stock
        pos_settings_allow_negative = cint(
            frappe.db.get_value(
                "POS Settings",
                {"pos_profile": pos_profile},
                "allow_negative_stock"
            ) or 0
        )
        if pos_settings_allow_negative:
            return False

        # Try to get custom field (may not exist in vanilla ERPNext)
        block_sale = cint(
            frappe.db.get_value(
                "POS Profile", pos_profile, "posa_block_sale_beyond_available_qty"
            )
            or 1
        )
        return bool(block_sale)

    # Default to blocking if no profile specified
    return True


def _validate_stock_on_invoice(invoice_doc):
    """Validate stock availability before submission."""
    if invoice_doc.doctype == "Sales Invoice" and not cint(
        getattr(invoice_doc, "update_stock", 0)
    ):
        return

    # Collect all stock items to check
    items_to_check = [d.as_dict() for d in invoice_doc.items if d.get("is_stock_item")]

    # Include packed items if present
    if hasattr(invoice_doc, "packed_items"):
        items_to_check.extend([d.as_dict() for d in invoice_doc.packed_items])

    # Check for stock errors
    errors = _collect_stock_errors(items_to_check)

    # Throw error if stock insufficient and blocking is enabled
    if errors and _should_block(invoice_doc.pos_profile):
        frappe.throw(frappe.as_json({"errors": errors}), frappe.ValidationError)


def _auto_set_return_batches(invoice_doc):
    """Assign batch numbers for return invoices without a source invoice.

    When an item requires a batch number, this function allocates the first
    available batch in FIFO order. If no batches exist in the selected
    warehouse, an informative error is raised.
    """
    if not invoice_doc.get("is_return") or invoice_doc.get("return_against"):
        return

    for d in invoice_doc.items:
        if not d.get("item_code") or not d.get("warehouse"):
            continue

        has_batch = frappe.db.get_value("Item", d.item_code, "has_batch_no")
        if has_batch and not d.get("batch_no"):
            batch_list = (
                get_batch_qty(item_code=d.item_code, warehouse=d.warehouse) or []
            )
            batch_list = [b for b in batch_list if flt(b.get("qty")) > 0]

            if batch_list:
                # FIFO: batches are already sorted by posting/expiry in ERPNext
                d.batch_no = batch_list[0].get("batch_no")
            else:
                frappe.throw(
                    _("No batches available in {0} for {1}.").format(
                        d.warehouse, d.item_code
                    )
                )


# ==========================================
# Validation Functions
# ==========================================


@frappe.whitelist()
def validate_cart_items(items, pos_profile=None):
    """Validate cart items for available stock.

    Returns a list of item dicts where requested quantity exceeds availability.
    This can be used on the front-end for pre-submission checks.
    """
    if isinstance(items, str):
        items = json.loads(items)

    if pos_profile and not frappe.db.exists("POS Profile", pos_profile):
        pos_profile = None

    if not _should_block(pos_profile):
        return []

    errors = _collect_stock_errors(items)
    if not errors:
        return []

    return errors


@frappe.whitelist()
def validate_return_items(original_invoice_name, return_items, doctype="Sales Invoice"):
    """Ensure that return items do not exceed the quantity from the original invoice.
    Also validates return time frame based on POS Settings.

    Uses query builder for parameterized queries. Fetches invoice details, original
    item quantities, and already-returned quantities in 3 queries total.
    """
    from frappe.utils import date_diff, getdate
    from frappe.query_builder.functions import Sum, Abs

    if isinstance(return_items, str):
        return_items = json.loads(return_items)

    # Fetch invoice pos_profile and posting_date for validation
    si = frappe.qb.DocType(doctype)
    invoice_data = (
        frappe.qb.from_(si)
        .select(si.pos_profile, si.posting_date)
        .where(si.name == original_invoice_name)
    ).run(as_dict=True)

    if not invoice_data:
        return {"valid": False, "message": _("Invoice {0} not found").format(original_invoice_name)}

    invoice_info = invoice_data[0]

    # Check return validity period from POS Settings
    if invoice_info.pos_profile:
        return_validity_days = _get_return_validity_days(invoice_info.pos_profile)

        if return_validity_days > 0:
            days_since_invoice = date_diff(getdate(nowdate()), getdate(invoice_info.posting_date))
            if days_since_invoice > return_validity_days:
                return {
                    "valid": False,
                    "message": _(
                        "Return period has expired. Invoice {0} was created {1} days ago. "
                        "Returns are only allowed within {2} days of purchase."
                    ).format(original_invoice_name, days_since_invoice, return_validity_days),
                }

    # Aggregate original item quantities by item_code
    si_item = frappe.qb.DocType(f"{doctype} Item")
    original_items = (
        frappe.qb.from_(si_item)
        .select(si_item.item_code, Sum(si_item.qty).as_("total_qty"))
        .where(si_item.parent == original_invoice_name)
        .groupby(si_item.item_code)
    ).run(as_dict=True)

    original_item_qty = {item.item_code: flt(item.total_qty) for item in original_items}

    # Aggregate quantities already returned from previous return invoices
    ret_si = frappe.qb.DocType(doctype)
    ret_item = frappe.qb.DocType(f"{doctype} Item")

    returned_qty_data = (
        frappe.qb.from_(ret_si)
        .inner_join(ret_item).on(ret_item.parent == ret_si.name)
        .select(ret_item.item_code, Sum(Abs(ret_item.qty)).as_("returned_qty"))
        .where(
            (ret_si.return_against == original_invoice_name)
            & (ret_si.docstatus == 1)
            & (ret_si.is_return == 1)
        )
        .groupby(ret_item.item_code)
    ).run(as_dict=True)

    # Subtract returned quantities
    for row in returned_qty_data:
        if row.item_code in original_item_qty:
            original_item_qty[row.item_code] -= flt(row.returned_qty)

    # Validate new return items
    for item in return_items:
        item_code = item.get("item_code")
        return_qty = abs(flt(item.get("qty", 0)))
        remaining = original_item_qty.get(item_code, 0)
        if return_qty > remaining:
            return {
                "valid": False,
                "message": _(
                    "You are trying to return more quantity for item {0} than was sold."
                ).format(item_code),
            }

    return {"valid": True}


# ==========================================
# Invoice Management (Two-Step Flow)
# ==========================================


def normalize_item_income_accounts(invoice_doc, pos_profile=None):
    """Force every item row's income_account to the correct account.

    ERPNext only fills a blank item.income_account via get_item_details()
    inside set_missing_values() — and that fallback silently leaves the field
    empty for items that have no "Item Default" income account configured
    for this company (common: an item group default also missing). When that
    happens, validate_income_account() later throws "Row N: Income Account
    None does not belong to Company X" and the whole save fails.

    submit_invoice() already force-sets this for every row right before the
    final .submit() (so payment always succeeds); this mirrors the same
    logic so update_invoice()'s earlier draft save doesn't fail first.

    Must run BEFORE resolve_invoice_warehouses() so any row it clones for a
    rack split inherits an already-correct income_account.
    """
    if not invoice_doc.get("company"):
        return

    try:
        if invoice_doc.get("is_return") and pos_profile:
            retur_account = frappe.db.get_value("POS Profile", pos_profile, "custom_retur")
            if retur_account:
                for item in invoice_doc.get("items", []):
                    item.income_account = retur_account
                return

        company_income_account = frappe.get_cached_value(
            "Company", invoice_doc.company, "default_income_account"
        )
        if company_income_account:
            for item in invoice_doc.get("items", []):
                if item.income_account != company_income_account:
                    item.income_account = company_income_account
    except Exception as e:
        frappe.log_error(
            f"POS Next: failed to normalize income_account: {e}",
            "POS Income Account Override"
        )


def resolve_invoice_warehouses(invoice_doc, pos_profile_doc):
    """Resolve any group warehouse on invoice_doc's items/packed_items down to
    real leaf warehouses before save/submit — ERPNext rejects group warehouses
    on a transaction line item (e.g. an outlet's "AREA <outlet> - X" umbrella
    covering Selling Area + rack warehouses).

    - Regular sale items: split across whichever leaf warehouses (racks) under
      the group actually have stock for that item_code (largest stock first),
      falling back to `POS Profile.custom_warehouse_fallback` for any unmet
      remainder, or entirely when no leaf has stock at all (stock can go
      negative there — no new blocking validation is added). The cashier only
      ever sees one line in the cart; this split only happens here, right
      before persistence, so multiple Sales Invoice Item rows can appear in
      the saved document without changing anything about checkout.
    - Return items: always go straight to the fallback warehouse, no
      stock-based allocation (a return isn't "found" in any particular rack).
    - packed_items (Product Bundle components): resolved to the fallback only
      — no per-component rack split. Bundles need a fundamentally different,
      multi-dimensional split (each component could need its own rack
      allocation) that's out of scope for this pass; this is just a safety
      net so a bundle sale doesn't fail outright once a POS Profile points at
      a group warehouse.

    Safe to call more than once on the same document (e.g. once in
    update_invoice() and again in submit_invoice()) — a warehouse that's
    already a leaf is left untouched, so re-running this after an earlier
    successful resolution is a no-op for those rows.
    """
    from pos_next.api.items import _resolve_warehouses

    if not pos_profile_doc:
        return

    fallback = pos_profile_doc.get("custom_warehouse_fallback")
    is_return = cint(invoice_doc.get("is_return"))

    def _is_group(wh):
        return bool(wh) and cint(frappe.db.get_value("Warehouse", wh, "is_group"))

    did_split = False

    for item in list(invoice_doc.get("items") or []):
        if not _is_group(item.warehouse):
            continue

        if is_return:
            item.warehouse = fallback
            continue

        leaves = _resolve_warehouses(item.warehouse)
        requested_qty = flt(item.qty)

        if not leaves or requested_qty <= 0:
            item.warehouse = fallback
            continue

        stock_rows = frappe.db.sql(
            """
            SELECT warehouse, actual_qty FROM `tabBin`
            WHERE item_code = %(item_code)s
              AND warehouse IN %(warehouses)s
              AND actual_qty > 0
            ORDER BY actual_qty DESC
            """,
            {"item_code": item.item_code, "warehouses": tuple(leaves)},
            as_dict=True,
        )

        remaining = requested_qty
        allocations = []
        for row in stock_rows:
            if remaining <= 0:
                break
            take = min(remaining, flt(row.actual_qty))
            if take <= 0:
                continue
            allocations.append((row.warehouse, take))
            remaining -= take

        if remaining > 0:
            allocations.append((fallback, remaining))

        first_warehouse, first_qty = allocations[0]
        item.warehouse = first_warehouse
        item.qty = first_qty

        for extra_warehouse, extra_qty in allocations[1:]:
            invoice_doc.append("items", {
                "item_code": item.item_code,
                "item_name": item.item_name,
                "uom": item.uom,
                "conversion_factor": item.conversion_factor,
                "rate": item.rate,
                "price_list_rate": item.price_list_rate,
                "discount_percentage": item.discount_percentage,
                "discount_amount": item.discount_amount,
                "pricing_rules": item.pricing_rules,
                "income_account": item.get("income_account"),
                "expense_account": item.get("expense_account"),
                "cost_center": item.get("cost_center"),
                "is_free_item": item.get("is_free_item"),
                "batch_no": item.get("batch_no"),
                "warehouse": extra_warehouse,
                "qty": extra_qty,
            })
            did_split = True

    if invoice_doc.get("packed_items"):
        for packed_item in invoice_doc.packed_items:
            if _is_group(packed_item.warehouse):
                packed_item.warehouse = fallback

    if did_split:
        invoice_doc.calculate_taxes_and_totals()


def _pos_coupon_entries(data):
    """The coupons a POS payload carries, as [{coupon_code, discount_amount}].

    `pos_coupons` (a list, several coupons stacked) wins; an older client sends
    one `coupon_code` + `coupon_discount_amount` instead.
    """
    entries = []
    for row in data.get("pos_coupons") or []:
        if isinstance(row, dict):
            code = cstr(row.get("coupon_code") or row.get("code")).strip()
            amount = flt(row.get("discount_amount") or row.get("amount"))
        else:
            code, amount = cstr(row).strip(), 0
        if code:
            entries.append({"coupon_code": code, "discount_amount": amount})

    if not entries and cstr(data.get("coupon_code")).strip():
        entries.append(
            {
                "coupon_code": cstr(data.get("coupon_code")).strip(),
                "discount_amount": flt(data.get("coupon_discount_amount")),
            }
        )
    return entries


def _apply_pos_coupons(invoice_doc, data):
    """Validate every POS Coupon on the payload and record them on the invoice.

    Each coupon goes in the custom_pos_coupons table with the discount it gave
    (the GL routes each to its coupon's Discount Account; usage is counted per
    coupon on submit). custom_pos_coupon / custom_coupon_discount_amount keep
    the first coupon and the coupons' total, for reports written against them.
    No coupon clears anything an earlier attempt on the same draft left behind.
    """
    meta = frappe.get_meta(invoice_doc.doctype)
    has_table = meta.has_field("custom_pos_coupons")
    if has_table:
        invoice_doc.set("custom_pos_coupons", [])

    applied = []
    entries = _pos_coupon_entries(data)
    if entries and frappe.db.table_exists("POS Coupon"):
        from pos_next.pos_next.doctype.pos_coupon.pos_coupon import check_coupon_code

        seen = set()
        for entry in entries:
            result = check_coupon_code(
                entry["coupon_code"],
                customer=invoice_doc.customer,
                company=invoice_doc.company,
            )
            if not result or not result.get("valid"):
                msg = (result or {}).get("msg") or _("Invalid coupon code")
                frappe.throw(_("Coupon {0}: {1}").format(entry["coupon_code"].upper(), msg))

            coupon = result["coupon"]
            if coupon.name in seen:
                frappe.throw(_("Coupon {0} is applied more than once").format(coupon.coupon_code))
            seen.add(coupon.name)
            applied.append((coupon, max(flt(entry["discount_amount"]), 0)))

    if len(applied) > 1 and not has_table:
        frappe.throw(
            _("This site cannot record more than one coupon per invoice yet. Please run bench migrate.")
        )

    if has_table:
        for coupon, amount in applied:
            invoice_doc.append(
                "custom_pos_coupons",
                {
                    "coupon": coupon.name,
                    "coupon_code": coupon.coupon_code,
                    "coupon_type": coupon.coupon_type,
                    "discount_amount": amount,
                },
            )
    if meta.has_field("custom_pos_coupon"):
        invoice_doc.custom_pos_coupon = applied[0][0].name if applied else None
    if meta.has_field("custom_coupon_discount_amount"):
        invoice_doc.custom_coupon_discount_amount = sum(amount for _c, amount in applied)


@frappe.whitelist()
def update_invoice(data):
    """Create or update invoice draft (Step 1)."""
    try:
        data = json.loads(data) if isinstance(data, str) else data

        pos_profile = data.get("pos_profile")
        doctype = data.get("doctype", "Sales Invoice")

        # Ensure the document type is set
        data.setdefault("doctype", doctype)

        # Normalize pricing_rules before document creation
        standardize_pricing_rules(data.get("items"))

        # Validate opening shift is still open
        posa_opening_shift = data.get("posa_pos_opening_shift")
        if posa_opening_shift:
            shift_status = frappe.db.get_value(
                "POS Opening Shift", posa_opening_shift, "status"
            )
            if shift_status == "Closed":
                frappe.throw(
                    _("Shift POS {0} sudah ditutup. Harap refresh halaman dan buka shift baru.").format(
                        posa_opening_shift
                    ),
                    title=_("Shift Sudah Ditutup")
                )

        # Create or update invoice
        _is_new_invoice = not (data.get("name") and frappe.db.exists(doctype, data.get("name")))
        if data.get("name") and frappe.db.exists(doctype, data.get("name")):
            # Fetch and update existing draft
            invoice_doc = frappe.get_doc(doctype, data.get("name"))

            # Idempotent retry: this invoice was already submitted by a
            # previous attempt whose response never reached the frontend
            # (e.g. flaky connection). Return it as-is instead of trying to
            # update/save an already-submitted document - doing so would
            # either error out or, worse, allow a second invoice to be
            # created for the same sale.
            if invoice_doc.docstatus == 1:
                return invoice_doc.as_dict()

            invoice_doc.update(data)
        else:
            # Strip name so ERPNext auto-generates one; rename after save if needed
            data_no_name = {k: v for k, v in data.items() if k != "name"}
            invoice_doc = frappe.get_doc(data_no_name)

            # Offline sync (submit_invoice) passes the invoice's own final name
            # (e.g. TASMAR011122020184). Insert under it directly: this skips
            # the naming-series counter — a tabSeries row lock every checkout
            # shares, the main deadlock source — and the rename_doc afterwards.
            _offline_name = frappe.flags.get("pos_next_offline_name")
            if _offline_name:
                invoice_doc.name = _offline_name
                invoice_doc.flags.name_set = True
                # save() treats a doc that has a name as existing and loads it
                # from the DB; mark it new so save() goes to insert().
                invoice_doc.set("__islocal", 1)

        pos_profile_doc = None
        if pos_profile:
            try:
                pos_profile_doc = frappe.get_cached_doc("POS Profile", pos_profile)
            except Exception:
                frappe.throw(_("Unable to load POS Profile {0}").format(pos_profile))

            invoice_doc.pos_profile = pos_profile

            if pos_profile_doc:
                if pos_profile_doc.company and not invoice_doc.get("company"):
                    invoice_doc.company = pos_profile_doc.company
                if pos_profile_doc.currency and not invoice_doc.get("currency"):
                    invoice_doc.currency = pos_profile_doc.currency

                # Copy accounting dimensions from POS Profile
                if hasattr(pos_profile_doc, "branch") and pos_profile_doc.branch:
                    invoice_doc.branch = pos_profile_doc.branch
                    # Also set branch on all items for GL entries
                    for item in invoice_doc.get("items", []):
                        item.branch = pos_profile_doc.branch

        company = invoice_doc.get("company") or (
            pos_profile_doc.company if pos_profile_doc else None
        )

        if company and invoice_doc.get("payments") and doctype == "Sales Invoice":
            for payment in invoice_doc.payments:
                mode_of_payment = payment.get("mode_of_payment")
                if mode_of_payment and not payment.get("account"):
                    try:
                        account_info = get_payment_account(
                            mode_of_payment, company
                        )
                        if account_info:
                            account = account_info.get("account")
                            # payment can be a dict or a Frappe document object
                            if isinstance(payment, dict):
                                payment["account"] = account
                            else:
                                payment.account = account
                    except Exception as e:
                        frappe.log_error(
                            f"Failed to get payment account for {mode_of_payment}: {e}",
                            "Payment Account Lookup"
                        )

        # Validate return items if this is a return invoice
        if (data.get("is_return") or invoice_doc.get("is_return")) and invoice_doc.get(
            "return_against"
        ):
            validation = validate_return_items(
                invoice_doc.return_against,
                [d.as_dict() for d in invoice_doc.items],
                doctype=invoice_doc.doctype,
            )
            if not validation.get("valid"):
                frappe.throw(validation.get("message"))

        # Ensure customer exists — OFL-CUST-* temp IDs are never real ERPNext records.
        # Try to resolve via every available hint before attempting to create a new one.
        customer_name = invoice_doc.get("customer")
        if customer_name and not frappe.db.exists("Customer", customer_name):
            found_customer = None

            # 1. Match by kode pelanggan (most specific)
            kode = data.get("custom_kode_pelanggan") or invoice_doc.get("custom_kode_pelanggan")
            if kode:
                found_customer = frappe.db.get_value(
                    "Customer", {"custom_kode_pelanggan": kode}, "name"
                )

            # 2. Match by mobile number (passed from offline customer_queue data)
            if not found_customer:
                mobile = data.get("mobile_no") or invoice_doc.get("mobile_no")
                if mobile:
                    found_customer = frappe.db.get_value(
                        "Customer", {"mobile_no": mobile}, "name"
                    )

            # 3. Match by customer_name (exact, only if it's not a temp ID)
            if not found_customer:
                real_name = (
                    invoice_doc.get("customer_name")
                    or data.get("customer_name")
                    or invoice.get("customer_name")
                )
                if real_name and not real_name.startswith("OFL-CUST-"):
                    found_customer = frappe.db.get_value(
                        "Customer", {"customer_name": real_name}, "name"
                    )

            if found_customer:
                invoice_doc.customer = found_customer
                invoice_doc.customer_name = frappe.db.get_value(
                    "Customer", found_customer, "customer_name"
                ) or found_customer
            else:
                # Create a new customer using the real name from offline data
                real_name = (
                    invoice_doc.get("customer_name")
                    or data.get("customer_name")
                    or invoice.get("customer_name")
                    or customer_name
                )
                cust_group = (
                    frappe.db.get_value("POS Profile", pos_profile, "customer_group")
                    if pos_profile
                    else None
                ) or frappe.db.get_value("Customer Group", {"is_group": 0}, "name") or "All Customer Groups"
                territory = frappe.db.get_value("Territory", {"is_group": 0}, "name") or "All Territories"
                try:
                    cust = frappe.get_doc({
                        "doctype": "Customer",
                        "customer_name": real_name,
                        "customer_group": cust_group,
                        "territory": territory,
                        "customer_type": "Individual",
                    })
                    cust.flags.ignore_permissions = True
                    cust.insert()
                    invoice_doc.customer = cust.name
                    invoice_doc.customer_name = cust.customer_name
                except Exception as e:
                    # Insert failed (e.g. duplicate name) — try one more time to find by name
                    fallback = frappe.db.get_value(
                        "Customer", {"customer_name": real_name}, "name"
                    )
                    if fallback:
                        invoice_doc.customer = fallback
                        invoice_doc.customer_name = real_name
                    else:
                        frappe.log_error(
                            f"OFL-CUST resolution failed for {customer_name}: {e}",
                            "POS Offline Customer Sync",
                        )
                        frappe.throw(
                            f"Tidak dapat menemukan atau membuat pelanggan untuk invoice offline ini. "
                            f"Nama: {real_name}. Error: {e}"
                        )

        # Disable automatic pricing rules (we handle discounts manually from POS).
        # Also set pos_next_ignore_pricing_rule flag so our set_pos_fields() override
        # re-enforces ignore_pricing_rule=1 after every ERPNext validate cycle
        # (ERPNext's set_pos_fields() always resets it from POS Profile).
        invoice_doc.ignore_pricing_rule = 1
        invoice_doc.flags.ignore_pricing_rule = True
        invoice_doc.flags.pos_next_ignore_pricing_rule = True

        # ========================================================================
        # DISCOUNT CALCULATION - CRITICAL LOGIC
        # ========================================================================
        # Frontend sends: rate (discounted), price_list_rate (original), discount_percentage
        # Priority: Trust frontend's price_list_rate if provided (avoids rounding errors)
        # Fallback: Reverse-calculate price_list_rate from rate and discount_percentage
        #
        # Formula: rate = price_list_rate * (1 - discount_percentage/100)
        # Reverse: price_list_rate = rate / (1 - discount_percentage/100)
        # ========================================================================
        # Per-item manual discounts (no pricing_rule) are folded into the
        # invoice-level discount_amount so they survive set_missing_values() and
        # calculate_taxes_and_totals() without any per-item discount juggling.
        # Items that carry a pricing_rule keep their per-item discount unchanged.
        _manual_item_discount_total = 0

        for item in invoice_doc.get("items", []):
            item_rate = flt(item.rate or 0)
            discount_pct = flt(item.discount_percentage or 0)
            frontend_price_list_rate = flt(item.get("price_list_rate") or 0)

            # Trust frontend's price_list_rate if provided and valid
            if frontend_price_list_rate > 0:
                item.price_list_rate = frontend_price_list_rate
            # Fallback: reverse-calculate if discount exists but no price_list_rate
            elif discount_pct > 0 and discount_pct < 100 and item_rate > 0:
                item.price_list_rate = flt(item_rate / (1 - discount_pct / 100), 2)
            else:
                # No discount or price_list_rate - use rate as is
                item.price_list_rate = item_rate

            # Ensure price_list_rate is never less than rate (data integrity)
            if flt(item.price_list_rate) < item_rate:
                item.price_list_rate = item_rate

            plr = flt(item.price_list_rate)
            item_qty = flt(item.get("qty") or item.get("quantity") or 1) or 1
            discount_amt_item = flt(item.get("discount_amount") or 0)
            pr_val = item.get("pricing_rules") or ""
            has_pricing_rule = bool(pr_val.strip() if isinstance(pr_val, str) else pr_val)

            # Convert pricing_rules from list to comma-separated string
            pricing_rules = item.get("pricing_rules")
            if pricing_rules:
                if isinstance(pricing_rules, list):
                    item.pricing_rules = ",".join(str(r) for r in pricing_rules)
                elif isinstance(pricing_rules, str) and pricing_rules.startswith("["):
                    try:
                        rules_list = json.loads(pricing_rules)
                        if isinstance(rules_list, list):
                            item.pricing_rules = ",".join(str(r) for r in rules_list)
                    except (json.JSONDecodeError, TypeError):
                        item.pricing_rules = ""

            if cint(item.get("is_free_item")):
                # Promo free row: CustomSalesInvoice.validate() gives it ERPNext's
                # shape. It must never reach the manual-discount branch below,
                # which would charge it at full price and fold its value into the
                # invoice-level discount.
                continue

            if not has_pricing_rule and (discount_amt_item > 0 or discount_pct > 0) and plr > 0:
                # Manual per-item discount: accumulate into invoice-level discount_amount
                # and restore item to full price so ERPNext's calculate_taxes_and_totals()
                # sees clean items (no per-item discount to lose or double-apply).
                if discount_amt_item > 0:
                    # Frontend sends TOTAL row discount; accumulate as-is
                    _manual_item_discount_total += discount_amt_item
                else:
                    _manual_item_discount_total += flt(plr * item_qty * discount_pct / 100, 2)
                item.rate = plr          # full price
                item.discount_amount = 0
                item.discount_percentage = 0
            elif not has_pricing_rule and plr > 0:
                # No discount on this item — just ensure rate equals price_list_rate
                item.rate = plr
            elif has_pricing_rule and discount_amt_item > 0 and plr > 0:
                # Pricing-rule discount: convert frontend TOTAL to per-unit for ERPNext
                discount_per_unit = flt(discount_amt_item / item_qty, 2)
                if discount_per_unit >= plr:
                    # Fully discounted line (stacked promos are capped at the
                    # price). ERPNext reads rate 0 as "not set" and re-prices the
                    # line from discount_percentage, which with 0 would drop the
                    # whole discount; 100% keeps the line at 0 with its promo.
                    item.rate = 0
                    item.discount_amount = plr
                    item.discount_percentage = 100
                else:
                    item.rate = flt(plr - discount_per_unit, 2)
                    item.discount_amount = discount_per_unit
                    item.discount_percentage = 0
            elif has_pricing_rule and discount_pct > 0 and plr > 0:
                expected_rate = flt(plr * (1 - discount_pct / 100), 2)
                if flt(item.rate) > expected_rate + 0.01:
                    item.rate = expected_rate


        # Set invoice flags BEFORE calculations
        if doctype == "Sales Invoice":
            invoice_doc.is_pos = 1
            invoice_doc.update_stock = 1

        # Mark invoice as order if is_order setting is enabled for this POS Profile
        if doctype == "Sales Invoice" and pos_profile:
            try:
                if cint(frappe.db.get_value(
                    "POS Settings", {"pos_profile": pos_profile, "enabled": 1}, "is_order"
                ) or 0):
                    invoice_doc.is_order = 1
            except Exception:
                pass

        # Auto-assign order_number with daily counter per POS Profile
        if doctype == "Sales Invoice" and pos_profile and _is_new_invoice:
            try:
                if cint(frappe.db.get_value(
                    "POS Settings", {"pos_profile": pos_profile, "enabled": 1}, "enable_order_number"
                ) or 0):
                    # Atomic increment; reset to 1 when posting_date changes
                    # Use invoice posting_date (local timezone) instead of CURDATE() (server UTC)
                    posting_date = invoice_doc.posting_date or frappe.utils.today()
                    frappe.db.sql("""
                        UPDATE `tabPOS Settings`
                        SET
                            last_order_number = LAST_INSERT_ID(
                                CASE WHEN last_order_date < %s OR last_order_date IS NULL
                                     THEN 1
                                     ELSE last_order_number + 1
                                END
                            ),
                            last_order_date = %s
                        WHERE pos_profile = %s AND enabled = 1
                    """, (posting_date, posting_date, pos_profile))
                    result = frappe.db.sql("SELECT LAST_INSERT_ID()")
                    order_num = cint(result[0][0]) if result else None
                    if order_num:
                        invoice_doc.order_number = str(order_num).zfill(3)
            except Exception as e:
                frappe.log_error(f"Failed to set order_number: {e}", "POS Order Number")

        # Auto-allow zero valuation rate for zero-price items if setting is enabled
        if doctype == "Sales Invoice" and pos_profile:
            try:
                allow_zero_val = cint(
                    frappe.db.get_value(
                        "POS Settings", {"pos_profile": pos_profile}, "allow_zero_valuation"
                    ) or 0
                )
                if allow_zero_val:
                    for item in invoice_doc.get("items", []):
                        if flt(item.rate or 0) == 0 or flt(item.price_list_rate or 0) == 0:
                            item.allow_zero_valuation_rate = 1
            except Exception:
                pass

        # ========================================================================
        # ROUNDING CONFIGURATION
        # ========================================================================
        # Load rounding preference from POS Settings
        # When disabled (0): ERPNext rounds to nearest whole number
        # When enabled (1): Shows exact amount without rounding
        # ========================================================================
        disable_rounded = 1  # Default: disable rounding for POS (show exact amounts)

        if pos_profile:
            try:
                # Check if field exists before querying (may not exist on all ERPNext versions)
                if frappe.db.has_column("POS Settings", "disable_rounded_total"):
                    pos_settings_value = frappe.db.get_value(
                        "POS Settings",
                        {"pos_profile": pos_profile},
                        "disable_rounded_total"
                    )
                    if pos_settings_value is not None:
                        disable_rounded = cint(pos_settings_value)
            except Exception as e:
                # Log error but continue with default
                frappe.log_error(f"Error loading rounding setting: {str(e)}", "POS Invoice Creation")

        invoice_doc.disable_rounded_total = disable_rounded

        # Populate missing fields (company, currency, accounts, etc.)
        invoice_doc.set_missing_values()

        # Re-apply split payment amounts after set_missing_values().
        # ERPNext's set_pos_fields(for_validate=False) — called internally by
        # set_missing_values() — clears the payments child table and repopulates
        # it from the POS Profile defaults.  Any payment method marked default=1
        # in the POS Profile gets amount = outstanding_amount (= grand_total at
        # that point, because paid_amount was reset to 0).  When multiple payment
        # methods are both marked default, ALL of them get amount = grand_total —
        # exactly the split-payment bug where each row shows grand_total instead
        # of the cashier's actual partial amount.
        # Fix: rebuild payments from the frontend's authoritative amounts.
        _split_payments = data.get("payments") or []
        if _split_payments and doctype == "Sales Invoice" and not invoice_doc.get("is_return"):
            _split_map = {}
            for _p in _split_payments:
                _mop = _p.get("mode_of_payment") if isinstance(_p, dict) else getattr(_p, "mode_of_payment", None)
                _amt = flt(_p.get("amount", 0) if isinstance(_p, dict) else getattr(_p, "amount", 0))
                if _mop and _amt > 0:
                    _split_map[_mop] = _split_map.get(_mop, 0) + _amt
            if _split_map:
                invoice_doc.set("payments", [])
                for _mop, _amt in _split_map.items():
                    _acct_info = get_payment_account(_mop, invoice_doc.company)
                    invoice_doc.append("payments", {
                        "mode_of_payment": _mop,
                        "amount": _amt,
                        "base_amount": _amt,
                        "type": "Cash",
                        "account": _acct_info.get("account") if _acct_info else "",
                    })

        # Re-enforce discount AFTER set_missing_values() which may reset it.
        # Include any manual per-item discounts folded into the invoice-level total.
        _discount_amount = flt(data.get("discount_amount") or 0) + _manual_item_discount_total
        if _discount_amount > 0:
            invoice_doc.discount_amount = _discount_amount
            invoice_doc.apply_discount_on = data.get("apply_discount_on") or "Grand Total"
            # Zero the percentage so calculate_taxes_and_totals() doesn't override
            # discount_amount with 1% × net_total from the pricing rule
            invoice_doc.additional_discount_percentage = 0

        # Calculate totals and apply discounts (with rounding disabled)
        invoice_doc.calculate_taxes_and_totals()

        # If calculate_taxes_and_totals() restored percentage and overrode discount,
        # directly correct grand_total without re-running calculate (avoids loop)
        if _discount_amount > 0 and flt(invoice_doc.discount_amount) != _discount_amount:
            invoice_doc.discount_amount = _discount_amount
            invoice_doc.additional_discount_percentage = 0
            invoice_doc.grand_total = flt(invoice_doc.net_total) - _discount_amount
            invoice_doc.base_grand_total = invoice_doc.grand_total
        if invoice_doc.grand_total is None:
            invoice_doc.grand_total = 0.0
        if invoice_doc.base_grand_total is None:
            invoice_doc.base_grand_total = 0.0

        # Anchor grand_total to ui_grand_total (primary path), or fall back to
        # round-to-nearest-100 for bare offline invoices that don't send it.
        # Only runs when a discount is present (invoice-level or item-level).
        # Exclude is_free_item lines — their discount_amount/100% represents the
        # "free" nature of a B1G1 item, not a real cashier-applied discount, and
        # including them would trigger rounding for B1G1 invoices that the UI
        # never rounds (the UI does not count free-item discount in totalDiscount).
        _has_item_discount = any(
            (flt(item.discount_amount) > 0 or flt(item.discount_percentage) > 0)
            and not item.get("is_free_item")
            for item in invoice_doc.items
        )
        if not invoice_doc.get("is_return") and (_discount_amount > 0 or _has_item_discount):
            gt = flt(invoice_doc.grand_total)
            ui_gt = flt(data.get("ui_grand_total") or 0) if data else 0
            if ui_gt > 0 and 0 < ui_gt <= gt:
                # Anchor grand_total to what the UI showed (= what the customer paid).
                # Covers both small rounding deltas and large item-level pricing rule
                # discounts where ERPNext recomputes net_total from price_list_rate
                # (ignoring our discounted item.rate), producing a gap larger than
                # any rounding tolerance.  The only guard we need: ui_gt must be
                # positive and not exceed ERPNext's computed total (can't discount to
                # a higher number than the list price).
                target_discount = flt(invoice_doc.net_total) + flt(invoice_doc.get("total_taxes_and_charges") or 0) - ui_gt
                invoice_doc.flags.pos_next_rounding_info = {
                    "rule": "Anchor grand_total to UI display value",
                    "before_rounding": gt,
                    "expected_rounded": ui_gt,
                    "applied": ui_gt != gt,
                    "difference": gt - ui_gt,
                }
                if ui_gt != gt and target_discount >= 0:
                    invoice_doc.discount_amount = target_discount
                    invoice_doc.grand_total = ui_gt
                    invoice_doc.base_grand_total = ui_gt
            elif round_discounted_total_enabled(pos_profile):
                # Fallback for bare offline invoices that don't send ui_grand_total.
                # Skipped when the POS Profile turns off "Round Discounted Total
                # to 100" — the POS then charges the exact total.
                # Use round-half-up (matches JS Math.round on the frontend), NOT
                # Python's built-in round() which uses banker's rounding.
                rounded_gt = math.floor(gt / 100 + 0.5) * 100
                invoice_doc.flags.pos_next_rounding_info = {
                    "rule": "Round to nearest 100 when discount applied",
                    "before_rounding": gt,
                    "expected_rounded": rounded_gt,
                    "applied": rounded_gt != gt,
                    "difference": gt - rounded_gt,
                }
                # Rounding UP gives a small negative discount. That is intended: it
                # is how the cashier's "Pembulatan +N" reaches the ERP, and ERPNext
                # books a negative discount on the credit side (GL stays balanced).
                if rounded_gt != gt:
                    rounding_diff = gt - rounded_gt  # positive = round down, negative = round up
                    invoice_doc.discount_amount = flt(invoice_doc.discount_amount) + rounding_diff
                    invoice_doc.grand_total = rounded_gt
                    invoice_doc.base_grand_total = rounded_gt

        # Set accounts for payment methods before saving
        for payment in invoice_doc.payments:
            mode_of_payment = payment.get("mode_of_payment")
            if mode_of_payment and not payment.get("account"):
                try:
                    account_info = get_payment_account(
                        mode_of_payment, invoice_doc.company
                    )
                    if account_info:
                        payment.account = account_info.get("account")
                except Exception as e:
                    frappe.log_error(
                        f"Failed to get payment account for {mode_of_payment}: {e}",
                        "Payment Account Lookup"
                    )

        # For return invoices, ensure payments are negative
        if invoice_doc.get("is_return"):
            # Return handling is primarily for Sales Invoice
            if doctype == "Sales Invoice" and invoice_doc.get("payments"):
                for payment in invoice_doc.payments:
                    payment.amount = -abs(payment.amount)
                    if payment.base_amount:
                        payment.base_amount = -abs(payment.base_amount)

                invoice_doc.paid_amount = flt(sum(p.amount for p in invoice_doc.payments))
                invoice_doc.base_paid_amount = flt(
                    sum(p.base_amount or 0 for p in invoice_doc.payments)
                )

        # Validate the POS Coupon(s) and record them on the invoice.
        _apply_pos_coupons(invoice_doc, data)

        # ERPNext might overwrite remarks for Returns during validation. Reinforce it.
        frontend_remarks = data.get("remarks")
        if frontend_remarks:
            invoice_doc.remarks = frontend_remarks

        # Force income_account before any save - ERPNext's own fallback can
        # leave it blank for items without a per-company Item Default, which
        # later fails validate_income_account(). Must run before the
        # warehouse split below so cloned rows inherit a correct value.
        normalize_item_income_accounts(invoice_doc, pos_profile)

        # Resolve any group warehouse (e.g. an outlet's rack umbrella) on item/
        # packed_item rows down to real leaf warehouses — ERPNext rejects group
        # warehouses on transaction lines. Also re-run in submit_invoice() since
        # a later .update(invoice) there can overwrite what's resolved here.
        resolve_invoice_warehouses(invoice_doc, pos_profile_doc)

        # Save as draft
        invoice_doc.flags.ignore_permissions = True
        frappe.flags.ignore_account_permission = True
        invoice_doc.docstatus = 0
        invoice_doc.save()

        return invoice_doc.as_dict()
    except Exception as e:
        frappe.log_error(frappe.get_traceback(), "Update Invoice Error")
        raise


@frappe.whitelist()
def get_pos_draft_invoices(pos_profile=None):
    """Fetch Draft Sales Invoices for a specific POS Profile including items."""
    if not pos_profile:
        return []
    invoices = frappe.get_all(
        "Sales Invoice",
        filters={"docstatus": 0, "is_pos": 1, "pos_profile": pos_profile},
        fields=[
            "name", "customer", "customer_name", "grand_total", "creation",
            "discount_amount", "additional_discount_percentage", "apply_discount_on",
            "currency",
        ]
    )

    if invoices:
        invoice_names = [inv.name for inv in invoices]
        all_items = frappe.get_all(
            "Sales Invoice Item",
            filters={"parent": ["in", invoice_names]},
            fields=[
                "parent", "item_code", "item_name", "qty", "rate", "amount",
                # price_list_rate is the PRE-discount price — it must travel back
                # to the cart so re-applied promos discount the original price,
                # not the already-discounted `rate` (which would double-discount).
                "price_list_rate", "discount_percentage", "discount_amount",
                "pricing_rules", "uom", "conversion_factor", "warehouse",
                "batch_no", "serial_no",
                # is_free_item must travel back so the cart can tell promo-generated
                # free rows from purchased rows. Without it, reopened drafts load free
                # rows (rate 0) as normal items and recursive rules (B1G1) count their
                # qty as purchased qty again on every re-evaluation (exponential growth).
                "is_free_item",
                # item_group/brand are required for offer eligibility checks
                # (e.g. "Item Group" / "Brand" apply_on rules) when the draft
                # is reopened and offers are re-evaluated against the cart.
                "item_group", "brand",
            ]
        )
        currency_by_invoice = {inv.name: inv.currency for inv in invoices}
        items_by_invoice = {}
        for item in all_items:
            # A pricing rule's margin is saved inside price_list_rate. Tell the
            # cart how much of it is margin so it reopens on the list price —
            # re-applied offers add the margin again.
            item.margin_amount = _saved_margin_per_unit(item, currency_by_invoice.get(item.parent))
            items_by_invoice.setdefault(item.parent, []).append(item)

        # Fetch customer_group for each unique customer so the frontend can
        # restore it on the reconstructed customer object — required for
        # "Customer Group" restricted offers to be re-evaluated correctly.
        customer_names = list({inv.customer for inv in invoices if inv.customer})
        customer_groups = {}
        if customer_names:
            for c in frappe.get_all(
                "Customer",
                filters={"name": ["in", customer_names]},
                fields=["name", "customer_group"],
            ):
                customer_groups[c.name] = c.customer_group

        for inv in invoices:
            inv.items = items_by_invoice.get(inv.name, [])
            inv.draft_id = inv.name
            inv.created_at = inv.creation
            inv.customer_group = customer_groups.get(inv.customer)

    return invoices


PENDING_TIMEOUT_MINUTES = 5  # Pending records older than this are considered stale


def _is_pending_expired(modified_time):
    """Check if a pending record has expired based on modified time."""
    if not modified_time:
        return True  # No timestamp means treat as expired
    age_minutes = (frappe.utils.now_datetime() - modified_time).total_seconds() / 60
    return age_minutes > PENDING_TIMEOUT_MINUTES


def _reuse_sync_record(sync_record_name):
    """Reset an existing sync record to Pending status for retry."""
    sync_doc = frappe.get_doc("Offline Invoice Sync", sync_record_name)
    sync_doc.status = "Pending"
    sync_doc.synced_at = None
    sync_doc.flags.ignore_permissions = True
    sync_doc.save()
    return {"already_synced": False, "sync_record_name": sync_record_name}


def _apply_discount_to_items(invoice_doc, discount_amount):
    """
    Distribute a transaction-level discount proportionally across all non-free items.

    Bakes the discount into item.rate / item.discount_amount (per-unit) so it
    survives ERPNext's set_pos_fields() and calculate_taxes_and_totals() resets.

    Key: set discount_percentage=0 so calculate_item_values() uses discount_amount
    (not percentage) to compute item.rate, preventing ERPNext from overriding.
    """
    items = [i for i in (invoice_doc.get("items") or []) if not i.get("is_free_item")]
    if not items:
        return

    discount_amount = flt(discount_amount)
    total_current_amount = sum(flt(i.amount or 0) for i in items)
    if not total_current_amount:
        return

    distributed = 0.0

    for idx, item in enumerate(items):
        qty = flt(item.qty or item.quantity or 1)
        price_list_rate = flt(item.price_list_rate or 0)
        current_rate = flt(item.rate or 0)
        current_amount = flt(item.amount or 0)

        # Proportional share based on current item amount
        if idx == len(items) - 1:
            item_share = flt(discount_amount - distributed, 2)  # remainder avoids drift
        else:
            item_share = flt(current_amount / total_current_amount * discount_amount, 2)

        # Per-unit additional discount from this item's share
        per_unit_reduction = flt(item_share / qty, 6) if qty else 0
        new_rate = flt(current_rate - per_unit_reduction, 6)

        # Total per-unit discount from price_list_rate to new_rate
        # ERPNext uses this when discount_percentage=0: rate = price_list_rate - discount_amount
        total_per_unit_discount = flt(price_list_rate - new_rate, 6) if price_list_rate else 0

        # Zero discount_percentage so ERPNext uses discount_amount (not pct) for rate calc
        item.discount_percentage = 0
        # Set per-unit discount_amount (ERPNext formula: rate = price_list_rate - discount_amount)
        item.discount_amount = total_per_unit_discount if price_list_rate else 0
        item.rate = new_rate
        item.amount = flt(new_rate * qty, 2)

        distributed = flt(distributed + item_share, 2)


def _ensure_offline_uniqueness(offline_id, pos_profile=None, customer=None):
    """
    Ensure offline invoice uniqueness with race condition protection.

    Uses a reservation pattern:
    1. Check if a sync record exists (with row-level lock)
    2. If synced with valid invoice, return existing invoice
    3. If synced but invoice deleted/invalid, allow retry
    4. If pending but expired (>5 min), allow retry
    5. If pending and active, reject (another request processing)
    6. If failed, allow retry
    7. If not exists, create pending reservation

    Args:
        offline_id: The unique offline ID from the client
        pos_profile: POS Profile name
        customer: Customer name

    Returns:
        dict with:
        - already_synced (bool): True if invoice was already synced
        - invoice_data (dict): Existing invoice data if already_synced
        - sync_record_name (str): Name of the sync record for this attempt
    """
    # Acquire row-level lock to prevent race conditions
    existing_sync = frappe.db.get_value(
        "Offline Invoice Sync",
        {"offline_id": offline_id},
        ["name", "sales_invoice", "status", "modified"],
        as_dict=True,
        for_update=True
    )

    if existing_sync:
        sync_status = existing_sync.get("status")
        sync_record_name = existing_sync.name

        # Handle Pending status
        if sync_status == "Pending":
            if _is_pending_expired(existing_sync.get("modified")):
                # Expired pending - allow retry
                return _reuse_sync_record(sync_record_name)
            else:
                # Active pending - reject with specific error code
                frappe.throw(
                    _("This invoice is currently being processed. Please wait."),
                    exc=frappe.ValidationError,
                    title="SYNC_IN_PROGRESS"
                )

        # Handle Failed status - allow retry
        if sync_status == "Failed":
            return _reuse_sync_record(sync_record_name)

        # Handle Synced status - verify invoice still valid
        if sync_status == "Synced" and existing_sync.sales_invoice:
            if frappe.db.exists("Sales Invoice", existing_sync.sales_invoice):
                existing_invoice = frappe.get_doc("Sales Invoice", existing_sync.sales_invoice)
                if existing_invoice.docstatus == 1:
                    return {
                        "already_synced": True,
                        "invoice_data": {
                            "name": existing_invoice.name,
                            "status": existing_invoice.docstatus,
                            "grand_total": existing_invoice.grand_total,
                            "total": existing_invoice.total,
                            "net_total": existing_invoice.net_total,
                            "outstanding_amount": getattr(existing_invoice, "outstanding_amount", 0),
                            "paid_amount": getattr(existing_invoice, "paid_amount", 0),
                            "change_amount": getattr(existing_invoice, "change_amount", 0),
                            "duplicate_prevented": True,
                            "offline_id": offline_id,
                        }
                    }

            # Synced record points to deleted/invalid invoice - allow retry
            return _reuse_sync_record(sync_record_name)

        # Unknown status or synced without invoice - allow retry
        return _reuse_sync_record(sync_record_name)

    # No existing record - create pending reservation
    try:
        pending_sync = frappe.get_doc({
            "doctype": "Offline Invoice Sync",
            "offline_id": offline_id,
            "sales_invoice": "",
            "pos_profile": pos_profile,
            "customer": customer,
            "status": "Pending",
        })
        pending_sync.flags.ignore_permissions = True
        pending_sync.insert()

        return {
            "already_synced": False,
            "sync_record_name": pending_sync.name
        }
    except frappe.DuplicateEntryError:
        # Race condition: another request just created the record
        # Retry the check to get the new record
        return _ensure_offline_uniqueness(offline_id, pos_profile, customer)


def _complete_offline_sync(sync_record_name, invoice_name):
    """
    Mark an offline sync record as completed after successful invoice submission.

    Args:
        sync_record_name: Name of the Offline Invoice Sync record
        invoice_name: Name of the submitted Sales Invoice
    """
    if not sync_record_name:
        return

    try:
        sync_doc = frappe.get_doc("Offline Invoice Sync", sync_record_name)
        sync_doc.sales_invoice = invoice_name
        sync_doc.status = "Synced"
        sync_doc.synced_at = frappe.utils.now_datetime()
        sync_doc.flags.ignore_permissions = True
        sync_doc.save()
    except Exception as error:
        frappe.log_error(
            title="Offline Sync Completion Error",
            message=f"Failed to complete sync record {sync_record_name} for invoice {invoice_name}: {str(error)}"
        )


def _cleanup_failed_sync(sync_record_name):
    """
    Mark a sync record as failed when invoice submission fails.

    Instead of deleting, we mark as 'failed' to:
    1. Preserve audit trail of sync attempts
    2. Allow manual investigation of failures
    3. Enable retry logic based on failure count

    Args:
        sync_record_name: Name of the Offline Invoice Sync record
    """
    if not sync_record_name:
        return

    try:
        sync_doc = frappe.get_doc("Offline Invoice Sync", sync_record_name)
        sync_doc.status = "Failed"
        sync_doc.synced_at = frappe.utils.now_datetime()
        sync_doc.flags.ignore_permissions = True
        sync_doc.save()
    except Exception as error:
        frappe.log_error(
            title="Offline Sync Cleanup Error",
            message=f"Failed to mark sync record {sync_record_name} as failed: {str(error)}"
        )


@frappe.whitelist()
def check_offline_invoice_synced(offline_id):
    """
    Check if an offline invoice has already been synced.

    This endpoint is called by the frontend before attempting to sync
    an offline invoice, preventing duplicate submissions.

    Args:
        offline_id: The unique offline ID to check

    Returns:
        dict with 'synced' (bool) and 'sales_invoice' (str or None)
    """
    from pos_next.pos_next.doctype.offline_invoice_sync.offline_invoice_sync import (
        OfflineInvoiceSync,
    )

    result = OfflineInvoiceSync.is_synced(offline_id)

    # Defensive check - ensure result is a dict
    if not result or not isinstance(result, dict):
        return {"synced": False, "sales_invoice": None}

    # Additionally verify the sales invoice still exists and is submitted
    if result.get("synced") and result.get("sales_invoice"):
        if frappe.db.exists("Sales Invoice", result["sales_invoice"]):
            docstatus = frappe.db.get_value(
                "Sales Invoice", result["sales_invoice"], "docstatus"
            )
            if docstatus == 1:  # Submitted
                return result

        # Invoice was deleted or not submitted, clear the sync record
        return {"synced": False, "sales_invoice": None}

    return result


# ==========================================
# Return Loyalty Point Reversal
# ==========================================


def _reverse_loyalty_points_for_return(invoice_doc):
    """Reverse loyalty points earned on the original invoice when a POS
    return is submitted, proportional to the returned amount.

    Rules:
    - points_to_reverse = original_points_earned × (return_amount / original_grand_total)
    - Rounded DOWN to the nearest integer
    - Only *earned* points (loyalty_points > 0 entries) are reversed —
      redeemed points stay consumed
    - If the original invoice earned 0 points, do nothing
    - Never blocks/errors the return — failures are logged only
    """
    if not invoice_doc.get("is_return") or not invoice_doc.get("return_against"):
        return

    original_name = invoice_doc.return_against

    try:
        original = frappe.db.get_value(
            "Sales Invoice", original_name,
            ["customer", "loyalty_program", "grand_total"],
            as_dict=True,
        )
        if not original or not original.loyalty_program:
            return

        # Only earn entries (redemption entries are negative and must stay untouched)
        earn_entries = frappe.get_all(
            "Loyalty Point Entry",
            filters={"invoice": original_name, "loyalty_points": [">", 0]},
            fields=["name", "loyalty_points", "expiry_date", "loyalty_program_tier", "company"],
            order_by="creation asc",
        )
        if not earn_entries:
            # Original invoice earned 0 points — nothing to reverse.
            return

        original_points_earned = sum(flt(e.loyalty_points) for e in earn_entries)
        original_grand_total = flt(original.grand_total)
        return_amount = abs(flt(invoice_doc.grand_total))

        if original_points_earned <= 0 or original_grand_total <= 0 or return_amount <= 0:
            return

        points_to_reverse = math.floor(original_points_earned * (return_amount / original_grand_total))
        if points_to_reverse <= 0:
            return

        reference = earn_entries[0]
        frappe.get_doc({
            "doctype": "Loyalty Point Entry",
            "customer": original.customer,
            "loyalty_program": original.loyalty_program,
            "loyalty_program_tier": reference.get("loyalty_program_tier"),
            "loyalty_points": -points_to_reverse,
            "purchase_amount": -return_amount,
            "expiry_date": reference.get("expiry_date"),
            "invoice_type": "Sales Invoice",
            "invoice": invoice_doc.name,
            "posting_date": invoice_doc.posting_date,
            "company": reference.get("company") or invoice_doc.company,
        }).insert(ignore_permissions=True)

    except Exception:
        # Never block the return — log for investigation only.
        frappe.log_error(
            title="POS Return Loyalty Point Reversal Error",
            message=(
                f"Return invoice  : {invoice_doc.name}\n"
                f"Original invoice: {original_name}\n"
                f"{frappe.get_traceback()}"
            ),
        )


# ==========================================
# Grand Total Mismatch Log — breakdown helpers
# ==========================================
# These build a self-explanatory, human-readable explanation of *why* the
# UI-shown grand_total differs from the grand_total ERPNext recorded, so the
# root cause (missing promo, rounding, discount math, etc.) can be identified
# from the log alone. Read-only: never modifies the invoice.


def _mismatch_promo_breakdown(invoice_doc):
    """Compare expected vs actual discount for each Pricing Rule applied to the invoice.

    Returns a list of dicts: name, title, type, expected, actual, difference.
    """
    item_rules = {}
    for item in invoice_doc.get("items") or []:
        for rule_name in cstr(item.get("pricing_rules") or "").split(","):
            rule_name = rule_name.strip()
            if rule_name:
                item_rules.setdefault(rule_name, []).append(item)

    if not item_rules:
        return []

    rules = frappe.get_all(
        "Pricing Rule",
        filters={"name": ["in", list(item_rules.keys())]},
        fields=[
            "name", "title", "apply_on", "price_or_product_discount",
            "discount_percentage", "discount_amount", "rate", "promotional_scheme",
        ],
    )
    rule_map = {r.name: r for r in rules}

    breakdown = []
    for rule_name, items in item_rules.items():
        rule = rule_map.get(rule_name)
        is_transaction = bool(rule) and rule.get("apply_on") == "Transaction"

        # "Give Product" rules work by adding a free item at 0 price — they have
        # no discount_percentage/discount_amount on the rule definition itself.
        # Comparing expected=0 vs actual=free_item.discount_amount gives a false
        # positive PROMO_ITEM_NOT_APPLIED classification, so skip them here.
        if rule and rule.get("price_or_product_discount") == "Product":
            continue

        if is_transaction:
            expected = 0.0
            if rule.get("discount_percentage"):
                expected = flt(invoice_doc.net_total) * flt(rule.discount_percentage) / 100
            elif rule.get("discount_amount"):
                expected = flt(rule.discount_amount)
            actual = flt(getattr(invoice_doc, "custom_promo_discount_amount", 0) or 0) or flt(invoice_doc.discount_amount)
            rule_type = "Transaction-level"
        else:
            expected = 0.0
            actual = 0.0
            for item in items:
                qty = flt(item.qty)
                price_list_rate = flt(item.price_list_rate)
                if rule and rule.get("discount_percentage"):
                    expected += price_list_rate * flt(rule.discount_percentage) / 100 * qty
                elif rule and rule.get("discount_amount"):
                    expected += flt(rule.discount_amount) * qty
                actual += flt(item.discount_amount) * qty
            rule_type = "Item-level"

        breakdown.append(frappe._dict({
            "name": rule_name,
            "title": (rule.get("title") if rule else None) or rule_name,
            "type": rule_type,
            "expected": expected,
            "actual": actual,
            "difference": actual - expected,
        }))

    return breakdown


def _mismatch_item_breakdown(invoice_doc):
    """Per-item rate/discount snapshot for the mismatch log."""
    rows = []
    for item in invoice_doc.get("items") or []:
        if item.get("is_free_item"):
            continue
        has_promo = bool(cstr(item.get("pricing_rules") or "").strip()) or bool(
            item.get("applied_promotional_schemes")
        )
        rows.append(frappe._dict({
            "item_code": item.item_code,
            "item_name": item.item_name,
            "price_list_rate": flt(item.price_list_rate),
            "discount_percentage": flt(item.discount_percentage),
            "discount_amount": flt(item.discount_amount),
            "rate": flt(item.rate),
            "promo_applied": has_promo,
        }))
    return rows


def _mismatch_classify(invoice_doc, data, ui_grand_total, sys_grand_total, promo_rows, rounding_info):
    """Best-effort classification of why the mismatch happened."""
    difference = sys_grand_total - ui_grand_total

    transaction_promo_gap = any(
        r.type == "Transaction-level" and abs(r.difference) > 1 for r in promo_rows
    )
    item_promo_gap = any(
        r.type == "Item-level" and abs(r.difference) > 1 for r in promo_rows
    )

    if transaction_promo_gap:
        return "PROMO_TRANSACTION_NOT_APPLIED"

    if item_promo_gap:
        return "PROMO_ITEM_NOT_APPLIED"

    if rounding_info and rounding_info.get("applied") and abs(difference) <= abs(rounding_info.get("difference") or 0) + 1:
        return "ROUNDING_DIFFERENCE"

    if abs(difference) <= 1:
        return "ROUNDING_DIFFERENCE"

    ui_discount = flt((data or {}).get("discount_amount") or 0)
    sys_discount = flt(invoice_doc.discount_amount)
    if abs(ui_discount - sys_discount) > 1:
        return "DISCOUNT_CALCULATION_ERROR"

    return "UNKNOWN"


def _build_grand_total_mismatch_breakdown(invoice_doc, data, ui_grand_total, sys_grand_total):
    """Build the full human-readable breakdown text + classification.

    Returns (breakdown_text, classification).
    """
    lines = []

    # ── 1. Promo / Price Rule Breakdown ──
    promo_rows = _mismatch_promo_breakdown(invoice_doc)
    lines.append("\n--- Promo / Price Rule Breakdown ---")
    if promo_rows:
        for r in promo_rows:
            lines.append(
                f"  [{r.type}] {r.title} ({r.name})\n"
                f"      Expected discount : {r.expected:,.2f}\n"
                f"      Actual discount   : {r.actual:,.2f}\n"
                f"      Difference        : {r.difference:+,.2f}"
            )
    else:
        lines.append("  (no Pricing Rules referenced on invoice items)")

    promo_da = flt(getattr(invoice_doc, "custom_promo_discount_amount", 0) or 0)
    if promo_da:
        lines.append(f"  Promo transaction discount (custom_promo_discount_amount): {promo_da:,.2f}")

    # ── 2. Item-level Discount Breakdown ──
    item_rows = _mismatch_item_breakdown(invoice_doc)
    lines.append("\n--- Item-level Discount Breakdown ---")
    if item_rows:
        for it in item_rows:
            lines.append(
                f"  {it.item_code} ({it.item_name})\n"
                f"      Price list rate : {it.price_list_rate:,.2f}\n"
                f"      Discount        : {it.discount_percentage:g}%  /  {it.discount_amount:,.2f} per unit\n"
                f"      Final rate      : {it.rate:,.2f}\n"
                f"      Promo applied   : {'Yes' if it.promo_applied else 'No'}"
            )
    else:
        lines.append("  (no items)")

    # ── 3. Transaction-level Discount Breakdown ──
    lines.append("\n--- Transaction-level Discount Breakdown ---")
    lines.append(f"  Additional discount %     : {flt(invoice_doc.additional_discount_percentage):g}")
    lines.append(f"  Additional discount amount: {flt(invoice_doc.discount_amount):,.2f}")
    lines.append(f"  Promo transaction discount: {promo_da:,.2f}")
    rounding_info = (invoice_doc.flags or {}).get("pos_next_rounding_info")
    if rounding_info and rounding_info.get("applied"):
        lines.append(
            "  Applied: BEFORE rounding (computed first, then rounding difference "
            "was folded back into discount_amount — see Rounding Analysis below)"
        )
    else:
        lines.append("  Applied: no rounding adjustment was folded into the discount")

    # ── 4. Rounding Analysis ──
    lines.append("\n--- Rounding Analysis ---")
    if rounding_info:
        lines.append(f"  Rounding rule active      : {rounding_info.get('rule')}")
        lines.append(f"  Value before rounding     : {flt(rounding_info.get('before_rounding')):,.2f}")
        lines.append(f"  Expected rounded value    : {flt(rounding_info.get('expected_rounded')):,.2f}")
        lines.append(f"  Actual value recorded     : {flt(invoice_doc.grand_total):,.2f}")
        lines.append(f"  Rounding difference       : {flt(rounding_info.get('difference')):+,.2f}")
        lines.append(f"  Rounding was applied      : {'Yes' if rounding_info.get('applied') else 'No'}")
    else:
        lines.append("  (custom round-to-100 rule did not run for this invoice — no discount present)")
    lines.append(f"  disable_rounded_total flag: {flt(getattr(invoice_doc, 'disable_rounded_total', ''))}")
    lines.append(f"  rounding_adjustment field : {flt(getattr(invoice_doc, 'rounding_adjustment', 0)):,.2f}")
    lines.append(f"  rounded_total field       : {flt(getattr(invoice_doc, 'rounded_total', 0)):,.2f}")

    # ── 5. Payment Breakdown ──
    lines.append("\n--- Payment Breakdown ---")
    payments = invoice_doc.get("payments") or []
    if payments:
        for p in payments:
            lines.append(f"  {p.mode_of_payment:<20}: {flt(p.amount):,.2f}")
    else:
        lines.append("  (no payment rows)")
    loyalty_amount = flt(getattr(invoice_doc, "loyalty_amount", 0) or 0)
    if loyalty_amount:
        lines.append(f"  Loyalty redemption amount : {loyalty_amount:,.2f}")
    change_amount = flt(getattr(invoice_doc, "change_amount", 0) or 0)
    paid_amount = flt(getattr(invoice_doc, "paid_amount", 0) or 0)
    lines.append(f"  Change amount             : {change_amount:,.2f}")
    lines.append(f"  Effective paid (paid - change): {paid_amount - change_amount:,.2f}")

    # ── 6. Mismatch Classification ──
    classification = _mismatch_classify(invoice_doc, data, ui_grand_total, sys_grand_total, promo_rows, rounding_info)
    lines.append("\n--- Mismatch Classification ---")
    lines.append(f"  {classification}")

    return "\n".join(lines), classification


# Rupiah-level slack: the client sums per-unit rate_with_tax while ERPNext
# recomputes grand_total from items + taxes, so they can drift by a few cents
# (the post-submit refund normalisation absorbs that drift).
_RETURN_REFUND_TOLERANCE = 1.0


def _validate_return_refund(invoice_doc, payments):
    """Refuse a POS return that hands back less cash than was collected.

    A return first eats into whatever the original invoice still owes;
    anything beyond that outstanding balance was paid by the customer and must
    be refunded through the return's payments. Without this, a client that
    misreads a piutang settled by Payment Entry as an unpaid credit sale can
    submit a return with no refund rows — the post-submit reconciliation then
    forces outstanding back to 0 and the cash given back is never booked.
    """
    original = frappe.db.get_value(
        "Sales Invoice",
        invoice_doc.return_against,
        ["outstanding_amount", "docstatus"],
        as_dict=True,
    )
    if not original or cint(original.docstatus) != 1:
        return

    return_amount = abs(flt(invoice_doc.grand_total))
    still_owed = max(0.0, flt(original.outstanding_amount))
    required = max(0.0, return_amount - still_owed)

    refunded = 0.0
    for p in payments or []:
        mop = p.get("mode_of_payment") if isinstance(p, dict) else getattr(p, "mode_of_payment", None)
        amt = flt(p.get("amount", 0) if isinstance(p, dict) else getattr(p, "amount", 0))
        if mop:
            refunded += abs(amt)

    if refunded + _RETURN_REFUND_TOLERANCE < required:
        frappe.throw(
            _(
                "Retur ini harus disertai refund {0}, karena invoice {1} sudah dibayar "
                "(refund yang diisi: {2}). Pilih cara refund, misalnya CASH, lalu simpan ulang. "
                "Kalau pilihan Refund Payment Methods tidak muncul, update aplikasi POS ke versi terbaru."
            ).format(
                frappe.format_value(required, {"fieldtype": "Currency"}),
                invoice_doc.return_against,
                frappe.format_value(refunded, {"fieldtype": "Currency"}),
            ),
            title=_("Refund Retur Belum Diisi"),
        )


@frappe.whitelist()
def submit_invoice(invoice=None, data=None):
    """Submit the invoice (Step 2)."""
    # Handle different calling conventions
    if invoice is None:
        if data:
            # Check if data is a JSON string containing both params
            data_parsed = json.loads(data) if isinstance(data, str) else data

            # frappe-ui might send all params nested in data
            if isinstance(data_parsed, dict):
                if "invoice" in data_parsed:
                    invoice = data_parsed.get("invoice")
                    data = data_parsed.get("data", {})
                elif "name" in data_parsed or "doctype" in data_parsed:
                    # Data itself might be the invoice
                    invoice = data_parsed
                    data = {}
                else:
                    frappe.throw(
                        _("Missing invoice parameter. Received data: {0}").format(
                            json.dumps(data_parsed, default=str)
                        )
                    )
            else:
                frappe.throw(_("Missing invoice parameter"))
        else:
            frappe.throw(_("Both invoice and data parameters are missing"))

    # Parse JSON strings if needed
    if isinstance(data, str):
        data = json.loads(data) if data and data != "{}" else {}
    if isinstance(invoice, str):
        invoice = json.loads(invoice)

    # Ensure invoice and data are dicts
    if not isinstance(invoice, dict):
        frappe.throw(_("Invalid invoice format"))
        return  # Never reached, but helps type checker
    if not isinstance(data, dict):
        data = {}

    pos_profile = invoice.get("pos_profile")
    doctype = invoice.get("doctype", "Sales Invoice")

    # Normalize pricing_rules before processing
    standardize_pricing_rules(invoice.get("items"))

    # ========================================================================
    # VALIDATE OPENING SHIFT IS STILL OPEN
    # ========================================================================
    # Prevents invoices from being submitted after the shift has been closed
    # on another terminal or browser tab.
    posa_pos_opening_shift = invoice.get("posa_pos_opening_shift")
    if posa_pos_opening_shift:
        shift_status = frappe.db.get_value(
            "POS Opening Shift", posa_pos_opening_shift, "status"
        )
        if shift_status == "Closed":
            frappe.throw(
                _("Shift POS {0} sudah ditutup. Harap refresh halaman dan buka shift baru.").format(
                    posa_pos_opening_shift
                ),
                title=_("Shift Sudah Ditutup")
            )

    # ========================================================================
    # OFFLINE INVOICE DEDUPLICATION
    # ========================================================================
    # Prevents duplicate invoice creation when the same offline invoice is
    # submitted multiple times (e.g., network retry, multiple tabs).
    # Uses a reservation pattern: create a "pending" record first, then
    # update to "synced" after successful submission.
    # ========================================================================
    offline_id = invoice.get("offline_id") or data.get("offline_id")
    sync_record_name = None

    if offline_id:
        dedup_result = _ensure_offline_uniqueness(
            offline_id=offline_id,
            pos_profile=pos_profile,
            customer=invoice.get("customer")
        )

        if dedup_result and dedup_result.get("already_synced"):
            # Invoice was already synced - return the existing invoice details
            return dedup_result.get("invoice_data", {})

        # Store the sync record name for later update
        sync_record_name = dedup_result.get("sync_record_name") if dedup_result else None

    # Track whether invoice was successfully submitted
    invoice_submitted = False

    try:
        invoice_name = invoice.get("name")

        # Idempotency guard (online retry): if this invoice was already
        # submitted by a previous attempt whose response never reached the
        # client (e.g. flaky connection), return it as-is instead of
        # re-running submit logic - which would error on an already-submitted
        # document and risk a second invoice being created for the same sale.
        if not offline_id and invoice_name and frappe.db.exists(doctype, invoice_name):
            existing_docstatus = frappe.db.get_value(doctype, invoice_name, "docstatus")
            if existing_docstatus == 1:
                return frappe.get_doc(doctype, invoice_name).as_dict()

        # Custom offline name (e.g. XPYREG130309430001) — not an OFFLINE- temp name
        custom_offline_name = (
            invoice_name
            if invoice_name and not invoice_name.startswith("OFFLINE-")
            else None
        )

        # Get or create invoice
        if not invoice_name or not frappe.db.exists(doctype, invoice_name):
            # See update_invoice(): a flag, not an argument, so the whitelisted
            # endpoint can't be used to pick arbitrary invoice names.
            frappe.flags.pos_next_offline_name = custom_offline_name
            try:
                created = update_invoice(json.dumps(invoice))
            finally:
                frappe.flags.pos_next_offline_name = None
            if not created or not isinstance(created, dict):
                frappe.throw(_("Failed to create invoice draft"))
            auto_name = created.get("name")
            if not auto_name:
                frappe.throw(_("Failed to get invoice name from draft"))

            # Rename auto-generated draft to our custom offline name
            if custom_offline_name and auto_name != custom_offline_name:
                try:
                    # rebuild_search=False: the default enqueues
                    # rebuild_for_doctype for the whole doctype on every rename,
                    # which deadlocks __global_search under multi-cashier load.
                    # The new name is indexed by save()/submit() below.
                    frappe.rename_doc(
                        doctype, auto_name, custom_offline_name,
                        force=True, rebuild_search=False
                    )
                    invoice_name = custom_offline_name
                except Exception as rename_err:
                    frappe.log_error(
                        f"Failed to rename {auto_name} to {custom_offline_name}: {rename_err}",
                        "Offline Invoice Rename"
                    )
                    invoice_name = auto_name

                # Drop only the stale global search row of the draft name.
                # Kept outside the rename try so a failure here can't send
                # invoice_name back to auto_name, which no longer exists.
                if invoice_name == custom_offline_name:
                    try:
                        frappe.db.delete("__global_search", {"doctype": doctype, "name": auto_name})
                    except Exception as gs_err:
                        frappe.log_error(
                            f"Failed to delete global search entry for {auto_name}: {gs_err}",
                            "Offline Invoice Rename"
                        )
            else:
                invoice_name = auto_name

            invoice_doc = frappe.get_doc(doctype, invoice_name)
        else:
            invoice_doc = frappe.get_doc(doctype, invoice_name)
            invoice_doc.update(invoice)


        # Ensure update_stock is set for Sales Invoice
        if doctype == "Sales Invoice":
            invoice_doc.update_stock = 1

        # For return invoices, set update_outstanding_for_self = 0
        # This ensures the GL entry's against_voucher points to the original invoice,
        # which properly reduces the original invoice's outstanding amount and
        # sets its status to "Credit Note Issued"
        if invoice_doc.get("is_return") and invoice_doc.get("return_against"):
            invoice_doc.update_outstanding_for_self = 0

        # Redirect revenue GL entries to the right account: custom_retur for
        # returns, company default for regular sales. Some items have
        # income_account = 'Retur Penjualan' in tabItem Default which
        # ERPNext picks up automatically for non-return transactions too.
        normalize_item_income_accounts(invoice_doc, pos_profile)

        # Copy accounting dimensions from POS Profile if not already set
        if pos_profile and not invoice_doc.get("branch"):
            try:
                pos_profile_doc = frappe.get_cached_doc("POS Profile", pos_profile)
                if hasattr(pos_profile_doc, "branch") and pos_profile_doc.branch:
                    invoice_doc.branch = pos_profile_doc.branch
                    # Also set branch on all items for GL entries
                    for item in invoice_doc.get("items", []):
                        if not item.get("branch"):
                            item.branch = pos_profile_doc.branch
            except Exception as e:
                # Branch is optional, log and continue
                frappe.log_error(
                    f"Failed to set branch from POS Profile {pos_profile}: {e}",
                    "POS Profile Branch"
                )

        # Resolve any group warehouse down to real leaf warehouses. This is the
        # final guard before persistence — it re-runs the same resolution done
        # in update_invoice() because the "draft already exists" branch above
        # (invoice_doc.update(invoice)) replaces the whole items child table
        # with whatever the frontend/offline-sync payload sent, which can
        # reintroduce an unresolved group warehouse. Every submission path
        # (fresh sale, resumed draft, offline sync — all of which call
        # submit_invoice()) converges here before .submit() below.
        if pos_profile:
            try:
                _submit_pos_profile_doc = frappe.get_cached_doc("POS Profile", pos_profile)
                resolve_invoice_warehouses(invoice_doc, _submit_pos_profile_doc)
            except Exception as e:
                frappe.log_error(
                    f"POS Next: failed to resolve invoice warehouses for {invoice_doc.get('name')}: {e}",
                    "POS Warehouse Resolution"
                )

        # Fix payment amounts BEFORE save.
        # ERPNext's set_pos_fields() loads ALL payment methods from POS Profile with amount=0.
        # The correct amounts live in data.payments (sent by frontend as backup).
        # Build a map of {mode_of_payment: amount} from data.payments, then rebuild
        # invoice_doc.payments so validate() inside save() computes the right paid_amount.
        #
        # For return invoices: SKIP this block entirely. ERPNext requires payment amounts
        # to be negative for returns, but set_pos_fields() resets them during validate().
        # Payment records are written directly to DB after submission instead.
        _is_return_inv = bool(invoice_doc.get("is_return"))
        if doctype == "Sales Invoice" and not _is_return_inv:
            # data.payments is the authoritative source (cart state from frontend)
            fb_src = data.get("payments") or invoice.get("payments") or []
            fb_map = {}
            for p in fb_src:
                mop = p.get("mode_of_payment") if isinstance(p, dict) else getattr(p, "mode_of_payment", None)
                amt = flt(p.get("amount", 0) if isinstance(p, dict) else getattr(p, "amount", 0))
                if mop and amt > 0:
                    fb_map[mop] = fb_map.get(mop, 0) + amt

            if fb_map:
                invoice_doc.set("payments", [])
                for mop, amt in fb_map.items():
                    account_info = get_payment_account(mop, invoice_doc.company)
                    invoice_doc.append("payments", {
                        "mode_of_payment": mop,
                        "amount": amt,
                        "base_amount": amt,
                        "type": "Cash",
                        "account": account_info.get("account") if account_info else "",
                    })
                # Signal validate() not to restore stale DB payments — we already
                # have the correct amounts from the frontend here.
                invoice_doc.flags.pos_next_payments_locked = True

        # Set accounts for all payment methods before saving
        if doctype == "Sales Invoice" and hasattr(invoice_doc, "payments"):
            for payment in invoice_doc.payments:
                if payment.mode_of_payment and not payment.account:
                    account_info = get_payment_account(
                        payment.mode_of_payment, invoice_doc.company
                    )
                    if account_info:
                        payment.account = account_info.get("account")

        # Handle sales team (multiple sales persons)
        sales_team_data = invoice.get("sales_team") or data.get("sales_team")
        if sales_team_data and isinstance(sales_team_data, list):
            # Clear existing sales team entries
            invoice_doc.sales_team = []

            # Add new sales team entries
            for member in sales_team_data:
                if member and isinstance(member, dict):
                    invoice_doc.append("sales_team", {
                        "sales_person": member.get("sales_person"),
                        "allocated_percentage": member.get("allocated_percentage", 0),
                    })

        # POS Coupon usage is counted in CustomSalesInvoice.on_submit / on_cancel
        # (one count per coupon in custom_pos_coupons), so it stays in step with the
        # invoice and is not double-counted on retries.

        # Auto-set batch numbers for returns
        _auto_set_return_batches(invoice_doc)

        # Handle write-off amount if provided
        write_off_amount = flt(data.get("write_off_amount") or invoice.get("write_off_amount") or 0)
        if write_off_amount > 0 and doctype == "Sales Invoice":
            # Get write-off account and cost center from POS Profile
            if pos_profile:
                try:
                    pos_profile_doc = frappe.get_cached_doc("POS Profile", pos_profile)
                    write_off_account = pos_profile_doc.write_off_account
                    write_off_cost_center = pos_profile_doc.write_off_cost_center
                    write_off_limit = flt(pos_profile_doc.write_off_limit or 0)

                    # Validate write-off amount is within limit
                    if write_off_limit > 0 and write_off_amount > write_off_limit:
                        frappe.throw(
                            _("Write-off amount {0} exceeds limit {1}").format(
                                write_off_amount, write_off_limit
                            )
                        )

                    # Set write-off fields on invoice
                    if write_off_account:
                        invoice_doc.write_off_account = write_off_account
                        invoice_doc.write_off_cost_center = write_off_cost_center
                        invoice_doc.write_off_amount = write_off_amount
                        invoice_doc.base_write_off_amount = write_off_amount  # Assuming same currency
                except Exception as e:
                    frappe.log_error(
                        f"Failed to apply write-off from POS Profile {pos_profile}: {e}",
                        "POS Write-Off Error"
                    )

        # Handle loyalty point redemption missing accounts
        loyalty_amount = flt(data.get("loyalty_amount") or invoice.get("loyalty_amount") or 0)
        if loyalty_amount > 0 and doctype == "Sales Invoice":
            # Ensure loyalty_program is set on the doc (frontend may send it in data/invoice)
            if not invoice_doc.get("loyalty_program"):
                lp = data.get("loyalty_program") or invoice.get("loyalty_program")
                if lp:
                    invoice_doc.loyalty_program = lp

            if not invoice_doc.get("loyalty_redemption_account") and pos_profile:
                # POS Settings is a per-profile doctype — query by pos_profile
                ps = frappe.db.get_value(
                    "POS Settings",
                    {"pos_profile": pos_profile},
                    ["loyalty_redemption_account", "loyalty_redemption_cost_center"],
                    as_dict=True,
                )
                if ps and ps.get("loyalty_redemption_account"):
                    invoice_doc.loyalty_redemption_account = ps.loyalty_redemption_account
                    if not invoice_doc.get("loyalty_redemption_cost_center") and ps.get("loyalty_redemption_cost_center"):
                        invoice_doc.loyalty_redemption_cost_center = ps.loyalty_redemption_cost_center

            if not invoice_doc.get("loyalty_redemption_account") and invoice_doc.get("loyalty_program"):
                # Fallback: Loyalty Program expense_account
                expense_account = frappe.db.get_value(
                    "Loyalty Program", invoice_doc.loyalty_program, "expense_account"
                )
                if expense_account:
                    invoice_doc.loyalty_redemption_account = expense_account

            if not invoice_doc.get("loyalty_redemption_account"):
                frappe.throw(
                    _(
                        "Loyalty redemption account not configured. "
                        "Please set 'Expense Account' on Loyalty Program '{0}' "
                        "or configure it in POS Settings."
                    ).format(invoice_doc.get("loyalty_program") or "")
                )

        # Check if POS Settings allows negative stock
        pos_settings_allow_negative = False
        if pos_profile:
            pos_settings_allow_negative = cint(
                frappe.db.get_value(
                    "POS Settings",
                    {"pos_profile": pos_profile},
                    "allow_negative_stock"
                ) or 0
            )

        # Validate stock availability only if negative stock is not allowed
        if not pos_settings_allow_negative:
            _validate_stock_on_invoice(invoice_doc)

        # ERPNext might overwrite remarks for Returns during validation. Reinforce it.
        frontend_remarks = invoice.get("remarks") or data.get("remarks")
        if frontend_remarks:
            invoice_doc.remarks = frontend_remarks

        # Use the discount_amount already on invoice_doc (set by update_invoice, which folds
        # per-item discounts into it). Fall back to data.discount_amount only when invoice_doc
        # carries nothing (e.g. a bare offline invoice that bypassed update_invoice).
        discount_amount = flt(invoice_doc.discount_amount or 0) or flt(data.get("discount_amount") or 0)
        if discount_amount > 0:
            invoice_doc.discount_amount = discount_amount
            invoice_doc.additional_discount_percentage = 0
            invoice_doc.apply_discount_on = (
                data.get("apply_discount_on") or invoice.get("apply_discount_on") or "Grand Total"
            )
            invoice_doc.flags.pos_next_discount_amount = discount_amount

            # Wire discount account from POS Profile to balance the discount GL entry.
            # Use has_column() first to avoid MySQL 1054 errors on non-existent fields.
            if pos_profile:
                _diskon_akun = None
                for _fn in ("custom_diskon_akun", "diskon_akun", "discount_account"):
                    if not frappe.db.has_column("POS Profile", _fn):
                        continue
                    try:
                        _val = frappe.db.get_value("POS Profile", pos_profile, _fn)
                        if _val:
                            _diskon_akun = _val
                            break
                    except Exception:
                        pass
                if _diskon_akun:
                    meta = frappe.get_meta("Sales Invoice")
                    if meta.has_field("additional_discount_account"):
                        invoice_doc.additional_discount_account = _diskon_akun
                    invoice_doc.flags.pos_next_diskon_akun = _diskon_akun

        # Populate the Pricing Rule Detail child table for audit trail.
        # applied_audit_rules: [{rule, item_code}] sent by frontend covering
        # item-level (cart item.pricing_rules) and transaction-level rules.
        try:
            audit_rules = data.get("applied_audit_rules") or []
            if audit_rules:
                pr_fieldname = None
                for _f in frappe.get_meta("Sales Invoice").fields:
                    if _f.fieldtype == "Table" and _f.options == "Pricing Rule Detail":
                        pr_fieldname = _f.fieldname
                        break

                if pr_fieldname:
                    invoice_doc.set(pr_fieldname, [])
                    seen_keys = set()
                    for entry in audit_rules:
                        rule_name = (entry.get("rule") or "").strip()
                        item_code = (entry.get("item_code") or "").strip()
                        key = f"{rule_name}::{item_code}"
                        if rule_name and key not in seen_keys:
                            seen_keys.add(key)
                            invoice_doc.append(pr_fieldname, {
                                "pricing_rule": rule_name,
                                "item_code": item_code,
                            })
        except Exception:
            frappe.log_error(frappe.get_traceback(), "POS Next: pricing_rule_details ERROR")

        # Store promo transaction discount separately for GL routing.
        # This lets get_gl_entries split: promo → custom_discount_account,
        # manual → diskon_akun (Potongan Penjualan).
        # Offline sync sends data={} — fall back to invoice-level field so the
        # promo amount saved in the offline payload still reaches this path.
        promo_da = flt(data.get("promo_discount_amount") or invoice.get("promo_discount_amount") or 0)
        if frappe.db.has_column("Sales Invoice", "custom_promo_discount_amount"):
            invoice_doc.custom_promo_discount_amount = promo_da

        # Resolve the promo account from transaction-level rules now (while we
        # still have applied_audit_rules). Store in flags so get_gl_entries can
        # read it — the pricing_rules child table gets cleared by ERPNext's
        # validate() with ignore_pricing_rule=1 before GL entries are made.
        if promo_da > 0:
            for entry in (data.get("applied_audit_rules") or []):
                rule_name = (entry.get("rule") or "").strip()
                if rule_name and not (entry.get("item_code") or "").strip():
                    try:
                        acct = frappe.db.get_value(
                            "Pricing Rule", rule_name, "custom_discount_account"
                        )
                        if acct:
                            invoice_doc.flags.pos_next_promo_account = acct
                            break
                    except Exception:
                        pass

        # Prevent ERPNext's pricing rule engine from firing during save/submit.
        # set_pos_fields() (called on every validate) resets ignore_pricing_rule
        # from POS Profile (usually 0). Our set_pos_fields() override re-enforces
        # it to 1 when pos_next_ignore_pricing_rule flag is set.
        invoice_doc.ignore_pricing_rule = 1
        invoice_doc.flags.ignore_pricing_rule = True
        invoice_doc.flags.pos_next_ignore_pricing_rule = True

        # Lock grand_total to what the cashier confirmed (ui_grand_total).
        # ERPNext's validate() → calculate_taxes_and_totals() recalculates
        # grand_total on every save/submit cycle, overriding the anchoring done
        # in update_invoice(). Setting this flag here (on the in-memory object
        # before save()) makes it survive both the pre-submit save() AND submit()
        # — same Python object — so CustomSalesInvoice.validate() can enforce it
        # regardless of how many recalculation cycles ERPNext runs.
        _ui_gt_lock = flt(data.get("ui_grand_total") or 0)
        if _ui_gt_lock > 0 and not cint(invoice_doc.get("is_return")):
            invoice_doc.flags.pos_next_ui_grand_total = _ui_gt_lock

        # Save before submit
        invoice_doc.flags.ignore_permissions = True
        frappe.flags.ignore_account_permission = True
        _guard_refund = bool(
            doctype == "Sales Invoice"
            and invoice_doc.get("is_return")
            and invoice_doc.get("return_against")
        )
        if _guard_refund:
            frappe.db.savepoint("pos_next_return_refund")
        invoice_doc.save()

        # Needs the grand_total that save() just computed; roll back to the
        # savepoint so a refused return never lingers as a draft.
        if _guard_refund:
            try:
                _validate_return_refund(invoice_doc, invoice.get("payments"))
            except frappe.ValidationError:
                frappe.db.rollback(save_point="pos_next_return_refund")
                raise

        invoice_doc.submit()
        invoice_submitted = True

        # Reload to get post-GL-reconciliation values (outstanding_amount, etc.)
        try:
            invoice_doc = frappe.get_doc(invoice_doc.doctype, invoice_doc.name)
        except Exception:
            pass

        # ── Return Invoice: Force-Write Payment Records ───────────────────────
        # ERPNext's set_pos_fields() (called on every validate/save) reloads all
        # payment methods from POS Profile with amount=0, wiping whatever the
        # frontend sent.  For return invoices we must write refund payment records
        # directly to DB after submission so the closing shift can deduct the
        # correct expected_amount per payment method.
        if invoice_doc.get("is_return") and doctype == "Sales Invoice":
            _return_payments = invoice.get("payments") or []
            if _return_payments:
                try:
                    frappe.db.delete("Sales Invoice Payment", {"parent": invoice_doc.name})
                    _refund_total = 0
                    for _i, _p in enumerate(_return_payments):
                        _mop = _p.get("mode_of_payment") if isinstance(_p, dict) else getattr(_p, "mode_of_payment", None)
                        _amt = flt(_p.get("amount", 0) if isinstance(_p, dict) else getattr(_p, "amount", 0))
                        if not _mop or abs(_amt) < 0.01:
                            continue
                        _acct_info = get_payment_account(_mop, invoice_doc.company)
                        _acct = _acct_info.get("account") if _acct_info else ""
                        _now = frappe.utils.now()
                        _user = frappe.session.user
                        frappe.db.sql(
                            """INSERT INTO `tabSales Invoice Payment`
                               (name, parent, parenttype, parentfield, idx,
                                mode_of_payment, amount, base_amount, account,
                                `type`, `default`, docstatus,
                                creation, modified, modified_by, owner)
                               VALUES (%s, %s, %s, %s, %s,
                                       %s, %s, %s, %s,
                                       %s, %s, %s,
                                       %s, %s, %s, %s)""",
                            (
                                frappe.generate_hash(length=10),
                                invoice_doc.name, "Sales Invoice", "payments", _i + 1,
                                _mop, -abs(_amt), -abs(_amt), _acct,
                                "Cash", 0, 1,
                                _now, _now, _user, _user,
                            )
                        )
                        _refund_total += abs(_amt)

                    if _refund_total > 0:
                        # Normalize: ensure SUM(payments.amount) == grand_total.
                        # The frontend computes returnTotal from rate_with_tax (per-unit);
                        # ERPNext recomputes grand_total during validate from items + taxes.
                        # Per-unit rounding in discount/tax splits can cause a small drift.
                        # Absorb the difference in the last payment row so the closing
                        # shift payment reconciliation stays consistent with grand_total.
                        _actual_gt = abs(flt(invoice_doc.grand_total))
                        if _actual_gt > 0 and abs(_refund_total - _actual_gt) > 0.01:
                            _diff = _actual_gt - _refund_total
                            frappe.db.sql(
                                """UPDATE `tabSales Invoice Payment`
                                   SET amount = amount - %s, base_amount = base_amount - %s
                                   WHERE parent = %s
                                   ORDER BY idx DESC LIMIT 1""",
                                (_diff, _diff, invoice_doc.name),
                            )
                            _refund_total = _actual_gt

                        frappe.db.set_value(
                            "Sales Invoice", invoice_doc.name,
                            {
                                "paid_amount": -_refund_total,
                                "base_paid_amount": -_refund_total,
                                "outstanding_amount": 0,
                            },
                            update_modified=False,
                        )
                        invoice_doc.paid_amount = -_refund_total
                        invoice_doc.outstanding_amount = 0
                        # Recompute & persist status (bypassed by the raw db_set above)
                        invoice_doc.set_status(update=True)
                except Exception as _re:
                    frappe.log_error(
                        f"POS Return {invoice_doc.name}: {_re}\n{frappe.get_traceback()}",
                        "POS Return Payment Fix"
                    )

            # ── Reconcile outstanding amounts ───────────────────────────────
            # With update_outstanding_for_self = 0, ERPNext books the return's
            # GL entries against the original invoice (against_voucher = original).
            # This has two side effects we must correct here:
            #
            # 1. Return invoice outstanding: ERPNext sets outstanding = grand_total
            #    (negative) during validate, before our payment records are written.
            #    The force-write block above already resets this for normal returns,
            #    but credit-sale returns (no payments) still fall through.
            #
            # 2. Original invoice outstanding: ERPNext's update_outstanding_amounts
            #    finds the return's GL credit against the original and makes
            #    original.outstanding negative.  Since POS returns are immediate
            #    cash refunds, both invoices must show outstanding = 0.

            # Fix return invoice
            if abs(flt(invoice_doc.outstanding_amount)) > 0.01:
                try:
                    frappe.db.set_value(
                        "Sales Invoice", invoice_doc.name,
                        {"outstanding_amount": 0},
                        update_modified=False,
                    )
                    invoice_doc.outstanding_amount = 0
                    invoice_doc.set_status(update=True)
                except Exception as _e_ret:
                    frappe.log_error(
                        f"POS Return: failed to zero outstanding on {invoice_doc.name}: {_e_ret}",
                        "POS Return Outstanding",
                    )

            # Fix original invoice (only when outstanding went negative — positive
            # outstanding means a genuine credit-sale that should keep its balance)
            _return_against = invoice_doc.get("return_against")
            if _return_against:
                try:
                    _orig_os = flt(frappe.db.get_value(
                        "Sales Invoice", _return_against, "outstanding_amount"
                    ))
                    if _orig_os < -0.01:
                        frappe.db.set_value(
                            "Sales Invoice", _return_against,
                            {"outstanding_amount": 0},
                            update_modified=False,
                        )
                        _orig_doc = frappe.get_doc("Sales Invoice", _return_against)
                        _orig_doc.set_status(update=True)
                except Exception as _e_orig:
                    frappe.log_error(
                        f"POS Return: failed to reconcile original {_return_against}: {_e_orig}",
                        "POS Return Reconciliation",
                    )

            # Reverse loyalty points earned on the original invoice,
            # proportional to the returned amount (never blocks the return).
            _reverse_loyalty_points_for_return(invoice_doc)

        # ── Grand Total Mismatch Log (read-only — NO auto-correction) ────────
        # Compare the grand_total the UI displayed/confirmed (sent by frontend
        # as data.ui_grand_total) with the grand_total ERPNext actually
        # recorded after submit, purely for investigation/audit purposes.
        # IMPORTANT: this must never write to the invoice — a previous
        # auto-correction here ended up overwriting CORRECT, balanced invoices
        # with a wrong total (race condition between the cashier-confirmed
        # total and async promo recalculation — now fixed at the source via
        # lockOffersForCheckout in posCart.js). Log only; do not touch data.
        try:
            from pos_next import __version__ as _app_version
            ui_grand_total = flt(data.get("ui_grand_total") or 0)
            sys_grand_total = flt(invoice_doc.grand_total or 0)

            if ui_grand_total and abs(ui_grand_total - sys_grand_total) > 1:
                try:
                    breakdown_text, classification = _build_grand_total_mismatch_breakdown(
                        invoice_doc, data, ui_grand_total, sys_grand_total
                    )
                except Exception:
                    breakdown_text = f"\n(breakdown unavailable: {frappe.get_traceback()})\n"
                    classification = "UNKNOWN"

                frappe.log_error(
                    title="POS Grand Total Mismatch",
                    message=(
                        f"App v{_app_version}\n\n"
                        f"Invoice     : {invoice_doc.name}\n"
                        f"Customer    : {invoice_doc.customer}\n"
                        f"POS Profile : {invoice_doc.pos_profile}\n\n"
                        f"UI showed   : {ui_grand_total:,.0f}   ← what cashier saw/confirmed\n"
                        f"System has  : {sys_grand_total:,.0f}   ← what was recorded\n"
                        f"Difference  : {sys_grand_total - ui_grand_total:+,.0f}\n\n"
                        f"UI discount_amount    : {flt(data.get('discount_amount') or 0):,.0f}\n"
                        f"System discount_amount: {flt(invoice_doc.discount_amount):,.0f}\n"
                        f"Net total   : {flt(invoice_doc.net_total):,.0f}\n"
                        f"Paid amount : {flt(getattr(invoice_doc, 'paid_amount', 0)):,.0f}\n"
                        f"Outstanding : {flt(getattr(invoice_doc, 'outstanding_amount', 0)):,.0f}\n"
                        f"Additional discount %: {flt(invoice_doc.additional_discount_percentage)}\n"
                        f"\nMismatch reason: {classification}\n"
                        f"{breakdown_text}\n"
                        f"\n[LOG ONLY — invoice was NOT modified]\n"
                    ),
                )
        except Exception:
            # Never let logging break invoice submission
            frappe.log_error(
                f"POS Grand Total Mismatch Log failed: {frappe.get_traceback()}",
                "POS Grand Total Mismatch Log Error",
            )

        # Complete the offline sync record
        if sync_record_name:
            _complete_offline_sync(sync_record_name, invoice_doc.name)

        # Handle credit redemption after successful submission
        customer_credit_dict = data.get("customer_credit_dict") or invoice.get("customer_credit_dict")
        redeemed_customer_credit = data.get("redeemed_customer_credit") or invoice.get("redeemed_customer_credit")

        if redeemed_customer_credit and customer_credit_dict:
            try:
                from pos_next.api.credit_sales import redeem_customer_credit
                redeem_customer_credit(invoice_doc.name, customer_credit_dict)
            except Exception as credit_error:
                frappe.log_error(
                    title="Credit Redemption Error",
                    message=f"Invoice: {invoice_doc.name}, Error: {str(credit_error)}\n{frappe.get_traceback()}"
                )
                # Don't fail the entire transaction, just log the error
                frappe.msgprint(
                    _("Invoice submitted successfully but credit redemption failed. Please contact administrator."),
                    alert=True,
                    indicator="orange"
                )

        # Return complete invoice details
        result = {
            "name": invoice_doc.name,
            "status": invoice_doc.docstatus,
            "grand_total": invoice_doc.grand_total,
            "total": invoice_doc.total,
            "net_total": invoice_doc.net_total,
            "outstanding_amount": getattr(invoice_doc, "outstanding_amount", 0),
            "paid_amount": getattr(invoice_doc, "paid_amount", 0),
            "change_amount": getattr(invoice_doc, "change_amount", 0),
        }

        # Include offline_id in response for client-side tracking
        if offline_id:
            result["offline_id"] = offline_id

        return result

    except Exception as e:
        # Enrich the error log with enough context to find/identify an invoice
        # that may have been created as a Draft before the failure (e.g. if
        # submit() itself failed) - no auto-recovery, just visibility.
        _details = []
        _doc = locals().get("invoice_doc")
        if _doc is not None:
            try:
                _details.append(f"Invoice: {_doc.name} (docstatus={_doc.docstatus})")
                _details.append(f"Customer: {_doc.get('customer')}")
                _details.append(f"Grand Total: {_doc.get('grand_total')}")
                _items = [
                    f"{it.item_code} x{it.qty}" for it in (_doc.get('items') or [])
                ]
                _details.append(f"Items: {_items}")
            except Exception:
                pass
        if offline_id:
            _details.append(f"Offline ID: {offline_id}")
        if pos_profile:
            _details.append(f"POS Profile: {pos_profile}")

        _message = frappe.get_traceback()
        if _details:
            _message = "\n".join(_details) + "\n\n" + _message

        frappe.log_error(_message, "Submit Invoice Error")
        raise

    finally:
        # Cleanup sync record if invoice was not successfully submitted
        if sync_record_name and not invoice_submitted:
            _cleanup_failed_sync(sync_record_name)


# ==========================================
# Invoice History Management
# ==========================================


@frappe.whitelist()
def get_invoice(invoice_name):
	"""
	Get a single invoice with all details for POS.

	Args:
		invoice_name: Sales Invoice name

	Returns:
		Complete invoice document with items and payments
	"""
	if not invoice_name:
		frappe.throw(_("Invoice name is required"))

	if not frappe.db.exists("Sales Invoice", invoice_name):
		frappe.throw(_("Invoice {0} does not exist").format(invoice_name))

	# Check permissions
	if not frappe.has_permission("Sales Invoice", "read", invoice_name):
		frappe.throw(_("You don't have permission to view this invoice"))

	# Get invoice document
	invoice = frappe.get_doc("Sales Invoice", invoice_name)

	return invoice.as_dict()


@frappe.whitelist()
def get_invoice_loyalty_points(invoice_name):
	"""Get loyalty points earned in a transaction and customer total balance."""
	if not invoice_name:
		frappe.throw(_("Invoice name is required"))

	invoice = frappe.get_cached_doc("Sales Invoice", invoice_name)
	if not invoice.loyalty_program:
		return {"earned_points": 0, "total_points": 0}

	# Points earned in this specific transaction
	earned_entries = frappe.get_all(
		"Loyalty Point Entry",
		filters={"invoice": invoice_name, "loyalty_points": [">", 0]},
		fields=["loyalty_points"],
	)
	earned_points = int(sum(flt(e.loyalty_points) for e in earned_entries))

	# Total customer balance (non-expired)
	total_result = frappe.db.sql(
		"""
		SELECT COALESCE(SUM(loyalty_points), 0) AS total
		FROM `tabLoyalty Point Entry`
		WHERE customer = %s AND loyalty_program = %s
		  AND (expiry_date >= CURDATE() OR expiry_date IS NULL)
		""",
		(invoice.customer, invoice.loyalty_program),
		as_dict=1,
	)
	total_points = int(flt(total_result[0].total)) if total_result else 0

	return {"earned_points": earned_points, "total_points": total_points}


@frappe.whitelist()
def get_invoices(
	pos_profile,
	limit=50,
	offset=0,
	search=None,
	customer=None,
	date_from=None,
	date_to=None,
	status=None,
	product=None,
):
	"""
	Get list of invoices for a POS Profile with pagination support.

	Args:
		pos_profile: POS Profile name
		limit: Page size (default 50)
		offset: Number of rows to skip (default 0)
		search: Optional search term matched against invoice name and customer
			(name/customer/customer_name).
		customer: Optional exact customer (name) filter.
		date_from: Optional posting_date >= filter (YYYY-MM-DD).
		date_to: Optional posting_date <= filter (YYYY-MM-DD).
		status: Optional invoice status filter (e.g. "Paid", "Unpaid").
		product: Optional item_code/item_name filter - matches invoices
			containing a matching line item.

		When any of search/customer/date_from/date_to/status/product is
		provided, pagination is bypassed and all matching invoices (up to
		MAX_SEARCH_RESULTS) are returned - the user never has to "Load More"
		before filtering.

	Returns:
		List of invoices with details
	"""
	if not pos_profile:
		frappe.throw(_("POS Profile is required"))

	# Check if user has access to this POS Profile
	has_access = frappe.db.exists(
		"POS Profile User",
		{"parent": pos_profile, "user": frappe.session.user}
	)

	if not has_access and not frappe.has_permission("Sales Invoice", "read"):
		frappe.throw(_("You don't have access to this POS Profile"))

	search = (search or "").strip()
	customer = (customer or "").strip()
	date_from = (date_from or "").strip()
	date_to = (date_to or "").strip()
	status = (status or "").strip()
	product = (product or "").strip()

	has_filters = bool(search or customer or date_from or date_to or status or product)

	conditions = ["pos_profile = %(pos_profile)s", "docstatus = 1", "is_pos = 1"]
	params = {"pos_profile": pos_profile}

	if search:
		conditions.append(
			"(name LIKE %(search)s OR customer LIKE %(search)s OR customer_name LIKE %(search)s)"
		)
		params["search"] = f"%{search}%"

	if customer:
		conditions.append("customer = %(customer)s")
		params["customer"] = customer

	if date_from:
		conditions.append("posting_date >= %(date_from)s")
		params["date_from"] = date_from

	if date_to:
		conditions.append("posting_date <= %(date_to)s")
		params["date_to"] = date_to

	if status:
		conditions.append("status = %(status)s")
		params["status"] = status

	if product:
		# Non-correlated IN subquery: scans tabSales Invoice Item once, not once per invoice row
		conditions.append("""
			`tabSales Invoice`.name IN (
				SELECT DISTINCT parent FROM `tabSales Invoice Item`
				WHERE item_code LIKE %(product)s OR item_name LIKE %(product)s
			)
		""")
		params["product"] = f"%{product}%"

	where_clause = " AND ".join(conditions)

	if has_filters:
		MAX_SEARCH_RESULTS = 500
		params["limit"] = MAX_SEARCH_RESULTS
		limit_clause = "LIMIT %(limit)s"
	else:
		params["limit"] = cint(limit)
		params["offset"] = cint(offset)
		limit_clause = "LIMIT %(limit)s OFFSET %(offset)s"

	invoices = frappe.db.sql(f"""
		SELECT
			name,
			customer,
			customer_name,
			posting_date,
			posting_time,
			grand_total,
			paid_amount,
			outstanding_amount,
			status,
			docstatus,
			is_return,
			return_against,
			custom_shipping_address,
			custom_serving
		FROM
			`tabSales Invoice`
		WHERE
			{where_clause}
		ORDER BY
			posting_date DESC,
			posting_time DESC
		{limit_clause}
	""", params, as_dict=True)

	# Load items for all invoices in a single batch query
	if invoices:
		invoice_names = [inv.name for inv in invoices]
		all_items = frappe.db.sql("""
			SELECT
				parent,
				item_code,
				item_name,
				qty,
				rate,
				amount
			FROM
				`tabSales Invoice Item`
			WHERE
				parent IN %(names)s
			ORDER BY
				parent, idx
		""", {"names": invoice_names}, as_dict=True)
		items_by_invoice = {}
		for item in all_items:
			items_by_invoice.setdefault(item.parent, []).append(item)
		for invoice in invoices:
			invoice.items = items_by_invoice.get(invoice.name, [])

	return invoices


# ==========================================
# Draft Invoice Management
# ==========================================


@frappe.whitelist()
def get_draft_invoices(pos_opening_shift, doctype="Sales Invoice"):
    """Get all draft invoices for a POS opening shift."""
    filters = {
        "docstatus": 0,
    }

    # Add pos_opening_shift filter if the field exists
    if frappe.db.has_column(doctype, "pos_opening_shift"):
        filters["pos_opening_shift"] = pos_opening_shift

    # Performance: Get all invoice names first
    invoices_list = frappe.get_list(
        doctype,
        filters=filters,
        fields=["name"],
        limit_page_length=0,
        order_by="modified desc",
    )

    # Performance: Batch load all documents at once using get_cached_doc
    # This leverages Frappe's internal caching and is faster than individual queries
    data = []
    for invoice in invoices_list:
        data.append(frappe.get_cached_doc(doctype, invoice["name"]))

    return data


def _delete_draft_with_retry(doctype, name, max_attempts=3):
    """Delete a draft doc, retrying on MySQL deadlock.

    Deleting a Sales Invoice touches shared rows (tabSeries, for reverting
    the naming counter; __global_search) that many concurrent checkouts can
    collide on when they each delete the draft they just replaced — this
    produces frequent "Deadlock found when trying to get lock" errors under
    normal multi-cashier load. Those failures were previously silent
    (frontend only logs a warning) and left the draft orphaned in the
    database. Retrying a few times with a small backoff clears almost all
    of them without the caller needing to know anything changed.
    """
    import random
    import time

    last_error = None
    for attempt in range(max_attempts):
        try:
            frappe.delete_doc(doctype, name, force=True, ignore_permissions=True)
            return True
        except frappe.QueryDeadlockError as e:
            last_error = e
            frappe.db.rollback()
            time.sleep(0.15 * (attempt + 1) + random.uniform(0, 0.15))

    frappe.log_error(
        f"POS Next: failed to delete {doctype} {name} after {max_attempts} retries: {last_error}",
        "POS Draft Delete Deadlock",
    )
    return False


@frappe.whitelist()
def delete_invoice(invoice):
    """Delete draft invoice."""
    doctype = "Sales Invoice"

    if not frappe.db.exists(doctype, invoice):
        frappe.throw(_("Invoice {0} does not exist").format(invoice))

    # Check if it's a draft
    if frappe.db.get_value(doctype, invoice, "docstatus") != 0:
        frappe.throw(_("Cannot delete submitted invoice {0}").format(invoice))

    if not _delete_draft_with_retry(doctype, invoice):
        frappe.throw(_("Invoice {0} could not be deleted right now - please try again").format(invoice))

    return _("Invoice {0} Deleted").format(invoice)


@frappe.whitelist()
def cleanup_old_drafts(pos_profile=None, max_age_hours=24):
    """
    Clean up old draft invoices to prevent stock reservation issues.
    Deletes drafts older than max_age_hours (default 24 hours).
    """
    from datetime import datetime, timedelta

    doctype = "Sales Invoice"
    cutoff_time = datetime.now() - timedelta(hours=int(max_age_hours))

    filters = {
        "docstatus": 0,  # Draft only
        "modified": ["<", cutoff_time.strftime("%Y-%m-%d %H:%M:%S")],
    }

    # Optionally filter by POS profile
    if pos_profile:
        filters["pos_profile"] = pos_profile

    # Get old drafts
    old_drafts = frappe.get_all(
        doctype,
        filters=filters,
        fields=["name", "modified"],
        limit_page_length=100,  # Safety limit
    )

    deleted_count = 0
    for draft in old_drafts:
        try:
            if _delete_draft_with_retry(doctype, draft["name"]):
                deleted_count += 1
        except Exception as e:
            frappe.log_error(
                f"Failed to delete draft {draft['name']}: {str(e)}",
                "Draft Cleanup Error",
            )

    return {
        "deleted": deleted_count,
        "message": f"Cleaned up {deleted_count} old draft invoices",
    }


# ==========================================
# Return Invoice Management
# ==========================================


@frappe.whitelist()
def get_returnable_invoices(limit=50, pos_profile=None):
    """Get list of invoices that have items available for return.
    Filters by return validity period if configured in POS Settings.

    Uses query builder with LEFT JOINs to calculate original and returned quantities
    in a single query. Returns invoices where total_original_qty > total_returned_qty.
    """
    from frappe.query_builder.functions import Sum, Coalesce, Abs
    from frappe.query_builder import Case
    from frappe.utils import add_days, today

    # Check return validity days from POS Settings
    return_validity_days = _get_return_validity_days(pos_profile)

    # Define tables
    si = frappe.qb.DocType("Sales Invoice")
    si_item = frappe.qb.DocType("Sales Invoice Item")
    ret_si = frappe.qb.DocType("Sales Invoice").as_("ret_si")
    ret_item = frappe.qb.DocType("Sales Invoice Item").as_("ret_item")

    # Build query with query builder
    query = (
        frappe.qb.from_(si)
        .left_join(si_item).on(si_item.parent == si.name)
        .left_join(ret_si).on(
            (ret_si.return_against == si.name)
            & (ret_si.docstatus == 1)
            & (ret_si.is_return == 1)
        )
        .left_join(ret_item).on(
            (ret_item.parent == ret_si.name)
            & ((ret_item.sales_invoice_item == si_item.name) | (ret_item.item_code == si_item.item_code))
        )
        .select(
            si.name,
            si.customer,
            si.customer_name,
            si.contact_mobile,
            si.posting_date,
            si.grand_total,
            si.status,
            Coalesce(Sum(Case().when(ret_item.qty.isnotnull(), Abs(ret_item.qty)).else_(0)), 0).as_("total_returned_qty"),
            Coalesce(Sum(Case().when(si_item.qty.isnotnull(), si_item.qty).else_(0)), 0).as_("total_original_qty"),
        )
        .where(
            (si.docstatus == 1)
            & (si.is_return == 0)
            & (si.is_pos == 1)
        )
        .groupby(si.name)
        .orderby(si.posting_date, order=frappe.qb.desc)
        .orderby(si.creation, order=frappe.qb.desc)
        .limit(cint(limit))
    )

    # Add date filter if return validity is configured
    if return_validity_days > 0:
        cutoff_date = add_days(today(), -return_validity_days)
        query = query.where(si.posting_date >= cutoff_date)

    # Execute and filter results with HAVING equivalent (post-filter)
    results = query.run(as_dict=True)

    # Filter: only include invoices where original qty > returned qty
    returnable_invoices = [
        inv for inv in results
        if flt(inv.get("total_original_qty", 0)) > flt(inv.get("total_returned_qty", 0))
    ]

    return returnable_invoices


@frappe.whitelist()
def search_invoice_by_number(search_term, pos_profile=None):
    """Search for invoices by invoice number across the entire database.
    No date restrictions - searches all returnable invoices matching the term.

    Uses query builder with LEFT JOINs to calculate remaining returnable quantities.
    Only returns invoices that have items available for return.

    Args:
        search_term: Invoice number or partial number to search for (min 3 chars)
        pos_profile: Optional POS profile for context (reserved for future use)

    Returns:
        List of matching invoices with return availability info (max 10 results)
    """
    from frappe.query_builder.functions import Sum, Coalesce, Abs
    from frappe.query_builder import Case

    if not search_term or len(search_term) < 3:
        return []

    search_term = cstr(search_term).strip()

    # Define tables
    si = frappe.qb.DocType("Sales Invoice")
    si_item = frappe.qb.DocType("Sales Invoice Item")
    ret_si = frappe.qb.DocType("Sales Invoice").as_("ret_si")
    ret_item = frappe.qb.DocType("Sales Invoice Item").as_("ret_item")

    # Build query with query builder
    query = (
        frappe.qb.from_(si)
        .left_join(si_item).on(si_item.parent == si.name)
        .left_join(ret_si).on(
            (ret_si.return_against == si.name)
            & (ret_si.docstatus == 1)
            & (ret_si.is_return == 1)
        )
        .left_join(ret_item).on(
            (ret_item.parent == ret_si.name)
            & ((ret_item.sales_invoice_item == si_item.name) | (ret_item.item_code == si_item.item_code))
        )
        .select(
            si.name,
            si.customer,
            si.customer_name,
            si.contact_mobile,
            si.posting_date,
            si.grand_total,
            si.status,
            Coalesce(Sum(Case().when(ret_item.qty.isnotnull(), Abs(ret_item.qty)).else_(0)), 0).as_("total_returned_qty"),
            Coalesce(Sum(Case().when(si_item.qty.isnotnull(), si_item.qty).else_(0)), 0).as_("total_original_qty"),
        )
        .where(
            (si.docstatus == 1)
            & (si.is_return == 0)
            & (si.is_pos == 1)
            & (si.name.like(f"%{search_term}%"))
        )
        .groupby(si.name)
        .orderby(si.posting_date, order=frappe.qb.desc)
        .orderby(si.creation, order=frappe.qb.desc)
        .limit(10)
    )

    results = query.run(as_dict=True)

    # Filter: only include invoices where original qty > returned qty
    matching_invoices = [
        inv for inv in results
        if flt(inv.get("total_original_qty", 0)) > flt(inv.get("total_returned_qty", 0))
    ]

    return matching_invoices


@frappe.whitelist()
def check_invoice_return_validity(invoice_name):
    """Check if an invoice is within the return validity period.

    Returns detailed information for the UI to display, including:
    - valid: Boolean indicating if return is allowed
    - error_type: 'not_found' or 'return_period_expired' if invalid
    - Additional context (invoice_date, days_since, allowed_days) for expired returns
    """
    from frappe.utils import date_diff, getdate, formatdate

    # Fetch only the fields needed for validation
    si = frappe.qb.DocType("Sales Invoice")
    invoice_data = (
        frappe.qb.from_(si)
        .select(si.pos_profile, si.posting_date)
        .where(si.name == invoice_name)
    ).run(as_dict=True)

    if not invoice_data:
        return {
            "valid": False,
            "error_type": "not_found",
            "message": _("Invoice {0} does not exist").format(invoice_name)
        }

    invoice_info = invoice_data[0]

    # Check return validity period from POS Settings
    if invoice_info.pos_profile:
        return_validity_days = _get_return_validity_days(invoice_info.pos_profile)

        if return_validity_days > 0:
            days_since_invoice = date_diff(getdate(nowdate()), getdate(invoice_info.posting_date))
            if days_since_invoice > return_validity_days:
                return {
                    "valid": False,
                    "error_type": "return_period_expired",
                    "invoice_name": invoice_name,
                    "invoice_date": formatdate(invoice_info.posting_date),
                    "days_since": days_since_invoice,
                    "allowed_days": return_validity_days,
                    "message": _("Return period has expired")
                }

    return {"valid": True}


@frappe.whitelist()
def get_invoice_for_return(invoice_name):
    """Get invoice with return tracking - calculates remaining qty for each item.
    Also validates return validity period based on POS Settings.

    Returns the full invoice document with each item's qty adjusted to show
    only the remaining returnable quantity (original qty minus already returned).
    """
    from frappe.utils import date_diff, getdate
    from frappe.query_builder.functions import Sum, Abs, Coalesce

    # Validate invoice exists and get fields needed for return period check
    si = frappe.qb.DocType("Sales Invoice")
    invoice_check = (
        frappe.qb.from_(si)
        .select(si.pos_profile, si.posting_date)
        .where(si.name == invoice_name)
    ).run(as_dict=True)

    if not invoice_check:
        frappe.throw(_("Invoice {0} does not exist").format(invoice_name))

    invoice_info = invoice_check[0]

    # Check return validity period from POS Settings
    if invoice_info.pos_profile:
        return_validity_days = _get_return_validity_days(invoice_info.pos_profile)

        if return_validity_days > 0:
            days_since_invoice = date_diff(getdate(nowdate()), getdate(invoice_info.posting_date))
            if days_since_invoice > return_validity_days:
                frappe.throw(
                    _("Return period has expired. Invoice {0} was created {1} days ago. "
                      "Returns are only allowed within {2} days of purchase.").format(
                        invoice_name, days_since_invoice, return_validity_days
                    )
                )

    # Aggregate quantities already returned from previous return invoices.
    # Uses COALESCE to match by sales_invoice_item (row ID) first, then item_code as fallback.
    ret_si = frappe.qb.DocType("Sales Invoice")
    ret_item = frappe.qb.DocType("Sales Invoice Item")

    returned_qty_results = (
        frappe.qb.from_(ret_si)
        .inner_join(ret_item).on(ret_item.parent == ret_si.name)
        .select(
            Coalesce(ret_item.sales_invoice_item, ret_item.item_code).as_("key_field"),
            Sum(Abs(ret_item.qty)).as_("returned_qty")
        )
        .where(
            (ret_si.return_against == invoice_name)
            & (ret_si.docstatus == 1)
            & (ret_si.is_return == 1)
        )
        .groupby(Coalesce(ret_item.sales_invoice_item, ret_item.item_code))
    ).run(as_dict=True)

    returned_qty = {row["key_field"]: flt(row["returned_qty"]) for row in returned_qty_results}

    # Get the full invoice document (needed for complete response)
    invoice = frappe.get_doc("Sales Invoice", invoice_name)
    invoice_dict = invoice.as_dict()

    # Calculate remaining quantities
    updated_items = []
    for item in invoice_dict.get("items", []):
        # Check how much has been returned using the item's name (row ID)
        already_returned = returned_qty.get(item.name, 0)
        remaining_qty = flt(item.qty) - already_returned

        if remaining_qty > 0:
            item_copy = item.copy()
            item_copy["original_qty"] = item.qty
            item_copy["qty"] = remaining_qty
            item_copy["already_returned"] = already_returned
            updated_items.append(item_copy)

    invoice_dict["items"] = updated_items
    return invoice_dict


def _parse_item_wise_tax_detail(raw_detail):
    """Parse item_wise_tax_detail from string or dict format."""
    if not raw_detail:
        return {}
    if isinstance(raw_detail, str):
        return json.loads(raw_detail)
    return raw_detail


def _build_item_tax_map(taxes: list) -> dict:
    """Build item_code -> tax_amount map from taxes child table.

    Args:
        taxes: List of tax row dicts containing item_wise_tax_detail

    Returns:
        Dict mapping item_code to total tax amount (absolute value)

    Note:
        item_wise_tax_detail format: {"ITEM-CODE": [tax_rate, tax_amount]}
        Return documents have negative amounts, hence abs() is used.
    """
    from collections import defaultdict
    tax_map = defaultdict(float)

    for tax_row in taxes:
        try:
            details = _parse_item_wise_tax_detail(tax_row.get("item_wise_tax_detail"))
            for item_code, (_, tax_amount) in details.items():
                tax_map[item_code] += abs(flt(tax_amount))
        except (json.JSONDecodeError, TypeError, ValueError, KeyError):
            continue

    return dict(tax_map)


@frappe.whitelist()
def prepare_return_invoice(invoice_name, pos_opening_shift=None):
    """Prepare a return invoice using ERPNext's make_sales_return.

    This uses ERPNext's standard return document creation which properly copies
    all child tables including:
    - sales_team: For correct commission reversal on returned items
    - taxes: For correct tax reversal
    - Other child tables maintained by ERPNext

    The function validates:
    - Invoice exists and is submitted (docstatus = 1)
    - Invoice is not already a return
    - Return is within the validity period (if configured in POS Settings)

    Args:
        invoice_name: The original Sales Invoice name to create return against
        pos_opening_shift: The current POS Opening Shift name

    Returns:
        dict: The prepared return invoice document with:
            - items: Only items with remaining_qty > 0 (not fully returned)
            - _original_invoice: Reference data from original invoice (payments, amounts)
            - Each item includes original_qty, already_returned, and remaining_qty
    """
    from frappe.utils import date_diff, getdate
    from frappe.query_builder.functions import Sum, Abs, Coalesce
    from erpnext.accounts.doctype.sales_invoice.sales_invoice import make_sales_return

    # Validate invoice and get fields needed for return period check
    si = frappe.qb.DocType("Sales Invoice")
    invoice_check = (
        frappe.qb.from_(si)
        .select(
            si.docstatus,
            si.is_return,
            si.pos_profile,
            si.posting_date,
            si.is_pos,
            si.grand_total,
            si.paid_amount,
            si.outstanding_amount,
            si.status,
            si.customer,
            si.customer_name,
            si.net_total,
            si.total_taxes_and_charges
        )
        .where(si.name == invoice_name)
    ).run(as_dict=True)

    if not invoice_check:
        frappe.throw(_("Invoice {0} does not exist").format(invoice_name))

    invoice_info = invoice_check[0]

    # Validate docstatus
    if invoice_info.docstatus != 1:
        frappe.throw(_("Invoice must be submitted to create a return"))

    # Check if it's already a return
    if invoice_info.is_return:
        frappe.throw(_("Cannot create return against a return invoice"))

    # Check return validity period from POS Settings
    if invoice_info.pos_profile:
        return_validity_days = _get_return_validity_days(invoice_info.pos_profile)

        if return_validity_days > 0:
            days_since_invoice = date_diff(getdate(nowdate()), getdate(invoice_info.posting_date))
            if days_since_invoice > return_validity_days:
                frappe.throw(
                    _("Return period has expired. Invoice {0} was created {1} days ago. "
                      "Returns are only allowed within {2} days of purchase.").format(
                        invoice_name, days_since_invoice, return_validity_days
                    )
                )

    # Use ERPNext's make_sales_return to create properly mapped return document
    # This automatically copies sales_team, taxes, and other child tables
    return_doc = make_sales_return(invoice_name)

    # Set POS-specific fields
    if pos_opening_shift:
        return_doc.posa_pos_opening_shift = pos_opening_shift

    # Ensure POS flags are set
    return_doc.is_pos = invoice_info.is_pos
    return_doc.pos_profile = invoice_info.pos_profile

    # Aggregate quantities already returned from previous return invoices
    ret_si = frappe.qb.DocType("Sales Invoice")
    ret_item = frappe.qb.DocType("Sales Invoice Item")

    returned_qty_results = (
        frappe.qb.from_(ret_si)
        .inner_join(ret_item).on(ret_item.parent == ret_si.name)
        .select(
            Coalesce(ret_item.sales_invoice_item, ret_item.item_code).as_("key_field"),
            Sum(Abs(ret_item.qty)).as_("returned_qty")
        )
        .where(
            (ret_si.return_against == invoice_name)
            & (ret_si.docstatus == 1)
            & (ret_si.is_return == 1)
        )
        .groupby(Coalesce(ret_item.sales_invoice_item, ret_item.item_code))
    ).run(as_dict=True)

    returned_qty_map = {row["key_field"]: flt(row["returned_qty"]) for row in returned_qty_results}

    # Convert to dict and update items with remaining quantities
    return_dict = return_doc.as_dict()

    # Fetch original invoice payments for refund handling in frontend
    si_payment = frappe.qb.DocType("Sales Invoice Payment")
    payments_data = (
        frappe.qb.from_(si_payment)
        .select(
            si_payment.mode_of_payment,
            si_payment.amount,
            si_payment.base_amount,
            si_payment.account
        )
        .where(si_payment.parent == invoice_name)
    ).run(as_dict=True)

    # Include original invoice data for reference (payments, amounts, etc.)
    # grand_total/outstanding_amount/status are queried fresh above (not cached),
    # so this reflects the invoice's real payment state right now — including
    # any piutang collected after the original sale via the AR-collection flow
    # (pos_next.api.partial_payments), which the frontend uses to decide whether
    # a return should refund cash or reduce the outstanding receivable.
    return_dict["_original_invoice"] = {
        "name": invoice_name,
        "grand_total": invoice_info.grand_total,
        "paid_amount": invoice_info.paid_amount,
        "outstanding_amount": invoice_info.outstanding_amount,
        "status": invoice_info.status,
        "customer": invoice_info.customer,
        "customer_name": invoice_info.customer_name,
        "posting_date": invoice_info.posting_date,
        "payments": payments_data,
        "net_total": invoice_info.net_total,
        "total_taxes_and_charges": invoice_info.total_taxes_and_charges,
    }

    item_tax_map = _build_item_tax_map(return_dict.get("taxes", []))

    def process_return_item(item):
        """Process single item for return, returns None if not returnable."""
        item_ref = item.get("sales_invoice_item") or item.get("item_code")
        original_qty = abs(flt(item.get("qty", 0)))
        remaining_qty = original_qty - returned_qty_map.get(item_ref, 0)

        if remaining_qty <= 0:
            return None

        original_rate = flt(item.get("rate"), 3)
        price_list_rate = flt(item.get("price_list_rate") or original_rate, 3)
        net_rate = flt(item.get("net_rate") or original_rate, 3)
        # ERPNext validates that return rate <= original item rate.
        # net_rate is normally <= rate (discount applied), so we use it as the
        # submitted rate for accurate refund amount.  In the rare case where
        # net_rate > rate (e.g. surcharge stored as negative discount), cap to
        # rate so ERPNext validation passes.
        submitted_rate = flt(min(net_rate, original_rate), 3)
        discount_per_unit = flt(price_list_rate - net_rate, 3)
        tax_per_unit = flt(item_tax_map.get(item.get("item_code"), 0) / original_qty, 3) if original_qty else 0

        return {
            **item,
            "original_qty": original_qty,
            "already_returned": original_qty - remaining_qty,
            "remaining_qty": remaining_qty,
            "qty": -remaining_qty,
            "price_list_rate": price_list_rate,
            "rate": submitted_rate,
            "discount_per_unit": discount_per_unit,
            "amount": flt(submitted_rate * -remaining_qty, 3),
            "tax_per_unit": tax_per_unit,
            "rate_with_tax": flt(net_rate + tax_per_unit, 3),
        }

    return_dict["items"] = [
        processed for item in return_dict.get("items", [])
        if (processed := process_return_item(item)) is not None
    ]

    # Check if all items have been fully returned
    if not return_dict["items"]:
        frappe.throw(_("All items from this invoice have already been returned"))

    return return_dict


@frappe.whitelist()
def search_invoices_for_return(
    invoice_name=None,
    company=None,
    customer_name=None,
    customer_id=None,
    mobile_no=None,
    from_date=None,
    to_date=None,
    min_amount=None,
    max_amount=None,
    page=1,
    doctype="Sales Invoice",
):
    """Search for invoices that can be returned with pagination.

    Supports filtering by:
    - invoice_name: Partial match on invoice number
    - company: Exact match
    - customer_name, customer_id, mobile_no: Partial match (OR condition)
    - from_date, to_date: Date range
    - min_amount, max_amount: Amount range

    Returns invoices with their items adjusted to show remaining returnable quantities.
    """
    from frappe.query_builder.functions import Sum, Abs, Count

    page = cint(page) or 1
    page_length = 100
    start = (page - 1) * page_length

    # Build main invoice query
    si = frappe.qb.DocType(doctype)

    # Start building the query
    query = (
        frappe.qb.from_(si)
        .select(
            si.name,
            si.customer,
            si.customer_name,
            si.posting_date,
            si.grand_total,
            si.status
        )
        .where(
            (si.docstatus == 1)
            & (si.is_return == 0)
        )
        .orderby(si.posting_date, order=frappe.qb.desc)
        .orderby(si.name, order=frappe.qb.desc)
        .limit(page_length)
        .offset(start)
    )

    # Add company filter
    if company:
        query = query.where(si.company == company)

    # Add invoice name filter
    if invoice_name:
        query = query.where(si.name.like(f"%{invoice_name}%"))

    # Add date range filters
    if from_date and to_date:
        query = query.where(si.posting_date.between(from_date, to_date))
    elif from_date:
        query = query.where(si.posting_date >= from_date)
    elif to_date:
        query = query.where(si.posting_date <= to_date)

    # Add amount filters
    if min_amount and max_amount:
        query = query.where(si.grand_total.between(float(min_amount), float(max_amount)))
    elif min_amount:
        query = query.where(si.grand_total >= float(min_amount))
    elif max_amount:
        query = query.where(si.grand_total <= float(max_amount))

    # Search customers matching any of the provided criteria (OR logic)
    if customer_name or customer_id or mobile_no:
        cust = frappe.qb.DocType("Customer")
        cust_query = frappe.qb.from_(cust).select(cust.name).limit(100)

        # Build OR conditions for customer search
        cust_conditions = []
        if customer_name:
            cust_conditions.append(cust.customer_name.like(f"%{customer_name}%"))
        if customer_id:
            cust_conditions.append(cust.name.like(f"%{customer_id}%"))
        if mobile_no:
            cust_conditions.append(cust.mobile_no.like(f"%{mobile_no}%"))

        # Combine with OR
        if cust_conditions:
            combined_condition = cust_conditions[0]
            for cond in cust_conditions[1:]:
                combined_condition = combined_condition | cond
            cust_query = cust_query.where(combined_condition)

        customers = cust_query.run(as_dict=True)
        customer_ids = [c.name for c in customers]

        if customer_ids:
            query = query.where(si.customer.isin(customer_ids))
        else:
            return {"invoices": [], "has_more": False}

    # Execute main query
    invoices_list = query.run(as_dict=True)

    if not invoices_list:
        return {"invoices": [], "has_more": False}

    invoice_names = [inv["name"] for inv in invoices_list]

    # Count total matching invoices for pagination
    count_query = (
        frappe.qb.from_(si)
        .select(Count(si.name).as_("total"))
        .where(
            (si.docstatus == 1)
            & (si.is_return == 0)
        )
    )

    # Re-apply the same filters for count
    if company:
        count_query = count_query.where(si.company == company)
    if invoice_name:
        count_query = count_query.where(si.name.like(f"%{invoice_name}%"))
    if from_date and to_date:
        count_query = count_query.where(si.posting_date.between(from_date, to_date))
    elif from_date:
        count_query = count_query.where(si.posting_date >= from_date)
    elif to_date:
        count_query = count_query.where(si.posting_date <= to_date)
    if min_amount and max_amount:
        count_query = count_query.where(si.grand_total.between(float(min_amount), float(max_amount)))
    elif min_amount:
        count_query = count_query.where(si.grand_total >= float(min_amount))
    elif max_amount:
        count_query = count_query.where(si.grand_total <= float(max_amount))
    if customer_name or customer_id or mobile_no:
        if customer_ids:
            count_query = count_query.where(si.customer.isin(customer_ids))

    count_result = count_query.run(as_dict=True)
    total_count = count_result[0].total if count_result else 0

    # Batch fetch returned quantities for all invoices in current page
    ret_si = frappe.qb.DocType(doctype)
    ret_item = frappe.qb.DocType(f"{doctype} Item")

    returned_qty_results = (
        frappe.qb.from_(ret_si)
        .inner_join(ret_item).on(ret_item.parent == ret_si.name)
        .select(
            ret_si.return_against.as_("invoice_name"),
            ret_item.item_code,
            Sum(Abs(ret_item.qty)).as_("returned_qty")
        )
        .where(
            (ret_si.return_against.isin(invoice_names))
            & (ret_si.docstatus == 1)
            & (ret_si.is_return == 1)
        )
        .groupby(ret_si.return_against, ret_item.item_code)
    ).run(as_dict=True)

    # Build a map of invoice_name -> {item_code: returned_qty}
    returned_qty_map = {}
    for row in returned_qty_results:
        inv_name = row["invoice_name"]
        if inv_name not in returned_qty_map:
            returned_qty_map[inv_name] = {}
        returned_qty_map[inv_name][row["item_code"]] = flt(row["returned_qty"])

    # Batch fetch all items for invoices in current page
    si_item = frappe.qb.DocType(f"{doctype} Item")
    all_items = (
        frappe.qb.from_(si_item)
        .select(
            si_item.parent,
            si_item.name,
            si_item.item_code,
            si_item.item_name,
            si_item.qty,
            si_item.rate,
            si_item.amount,
            si_item.stock_qty,
            si_item.uom,
            si_item.warehouse
        )
        .where(si_item.parent.isin(invoice_names))
        .orderby(si_item.idx)
    ).run(as_dict=True)

    # Group items by parent invoice
    items_by_invoice = {}
    for item in all_items:
        parent = item["parent"]
        if parent not in items_by_invoice:
            items_by_invoice[parent] = []
        items_by_invoice[parent].append(item)

    # Process and return results
    data = []
    for invoice in invoices_list:
        inv_name = invoice["name"]
        returned_qty = returned_qty_map.get(inv_name, {})
        items = items_by_invoice.get(inv_name, [])

        # Calculate remaining quantities
        filtered_items = []
        for item in items:
            already_returned = returned_qty.get(item["item_code"], 0)
            remaining_qty = flt(item["qty"]) - already_returned

            if remaining_qty > 0:
                new_item = item.copy()
                new_item["qty"] = remaining_qty
                new_item["amount"] = remaining_qty * flt(item["rate"])
                if item.get("stock_qty") and item.get("qty"):
                    new_item["stock_qty"] = flt(item["stock_qty"]) / flt(item["qty"]) * remaining_qty
                filtered_items.append(frappe._dict(new_item))

        # Only include invoices with returnable items
        if filtered_items or not returned_qty:
            invoice_data = frappe._dict(invoice)
            invoice_data["items"] = filtered_items if filtered_items else items
            data.append(invoice_data)

    # Check if there are more results
    has_more = (start + page_length) < total_count

    return {"invoices": data, "has_more": has_more}


# ==========================================
# Legacy/Helper Functions
# ==========================================


def _rule_qualifies_for_transaction(full_rule, customer_group, transaction_total, transaction_date):
    """Check whether a Pricing Rule is valid for the current transaction context.

    Used as a direct fallback when ERPNext's apply_pricing_rule does not detect
    the rule (common for Promotional Scheme rules with customer_group + min_amount
    conditions that are evaluated at the transaction level, not per-item).
    """
    # Rule must be enabled
    if full_rule.disable:
        return False

    # Date range check
    if transaction_date:
        if full_rule.valid_from and str(full_rule.valid_from) > str(transaction_date):
            return False
        if full_rule.valid_upto and str(full_rule.valid_upto) < str(transaction_date):
            return False

    # Customer group check — rule targets a specific group; current customer must
    # be in that group or one of its child groups.
    if full_rule.customer_group and customer_group:
        try:
            # get_ancestors_of returns the parent chain, e.g. ["MEMBER", "All Customer Groups"]
            # for a customer in a subgroup of MEMBER.
            from frappe.utils.nestedset import get_ancestors_of
            ancestors = get_ancestors_of("Customer Group", customer_group)
            allowed_groups = set([customer_group] + (ancestors or []))
            if full_rule.customer_group not in allowed_groups:
                return False
        except Exception:
            # If hierarchy check fails, fall back to exact match
            if full_rule.customer_group != customer_group:
                return False
    elif full_rule.customer_group and not customer_group:
        # Rule requires a specific group but we have none
        return False

    # Transaction amount (min/max)
    # Promotional Scheme slabs use min_amount; standalone Pricing Rules use min_amt
    min_amount = flt(full_rule.get("min_amount") or full_rule.get("min_amt") or 0)
    max_amount = flt(full_rule.get("max_amount") or full_rule.get("max_amt") or 0)
    if min_amount and flt(transaction_total) < min_amount:
        return False
    if max_amount and flt(transaction_total) > max_amount:
        return False

    return True


def _item_qualifies_for_rule(item_doc, rule_doc):
    """Check if a cart item qualifies as a trigger for a pricing rule."""
    apply_on = rule_doc.apply_on
    if apply_on == "Item Code":
        return item_doc.get("item_code") in [r.item_code for r in (rule_doc.items or [])]
    elif apply_on == "Item Group":
        rule_groups = {r.item_group for r in (rule_doc.item_groups or [])}
        if "All Item Groups" in rule_groups:
            return True
        item_group = item_doc.get("item_group")
        if item_group in rule_groups:
            return True
        # Check if item_group is a descendant of any rule group
        if not item_group:
            return False
        try:
            from frappe.utils.nestedset import get_descendants_of
            for rg in rule_groups:
                try:
                    descendants = get_descendants_of("Item Group", rg, ignore_permissions=True)
                    if item_group in descendants:
                        return True
                except Exception:
                    pass
            return False
        except ImportError:
            return False
    elif apply_on == "Brand":
        return item_doc.get("brand") in [r.brand for r in (rule_doc.brands or [])]
    elif apply_on == "Transaction":
        return True
    return False


def _pricing_rules_of(item_doc):
    raw = item_doc.get("pricing_rules") or ""
    if isinstance(raw, (list, tuple, set)):
        return [cstr(r).strip() for r in raw if cstr(r).strip()]
    return [r.strip() for r in cstr(raw).split(",") if r.strip()]


def _rule_margin_per_unit(rule, price_list_rate, currency=None):
    """Margin a Pricing Rule adds on top of one unit's price list rate.

    Mirrors ERPNext's calculate_margin(): a Percentage margin always applies,
    an Amount margin only when the rule is in the invoice currency. Only a
    positive margin counts — it raises the price; lowering it is what the
    rule's discount fields are for.
    """
    if rule.get("price_or_product_discount") != "Price" or rule.get("apply_on") == "Transaction":
        return 0.0
    value = flt(rule.get("margin_rate_or_amount"))
    if value <= 0:
        return 0.0
    if rule.get("margin_type") == "Percentage":
        return flt(price_list_rate) * value / 100
    if rule.get("margin_type") == "Amount" and (not currency or rule.get("currency") == currency):
        return value
    return 0.0


def _saved_margin_per_unit(item_doc, currency=None):
    """Per-unit margin contained in a saved item's price_list_rate.

    The cart submits a margined item with the margin folded into
    price_list_rate. This works it back out from the item's pricing rules:
    saved price = list price x (1 + percentage margins) + amount margins.
    """
    saved_price = flt(item_doc.get("price_list_rate") or item_doc.get("rate") or 0)
    if saved_price <= 0:
        return 0.0

    percentage = amount = 0.0
    for rule_name in _pricing_rules_of(item_doc):
        if not frappe.db.exists("Pricing Rule", rule_name):
            continue
        rule = frappe.get_cached_doc("Pricing Rule", rule_name)
        if rule.margin_type == "Percentage":
            percentage += _rule_margin_per_unit(rule, 100, currency)
        else:
            amount += _rule_margin_per_unit(rule, saved_price, currency)
    if not percentage and not amount:
        return 0.0

    list_price = (saved_price - amount) / (1 + percentage / 100)
    return flt(max(0, saved_price - list_price), 2)


def _priced_line_total(item_doc):
    """Line value before discount: (price list rate + rule margin) x qty."""
    rate = flt(item_doc.get("price_list_rate") or item_doc.get("rate") or 0)
    qty = flt(item_doc.get("qty") or item_doc.get("quantity") or 0)
    return (rate + flt(item_doc.get("margin_amount"))) * qty


def _resolve_item_price_rules(prepared_items, item_price_rules, applied_rules, currency=None):
    """Apply item-level price rules that ERPNext's engine did not apply itself.

    Store policy for rules that overlap on one item:
    - none of them has a priority -> all of them apply (they stack);
    - some have a priority -> only the highest priority applies (several
      rules sharing that top priority stack with each other).
    ERPNext refuses to price an item whose rules share the top priority
    (MultiplePricingRuleConflict); those items arrive here unpriced. An item
    ERPNext did price keeps its rule, and only rules of at least that rule's
    priority are added to it. The line is capped at its own value afterwards
    in apply_offers, so a stack can make an item free but never negative.

    A rule's margin raises the unit price first; percentage discounts are then
    taken from the raised price, as ERPNext does (discount on rate_with_margin).
    """
    if not item_price_rules:
        return

    for item_doc in prepared_items:
        if item_doc.get("is_free_item"):
            continue
        price_list_rate = flt(item_doc.get("price_list_rate") or item_doc.get("rate") or 0)
        qty = flt(item_doc.get("qty") or item_doc.get("quantity") or 0)
        if not price_list_rate or not qty:
            continue

        candidates = []
        for rule_name, rule in item_price_rules:
            if not _item_qualifies_for_rule(item_doc, rule):
                continue
            if (
                flt(rule.discount_percentage) > 0
                or flt(rule.discount_amount) > 0
                or _rule_margin_per_unit(rule, price_list_rate, currency) > 0
            ):
                candidates.append((rule_name, rule))
        if not candidates:
            continue

        existing = _pricing_rules_of(item_doc)
        if existing:
            top = max(cint(frappe.get_cached_value("Pricing Rule", r, "priority")) for r in existing)
            chosen = [c for c in candidates if cint(c[1].priority) >= top]
        else:
            top = max(cint(c[1].priority) for c in candidates)
            chosen = [c for c in candidates if cint(c[1].priority) == top]

        if not chosen:
            continue

        margin_per_unit = flt(item_doc.get("margin_amount")) + sum(
            _rule_margin_per_unit(rule, price_list_rate, currency) for _name, rule in chosen
        )
        priced_rate = price_list_rate + margin_per_unit

        names = list(existing)
        for rule_name, rule in chosen:
            if flt(rule.discount_percentage) > 0:
                line = priced_rate * qty * flt(rule.discount_percentage) / 100
            else:
                line = max(0, flt(rule.discount_amount)) * qty
            item_doc.discount_amount = flt(item_doc.get("discount_amount")) + line
            names.append(rule_name)
            applied_rules.add(rule_name)
        item_doc.margin_amount = flt(margin_per_unit, 2)
        item_doc.rate_with_margin = flt(priced_rate, 2) if margin_per_unit else 0
        item_doc.pricing_rules = ",".join(names)
        # Re-derive the percentage from the line total so it reflects every
        # rule on the line (the frontend prices off discount_amount first).
        item_doc.discount_percentage = flt(item_doc.discount_amount) / (priced_rate * qty) * 100


def _resolve_pricing_warehouses(pricing_items: list) -> None:
    """Replace each item's warehouse with the most-specific ancestor warehouse
    that appears in an active pricing rule.

    ERPNext's filter_pricing_rules() does an exact warehouse match, so a rule
    set for parent warehouse "FASHION" never fires for items in child warehouse
    "SELLING AREA CIKIRAY".  We resolve upward through the Nested Set Model so
    that the engine sees the right level.

    Only items whose warehouse is NOT already a pricing-rule warehouse are
    remapped; exact matches are left untouched.
    """
    item_warehouses = list({
        item.get("warehouse") for item in pricing_items if item.get("warehouse")
    })
    if not item_warehouses:
        return

    # Fetch all warehouses referenced in active selling pricing rules
    rule_warehouses = frappe.db.sql("""
        SELECT DISTINCT warehouse
        FROM `tabPricing Rule`
        WHERE warehouse IS NOT NULL AND warehouse != ''
          AND disable = 0 AND selling = 1
    """, pluck=True)

    if not rule_warehouses:
        return

    # Items already exactly matching a rule warehouse need no remapping
    needs_resolve = [wh for wh in item_warehouses if wh not in rule_warehouses]
    if not needs_resolve:
        return

    # One query: for each item warehouse that needs resolving, find all ancestor
    # warehouses that are pricing-rule warehouses, ordered most-specific first
    # (highest lft = deepest level in the tree).
    resolution_map = {}
    try:
        rows = frappe.db.sql("""
            SELECT
                child_wh.name  AS item_wh,
                parent_wh.name AS rule_wh,
                parent_wh.lft  AS depth
            FROM `tabWarehouse` child_wh
            JOIN `tabWarehouse` parent_wh
                ON parent_wh.lft  <= child_wh.lft
               AND parent_wh.rgt  >= child_wh.rgt
               AND parent_wh.name != child_wh.name
            WHERE child_wh.name  IN %s
              AND parent_wh.name IN %s
            ORDER BY child_wh.name, parent_wh.lft DESC
        """, [needs_resolve, list(rule_warehouses)], as_dict=1)

        for row in rows:
            # Keep only the first (most-specific) ancestor per item warehouse
            if row["item_wh"] not in resolution_map:
                resolution_map[row["item_wh"]] = row["rule_wh"]
    except Exception:
        return  # Fall back to unmodified warehouses on any DB error

    for item in pricing_items:
        wh = item.get("warehouse")
        if wh in resolution_map:
            item["warehouse"] = resolution_map[wh]


@frappe.whitelist()
def apply_offers(invoice_data, selected_offers=None):
    """Calculate and apply promotional offers using ERPNext Pricing Rules.

    Args:
            invoice_data (str | dict): Sales Invoice payload used for offer evaluation.
            selected_offers (str | list | None): Optional collection of Pricing Rule names.
                    When provided, results are filtered to only include these rules.
                    ERPNext handles all conflict resolution based on priority.
    """
    try:
        if isinstance(invoice_data, str):
            invoice_data = json.loads(invoice_data or "{}")

        invoice = frappe._dict(invoice_data or {})
        items = invoice.get("items") or []

        if isinstance(selected_offers, str):
            try:
                selected_offers = json.loads(selected_offers)
            except ValueError:
                selected_offers = [selected_offers]

        if isinstance(selected_offers, (list, tuple, set)):
            selected_offer_names = {
                cstr(name) for name in selected_offers if cstr(name)
            }
        else:
            selected_offer_names = set()

        if not items:
            return {"items": []}

        if not invoice.get("pos_profile"):
            return {"items": items}

        profile = frappe.get_cached_doc("POS Profile", invoice.get("pos_profile"))

        # Batch fetch all item details in a single query (reduces N queries to 1)
        item_codes = list({item.get("item_code") for item in items if item.get("item_code")})
        item_details_map = {}
        if item_codes:
            item_records = frappe.get_all(
                "Item",
                filters={"name": ["in", item_codes]},
                fields=["name", "item_name", "item_group", "brand", "stock_uom"],
            )
            item_details_map = {r.name: r for r in item_records}

        pricing_items = []
        index_map = []
        prepared_items = [frappe._dict(row) for row in items]

        # Reset any existing discounts on prepared_items so apply_offers always
        # recalculates from scratch. The frontend may send stale discount values
        # (e.g. from a loaded draft), causing the fallback path to double-add.
        for _pi in prepared_items:
            _pi.discount_percentage = 0
            _pi.discount_amount = 0
            _pi.pricing_rules = ""
            _pi.margin_amount = 0
            _pi.rate_with_margin = 0

        for idx, item in enumerate(prepared_items):
            item_code = item.get("item_code")
            qty = flt(item.get("qty") or item.get("quantity") or 0)

            if not item_code or qty <= 0:
                continue

            # Skip free items — they must not re-trigger pricing rules
            if item.get("is_free_item"):
                continue

            # Skip zero-priced rows: a purchased row always has a price, so a row
            # with neither rate nor price_list_rate is a promo-generated free row
            # that lost its is_free_item flag (e.g. legacy drafts). Counting its qty
            # would make recursive rules (free_qty per recurse_for) multiply it again.
            if not flt(item.get("price_list_rate") or 0) and not flt(item.get("rate") or 0):
                continue

            # Use batch-fetched item details
            cached = item_details_map.get(item_code)

            # Enrich prepared_items with item_group/brand from cache so fallback
            # path (_item_qualifies_for_rule) can match on these fields
            if cached:
                if not item.get("item_group"):
                    item.item_group = cached.item_group
                if not item.get("brand"):
                    item.brand = cached.brand

            conversion_factor = flt(item.get("conversion_factor") or 1) or 1
            price_list_rate = flt(item.get("price_list_rate") or item.get("rate") or 0)

            pricing_items.append(
                frappe._dict(
                    {
                        "doctype": "Sales Invoice Item",
                        "name": item.get("name") or f"POS-{idx}",
                        "item_code": item_code,
                        "item_name": (
                            cached.item_name if cached else item.get("item_name")
                        ),
                        "item_group": (
                            cached.item_group if cached else item.get("item_group")
                        ),
                        "brand": (cached.brand if cached else item.get("brand")),
                        "qty": qty,
                        "stock_qty": qty * conversion_factor,
                        "conversion_factor": conversion_factor,
                        "uom": item.get("uom")
                        or item.get("stock_uom")
                        or (cached.stock_uom if cached else None),
                        "stock_uom": item.get("stock_uom")
                        or (cached.stock_uom if cached else None),
                        "price_list_rate": price_list_rate,
                        "base_price_list_rate": price_list_rate,
                        "rate": flt(item.get("rate") or price_list_rate),
                        "base_rate": flt(item.get("rate") or price_list_rate),
                        "discount_percentage": 0,
                        "discount_amount": 0,
                        "warehouse": item.get("warehouse") or profile.warehouse,
                        "parenttype": invoice.get("doctype") or "Sales Invoice",
                    }
                )
            )
            index_map.append(idx)

            # Clear previously applied promotional metadata if the
            # current quantity can no longer satisfy the rule.
            item.discount_percentage = 0
            item.discount_amount = 0
            item.pricing_rules = []
            item.applied_promotional_schemes = []

        if not pricing_items:
            return {"items": items}

        company_currency = frappe.get_cached_value(
            "Company", profile.company, "default_currency"
        )

        # Get customer details if customer is provided
        customer = invoice.get("customer")
        customer_group = invoice.get("customer_group")
        territory = invoice.get("territory")

        if customer and not customer_group:
            # Fetch customer_group from customer
            try:
                customer_data = frappe.get_cached_value(
                    "Customer", customer, ["customer_group", "territory"], as_dict=1
                )
                if customer_data:
                    customer_group = customer_data.get("customer_group")
                    if not territory:
                        territory = customer_data.get("territory")
            except Exception as e:
                # Customer lookup failed, will use defaults
                frappe.log_error(
                    f"Failed to fetch customer data for {customer}: {e}",
                    "Customer Data Lookup"
                )

        # If still no customer_group, use default
        if not customer_group:
            customer_group = "All Customer Groups"

        # Calculate transaction total so ERPNext can evaluate min_amount / max_amount
        # conditions in Promotional Scheme Price Slabs.
        # Without grand_total in pricing_args, filter_pricing_rules() sees 0 and
        # skips any rule that has a minimum amount threshold.
        transaction_total = sum(
            flt(pi.get("price_list_rate") or 0) * flt(pi.get("qty") or 0)
            for pi in pricing_items
        )

        pricing_args = frappe._dict(
            {
                "doctype": invoice.get("doctype") or "Sales Invoice",
                "name": invoice.get("name") or "POS-INVOICE",
                "company": profile.company,
                "transaction_date": invoice.get("posting_date") or nowdate(),
                "posting_date": invoice.get("posting_date") or nowdate(),
                "currency": invoice.get("currency")
                or profile.get("currency")
                or company_currency,
                "conversion_rate": flt(invoice.get("conversion_rate") or 1) or 1,
                "plc_conversion_rate": flt(invoice.get("plc_conversion_rate") or 1)
                or 1,
                "price_list": invoice.get("price_list")
                or profile.get("selling_price_list"),
                "customer": customer,
                "customer_group": customer_group,
                "territory": territory,
                "grand_total": transaction_total,
                "base_grand_total": transaction_total,
                "net_total": transaction_total,
                "base_net_total": transaction_total,
                "total": transaction_total,
                "items": pricing_items,
            }
        )

        # Resolve item warehouses upward so parent-warehouse pricing rules fire
        # (e.g. rule set for FASHION also applies to SELLING AREA CIKIRAY items)
        _resolve_pricing_warehouses(pricing_items)

        # Call ERPNext pricing engine - it handles all conflicts based on priority
        #
        # Why we pass pricing_args twice:
        # - 1st param (args): ERPNext extracts and pops 'items' from this, then processes each item individually
        # - 2nd param (doc): Used by 'mixed_conditions' pricing rules to access the FULL items list
        #                    for quantity accumulation across different items in the same group
        #
        # Example: A rule "Buy 2 from Demo Item Group, get 10% off" with mixed_conditions=1
        # needs to see ALL items (1 Book + 1 Camera) to know total qty=2, not just each item's qty=1
        #
        # See: erpnext/accounts/doctype/pricing_rule/utils.py -> get_qty_and_rate_for_mixed_conditions()
        # Call ERPNext pricing engine when available; otherwise fall through to
        # our own post-processing (which handles selected_offers directly).
        if erpnext_apply_pricing_rule:
            _message_log_len = len(frappe.local.message_log or [])
            try:
                pricing_results = erpnext_apply_pricing_rule(pricing_args, doc=pricing_args) or []
            except Exception:
                # One item whose rules conflict (MultiplePricingRuleConflict: two
                # rules with the same criteria and no priority) makes ERPNext reject
                # the WHOLE cart, leaving every item — including ones with a single,
                # clear rule — to the post-process below. Re-run item by item so
                # only the conflicting item loses ERPNext's answer; the
                # post-process then applies the store policy to it (see
                # _resolve_item_price_rules).
                pricing_results = []
                _all_pricing_items = list(pricing_items)
                for _pi in _all_pricing_items:
                    _single = frappe._dict(pricing_args)
                    _single["items"] = [_pi]
                    _ctx = frappe._dict(pricing_args)
                    _ctx["items"] = _all_pricing_items
                    try:
                        _res = erpnext_apply_pricing_rule(_single, doc=_ctx) or [None]
                        pricing_results.append(_res[0])
                    except Exception:
                        pricing_results.append(None)
            # The conflict is handled here; don't send ERPNext's "Multiple Price
            # Rules exists" message to the cashier.
            if frappe.local.message_log and len(frappe.local.message_log) > _message_log_len:
                del frappe.local.message_log[_message_log_len:]
        else:
            pricing_results = []

        if not pricing_results and not selected_offer_names:
            return {"items": items}

        raw_rule_names = set()
        for result in pricing_results:
            if not result:
                continue
            rules = []
            if erpnext_get_applied_pricing_rules:
                rules = erpnext_get_applied_pricing_rules(result.get("pricing_rules"))
            else:
                raw_rules = result.get("pricing_rules") or []
                if isinstance(raw_rules, str):
                    if raw_rules.startswith("["):
                        rules = json.loads(raw_rules)
                    else:
                        rules = [r.strip() for r in raw_rules.split(",") if r.strip()]
                elif isinstance(raw_rules, (list, tuple, set)):
                    rules = list(raw_rules)
            raw_rule_names.update(rules)

        # Build a map of applicable pricing rules from the ERPNext engine results.
        #
        # ERPNext has two types of pricing rules:
        #
        # 1. Promotional Scheme Rules (promotional_scheme is set):
        #    - Created automatically when a Promotional Scheme is saved
        #    - The scheme acts as a "template" that generates one or more Pricing Rules
        #    - Example: "Summer Sale" scheme creates "PRLE-0001", "PRLE-0002" rules
        #
        # 2. Standalone Pricing Rules (promotional_scheme is empty):
        #    - Created directly as Pricing Rule documents
        #    - Not linked to any Promotional Scheme
        #    - Example: A direct "10% off Item X" rule created in Pricing Rule doctype
        #
        # We include BOTH types for POS, but exclude coupon_code_based rules
        # (those require explicit coupon entry and are handled separately).
        #
        today = getdate(nowdate())

        # Fetch parent Promotional Scheme dates in one batch so we can filter
        # rules whose scheme hasn't started yet (or has expired).
        # ERPNext auto-creates Pricing Rules with NULL valid_from/valid_upto when
        # a Promotional Scheme has dates, so the rule's own dates are not reliable.
        rule_map = {}
        if raw_rule_names:
            rule_records = frappe.get_all(
                "Pricing Rule",
                filters={"name": ["in", list(raw_rule_names)]},
                fields=[
                    "name",
                    "promotional_scheme",
                    "coupon_code_based",
                    "promotional_scheme_id",
                    "price_or_product_discount",
                    "valid_from",
                    "valid_upto",
                ],
            )

            # Collect unique scheme names to fetch their dates in one query
            scheme_names = list({
                r.promotional_scheme for r in rule_records if r.promotional_scheme
            })
            scheme_dates = {}
            if scheme_names:
                scheme_records = frappe.get_all(
                    "Promotional Scheme",
                    filters={"name": ["in", scheme_names]},
                    fields=["name", "valid_from", "valid_upto"],
                )
                scheme_dates = {s.name: s for s in scheme_records}

            for record in rule_records:
                # Skip coupon-based rules (require explicit coupon code entry)
                if record.coupon_code_based:
                    continue

                # Enforce scheme-level date restrictions.
                # Pricing Rules auto-created from a scheme inherit NULL dates,
                # so we must check the parent scheme's dates explicitly.
                if record.promotional_scheme:
                    scheme = scheme_dates.get(record.promotional_scheme)
                    if scheme:
                        if scheme.valid_from and getdate(scheme.valid_from) > today:
                            continue  # scheme not yet started
                        if scheme.valid_upto and getdate(scheme.valid_upto) < today:
                            continue  # scheme already expired
                else:
                    # Standalone rule: check rule's own dates
                    if record.valid_from and getdate(record.valid_from) > today:
                        continue
                    if record.valid_upto and getdate(record.valid_upto) < today:
                        continue

                # Include both promotional scheme rules and standalone pricing rules
                rule_map[record.name] = record

        if selected_offer_names:
            # Restrict available rules to the ones explicitly selected from the UI.
            rule_map = {
                name: details
                for name, details in rule_map.items()
                if name in selected_offer_names
            }

        if not rule_map and not selected_offer_names:
            return {"items": items}

        applied_rules = set()
        free_items = []
        transaction_discount_amount = 0.0  # Accumulator for Transaction-level rule discounts
        tx_rule_discounts = {}  # Transaction-level rule name -> fixed discount (one entry per rule)
        tx_rule_percentages = {}  # Transaction-level rule name -> percentage, applied at the end

        for result, item_index in zip(pricing_results, index_map):
            if not result:
                continue

            if erpnext_get_applied_pricing_rules:
                rule_names = erpnext_get_applied_pricing_rules(
                    result.get("pricing_rules")
                )
            else:
                raw_rules = result.get("pricing_rules") or []
                if isinstance(raw_rules, str):
                    if raw_rules.startswith("["):
                        rule_names = json.loads(raw_rules)
                    else:
                        rule_names = [
                            r.strip() for r in raw_rules.split(",") if r.strip()
                        ]
                elif isinstance(raw_rules, (list, tuple, set)):
                    rule_names = list(raw_rules)
                else:
                    rule_names = []

            applicable_rule_names = [
                name for name in rule_names or [] if name in rule_map
            ]

            if not applicable_rule_names:
                continue

            applied_rules.update(applicable_rule_names)

            item_doc = prepared_items[item_index]
            qty = flt(item_doc.get("qty") or item_doc.get("quantity") or 0)
            price_list_rate = flt(
                result.get("price_list_rate")
                or item_doc.get("price_list_rate")
                or item_doc.get("rate")
                or 0
            )

            # Separate Transaction-level rules from Item-level rules
            tx_rule_names = []
            item_rule_names = []
            for rn in applicable_rule_names:
                full_r = frappe.get_cached_doc("Pricing Rule", rn)
                if full_r.apply_on == "Transaction":
                    tx_rule_names.append((rn, full_r))
                else:
                    item_rule_names.append((rn, full_r))

            # Accumulate Transaction-level rule discounts (handled at invoice level).
            # A percentage is summed over every line, but a fixed Discount Amount
            # is granted once per transaction — ERPNext returns the rule on every
            # cart line, so adding it per line multiplied it by the item count.
            # A percentage is worked out at the end, on the cart after item discounts.
            for rn, full_r in tx_rule_names:
                if full_r.discount_percentage:
                    tx_rule_percentages[rn] = flt(full_r.discount_percentage)
                elif full_r.discount_amount:
                    tx_rule_discounts[rn] = flt(full_r.discount_amount)

            # Get discount from result or fetch from pricing rule (Item-level only)
            discount_percentage = flt(result.get("discount_percentage") or 0)
            per_unit_discount = flt(result.get("discount_amount") or 0)

            # If ERPNext didn't calculate discount (validate_applied_rule=1),
            # we need to fetch and apply it manually (only for item-level rules)
            if (
                not discount_percentage
                and not per_unit_discount
                and item_rule_names
            ):
                for rule_name, full_rule in item_rule_names:
                    rod = (full_rule.rate_or_discount or "").strip()
                    if (
                        rod in ("Discount Percentage", "Percentage")
                        and full_rule.discount_percentage
                    ):
                        discount_percentage += flt(full_rule.discount_percentage)
                    elif (
                        rod in ("Discount Amount", "Amount")
                        and full_rule.discount_amount
                    ):
                        per_unit_discount += flt(full_rule.discount_amount)
                    elif rod == "Rate" and full_rule.rate:
                        # Apply fixed rate
                        price_list_rate = flt(full_rule.rate)

            # If ALL applicable rules were Transaction-level, skip per-item discount
            if not item_rule_names and tx_rule_names:
                discount_percentage = 0
                per_unit_discount = 0

            # A rule's margin raises the unit price; the discount is then taken
            # from the raised price (ERPNext: discount on rate_with_margin).
            # price_list_rate itself stays the list price — the cart adds
            # margin_amount on top of it.
            margin_per_unit = sum(
                _rule_margin_per_unit(full_r, price_list_rate, pricing_args.get("currency"))
                for _rn, full_r in item_rule_names
            )
            priced_rate = price_list_rate + margin_per_unit

            line_discount_amount = 0
            if discount_percentage and qty and priced_rate:
                line_discount_amount = priced_rate * qty * discount_percentage / 100
            elif per_unit_discount and qty:
                line_discount_amount = per_unit_discount * qty
            else:
                line_discount_amount = per_unit_discount

            if (
                not discount_percentage
                and line_discount_amount
                and qty
                and priced_rate
            ):
                base_amount = priced_rate * qty
                if base_amount:
                    discount_percentage = (line_discount_amount / base_amount) * 100

            item_doc.margin_amount = flt(margin_per_unit, 2)
            item_doc.rate_with_margin = flt(priced_rate, 2) if margin_per_unit else 0
            item_doc.discount_percentage = discount_percentage
            item_doc.discount_amount = line_discount_amount
            item_doc.price_list_rate = price_list_rate
            item_doc.rate = flt(item_doc.get("rate") or price_list_rate)
            # Only include item-level rules in pricing_rules; Transaction-level rules
            # are applied at invoice level by ERPNext and must not be on items.
            item_level_rule_names = [rn for rn, _ in item_rule_names]
            item_doc.pricing_rules = ",".join(item_level_rule_names) if item_level_rule_names else ""

            item_doc.applied_promotional_schemes = list(
                {
                    rule_map[name].promotional_scheme
                    for name in applicable_rule_names
                    if rule_map[name].promotional_scheme
                }
            )

            for free_item in result.get("free_item_data") or []:
                raw_rule_ref = free_item.get("pricing_rules") or ""
                # ERPNext may return pricing_rules as "PRLE-0001" or "PRLE-0001,PRLE-0002"
                candidate_names = [r.strip() for r in str(raw_rule_ref).split(",") if r.strip()]
                matched_rule = next((n for n in candidate_names if n in rule_map), None)
                if not matched_rule:
                    continue
                free_item_doc = frappe._dict(free_item)
                free_item_doc.applied_promotional_scheme = rule_map[matched_rule].promotional_scheme
                free_item_doc.warehouse = profile.warehouse
                free_items.append(free_item_doc)

        # Post-process: apply selected offers skipped by ERPNext's priority resolution
        # OR completely missed by the engine (e.g. Promotional Scheme rules with
        # customer_group + min_amount that ERPNext evaluates at transaction level,
        # not per-item — so they never appear in pricing_results / rule_map).
        if selected_offer_names:
            # Populate rule_map with any selected rules ERPNext missed entirely
            missed_names = [n for n in selected_offer_names if n not in applied_rules and n not in rule_map]
            if missed_names:
                missed_records = frappe.get_all(
                    "Pricing Rule",
                    filters={"name": ["in", missed_names], "disable": 0, "coupon_code_based": 0},
                    fields=["name", "promotional_scheme", "coupon_code_based", "price_or_product_discount"],
                )
                for rec in missed_records:
                    full_rule = frappe.get_cached_doc("Pricing Rule", rec.name)
                    qualifies = _rule_qualifies_for_transaction(
                        full_rule, customer_group, transaction_total, pricing_args.get("transaction_date")
                    )
                    if qualifies:
                        rule_map[rec.name] = frappe._dict(rec)

            unapplied = [n for n in selected_offer_names if n not in applied_rules and n in rule_map]
            item_price_rules = []  # (name, rule) item-level discount rules, resolved per item below
            for rule_name in unapplied:
                rule_info = rule_map[rule_name]
                full_rule = frappe.get_cached_doc("Pricing Rule", rule_name)

                if rule_info.price_or_product_discount == "Product":
                    # Free item rule — check if any non-free cart item qualifies
                    if not full_rule.free_item:
                        continue
                    min_qty = flt(full_rule.min_qty or 0)
                    for item_doc in prepared_items:
                        if item_doc.get("is_free_item"):
                            continue
                        qty = flt(item_doc.get("qty") or 0)
                        if min_qty and qty < min_qty:
                            continue
                        if _item_qualifies_for_rule(item_doc, full_rule):
                            free_items.append(frappe._dict({
                                "item_code": full_rule.free_item,
                                "qty": flt(full_rule.free_qty or 1),
                                "uom": full_rule.free_item_uom or "Nos",
                                "rate": 0,
                                "pricing_rules": rule_name,
                                "warehouse": profile.warehouse,
                                "applied_promotional_scheme": rule_info.promotional_scheme,
                            }))
                            applied_rules.add(rule_name)
                            break  # one free item entry per rule

                elif rule_info.price_or_product_discount == "Price":
                    # Price rule (discount and/or margin) — apply to all matching items manually
                    _has_margin = (
                        full_rule.apply_on != "Transaction"
                        and flt(full_rule.margin_rate_or_amount) > 0
                        and full_rule.margin_type in ("Percentage", "Amount")
                    )
                    if not full_rule.discount_percentage and not full_rule.discount_amount and not _has_margin:
                        continue

                    if full_rule.apply_on == "Transaction":
                        # Transaction-level rules must NOT be applied per-item here.
                        # ERPNext will apply them as additional_discount_percentage during
                        # invoice validate, so applying per-item would cause double-discount.
                        # Instead, compute the total discount and return it separately so
                        # the frontend can preview the grand total reduction without
                        # sending per-item discounts to ERPNext at submission.
                        # Percentage: worked out at the end on the cart after item
                        # discounts. Fixed amount: once per transaction.
                        if full_rule.discount_percentage:
                            tx_rule_percentages[rule_name] = flt(full_rule.discount_percentage)
                        elif full_rule.discount_amount:
                            tx_rule_discounts[rule_name] = flt(full_rule.discount_amount)
                    else:
                        item_price_rules.append((rule_name, full_rule))

            _resolve_item_price_rules(
                prepared_items, item_price_rules, applied_rules, pricing_args.get("currency")
            )

        # No line may be discounted below zero: a stack of rules (or a fixed
        # amount on a cheap item) can make an item free, never negative — a
        # discount bigger than the line is what left the GL unbalanced.
        for item_doc in prepared_items:
            if item_doc.get("is_free_item"):
                continue
            _base = _priced_line_total(item_doc)
            if _base > 0 and flt(item_doc.get("discount_amount")) > _base:
                item_doc.discount_amount = _base
                item_doc.discount_percentage = 100

        # Transaction-level discounts. A percentage is taken from the cart after
        # item discounts — the same base ERPNext uses for additional_discount_percentage
        # (applied on the Grand Total) — not from the list prices.
        if tx_rule_percentages:
            _net_after_items = sum(
                max(0, _priced_line_total(d) - flt(d.get("discount_amount")))
                for d in prepared_items
                if not d.get("is_free_item")
            )
            for rn, pct in tx_rule_percentages.items():
                _amt = _net_after_items * pct / 100
                if _amt > 0:
                    tx_rule_discounts[rn] = _amt
                    applied_rules.add(rn)
        transaction_discount_amount += sum(d for d in tx_rule_discounts.values() if d > 0)
        applied_rules.update(rn for rn, d in tx_rule_discounts.items() if d > 0)

        # Deduplicate free items: ERPNext may return the same free item once per
        # evaluated cart item that matches the rule. Keep only the first occurrence
        # per (item_code, pricing_rules) combination.
        seen_free = set()
        deduped_free_items = []
        for fi in free_items:
            key = (fi.get("item_code"), fi.get("pricing_rules"))
            if key not in seen_free:
                seen_free.add(key)
                deduped_free_items.append(fi)

        # Ensure item_name is present on every free item.  The custom-rule path
        # builds entries with only item_code/qty/uom/rate and never sets item_name,
        # causing a blank item name in the cart row.  Batch-fetch the missing names.
        missing_name_codes = list({
            fi.item_code for fi in deduped_free_items
            if fi.get("item_code") and not fi.get("item_name")
        })
        if missing_name_codes:
            rows = frappe.get_all(
                "Item",
                filters={"name": ["in", missing_name_codes]},
                fields=["name", "item_name"],
            )
            item_name_map = {r.name: r.item_name for r in rows}
            for fi in deduped_free_items:
                if not fi.get("item_name"):
                    fi.item_name = item_name_map.get(fi.item_code, fi.item_code)

        return {
            "items": [dict(item) for item in prepared_items],
            "free_items": [dict(item) for item in deduped_free_items],
            "applied_pricing_rules": sorted(applied_rules),
            "transaction_discount_amount": flt(transaction_discount_amount, 2),
        }
    except Exception as e:
        frappe.log_error(frappe.get_traceback(), "Apply Offers Error")
        frappe.throw(_("Error applying offers: {0}").format(str(e)))
