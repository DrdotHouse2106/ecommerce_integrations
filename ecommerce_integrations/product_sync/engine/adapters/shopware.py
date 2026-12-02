"""Shopware ProductAdapter — Product Sync ↔ Shopware product catalogue.

Wraps the Shopware Admin API in the contract laid out by
:class:`ProductAdapter`. The adapter is intentionally thin: it does
one thing — speak HTTP — and leaves orchestration (batching, retry
policy, error routing) to the caller.

Three patterns are inherited verbatim from
:mod:`ecommerce_integrations.catalog_mirror.engine.adapters.shopware`
because they are session-level concerns, not endpoint-level:

1. **Session wrapping** — every public method funnels through
   :func:`_with_client`, which wraps the call in
   ``temp_shopware_session``. That handles auth, gateway-retry, and
   idempotency-key injection on writes for free.
2. **Pagination loop** — ``page/limit`` with abort-on-short-page.
3. **Defensive errors** — every API call sits inside a ``try`` that
   maps the SDK exception to :class:`AdapterError` with ``__cause__``
   preserved, so the orchestrator's log row has the original
   traceback.

Drift detection compares the ERP-side canonical hash against the
STORED ``last_synced_hash`` — there is deliberately no live-side hash
builder in this adapter. (An earlier ``compute_live_hash`` +
``_build_live_*`` family existed but was never wired into the differ
and silently drifted from the canonical schema; it was removed rather
than maintained as a parallel universe. ``_live_properties`` /
``_live_seo`` survive because the per-field diff view reads them via
``_row_to_live_node``.)
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import frappe

from ecommerce_integrations.product_sync.constants import BACKEND_SHOPWARE
from ecommerce_integrations.product_sync.engine.adapters.base import (
    AdapterError,
    LiveProductNode,
    ProductAdapter,
    ProductMatch,
)
from ecommerce_integrations.shopware6.connection import temp_shopware_session

# Shopware caps page size at 500. We use the cap on big fetches so we
# pay fewer round-trips on a five-figure catalogue.
_FETCH_PAGE_SIZE = 500

# Bulk-sync chunk size. Shopware accepts more but throughput peaks
# around 100 and lock-timeout risk climbs above that — same number the
# existing BatchProductUploader settled on.
_BULK_CHUNK_SIZE = 100

# Match-workflow result cap. UI shows the top handful; anything more
# is noise and just inflates the round-trip.
_MATCH_LIMIT = 10

# Shopware "visible everywhere" — search + listing + direct URL. The
# enum value is fixed in the entity schema; 10 = link only, 20 = link
# + search, 30 = full. We push the maximum because Product Sync owns
# the per-channel decision via the include/exclude list; once a
# channel is included, the operator wants the product fully visible.
_VISIBILITY_ALL = 30


def _desired_property_group_filterable(name: str, catalog: dict) -> bool:
    """Whether a Shopware property group should appear as a storefront filter.

    Single source of truth: the ``Ecommerce Property Group`` catalog. A group
    is a filter only when ERP catalogues it as a ``Property`` AND flags it
    ``filterable``. Text / Custom-Field types, ``filterable=0`` and uncatalogued
    names (orphans, BMEcat positional duplicates) are not filters. Used both by
    the per-item ``ensure_property_groups_bulk`` and the per-run
    ``reconcile_property_group_filterable`` so create- and drift-paths agree.
    """
    entry = catalog.get(name)
    if not entry:
        return False
    return (entry.get("property_type") == "Property") and bool(entry.get("filterable"))


class ShopwareProductAdapter(ProductAdapter):
    """Concrete adapter against Shopware 6 Admin API.

    All five public methods are wrappers that delegate to private
    ``_*_impl`` methods which run inside a Shopware session. The
    indirection is what lets tests inject a mock client without going
    through OAuth.
    """

    backend = BACKEND_SHOPWARE

    # ─── Public adapter surface ──────────────────────────────────────

    def fetch_products(
        self,
        *,
        sales_channel_ids: list[str] | None = None,
        category_ids: list[str] | None = None,
        external_ids: list[str] | None = None,
    ) -> Iterator[LiveProductNode]:
        # Iterator pattern: yield per-page, not all-at-once. A 50k
        # catalogue blown into memory is what crashed the legacy
        # exporter; this adapter must not repeat that mistake.
        # _with_client returns the generator unconsumed, so a per-call
        # temp session would be closed before the first request. Pin a
        # session for the whole iteration instead.
        if _AMBIENT_CLIENT[0] is None and not getattr(frappe.flags, "in_test", False):
            with shared_shopware_session():
                yield from self.fetch_products(
                    sales_channel_ids=sales_channel_ids,
                    category_ids=category_ids,
                    external_ids=external_ids,
                )
            return
        yield from _with_client(
            self._fetch_products_impl,
            sales_channel_ids=sales_channel_ids,
            category_ids=category_ids,
            external_ids=external_ids,
        )

    def upsert_products_bulk(
        self,
        items: list[dict],
        *,
        target_sales_channels: list[str],
    ) -> list[dict]:
        """Push N products via ``POST /_action/sync`` in ~25-item chunks.

        Reuses the internal ``_bulk_upsert`` (which already chunks via
        ``_BULK_CHUNK_SIZE`` and parses per-item errors). One outer
        session wraps the whole batch instead of one session per item
        — that's the wall-time win.
        """
        if not items:
            return []
        prepared = [
            self._prepare_upsert_payload(
                external_id=entry.get("external_id"),
                payload=entry.get("payload") or {},
                target_sales_channels=target_sales_channels,
            )
            for entry in items
        ]

        def _resolve_then_bulk(client):
            self._resolve_delivery_time_ids(client, prepared)
            self._resolve_unit_ids(client, prepared)
            return self._bulk_upsert(client, prepared)

        return _with_client(_resolve_then_bulk)

    def ensure_property_entities_bulk(
        self,
        groups: list[tuple[str, str]],
    ) -> dict[str, str]:
        """Bulk-upsert ``property_group`` + ``property_group_option``
        rows so a subsequent product upsert can reference them via
        the m2m link without per-item DB lookups.

        ``groups`` is a list of ``(name, kind)`` tuples where ``kind``
        is ``"property"`` (filterable property) or ``"variant"`` (used
        for variant configurator). The two kinds intentionally produce
        different option UUIDs (matching the legacy
        ``get_or_create_property_option`` vs ``get_or_create_variant_option``
        schemes) so a value like "RAL 7035" can exist twice — once as
        a filterable property, once as a variant option — without
        collision.

        Each upsert also writes ``property_group.position`` sourced
        from the ``Ecommerce Property Group`` catalog
        (``display_order``) so the storefront PDP groups appear in
        the same order across every product. Shopware does not
        support per-product property order — this global position is
        the closest equivalent to "operator sets the order once and
        Shopware respects it on every product". Groups not yet in
        the catalog (operator imported a new property name before
        re-running the catalog patch) fall back to
        :func:`property_classifier.property_priority` so the
        storefront still gets a sensible default while the operator
        catches up.

        Returns a dict mapping ``f"{kind}:{name}"`` → group_uuid so
        callers can derive option UUIDs themselves via
        ``property_option_uuid(name, value, kind)``. (The option UUIDs
        are pure functions of the inputs, no DB roundtrip needed.)
        """
        if not groups:
            return {}

        from ecommerce_integrations.shopware6.export.utils import (
            generate_uuid,
        )
        from ecommerce_integrations.product_sync.engine.canonical import (
            _load_property_catalog,
        )
        from ecommerce_integrations.product_sync.engine.property_classifier import (
            property_priority,
        )

        catalog = _load_property_catalog()
        rows = []
        result: dict[str, str] = {}
        for name, kind in groups:
            adopted = _ADOPTED["groups"].get(_pkey(name))
            if adopted:
                # Existing group (possibly operator-managed): reuse it
                # untouched — no name/position/filterable rewrite.
                result[f"{kind}:{name}"] = adopted
                continue
            gid = generate_uuid(f"property_group_{name}")
            cat_entry = catalog.get(name) or {}
            position = int(cat_entry.get("display_order") or property_priority(name))
            # ``filterable`` follows the ``Ecommerce Property Group`` catalog
            # so the storefront's filter sidebar mirrors the operator's intent.
            # A group is a shop filter only when ERP catalogues it as a
            # ``Property`` AND flags it ``filterable``; everything else (Text /
            # Custom-Field type, ``filterable=0``, or uncatalogued) is created
            # non-filterable. ``reconcile_property_group_filterable`` keeps the
            # same rule for already-existing groups the per-item sync no longer
            # touches.
            filterable = _desired_property_group_filterable(name, catalog)
            rows.append({
                "id": gid,
                "name": name,
                "displayType": "text",
                "sortingType": "alphanumeric",
                "filterable": filterable,
                "visibleOnProductDetailPage": True,
                "position": position,
            })
            result[f"{kind}:{name}"] = gid

        if not rows:
            return result

        def go(client):
            client.request_post("_action/sync", payload={
                "groups": {
                    "entity": "property_group",
                    "action": "upsert",
                    "payload": rows,
                },
            })
            return result

        return _with_client(go)

    def adopt_existing_properties(self) -> dict:
        """Load every Shopware property group + option once per run so
        ``property_group_uuid`` / ``property_option_uuid`` reuse rows
        that already exist under the same name."""
        def go(client):
            def fetch(entity: str, fields: list[str]) -> list[dict]:
                rows, page = [], 1
                while True:
                    resp = client.request_post(f"search/{entity.replace('_', '-')}", payload={
                        "includes": {entity: fields}, "limit": 500, "page": page,
                    })
                    data = resp.data or []
                    rows.extend(data)
                    if len(data) < 500:
                        return rows
                    page += 1

            groups = fetch("property_group", ["id", "name"])
            options = fetch("property_group_option", ["id", "name", "groupId"])
            _remember_existing_properties(groups, options)
            return {"groups": len(_ADOPTED["groups"]), "options": len(_ADOPTED["options"])}

        return _with_client(go)

    def reconcile_property_group_filterable(self) -> dict:
        """Align every Shopware property group's ``filterable`` flag with the
        ``Ecommerce Property Group`` catalog — once per sync run.

        The per-item ``ensure_property_groups_bulk`` only touches groups the
        synced items reference, so groups that drifted (a property flipped to
        non-filterable / Text in ERP, BMEcat positional duplicates, or orphans
        from earlier syncs) keep their stale ``filterable=True`` and linger as
        storefront filters. This run-level pass walks ALL Shopware groups and
        flips the mismatched ones, so the filter sidebar converges on ERP
        intent with no manual cleanup. Idempotent: a converged catalogue
        produces zero writes.
        """
        from ecommerce_integrations.product_sync.engine.canonical import (
            _load_property_catalog,
        )

        catalog = _load_property_catalog()
        counters = {"checked": 0, "updated": 0}

        def go(client):
            page = 1
            to_update: list[dict] = []
            while True:
                resp = client.request_post("search/property-group", payload={
                    "includes": {"property_group": ["id", "name", "filterable"]},
                    "limit": 250,
                    "page": page,
                })
                data = resp.data or []
                for g in data:
                    counters["checked"] += 1
                    desired = _desired_property_group_filterable(g.get("name") or "", catalog)
                    if bool(g.get("filterable")) != desired:
                        to_update.append({"id": g.get("id"), "filterable": desired})
                if len(data) < 250:
                    break
                page += 1
            # Chunked upsert — keep payloads well under Shopware's request cap.
            for i in range(0, len(to_update), 200):
                chunk = to_update[i:i + 200]
                client.request_post("_action/sync", payload={
                    "pg_filter": {
                        "entity": "property_group",
                        "action": "upsert",
                        "payload": chunk,
                    },
                })
            counters["updated"] = len(to_update)
            return counters

        return _with_client(go)

    def reconcile_property_group_options(self) -> dict:
        """Delete spec-property options that no product references — once per
        sync run.

        ``ensure_property_options_bulk`` only ever CREATES the options the
        synced items need; it never prunes ones that fell out of use. So when
        an ERP value is renamed or normalised (``"5.00"`` → ``"5"``, a typo
        fixed, a spec value dropped) the stale option lingers in the filter
        sidebar as an empty facet — a denormalised twin sitting next to the
        clean value. This run-level pass deletes every spec-property option no
        product references via the ``properties`` (product_property) m2m.

        Two guards keep it safe:

        * **Catalog-scoped.** Only groups whose name is a catalogued
          ``Property`` / ``Text`` (the Ecommerce Property Group catalog) are
          eligible. Variant-axis groups (Item Attribute names driving a
          configurator) are NOT in that catalog, so their options — which are
          referenced via ``product_option`` / ``product_configurator_setting``,
          not ``product_property`` — are never considered. Pruning one of those
          would break the storefront variant selector.
        * **Per-option delete with the DB FK as the final word.** Options are
          deleted one at a time; any still referenced (by a link the
          properties aggregation can't see) raises and is counted as
          ``skipped`` instead of failing the whole pass. The foreign key is the
          ultimate authority on "is this really unused".

        Safety valve: a group with products but an empty aggregation is treated
        as inconclusive and skipped. Idempotent — a converged catalogue
        produces zero deletes. Skipped for per-save subset dispatches; the
        cron's full run covers it.
        """
        from ecommerce_integrations.product_sync.engine.canonical import (
            _load_property_catalog,
        )

        catalog = _load_property_catalog()
        spec_names = {
            name for name, entry in catalog.items()
            if (entry.get("property_type") in ("Property", "Text"))
        }
        counters = {"checked": 0, "deleted": 0, "skipped": 0}

        def go(client):
            groups: list[dict] = []
            page = 1
            while True:
                resp = client.request_post("search/property-group", payload={
                    "associations": {"options": {}},
                    "includes": {
                        "property_group": ["id", "name", "options"],
                        "property_group_option": ["id", "name"],
                    },
                    "limit": 100,
                    "page": page,
                })
                data = resp.data or []
                groups.extend(data)
                if len(data) < 100:
                    break
                page += 1

            for g in groups:
                gname = g.get("name") or ""
                if gname not in spec_names:
                    # Variant-axis or uncatalogued group — out of scope.
                    continue
                gid = g.get("id")
                opts = g.get("options") or []
                counters["checked"] += len(opts)
                if not opts:
                    continue
                agg = client.request_post("search/product", payload={
                    "filter": [{
                        "type": "equals",
                        "field": "properties.groupId",
                        "value": gid,
                    }],
                    "aggregations": [{
                        "name": "opt",
                        "type": "terms",
                        "field": "properties.id",
                        "limit": 2000,
                    }],
                    "limit": 1,
                    "total-count-mode": 1,
                })
                total = agg.total or 0
                buckets = (
                    ((agg.aggregations or {}).get("opt") or {}).get("buckets")
                ) or []
                used = {b.get("key") for b in buckets}
                # Products exist but aggregation yielded nothing → inconclusive,
                # skip to avoid deleting live options on a transient API shape.
                if total > 0 and not used:
                    continue
                for o in opts:
                    if o.get("id") in used:
                        continue
                    try:
                        client.request_delete(f"property-group-option/{o['id']}")
                        counters["deleted"] += 1
                    except Exception:  # noqa: BLE001
                        # Still referenced by a non-property link (FK RESTRICT)
                        # — the DB is the final authority; leave it in place.
                        counters["skipped"] += 1
            return counters

        return _with_client(go)

    def ensure_brand_entities_bulk(
        self,
        brands: list[dict],
    ) -> None:
        """Bulk-upsert ``product_manufacturer`` rows so the subsequent
        product bulk upsert's nested ``manufacturer`` reference
        resolves to a row that already carries the logo + description
        + link.

        ``brands`` is a list of ``{name, description, link, logo_url,
        logo_filename, position}`` dicts; only ``name`` is required.
        When ``logo_url`` is supplied we upload it as a media entity
        and set ``mediaId`` on the manufacturer in the same session.

        The manufacturer id is derived via
        ``generate_uuid(f"manufacturer_{name}")`` — same scheme the
        legacy ``shopware6.export.product_mapper.get_or_create_manufacturer``
        helper used, so existing rows are matched not duplicated.
        """
        if not brands:
            return

        from ecommerce_integrations.shopware6.export.utils import (
            generate_uuid,
        )

        def go(client):
            # Resolve product-media folder once for any logo uploads.
            folder_id = _resolve_product_media_folder_id(client)

            # First pass: upload logos (each = create empty media + URL
            # upload). Maps brand name → mediaId on success.
            logo_media: dict[str, str] = {}
            for b in brands:
                name = (b.get("name") or "").strip()
                url = (b.get("logo_url") or "").strip()
                if not name or not url:
                    continue
                # Deterministic media id keyed on the brand name so
                # re-runs reuse the same media row instead of
                # piling up duplicates.
                media_id = generate_uuid(f"manufacturer_logo_{name}")
                media_row: dict = {"id": media_id}
                if folder_id:
                    media_row["mediaFolderId"] = folder_id
                try:
                    client.request_post("_action/sync", payload={
                        "media": {
                            "entity": "media",
                            "action": "upsert",
                            "payload": [media_row],
                        },
                    })
                except Exception:  # noqa: BLE001
                    continue
                # Trigger URL fetch
                tail = url.rsplit("/", 1)[-1]
                if "." in tail:
                    stem, ext = tail.rsplit(".", 1)
                    ext = ext.split("?")[0].lower() or "png"
                else:
                    stem, ext = (b.get("logo_filename") or name).replace(" ", "_"), "png"
                try:
                    client.request_post(
                        f"_action/media/{media_id}/upload",
                        payload={"url": _quote_url(url)},
                        additional_query_params={
                            "fileName": stem,
                            "extension": ext,
                        },
                    )
                    logo_media[name] = media_id
                except Exception:  # noqa: BLE001
                    # Bytes fallback — same reason as the product-image
                    # path: Shopware often can't fetch a local/internal
                    # ERPNext file URL (private host, non-https, its
                    # media url-allowlist). Send the bytes directly so a
                    # brand logo on a non-public URL still lands.
                    try:
                        file_bytes, mime_type = _fetch_local_file_bytes(url)
                    except Exception:  # noqa: BLE001
                        file_bytes, mime_type = (None, None)
                    if file_bytes:
                        try:
                            client.request_post(
                                f"_action/media/{media_id}/upload",
                                payload=file_bytes,
                                content_type=mime_type or "image/png",
                                additional_query_params={
                                    "fileName": stem,
                                    "extension": ext,
                                },
                            )
                            logo_media[name] = media_id
                        except Exception:  # noqa: BLE001
                            pass

            # Second pass: upsert manufacturer rows in one sync call.
            rows = []
            for b in brands:
                name = (b.get("name") or "").strip()
                if not name:
                    continue
                row = {
                    "id": generate_uuid(f"manufacturer_{name}"),
                    "name": name,
                }
                desc = (b.get("description") or "").strip()
                if desc:
                    row["description"] = desc
                link = (b.get("link") or "").strip()
                if link:
                    row["link"] = link
                if name in logo_media:
                    row["mediaId"] = logo_media[name]
                rows.append(row)
            if rows:
                try:
                    client.request_post("_action/sync", payload={
                        "mfrs": {
                            "entity": "product_manufacturer",
                            "action": "upsert",
                            "payload": rows,
                        },
                    })
                except Exception:  # noqa: BLE001
                    pass

        _with_client(go)

    def ensure_property_options_bulk(
        self,
        options: list[tuple[str, str, str]],
    ) -> None:
        """Bulk-upsert ``property_group_option`` rows so the subsequent
        product upsert's nested ``properties`` / ``options`` m2m link
        finds them. ``options`` is a list of ``(group_name, value, kind)``
        tuples; ``kind`` selects the same UUID scheme the legacy
        per-call helper used (so existing rows are matched, not
        duplicated)."""
        if not options:
            return

        from ecommerce_integrations.shopware6.export.utils import (
            generate_uuid,
        )
        from ecommerce_integrations.product_sync.engine.canonical import (
            _load_property_catalog,
        )

        catalog = _load_property_catalog()
        rows = []
        for group_name, value, kind in options:
            if _ADOPTED["options"].get(_pkey(group_name, value)):
                continue
            group_id = property_group_uuid(group_name)
            opt_id = property_option_uuid(group_name, value, kind)
            # ``position`` mirrors the per-option ``display_order``
            # the operator set in the catalog. Storefront's filter
            # sidebar (and Shopware's "configurator" widget for
            # variant options) renders by ascending position. Values
            # not in the catalog fall back to 99999 so they sort last
            # without colliding with curated positions.
            cat_entry = (catalog.get(group_name) or {}).get("options") or {}
            position = int(cat_entry.get(value, 99999))
            rows.append({
                "id": opt_id,
                "groupId": group_id,
                "name": value,
                "position": position,
            })

        if not rows:
            return

        def go(client):
            # ``upsert`` semantics: existing rows are matched by id and
            # the name field is rewritten (harmless — same value).
            client.request_post("_action/sync", payload={
                "options": {
                    "entity": "property_group_option",
                    "action": "upsert",
                    "payload": rows,
                },
            })

        _with_client(go)

    def upsert_product(
        self,
        *,
        external_id: str | None,
        payload: dict,
        target_sales_channels: list[str],
    ) -> str:
        return _with_client(
            self._upsert_product_impl,
            external_id=external_id,
            payload=payload,
            target_sales_channels=target_sales_channels,
        )

    def reconcile_product_media(
        self,
        external_id: str,
        keep_media_ids: list[str],
    ) -> dict:
        """Reconcile a product's media set against the keep list.

        Three responsibilities, all idempotent:

        1. **Delete stale product_media rows.** Any live row whose
           media UUID isn't in ``keep_media_ids`` is removed. Without
           this every re-sync only ADDS media — the storefront
           accumulates orphan photos across runs (replaced product
           photography that wasn't unlinked, leftovers from prior
           mis-mappings, etc.).
        2. **Ensure ``product.coverId`` points at a real row.** Sets
           the cover to the first survivor when the prior cover was on
           a deleted row OR when no cover was ever set. Without this
           the Store API returns ``cover: null`` and the storefront
           falls back to a placeholder even though media exist.
        3. **Retrofit ``media.mediaFolderId``.** Media records created
           before the folder fix landed in Shopware's "Unsorted"
           bucket, which suppresses thumbnail generation. Moves them
           into the resolved Product Media folder.

        ``keep_media_ids`` is what the caller wants preserved — for
        the standard flow this is the values list from
        ``Ecommerce Item.pushed_image_map`` (= only media that this
        sync has pushed). Callers that want to preserve admin uploads
        should fold those ids into the keep list before invoking.

        Returns ``{deleted, kept, failed, cover_set, folder_set}``.
        """
        return _with_client(
            self._reconcile_media_impl,
            external_id=external_id,
            # Ordered list, not a set: the caller passes the canonical
            # gallery order; positions are renumbered to match and the
            # cover is pointed at the first entry (= Item.image).
            keep_media_ids=list(keep_media_ids or ()),
        )

    def reconcile_product_prices(
        self,
        external_id: str,
        keep_ids: list[str],
        rule_ids: list[str],
    ) -> dict:
        """Delete live advanced prices of the managed ``rule_ids`` whose id
        is not in ``keep_ids``. Advanced prices under other rules (set by
        hand or another system) are left alone."""
        return _with_client(
            self._reconcile_prices_impl,
            external_id=external_id,
            keep_ids=set(keep_ids or []),
            rule_ids=list(rule_ids or []),
        )

    def _reconcile_prices_impl(self, client, *, external_id, keep_ids, rule_ids) -> dict:
        counters = {"deleted": 0, "kept": 0}
        if not external_id or not rule_ids:
            return counters
        r = client.request_post("search/product-price", payload={
            "filter": [
                {"type": "equals", "field": "productId", "value": external_id},
                {"type": "equalsAny", "field": "ruleId", "value": rule_ids},
            ],
            "includes": {"product_price": ["id"]},
            "limit": 500,
        })
        live = [row.get("id") for row in (r.data or []) if row.get("id")]
        stale = [pid for pid in live if pid not in keep_ids]
        counters["kept"] = len(live) - len(stale)
        if stale:
            client.request_post("_action/sync", payload={
                "del": {
                    "entity": "product_price",
                    "action": "delete",
                    "payload": [{"id": pid} for pid in stale],
                },
            })
            counters["deleted"] = len(stale)
        return counters

    def unlink_product_categories(self, pairs: list[tuple[str, str]]) -> None:
        """Delete ``product_category`` links given as (product id,
        category id) pairs in one call. The bulk upsert merges
        ``categories`` and never removes one."""
        if not pairs:
            return
        _with_client(lambda client: client.request_post("_action/sync", payload={
            "unlink": {
                "entity": "product_category",
                "action": "delete",
                "payload": [{"productId": p, "categoryId": c} for p, c in pairs],
            },
        }))

    def reconcile_product_properties(
        self,
        external_id: str,
        keep_option_ids: list[str],
        managed_groups: set[str] | None = None,
    ) -> dict:
        """Delete stale ``product_property`` m2m rows so the product's
        property assignments match ``keep_option_ids`` verbatim.

        Shopware's ``_action/sync`` is MERGE-semantics for nested m2m:
        sending ``properties: [{id: A}, {id: B}]`` on a product that
        previously had ``[{id: X}, {id: Y}]`` results in ``[A, B, X, Y]``
        — the prior rows stick around forever. Without an explicit
        delete, every run that changes a property value (e.g. operator
        cleans up "330" → "330 kg" or imports a new Schulte feed with
        normalised values) leaves the old option_id still linked to
        the product. The storefront PDP then renders both rows: one
        with the new value and one orphan.

        ``keep_option_ids`` is the set of ``property_group_option`` UUIDs
        the caller wants kept (= what the canonical's
        ``ecommerce_properties`` will resolve to after the upsert).
        Anything live that isn't in the keep list gets removed.

        Only options whose group name (casefolded) is in ``managed_groups``
        are removed; groups maintained in the shop only stay untouched.
        An empty/None ``managed_groups`` removes nothing.

        Returns ``{deleted, kept, failed}``.
        """
        return _with_client(
            self._reconcile_properties_impl,
            external_id=external_id,
            keep_option_ids=set(keep_option_ids or ()),
            managed_groups=set(managed_groups or ()),
        )

    def reconcile_product_visibilities(
        self,
        external_id: str,
        entries: list[dict],
        allow_empty: bool = False,
    ) -> dict:
        """Align a product's ``product_visibility`` rows with the
        canonical ``visibilities`` section.

        The bulk product upsert cannot carry ``visibilities`` on UPDATE
        (re-sending an existing row through ``/_action/sync`` trips the
        ``product_id__sales_channel_id`` unique key and aborts the
        whole batch), so per-item visibility changes on existing
        products need this out-of-band pass: read the live rows, upsert
        changed/missing ones (existing rows keep their id, new rows get
        a deterministic one) and delete rows for channels the canonical
        no longer lists.

        ``entries`` is the canonical shape
        (``[{channel_id, visibility}, …]``). An empty list is ignored
        ("no opinion") unless ``allow_empty`` is set — strict
        visibility mode uses that to unlink every channel.

        Returns ``{created, updated, deleted}``.
        """
        return _with_client(
            self._reconcile_visibilities_impl,
            external_id=external_id,
            entries=list(entries or []),
            allow_empty=allow_empty,
        )

    def upload_product_images(
        self,
        external_id: str,
        image_urls: list[str],
        names: dict | None = None,
    ) -> dict:
        """Two-step image upload — Shopware-specific.

        Shopware's ``_action/sync`` endpoint with ``media`` field only
        creates empty Media records; it does NOT trigger the URL
        download. The correct API is ``POST /_action/media/{id}/upload``
        with ``?fileName=&extension=`` and JSON body ``{"url": "..."}``.

        Each call:
        1. Generates a fresh ``media`` UUID and creates the empty record
           via the sync endpoint.
        2. Hits ``/_action/media/{id}/upload`` with the URL to trigger
           the async fetch.
        3. Links the media to ``external_id`` via ``product_media``.

        Returns ``{uploaded, failed, skipped}`` counters. Failures are
        logged + counted; we never raise from here, so a single broken
        image doesn't poison the rest of the apply.

        Idempotency: callers should compare canonical vs live image
        hashes BEFORE invoking — this method always uploads regardless,
        creating new media entities each call.
        """
        return _with_client(
            self._upload_images_impl,
            external_id=external_id,
            image_urls=list(image_urls or []),
            names=dict(names or {}),
        )

    def push_variant_options(
        self,
        external_id: str,
        attribute_values: list[dict],
    ) -> dict:
        """Assign a variant's option ids so Shopware groups it under its
        template's configurator.

        Without this every child product (``parentId`` set) shows up as
        a separate PDP — the storefront doesn't render the option
        selector because the m2m ``product_option`` table is empty.

        ``attribute_values`` is a list of ``{"name": <attr>, "value":
        <val>}`` dicts in the same shape the ``Item Variant Attribute``
        child rows expose. Resolves each via the existing
        ``get_or_create_variant_option`` helper so the same property
        group + option entities are shared with the template's
        configurator settings.

        Returns ``{set, failed, skipped, option_ids}`` — caller uses
        ``option_ids`` to drive the template's
        ``push_template_configurator``.
        """
        return _with_client(
            self._push_variant_options_impl,
            external_id=external_id,
            attribute_values=list(attribute_values or []),
        )

    def push_template_configurator(
        self,
        external_id: str,
        option_ids: list[str],
    ) -> dict:
        """Wire a template's ``configuratorSettings`` so the storefront
        renders the variant-selector on its PDP.

        Without this the template is a regular product with hidden
        ``parentId=null`` children but no UI for the customer to pick a
        variant. Idempotent via deterministic
        ``product_configurator_setting.id`` (md5 of product_id +
        option_id) — re-running doesn't duplicate rows.
        """
        return _with_client(
            self._push_template_configurator_impl,
            external_id=external_id,
            option_ids=list(option_ids or []),
        )

    def push_product_properties(
        self,
        external_id: str,
        properties: list[dict],
    ) -> dict:
        """Sync ``ecommerce_properties`` to Shopware property groups.

        Shopware models a "property" as ``property_group`` → many
        ``property_group_option`` rows; products reference one option
        per (group, value) pair through the ``properties`` m2m link.
        This helper resolves both — creating the group / option when
        missing — then patches the product with the option ids so the
        storefront's "Eigenschaften" tab populates.

        ``properties`` is a list of ``{"name": <group>, "value":
        <option>}`` dicts in the same shape the canonical builder
        emits via ``Item.ecommerce_properties`` (``property_name`` /
        ``property_value`` on the child row).

        Returns ``{linked, failed, skipped}``. A missing/blank value
        is counted as skipped — bools / numbers must be stringified
        by the caller (canonical does this) so Shopware accepts them
        as ``property_group_option.name``.
        """
        return _with_client(
            self._push_properties_impl,
            external_id=external_id,
            properties=list(properties or []),
        )

    def deactivate_product(self, external_id: str) -> None:
        _with_client(self._deactivate_impl, external_id)

    def delete_product(self, external_id: str) -> None:
        _with_client(self._delete_impl, external_id)

    def find_matching_products(
        self,
        *,
        sku: str | None = None,
        ean: str | None = None,
        name: str | None = None,
    ) -> list[ProductMatch]:
        # Note: the ABC only declares ``sku``/``name``; ``ean`` is an
        # extra keyword the Shopware adapter accepts because Shopware
        # carries EAN natively on the product entity. Keyword-only +
        # default ``None`` keeps the override covariant with the base.
        return _with_client(
            self._find_matching_impl,
            sku=sku,
            ean=ean,
            name=name,
        )

    def find_matching_products_bulk(
        self,
        *,
        skus: list[str] | None = None,
        eans: list[str] | None = None,
    ) -> dict[str, ProductMatch]:
        # Shopware's ``equalsAny`` filter takes a list — we send N
        # lookup values in one ``POST /search/product`` instead of N
        # HTTP calls. SKUs are checked against ``productNumber``, EANs
        # against ``ean``. SKU hits win when both fire for the same
        # backend product.
        return _with_client(
            self._find_matching_bulk_impl,
            skus=skus,
            eans=eans,
        )

    # ─── Implementations (run inside temp_shopware_session) ──────────

    def _fetch_products_impl(
        self,
        client,
        *,
        sales_channel_ids: list[str] | None,
        category_ids: list[str] | None,
        external_ids: list[str] | None,
    ) -> Iterator[LiveProductNode]:
        # Bulk-by-IDs path: when ``external_ids`` is set we know the
        # exact universe up front, so we can chunk it into 500-ID
        # ``equalsAny`` batches (Shopware's filter cap) and fire the
        # batches in parallel. Each batch is exactly one page, so no
        # inner pagination is needed. ``client`` comes from the
        # surrounding ``temp_shopware_session`` and is reused across
        # threads (the SDK wraps a ``requests.Session`` which is
        # thread-safe for independent calls).
        if external_ids:
            yield from self._fetch_by_ids_parallel(client, external_ids)
            return

        # Fallback: filtered walk with serial pagination. Used for
        # orphan detection (``sales_channel_ids`` / ``category_ids``)
        # where the total count is unknown up front.
        filters = self._build_fetch_filters(
            sales_channel_ids=sales_channel_ids,
            category_ids=category_ids,
            external_ids=None,
        )
        page = 1
        while True:
            criteria = self._build_fetch_criteria(page=page, filters=filters)
            try:
                resp = client.request_post(
                    "search/product", payload=criteria,
                )
            except Exception as e:
                raise AdapterError(
                    f"Shopware product search failed (page={page}): {e}",
                ) from e

            data = (resp.data if resp else None) or []
            if not data:
                return
            for row in data:
                node = self._row_to_live_node(row)
                if node is not None:
                    yield node
            if len(data) < _FETCH_PAGE_SIZE:
                return
            page += 1

    def _fetch_by_ids_parallel(
        self, client, external_ids: list[str],
    ) -> Iterator[LiveProductNode]:
        """Fire one HTTP request per 500-ID chunk, serially.

        Despite the historical name, this path is now serial after
        we hit two thread-related issues in production:

        - ``frappe.flags`` (thread-local) isn't auto-propagated to
          ``ThreadPoolExecutor`` workers, so the Shopware SDK's retry
          path crashed inside threads with "object is not bound".
        - Even after passing the client through, a multi-minute
          IO-bound fetch left the worker's shared MySQL connection
          idle long enough for ``wait_timeout`` to fire — the next
          post-fetch DB write died with ``(2006)``. MySQLdb
          connections aren't safe to share across worker threads in
          unrelated code paths anyway.

        The chunking itself is still the win: each chunk is one HTTP
        roundtrip via ``equalsAny`` (no inner pagination), so wall
        time scales with N / 500 instead of the old page-by-page walk.
        On a 33 961-item drift fetch that's still ~10 × faster than
        the pre-restructure path because the per-page overhead is
        gone — and we don't have to reason about thread-vs-Frappe
        edge cases.
        """
        cleaned = sorted({eid for eid in external_ids if eid})
        if not cleaned:
            return
        for i in range(0, len(cleaned), _FETCH_PAGE_SIZE):
            yield from self._fetch_chunk(
                client, cleaned[i : i + _FETCH_PAGE_SIZE],
            )

    def _fetch_chunk(self, client, chunk: list[str]) -> Iterator[LiveProductNode]:
        """Fetch one chunk (max 500 IDs) using the supplied client."""
        criteria = self._build_fetch_criteria(
            page=1,
            filters=[{
                "type": "equalsAny",
                "field": "id",
                "value": list(chunk),
            }],
        )
        try:
            resp = client.request_post("search/product", payload=criteria)
        except Exception as e:
            raise AdapterError(
                f"Shopware product chunk fetch failed (size={len(chunk)}): {e}",
            ) from e
        for row in (resp.data if resp else None) or []:
            node = self._row_to_live_node(row)
            if node is not None:
                yield node

    def _build_fetch_criteria(
        self, *, page: int, filters: list[dict[str, Any]] | None,
    ) -> dict[str, Any]:
        """One place that owns the canonical ``search/product`` payload.

        Associations carry the data the live hash needs. Drop an
        association and the live-hash silently goes stale (e.g.
        "no images on live, push images every run").
        """
        criteria: dict[str, Any] = {
            "page": page,
            "limit": _FETCH_PAGE_SIZE,
            "associations": {
                "tax": {},
                "media": {"associations": {"media": {}}},
                "properties": {"associations": {"group": {}}},
                "prices": {},
                "visibilities": {},
                "categories": {},
                # Manufacturer carries the brand name. Without this
                # ``_live_properties`` returned ``brand=""`` hardcoded
                # and 100 % of items showed a brand-drift on every
                # preview, even when ERPNext's ``Item.brand`` and the
                # Shopware ``manufacturer.name`` already agreed.
                "manufacturer": {},
            },
        }
        if filters:
            criteria["filter"] = filters
        return criteria

    def _build_fetch_filters(
        self,
        *,
        sales_channel_ids: list[str] | None,
        category_ids: list[str] | None,
        external_ids: list[str] | None,
    ) -> list[dict[str, Any]]:
        """AND-combine the three filter dimensions.

        Each non-empty list becomes one ``equalsAny`` clause; the API
        AND-combines the top-level ``filter`` array, which gives us the
        right semantics with no nesting.
        """
        filters: list[dict[str, Any]] = []
        if external_ids:
            filters.append({
                "type": "equalsAny",
                "field": "id",
                "value": list(external_ids),
            })
        if sales_channel_ids:
            filters.append({
                "type": "equalsAny",
                "field": "visibilities.salesChannelId",
                "value": list(sales_channel_ids),
            })
        if category_ids:
            # ``categoriesRo`` is the read-only join including parent
            # categories, which is what the operator means when they
            # filter by "anything under this branch".
            filters.append({
                "type": "equalsAny",
                "field": "categoriesRo.id",
                "value": list(category_ids),
            })
        return filters

    def _row_to_live_node(self, row: dict[str, Any]) -> LiveProductNode | None:
        # Shopware responses come in two shapes depending on version
        # and includes: flat (everything top-level) or attributes-wrapped.
        # Accept both and let the rest of the method read from a single
        # merged view.
        attrs = row.get("attributes") or {}
        merged: dict[str, Any] = {**attrs, **{k: v for k, v in row.items() if k != "attributes"}}

        ext_id = merged.get("id")
        if not ext_id:
            return None

        translated = merged.get("translated") or {}
        name = merged.get("name") or translated.get("name") or ""
        description = merged.get("description") or translated.get("description") or None

        # Price: take the first list price. The full multi-currency
        # picture is a Phase-5 concern; Phase-2 reports the primary.
        price_val: float | None = None
        prices = merged.get("price") or []
        if isinstance(prices, list) and prices:
            first = prices[0] or {}
            try:
                price_val = float(first.get("gross") or first.get("net") or 0) or None
            except (TypeError, ValueError):
                price_val = None

        # Stock: ``availableStock`` is the customer-facing number;
        # ``stock`` is the warehouse number. Prefer availableStock so
        # the live-hash matches what shoppers see.
        stock_raw = merged.get("availableStock")
        if stock_raw is None:
            stock_raw = merged.get("stock")
        try:
            stock_val: int | None = int(stock_raw) if stock_raw is not None else None
        except (TypeError, ValueError):
            stock_val = None

        # Categories: prefer the expanded ``categories`` association
        # (each entry has an id); fall back to the inline ``categoryIds``
        # array Shopware emits when no association was requested.
        cat_ids: list[str] = []
        cats = merged.get("categories")
        if isinstance(cats, list) and cats:
            for c in cats:
                cid = (c or {}).get("id") if isinstance(c, dict) else None
                if cid:
                    cat_ids.append(cid)
        if not cat_ids:
            raw_cat_ids = merged.get("categoryIds") or []
            if isinstance(raw_cat_ids, list):
                cat_ids = [str(x) for x in raw_cat_ids if x]
        cat_ids = sorted(set(cat_ids))

        # Sales channels from visibilities — same shape as the catalog
        # mirror's visibility check.
        sc_ids: list[str] = []
        for vis in merged.get("visibilities") or []:
            if not isinstance(vis, dict):
                continue
            sc_id = vis.get("salesChannelId")
            if sc_id:
                sc_ids.append(sc_id)
        sc_ids = sorted(set(sc_ids))

        # Image URLs + media UUIDs. Shopware nests as ``media[].media.url``
        # with the media id at ``media[].mediaId`` (or ``media[].media.id``).
        # We keep both in parallel so the differ can match the
        # ``pushed_image_map`` (ERP basename → media UUID) against the
        # live id set — which is necessary because Shopware renames
        # uploaded files to ``<sku>_<idx>.jpg``, so URL-basename
        # matching against the ERP filename always fails.
        images: list[str] = []
        image_ids: list[str] = []
        for m in merged.get("media") or []:
            if not isinstance(m, dict):
                continue
            inner = m.get("media") or {}
            url = inner.get("url") if isinstance(inner, dict) else None
            mid = (
                m.get("mediaId")
                or (inner.get("id") if isinstance(inner, dict) else None)
            )
            if url:
                images.append(url)
            if mid:
                image_ids.append(mid)
        # Sort URLs for stable hashing; keep image_ids unsorted (they
        # don't anchor the hash and the order isn't load-bearing for
        # the differ's set-comparison).
        images = sorted(set(images))

        # Build the per-field properties + SEO snapshots from the same
        # builders the live-canonical uses; this gives the differ a
        # consistent shape to compare against the proposed canonical.
        properties_dict = self._live_properties(merged)
        seo_dict = self._live_seo(merged)

        return LiveProductNode(
            external_id=ext_id,
            sku=merged.get("productNumber") or None,
            name=name,
            description=description,
            price=price_val,
            stock=stock_val,
            category_ids=cat_ids,
            sales_channel_ids=sc_ids,
            active=bool(merged.get("active", True)),
            images=images,
            image_ids=image_ids,
            properties=properties_dict,
            seo=seo_dict,
            tax_rate=(
                float((merged.get("tax") or {}).get("taxRate"))
                if isinstance(merged.get("tax"), dict) and (merged.get("tax") or {}).get("taxRate") is not None
                else None
            ),
            advanced_prices=[
                (
                    pr.get("ruleId"),
                    int(pr.get("quantityStart") or 1),
                    round(float(((pr.get("price") or [{}])[0] or {}).get("gross") or 0), 2),
                )
                for pr in (merged.get("prices") or [])
                if isinstance(pr, dict) and pr.get("ruleId")
            ],
        )

    def _upsert_product_impl(
        self,
        client,
        *,
        external_id: str | None,
        payload: dict,
        target_sales_channels: list[str],
    ) -> str:
        prepared = self._prepare_upsert_payload(
            external_id=external_id,
            payload=payload,
            target_sales_channels=target_sales_channels,
        )
        self._resolve_delivery_time_ids(client, [prepared])
        self._resolve_unit_ids(client, [prepared])
        results = self._bulk_upsert(client, [prepared])
        if not results:
            raise AdapterError(
                "Shopware sync returned no result for upsert",
            )
        first = results[0]
        if first.get("error"):
            raise AdapterError(
                f"Shopware product upsert failed: {first['error']}",
            )
        # Shopware echoes the id on insert/update either way — but our
        # _prepare ensured ``id`` is always set on the outgoing payload.
        # The "look in the response first, fall back to outgoing" order
        # matters when the server normalised the UUID.
        return first.get("external_id") or prepared.get("id")

    def _bulk_upsert(
        self, client, payloads: list[dict],
    ) -> list[dict[str, Any]]:
        """Push ``payloads`` via ``POST /_action/sync`` in chunks.

        Returns one result dict per input payload, in input order:
        ``{external_id, error}``. ``error`` is ``None`` on success.

        The orchestrator (Phase 5) will call this directly through a
        public ``upsert_products_bulk`` wrapper that lives one layer
        above; for now ``upsert_product`` is the only caller.
        """
        results: list[dict[str, Any]] = []
        for i in range(0, len(payloads), _BULK_CHUNK_SIZE):
            chunk = payloads[i:i + _BULK_CHUNK_SIZE]
            sync_payload = {
                "products": {
                    "entity": "product",
                    "action": "upsert",
                    "payload": chunk,
                },
            }
            try:
                resp = client.request_post(
                    "_action/sync", payload=sync_payload,
                )
            except Exception as e:
                # Whole-chunk failure: surface the original error and
                # mark every item in the chunk failed. The orchestrator
                # decides retry vs. give-up per-item from here.
                msg = f"Shopware bulk sync failed: {e}"
                for p in chunk:
                    results.append({
                        "external_id": p.get("id"),
                        "error": msg,
                    })
                raise AdapterError(msg) from e

            # Parse per-item errors out of the response body. Shopware's
            # sync endpoint returns ``{success: bool, data: {<key>:
            # {result: [{errors: [...]}]}}}`` — same shape as the legacy
            # batch uploader unpacks.
            chunk_errors = self._extract_per_item_errors(resp, len(chunk))
            for idx, p in enumerate(chunk):
                err = chunk_errors[idx] if idx < len(chunk_errors) else None
                results.append({
                    "external_id": p.get("id"),
                    "error": err,
                })

            # If the response declared overall failure but didn't break
            # out per-item, raise so the caller doesn't silently treat
            # the chunk as a success.
            if getattr(resp, "success", None) is False and not any(chunk_errors):
                raise AdapterError(
                    f"Shopware bulk sync reported failure: {resp!r}",
                )
        return results

    def _extract_per_item_errors(
        self, resp: dict[str, Any] | None, chunk_size: int,
    ) -> list[str | None]:
        """Pull per-item error strings out of a sync-API response.

        Returns a list of length ``chunk_size``; entries are ``None``
        when the item succeeded, otherwise a short string carrying the
        Shopware-side message (best-effort; the API's error shapes vary).
        """
        errs: list[str | None] = [None] * chunk_size
        data = (resp.data if resp else None) or {}
        block = data.get("products") or {}
        result = block.get("result") or []
        for idx, row in enumerate(result):
            if idx >= chunk_size:
                break
            row_errors = (row or {}).get("errors") or []
            if row_errors:
                # Compact a list of error dicts into one human-readable
                # string. Shopware errors carry ``code``/``detail``.
                parts: list[str] = []
                for e in row_errors[:3]:
                    if isinstance(e, dict):
                        detail = e.get("detail") or e.get("title") or e.get("code") or str(e)
                        parts.append(str(detail))
                    else:
                        parts.append(str(e))
                errs[idx] = "; ".join(parts) or "unknown error"
        return errs

    def _resolve_delivery_time_ids(self, client, prepared: list[dict]) -> None:
        """Substitute ``deliveryTime`` strings with ``deliveryTimeId`` uuids
        in-place across a batch of prepared payloads.

        The canonical payload carries the free-form string
        ("10-15 Tage") so canonical stays I/O-free; this helper resolves
        each distinct string to its Shopware ``delivery_time`` uuid once
        per batch via ``get_or_create_delivery_time``. Same session as
        the bulk push so a single OAuth handshake covers both.
        """
        from ecommerce_integrations.shopware6.export.product_mapper import (
            get_or_create_delivery_time,
        )
        cache: dict[str, str] = {}
        for p in prepared:
            name = (p.pop("deliveryTime", None) or "").strip()
            if not name:
                continue
            dt_id = cache.get(name)
            if dt_id is None:
                dt_id = get_or_create_delivery_time(client, name) or ""
                cache[name] = dt_id
            if dt_id:
                p["deliveryTimeId"] = dt_id

    def _resolve_unit_ids(self, client, prepared: list[dict]) -> None:
        """Substitute ``grundpreisUnit`` strings with ``unitId`` uuids
        in-place across a batch of prepared payloads.

        Same pattern as :meth:`_resolve_delivery_time_ids` — canonical
        carries the free-form Grundpreis unit label ("m²" etc.) so it
        stays I/O-free; this resolves each distinct label to its
        Shopware ``unit`` uuid once per batch via ``get_or_create_unit``.
        """
        from ecommerce_integrations.shopware6.export.product_mapper import (
            get_or_create_unit,
        )
        cache: dict[str, str] = {}
        for p in prepared:
            name = (p.pop("grundpreisUnit", None) or "").strip()
            if not name:
                continue
            unit_id = cache.get(name)
            if unit_id is None:
                unit_id = get_or_create_unit(client, name) or ""
                cache[name] = unit_id
            if unit_id:
                p["unitId"] = unit_id

    def _prepare_upsert_payload(
        self,
        *,
        external_id: str | None,
        payload: dict,
        target_sales_channels: list[str],
    ) -> dict[str, Any]:
        """Normalise an outgoing product payload for the sync endpoint.

        - Sets ``id`` on update. When ``external_id`` is omitted we
          leave id-generation to Shopware; the response will surface
          the assigned id.
        - Injects ``visibilities`` from ``target_sales_channels`` so
          Product Sync's per-channel decision wins over whatever is
          currently on the product.
        - Normalises ``prices[i].quantityStart`` (the JTL edge case —
          quantityStart=0 was tolerated pre-6.7 but rejects now).
        """
        out: dict[str, Any] = dict(payload or {})
        if external_id:
            out["id"] = external_id
        else:
            # Pre-generate the id on CREATE so the caller can read it
            # back from the prepared payload — Shopware's
            # ``/_action/sync`` endpoint returns a sparse response that
            # does NOT echo new ids, so without this the orchestrator
            # records the create as "no external_id from backend" and
            # leaves the Ecommerce Item mapping unset (forcing the next
            # sync to try the create again, which then collides with
            # the now-existing product).
            import uuid as _uuid
            out["id"] = _uuid.uuid4().hex

        # Visibilities — only set when caller actually passed channels.
        # Empty list means "no opinion", not "remove all visibilities".
        #
        # Critical: only set on CREATE (no external_id). On UPDATE the
        # product already has a row in ``product_visibility`` for the
        # target channel; re-sending that row through ``/api/_action/sync``
        # triggers a fresh INSERT (the bulk endpoint does not upsert
        # m2m rows by natural key, even with an explicit id supplied),
        # which trips
        # ``1062 Duplicate entry … uniq.product_id__sales_channel_id``.
        # Because /sync is atomic per call, ONE collision aborts the
        # entire 25-item batch — so a single re-sync run can land
        # every batch in FailedJobRegistry.
        #
        # Visibility *changes* (channel added/removed for an item) are
        # handled out-of-band by the orchestrator's Phase-C
        # ``reconcile_product_visibilities`` call (plus the Smart
        # Collection / Catalog Mirror channel-assignment helpers for
        # their own layers), not the bulk upsert — so dropping them
        # here on UPDATE is safe.
        if external_id:
            # Update path: strip any inherited visibilities (the
            # canonical payload builder sets one row per target
            # channel by default — see ``engine/payload.py``). Re-
            # sending those triggers the unique-key collision
            # described above.
            out.pop("visibilities", None)
        elif target_sales_channels:
            # Create path: replace any inherited visibilities with the
            # caller's authoritative target_sales_channels list so the
            # new product is born with the right channel set.
            out["visibilities"] = [
                {
                    "salesChannelId": sc_id,
                    "visibility": _VISIBILITY_ALL,
                }
                for sc_id in target_sales_channels
                if sc_id
            ]

        # Edge-case from JTL repo: quantityStart < 1 is rejected by
        # Shopware ≥6.7. Normalise upward instead of dropping the row,
        # because dropping it would change pricing semantics; bumping
        # to 1 keeps the price tier in place.
        prices = out.get("prices")
        if isinstance(prices, list):
            for tier in prices:
                if not isinstance(tier, dict):
                    continue
                qs = tier.get("quantityStart")
                try:
                    if qs is None or float(qs) < 1:
                        tier["quantityStart"] = 1
                except (TypeError, ValueError):
                    tier["quantityStart"] = 1
        return out

    def _upload_images_impl(
        self,
        client,
        *,
        external_id: str,
        image_urls: list[str],
        names: dict | None = None,
    ) -> dict:
        """Inner image-upload — runs under ``temp_shopware_session``.

        ``names`` maps an image URL to ``{"file", "alt"}`` from the Sync's
        image templates: new media are uploaded under that file name,
        already pushed media are renamed in place.

        Returns ``{uploaded, failed, skipped, media_map}``. ``media_map``
        is ``{erp_basename: shopware_media_uuid}`` for successful uploads,
        which the orchestrator persists on ``Ecommerce Item.
        pushed_image_map`` so the next preview can short-circuit the
        image diff.
        """
        import uuid

        counters = {"uploaded": 0, "failed": 0, "skipped": 0, "media_map": {}}
        if not external_id or not image_urls:
            return counters

        # Use the library's own ``request_post`` with
        # ``additional_query_params``. The earlier "bypass the SDK
        # and hit session.post directly" workaround broke OAuth: the
        # SDK injects the Bearer token through an authlib auth
        # handler that's bound to its request methods, not to the
        # underlying httpx session. Direct ``session.post()`` calls
        # therefore went out without ``Authorization`` and Shopware
        # rejected every upload with 401 — silently, because the
        # adapter only counted the failures. ``additional_query_params``
        # lets us send the required ``fileName`` / ``extension`` query
        # string without dropping out of the auth-aware code path.

        # Resolve the Product Media folder once per batch. Without an
        # explicit ``mediaFolderId`` the created media entity lands in
        # Shopware's "Unsorted" bucket, which the admin UI then surfaces
        # under a generic root instead of the product-media section
        # (and breaks thumbnail-config / file-rules that hang off the
        # folder). ``_resolve_product_media_folder_id`` returns the
        # default Shopware-shipped "Product Media" folder id or — if
        # the operator renamed/removed it — falls back to None so we
        # stay backwards-compatible with the legacy behaviour.
        media_folder_id = _resolve_product_media_folder_id(client)

        new_media_ids: list[str] = []
        for url in image_urls:
            url = (url or "").strip()
            if not url:
                counters["skipped"] += 1
                continue
            # 0. Content-addressed reuse. The deterministic media id is
            #    derived from the ERP basename, which carries frappe's
            #    content-hash suffix — same id ⟺ same bytes. Re-pushes
            #    therefore upsert the SAME media entity in place
            #    (deterministic-UUID contract) instead of colliding
            #    with Shopware's unique-fileName constraint. A
            #    fileName search remains as fallback for media created
            #    before this scheme (random uuid4 ids).
            from ecommerce_integrations.shopware6.export.utils import (
                generate_uuid as _gen_uuid,
            )
            _tail = url.rsplit("/", 1)[-1]
            _bn = (_tail.split("?", 1)[0]).lower()
            _stem = (_tail.rsplit(".", 1)[0] if "." in _tail else _tail) or "image"
            # Basenames are unique only under Frappe's /files/ folder; other
            # URLs (/file/<doc>/x.jpg, external hosts) key on the full URL so
            # two items' "main.jpg" never share one media entity.
            _key = _bn if "/files/" in url and "/file/" not in url else url.split("?", 1)[0].lower()
            _det_id = _gen_uuid(f"psync_media_{_key}")
            _reused = _reused_name = None
            try:
                _hit = client.request_post("search/media", payload={
                    "filter": [
                        {"type": "equals", "field": "id", "value": _det_id},
                    ],
                    "includes": {"media": ["id", "fileName"]},
                    "limit": 1,
                })
                # A media entity without fileName has no file (an earlier
                # upload failed) — re-upload into the same id instead.
                _rows = [r for r in (_hit.data or []) if r.get("fileName")]
                _reused = _rows[0]["id"] if _rows else None
                _reused_name = _rows[0].get("fileName") if _rows else None
            except Exception:  # noqa: BLE001
                _reused = None
            if not _reused:
                # Legacy fallback: media created before the
                # deterministic-id scheme (random uuid4). Scoped to
                # THIS product via the productMedia association — a
                # global fileName match could adopt an unrelated
                # product's image when the stem is generic
                # ("bild1.jpg" without frappe's content-hash suffix).
                try:
                    _hit = client.request_post("search/media", payload={
                        "filter": [
                            {"type": "equals", "field": "fileName", "value": _stem},
                            {
                                "type": "equals",
                                "field": "productMedia.productId",
                                "value": external_id,
                            },
                        ],
                        "includes": {"media": ["id", "fileName"]},
                        "limit": 1,
                    })
                    _rows = _hit.data or []
                    _reused = _rows[0]["id"] if _rows else None
                    _reused_name = _stem
                except Exception:  # noqa: BLE001
                    _reused = None
            _want = (names or {}).get(url) or {}
            if _reused:
                if _want:
                    _apply_media_name(client, _reused, _reused_name, _want)
                counters["uploaded"] += 1
                new_media_ids.append(_reused)
                if _bn:
                    counters["media_map"][_bn] = _reused
                continue

            # 1. Create empty Media record with the deterministic id
            #    (with media folder so it lands in the right Admin UI
            #    section + inherits thumbnail config).
            media_id = _det_id
            media_row: dict = {"id": media_id}
            if media_folder_id:
                media_row["mediaFolderId"] = media_folder_id
            if _want.get("alt"):
                media_row["alt"] = media_row["title"] = _want["alt"]
            try:
                client.request_post("_action/sync", payload={
                    "media": {
                        "entity": "media",
                        "action": "upsert",
                        "payload": [media_row],
                    },
                })
            except Exception:  # noqa: BLE001
                counters["failed"] += 1
                continue

            # 2. Trigger Shopware to fetch the URL into that media slot.
            #    File-name + extension are query params; Shopware
            #    persists them as the storage filename.
            tail = url.rsplit("/", 1)[-1]
            if "." in tail:
                stem, ext = tail.rsplit(".", 1)
                ext = ext.split("?")[0].lower() or "jpg"
            else:
                stem, ext = tail or "image", "jpg"
            stem = _want.get("file") or stem
            uploaded_ok = False
            try:
                client.request_post(
                    f"_action/media/{media_id}/upload",
                    payload={"url": _quote_url(url)},
                    additional_query_params={
                        "fileName": stem,
                        "extension": ext,
                    },
                )
                uploaded_ok = True
            except Exception as exc:  # noqa: BLE001
                # Bytes fallback — required when Shopware can't fetch
                # the URL itself (private host, ``CONTENT__MEDIA_ILLEGAL_URL``
                # from its url-allowlist, slow upstream, etc.). The
                # operator opts in via
                # ``Ecommerce Product Sync.image_strategy = 'url_with_bytes_fallback'``;
                # we treat that as "any error from the URL-fetch path
                # → try sending the bytes directly". A pure URL-only
                # strategy lets uploads silently fail with the failure
                # counter incrementing while the run reports overall
                # success — products end up with ``media=0`` and the
                # operator only spots it on storefront inspection.
                msg = str(exc)
                # Duplicate fileName: another media entity (legacy
                # random-id upload, admin upload) already owns the
                # stem. Retry once with an id-suffixed name — content
                # is identical anyway (hash-suffixed ERP basenames),
                # we just need a slot Shopware accepts.
                if "DUPLICATED_FILE_NAME" in msg or "duplicat" in msg.lower():
                    try:
                        client.request_post(
                            f"_action/media/{media_id}/upload",
                            payload={"url": _quote_url(url)},
                            additional_query_params={
                                "fileName": f"{stem}-{media_id[:8]}",
                                "extension": ext,
                            },
                        )
                        uploaded_ok = True
                    except Exception:  # noqa: BLE001
                        pass
                if uploaded_ok:
                    file_bytes, mime_type = (None, None)
                else:
                    try:
                        file_bytes, mime_type = _fetch_local_file_bytes(url)
                    except Exception:  # noqa: BLE001
                        file_bytes, mime_type = (None, None)
                if file_bytes:
                    try:
                        client.request_post(
                            f"_action/media/{media_id}/upload",
                            payload=file_bytes,
                            content_type=mime_type or "image/jpeg",
                            additional_query_params={
                                "fileName": stem,
                                "extension": ext,
                            },
                        )
                        uploaded_ok = True
                    except Exception as exc2:  # noqa: BLE001
                        try:
                            import frappe as _f
                            _f.logger("product_sync.shopware").warning(
                                f"image bytes-upload failed for "
                                f"{external_id} {stem}.{ext}: "
                                f"url-err={msg[:120]} bytes-err={str(exc2)[:120]}"
                            )
                        except Exception:  # noqa: BLE001
                            pass
                elif not uploaded_ok:
                    try:
                        import frappe as _f
                        _f.logger("product_sync.shopware").warning(
                            f"image url-upload failed and bytes unavailable "
                            f"for {external_id} {stem}.{ext}: {msg[:200]}"
                        )
                    except Exception:  # noqa: BLE001
                        pass

            if uploaded_ok:
                counters["uploaded"] += 1
                new_media_ids.append(media_id)
                erp_basename = (
                    url.rstrip("/").rsplit("/", 1)[-1]
                    .split("?", 1)[0].lower()
                )
                if erp_basename:
                    counters["media_map"][erp_basename] = media_id
            else:
                counters["failed"] += 1

        # 3. Link new media records to the product. We append rather
        #    than replace — Shopware's POST semantics on product_media
        #    are upsert-by-(productId,mediaId). Supply deterministic
        #    ``id`` on each row so we have something to point at when
        #    we patch ``product.coverId`` below.
        if new_media_ids:
            import hashlib as _hl
            pm_rows = [
                {
                    "id": _hl.md5(f"pm::{external_id}::{mid}".encode()).hexdigest(),
                    "productId": external_id,
                    "mediaId": mid,
                    "position": idx,
                }
                for idx, mid in enumerate(new_media_ids)
            ]
            try:
                client.request_post("_action/sync", payload={
                    "pm": {
                        "entity": "product_media",
                        "action": "upsert",
                        "payload": pm_rows,
                    },
                })
            except Exception:  # noqa: BLE001
                # Not linked → report as failed and drop the map, so the
                # caller neither reconciles (which would unlink the live
                # gallery) nor records these images as pushed.
                pm_rows = []
                counters["failed"] += len(new_media_ids)
                counters["uploaded"] = 0
                counters["media_map"] = {}

            # 4. Set the first product_media as cover if the product
            #    doesn't already have one. Without ``coverId`` set, the
            #    Store API returns ``cover: null`` and the storefront
            #    falls back to a placeholder — uploaded media exist but
            #    don't display. We check current cover first so a
            #    re-sync doesn't churn an operator's manual cover pick.
            if pm_rows:
                try:
                    cur = client.request_post("search/product", payload={
                        "filter": [{"type": "equals", "field": "id", "value": external_id}],
                        "includes": {"product": ["coverId"]},
                        "limit": 1,
                    })
                    has_cover = bool(
                        ((cur.data or [{}])[0]).get("coverId")
                    )
                except Exception:  # noqa: BLE001
                    has_cover = False
                if not has_cover:
                    try:
                        client.request_patch(
                            f"product/{external_id}",
                            payload={"coverId": pm_rows[0]["id"]},
                        )
                    except Exception:  # noqa: BLE001
                        pass

        return counters

    def _reconcile_media_impl(
        self,
        client,
        *,
        external_id: str,
        keep_media_ids: list[str],
    ) -> dict:
        counters = {"deleted": 0, "kept": 0, "failed": 0, "cover_set": 0, "folder_set": 0}
        if not external_id:
            return counters
        keep_order: list[str] = [m for m in keep_media_ids if m]
        keep_media_ids = set(keep_order)

        # Pull live media + current cover + each media's folder so we
        # can (a) repoint cover to a survivor when the prior cover gets
        # deleted, (b) ensure a cover exists at all (re-syncs where
        # uploads were short-circuited never reached the cover-set
        # branch in ``_upload_images_impl``), and (c) move media into
        # the Product Media folder when they were created without one
        # (older sync runs predate the folder fix).
        r = client.request_post("search/product", payload={
            "filter": [{"type": "equals", "field": "id", "value": external_id}],
            "associations": {
                "media": {"associations": {"media": {}}},
            },
            "includes": {
                "product": ["coverId", "media"],
                "product_media": ["id", "mediaId", "media"],
                "media": ["id", "mediaFolderId"],
            },
            "limit": 1,
        })
        product = ((r.data or [{}])[0]) or {}
        cur_cover = product.get("coverId")
        live_pm = product.get("media") or []

        to_delete: list[str] = []
        kept_pm: list[str] = []
        pm_by_media: dict[str, str] = {}
        media_missing_folder: list[str] = []
        for pm in live_pm:
            m = pm.get("media") or {}
            mid = m.get("id")
            pm_id = pm.get("id")
            if not pm_id or not mid:
                continue
            if mid in keep_media_ids:
                if mid in pm_by_media:
                    # A second product_media row pointing at an already-kept
                    # media — a duplicate gallery link (happens when an older
                    # legacy link and a newer deterministic-id link coexist for
                    # the same media). The storefront renders it twice, so drop
                    # the extra and keep the first.
                    to_delete.append(pm_id)
                    continue
                kept_pm.append(pm_id)
                pm_by_media[mid] = pm_id
                if not m.get("mediaFolderId"):
                    media_missing_folder.append(mid)
            else:
                to_delete.append(pm_id)

        counters["kept"] = len(kept_pm)

        # Only unlink when every wanted media is really on the product;
        # otherwise a failed link/upload would leave an empty gallery.
        if keep_media_ids - set(pm_by_media):
            counters["failed"] = len(keep_media_ids - set(pm_by_media))
            return counters

        if to_delete:
            try:
                client.request_post("_action/sync", payload={
                    "del": {
                        "entity": "product_media",
                        "action": "delete",
                        "payload": [{"id": pmid} for pmid in to_delete],
                    },
                })
                counters["deleted"] = len(to_delete)
            except Exception:  # noqa: BLE001
                counters["failed"] = len(to_delete)

        # Gallery order: renumber ``product_media.position`` to follow
        # the caller's keep order (= canonical order: Item.image first,
        # then attachments in File-creation order). Without this the
        # storefront sequence is whatever historical uploads produced —
        # application shots before the product shot, colliding
        # positions across runs, etc.
        ordered_pm = [pm_by_media[mid] for mid in keep_order if mid in pm_by_media]
        if ordered_pm:
            try:
                client.request_post("_action/sync", payload={
                    "pos": {
                        "entity": "product_media",
                        "action": "upsert",
                        "payload": [
                            {"id": pm_id, "position": idx}
                            for idx, pm_id in enumerate(ordered_pm)
                        ],
                    },
                })
            except Exception:  # noqa: BLE001
                pass

        # Cover: always point at the FIRST keep entry (= the canonical
        # primary, Item.image). The previous "only when dangling"
        # behaviour left stale covers in place whenever the operator
        # replaced the hero image — Store API kept serving the old
        # application shot.
        want_cover = ordered_pm[0] if ordered_pm else (kept_pm[0] if kept_pm else None)
        if want_cover and cur_cover != want_cover:
            try:
                client.request_patch(
                    f"product/{external_id}",
                    payload={"coverId": want_cover},
                )
                counters["cover_set"] = 1
            except Exception:  # noqa: BLE001
                pass

        # Folder retrofit: media records created by older sync runs
        # have ``mediaFolderId=None`` and land in Shopware's
        # "Unsorted" bucket — which suppresses thumbnail generation
        # for that product. Move them into the Product Media folder.
        if media_missing_folder:
            folder_id = _resolve_product_media_folder_id(client)
            if folder_id:
                try:
                    client.request_post("_action/sync", payload={
                        "mv": {
                            "entity": "media",
                            "action": "upsert",
                            "payload": [
                                {"id": mid, "mediaFolderId": folder_id}
                                for mid in media_missing_folder
                            ],
                        },
                    })
                    counters["folder_set"] = len(media_missing_folder)
                except Exception:  # noqa: BLE001
                    pass

        return counters

    def _reconcile_properties_impl(
        self,
        client,
        *,
        external_id: str,
        keep_option_ids: set[str],
        managed_groups: set[str] | None = None,
    ) -> dict:
        counters = {"deleted": 0, "kept": 0, "failed": 0}
        if not external_id or not managed_groups:
            return counters

        # Read live product.properties — each entry is a
        # property_group_option row; ``id`` is the option UUID. The
        # mapping table is ``product_property`` keyed by
        # ``(productId, propertyGroupOptionId)``.
        r = client.request_post(
            "search/product",
            payload={
                "filter": [{"type": "equals", "field": "id", "value": external_id}],
                "associations": {"properties": {"associations": {"group": {}}}},
                "includes": {
                    "product": ["id", "properties"],
                    "property_group_option": ["id", "group"],
                    "property_group": ["name"],
                },
                "limit": 1,
            },
        )
        product = (r.data or [None])[0] or {}
        live = [p for p in (product.get("properties") or []) if p.get("id")]
        live_options = [p["id"] for p in live]

        def _group(p):
            g = p.get("group") or {}
            return ((g.get("name") or (g.get("translated") or {}).get("name") or "")).strip().casefold()

        to_delete = [
            p["id"] for p in live
            if p["id"] not in keep_option_ids and _group(p) in managed_groups
        ]
        counters["kept"] = len(live_options) - len(to_delete)

        if to_delete:
            try:
                client.request_post(
                    "_action/sync",
                    payload={
                        "del": {
                            "entity": "product_property",
                            "action": "delete",
                            "payload": [
                                {"productId": external_id, "optionId": oid}
                                for oid in to_delete
                            ],
                        },
                    },
                )
                counters["deleted"] = len(to_delete)
            except Exception:  # noqa: BLE001
                counters["failed"] = len(to_delete)

        return counters

    def _reconcile_visibilities_impl(
        self,
        client,
        *,
        external_id: str,
        entries: list[dict],
        allow_empty: bool = False,
    ) -> dict:
        counters = {"created": 0, "updated": 0, "deleted": 0}
        if not external_id or (not entries and not allow_empty):
            return counters

        r = client.request_post("search/product", payload={
            "filter": [{"type": "equals", "field": "id", "value": external_id}],
            "associations": {"visibilities": {}},
            "includes": {
                "product": ["id", "visibilities"],
                "product_visibility": ["id", "salesChannelId", "visibility"],
            },
            "limit": 1,
        })
        product = ((r.data or [{}])[0]) or {}
        live: dict[str, dict] = {}
        for vis in product.get("visibilities") or []:
            if isinstance(vis, dict) and vis.get("salesChannelId") and vis.get("id"):
                live[vis["salesChannelId"]] = vis

        wanted: dict[str, int] = {}
        for e in entries:
            sc_id = (e.get("channel_id") or "").strip()
            if sc_id:
                wanted[sc_id] = int(e.get("visibility") or _VISIBILITY_ALL)

        import hashlib as _hl
        to_upsert: list[dict] = []
        for sc_id, vis_level in wanted.items():
            cur = live.get(sc_id)
            if cur is None:
                # Deterministic id keyed on (product, channel) so a
                # re-run upserts in place instead of colliding with the
                # unique key.
                to_upsert.append({
                    "id": _hl.md5(f"pv::{external_id}::{sc_id}".encode()).hexdigest(),
                    "productId": external_id,
                    "salesChannelId": sc_id,
                    "visibility": vis_level,
                })
                counters["created"] += 1
            elif int(cur.get("visibility") or 0) != vis_level:
                # Existing row: reuse ITS id — a fresh deterministic id
                # for the same (product, channel) pair would violate
                # the unique key.
                to_upsert.append({"id": cur["id"], "visibility": vis_level})
                counters["updated"] += 1

        to_delete = [
            v["id"] for sc_id, v in live.items() if sc_id not in wanted
        ]

        if to_upsert:
            client.request_post("_action/sync", payload={
                "vis": {
                    "entity": "product_visibility",
                    "action": "upsert",
                    "payload": to_upsert,
                },
            })
        if to_delete:
            client.request_post("_action/sync", payload={
                "visdel": {
                    "entity": "product_visibility",
                    "action": "delete",
                    "payload": [{"id": vid} for vid in to_delete],
                },
            })
            counters["deleted"] = len(to_delete)
        return counters

    def _push_variant_options_impl(
        self,
        client,
        *,
        external_id: str,
        attribute_values: list[dict],
    ) -> dict:
        from ecommerce_integrations.shopware6.export.property_handler import (
            get_or_create_property_group,
            get_or_create_variant_option,
        )

        counters = {
            "set": 0, "failed": 0, "skipped": 0, "option_ids": [],
        }
        if not external_id or not attribute_values:
            return counters

        option_ids: list[str] = []
        for av in attribute_values:
            name = (av.get("name") or "").strip()
            value = av.get("value")
            value = str(value).strip() if value is not None else ""
            if not name or not value:
                counters["skipped"] += 1
                continue
            try:
                group_id = get_or_create_property_group(client, name)
                if not group_id:
                    counters["failed"] += 1
                    continue
                opt_id = get_or_create_variant_option(
                    client, group_id, name, value,
                )
                if not opt_id:
                    counters["failed"] += 1
                    continue
                option_ids.append(opt_id)
            except Exception:  # noqa: BLE001
                counters["failed"] += 1

        if option_ids:
            try:
                client.request_patch(
                    f"product/{external_id}",
                    payload={"options": [{"id": oid} for oid in option_ids]},
                )
                counters["set"] = len(option_ids)
            except Exception:  # noqa: BLE001
                counters["failed"] += len(option_ids)

        counters["option_ids"] = option_ids
        return counters

    def _push_template_configurator_impl(
        self,
        client,
        *,
        external_id: str,
        option_ids: list[str],
    ) -> dict:
        import hashlib as _hl
        counters = {"set": 0, "failed": 0}
        if not external_id or not option_ids:
            return counters
        rows = [
            {
                "id": _hl.md5(f"cs::{external_id}::{oid}".encode()).hexdigest(),
                "productId": external_id,
                "optionId": oid,
            }
            for oid in option_ids
        ]
        try:
            # Settings of removed variants would stay as dead options.
            existing = client.request_post("search/product-configurator-setting", payload={
                "limit": 500,
                "filter": [{"type": "equals", "field": "productId", "value": external_id}],
                "includes": {"product_configurator_setting": ["id"]},
            })
            keep = {r["id"] for r in rows}
            stale = [
                {"id": r["id"]} for r in ((existing.data if existing else None) or [])
                if r.get("id") not in keep
            ]
            ops = {"cs": {
                "entity": "product_configurator_setting",
                "action": "upsert",
                "payload": rows,
            }}
            if stale:
                # Delete first: a row with another id may hold the same
                # (product, option) pair and block the upsert.
                ops = {"cs_del": {
                    "entity": "product_configurator_setting",
                    "action": "delete",
                    "payload": stale,
                }, **ops}
            client.request_post("_action/sync", payload=ops)
            counters["set"] = len(rows)
        except Exception:  # noqa: BLE001
            counters["failed"] = len(rows)
        return counters

    def _push_properties_impl(
        self,
        client,
        *,
        external_id: str,
        properties: list[dict],
    ) -> dict:
        """Inner property-sync — runs under ``temp_shopware_session``.

        Reuses the existing ``shopware6.export.property_handler``
        helpers (``get_or_create_property_group`` /
        ``get_or_create_property_option``) so we share their cache +
        idempotent-by-id semantics. After resolving all option ids,
        we PATCH the product with ``properties: [{id: opt}, ...]``
        which Shopware treats as a full set-replace on the m2m link.

        Returns ``{linked, failed, skipped}``. Failures inside the
        helpers are swallowed (they log + return None); we only count
        the option-resolution and the final PATCH outcomes.
        """
        from ecommerce_integrations.shopware6.export.property_handler import (
            get_or_create_property_group,
            get_or_create_property_option,
        )

        counters = {"linked": 0, "failed": 0, "skipped": 0}
        if not external_id or not properties:
            return counters

        option_ids: list[str] = []
        for p in properties:
            name = (p.get("name") or "").strip()
            value = p.get("value")
            value = str(value).strip() if value is not None else ""
            if not name or not value:
                counters["skipped"] += 1
                continue
            try:
                group_id = get_or_create_property_group(client, name)
                if not group_id:
                    counters["failed"] += 1
                    continue
                opt_id = get_or_create_property_option(
                    client, group_id, name, value,
                )
                if not opt_id:
                    counters["failed"] += 1
                    continue
                option_ids.append(opt_id)
            except Exception:  # noqa: BLE001
                counters["failed"] += 1

        if option_ids:
            # ``properties`` is the m2m to property_group_option. PATCH
            # with the full id list = full replace, which is what we
            # want — the canonical Item row is the source of truth.
            try:
                client.request_patch(
                    f"product/{external_id}",
                    payload={"properties": [{"id": oid} for oid in option_ids]},
                )
                counters["linked"] = len(option_ids)
            except Exception:  # noqa: BLE001
                counters["failed"] += len(option_ids)

        return counters

    def _deactivate_impl(self, client, external_id: str) -> None:
        sync_payload = {
            "products": {
                "entity": "product",
                "action": "upsert",
                "payload": [{"id": external_id, "active": False}],
            },
        }
        try:
            client.request_post("_action/sync", payload=sync_payload)
        except Exception as e:
            raise AdapterError(
                f"Shopware product deactivate failed: {e}",
            ) from e

    def _delete_impl(self, client, external_id: str) -> None:
        sync_payload = {
            "products": {
                "entity": "product",
                "action": "delete",
                "payload": [{"id": external_id}],
            },
        }
        try:
            client.request_post("_action/sync", payload=sync_payload)
        except Exception as e:
            # 404 = already gone; idempotent per the ABC contract.
            if "404" in str(e):
                return
            raise AdapterError(
                f"Shopware product delete failed: {e}",
            ) from e

    def _find_matching_impl(
        self,
        client,
        *,
        sku: str | None,
        ean: str | None,
        name: str | None,
    ) -> list[ProductMatch]:
        if not (sku or ean or name):
            return []

        matches: list[ProductMatch] = []
        seen: set[str] = set()

        # SKU is the strongest signal: 1.0. Exact match on
        # ``productNumber`` (Shopware's name for SKU).
        if sku:
            for m in self._run_match_query(
                client,
                field="productNumber",
                value=sku,
                score=1.0,
            ):
                if m.external_id not in seen:
                    seen.add(m.external_id)
                    matches.append(m)

        # EAN second: 0.8. Different products legitimately share an EAN
        # (re-issued barcodes, multi-pack vs single) so we soft-rank
        # below the SKU hit.
        if ean:
            for m in self._run_match_query(
                client,
                field="ean",
                value=ean,
                score=0.8,
            ):
                if m.external_id not in seen:
                    seen.add(m.external_id)
                    matches.append(m)

        # Name last: 0.5. Exact match only (fuzzy would invite
        # adoption mistakes — operator clicks "match" on the wrong
        # item, ERP and backend are now welded together permanently).
        if name:
            for m in self._run_match_query(
                client,
                field="name",
                value=name,
                score=0.5,
            ):
                if m.external_id not in seen:
                    seen.add(m.external_id)
                    matches.append(m)

        # Already cap-limited per query; sort by score desc for the UI.
        matches.sort(key=lambda mm: mm.score, reverse=True)
        return matches[:_MATCH_LIMIT]

    def _find_matching_bulk_impl(
        self,
        client,
        *,
        skus: list[str] | None,
        eans: list[str] | None,
    ) -> dict[str, ProductMatch]:
        # Batched ``equalsAny`` lookup. Shopware's filter limit on
        # ``equalsAny`` lists is generous (well into the thousands), but
        # we chunk at the same page size we use for fetch so we don't
        # have one outlier endpoint defining the API ergonomics.
        out: dict[str, ProductMatch] = {}

        def _batch(field: str, values: list[str], score: float) -> None:
            # Dedupe + drop blanks before chunking so we don't waste a
            # whole page on noise.
            seen: set[str] = set()
            cleaned: list[str] = []
            for v in values:
                v = (v or "").strip()
                if v and v not in seen:
                    seen.add(v)
                    cleaned.append(v)
            for i in range(0, len(cleaned), _FETCH_PAGE_SIZE):
                chunk = cleaned[i : i + _FETCH_PAGE_SIZE]
                criteria = {
                    "limit": _FETCH_PAGE_SIZE,
                    "filter": [
                        {"type": "equalsAny", "field": field, "value": chunk},
                    ],
                    "includes": {
                        "product": ["id", "productNumber", "ean", "name"],
                    },
                }
                try:
                    resp = client.request_post(
                        "search/product", payload=criteria,
                    )
                except Exception as e:
                    raise AdapterError(
                        f"Shopware bulk match search failed "
                        f"({field}, chunk size {len(chunk)}): {e}",
                    ) from e
                for row in (resp.data if resp else None) or []:
                    attrs = row.get("attributes") or {}
                    merged = {
                        **attrs,
                        **{k: v for k, v in row.items() if k != "attributes"},
                    }
                    ext_id = merged.get("id")
                    if not ext_id:
                        continue
                    key = merged.get(field)
                    if not key:
                        continue
                    # SKU wins over EAN if both lookups happen to hit
                    # the same product through different keys.
                    if key in out and field == "ean":
                        continue
                    out[str(key)] = ProductMatch(
                        external_id=ext_id,
                        sku=merged.get("productNumber") or None,
                        name=merged.get("name") or "",
                        score=score,
                    )

        if skus:
            _batch("productNumber", skus, score=1.0)
        if eans:
            _batch("ean", eans, score=0.8)
        return out

    def _run_match_query(
        self,
        client,
        *,
        field: str,
        value: str,
        score: float,
    ) -> list[ProductMatch]:
        criteria = {
            "limit": _MATCH_LIMIT,
            "filter": [
                {"type": "equals", "field": field, "value": value},
            ],
            "includes": {
                "product": ["id", "productNumber", "name"],
            },
        }
        try:
            resp = client.request_post(
                "search/product", payload=criteria,
            )
        except Exception as e:
            raise AdapterError(
                f"Shopware product match search failed ({field}={value!r}): {e}",
            ) from e

        out: list[ProductMatch] = []
        for row in (resp.data if resp else None) or []:
            attrs = row.get("attributes") or {}
            merged = {**attrs, **{k: v for k, v in row.items() if k != "attributes"}}
            ext_id = merged.get("id")
            if not ext_id:
                continue
            out.append(
                ProductMatch(
                    external_id=ext_id,
                    sku=merged.get("productNumber") or None,
                    name=merged.get("name") or "",
                    score=score,
                ),
            )
        return out

    def _merge_attrs(self, product: dict[str, Any]) -> dict[str, Any]:
        attrs = product.get("attributes") or {}
        return {**attrs, **{k: v for k, v in product.items() if k != "attributes"}}

    def _live_properties(self, merged: dict[str, Any]) -> dict[str, Any]:
        # Brand lives on the expanded ``manufacturer`` association,
        # not in the ``properties`` array. The fetch criteria above
        # explicitly includes ``manufacturer`` so the name is reachable
        # here; without it brand would be "" and 100 % of items would
        # report a brand-drift on every preview.
        attrs_list: list[dict[str, str]] = []
        for prop in merged.get("properties") or []:
            if not isinstance(prop, dict):
                continue
            group = prop.get("group") or {}
            group_name = (
                group.get("name") if isinstance(group, dict) else None
            )
            value = prop.get("name") or prop.get("translated", {}).get("name")
            if group_name and value:
                attrs_list.append({
                    "name": _ns(group_name),
                    "value": _ns(value),
                })
        attrs_list.sort(key=lambda d: (d["name"], d["value"]))

        # Pull brand from ``manufacturer.name`` (or translated.name as a
        # fallback for non-default locales). Shopware's ``manufacturer``
        # association maps to ERPNext's ``Item.brand`` — Shopware has no
        # separate Brand concept, so the manufacturer is the brand.
        # ``properties.manufacturer`` stays empty to match what the
        # canonical builder emits from ``Item.manufacturer`` (a
        # separate, usually-empty Item field).
        mfr = merged.get("manufacturer") or {}
        brand_name = ""
        if isinstance(mfr, dict):
            brand_name = (
                mfr.get("name")
                or (mfr.get("translated") or {}).get("name")
                or ""
            )

        return {
            "brand": _ns(brand_name),
            "manufacturer": "",
            "attributes": attrs_list,
            # Shopware ``properties`` are the ecommerce_properties from
            # ERPNext.  Sorted identically to the canonical builder so
            # the hash comparison picks up adds/removes/value changes.
            "ecommerce_properties": attrs_list,
        }

    def _live_seo(self, merged: dict[str, Any]) -> dict[str, Any]:
        return {
            # ``seo_url`` lives on a separate entity; not expanded here.
            # Phase 5 picks this up once the export side actually ships
            # slugs.
            "slug": "",
            "meta_title": _ns(merged.get("metaTitle")),
            "meta_description": _ns(merged.get("metaDescription")),
        }


# ─── Module-level helpers ────────────────────────────────────────────


_PRODUCT_MEDIA_FOLDER_ID_CACHE: dict[str, str | None] = {}


def _apply_media_name(client, media_id: str, current: str | None, want: dict) -> None:
    """Rename an already pushed media file and set alt/title (best effort).

    A rename changes the public media URL; Shopware keeps no redirect.
    Duplicate names across products get the media id appended.
    """
    if want.get("alt"):
        try:
            client.request_patch(f"media/{media_id}", payload={"alt": want["alt"], "title": want["alt"]})
        except Exception:  # noqa: BLE001
            pass
    name = want.get("file")
    if not name or current in (name, f"{name}-{media_id[:8]}"):
        return
    for candidate in (name, f"{name}-{media_id[:8]}"):
        try:
            client.request_post(f"_action/media/{media_id}/rename", payload={"fileName": candidate})
            return
        except Exception as exc:  # noqa: BLE001
            if "duplicat" not in str(exc).lower():
                return


def _resolve_product_media_folder_id(client) -> str | None:
    """Return the Shopware ``media_folder.id`` for the product-media bucket.

    Shopware ships a default folder named "Product Media" linked to the
    ``product`` entity definition (visible in Admin → Media → Files);
    new product images should land there so they inherit the folder's
    thumbnail config and admin-UI grouping. Without ``mediaFolderId``
    on the create, the media entity lands in the unsorted root bucket.

    Lookup strategy (first hit wins, cached per-process):

    1. Folder whose ``defaultFolder.entity == 'product'`` — the
       canonical link Shopware itself uses for product uploads.
    2. Folder named ``"Product Media"`` (or its translated alias) as
       a fallback for installations where the default folder was
       renamed.
    3. ``None`` — caller skips the ``mediaFolderId`` field, matching
       the legacy behaviour so we stay backwards-compatible.
    """
    base_id = id(client)  # different client → different cache slot
    key = f"client::{base_id}"
    if key in _PRODUCT_MEDIA_FOLDER_ID_CACHE:
        return _PRODUCT_MEDIA_FOLDER_ID_CACHE[key]

    folder_id: str | None = None
    try:
        # Direct filter on the to-one association — Shopware indexes
        # ``media_folder.default_folder.entity`` so this is a single
        # row lookup, not a tablescan. Stable across Shopware versions
        # (the relation has been in place since 6.0) and storefront
        # locales (the filter targets the entity-key, not the
        # translated folder name).
        resp = client.request_post("search/media-folder", payload={
            "filter": [{
                "type": "equals",
                "field": "defaultFolder.entity",
                "value": "product",
            }],
            "limit": 1,
        })
        rows = resp.data or []
        if rows:
            folder_id = rows[0].get("id")
        if not folder_id:
            # Fallback: scan media-default-folder ourselves in case the
            # joined filter has been disabled on this install. Returns
            # the same id by a different path.
            ddf = client.request_post("search/media-default-folder", payload={
                "filter": [{"type": "equals", "field": "entity", "value": "product"}],
                "associations": {"folder": {}},
                "limit": 1,
            })
            ddf_rows = ddf.data or []
            if ddf_rows:
                folder = ddf_rows[0].get("folder") or {}
                folder_id = folder.get("id") if isinstance(folder, dict) else None
    except Exception:  # noqa: BLE001
        folder_id = None

    _PRODUCT_MEDIA_FOLDER_ID_CACHE[key] = folder_id
    return folder_id


def _fetch_local_file_bytes(url: str) -> tuple[bytes | None, str | None]:
    """Read the raw bytes of a Frappe-served file referenced by ``url``.

    Used by the bytes-fallback path of the image uploader when Shopware
    rejects the URL (private host, ``CONTENT__MEDIA_ILLEGAL_URL``,
    timeout, …). Reads from the local File DocType (private +
    public + DFP External Storage cases all surface through
    ``frappe.utils.file_manager.get_file``), so we avoid an extra
    HTTP roundtrip back to ourselves.

    Returns ``(bytes, mime_type)`` on success, ``(None, None)`` if
    the URL doesn't map to a Frappe File the orchestrator can read.
    """
    if not url:
        return (None, None)
    # Extract the file_url portion (everything from ``/files/`` or
    # ``/private/files/`` onward, or the ``/file/<hash>/<name>`` shape
    # the ERPNext custom router emits).
    import re as _re
    import mimetypes as _mt
    path = ""
    m = _re.search(r"(/files/.*|/private/files/.*|/file/[^/]+/[^/?#]+)", url)
    if m:
        path = m.group(1)
    else:
        return (None, None)

    try:
        import frappe as _f
        # Prefer the canonical lookup chain. ``get_file_data_from_hash``
        # handles ``/file/<hash>/<name>`` and ``/files/<name>``.
        file_doc = None
        if path.startswith("/file/"):
            hash_part = path.split("/", 3)[2]
            row = _f.db.get_value(
                "File", {"file_url": ("like", f"%/{hash_part}/%")},
                ["name", "file_url"], as_dict=True,
            )
            if row:
                file_doc = _f.get_doc("File", row["name"])
        if file_doc is None:
            row = _f.db.get_value(
                "File", {"file_url": path},
                ["name"], as_dict=True,
            )
            if row:
                file_doc = _f.get_doc("File", row["name"])
        if file_doc is None:
            return (None, None)
        content = file_doc.get_content()
        if isinstance(content, str):
            content = content.encode("utf-8")
        mime, _ = _mt.guess_type(file_doc.file_name or "")
        return (content, mime or "application/octet-stream")
    except Exception:  # noqa: BLE001
        return (None, None)


# Existing Shopware property groups/options keyed by normalised name,
# loaded once per run by ``adopt_existing_properties``. Lets the sync
# reuse groups and options that were created outside ERPNext (by hand,
# by another ERP, by an importer) instead of creating same-named twins
# next to them — twins split storefront filters and break plugins that
# look options up by group.
_ADOPTED: dict[str, dict] = {"groups": {}, "options": {}}


def _pkey(*parts: str) -> tuple[str, ...]:
    return tuple((p or "").strip().casefold() for p in parts)


def property_group_uuid(group_name: str) -> str:
    """Existing Shopware group id for this name, else the deterministic UUID."""
    adopted = _ADOPTED["groups"].get(_pkey(group_name))
    if adopted:
        return adopted
    from ecommerce_integrations.shopware6.export.utils import generate_uuid
    return generate_uuid(f"property_group_{group_name}")


def property_option_uuid(group_name: str, value: str, kind: str = "property") -> str:
    """UUID for a Shopware ``property_group_option`` row.

    An option that already exists in Shopware under the same group and
    value (case-insensitive) is reused. Otherwise the deterministic
    scheme of ``shopware6.export.property_handler`` applies:
    ``kind="property"`` matches ``get_or_create_property_option``
    (filterable properties), ``kind="variant"`` matches
    ``get_or_create_variant_option`` (variant configurator); the two
    produce different UUIDs so the same value can exist as both."""
    adopted = _ADOPTED["options"].get(_pkey(group_name, value))
    if adopted:
        return adopted
    from ecommerce_integrations.shopware6.export.utils import generate_uuid
    prefix = "variant_option" if kind == "variant" else "property_option"
    return generate_uuid(f"{prefix}_{group_name}_{value}")


def _remember_existing_properties(groups: list[dict], options: list[dict]) -> None:
    """Fill ``_ADOPTED`` from Shopware rows. When several groups share a
    name, the one with the deterministic id wins (rows this sync created
    earlier), otherwise the first one seen."""
    from ecommerce_integrations.shopware6.export.utils import generate_uuid
    by_name: dict[tuple, str] = {}
    group_name: dict[str, str] = {}
    for g in groups:
        gid, name = g.get("id"), (g.get("name") or "").strip()
        if not gid or not name:
            continue
        group_name[gid] = name
        key = _pkey(name)
        if key not in by_name or gid == generate_uuid(f"property_group_{name}"):
            by_name[key] = gid
    opts: dict[tuple, str] = {}
    for o in options:
        gid, value, oid = o.get("groupId"), (o.get("name") or "").strip(), o.get("id")
        name = group_name.get(gid)
        if not (oid and value and name) or by_name.get(_pkey(name)) != gid:
            continue
        opts.setdefault(_pkey(name, value), oid)
    _ADOPTED["groups"] = by_name
    _ADOPTED["options"] = opts


# Process-local "ambient" Shopware client. When set, ``_with_client``
# reuses it instead of running ``temp_shopware_session`` (which
# allocates a fresh ``Shopware6AdminAPIClientBase`` and does an OAuth
# handshake every time). The pattern lets one outer session amortise
# its handshake across many nested ``adapter.X(...)`` calls — the
# difference between ~1 OAuth roundtrip per *call* and ~1 per *job*
# on the apply hot path.
_AMBIENT_CLIENT: list = [None]


class shared_shopware_session:
    """Context manager that pins one Shopware client for the duration
    of a block. ``_with_client`` calls inside the ``with`` reuse the
    same authenticated client instead of opening a fresh session each
    time.

    Use sparingly — the right scope is a tight loop that calls several
    adapter helpers per item. Outside of that the per-call session
    semantics (fresh idempotency key, retry budget) are what you want.
    """

    def __init__(self):
        self._client = None
        self._previous = None

    def __enter__(self):
        from ecommerce_integrations.shopware6.connection import (
            get_shopware_client,
        )
        self._client = get_shopware_client()
        self._previous = _AMBIENT_CLIENT[0]
        _AMBIENT_CLIENT[0] = self._client
        return self._client

    def __exit__(self, exc_type, exc, tb):
        _AMBIENT_CLIENT[0] = self._previous
        client = self._client
        self._client = None
        if client is not None:
            session = getattr(client, "session", None)
            if session is not None:
                try:
                    session.close()
                except Exception:  # noqa: BLE001
                    pass


def _quote_url(url: str) -> str:
    """Percent-encode spaces/umlauts so Shopware can fetch the file;
    already-encoded sequences stay as they are."""
    from urllib.parse import quote
    return quote(url, safe=":/?&=%#+~")


def _with_client(fn, *args, **kwargs):
    """Run ``fn`` inside a Shopware admin session.

    Reuses the process-local ``_AMBIENT_CLIENT`` when an outer
    ``shared_shopware_session`` context is active; otherwise falls
    back to a fresh per-call session via ``temp_shopware_session``.
    In test mode (``frappe.flags.in_test``) the decorator path runs
    ``fn`` without the client so tests can pass a mock.
    """
    ambient = _AMBIENT_CLIENT[0]
    if ambient is not None and not getattr(frappe.flags, "in_test", False):
        # Rotate the idempotency key per call so Shopware doesn't
        # dedupe distinct writes as retries of the first one. Without
        # this every call on the shared client would carry whatever
        # key was attached when the session opened (or none at all),
        # and Shopware's idempotency cache would either reject the
        # second write as a key/payload mismatch or — worse — return
        # the cached first response. The rotator patches the client
        # once and just swaps the key field on subsequent calls.
        import uuid as _u
        from ecommerce_integrations.shopware6.connection import (
            _ensure_idempotency_rotator,
        )
        _ensure_idempotency_rotator(ambient).key = _u.uuid4().hex
        return fn(ambient, *args, **kwargs)

    @temp_shopware_session
    def runner(client, *inner_args, **inner_kwargs):
        return fn(client, *inner_args, **inner_kwargs)

    return runner(*args, **kwargs)


def _ns(value) -> str:
    """Normalise to single-space-collapsed stripped string.

    Mirrors :func:`product_sync.engine.canonical._norm_str` so a value
    that the ERP-side hashes as ``"Acme GmbH"`` doesn't hash as
    ``"  Acme  GmbH "`` on the live side. ``None`` becomes empty
    string, which is what the canonical builder also does.
    """
    if value is None:
        return ""
    s = str(value)
    if not s:
        return ""
    return " ".join(s.split())
