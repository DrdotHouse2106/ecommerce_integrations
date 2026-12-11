"""Canonical payload + hash for delta-detection.

The Phase-3 differ asks two questions per Item: (1) what would I push?
and (2) is that different from what I last pushed? This module is the
answer to both.

``build_canonical_payload(item, sync)`` walks the Item, reads the
Sync doc's field toggles, and emits a deterministic, JSON-serialisable
dict. ``compute_hash(payload)`` hashes that dict with SHA-256.

Determinism rules — break any of these and hashes spuriously change:

1. **Stable key order** — JSON is serialised with ``sort_keys=True``.
2. **Stable string form** — strings are stripped + internal whitespace
   collapsed to single spaces; ``None`` becomes ``""``; missing
   attributes are treated as ``None``.
3. **Stable numeric form** — floats are rounded to 4 decimal places
   (cents-precise for typical retail prices). ``Decimal`` is funnelled
   through the same rounding.
4. **Stable list order** — lists of structured items (images,
   attributes, channel prices) are sorted on a stable key (URL, name,
   channel_id).
5. **Schema version tag** — the top-level ``v`` field bumps when we
   add a section in a backward-incompatible way, so old hashes never
   collide with new ones.
6. **Toggle-aware** — sections only land in the payload when the
   matching ``sync_*`` toggle is set, so an operator who switches
   ``sync_images=0`` does not trigger every item to "drift".
7. **Backend-agnostic** — the same payload shape is used for Shopware
   and Medusa. Adapters compute the same hash from their live data so
   the differ can compare apples to apples.

The module is intentionally thin on ``frappe.*``-imports: most
callsites pass in a pre-loaded ``item`` doc (from ``frappe.get_doc``)
plus a ``sync`` doc. Imports happen lazily inside the section helpers
where Bin/Item-Price/File lookups need them.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

# Schema version. Bump only on backward-incompatible changes to the
# payload shape (added/removed top-level keys, changed semantics). Do
# NOT bump for "we now collect a new property" — that is data drift,
# not schema drift, and will naturally produce different hashes.
#
# v3 (2026-06): ``properties.ecommerce_properties`` rows now carry
# ``group_order`` + ``option_order`` from the
# ``Ecommerce Property Group`` catalog, and rows are sorted by those
# instead of ``(name, value)``. The catalog gives the operator one
# global knob per property to retune storefront ordering (Shopware
# only supports per-group position anyway); the position landing in
# the hash means re-ordering the catalog naturally triggers a re-push
# to Shopware and Medusa. The bump invalidates cached hashes so every
# item re-emits canonical with the new shape on the next sync.
#
# v4 (2026-06): ``pricing.base_net`` added so the Medusa adapter can
# send net prices (Medusa's pricing module derives gross via the
# region's tax_rate at display time, producing consistent
# tax-on-sum rounding for multi-line orders — Shopware keeps using
# the existing ``base_price`` gross value).
#
# v5 (2026-06): ``basic.min_order_qty`` added (sparse — only emitted
# when > 1) so carton-based minimum order quantities reach Shopware's
# ``minPurchase`` / ``purchaseSteps``. Sparse emission keeps the hash
# of the overwhelming majority of items (no MOQ) stable across the
# version bump; removing an Item's MOQ drops the key, flips the
# ``basic`` hash and the adapter pushes the reset (minPurchase=1).
#
# v6 (2026-06): ``properties.custom_fields`` added (sparse — only when
# the item has Custom-Field-typed ecommerce_properties flagged for this
# backend). Custom-Field rows are machine/integration markers, kept out
# of the customer-facing ``ecommerce_properties`` display list. The
# Medusa adapter folds them into top-level product ``metadata`` so a
# row marked ``sync_to_medusa`` but typed Custom Field actually reaches
# Medusa (previously it reached no channel — Shopware customFields gate
# on ``sync_to_shopware``, the Medusa metadata.properties list excludes
# Custom-Field rows).
#
# v7 (2026-07): ``basic.restock_time`` added (sparse — only when > 0)
# so Shopware's "Nachbestellung in X Tagen" (restockTime) reaches the
# product. ``basic.delivery_time`` now also folds in Shopware Setting's
# ``default_delivery_time`` fallback (and restock_time folds in
# ``default_restock_time``) when the Item's own field is empty — the
# bump ensures a change to either global default re-hashes every item
# still relying on the fallback, instead of silently going stale.
#
# v8 (2026-08): ``basic.weight``/``height``/``width``/``length`` and
# ``basic.is_closeout`` added. These previously only existed in the
# dead legacy ``export/product_mapper.py`` uploader — the live
# per-Item-save engine never pushed them, so shipping-cost calculation
# (weight/dimension-based carrier rules) and closeout badge/stock=0
# handling silently stopped working once the engine replaced the
# legacy uploader as the active push path. Sparse emission (only when
# set/nonzero) so items without WeClapp's ``item_height``/``width``/
# ``length``/``abverkauf`` custom fields keep a stable hash.
#
# v9 (2026-08): ``basic.grundpreis_unit``/``grundpreis_reference_qty``/
# ``grundpreis_purchase_qty`` added (sparse — only when WeClapp's
# ``grundpreis_masseinheit`` is set) so Shopware's price-per-unit
# ("Grundpreis", PAngV) display reaches the storefront for the items
# that legally require it. Gated on the *unit* field specifically
# (rather than the two decimal fields) because only a minority of
# items need a Grundpreis at all — most items legitimately have all
# three fields empty, and that emptiness must stay hash-stable.
#
# v10 (2026-09): ``basic.delivery_time`` gains a second fallback layer
# between the Item's own field and ``default_delivery_time``: WeClapp
# sync's ``wc_average_delivery_time`` (a plain day count), when that
# app is installed and populated. Priority is now Item.delivery_time →
# wc_average_delivery_time → Shopware Setting default — the bump
# ensures items that were previously falling straight through to the
# global default re-hash once the WeClapp field starts winning instead.
# No bump for the inventory options (reserved qty, outside stock, its
# delivery time): with them off the inventory section stays ``{"qty": x}``.
PAYLOAD_VERSION = 10

# Float precision for hashing. 4 decimals is "1/100th of a cent" —
# plenty for retail prices and stock floats; small enough to swallow
# float-arithmetic noise.
_FLOAT_DECIMALS = 4


def build_canonical_payload(item, sync, ctx=None) -> dict[str, Any]:
    """Return the canonical payload dict for one Item under one Sync.

    ``item`` can be either a real Frappe Item doc (with all child
    tables resolved) or an ``ItemSnapshot`` from
    :class:`BulkContext` — both quack the same way for the attributes
    we read. ``ctx`` is the optional :class:`BulkContext`; when set,
    expensive lookups (stock, price, images) bypass per-item queries
    and hit the pre-loaded in-memory dicts.
    """
    payload: dict[str, Any] = {
        "v": PAYLOAD_VERSION,
        "item_code": _norm_str(item.item_code),
        "is_variant": bool(getattr(item, "variant_of", None)),
        # ``variant_of`` is NOT hashed: ERPNext stores the parent's
        # item_code, Shopware stores its own parentId UUID — they can
        # never match, so including either side would force every
        # variant Item to look like permanent drift. The is_variant
        # boolean is enough for hash parity.
    }
    if getattr(item, "variant_of", None) and _template_synced(item.variant_of, sync):
        # Only present once true, so variants of unsynced templates keep
        # their hash; flips once (with an empty delta, the payload always
        # carries parentId) when the template gets its backend id.
        payload["parent_synced"] = True
    if _flag(sync, "sync_basic_fields", default=True):
        payload["basic"] = _canonical_basic(item, sync)
        # Dynamic Item→Shopware customField mappings configured by
        # the operator on Shopware Setting.item_custom_field_mappings.
        # Lives under ``basic`` so it shares the section's delta gate
        # — a mapping value change flips the basic hash and the
        # payload builder re-emits ``customFields``.
        dyn = _canonical_dynamic_custom_fields(item)
        if dyn:
            payload["basic"]["dynamic_custom_fields"] = dyn
        # ``customFields`` is replicated per-language onto the wire (see
        # ``build_shopware_payload``). Fold the resolved target language IDs
        # into the basic hash so a change to the ``custom_field_sync_languages``
        # setting — or a newly added Shopware language — flips the hash and the
        # item re-pushes its per-language customFields through the normal delta
        # gate (no manual force, no PAYLOAD_VERSION bump). Hash-only: the
        # payload builder never reads this key, so it stays off the wire. Only
        # added when the item actually emits customFields, so items without any
        # stay hash-stable.
        _b = payload["basic"]
        if (
            _b.get("dynamic_custom_fields")
            or _b.get("ai_short_description")
            or _b.get("ai_benefits")
            or _b.get("ai_seo_description")
        ):
            from ecommerce_integrations.product_sync.engine.payload import (
                _custom_field_sync_setting,
            )

            # Hash the durable *setting* (DB-only), not the live-resolved
            # language IDs — so a Shopware API hiccup during canonical build
            # can't flip the hash and cause spurious re-pushes. A setting change
            # still flips it; adding a brand-new Shopware language while the
            # setting stays ``all`` needs a one-off forced re-sync (documented).
            _b["custom_field_languages"] = _custom_field_sync_setting()
    # Per-item Sales-Channel visibility, resolved via the shared
    # Catalog-Mirror resolver (Smart Collections + Catalog Mirror
    # placements + per-item channel overrides). Owns its own
    # canonical section so a Smart Collection membership change
    # flips the hash → drift → re-push the visibility set without
    # touching the unrelated basic / pricing / properties sections.
    #
    # Opt-in per Sync via the ``sync_visibilities`` flag, default
    # OFF. Operators need to first ensure Catalog Mirror +
    # Smart Collections cover every (item, channel) placement they
    # want preserved — without that pre-check, flipping the flag
    # would prune live visibility entries the resolver doesn't
    # know about (typically items left behind from a legacy
    # uploader run on a channel that no Catalog-Mirror / Smart
    # Collection currently targets). Both backends supported:
    # Shopware projects onto ``product.visibilities`` (with the
    # 10/20/30 visibility-level enum), Medusa onto
    # ``product.sales_channels`` (binary in/out, all entries get
    # visibility=30 by convention to keep the canonical shape
    # symmetric).
    if _flag(sync, "sync_visibilities", default=False):
        payload["visibilities"] = _canonical_visibilities(item, sync)
    if _flag(sync, "sync_pricing", default=True):
        payload["pricing"] = _canonical_pricing(item, sync, ctx)
    if _flag(sync, "sync_inventory", default=True) and _inventory_enabled_for(item, sync):
        payload["inventory"] = _canonical_inventory(item, sync, ctx)
    if _flag(sync, "sync_images", default=True):
        payload["images"] = _canonical_images(item, sync, ctx)
    if _flag(sync, "sync_properties", default=True):
        payload["properties"] = _canonical_properties(item, sync)
    if _flag(sync, "sync_seo_fields", default=False):
        payload["seo"] = _canonical_seo(item, sync)
    if _flag(sync, "sync_taxes", default=True):
        payload["taxes"] = _canonical_taxes(item, sync)
    # On by default: the Item-Group → category mapping is part of the
    # payload and drift triggers a re-assignment push. Off leaves
    # category assignment to the backend (e.g. a shop-side rule
    # plugin); the section is then absent so neither the hash, the
    # differ nor the payload builder touch categories.
    if _flag(sync, "sync_categories", default=True):
        payload["categories"] = _canonical_categories(item, sync)
    return payload


def compute_hash(payload: dict[str, Any]) -> str:
    """SHA-256 hex digest of the canonical JSON serialisation."""
    return hashlib.sha256(_serialise(payload).encode("utf-8")).hexdigest()


def compute_hash_for(item, sync) -> str:
    """Build canonical payload and hash it in one go."""
    return compute_hash(build_canonical_payload(item, sync))


# ─── Per-field delta — canonical (de)serialisation ─────────────────────


def encode_canonical(payload: dict[str, Any]) -> str:
    """gzip-then-base64 the canonical so it fits a single
    ``Ecommerce Item.last_synced_canonical`` (Long Text) column.

    Typical compression on the canonical's repetitive JSON shape is
    ~10×, so a 5–10 kB raw payload lands at ~500–1000 bytes stored.
    """
    import base64
    import gzip
    raw = _serialise(payload).encode("utf-8")
    return base64.b64encode(gzip.compress(raw, mtime=0)).decode("ascii")


def decode_canonical(stored: str | None) -> dict[str, Any] | None:
    """Reverse of :func:`encode_canonical`. Returns ``None`` on missing
    or corrupt input — callers treat that as "no prior canonical
    stored, push everything"."""
    if not stored:
        return None
    import base64
    import gzip
    try:
        return json.loads(gzip.decompress(base64.b64decode(stored)).decode("utf-8"))
    except Exception:  # noqa: BLE001
        return None


