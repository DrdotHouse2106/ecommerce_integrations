"""Shopware -> ERPNext pull handlers.

Each function returns ``(succeeded, failed)`` counts so the Pull
orchestrator (``product_sync.pull_tasks.apply_pull``) can write them
onto the Sync Run audit row. Counts are best-effort: when a single
order/customer fails we increment ``failed`` and continue with the
next one so a poisoned record can't stop a whole pull.

Strategy: paginated, watermark-driven ``POST /api/search/order`` and
``POST /api/search/customer`` against the Shopware 6 Admin API. We
reuse the existing ``shopware6`` module wherever possible —
``create_sales_order`` for the order side and
``create_customer_from_shopware_data`` for the customer side — so the
Pull Sync inherits all of the existing field-mapping, address-handling
and idempotency logic without duplicating it here.

The inventory pull stays a stub: most operators treat ERPNext as the
source-of-truth for stock and the reverse direction only makes sense
for POS-driven flows. That lands in Phase-8.2 alongside the
update-on-status-change path.
"""

from __future__ import annotations

from typing import Any

import frappe
from frappe.utils import add_to_date, now_datetime

from ecommerce_integrations.product_sync.pull_handlers._common import (
    MAX_PER_RUN as _MAX_PER_RUN,
    PAGE_SIZE as _PAGE_SIZE,
    PullIncomplete,
    as_utc_iso,
    existing_record_set,
    heartbeat,
    resolve_watermark,
)

_WEBHOOK_LEAD_MINUTES = 5


# ------------------------------------------------------------------ #
# Orders                                                             #
# ------------------------------------------------------------------ #


def pull_orders(sync_doc) -> tuple[int, int]:
    """Fetch Shopware orders placed since the watermark.

    Walks ``POST /api/search/order`` paginated, filtered on
    ``orderDateTime``. For each hit we delegate to the
    existing ``create_sales_order(order_data)`` helper from
    ``shopware6.order.order_sync`` — the same code path the webhook
    and the legacy scheduled sync use, so behaviour stays consistent.

    Already-synced orders (existing ``Sales Order`` with the same
    ``shopware_order_id``) are counted as ``succeeded`` and skipped.
    Update-on-status-change is deferred to Phase-8.2.
    """
    try:
        from lib_shopware6_api_base import FieldSorting, RangeFilter

        from ecommerce_integrations.shopware6.connection import get_shopware_client
        from ecommerce_integrations.shopware6.constants import ORDER_SYNC_LOCK_TIMEOUT
        from ecommerce_integrations.shopware6.order.order_sync import create_sales_order
        from ecommerce_integrations.shopware6.order.scheduled_sync import (
            build_order_criteria,
        )
    except ImportError as exc:
        raise NotImplementedError(
            f"Shopware order sync module not available: {exc}"
        ) from exc

    watermark = _watermark(sync_doc, "last_order_pulled_at")
    since_iso = as_utc_iso(watermark)

    # The webhook imports a new order within seconds and carries the checkout
    # fields; the pull only picks up what it left behind.
    until_iso = as_utc_iso(add_to_date(now_datetime(), minutes=-_WEBHOOK_LEAD_MINUTES))

    client = get_shopware_client()

    succeeded = 0
    failed = 0
    attempted = 0
    page = 1

    while True:
        heartbeat(sync_doc)
        # Cursor field is ``orderDateTime`` (the business order date) rather
        # than ``updatedAt``: Shopware leaves ``updatedAt`` NULL on orders
        # never touched after creation, and a range filter drops NULL rows.
        # Oldest first, so pages stay stable while new orders arrive.
        criteria = build_order_criteria(limit=_PAGE_SIZE)
        criteria.page = page  # type: ignore[attr-defined]
        criteria.filter.append(
            RangeFilter(field="orderDateTime", parameters={"gte": since_iso, "lte": until_iso}),
        )
        criteria.sort.append(FieldSorting(field="orderDateTime", order="ASC"))
        criteria.sort.append(FieldSorting(field="id", order="ASC"))

        try:
            orders: list[dict[str, Any]] = client.request_post("search/order", criteria).data or []
        except Exception as exc:  # noqa: BLE001
            frappe.log_error(
                title=f"Shopware pull_orders page {page} failed",
                message=frappe.get_traceback(),
            )
            raise PullIncomplete(f"order page {page}: {exc}", succeeded, failed) from exc

        # Bulk-check existence: one SELECT for the whole page instead of one
        # ``frappe.db.get_value`` per order.
        already_synced = existing_record_set(
            "Sales Order", "shopware_order_id", [o.get("id") for o in orders if o.get("id")],
        )

        for order in orders:
            order_id = order.get("id")
            if not order_id:
                continue
            if order_id in already_synced:
                succeeded += 1
                continue
            if attempted >= _MAX_PER_RUN:
                raise PullIncomplete(
                    f"per-run cap of {_MAX_PER_RUN} new orders reached, next run continues",
                    succeeded, failed,
                )

            # Same lock as the webhook handler: two imports of one order would
            # create two Sales Orders.
            lock = frappe.cache().lock(f"shopware_sync_order_{order_id}", timeout=ORDER_SYNC_LOCK_TIMEOUT)
            if not lock.acquire(blocking=False):
                continue
            attempted += 1
            try:
                # New snapshot, otherwise an order the webhook imported since
                # the page was read stays invisible to the existence check.
                frappe.db.commit()
                # None: cancelled, or its sales channel is not imported.
                if create_sales_order(order):
                    succeeded += 1
            except Exception:  # noqa: BLE001
                failed += 1
                # Roll back so the next order doesn't inherit half-applied
                # state or held locks.
                frappe.db.rollback()
                frappe.log_error(
                    title=f"Shopware pull_orders failed for {order_id}",
                    message=frappe.get_traceback(),
                )
            finally:
                try:
                    lock.release()
                except Exception:  # noqa: BLE001 - lock expired meanwhile
                    pass
            heartbeat(sync_doc)

        if len(orders) < _PAGE_SIZE:
            break
        page += 1

    return (succeeded, failed)


