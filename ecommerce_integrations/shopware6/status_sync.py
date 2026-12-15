"""
Status Sync: ERPNext -> Shopware

Syncs document status changes from ERPNext to Shopware:
- Delivery Note submit -> Shopware delivery status "shipped" + auto-create Sales Invoice
- Sales Invoice submit -> Shopware transaction status (optionally "paid" if fully paid)
- Sales Order cancel -> Shopware order status "cancelled"

Invoice Creation Policy (German Law Compliant):
- Invoices are created after shipment (Delivery Note), not after payment
- The delivery date (Lieferdatum) is the date goods are handed to carrier
- This ensures correct VAT timing per § 31 Abs. 4 UStDV
"""

import re

import frappe

from ecommerce_integrations.shopware6.connection import temp_shopware_session
from ecommerce_integrations.shopware6.constants import (
    INVOICE_CREATE_ENQUEUE_TIMEOUT,
    ORDER_ID_FIELD,
    SETTING_DOCTYPE,
    STATUS_SYNC_ENQUEUE_TIMEOUT,
)
from ecommerce_integrations.shopware6.utils import create_shopware_log, get_logger


def is_shopware_enabled() -> bool:
    """Check if Shopware integration is enabled."""
    try:
        setting = frappe.get_cached_doc(SETTING_DOCTYPE)
        return setting.is_enabled()
    except Exception:
        return False


@temp_shopware_session
def update_shopware_order_status(client, order_id: str, action: str) -> bool:
    """
    Update Shopware order state machine.

    Args:
        client: Shopware API client
        order_id: Shopware order ID
        action: State machine action (e.g., 'process', 'complete', 'cancel')

    Returns:
        bool: True if successful
    """
    logger = get_logger("update_shopware_order_status")
    try:
        # Shopware uses state machine transitions
        # POST /_action/state-machine/order/{orderId}/state/{action}
        endpoint = f"_action/state-machine/order/{order_id}/state/{action}"
        client.request_post(endpoint, {})
        logger.info(f"Updated Shopware order {order_id} status to {action}")
        return True
    except Exception as e:
        logger.error(
            f"Failed to update Shopware order {order_id} status to {action}",
            exception=e,
            persist=True
        )
        return False


def split_tracking_codes(value) -> list[str]:
    """Tracking codes from a string (comma/semicolon/whitespace separated) or list."""
    if not value:
        return []
    parts = value if isinstance(value, (list, tuple)) else re.split(r"[,;\s]+", str(value))
    out: list[str] = []
    for p in parts:
        p = (p or "").strip()
        if p and p not in out:
            out.append(p)
    return out


@temp_shopware_session
def update_shopware_delivery_status(
    client, order_id: str, action: str | None, tracking_number: str | None = None
) -> bool:
    """
    Update Shopware delivery state machine, optionally writing a tracking number.

    Args:
        client: Shopware API client
        order_id: Shopware order ID
        action: State machine action (e.g., 'ship', 'ship_partially', 'retour')
        tracking_number: Carrier tracking number (ERPNext Delivery Note ``lr_no``)
            to write onto the Shopware delivery's ``trackingCodes`` before the
            state transition, so the storefront shows it as soon as the order
            flips to "shipped".

    Returns:
        bool: True if successful
    """
    logger = get_logger("update_shopware_delivery_status")
    try:
        # First get the delivery ID for this order
        response = client.request_post("search/order-delivery", {
            "filter": [{"type": "equals", "field": "orderId", "value": order_id}],
            "limit": 1
        })

        deliveries = response.data or []
        if not deliveries:
            logger.warning(
                f"No delivery found for Shopware order {order_id}",
                persist=True
            )
            return False

        delivery_id = deliveries[0].get("id")

        new_codes = split_tracking_codes(tracking_number)
        if new_codes:
            try:
                # Merge with codes already on the delivery (multi-parcel
                # shipments, several delivery notes, codes added later).
                current = deliveries[0].get("trackingCodes") or []
                merged = split_tracking_codes(list(current) + new_codes)
                if merged != list(current):
                    client.request_patch(
                        f"order-delivery/{delivery_id}", {"trackingCodes": merged}
                    )
            except Exception as e:
                # Don't let a tracking-write failure block the state
                # transition — the shipment still happened.
                logger.warning(
                    f"Failed to write tracking code for Shopware order {order_id}: {e}",
                    persist=True
                )

        if not action:
            return True

        # Update delivery state
        endpoint = f"_action/state-machine/order_delivery/{delivery_id}/state/{action}"
        client.request_post(endpoint, {})
        logger.info(f"Updated Shopware delivery for order {order_id} to {action}")
        return True
    except Exception as e:
        logger.error(
            f"Failed to update Shopware delivery for order {order_id} to {action}",
            exception=e,
            persist=True
        )
        return False