# Top-level canonical sections that the apply path treats as
# independent change-units. A section listed here corresponds to one
# block of ``build_*_payload`` output AND/OR one Phase-C enrichment
# call — the apply path uses set membership to decide what to push.
CANONICAL_SECTIONS: tuple[str, ...] = (
    "basic",
    "pricing",
    "inventory",
    "images",
    "properties",
    "seo",
    "taxes",
    "categories",
    # Per-item Sales-Channel visibility (opt-in via ``sync_visibilities``).
    # Listed here so a visibility-only change produces a non-empty
    # ``changed_sections`` set and the apply pipeline's Phase-C
    # visibility reconcile can gate on it.
    "visibilities",
)


def changed_sections(
    stored: dict[str, Any] | None,
    proposed: dict[str, Any],
) -> set[str]:
    """Return the canonical section names whose serialised form
    differs between ``stored`` and ``proposed``.

    Sections present only in ``proposed`` (e.g. a new field gated by a
    just-flipped sync toggle) count as changed. Sections present only
    in ``stored`` but removed from ``proposed`` ALSO count as changed
    — the apply path may want to push a clearing value.

    When ``stored`` is ``None`` every section in ``proposed`` is
    returned: first-time pushes have no prior canonical to compare
    against and need the full payload.
    """
    if stored is None:
        return {sec for sec in CANONICAL_SECTIONS if sec in proposed}
    changed: set[str] = set()
    for sec in CANONICAL_SECTIONS:
        cur = stored.get(sec)
        prop = proposed.get(sec)
        # Compare the deterministically-serialised form so dict-key
        # order or list-internal ordering quirks don't leak through.
        if _serialise_value(cur) != _serialise_value(prop):
            changed.add(sec)
    return changed


def _serialise_value(value: Any) -> str:
    """Stable string repr of a canonical sub-value — same rules as the
    top-level :func:`_serialise` so nested comparisons match the hash
    semantics exactly."""
    if value is None:
        return "null"
    return json.dumps(
        value,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        default=_default,
    )


def diff_payloads(
    current: dict[str, Any] | None, proposed: dict[str, Any],
) -> list[dict[str, Any]]:
    """Per-field diff between two canonical payloads.

    Walks the proposed payload top-down. For each leaf field returns a
    ``{field, current, proposed, change_kind}`` dict matching the
    ``FieldDiff`` dataclass. Lists/dicts at the value level are
    compared by canonical-JSON equality, then dumped as short
    previews so the renderer can show "images: [+3, -1]".

    Top-level keys with section semantics (``basic``, ``pricing``,
    etc.) are unfolded one level so the differ output reads like
    ``basic.name`` / ``pricing.list_price`` instead of one giant
    "basic" blob.
    """
    diffs: list[dict[str, Any]] = []
    current = current or {}
    sections = set(current.keys()) | set(proposed.keys())
    # 'v' is schema version, not user-facing
    sections.discard("v")
    for sec in sorted(sections):
        cur_val = current.get(sec)
        prop_val = proposed.get(sec)
        if cur_val == prop_val:
            continue
        if isinstance(prop_val, dict) or isinstance(cur_val, dict):
            cur_dict = cur_val if isinstance(cur_val, dict) else {}
            prop_dict = prop_val if isinstance(prop_val, dict) else {}
            for k in sorted(set(cur_dict.keys()) | set(prop_dict.keys())):
                c = cur_dict.get(k)
                p = prop_dict.get(k)
                if c == p:
                    continue
                diffs.append({
                    "field": f"{sec}.{k}",
                    "current": _to_string(c),
                    "proposed": _to_string(p),
                    "change_kind": _classify_change(c, p),
                })
        else:
            diffs.append({
                "field": sec,
                "current": _to_string(cur_val),
                "proposed": _to_string(prop_val),
                "change_kind": _classify_change(cur_val, prop_val),
            })
    return diffs


# ─── Section builders ────────────────────────────────────────────────


def _get_dynamic_field_mappings() -> list[dict[str, str]]:
    """Read the operator-configured Item→Shopware customField
    mappings from Shopware Setting. Cached on ``frappe.local`` so
    every per-item canonical build inside a Sync run reads from
    memory. Returns ``[]`` on Medusa-only sites where the doctype
    doesn't exist.

    Each mapping dict has keys ``item_field``, ``shopware_custom_field``
    and ``field_type`` — the canonical only needs the first and last;
    the payload builder consumes ``shopware_custom_field``.
    """
    import frappe
    cache_key = "_psync_dyn_cf_mappings"
    cached = getattr(frappe.local, cache_key, None)
    if cached is not None:
        return cached
    out: list[dict[str, str]] = []
    try:
        settings = frappe.get_cached_doc("Shopware Setting")
        rows = getattr(settings, "item_custom_field_mappings", None) or []
        for row in rows:
            item_field = (getattr(row, "item_field", "") or "").strip()
            shopware_key = (getattr(row, "shopware_custom_field", "") or "").strip()
            field_type = (getattr(row, "field_type", "") or "Text").strip() or "Text"
            if item_field and shopware_key:
                out.append({
                    "item_field": item_field,
                    "shopware_custom_field": shopware_key,
                    "field_type": field_type,
                })
    except Exception:  # noqa: BLE001
        # Setting doctype missing on this site (Medusa-only) or the
        # patch hasn't run yet — silently return empty so the engine
        # behaves as if no mappings were configured.
        pass
    setattr(frappe.local, cache_key, out)
    return out


def _get_shopware_product_defaults() -> dict[str, Any]:
    """Read Shopware Setting's ``default_delivery_time`` /
    ``default_restock_time`` — global fallbacks applied only when an
    Item's own field is empty. Cached on ``frappe.local`` per the same
    pattern as :func:`_get_dynamic_field_mappings`. Returns ``{}`` on
    Medusa-only sites where the doctype doesn't exist.
    """
    import frappe
    cache_key = "_psync_shopware_product_defaults"
    cached = getattr(frappe.local, cache_key, None)
    if cached is not None:
        return cached
    out: dict[str, Any] = {}
    try:
        settings = frappe.get_cached_doc("Shopware Setting")
        out["delivery_time"] = (getattr(settings, "default_delivery_time", "") or "").strip()
        out["restock_time"] = int(getattr(settings, "default_restock_time", 0) or 0)
    except Exception:  # noqa: BLE001
        # Setting doctype missing on this site (Medusa-only) or the
        # patch hasn't run yet — silently return empty so the engine
        # behaves as if no defaults were configured.
        pass
    setattr(frappe.local, cache_key, out)
    return out


def _has_wc_average_delivery_time_field() -> bool:
    """Whether the WeClapp sync app's ``wc_average_delivery_time`` custom
    field is installed on Item. Memoised per run on ``frappe.local`` — the
    field can't appear or disappear mid-sync, so one meta lookup per run
    is enough (``frappe.get_meta`` is itself cached, but this skips even
    that repeated call).
    """
    import frappe
    cache_key = "_psync_has_wc_average_delivery_time_field"
    cached = getattr(frappe.local, cache_key, None)
    if cached is not None:
        return cached
    result = frappe.get_meta("Item").has_field("wc_average_delivery_time")
    setattr(frappe.local, cache_key, result)
    return result


def _wc_average_delivery_time_str(item) -> str:
    """WeClapp's ``wc_average_delivery_time`` (plain day count) as a
    Shopware-style delivery-time string, or ``""`` when the field isn't
    installed or has no value.
    """
    if not _has_wc_average_delivery_time_field():
        return ""
    try:
        days = int(getattr(item, "wc_average_delivery_time", 0) or 0)
    except (TypeError, ValueError):
        return ""
    return f"{days} Tage" if days > 0 else ""


def _coerce_dynamic_value(raw: Any, field_type: str) -> Any:
    """Coerce an Item field value to the operator-selected output
    type. ``Skip-If-Empty`` returns ``None`` to signal "omit this
    key entirely" — the caller drops the entry from the canonical
    so an empty Item field doesn't pollute the customFields with a
    falsey value that would override the Shopware default."""
    if field_type == "Skip-If-Empty":
        if raw in (None, "", 0, False, [], {}):
            return None
        return raw
    if field_type == "Boolean":
        if raw in (None, "", 0, "0", False, "false", "False"):
            return False
        return True
    if field_type == "Integer":
        try:
            return int(raw or 0)
        except Exception:  # noqa: BLE001
            return 0
    if field_type == "Float":
        try:
            return float(raw or 0)
        except Exception:  # noqa: BLE001
            return 0.0
    # Text (default)
    return _norm_str(str(raw) if raw is not None else "")


def _canonical_dynamic_custom_fields(item) -> dict[str, Any]:
    """Build the dict that gets folded into ``basic.dynamic_custom_fields``.

    Two sources feed the same Shopware ``customFields`` slot:

    1. **Operator-configured Item-field mappings**
       (``Shopware Setting.item_custom_field_mappings``). One row =
       one Item DocType field forwarded to a fixed Shopware
       customField key, with coercion (Boolean / Text / Integer /
       Float / Skip-If-Empty).

    2. **``Item Ecommerce Property`` rows with
       ``property_type = "Custom Field"``** (the in-doctype routing
       flag). The Shopware key is derived from the property name via
       :func:`shopware_custom_field_name` (``Zubehör`` → ``erpnext_zubehör``);
       the value is normalised via :func:`coerce_custom_field_value`
       (recognises ``true`` / ``false`` strings as booleans). No
       mapping-table entry needed — the property's own ``property_type``
       is the routing decision, which keeps the universal property
       table the single source of truth for custom-field-style data
       across channels.

    Keys are the Shopware customField slot names, values are the
    coerced values. Sorted on insertion order is fine —
    ``_serialise`` sorts dict keys at hash time so the hash is
    stable regardless of input ordering.
    """
    out: dict[str, Any] = {}
    # Source 1: operator-configured Item-field mappings.
    for mapping in _get_dynamic_field_mappings():
        raw = getattr(item, mapping["item_field"], None)
        coerced = _coerce_dynamic_value(raw, mapping["field_type"])
        if coerced is None:
            continue  # Skip-If-Empty rule
        out[mapping["shopware_custom_field"]] = coerced

    # Source 2: ecommerce_properties of type "Custom Field".
    from ecommerce_integrations.property_utils import (
        coerce_custom_field_value,
        shopware_custom_field_name,
    )
    for row in _get_ecommerce_properties_for_custom_fields(item):
        pn = (getattr(row, "property_name", None) or "").strip()
        pv = (getattr(row, "property_value", None) or "").strip()
        if not pn or not pv:
            continue
        key = shopware_custom_field_name(pn)
        # Respect the property's declared data type: a ``number`` property
        # (e.g. a per-item shipping cost) must reach the backend as a numeric
        # value so a float customField / Rule Builder can consume it — otherwise
        # it lands as a string and numeric conditions break.
        # Last-write-wins if an operator-configured mapping already
        # set this key — generally these don't collide because
        # Source-1 keys are channel-specific (idealo_feed) while
        # Source-2 keys carry the ``erpnext_`` prefix.
        if (getattr(row, "field_data_type", None) or "") == "number":
            out[key] = _coerce_dynamic_value(pv, "Float")
        else:
            out[key] = coerce_custom_field_value(pv)
    return out


