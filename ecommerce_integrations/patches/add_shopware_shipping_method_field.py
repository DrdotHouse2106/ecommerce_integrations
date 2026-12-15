"""Add ``shopware_shipping_method`` to Sales Order and Delivery Note so the
shipping method chosen in the shop is visible when packing."""

import frappe


def execute() -> None:
    if not frappe.db.exists("DocType", "Delivery Note"):
        return
    from ecommerce_integrations.shopware6.custom_fields import setup_custom_fields

    setup_custom_fields()