@temp_shopware_session
def update_shopware_transaction_status(client, order_id: str, action: str) -> bool:
    """
    Update Shopware transaction (payment) state machine.

    Args:
        client: Shopware API client
        order_id: Shopware order ID
        action: State machine action (e.g., 'pay', 'pay_partially', 'refund', 'cancel')

    Returns:
        bool: True if successful
    """
    logger = get_logger("update_shopware_transaction_status")
    try:
        # First get the transaction ID for this order
        response = client.request_post("search/order-transaction", {
            "filter": [{"type": "equals", "field": "orderId", "value": order_id}],
            "limit": 1
        })

        transactions = response.data or []
        if not transactions:
            logger.warning(
                f"No transaction found for Shopware order {order_id}",
                persist=True
            )
            return False

        transaction_id = transactions[0].get("id")

        # Update transaction state
        endpoint = f"_action/state-machine/order_transaction/{transaction_id}/state/{action}"
        client.request_post(endpoint, {})
        logger.info(f"Updated Shopware transaction for order {order_id} to {action}")
        return True
    except Exception as e:
        logger.error(
            f"Failed to update Shopware transaction for order {order_id} to {action}",
            exception=e,
            persist=True
        )
        return False


def on_delivery_note_submit(doc, method=None):
    """
    Hook: When Delivery Note is submitted:
    1. Update Shopware delivery status to 'shipped'
    2. Auto-create Sales Invoice (German law: invoice after shipment, not payment)
    """
    if not is_shopware_enabled():
        return

    # Check if this Delivery Note is linked to a Shopware order
    # Try to get the Shopware order ID from the linked Sales Order
    if not doc.items:
        return

    sales_order_name = doc.items[0].against_sales_order if doc.items else None
    if not sales_order_name:
        return

    shopware_order_id = frappe.db.get_value("Sales Order", sales_order_name, ORDER_ID_FIELD)
    if not shopware_order_id:
        return  # Not a Shopware order

    # The Sales Order's per_delivered is already updated by the Delivery
    # Note's own on_submit; anything below 100 % is a partial shipment.
    per_delivered = frappe.db.get_value("Sales Order", sales_order_name, "per_delivered") or 0
    ship = {
        "order_id": shopware_order_id,
        "action": "ship" if float(per_delivered) >= 100 else "ship_partially",
        "tracking_number": doc.lr_no or None,
    }

    # Auto-create Sales Invoice (invoice after shipment, Lieferdatum = Versanddatum).
    setting = frappe.get_cached_doc(SETTING_DOCTYPE)
    auto_invoice = getattr(setting, "auto_create_invoice_on_shipment", True) and not getattr(
        doc, "skip_auto_invoice", 0
    )
    # When Shopware sends the customer mails, the "shipped" transition waits
    # for the invoice so Shopware's shipping mail can attach it.
    ship_after_invoice = auto_invoice and getattr(setting, "shopware_sends_customer_emails", 0)

    if not ship_after_invoice:
        frappe.enqueue(
            update_shopware_delivery_status,
            **ship,
            queue="short",
            enqueue_after_commit=True,
            timeout=STATUS_SYNC_ENQUEUE_TIMEOUT,
        )
        create_shopware_log(
            status="Queued",
            method="on_delivery_note_submit",
            message=f"Delivery status update queued for Shopware order {shopware_order_id}"
        )

    if auto_invoice:
        frappe.enqueue(
            create_invoice_from_delivery_note,
            delivery_note_name=doc.name,
            sales_order_name=sales_order_name,
            shopware_order_id=shopware_order_id,
            ship=ship if ship_after_invoice else None,
            queue="short",
            enqueue_after_commit=True,
            timeout=INVOICE_CREATE_ENQUEUE_TIMEOUT,
        )