def _get_ecommerce_properties_for_custom_fields(item) -> list:
    """Return Item Ecommerce Property rows that route to Shopware
    customFields (``property_type == "Custom Field"`` and
    ``sync_to_shopware``).

    Reads from the item's already-loaded child table when present —
    the apply-path's full ``frappe.get_doc`` AND the differ-path's
    ``ItemSnapshot`` (BulkContext pre-loads the child rows) both carry
    it. ``None`` (attribute absent entirely) is the only state that
    falls back to a per-item SQL — ad-hoc callers passing a bare
    object. An empty list means "genuinely no rows" and must NOT
    trigger the SQL, otherwise every property-less item pays a
    pointless query per canonical build.
    """
    import frappe
    rows = getattr(item, "ecommerce_properties", None)
    if rows is not None:
        return [
            r for r in rows
            if (getattr(r, "property_type", "") or "") == "Custom Field"
            and int(getattr(r, "sync_to_shopware", 0) or 0)
        ]
    item_code = getattr(item, "item_code", None) or getattr(item, "name", None)
    if not item_code:
        return []
    try:
        return frappe.get_all(
            "Item Ecommerce Property",
            filters={
                "parent": item_code,
                "parenttype": "Item",
                "property_type": "Custom Field",
                "sync_to_shopware": 1,
            },
            fields=["property_name", "property_value", "field_data_type"],
        )
    except Exception:  # noqa: BLE001
        return []


def _canonical_visibilities(item, sync) -> list[dict[str, Any]]:
    """Return the per-item Sales-Channel visibility list.

    Two-tier resolution:

    1. **Resolver primary** — delegate to
       :func:`catalog_mirror.resolver.channels_for_item`, which
       combines per-item ``Ecommerce Channel Override`` (hard
       veto/include), ``Catalog Mirror`` placements and
       ``Smart Collection`` Channel Targets. When the resolver
       returns at least one channel, that wins.

    2. **Sync-aware fallback** — when the resolver returns empty
       AND the operator picked a ``default_sales_channel`` on the
       Sync doc, use the Sync's own configuration:

       * Item is a member of any ``linked_smart_collections`` row
         → broadcast to every ``target_sales_channels`` row (the
         Sync's "primary" channels).
       * Otherwise → broadcast to ``default_sales_channel`` only.

       This is the "alle Items in Medusa, nur Smart-Collection-
       Member auf SSS, rest auf Default" workflow without needing
       the operator to wire ``Ecommerce Smart Collection Target``
       rows per SC. The Sync doc's existing
       ``linked_smart_collections`` + ``target_sales_channels`` +
       new ``default_sales_channel`` field are the single source
       of truth.

    Sorted on ``channel_id`` so the hash is stable. Visibility
    levels follow the Shopware enum (10 link / 20 search / 30
    all); fallback always emits 30. The resolver's primacy means
    operators that DO wire Catalog Mirror or per-item overrides
    keep getting those — the fallback only kicks in for items the
    resolver has no opinion on."""
    backend = (getattr(sync, "backend", "") or "").strip() or "Shopware"
    item_code = getattr(item, "item_code", None) or getattr(item, "name", None)
    if not item_code:
        return []

    out: list[dict[str, Any]] = []
    try:
        from ecommerce_integrations.catalog_mirror.resolver import (
            channels_for_item,
        )
        entries = channels_for_item(item_code, backend) or []
    except Exception:  # noqa: BLE001
        entries = []
    strict = _flag(sync, "visibility_overrides_only", default=False)
    for e in entries:
        sc_id = _norm_str(getattr(e, "sales_channel", "") or "")
        if not sc_id:
            continue
        # Strict mode: the resolver's own default-channel fallback is
        # not a placement either — only explicit layers count.
        if strict and _norm_str(getattr(e, "source", "") or "").startswith("default"):
            continue
        out.append({
            "channel_id": sc_id,
            "visibility": int(getattr(e, "visibility", 0) or 0),
        })

    if not out and not strict:
        # Sync-aware fallback: linked-SC member → target_sales_channels,
        # else → default_sales_channel. Only kicks in when the resolver
        # produced no entries for this item.
        member_codes = _get_linked_sc_member_codes(sync)
        default_sc = (getattr(sync, "default_sales_channel", None) or "").strip()
        if item_code in member_codes:
            for row in (getattr(sync, "target_sales_channels", None) or []):
                sc_id = (getattr(row, "sales_channel_id", "") or "").strip()
                if sc_id:
                    out.append({"channel_id": sc_id, "visibility": 30})
        elif default_sc:
            out.append({"channel_id": default_sc, "visibility": 30})

    out.sort(key=lambda d: d["channel_id"])
    return out


def _get_linked_sc_member_codes(sync) -> frozenset[str]:
    """Item-codes that belong to any of the Sync's
    ``linked_smart_collections``. Cached on ``frappe.local`` keyed
    by sync name so the per-item canonical build inside one run
    reads from memory (the resolve cost is ~one SC walk per linked
    row, 5-50ms each, only paid once per Sync run)."""
    import frappe
    cache_key = f"_psync_linked_sc_members::{getattr(sync, 'name', '')}"
    cached = getattr(frappe.local, cache_key, None)
    if cached is not None:
        return cached
    rows = getattr(sync, "linked_smart_collections", None) or []
    legacy = getattr(sync, "linked_smart_collection", None)
    sc_names: set[str] = {
        (getattr(r, "smart_collection", "") or "").strip()
        for r in rows
    }
    if legacy:
        sc_names.add(legacy.strip())
    sc_names.discard("")
    if not sc_names:
        result = frozenset()
        setattr(frappe.local, cache_key, result)
        return result
    members: set[str] = set()
    try:
        from ecommerce_integrations.smart_collections.engine.resolver import (
            resolve,
        )
        for sc_name in sc_names:
            try:
                sc = frappe.get_cached_doc("Ecommerce Smart Collection", sc_name)
                members |= set(resolve(sc, persist_stats=False) or [])
            except Exception:  # noqa: BLE001
                continue
    except Exception:  # noqa: BLE001
        pass
    result = frozenset(members)
    setattr(frappe.local, cache_key, result)
    return result


def _canonical_basic(item, sync) -> dict[str, Any]:
    defaults = _get_shopware_product_defaults()
    out = {
        "name": _norm_str(_render_name(item, sync)),
        "sku": _norm_str(item.item_code),
        "description": (lambda d: None if d is None else _norm_str(d))(_render_description(item, sync)),
        "ean": _norm_str(
            getattr(item, "ean", "") or _from_barcodes(item),
        ),
        "is_active": not bool(getattr(item, "disabled", 0)),
        "uom": _norm_str(getattr(item, "stock_uom", "")),
        # Free-form delivery promise string (e.g. "10-15 Tage").
        # Backend adapters resolve this to their native entity (Shopware's
        # ``delivery_time`` uuid) when pushing — hashing the source string
        # is enough to detect drift without coupling canonical to any
        # backend's id space. Resolution order: the Item's own field
        # always wins when set; else WeClapp sync's
        # ``wc_average_delivery_time`` (a plain day count) when that app
        # is installed and populated; else Shopware Setting's
        # ``default_delivery_time``.
        "delivery_time": (
            _norm_str(getattr(item, "delivery_time", ""))
            or _norm_str(_wc_average_delivery_time_str(item))
            or _norm_str(defaults.get("delivery_time", ""))
        ),
        # AI-generated content that lives on Item custom fields.
        # The Shopware adapter projects each non-empty value onto its
        # corresponding ``customFields`` slot (the storefront block
        # for "benefits" / "short description" / SEO meta reads
        # those). Hashing them here means a Gemini re-run that
        # rewrites benefits/short propagates as a delta — without
        # this, only the long description (which feeds
        # ``basic.description``) would trigger drift.
        "ai_short_description": _norm_str(getattr(item, "ai_short_description", "")),
        "ai_benefits": _norm_str(getattr(item, "ai_benefits", "")),
        "ai_seo_description": _norm_str(getattr(item, "ai_seo_description", "")),
        # YouTube URL was hardcoded here pre-2026-05-30, then migrated
        # to flow through ``Item Ecommerce Property`` (property_type
        # "Custom Field", property_name "YouTube Video URL") so it
        # routes via ``_canonical_dynamic_custom_fields`` like every
        # other operator-configurable customField. The shopware key
        # ``erpnext_youtube_video_url`` is preserved via
        # :func:`shopware_custom_field_name`.
    }
    # Minimum order quantity → Shopware ``minPurchase``/``purchaseSteps``
    # (carton-based ordering). Sparse: ERPNext defaults the field to 0
    # and a MOQ of 1 is no constraint, so neither is hashed — see the
    # v5 note on PAYLOAD_VERSION.
    try:
        moq = float(getattr(item, "min_order_qty", 0) or 0)
    except (TypeError, ValueError):
        moq = 0.0
    if moq > 1:
        out["min_order_qty"] = _normalize_float(moq)

    # Days until back-in-stock (Shopware's ``restockTime``, shown as
    # "Nachbestellung in X Tagen"). Sparse — 0 means "no restock time
    # set", so hashing every item's implicit 0 would be noise. Falls
    # back to Shopware Setting's ``default_restock_time`` when the
    # Item's own field is empty/0.
    try:
        restock_time = int(getattr(item, "restock_time", 0) or 0)
    except (TypeError, ValueError):
        restock_time = 0
    if not restock_time:
        restock_time = int(defaults.get("restock_time", 0) or 0)
    if restock_time > 0:
        out["restock_time"] = restock_time

    # Weight (native ERPNext field, kg) and physical dimensions (WeClapp-
    # origin custom fields — not declared by this plugin, read
    # defensively). Shopware expects L/W/H in millimetres; ERPNext's
    # legacy WeClapp fields store centimetres, hence the *10. Sparse:
    # items without a weight/without the WeClapp fields keep a stable
    # hash rather than hashing an implicit 0.
    try:
        weight = float(getattr(item, "weight_per_unit", 0) or 0)
    except (TypeError, ValueError):
        weight = 0.0
    if weight > 0:
        out["weight"] = _normalize_float(weight)
    for canonical_key, fieldname in (
        ("height", "item_height"),
        ("width", "item_width"),
        ("length", "item_length"),
    ):
        if hasattr(item, fieldname):
            try:
                dim_cm = float(getattr(item, fieldname, 0) or 0)
            except (TypeError, ValueError):
                dim_cm = 0.0
            if dim_cm > 0:
                out[canonical_key] = _normalize_float(dim_cm * 10)

    # Closeout / Abverkauf — WeClapp-origin custom field, read
    # defensively. Only hashed when truthy so items without the field
    # (or with it unset) don't drift on every run.
    if bool(getattr(item, "abverkauf", False)):
        out["is_closeout"] = True

    # Grundpreis / PAngV (price-per-unit display, e.g. "x € / m²") —
    # three WeClapp-origin custom fields, read defensively. Only a
    # minority of items are legally required to show a Grundpreis, so
    # gate strictly on ``grundpreis_masseinheit`` being set: that's the
    # operator's explicit "this item needs one" signal. The two
    # quantities default to 1 (Shopware's own default) when unset so a
    # unit-only item still gets a sane 1:1 Grundpreis instead of a
    # payload with a zero reference/purchase quantity.
    grundpreis_unit = _norm_str(getattr(item, "grundpreis_masseinheit", ""))
    if grundpreis_unit:
        out["grundpreis_unit"] = grundpreis_unit
        try:
            reference_qty = float(getattr(item, "grundeinheit", 0) or 0)
        except (TypeError, ValueError):
            reference_qty = 0.0
        try:
            purchase_qty = float(getattr(item, "verkaufseinheit", 0) or 0)
        except (TypeError, ValueError):
            purchase_qty = 0.0
        out["grundpreis_reference_qty"] = _normalize_float(reference_qty or 1.0)
        out["grundpreis_purchase_qty"] = _normalize_float(purchase_qty or 1.0)
    return out


