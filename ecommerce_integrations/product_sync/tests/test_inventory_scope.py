"""Stock only for flagged items, optionally from one warehouse subtree,
minus reserved qty and plus an outside stock from an Item field."""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import patch


class TestInventoryScope(unittest.TestCase):
    def setUp(self):
        from ecommerce_integrations.product_sync.engine import canonical
        self.c = canonical
        __import__("frappe").local._product_sync_memo = {}

    def test_no_flag_means_all_items(self):
        self.assertTrue(self.c._inventory_enabled_for(SimpleNamespace(item_code="A"), SimpleNamespace()))

    def test_flag_limits_items(self):
        import frappe
        with patch.object(frappe, "get_all", return_value=["A"]), \
             patch.object(frappe, "get_meta", return_value=SimpleNamespace(has_field=lambda f: True)):
            sync = SimpleNamespace(inventory_item_flag="custom_transfer_stock")
            self.assertTrue(self.c._inventory_enabled_for(SimpleNamespace(item_code="A"), sync))
            self.assertFalse(self.c._inventory_enabled_for(SimpleNamespace(item_code="B"), sync))

    def test_warehouse_subtree(self):
        import frappe
        with patch.object(frappe.db, "sql", return_value=[("A", 4.0, 1.0)]):
            sync = SimpleNamespace(inventory_warehouse="Stores - X")
            self.assertEqual(self.c._canonical_inventory(SimpleNamespace(item_code="A"), sync)["qty"], 4.0)
            self.assertEqual(self.c._canonical_inventory(SimpleNamespace(item_code="B"), sync)["qty"], 0.0)

    def test_reserved_only_subtracted_when_enabled(self):
        ctx = SimpleNamespace(stock_for=lambda c: 5.0, reserved_for=lambda c: 2.0)
        item = SimpleNamespace(item_code="A")
        self.assertEqual(self.c._canonical_inventory(item, SimpleNamespace(), ctx), {"qty": 5.0})
        sync = SimpleNamespace(inventory_subtract_reserved=1)
        self.assertEqual(self.c._canonical_inventory(item, sync, ctx), {"qty": 3.0})

    def _extra(self, own, reserved=0.0):
        import frappe
        ctx = SimpleNamespace(stock_for=lambda c: own, reserved_for=lambda c: reserved)
        sync = SimpleNamespace(inventory_subtract_reserved=1, inventory_extra_field="custom_supplier_stock",
                               inventory_extra_delivery_time="2-5 Tage")
        with patch.object(frappe, "get_all", return_value=[{"name": "A", "custom_supplier_stock": 6}]), \
             patch.object(frappe, "get_meta",
                          return_value=SimpleNamespace(get_field=lambda f: SimpleNamespace(fieldtype="Float"))):
            return {c: self.c._canonical_inventory(SimpleNamespace(item_code=c), sync, ctx) for c in ("A", "B")}

    def test_extra_stock_added_with_delivery_time_when_own_stock_gone(self):
        out = self._extra(own=1.0, reserved=1.0)
        self.assertEqual(out["A"], {"qty": 6.0, "delivery_time": "2-5 Tage"})
        self.assertEqual(out["B"], {"qty": 0.0})

    def test_backorder_counts_as_zero(self):
        out = self._extra(own=2.0, reserved=5.0)
        self.assertEqual(out["A"], {"qty": 6.0, "delivery_time": "2-5 Tage"})
        self.assertEqual(out["B"], {"qty": 0.0})

    def test_extra_stock_keeps_item_delivery_time_while_own_stock_left(self):
        self.assertEqual(self._extra(own=2.0)["A"], {"qty": 8.0})

    def test_inventory_delivery_time_overrides_basic(self):
        from ecommerce_integrations.product_sync.engine.payload import build_shopware_payload
        from ecommerce_integrations.product_sync.tests.test_payload_partial import (
            TestBuildShopwarePayloadPartial, _StubItem, _stub_sync,
        )
        canonical = TestBuildShopwarePayloadPartial._canonical(None)
        canonical["basic"]["delivery_time"] = "1-3 Tage"
        canonical["inventory"] = {"qty": 6.0, "delivery_time": "2-5 Tage"}
        payload = build_shopware_payload(_StubItem("ITEM-001"), _stub_sync(), canonical,
                                         external_id="x", changed_sections={"inventory"})
        self.assertEqual(payload["deliveryTime"], "2-5 Tage")
        prev = {"inventory": dict(canonical["inventory"])}
        canonical["inventory"] = {"qty": 6.0}
        payload = build_shopware_payload(_StubItem("ITEM-001"), _stub_sync(), canonical, prev_canonical=prev,
                                         external_id="x", changed_sections={"inventory"})
        self.assertEqual(payload["deliveryTime"], "1-3 Tage")

    def test_delivery_time_only_with_override_and_reset_when_it_ends(self):
        from ecommerce_integrations.product_sync.engine.payload import build_shopware_payload
        from ecommerce_integrations.product_sync.tests.test_payload_partial import (
            TestBuildShopwarePayloadPartial, _StubItem, _stub_sync,
        )
        canonical = TestBuildShopwarePayloadPartial._canonical(None)
        canonical["basic"].pop("delivery_time", None)
        canonical["inventory"] = {"qty": 3.0}
        kw = dict(external_id="x", changed_sections={"inventory"})
        payload = build_shopware_payload(_StubItem("ITEM-001"), _stub_sync(), canonical, **kw)
        self.assertNotIn("deliveryTime", payload)
        self.assertNotIn("deliveryTimeId", payload)
        prev = {"inventory": {"qty": 6.0, "delivery_time": "2-5 Tage"}}
        payload = build_shopware_payload(_StubItem("ITEM-001"), _stub_sync(), canonical, prev_canonical=prev, **kw)
        self.assertIsNone(payload["deliveryTimeId"])

    def test_payload_without_inventory_section_sends_no_stock(self):
        from ecommerce_integrations.product_sync.engine.payload import build_shopware_payload
        from ecommerce_integrations.product_sync.tests.test_payload_partial import (
            TestBuildShopwarePayloadPartial, _StubItem, _stub_sync,
        )
        canonical = TestBuildShopwarePayloadPartial._canonical(None)
        canonical.pop("inventory")
        payload = build_shopware_payload(_StubItem("ITEM-001"), _stub_sync(), canonical, external_id="x")
        self.assertNotIn("stock", payload)