@temp_shopware_session
def upload_invoice_document(client, order_id: str, invoice_name: str) -> bool:
    """Attach the ERPNext invoice PDF to the Shopware order as a static
    invoice document, so Shopware's own mails can send it. Skips when a
    document with this number already exists (re-runs, retried jobs)."""
    logger = get_logger("upload_invoice_document")
    try:
        docs = client.request_post("search/document", {
            "filter": [
                {"type": "equals", "field": "orderId", "value": order_id},
                {"type": "equals", "field": "documentType.technicalName", "value": "invoice"},
            ],
        }).data or []
        if any((d.get("config") or {}).get("documentNumber") == invoice_name for d in docs):
            return True

        setting = frappe.get_cached_doc(SETTING_DOCTYPE)
        pdf = frappe.get_print(
            "Sales Invoice", invoice_name,
            print_format=getattr(setting, "invoice_print_format", None) or None,
            as_pdf=True,
        )
        posting_date = frappe.db.get_value("Sales Invoice", invoice_name, "posting_date")
        result = client.request_post("_action/order/document/invoice/create", [{
            "orderId": order_id,
            "type": "invoice",
            "fileType": "pdf",
            "static": True,
            "config": {"documentNumber": invoice_name, "documentDate": str(posting_date)},
        }])
        document_id = (result.data or [{}])[0].get("documentId")
        if not document_id:
            raise ValueError(f"no documentId in response: {result.data}")
        client.request_post(
            f"_action/document/{document_id}/upload",
            payload=pdf,
            content_type="pdf",
            additional_query_params={"fileName": invoice_name, "extension": "pdf"},
        )
        return True
    except Exception as e:
        logger.error(
            f"Failed to upload invoice {invoice_name} to Shopware order {order_id}",
            exception=e,
            persist=True,
        )
        return False


def add_tracking_codes(delivery_note: str, codes) -> bool:
    """Queue tracking codes for the Shopware order behind ``delivery_note``.

    For shipping apps that create labels after the Delivery Note was
    submitted: codes are merged into the Shopware delivery's
    ``trackingCodes`` without changing its state. Returns False when the
    note isn't linked to a Shopware order or no code was given."""
    codes = split_tracking_codes(codes)
    if not codes or not is_shopware_enabled():
        return False
    sales_order = frappe.db.get_value(
        "Delivery Note Item", {"parent": delivery_note, "against_sales_order": ("is", "set")},
        "against_sales_order",
    )
    order_id = sales_order and frappe.db.get_value("Sales Order", sales_order, ORDER_ID_FIELD)
    if not order_id:
        return False
    frappe.enqueue(
        update_shopware_delivery_status,
        order_id=order_id,
        action=None,
        tracking_number=",".join(codes),
        queue="short",
        timeout=STATUS_SYNC_ENQUEUE_TIMEOUT,
        enqueue_after_commit=True,
    )
    return True


def create_invoice_from_delivery_note(
    delivery_note_name: str,
    sales_order_name: str,
    shopware_order_id: str,
    ship: dict | None = None,
) -> str | None:
    """Create the invoice; with ``ship`` (Shopware sends the customer mails)
    upload it to the Shopware order first, then mark the delivery shipped.
    The transition runs even when the invoice failed, so the status is not lost."""
    si_name = _create_invoice_from_delivery_note(
        delivery_note_name, sales_order_name, shopware_order_id
    )
    if ship:
        if si_name:
            upload_invoice_document(order_id=shopware_order_id, invoice_name=si_name)
        update_shopware_delivery_status(**ship)
    return si_name