def _render_name(item, sync) -> str:
    """Render the sync's name_template. If empty or no template tag,
    falls back to ``item.item_name``."""
    template = (getattr(sync, "name_template", None) or "").strip()
    if not template:
        return item.item_name or item.item_code
    if "{{" not in template and "{%" not in template:
        return template
    try:
        import frappe
        return frappe.render_template(template, {"item": _template_item(item)})
    except Exception:
        return item.item_name or item.item_code


def _render_description(item, sync) -> str | None:
    """Resolve the outbound product description from the Sync's source.

    Three modes:

    - ``custom_template`` — render the Sync's ``description_template``
      against the Item via Frappe's sandboxed Jinja.
    - ``ai_generated`` — read ``item.ai_long_description`` (set by the
      AI Description module's ``update_item_with_description``).
      Falls back to ``item.description`` when the AI has not yet
      processed the Item, so the Sync still produces *something*
      rather than blanking the backend's existing copy.
    - default / ``item_description`` — return ``item.description``.

    No I/O in this function: the AI module persists its output onto
    the Item ahead of time (either by user action or by the Sync's
    pre-pass). Reading is a cheap attribute lookup.
    """
    source = (getattr(sync, "description_source", None) or "item_description").strip()
    if source == "custom_template":
        template = (getattr(sync, "description_template", None) or "").strip()
        if not template:
            return ""
        if "{{" not in template and "{%" not in template:
            return template
        try:
            import frappe
            return frappe.render_template(template, {"item": _template_item(item)})
        except Exception:  # noqa: BLE001 — keep the live text, don't blank it
            return None
    if source == "ai_generated":
        ai_long = (getattr(item, "ai_long_description", "") or "").strip()
        if ai_long:
            return ai_long
        # AI not available — consult the operator-configured fallback.
        # Default is ``item_description`` for backwards compatibility
        # with the older single-chain behaviour.
        fallback = (getattr(sync, "description_fallback", "") or "item_description").strip()
        if fallback == "empty":
            return ""
        if fallback == "ai_short_description":
            return (getattr(item, "ai_short_description", "") or "").strip()
        if fallback == "custom_template":
            tpl = (getattr(sync, "description_fallback_template", "") or "").strip()
            if not tpl:
                return ""
            if "{{" not in tpl and "{%" not in tpl:
                return tpl
            try:
                import frappe
                return frappe.render_template(
                    tpl, {"item": _template_item(item), "sync": sync},
                ) or ""
            except Exception:  # noqa: BLE001 — keep the live text
                return None
        # ``item_description`` (default) — same legacy chain.
        return getattr(item, "description", "") or ""
    return getattr(item, "description", "") or ""


def _variant_family() -> dict:
    """Templates, their variants, variant attributes and the Item files of
    that family — loaded once per job instead of per Item."""
    import frappe

    fam = getattr(frappe.local, "_psync_variant_family", None)
    if fam is not None:
        return fam
    variants: dict[str, list[str]] = {}
    for r in frappe.get_all(
        "Item", filters={"variant_of": ["!=", ""], "disabled": 0}, fields=["name", "variant_of"],
    ):
        variants.setdefault(r.variant_of, []).append(r.name)
    attrs: dict[str, list[tuple[str, str]]] = {}
    for r in frappe.db.sql(
        """SELECT a.parent, a.attribute, a.attribute_value
           FROM `tabItem Variant Attribute` a JOIN `tabItem` i ON i.name = a.parent
           WHERE a.parenttype = 'Item' AND IFNULL(i.variant_of, '') != '' AND i.disabled = 0""",
        as_dict=True,
    ):
        if r.attribute and r.attribute_value:
            attrs.setdefault(r.parent, []).append((_norm_str(r.attribute), _norm_str(r.attribute_value)))
    files: dict[str, set[str]] = {}
    for r in frappe.db.sql(
        """SELECT f.file_url, f.attached_to_name FROM `tabFile` f
           JOIN `tabItem` i ON i.name = f.attached_to_name
           WHERE f.attached_to_doctype = 'Item'
             AND (IFNULL(i.variant_of, '') != '' OR i.has_variants = 1)""",
        as_dict=True,
    ):
        files.setdefault(r.file_url, set()).add(r.attached_to_name)
    images = dict(frappe.get_all(
        "Item", filters={"has_variants": 1}, fields=["name", "image"], as_list=True,
    ))
    item_images = dict(frappe.get_all(
        "Item", filters={"variant_of": ["!=", ""], "disabled": 0}, fields=["name", "image"], as_list=True,
    ))
    # Per template: URLs used by at least two family members, in one fixed
    # order, so every member names a shared picture the same way.
    shared: dict[str, list[str]] = {}
    for tpl, members in variants.items():
        family = set(members) | {tpl}
        users: dict[str, set[str]] = {}
        for url, owners in files.items():
            if owners & family:
                users.setdefault(url, set()).update(owners & family)
        for code in family:
            img = images.get(code) if code == tpl else item_images.get(code)
            if img:
                users.setdefault(img, set()).add(code)
        shared[tpl] = sorted(u for u, owners in users.items() if len(owners) > 1)
    fam = {"variants": variants, "attrs": attrs, "files": files, "images": images, "shared": shared}
    frappe.local._psync_variant_family = fam
    return fam


def _template_synced(template: str, sync) -> bool:
    """Whether the template already has a backend id (then variants carry
    ``parentId``). Hashed on the variant so it is re-pushed exactly once
    when the template lands — and never while it doesn't."""
    import frappe
    from ecommerce_integrations.product_sync.constants import BACKEND_TO_INTEGRATION_KEY

    key = BACKEND_TO_INTEGRATION_KEY.get((getattr(sync, "backend", "") or "").strip())
    if not key:
        return False
    memo = getattr(frappe.local, "_psync_synced_templates", None)
    if memo is None:
        memo = frappe.local._psync_synced_templates = {}
    synced = memo.get(key)
    if synced is None:
        synced = memo[key] = set(frappe.db.sql_list(
            """SELECT e.erpnext_item_code FROM `tabEcommerce Item` e
               JOIN `tabItem` i ON i.name = e.erpnext_item_code AND i.has_variants = 1
               WHERE e.integration = %s AND IFNULL(e.integration_item_code, '') != ''""",
            key,
        ))
    return template in synced


def mark_template_synced(item_code: str, integration_key: str) -> None:
    """Called by the apply for every pushed item, so variants later in the
    same run see a template created earlier (non-templates are harmless)."""
    import frappe

    memo = getattr(frappe.local, "_psync_synced_templates", None)
    if memo is not None and integration_key in memo:
        memo[integration_key].add(item_code)


def _canonical_pricing(item, sync, ctx=None) -> dict[str, Any]:
    """Resolve price per channel based on the sync's strategy.

    Uses ``ctx.price_for`` when available (O(1) dict lookup over the
    pre-loaded ``tabItem Price`` snapshot); falls back to per-call SQL
    when no context was passed (single-item callers in test code).
    """
    import frappe

    strategy = getattr(sync, "price_strategy", "channel_price_list") or "channel_price_list"
    standard_rate = _normalize_float(getattr(item, "standard_rate", 0) or 0)
    currency = getattr(item, "currency", "") or frappe.db.get_default("currency") or "EUR"

    def _own_price(code: str, price_list: str) -> float | None:
        if ctx is not None:
            return ctx.price_for(code, price_list)
        return _lookup_item_price(code, price_list, currency)

    def _price(price_list: str) -> float | None:
        if not price_list:
            return None
        price = _own_price(item.item_code, price_list)
        if price is None and getattr(item, "has_variants", 0):
            # ERPNext forbids Item Prices on templates, Shopware needs one
            # on the parent: use the lowest variant price.
            prices = [
                p for p in (
                    # Apply contexts hold one batch only: ask the DB for
                    # variants the context doesn't know.
                    _own_price(v, price_list) if ctx is None or ctx.item(v)
                    else _lookup_item_price(v, price_list, currency)
                    for v in _variant_family()["variants"].get(item.item_code, [])
                ) if p
            ]
            price = min(prices) if prices else None
        return price

    base_list = None
    if strategy == "item_standard_rate":
        base = standard_rate
        channel_prices = []
    elif strategy == "custom_markup":
        pct = float(getattr(sync, "markup_percent", 0) or 0)
        base = _normalize_float(standard_rate * (1.0 + pct / 100.0))
        channel_prices = []
    else:  # channel_price_list
        global_list = getattr(sync, "price_list_override", None)
        base_list = global_list
        base = _price(base_list) if base_list else standard_rate
        channel_prices = []
        for row in (getattr(sync, "target_sales_channels", []) or []):
            sc_id = _norm_str(row.sales_channel_id)
            pl = getattr(row, "override_price_list", None) or base_list
            if not sc_id or not pl:
                continue
            channel_prices.append({
                "channel_id": sc_id,
                "price": _normalize_float(_price(pl) or 0),
            })
        channel_prices.sort(key=lambda d: d["channel_id"])

    # Tax rate resolution mirrors ``_canonical_taxes`` so the pricing
    # gross/net derivation lines up exactly with what we hash under
    # ``taxes``. 19 % fallback matches ``payload.py``.
    if base is not None and float(base) <= 0:
        base = None  # never push 0 — the apply leaves the live price alone
    tax_rate_pct = resolve_tax_rate(item, sync)

    # Normalise to gross so canonical + live hash on the same basis.
    # Tax-mode is per-Price-List in real installs (one B2B net list +
    # one B2C gross list is common). Resolution order:
    #
    # 1. ``Price List.custom_price_includes_tax`` — the custom field
    #    installed by ``add_price_list_tax_flag``. Wins per Item Price.
    # 2. ``Shopware Setting.default_price_list_includes_tax`` — global
    #    fallback. Used when ``price_strategy=item_standard_rate``
    #    (no Price List is involved) or when the per-list flag is unset.
    erp_is_gross = False
    resolved_list = None
    if strategy == "channel_price_list":
        # Pick the same list the base price came from (matches the
        # ``_price()`` lookup above).
        resolved_list = (
            getattr(sync, "price_list_override", None) or ""
        )
    if resolved_list:
        try:
            pl_flag = frappe.db.get_value(
                "Price List", resolved_list, "custom_price_includes_tax",
            )
            if pl_flag is not None:
                erp_is_gross = bool(int(pl_flag or 0))
                resolved_list = "_resolved"  # mark as found
        except Exception:  # noqa: BLE001
            resolved_list = None
    if resolved_list != "_resolved":
        # Either no PL involved or per-PL flag absent — global default.
        try:
            setting = frappe.get_single("Shopware Setting")
            erp_is_gross = bool(int(
                getattr(setting, "default_price_list_includes_tax", 0) or 0,
            ))
        except Exception:  # noqa: BLE001
            pass

    base_net_raw = _normalize_float(base or 0)
    if erp_is_gross:
        gross_price = base_net_raw
        # Reverse-derive net from gross so backends that prefer net
        # (Medusa: its pricing module computes gross via tax_rate
        # configured per region) still get a consistent value.
        net_price = round(base_net_raw / (1.0 + tax_rate_pct / 100.0), 2)
    else:
        # Round to currency precision (2 decimals) instead of the
        # 4-decimal canonical default. Shopware's gross prices round
        # the same way; a 4-decimal canonical would chase sub-cent
        # rounding errors (25.50 × 1.19 = 30.345, ERP-B2C list and
        # Shopware both store 30.34) and flag every Item as drift.
        gross_price = round(base_net_raw * (1.0 + tax_rate_pct / 100.0), 2)
        net_price = round(base_net_raw, 2)

    out: dict[str, Any] = {
        "currency": _norm_str(currency),
        # Gross is what Shopware stores (the storefront-facing price
        # incl. tax). Net is what Medusa's pricing module wants
        # (Medusa applies tax at display time via the configured
        # region tax_rate, which gives consistent tax-on-sum
        # rounding for multi-line orders).
        # No price in the list → None, so the apply leaves the live
        # price alone instead of pushing 0.
        "base_price": gross_price if base is not None else None,
        "base_net": net_price if base is not None else None,
        "channel_prices": channel_prices,
        "tax_rate_pct": _normalize_float(tax_rate_pct),
    }
    # Sparse: only items with tiers / group prices carry the key, so the
    # hash of every other item stays unchanged.
    advanced = _canonical_advanced_prices(item, sync, base_list, tax_rate_pct)
    if advanced:
        out["advanced"] = advanced

    # UVP / Streichpreis (MSRP strike-through). Lookup is conditional
    # — only emitted into the canonical when UVP > sale price (gross,
    # like-for-like). That keeps the hash stable for the ~99 % of
    # items without an MSRP set, so adding this section only flips
    # the hash on items that actually need a strike-through push.
    list_price_list = _resolve_list_price_list_name()
    if list_price_list:
        uvp_raw = _price(list_price_list)
        if uvp_raw and uvp_raw > 0:
            uvp_gross = _normalize_list_price_gross(
                uvp_raw, tax_rate_pct,
            )
            if uvp_gross > gross_price:
                out["list_price"] = round(uvp_gross, 2)
    return out


