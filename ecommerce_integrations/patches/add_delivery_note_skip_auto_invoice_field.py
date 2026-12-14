"""Add ``Delivery Note.skip_auto_invoice`` so replacement shipments or
samples sent against a Shopware order don't get an automatic invoice."""

import frappe


def execute() -> None:
    if not frappe.db.exists("DocType", "Delivery Note"):
        return
    from ecommerce_integrations.shopware6.custom_fields import setup_custom_fields

    setup_custom_fields()
