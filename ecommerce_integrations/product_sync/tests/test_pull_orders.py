"""Order pull: UTC window, watermark only after full success, shared order lock."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

NOW = datetime(2027, 1, 10, 12, 0)


def _add(dt, hours=0, minutes=0):
    return dt + timedelta(hours=hours, minutes=minutes)


class TestWindow(unittest.TestCase):
    def _since(self, **fields):
        from ecommerce_integrations.product_sync.pull_handlers import _common as c

        doc = SimpleNamespace(lookback_hours=168, **fields)
        with patch.object(c, "now_datetime", return_value=NOW), \
             patch.object(c, "add_to_date", _add), \
             patch.object(c, "get_datetime", lambda v: v):
            return c.resolve_watermark(doc, "last_order_pulled_at")

    def test_recent_watermark_still_looks_back_48_hours(self):
        self.assertEqual(self._since(last_order_pulled_at=NOW), NOW - timedelta(hours=48))

    def test_old_watermark_is_kept_after_an_outage(self):
        old = NOW - timedelta(days=5)
        self.assertEqual(self._since(last_order_pulled_at=old), old)

    def test_never_before_ignore_before(self):
        floor = NOW - timedelta(hours=3)
        self.assertEqual(self._since(last_order_pulled_at=NOW, ignore_before=floor), floor)
        self.assertEqual(self._since(ignore_before=floor), floor)

    def test_site_time_is_sent_as_utc(self):
        from ecommerce_integrations.product_sync.pull_handlers import _common as c

        with patch.object(c, "get_system_timezone", return_value="Europe/Berlin"):
            self.assertEqual(c.as_utc_iso(datetime(2027, 1, 1)), "2026-12-31T23:00:00.000Z")
            self.assertEqual(c.as_utc_iso(datetime(2027, 7, 1)), "2027-06-30T22:00:00.000Z")


class TestPullOrders(unittest.TestCase):
    def _pull(self, orders, known=(), create=None, locked=False, request=None):
        from ecommerce_integrations.product_sync.pull_handlers import shopware as h

        client = MagicMock()
        client.request_post.side_effect = request or (lambda *_: SimpleNamespace(data=orders))
        cache = MagicMock()
        cache.lock.return_value.acquire.return_value = not locked
        self.create = MagicMock(side_effect=create or (lambda o: "SO-" + o["id"]))
        with patch("ecommerce_integrations.shopware6.connection.get_shopware_client", return_value=client), \
             patch("ecommerce_integrations.shopware6.order.order_sync.create_sales_order", self.create), \
             patch.object(h, "existing_record_set", return_value=set(known)), \
             patch.object(h, "_watermark", return_value=NOW), \
             patch.object(h, "as_utc_iso", return_value="x"), \
             patch.object(h, "heartbeat"), \
             patch.object(h.frappe, "db", MagicMock()), \
             patch.object(h.frappe, "log_error"), \
             patch.object(h.frappe, "get_traceback", return_value=""), \
             patch.object(h.frappe, "cache", return_value=cache):
            return h.pull_orders(SimpleNamespace(name="Pull"))

    def test_only_missing_orders_are_created(self):
        self.assertEqual(self._pull([{"id": "a"}, {"id": "b"}], known=["a"]), (2, 0))
        self.create.assert_called_once_with({"id": "b"})

    def test_order_locked_by_the_webhook_is_left_alone(self):
        self.assertEqual(self._pull([{"id": "a"}], locked=True), (0, 0))
        self.create.assert_not_called()

    def test_one_failure_does_not_stop_the_rest(self):
        def create(order):
            if order["id"] == "a":
                raise ValueError("broken")
            return "SO"

        self.assertEqual(self._pull([{"id": "a"}, {"id": "b"}], create=create), (1, 1))

    def test_failed_page_is_reported(self):
        from ecommerce_integrations.product_sync.pull_handlers._common import PullIncomplete

        with self.assertRaises(PullIncomplete):
            self._pull([], request=ConnectionError("down"))


class TestWatermark(unittest.TestCase):
    def _run(self, **handler):
        from ecommerce_integrations.product_sync import pull_tasks as t

        counts, errors = {}, []
        doc = SimpleNamespace(name="Pull", backend="Shopware")
        module = SimpleNamespace(pull_orders=MagicMock(**handler))
        with patch.object(t, "_backend_handler_module", return_value=module), \
             patch.object(t, "now_datetime", return_value=NOW), \
             patch.object(t.frappe, "db", MagicMock()) as db:
            t._pull_one_target(doc, "orders", counts, errors)
        return db.set_value.called, counts, errors

    def test_advances_only_after_full_success(self):
        from ecommerce_integrations.product_sync.pull_handlers._common import PullIncomplete

        self.assertEqual(self._run(return_value=(3, 0)), (True, {"orders_pulled": 3, "orders_failed": 0}, []))
        moved, counts, errors = self._run(return_value=(2, 1))
        self.assertFalse(moved)
        self.assertTrue(errors)
        moved, counts, errors = self._run(side_effect=PullIncomplete("page 2", 5, 1))
        self.assertFalse(moved)
        self.assertEqual(counts, {"orders_pulled": 5, "orders_failed": 1})
        self.assertTrue(errors)


if __name__ == "__main__":
    unittest.main()