def _resolve_list_price_list_name() -> str:
    """Read the UVP/Streichpreis price list name from Shopware Setting.

    Cached on ``frappe.local`` for the lifetime of a request/job so
    every per-item canonical build inside one Sync run reads from
    memory. Silent fallback to empty string when the doctype isn't
    installed (Medusa-only sites)."""
    import frappe
    cache_key = "_psync_list_price_list"
    cached = getattr(frappe.local, cache_key, None)
    if cached is not None:
        return cached
    try:
        name = (frappe.db.get_single_value(
            "Shopware Setting", "list_price_price_list",
        ) or "").strip()
    except Exception:  # noqa: BLE001
        name = ""
    setattr(frappe.local, cache_key, name)
    return name


def _normalize_list_price_gross(raw_price: float, tax_rate_pct: float) -> float:
    """Convert the raw UVP price-list rate to gross, honouring the
    ``Shopware Setting.list_price_includes_tax`` flag."""
    import frappe
    cache_key = "_psync_list_price_is_gross"
    cached = getattr(frappe.local, cache_key, None)
    if cached is None:
        try:
            cached = bool(int(
                frappe.db.get_single_value(
                    "Shopware Setting", "list_price_includes_tax",
                ) or 0,
            ))
        except Exception:  # noqa: BLE001
            cached = False
        setattr(frappe.local, cache_key, cached)
    if cached:
        return _normalize_float(raw_price)
    return round(raw_price * (1.0 + tax_rate_pct / 100.0), 2)


def _lookup_item_price(item_code: str, price_list: str, currency: str) -> float | None:
    """Fallback per-item SQL lookup used when no :class:`BulkContext`
    is provided. The column on tabItem Price is ``price_list_rate`` —
    there is no bare ``rate`` column.
    """
    import frappe

    rows = frappe.db.sql(
        """SELECT price_list_rate FROM `tabItem Price`
           WHERE item_code = %s AND price_list = %s AND selling = 1
             AND IFNULL(customer, '') = ''
             AND IFNULL(valid_from, '2000-01-01') <= %s
             AND IFNULL(valid_upto, '2999-12-31') >= %s
           ORDER BY IFNULL(valid_from, '2000-01-01') DESC, modified DESC LIMIT 1""",
        (item_code, price_list, _today(), _today()),
    )
    if rows:
        return float(rows[0][0] or 0)
    return None


def _template_item(item) -> dict:
    """Item fields for name/description templates.

    Bulk snapshots (preview) only carry a handful of standard fields, so a
    template using a custom field rendered empty there but filled at apply
    time — the hash never settled. Snapshots are therefore expanded with
    the full Item; real Item docs are used as they are."""
    data = item.as_dict()
    if hasattr(item, "dynamic_field_values"):
        import frappe
        try:
            full = frappe.get_cached_doc("Item", data.get("item_code") or data.get("name")).as_dict()
            data = {**full, **data}
        except Exception:  # noqa: BLE001 — fall back to the snapshot fields
            pass
    return data


def _today() -> str:
    """Site-local date (not the DB server's UTC ``CURDATE()``)."""
    import frappe.utils
    return frappe.utils.today()


def _advanced_price_rows(sync, base_list) -> list[tuple[str, str]]:
    """(rule_id, price_list) pairs the Sync pushes as advanced prices."""
    rows = []
    tier_rule = _norm_str(getattr(sync, "tier_rule_id", ""))
    if tier_rule and base_list:
        rows.append((tier_rule, base_list))
    for r in getattr(sync, "advanced_prices", None) or []:
        rule, pl = _norm_str(getattr(r, "rule_id", "")), getattr(r, "price_list", "")
        if rule and pl:
            rows.append((rule, pl))
    return rows


def managed_property_groups(sync) -> set[str]:
    """Casefolded property group names the Sync may clean up in the backend:
    every group used on any Item (flagged for Shopware), the property
    catalog, and the Sync's ``managed_property_groups`` (one per line) for
    groups that should be cleared although no Item carries them any more.
    Live groups outside this set (maintained in the shop only) are kept."""
    def load():
        import frappe
        names = set(frappe.db.sql_list(
            """SELECT DISTINCT property_name FROM `tabItem Ecommerce Property`
               WHERE parenttype = 'Item' AND sync_to_shopware = 1"""
        ))
        try:
            names |= set(frappe.db.sql_list(
                "SELECT name FROM `tabEcommerce Property Group` WHERE sync_to_shopware = 1"
            ))
        except Exception:  # noqa: BLE001 — catalog doctype not installed
            pass
        return {n.strip().casefold() for n in names if n}
    extra = {
        line.strip().casefold()
        for line in (getattr(sync, "managed_property_groups", "") or "").splitlines()
        if line.strip()
    }
    return _run_memo("psync_managed_prop_groups", load) | extra


def managed_rule_ids(sync) -> set[str]:
    """Backend rules whose live advanced prices the apply may replace."""
    strategy = getattr(sync, "price_strategy", "channel_price_list") or "channel_price_list"
    base_list = getattr(sync, "price_list_override", None) if strategy == "channel_price_list" else None
    return {rule for rule, _ in _advanced_price_rows(sync, base_list)}


def _today_list_prices(price_lists: tuple) -> dict:
    """{(item_code, price_list): rate} valid today, not customer-specific."""
    def load():
        import frappe
        rows = frappe.db.sql(
            """SELECT item_code, price_list, price_list_rate FROM `tabItem Price`
               WHERE price_list IN %(lists)s AND selling = 1
                 AND IFNULL(customer, '') = ''
                 AND IFNULL(valid_from, '2000-01-01') <= %(today)s
                 AND IFNULL(valid_upto, '2999-12-31') >= %(today)s
               ORDER BY IFNULL(valid_from, '2000-01-01'), modified""",
            {"lists": price_lists, "today": _today()}, as_dict=True,
        )
        return {(r.item_code, r.price_list): float(r.price_list_rate or 0) for r in rows}
    return _run_memo(("psync_adv_prices",) + price_lists, load)


def _today_tier_rules() -> dict:
    """{(item_code, price_list): [(min_qty, rate), …]} from selling Pricing
    Rules (Item Code, Rate, For Price List, Min Qty > 1) valid today."""
    def load():
        import frappe
        rows = frappe.db.sql(
            """SELECT pic.item_code, pr.for_price_list, pr.min_qty, pr.rate
               FROM `tabPricing Rule` pr
               JOIN `tabPricing Rule Item Code` pic ON pic.parent = pr.name
               WHERE pr.selling = 1 AND pr.disable = 0 AND pr.apply_on = 'Item Code'
                 AND pr.price_or_product_discount = 'Price' AND pr.rate_or_discount = 'Rate'
                 AND pr.min_qty > 1 AND pr.rate > 0 AND IFNULL(pr.for_price_list, '') != ''
                 AND IFNULL(pr.applicable_for, '') = ''
                 AND IFNULL(pr.coupon_code_based, 0) = 0
                 AND IFNULL(pr.`condition`, '') = ''
                 AND IFNULL(pr.valid_from, '2000-01-01') <= %(today)s
                 AND IFNULL(pr.valid_upto, '2999-12-31') >= %(today)s
               ORDER BY CAST(pr.priority AS UNSIGNED), pr.valid_from, pr.name""",
            {"today": _today()}, as_dict=True,
        )
        # One rule per (item, list, quantity): the last row wins = highest
        # priority, then latest valid_from — mirrors ERPNext's own choice.
        best: dict = {}
        for r in rows:
            best[(r.item_code, r.for_price_list, int(r.min_qty))] = float(r.rate or 0)
        out: dict = {}
        for (code, pl, qty), rate in sorted(best.items()):
            out.setdefault((code, pl), []).append((float(qty), rate))
        return out
    return _run_memo("psync_adv_tiers", load)


def _list_is_gross(price_list: str) -> bool:
    def load():
        import frappe
        flag = None
        try:
            flag = frappe.db.get_value("Price List", price_list, "custom_price_includes_tax")
        except Exception:  # noqa: BLE001 — custom field not installed
            pass
        if flag is None:
            try:
                flag = frappe.get_single("Shopware Setting").default_price_list_includes_tax
            except Exception:  # noqa: BLE001
                flag = 0
        return bool(int(flag or 0))
    return _run_memo(("psync_pl_gross", price_list), load)


def _canonical_advanced_prices(item, sync, base_list, tax_rate_pct) -> list[dict[str, Any]]:
    """Quantity tiers of the base list plus group price lists, one row per
    (rule, quantity start). A group list may start above quantity 1 (tier
    only); the base list under the tier rule only when it has tiers."""
    rows = _advanced_price_rows(sync, base_list)
    if not rows:
        return []
    lists = {pl for _, pl in rows} | ({base_list} if base_list else set())
    prices = _today_list_prices(tuple(sorted(lists)))
    tiers = _today_tier_rules()
    factor = 1.0 + float(tax_rate_pct or 0) / 100.0
    out: list[dict[str, Any]] = []
    for rule, pl in rows:
        base = prices.get((item.item_code, pl))
        steps = tiers.get((item.item_code, pl), [])
        if pl == base_list and not steps:
            continue  # the plain base price needs no advanced row
        gross_list = _list_is_gross(pl)
        steps = ([(1.0, base)] if base else []) + sorted(steps)
        if steps and steps[0][0] > 1:
            # A rule's first row applies from quantity 1 in the backend, so
            # below the first tier the customer pays the normal price.
            normal = prices.get((item.item_code, base_list)) if base_list else None
            if not normal:
                continue
            gross_list = _list_is_gross(base_list)
            steps = [(1.0, normal)] + [
                (q, r if gross_list == _list_is_gross(pl) else (r * factor if gross_list else r / factor))
                for q, r in steps
            ]
        for qty, rate in steps:
            # Keep the list's own side exact; Shopware stores the other one
            # with four decimals (net 121.64 → gross 144.7516).
            gross = rate if gross_list else round(rate * factor, 4)
            net = round(rate / factor, 4) if gross_list else rate
            out.append({
                "rule": rule,
                "qty": int(qty),
                "gross": _normalize_float(gross),
                "net": _normalize_float(net),
            })
    out.sort(key=lambda d: (d["rule"], d["qty"]))
    return out


