"""Shared helpers used by both Shopware and Medusa pull handlers.

The two backends paginate differently (Shopware uses ``POST /api/search/*``
with a ``Criteria`` object, Medusa uses ``GET /admin/*`` with
``offset/limit``) but they agree on:

- pagination caps (``_MAX_PER_RUN``, ``_PAGE_SIZE``)
- the watermark contract (fall back to ``now - lookback_hours`` when
  no successful pull has happened yet)
- per-page bulk-existence-check semantics (look up everything from
  the page in one SELECT, treat hits as "already synced, skip")

Keeping these in one place ensures the two pull handlers don't drift.
"""

from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import frappe
from frappe.utils import add_to_date, get_datetime, get_system_timezone, now_datetime

# Hard cap per run. Keeps a runaway pull from hammering the API and
# blocking the queue; if more rows than this need catching up, the
# operator should drop ``lookback_hours`` and re-run.
MAX_PER_RUN = 1000
PAGE_SIZE = 100

# Every run looks back at least this far, so a record that was skipped or not
# yet visible is found again. Known records cost one SELECT per page.
OVERLAP_HOURS = 48


class PullIncomplete(Exception):
    """A pull stopped early (page failed, cap hit). Carries the counts so far."""

    def __init__(self, message: str, succeeded: int, failed: int):
        super().__init__(message)
        self.succeeded = succeeded
        self.failed = failed


def resolve_watermark(sync_doc, field: str) -> datetime:
    """Start of the window to fetch, in site time.

    The last fully successful pull, but at least ``OVERLAP_HOURS`` back; the
    lookback window on the first run. Never earlier than ``ignore_before``.
    """
    raw = getattr(sync_doc, field, None)
    if raw:
        since = min(get_datetime(raw), add_to_date(now_datetime(), hours=-OVERLAP_HOURS))
    else:
        hours = int(getattr(sync_doc, "lookback_hours", None) or 168)
        since = add_to_date(now_datetime(), hours=-hours)
    ignore_before = getattr(sync_doc, "ignore_before", None)
    return max(since, get_datetime(ignore_before)) if ignore_before else since


def as_utc_iso(dt: datetime) -> str:
    """Naive site time -> ISO-8601 in UTC, as the backends' filters expect."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo(get_system_timezone()))
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def heartbeat(sync_doc) -> None:
    """Tell the stale-run sweeper that this pull is alive."""
    now = now_datetime()
    frappe.db.set_value(
        "Ecommerce Pull Sync", sync_doc.name, "last_heartbeat_at", now, update_modified=False,
    )
    run = sync_doc.flags.pull_run
    if run:
        frappe.db.set_value("Ecommerce Sync Run", run, "finished_at", None)
    frappe.db.commit()


def existing_record_set(
    doctype: str, fieldname: str, candidate_ids: list[str],
) -> set[str]:
    """Bulk existence-check used by every pull handler.

    Replaces a per-record ``frappe.db.get_value(doctype, {fieldname: id})``
    with one indexed SELECT that returns every id from ``candidate_ids``
    already present in ``doctype.fieldname``. Caller treats the
    returned set as "skip — already in ERPNext".
    """
    if not candidate_ids:
        return set()
    rows = frappe.get_all(
        doctype,
        filters={fieldname: ("in", list(candidate_ids))},
        pluck=fieldname,
        limit=0,
    )
    return set(rows)