# ------------------------------------------------------------------ #
# Customers                                                          #
# ------------------------------------------------------------------ #


def pull_customers(sync_doc) -> tuple[int, int]:
    """Walk Shopware customers updated since the watermark.

    Uses ``POST /api/search/customer`` with a ``RangeFilter`` on
    ``updatedAt``. Each hit is fed into ``create_customer_from_shopware_data``
    so customer-matching, VAT-linking and address handling are reused
    from the existing module.
    """
    try:
        from lib_shopware6_api_base import RangeFilter

        from ecommerce_integrations.shopware6.connection import get_shopware_client
        from ecommerce_integrations.shopware6.customer.sync import (
            _build_customer_criteria,
            create_customer_from_shopware_data,
        )
    except ImportError as exc:
        raise NotImplementedError(
            f"Shopware customer sync module not available: {exc}"
        ) from exc

    watermark = _watermark(sync_doc, "last_customer_pulled_at")
    since_iso = as_utc_iso(watermark)

    client = get_shopware_client()

    succeeded = 0
    failed = 0
    seen = 0
    page = 1

    while seen < _MAX_PER_RUN:
        heartbeat(sync_doc)
        criteria = _build_customer_criteria(limit=_PAGE_SIZE)
        criteria.page = page  # type: ignore[attr-defined]
        criteria.filter.append(
            RangeFilter(field="updatedAt", parameters={"gte": since_iso}),
        )

        try:
            response = client.request_post("search/customer", criteria)
        except Exception as exc:  # noqa: BLE001
            frappe.log_error(
                title=f"Shopware pull_customers page {page} failed",
                message=str(exc),
            )
            raise PullIncomplete(f"customer page {page}: {exc}", succeeded, failed) from exc

        customers: list[dict[str, Any]] = response.data or []
        if not customers:
            break

        # Bulk-check existence: one indexed SELECT per page.
        # ``create_customer_from_shopware_data`` is itself idempotent,
        # but we still skip API work for already-linked customers so
        # ``succeeded`` reflects "row reconciled" not "API call made".
        page_ids = [c.get("id") for c in customers if c.get("id")]
        already_linked = existing_record_set(
            "Customer", "shopware_customer_id", page_ids,
        )

        for customer_data in customers:
            seen += 1
            customer_id = customer_data.get("id")
            if not customer_id:
                continue
            if customer_id in already_linked:
                succeeded += 1
                continue

            try:
                create_customer_from_shopware_data(customer_data)
                succeeded += 1
            except Exception as exc:  # noqa: BLE001
                failed += 1
                try:
                    frappe.db.rollback()
                except Exception:
                    pass
                frappe.log_error(
                    title=f"Shopware pull_customers failed for {customer_id}",
                    message=str(exc),
                )

        if len(customers) < _PAGE_SIZE:
            break
        page += 1

    if seen >= _MAX_PER_RUN:
        raise PullIncomplete(f"per-run cap of {_MAX_PER_RUN} customers reached", succeeded, failed)

    return (succeeded, failed)


# ------------------------------------------------------------------ #
# Inventory                                                          #
# ------------------------------------------------------------------ #


def pull_inventory(sync_doc) -> tuple[int, int]:
    """Pull stock levels FROM Shopware.

    Phase-8.1: still a stub. ERPNext is the stock master for almost
    every operator we ship to; the reverse direction is only useful
    for POS-driven setups and lands in Phase-8.2 together with the
    push-side reverse-stock-sync wiring.
    """
    raise NotImplementedError(
        "Phase-8.2: reverse stock-sync from Shopware (POS-driven flows only)",
    )


# ------------------------------------------------------------------ #
# Helpers                                                            #
# ------------------------------------------------------------------ #


def _watermark(sync_doc, field: str):
    """Thin wrapper kept for callers — delegates to the shared helper."""
    return resolve_watermark(sync_doc, field)