def _run_memo(key: str, loader):
    """Once-per-job value cached on ``frappe.local``."""
    import frappe
    memo = getattr(frappe.local, "_product_sync_memo", None)
    if memo is None:
        memo = {}
        frappe.local._product_sync_memo = memo
    if key not in memo:
        memo[key] = loader()
    return memo[key]


def _inventory_enabled_for(item, sync) -> bool:
    """``inventory_item_flag`` names an Item check field; when set, stock is
    only part of the canonical for items with that field ticked. Read from
    the DB (bulk snapshots don't carry custom fields)."""
    field = (getattr(sync, "inventory_item_flag", None) or "").strip()
    if not field:
        return True
    import frappe

    def load():
        if not frappe.get_meta("Item").has_field(field):
            return frozenset()
        return frozenset(frappe.get_all("Item", filters={field: 1}, pluck="name", limit=0))

    return (getattr(item, "item_code", None) or getattr(item, "name", None)) in _run_memo(
        f"inventory_flag:{field}", load
    )


def _warehouse_stock(warehouse: str) -> dict[str, tuple[float, float]]:
    """(actual, reserved) per item in ``warehouse`` and all warehouses below it."""
    import frappe

    def load():
        rows = frappe.db.sql(
            """SELECT b.item_code, COALESCE(SUM(b.actual_qty), 0),
                      COALESCE(SUM(b.reserved_qty), 0)
               FROM `tabBin` b
               JOIN `tabWarehouse` w ON w.name = b.warehouse
               JOIN `tabWarehouse` p ON p.name = %s
               WHERE w.lft >= p.lft AND w.rgt <= p.rgt
               GROUP BY b.item_code""",
            (warehouse,),
        )
        return {code: (float(qty or 0), float(res or 0)) for code, qty, res in rows}

    return _run_memo(f"warehouse_stock:{warehouse}", load)


def _extra_stock(item_code: str, field: str) -> float:
    """Value of the Item number field ``field`` (stock available from
    outside, e.g. a drop-shipping supplier). Loaded once per job for all
    items with a positive value; bulk snapshots don't carry custom fields."""
    import frappe

    def load():
        df = frappe.get_meta("Item").get_field(field)
        if not df or df.fieldtype not in ("Int", "Float", "Currency"):
            return {}
        rows = frappe.get_all("Item", filters={field: [">", 0]}, fields=["name", field], limit=0)
        return {r["name"]: float(r[field] or 0) for r in rows}

    return _run_memo(f"extra_stock:{field}", load).get(item_code, 0.0)


def _canonical_inventory(item, sync, ctx=None) -> dict[str, Any]:
    """Stock across all warehouses (or only ``inventory_warehouse`` and its
    children when set). Optional: minus reserved qty of open Sales Orders
    (``inventory_subtract_reserved``), plus an outside stock from an Item
    field (``inventory_extra_field``). When only the outside stock is
    available, ``inventory_extra_delivery_time`` replaces the delivery time.
    Uses ``ctx`` for O(1) lookups over a bulk pre-load; per-item SQL otherwise."""
    code = item.item_code
    warehouse = (getattr(sync, "inventory_warehouse", None) or "").strip()
    if warehouse:
        actual, reserved = _warehouse_stock(warehouse).get(code, (0.0, 0.0))
    elif ctx is not None:
        actual, reserved = ctx.stock_for(code), ctx.reserved_for(code)
    else:
        import frappe

        row = frappe.db.sql(
            """SELECT COALESCE(SUM(actual_qty), 0), COALESCE(SUM(reserved_qty), 0)
               FROM `tabBin` WHERE item_code = %s""",
            (code,),
        )
        actual, reserved = (float(row[0][0]), float(row[0][1])) if row else (0.0, 0.0)
    qty = actual
    if getattr(sync, "inventory_subtract_reserved", 0):
        # More reserved than on hand (backorders) means nothing left to sell.
        qty = max(actual - reserved, 0.0)
    out: dict[str, Any] = {}
    field = (getattr(sync, "inventory_extra_field", None) or "").strip()
    extra = _extra_stock(code, field) if field else 0.0
    if extra > 0:
        delivery = (getattr(sync, "inventory_extra_delivery_time", None) or "").strip()
        if qty <= 0 and delivery:
            out["delivery_time"] = delivery
        qty += extra
    out["qty"] = _normalize_float(qty)
    return out


def _file_proxy_token(url: str) -> str:
    """Extract the File docname from a ``/file/<docname>/<filename>`` proxy URL.

    This is the external-storage proxy form a routed/CDN-backed File is served
    under; the first path segment is ``file`` and the second is the File's
    docname (a unique hash). Returns ``""`` for the standard ``/files/<name>``
    form, private files or absolute URLs — those dedup fine by string compare.
    """
    parts = (url or "").split("?", 1)[0].strip("/").split("/")
    if len(parts) >= 2 and parts[0] == "file" and parts[1]:
        return parts[1]
    return ""


def _canonical_images(item, sync, ctx=None) -> list[dict[str, Any]]:
    """Return sorted list of image references.

    ``ctx.images_for`` returns pre-loaded URLs from the bulk File
    snapshot. The Item's own ``image`` field (primary) is also
    included regardless of ctx — it lives directly on the item doc.
    """
    images: list[dict[str, Any]] = []
    primary = _norm_str(getattr(item, "image", ""))
    if primary:
        images.append({"url": primary, "primary": True})

    extra_urls: list[str] = []
    if ctx is not None:
        extra_urls = list(ctx.images_for(item.item_code))
    else:
        import frappe

        rows = frappe.get_all(
            "File",
            filters={
                "attached_to_doctype": "Item",
                "attached_to_name": item.item_code,
                "is_private": 0,
                "is_folder": 0,
            },
            fields=["file_url"],
            order_by="creation asc",
        )
        extra_urls = [(r.get("file_url") or "").strip() for r in rows]

    for url in extra_urls:
        u = _norm_str(url)
        if not u or u == primary:
            continue
        # Same-File-as-primary collapse: ``Item.image`` (the primary) is often
        # a CDN-/proxy-routed URL of one of the attached Files, so a plain URL
        # string compare misses it and the same image gets pushed twice (once
        # as the cover, once as a gallery entry). When an attachment is served
        # via the ``/file/<File-docname>/<name>`` proxy form, that docname is a
        # unique, unguessable hash; if it also appears inside the primary URL,
        # the two reference the same File — skip the duplicate gallery entry.
        tok = _file_proxy_token(u)
        if tok and primary and tok in primary:
            continue
        images.append({"url": u, "primary": False})

    # Deterministic order = display order: the primary (Item.image)
    # first, then attachments in File-creation order. The list is
    # hashed in-order, so re-ordering images in ERPNext flips the
    # ``images`` section hash and the delta path re-pushes the new
    # gallery sequence. (Pre-2026-06 this sorted by URL, which made
    # the storefront order random and re-orders undetectable.)
    seen: set[str] = set()
    deduped: list[dict[str, Any]] = []
    for img in images:
        if img["url"] in seen:
            continue
        seen.add(img["url"])
        deduped.append(img)
    deduped = _prefer_webp(deduped)
    _name_images(deduped, item, sync)
    return deduped


# Frappe's clash suffix is 6 random hex chars; requiring a letter keeps
# image numbers like "-100001" / "_123456" from being mistaken for it.
_FRAPPE_SUFFIX = re.compile(r"(?=[0-9]*[a-f])[0-9a-f]{6}$")