def _create_invoice_from_delivery_note(
    delivery_note_name: str,
    sales_order_name: str,
    shopware_order_id: str
) -> str | None:
    """
    Create Sales Invoice from Delivery Note after shipment.

    This is the legally correct approach for German E-Commerce:
    - Invoice is created after goods are shipped (Lieferdatum = Versanddatum)
    - VAT liability arises at time of delivery to carrier
    - Invoice must show correct delivery date per § 31 Abs. 4 UStDV

    Args:
        delivery_note_name: ERPNext Delivery Note name
        sales_order_name: ERPNext Sales Order name
        shopware_order_id: Shopware order ID

    Returns:
        Sales Invoice name if created, None if already exists or error
    """
    logger = get_logger("create_invoice_from_delivery_note")

    try:
        # Check if Sales Invoice already exists for this Delivery Note
        existing_si = frappe.db.get_value(
            "Sales Invoice Item",
            {"delivery_note": delivery_note_name, "docstatus": ["!=", 2]},
            "parent"
        )
        if existing_si:
            logger.info(f"Sales Invoice {existing_si} already exists for DN {delivery_note_name}")
            return existing_si

        # Also check by Sales Order (fallback)
        existing_si_by_so = frappe.db.get_value(
            "Sales Invoice Item",
            {"sales_order": sales_order_name, "docstatus": ["!=", 2]},
            "parent"
        )
        if existing_si_by_so:
            logger.info(f"Sales Invoice {existing_si_by_so} already exists for SO {sales_order_name}")
            return existing_si_by_so

        # Create Sales Invoice from Delivery Note
        from erpnext.stock.doctype.delivery_note.delivery_note import make_sales_invoice

        si = make_sales_invoice(delivery_note_name)

        # Apply settings
        setting = frappe.get_cached_doc(SETTING_DOCTYPE)
        if hasattr(setting, "sales_invoice_series") and setting.sales_invoice_series:
            si.naming_series = setting.sales_invoice_series

        # Copy mode_of_payment from Sales Order
        so_mode_of_payment = (
            frappe.db.get_value("Sales Order", sales_order_name, "mode_of_payment")
            if frappe.get_meta("Sales Order").has_field("mode_of_payment")
            else None
        )
        if so_mode_of_payment:
            si.mode_of_payment = so_mode_of_payment

        # Link to Shopware order for tracking
        if hasattr(si, "shopware_order_id"):
            si.shopware_order_id = shopware_order_id

        si.insert(ignore_permissions=True)
        si.submit()

        logger.info(f"Created Sales Invoice {si.name} from Delivery Note {delivery_note_name}")

        create_shopware_log(
            status="Success",
            method="create_invoice_from_delivery_note",
            message=f"Created Sales Invoice {si.name} from DN {delivery_note_name} (Shopware order: {shopware_order_id})"
        )

        return si.name

    except Exception as e:
        logger.error(
            f"Failed to create Sales Invoice from Delivery Note {delivery_note_name}",
            exception=e,
            persist=True
        )
        create_shopware_log(
            status="Error",
            method="create_invoice_from_delivery_note",
            message=f"Failed to create invoice from DN {delivery_note_name}: {e!s}"
        )
        return None


def on_delivery_note_cancel(doc, method=None):
    """
    Hook: When Delivery Note is cancelled, update Shopware delivery status back to 'open'.
    """
    if not is_shopware_enabled():
        return

    sales_order_name = doc.items[0].against_sales_order if doc.items else None
    if not sales_order_name:
        return

    shopware_order_id = frappe.db.get_value("Sales Order", sales_order_name, ORDER_ID_FIELD)
    if not shopware_order_id:
        return

    # Reopen delivery status
    frappe.enqueue(
        update_shopware_delivery_status,
        order_id=shopware_order_id,
        action="reopen",
        queue="short",
        enqueue_after_commit=True,
        timeout=STATUS_SYNC_ENQUEUE_TIMEOUT,
    )


def on_sales_invoice_submit(doc, method=None):
    """
    Hook: When Sales Invoice is submitted, update Shopware order status.

    New behavior (German law compliant):
    - Invoice created = Order is "in_progress" (being processed)
    - Invoice is only marked "paid" when Payment Entry is created

    The old behavior (waiting for outstanding_amount == 0) is removed because:
    - Invoices should be created after shipment, not after payment
    - Payment status is tracked separately via on_payment_entry_submit
    """
    if not is_shopware_enabled():
        return

    # Get Shopware order ID from linked Sales Order or Delivery Note
    sales_order_name = None
    for item in doc.items:
        if item.sales_order:
            sales_order_name = item.sales_order
            break
        # Also check delivery_note link (if invoice was created from DN)
        if item.delivery_note:
            dn_so = frappe.db.get_value(
                "Delivery Note Item",
                {"parent": item.delivery_note},
                "against_sales_order"
            )
            if dn_so:
                sales_order_name = dn_so
                break

    if not sales_order_name:
        return

    shopware_order_id = frappe.db.get_value("Sales Order", sales_order_name, ORDER_ID_FIELD)
    if not shopware_order_id:
        return

    # Update Shopware order status to "in_progress" (invoice created, processing order)
    frappe.enqueue(
        update_shopware_order_status,
        order_id=shopware_order_id,
        action="process",
        queue="short",
        enqueue_after_commit=True,
        timeout=STATUS_SYNC_ENQUEUE_TIMEOUT,
    )

    create_shopware_log(
        status="Queued",
        method="on_sales_invoice_submit",
        message=f"Order status update (invoiced) queued for Shopware order {shopware_order_id}"
    )

    # If invoice is already fully paid (e.g., prepaid orders), also update payment status
    if doc.outstanding_amount <= 0 and doc.grand_total > 0:
        frappe.enqueue(
            update_shopware_transaction_status,
            order_id=shopware_order_id,
            action="pay",
            queue="short",
            enqueue_after_commit=True,
            timeout=STATUS_SYNC_ENQUEUE_TIMEOUT,
        )

        create_shopware_log(
            status="Queued",
            method="on_sales_invoice_submit",
            message=f"Payment status update queued for prepaid Shopware order {shopware_order_id}"
        )


