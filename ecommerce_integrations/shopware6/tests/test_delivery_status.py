"""Delivery write-back: partial shipments and merged tracking codes."""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch


class TestDeliveryStatus(unittest.TestCase):
    def test_split_tracking_codes(self):
        from ecommerce_integrations.shopware6.status_sync import split_tracking_codes
        self.assertEqual(split_tracking_codes("A1, B2;A1\nC3"), ["A1", "B2", "C3"])
        self.assertEqual(split_tracking_codes(None), [])
        self.assertEqual(split_tracking_codes(["X", "X", " "]), ["X"])

    def _submit(self, per_delivered):
        from ecommerce_integrations.shopware6 import status_sync as ss
        doc = SimpleNamespace(name="DN-1", lr_no="A1", items=[SimpleNamespace(against_sales_order="SO-1")])
        values = {"shopware_order_id": "ord-1", "per_delivered": per_delivered}
        with patch.object(ss, "is_shopware_enabled", return_value=True), \
             patch.object(ss.frappe.db, "get_value", side_effect=lambda dt, n, f: values.get(f)), \
             patch.object(ss.frappe, "enqueue") as enq, \
             patch.object(ss, "create_shopware_log"), \
             patch.object(ss, "ORDER_ID_FIELD", "shopware_order_id"), \
             patch.object(ss.frappe, "get_cached_doc", return_value=SimpleNamespace(auto_create_invoice_on_shipment=0)):
            ss.on_delivery_note_submit(doc)
        return enq.call_args_list[0].kwargs["action"]

    def test_full_and_partial(self):
        self.assertEqual(self._submit(100), "ship")
        self.assertEqual(self._submit(40), "ship_partially")

    def test_skip_auto_invoice(self):
        from ecommerce_integrations.shopware6 import status_sync as ss
        for skip, calls in ((0, 2), (1, 1)):
            doc = SimpleNamespace(name="DN-1", lr_no="", skip_auto_invoice=skip,
                                  items=[SimpleNamespace(against_sales_order="SO-1")])
            values = {"shopware_order_id": "ord-1", "per_delivered": 100}
            with patch.object(ss, "is_shopware_enabled", return_value=True), \
                 patch.object(ss.frappe.db, "get_value", side_effect=lambda dt, n, f: values.get(f)), \
                 patch.object(ss.frappe, "enqueue") as enq, \
                 patch.object(ss, "create_shopware_log"), \
                 patch.object(ss, "ORDER_ID_FIELD", "shopware_order_id"), \
                 patch.object(ss.frappe, "get_cached_doc", return_value=SimpleNamespace(auto_create_invoice_on_shipment=1)):
                ss.on_delivery_note_submit(doc)
            self.assertEqual(enq.call_count, calls)

    def test_tracking_codes_are_merged(self):
        from ecommerce_integrations.shopware6 import status_sync as ss
        client = MagicMock()
        client.request_post.return_value = SimpleNamespace(data=[{"id": "d1", "trackingCodes": ["OLD"]}])
        fn = getattr(ss.update_shopware_delivery_status, "__wrapped__", None)
        if fn is None:
            self.skipTest("decorator does not expose __wrapped__")
        self.assertTrue(fn(client, "ord-1", None, tracking_number="NEW,OLD"))
        client.request_patch.assert_called_once_with("order-delivery/d1", {"trackingCodes": ["OLD", "NEW"]})
        client.request_post.assert_called_once()  # search only, no state change


class TestShippingMailSkip(unittest.TestCase):
    """The shipping mail is held back only when a new invoice (and its mail) follows."""

    def _skip(self, existing_invoice=None, sales_order="SO-1", flags=None, auto=1):
        from ecommerce_integrations.ecommerce_integrations import channel_aware_notification as can
        from ecommerce_integrations.shopware6 import status_sync as ss
        doc = SimpleNamespace(
            name="DN-2",
            flags=SimpleNamespace(**(flags or {})),
            get=lambda f, d=None: {
                "ecommerce_source": can.STOREFRONT_SHOPWARE,
                "items": [{"against_sales_order": sales_order}],
            }.get(f, d),
        )
        with patch.object(can.frappe.db, "get_single_value", return_value=auto), \
             patch.object(ss, "find_existing_invoice", return_value=existing_invoice):
            return can._skip("Ecommerce Delivery Note", doc, {})

    def test_first_shipment_waits_for_invoice_mail(self):
        self.assertTrue(self._skip())

    def test_second_partial_shipment_gets_its_own_mail(self):
        self.assertFalse(self._skip(existing_invoice="SINV-1"))

    def test_no_sales_order_gets_its_own_mail(self):
        self.assertFalse(self._skip(sales_order=None))

    def test_forced_after_failed_invoice(self):
        self.assertFalse(self._skip(flags={"send_shipping_mail": True}))

    def test_auto_invoice_off(self):
        self.assertFalse(self._skip(auto=0))

    def test_failed_invoice_sends_shipping_mail(self):
        from ecommerce_integrations.shopware6 import status_sync as ss
        notification = MagicMock()
        dn = SimpleNamespace(flags=SimpleNamespace())
        with patch.object(ss, "find_existing_invoice", return_value=None), \
             patch("erpnext.stock.doctype.delivery_note.delivery_note.make_sales_invoice", side_effect=Exception("boom")), \
             patch.object(ss, "create_shopware_log"), \
             patch.object(ss, "get_logger"), \
             patch.object(ss.frappe.db, "get_value", return_value=1), \
             patch.object(ss.frappe, "get_doc", side_effect=lambda dt, n: dn if dt == "Delivery Note" else notification):
            self.assertIsNone(ss.create_invoice_from_delivery_note("DN-2", "SO-1", "ord-1"))
        notification.send.assert_called_once_with(dn)
        self.assertTrue(dn.flags.send_shipping_mail)


class TestShippingMailWaitsForTracking(unittest.TestCase):
    def _awaits(self, tracking="", method="", is_return=0, hours=24, forced=False, dn="DN-1"):
        from ecommerce_integrations.ecommerce_integrations import shipping_mail as sm
        doc = SimpleNamespace(
            doctype="Sales Invoice",
            flags=SimpleNamespace(send_shipping_mail=forced),
            get=lambda f, d=None: {"is_return": is_return}.get(f, d),
        )
        brand = {"shipping_mail_wait_hours": hours, "shipping_methods_without_tracking": "Abholung\n"}
        info = {"delivery_note": dn, "tracking_no": tracking, "tracking_url": ""}
        with patch.object(sm, "get_shipment_info", return_value=info), \
             patch.object(sm, "_shipping_method", return_value=method):
            return sm.awaits_tracking(doc, brand)

    def test_waits_without_tracking(self):
        self.assertTrue(self._awaits())

    def test_sends_with_tracking(self):
        self.assertFalse(self._awaits(tracking="0123"))

    def test_pickup_is_not_held(self):
        self.assertFalse(self._awaits(method=" abholung "))

    def test_credit_note_is_not_held(self):
        self.assertFalse(self._awaits(is_return=1))

    def test_off_when_no_wait_time(self):
        self.assertFalse(self._awaits(hours=0))

    def test_release_and_fallback_send_anyway(self):
        self.assertFalse(self._awaits(forced=True))

    def test_invoice_without_shipment_is_not_held(self):
        self.assertFalse(self._awaits(dn=""))