def _prefer_webp(images: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop a JPG/PNG when the same picture is attached as WebP too.

    Some sources keep every photo in two formats; pushing both doubles
    the gallery. The stem ignores the 6-hex suffix Frappe appends to
    clashing file names. The primary flag moves to the WebP twin."""
    def stem(url: str) -> tuple[str, str]:
        base, _, ext = url.rsplit("/", 1)[-1].rpartition(".")
        return _FRAPPE_SUFFIX.sub("", base).lower(), ext.lower()

    webp = {stem(i["url"])[0]: i for i in images if stem(i["url"])[1] == "webp"}

    # Fallback for all-digit clash suffixes ("…-1750049.webp" next to
    # "…-145826e.jpg"): strip any 6-hex tail, but only pair when exactly
    # one WebP and one other file share the result, so numbered photo
    # series never lose a picture.
    def loose(url: str) -> str:
        base = url.rsplit("/", 1)[-1].rpartition(".")[0]
        return re.sub(r"[0-9a-f]{6}$", "", base, flags=re.I).lower()

    by_loose: dict[str, list[dict]] = {}
    for i in images:
        by_loose.setdefault(loose(i["url"]), []).append(i)

    def tail(url: str) -> str:
        return url.rsplit("/", 1)[-1].rpartition(".")[0][-6:].lower()

    def loose_twin(img: dict) -> dict | None:
        group = by_loose.get(loose(img["url"])) or []
        webps = [g for g in group if stem(g["url"])[1] == "webp"]
        # At least one tail must hold a letter, i.e. be a real clash
        # suffix: "SK000037.jpg" / "SK000038.webp" stay two pictures.
        if (
            len(group) == 2 and len(webps) == 1 and webps[0] is not img
            and re.search(r"[a-f]", tail(img["url"]) + tail(webps[0]["url"]))
        ):
            return webps[0]
        return None

    out = []
    for img in images:
        key, ext = stem(img["url"])
        twin = webp.get(key) or (None if ext == "webp" else loose_twin(img))
        if ext == "webp" or twin is None:
            out.append(img)
        elif img.get("primary"):
            twin["primary"] = True
    out.sort(key=lambda i: not i.get("primary"))
    return out


def _name_images(images: list[dict[str, Any]], item, sync) -> None:
    """Attach SEO file name / alt text from the Sync's image templates.

    Keys are only added when a template is set, so syncs without
    templates keep their existing ``images`` hashes (no re-push).
    Setting a template flips the hash once and the apply renames the
    already pushed media in place.
    """
    file_tpl = (getattr(sync, "image_filename_template", "") or "").strip()
    alt_tpl = (getattr(sync, "image_alt_template", "") or "").strip()
    if not (file_tpl or alt_tpl):
        return
    import frappe

    data = _template_item(item)
    template = getattr(item, "variant_of", None) or (
        item.item_code if getattr(item, "has_variants", 0) else None
    )
    # Pictures shared within a template family are one media entity in the
    # backend: template and variants name them alike, after the template,
    # instead of after whichever member was pushed last.
    shared = _variant_family()["shared"].get(template, []) if template else []
    parent_data = None
    if any(img["url"] in shared for img in images):
        parent_data = data if template == item.item_code else _template_item(
            frappe.get_cached_doc("Item", template),
        )
    used: set[str] = set()
    for n, img in enumerate(images, 1):
        if img["url"] in shared:
            ctx = {"item": parent_data, "n": shared.index(img["url"]) + 1}
        else:
            ctx = {"item": data, "n": n}
        if file_tpl:
            try:
                name = _file_slug(frappe.render_template(file_tpl, ctx))
            except Exception:  # noqa: BLE001 — broken template never blocks the sync
                name = ""
            if name in used:
                name = f"{name}-{n}"
            if name:
                used.add(name)
                img["file"] = name
        if alt_tpl:
            try:
                alt = _norm_str(frappe.render_template(alt_tpl, ctx))
            except Exception:  # noqa: BLE001
                alt = ""
            if alt:
                img["alt"] = alt


def _file_slug(value: str) -> str:
    """ASCII file name: German umlauts transliterated, other accents dropped."""
    import unicodedata

    s = (value or "").strip()
    for a, b in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("Ä", "Ae"), ("Ö", "Oe"), ("Ü", "Ue"), ("ß", "ss")):
        s = s.replace(a, b)
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    words: list[str] = []
    for w in _slugify(s).split("-"):
        if w and w not in words:  # repeated words add length, not meaning
            words.append(w)
    out = ""
    for w in words:  # cut at a word boundary
        if out and len(out) + 1 + len(w) > _FILE_NAME_MAX:
            break
        out = f"{out}-{w}" if out else w
    return out[:_FILE_NAME_MAX]


_FILE_NAME_MAX = 80


def _load_property_catalog() -> dict[str, dict[str, Any]]:
    """Return the ``Ecommerce Property Group`` catalog as a dict.

    Shape::

        {
          property_name: {
            "display_order": int,
            "property_type": "Property" | "Text" | "Custom Field",
            "filterable": bool,
            "sync_to_shopware": bool,
            "sync_to_medusa": bool,
            "field_data_type": str,
            "options": {value_string: option_display_order, ...},
          },
          ...
        }

    Memoised on ``frappe.local`` for the lifetime of one job — a cron
    tick over 30 k items loads the 327-group catalog exactly once
    instead of once-per-item. The Group catalog is small (a few KB)
    and changes on operator action (rare), so a per-job snapshot is
    fine; the next job picks up edits.

    Missing-catalog fallback: when the doctype hasn't been migrated
    yet (e.g. a fresh checkout running tests before patches), returns
    an empty dict and callers fall back to ``property_priority`` on
    raw names. This keeps the unit tests independent of the catalog.
    """
    import frappe

    cache_key = "_psync_property_catalog"
    cached = getattr(frappe.local, cache_key, None)
    if cached is not None:
        return cached

    out: dict[str, dict[str, Any]] = {}
    try:
        groups = frappe.db.sql(
            """
            SELECT name AS property_name,
                   COALESCE(display_order, 800) AS display_order,
                   COALESCE(property_type, 'Property') AS property_type,
                   COALESCE(filterable, 0) AS filterable,
                   COALESCE(sync_to_shopware, 0) AS sync_to_shopware,
                   COALESCE(sync_to_medusa, 0) AS sync_to_medusa,
                   COALESCE(field_data_type, 'text') AS field_data_type
            FROM `tabEcommerce Property Group`
            """,
            as_dict=True,
        )
        for g in groups:
            out[g["property_name"]] = {
                "display_order": int(g["display_order"] or 800),
                "property_type": g["property_type"],
                "filterable": bool(int(g["filterable"] or 0)),
                "sync_to_shopware": bool(int(g["sync_to_shopware"] or 0)),
                "sync_to_medusa": bool(int(g["sync_to_medusa"] or 0)),
                "field_data_type": g["field_data_type"],
                "options": {},
            }
        opts = frappe.db.sql(
            """
            SELECT parent AS group_name, value, COALESCE(display_order, 0) AS display_order
            FROM `tabEcommerce Property Option`
            """,
            as_dict=True,
        )
        for o in opts:
            grp = out.get(o["group_name"])
            if grp is not None:
                grp["options"][o["value"]] = int(o["display_order"] or 0)
    except Exception:  # noqa: BLE001
        out = {}

    setattr(frappe.local, cache_key, out)
    return out


def _canonical_properties(item, sync) -> dict[str, Any]:
    """Brand, manufacturer, Item Attribute values, and ecommerce properties."""
    import frappe
    from ecommerce_integrations.product_sync.engine.property_classifier import (
        property_priority,
    )

    out: dict[str, Any] = {
        "brand": _norm_str(getattr(item, "brand", "")),
        "manufacturer": _norm_str(getattr(item, "manufacturer", "")),
    }
    attrs = []
    for row in (getattr(item, "attributes", []) or []):
        name = _norm_str(getattr(row, "attribute", ""))
        value = _norm_str(getattr(row, "attribute_value", ""))
        if name and value:
            attrs.append({"name": name, "value": value})
    attrs.sort(key=lambda d: (d["name"], d["value"]))
    out["attributes"] = attrs
    if getattr(item, "has_variants", 0):
        # The template's configurator lists every variant option; hashing
        # them re-pushes it when variants are added or removed.
        fam = _variant_family()
        out["variant_options"] = sorted({
            av for v in fam["variants"].get(item.item_code, []) for av in fam["attrs"].get(v, [])
        })

    # Include ecommerce_properties flagged for THIS sync's backend.
    # Rows with ``property_type = "Custom Field"`` go through
    # :func:`_canonical_dynamic_custom_fields` into the
    # ``basic.dynamic_custom_fields`` section instead, so they end
    # up in the product's ``customFields`` JSON column rather than
    # the filterable-property m2m.
    #
    # Source of truth for ``property_type`` / sync-flags / filterable /
    # display-position is the ``Ecommerce Property Group`` catalog —
    # the per-row legacy fields (kept for rollback during the
    # migration window) are ignored here. Rows whose group is missing
    # from the catalog (operator added a property name and hasn't
    # seeded a Group yet) fall back to ``property_priority`` for
    # ordering and default to ``Property`` type + sync-on for both
    # backends, matching the old behaviour.
    #
    # Backend-aware filter: each Group carries an independent
    # ``sync_to_shopware`` / ``sync_to_medusa`` toggle. A Sync doc has
    # exactly one backend, so we read the matching flag — a property
    # marked "Shopware only" doesn't enter a Medusa Sync's canonical
    # (and vice versa). Same item under both Syncs therefore produces
    # two canonicals that differ only by which properties they
    # include; each Sync hashes its own.
    #
    # Sort key ``(group_order, group_name, option_order, value)``
    # mirrors the Shopware ``property_group.position`` /
    # ``property_group_option.position`` model: a single global
    # position per group + per option. The positions are embedded in
    # each row dict so a catalog edit flips every affected item's
    # hash → next sync re-pushes the new order.
    backend = (getattr(sync, "backend", "") or "Shopware").strip().lower()
    sync_flag = "sync_to_medusa" if backend == "medusa" else "sync_to_shopware"

    catalog = _load_property_catalog()
    # ``None`` = child table not loaded on this object → per-item SQL
    # fallback. An empty list means "no rows" and skips the SQL — the
    # BulkContext pre-loads the rows for every snapshot, so the
    # differ-path stays free of per-item queries.
    in_mem = getattr(item, "ecommerce_properties", None)
    # (name, value, property_type, per-row backend sync flag). The row
    # flag only gates UNCATALOGUED rows — catalogued rows are gated by
    # their Group's flag below.
    raw_rows: list[tuple[str, str, str, int]] = []
    if in_mem is not None:
        for row in in_mem:
            pn = _norm_str(getattr(row, "property_name", ""))
            pv = _norm_numeric_value(_norm_str(getattr(row, "property_value", "")))
            if pn and pv:
                raw_rows.append((
                    pn, pv,
                    _norm_str(getattr(row, "property_type", "")),
                    int(getattr(row, sync_flag, 0) or 0),
                ))
    else:
        try:
            rows = frappe.get_all(
                "Item Ecommerce Property",
                filters={
                    "parent": item.item_code,
                    "parenttype": "Item",
                },
                fields=["property_name", "property_value", "property_type",
                        sync_flag],
            )
            for r in rows:
                pn = _norm_str(r.get("property_name"))
                pv = _norm_numeric_value(_norm_str(r.get("property_value")))
                if pn and pv:
                    raw_rows.append((
                        pn, pv, _norm_str(r.get("property_type")),
                        int(r.get(sync_flag) or 0),
                    ))
        except Exception:  # noqa: BLE001
            pass

    ecom_props: list[dict[str, Any]] = []
    # Custom-field rows flagged for THIS backend. "Custom Field" type
    # marks machine/integration data, not a customer-facing spec, so it
    # never enters the display ``ecommerce_properties`` list (and, for
    # Shopware, never the filterable ``properties`` m2m — that would
    # reference option entities the Phase-A.5 ensure step skips for
    # Custom-Field rows, FK-violating the bulk upsert). Each backend's
    # payload builder transforms these for its own model: Shopware →
    # ``customFields`` JSON column (via ``basic.dynamic_custom_fields``),
    # Medusa → top-level product ``metadata`` keys. Without surfacing
    # them here a row marked ``sync_to_medusa`` but typed Custom Field
    # reaches NEITHER channel.
    custom_fields: dict[str, str] = {}
    for pn, pv, row_ptype, row_flag in raw_rows:
        group = catalog.get(pn)
        if group is None:
            # Property not in catalog yet — fall back to the ROW's own
            # ``property_type`` (the in-doctype routing flag) and the
            # row's own backend sync flag. Ordering falls back to the
            # legacy classifier so operators don't lose data when they
            # import a new SKU before re-running the catalog patch.
            group_order = property_priority(pn)
            ptype = row_ptype or "Property"
            option_order = 0
            flag_ok = bool(row_flag)
        else:
            if not group[sync_flag]:
                continue
            ptype = group["property_type"]
            group_order = group["display_order"]
            option_order = group["options"].get(pv, 99999)
            flag_ok = True  # catalogued rows already passed the gate
        if ptype == "Custom Field":
            if flag_ok:
                custom_fields[pn] = pv
            continue
        if ptype not in ("Property", "Text"):
            continue
        ecom_props.append({
            "name": pn,
            "value": pv,
            "group_order": int(group_order),
            "option_order": int(option_order),
        })
    ecom_props.sort(key=lambda d: (d["group_order"], d["name"], d["option_order"], d["value"]))
    out["ecommerce_properties"] = ecom_props
    if custom_fields:
        out["custom_fields"] = {k: custom_fields[k] for k in sorted(custom_fields)}
    return out


def _canonical_seo(item, sync) -> dict[str, Any]:
    """SEO fields with a three-tier fallback chain.

    For each of ``meta_title`` / ``meta_description`` / ``slug``:

    1. Item field (``meta_title`` / ``meta_description`` / ``seo_slug``).
    2. AI-generated field if present (``ai_seo_title`` /
       ``ai_seo_description``) — populated by the AI Description module
       when ``include_seo`` is enabled there.
    3. Per-Sync Jinja template (``seo_meta_title_template`` /
       ``seo_meta_description_template`` / ``seo_slug_template``)
       rendered in Frappe's sandbox with ``{item, sync, brand}``.

    Render errors are swallowed into an empty string so a broken
    template can never block the differ — the operator sees the blank
    field on the backend and knows where to look. The chain is
    deterministic: same Item + same templates ⇒ same payload ⇒ same
    hash.
    """
    slug = (
        _norm_str(getattr(item, "seo_slug", ""))
        or _norm_str(getattr(item, "slug", ""))
    )
    meta_title = (
        _norm_str(getattr(item, "meta_title", ""))
        or _norm_str(getattr(item, "ai_seo_title", ""))
    )
    meta_desc = (
        _norm_str(getattr(item, "meta_description", ""))
        or _norm_str(getattr(item, "ai_seo_description", ""))
    )

    if not meta_title:
        meta_title = _norm_str(
            _render_seo_template(sync, "seo_meta_title_template", item),
        )
    if not meta_desc:
        meta_desc = _norm_str(
            _render_seo_template(sync, "seo_meta_description_template", item),
        )
    if not slug:
        rendered = _render_seo_template(sync, "seo_slug_template", item)
        if rendered:
            slug = _slugify(rendered)

    return {
        "slug": slug,
        "meta_title": meta_title,
        "meta_description": meta_desc,
    }


def _render_seo_template(sync, fieldname: str, item) -> str:
    """Render a Sync-doc SEO template against ``item`` in the sandbox.

    Returns an empty string on missing template, render error, or
    sandboxed-feature violation. Frappe's ``render_template`` runs
    inside the same Jinja sandbox we use for notifications, so the
    template author can't escape into arbitrary Python.
    """
    template = (getattr(sync, fieldname, "") or "").strip()
    if not template:
        return ""
    try:
        import frappe  # local import — keeps the canonical module
                       # importable from non-Frappe contexts (tests).
        # ``brand`` is optional — only pull when the Sync has a single
        # branding doc resolved; otherwise leave undefined so the
        # template author sees an explicit "brand is undefined" error
        # at design time rather than a silent empty string.
        context: dict[str, Any] = {"item": item, "sync": sync}
        try:
            from ecommerce_integrations.ecommerce_integrations.doctype.ecommerce_channel_branding.ecommerce_channel_branding import (
                get_branding,
            )
            channels = getattr(sync, "target_sales_channels", None) or []
            if channels and len(channels) == 1:
                ch = channels[0]
                channel_name = (
                    getattr(ch, "sales_channel", None)
                    or getattr(ch, "channel", None)
                )
                if channel_name:
                    context["brand"] = get_branding(channel_name)
        except Exception:  # noqa: BLE001
            # Branding is best-effort context. The template can still
            # reference ``brand`` via ``brand|default('')`` and works
            # for sites without the branding doctype installed.
            pass
        return frappe.render_template(template, context) or ""
    except Exception:  # noqa: BLE001
        return ""


def _slugify(value: str) -> str:
    """Lowercase + hyphenate a rendered slug template.

    Matches the slug shape Shopware and Medusa both accept (lowercase
    ASCII, hyphens, no double hyphens, no leading/trailing hyphens).
    Unicode characters are stripped rather than transliterated —
    operators get a clean ASCII slug or no slug at all.
    """
    import re
    s = (value or "").strip().lower()
    s = re.sub(r"[^a-z0-9]+", "-", s)
    s = re.sub(r"-+", "-", s).strip("-")
    return s


def _canonical_taxes(item, sync) -> dict[str, Any]:
    """Tax rate the apply step will push as ``taxId``.

    Hashes the percentage (e.g. ``19.0``) — same anchor the live
    side reads off Shopware's ``tax.taxRate``. The Item Tax
    Template *name* is ERPNext-local and would force permanent
    drift if hashed, so we resolve it to the rate first using the
    same item-then-sync chain ``_resolve_tax_rate_pct`` uses.
    """
    return {"rate_pct": _normalize_float(resolve_tax_rate(item, sync))}


def _template_rate(template_name: str) -> float | None:
    """Rate of an existing template (may be 0.0 = tax-free); None if unset/missing."""
    if not template_name:
        return None
    def load():
        try:
            import frappe
            if not frappe.db.exists("Item Tax Template", template_name):
                return None
        except Exception:  # noqa: BLE001
            return None
        return _max_tax_rate_from_template(template_name)
    return _run_memo(("psync_tax_tpl", template_name), load)


def _item_tax_rate(item, sync) -> float | None:
    """Item-level rate: first ``Item.taxes`` template, else the Item Tax
    Template in the Sync's ``item_tax_template_field``. None = no item rate."""
    rates = [
        r for r in (
            _template_rate((getattr(row, "item_tax_template", "") or "").strip())
            for row in (getattr(item, "taxes", None) or [])
        ) if r is not None
    ]
    if rates:
        # First non-zero rate (rows for export/EU at 0 % may come first);
        # 0 % only when every template is tax-free.
        return next((r for r in rates if r > 0), 0.0)
    field = _norm_str(getattr(sync, "item_tax_template_field", "")) if sync is not None else ""
    if not field:
        return None
    tpl = getattr(item, field, None)
    if tpl is None:
        def load():
            import frappe
            if not frappe.get_meta("Item").has_field(field):
                return {}
            return {
                r.name: r.get(field)
                for r in frappe.get_all("Item", filters={field: ["is", "set"]}, fields=["name", field])
            }
        tpl = _run_memo(("psync_item_tax_field", field), load).get(getattr(item, "item_code", ""))
    return _template_rate(tpl or "")


def resolve_tax_rate(item, sync) -> float:
    """The one tax-rate chain used for prices, the tax section, the payload
    and the preview: item → Sync template → Shopware Setting → 19 %. A
    template with 0 % stays 0 % (tax-free), it does not fall through."""
    rate = _item_tax_rate(item, sync) if item is not None else None
    if rate is None:
        rate = _template_rate((getattr(sync, "tax_template", "") or "").strip())
    if rate is None:
        def load():
            try:
                import frappe
                legacy = getattr(frappe.get_single("Shopware Setting"), "default_tax_rate", None)
                return float(legacy) if legacy is not None and float(legacy) > 0 else None
            except Exception:  # noqa: BLE001
                return None
        rate = _run_memo("psync_legacy_tax_rate", load)
    return 19.0 if rate is None else rate


def _max_tax_rate_from_item(item) -> float:
    """Highest non-zero tax_rate across the Item's tax templates.

    ``Item Tax Template`` contains many sub-rows (one per account,
    e.g. "Vorsteuer", "Umsatzsteuer", "innergem. Erwerb", …). Most
    are zero for any given country; the meaningful rate is the
    highest non-zero. Picking the max matches what ERPNext itself
    does at invoice-line time.
    """
    for row in (getattr(item, "taxes", None) or []):
        tpl = (getattr(row, "item_tax_template", "") or "").strip()
        rate = _max_tax_rate_from_template(tpl)
        if rate:
            return rate
    return 0.0


def _max_tax_rate_from_template(template_name: str) -> float:
    """Highest non-zero ``tax_rate`` across the template's child rows.

    Reads ``Item Tax Template.taxes[].tax_rate``. German-style charts
    of accounts ship templates with many child rows (one per tax-
    account: Umsatzsteuer, Vorsteuer, innergem. Erwerb, § 13b UStG,
    etc.) where most rows are 0 % and only one or two carry the
    actual sales-tax rate. Picking the max picks the sales-tax rate
    without having to enumerate per-country accounting conventions.
    """
    if not template_name:
        return 0.0
    try:
        import frappe
        tpl = frappe.get_cached_doc("Item Tax Template", template_name)
    except Exception:  # noqa: BLE001
        return 0.0
    best = 0.0
    for sub in (tpl.taxes or []):
        try:
            rate = float(getattr(sub, "tax_rate", None) or 0)
        except (TypeError, ValueError):
            rate = 0.0
        if rate > best:
            best = rate
    return best


def _canonical_categories(item, sync) -> dict[str, Any]:
    """Backend-category UUIDs the apply step would push.

    Reads ``Item Group.shopware_category_id`` / ``medusa_category_id``
    (whichever matches the Sync's backend) — the same lookup the
    payload builder does at apply time. Hashing the UUIDs (not the
    IG name) means:

    - When the mapping exists and is correct, the hash matches what
      Shopware reports back via the live-side canonical.
    - When no mapping exists yet, ``ids`` is ``[]`` — the apply step
      also skips the ``categories`` field in that case, so the hash
      reflects "we'd push nothing for categories" and the differ
      doesn't flap forever.

    The IG name is kept under a sibling key so the preview UI can
    still show "would link to <name>" without re-reading the Item.
    """
    backend = (getattr(sync, "backend", "") or "").strip()
    field = (
        "shopware_category_id" if backend == "Shopware"
        else "medusa_category_id" if backend == "Medusa"
        else None
    )
    ids = item_category_ids(item, field) if field else []
    return {"ids": ids}


def item_category_ids(item, field: str) -> list[str]:
    """Sorted backend-category ids of the Item Group and every
    ``additional_item_groups`` row (multi-category assignment).

    Groups without a mapping are skipped. The IG → id map is read once
    per job and memoised on ``frappe.local``; never raises."""
    groups = [getattr(item, "item_group", None)] + [
        getattr(r, "item_group", None)
        for r in (getattr(item, "additional_item_groups", None) or [])
    ]
    try:
        import frappe
        cache = getattr(frappe.local, "_psync_ig_category_ids", None)
        if cache is None:
            cache = frappe.local._psync_ig_category_ids = {}
        if field not in cache:
            cache[field] = (
                dict(frappe.get_all(
                    "Item Group", filters={field: ["is", "set"]},
                    fields=["name", field], as_list=True,
                ))
                if frappe.get_meta("Item Group").has_field(field) else {}
            )
        mapping = cache[field]
    except Exception:  # noqa: BLE001 — never crash the hash builder
        return []
    return sorted({mapping[g] for g in groups if g and mapping.get(g)})


# ─── Helpers ─────────────────────────────────────────────────────────


def _flag(sync, name: str, *, default: bool) -> bool:
    """Read a sync toggle, treating missing attribute as ``default``."""
    val = getattr(sync, name, None)
    if val is None:
        return default
    return bool(int(val) if isinstance(val, (str, int, float)) else val)


def _norm_str(value) -> str:
    """Normalise to single-space-collapsed stripped string. ``None`` → ``""``."""
    if value is None:
        return ""
    s = str(value)
    if not s:
        return ""
    return " ".join(s.split())


def _norm_numeric_value(value: str) -> str:
    """Collapse a trailing-zero decimal string to its minimal numeric form
    so ``"5.00"`` and ``"5"`` (or ``"344.50"`` and ``"344.5"``) don't produce
    two property options / spec values for one number.

    Only *pure* decimals (``-?<digits>.<digits>``) are rewritten; integers,
    unit-suffixed values (``"750 mm"``), codes and any non-numeric text pass
    through untouched, so this never mangles a label or strips leading zeros
    off an integer code. The display-property path (``_canonical_properties``)
    runs every value through here, so the canonical — and therefore the wire
    payload AND the hash — never carries the denormalised ``"5.00"`` form
    regardless of how messy the source ``Item Ecommerce Property`` row is.
    """
    if not value or "." not in value:
        return value
    body = value[1:] if value[:1] == "-" else value
    intpart, _, fracpart = body.partition(".")
    if not intpart.isdigit() or not fracpart.isdigit():
        return value
    try:
        return format(Decimal(value).normalize(), "f")
    except (InvalidOperation, ValueError):
        return value


def _normalize_float(v) -> float:
    """Round to ``_FLOAT_DECIMALS`` to swallow float-arithmetic noise."""
    if v is None:
        return 0.0
    return round(float(v), _FLOAT_DECIMALS)


def _from_barcodes(item) -> str:
    """Read EAN from the standard ``Item.barcodes`` child table if
    the Item doesn't carry an explicit ``ean`` field. Picks the first
    row with ``barcode_type='EAN'`` or falls back to the first row."""
    rows = getattr(item, "barcodes", []) or []
    if not rows:
        return ""
    for r in rows:
        if (getattr(r, "barcode_type", "") or "").upper() == "EAN":
            return _norm_str(r.barcode)
    return _norm_str(rows[0].barcode)


def _serialise(payload: dict[str, Any]) -> str:
    """JSON-serialise with stable key order and compact separators."""
    return json.dumps(
        payload,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        default=_default,
    )


def _default(obj):
    """JSON-serialiser fallback for non-standard types."""
    if isinstance(obj, Decimal):
        return _normalize_float(float(obj))
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    if isinstance(obj, set):
        return sorted(obj)
    raise TypeError(
        f"Object of type {type(obj).__name__} is not JSON serialisable",
    )


def _to_string(v) -> str | None:
    """Compact preview for diff rendering. Lists/dicts → JSON; None → None."""
    if v is None:
        return None
    if isinstance(v, (str, int, float, bool)):
        return str(v)
    return _serialise(v)


def _classify_change(current, proposed) -> str:
    """Map ``(current, proposed)`` to FieldDiff.change_kind."""
    if current in (None, "", [], {}) and proposed not in (None, "", [], {}):
        return "added"
    if current not in (None, "", [], {}) and proposed in (None, "", [], {}):
        return "removed"
    return "modified"