def on_sales_order_cancel(doc, method=None):
    """
    Hook: When Sales Order is cancelled, update Shopware order status.
    """
    if not is_shopware_enabled():
        return

    shopware_order_id = doc.get(ORDER_ID_FIELD)
    if not shopware_order_id:
        return

    # Update Shopware order status to cancelled
    frappe.enqueue(
        update_shopware_order_status,
        order_id=shopware_order_id,
        action="cancel",
        queue="short",
        enqueue_after_commit=True,
        timeout=STATUS_SYNC_ENQUEUE_TIMEOUT,
    )

    create_shopware_log(
        status="Queued",
        method="on_sales_order_cancel",
        message=f"Order cancellation queued for Shopware order {shopware_order_id}"
    )


def on_payment_entry_submit(doc, method=None):
    """
    Hook: When Payment Entry is submitted, update Shopware transaction status.
    """
    if not is_shopware_enabled():
        return

    # Check if this payment is for a Shopware order
    for ref in doc.references:
        if ref.reference_doctype == "Sales Invoice":
            invoice = frappe.get_doc("Sales Invoice", ref.reference_name)

            # Get linked Sales Order
            sales_order_name = None
            for item in invoice.items:
                if item.sales_order:
                    sales_order_name = item.sales_order
                    break

            if not sales_order_name:
                continue

            shopware_order_id = frappe.db.get_value("Sales Order", sales_order_name, ORDER_ID_FIELD)
            if not shopware_order_id:
                continue

            # Check if invoice is now fully paid
            invoice.reload()
            if invoice.outstanding_amount <= 0:
                frappe.enqueue(
                    update_shopware_transaction_status,
                    order_id=shopware_order_id,
                    action="pay",
                    queue="short",
                    enqueue_after_commit=True,
                    timeout=STATUS_SYNC_ENQUEUE_TIMEOUT,
                )

                create_shopware_log(
                    status="Queued",
                    method="on_payment_entry_submit",
                    message=f"Payment status update queued for Shopware order {shopware_order_id}"
                )


def on_sales_order_submit(doc, method=None):
    """
    Hook: When Sales Order is submitted (e.g., via workflow approval),
    create Delivery Note and/or Sales Invoice if configured.

    This handles the case where orders from Shopware are created in
    "Pending Approval" state and later approved via workflow.
    """
    if not is_shopware_enabled():
        return

    shopware_order_id = doc.get(ORDER_ID_FIELD)
    if not shopware_order_id:
        return  # Not a Shopware order

    try:
        setting = frappe.get_cached_doc(SETTING_DOCTYPE)

        # Fetch current order data from Shopware
        from lib_shopware6_api_base import Criteria

        from ecommerce_integrations.shopware6.connection import temp_shopware_session
        from ecommerce_integrations.shopware6.order.order_sync import (
            _create_delivery_note_if_shipped,
            _create_invoice_if_paid,
        )

        @temp_shopware_session
        def fetch_order_data(client, order_id):
            """Fetch order data from Shopware to check delivery/payment status."""
            criteria = Criteria()
            criteria.ids = [order_id]
            criteria.associations["deliveries"] = Criteria()
            criteria.associations["deliveries"].associations["stateMachineState"] = Criteria()
            criteria.associations["transactions"] = Criteria()
            criteria.associations["transactions"].associations["stateMachineState"] = Criteria()
            criteria.associations["transactions"].associations["paymentMethod"] = Criteria()

            result = client.request_post("search/order", criteria)
            orders = result.data or []
            return orders[0] if orders else None

        order_data = fetch_order_data(order_id=shopware_order_id)

        if not order_data:
            get_logger("on_sales_order_submit").warning(
                f"Could not fetch Shopware order data for {shopware_order_id}"
            )
            return

        # Create Delivery Note if configured and order is shipped
        if setting.sync_delivery_note:
            _create_delivery_note_if_shipped(doc.name, order_data, setting)

        # Create Sales Invoice if configured and order is paid
        if setting.sync_sales_invoice:
            _create_invoice_if_paid(doc.name, order_data, setting)

        create_shopware_log(
            status="Success",
            method="on_sales_order_submit",
            message=f"Processed post-approval sync for Sales Order {doc.name}"
        )

    except Exception as e:
        get_logger("on_sales_order_submit").error(
            f"Error processing post-approval sync for {doc.name}: {e}",
            persist=True
        )
