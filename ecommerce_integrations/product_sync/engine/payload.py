"""Adapter-format payload builders.

The differ produces a canonical payload + hash; the apply loop has to
convert that canonical shape into the wire format each backend wants.
This module is the single source of truth for that translation.

The contract: given ``(item_doc, sync_doc, canonical)``, return a
dict ready to hand to ``adapter.upsert_product(payload=...)``. The
adapter does *no* further translation — it only handles auth,
batching, retry.

Phase-5 first cut covers the must-haves (name, sku, description,
active, stock, visibilities, base price). Tax / categories / images
/ properties are listed in the canonical but not yet pushed —
TODOs marked inline. Adding them is a Phase-5.1 follow-up that
doesn't change the apply loop.
"""

from __future__ import annotations

from typing import Any

import frappe


# Shopware product-visibility codes — `30` = "all" (search + listing
# + direct URL access), the maximum-exposure mode.
_SHOPWARE_VISIBILITY_ALL = 30


def _norm_str(s: Any) -> str:
    """Local mirror of canonical._norm_str for payload-level use."""
    return (str(s) if s is not None else "").strip()


def _property_catalog_for_payload() -> dict[str, dict[str, Any]]:
    """Thin wrapper around canonical's catalog loader. Lazy import
    keeps the module boundary clean and lets the canonical module
    own the cache lifecycle (memoised on ``frappe.local``)."""
    from ecommerce_integrations.product_sync.engine.canonical import (
        _load_property_catalog,
    )
    return _load_property_catalog()


def _custom_field_sync_setting() -> str:
    """Normalised ``custom_field_sync_languages`` setting value — ``all`` or a
    sorted comma-joined locale list. DB-only (durable), used as the *hash*
    signature so drift detection never depends on a live Shopware API call."""
    import frappe

    try:
        raw = (frappe.db.get_single_value("Shopware Setting", "custom_field_sync_languages") or "").strip()
    except Exception:  # noqa: BLE001
        raw = ""
    if not raw or raw.lower() == "all":
        return "all"
    return ",".join(sorted(s.strip() for s in raw.split(",") if s.strip()))


def _all_shopware_languages() -> list[tuple[str, str]]:
    """All Shopware languages as ``(languageId, locale)`` pairs.

    Durably cached (redis, 1 h) so a 30k batch hits the language endpoint once,
    and fail-closed: on an API error we return the last cached value rather than
    an empty list, so a transient outage can't strip translations mid-run."""
    import frappe

    cache = frappe.cache()
    key = "ecommerce_shopware_languages_v1"
    cached = cache.get_value(key)
    if cached:
        return [tuple(x) for x in cached]
    try:
        from ecommerce_integrations.shopware6.connection import get_shopware_client

        client = get_shopware_client()
        resp = client.request_post(
            "search/language", {"associations": {"locale": {}}, "limit": 100}
        )
        out = []
        for lang in resp.data or []:
            lid = lang.get("id")
            code = (lang.get("locale") or {}).get("code")
            if lid:
                out.append([lid, code])
        if out:
            cache.set_value(key, out, expires_in_sec=3600)
        return [tuple(x) for x in out]
    except Exception:  # noqa: BLE001
        return []


def _custom_field_sync_language_ids() -> list[str]:
    """Shopware language IDs the product ``customFields`` blob is replicated into.

    ``customFields`` is a *translatable* Shopware column: writing it flat only
    populates the API context (system default) language, so a Sales Channel on
    another language gets ``null`` in the Store API. The bulk ``/_action/sync``
    endpoint keys ``translations`` by language **ID** (a locale-code key is
    silently ignored), so we resolve to IDs here.

    Controlled by Shopware Setting ``custom_field_sync_languages`` — empty /
    ``all`` means every Shopware language, otherwise a comma-separated locale
    allow-list (``de-DE,en-GB``). Resolved once per job (memoised on
    ``frappe.local``) so the language lookup isn't repeated for every item.
    """
    import frappe

    cached = getattr(frappe.local, "_cf_sync_lang_ids", None)
    if cached is not None:
        return cached
    try:
        raw = (frappe.db.get_single_value("Shopware Setting", "custom_field_sync_languages") or "").strip()
    except Exception:  # noqa: BLE001
        raw = ""
    langs = _all_shopware_languages()
    if raw and raw.lower() != "all":
        allow = {s.strip() for s in raw.split(",") if s.strip()}
        ids = [lid for lid, loc in langs if loc in allow]
    else:
        ids = [lid for lid, _loc in langs]
    frappe.local._cf_sync_lang_ids = ids
    return ids


def _shopware_cf_dict(basic: dict[str, Any]) -> dict[str, Any]:
    """The Shopware ``customFields`` map a ``basic`` section would emit.

    AI fields (hardcoded keys) plus ``dynamic_custom_fields`` (operator
    mappings + ecommerce_properties of type Custom Field). Used both for the
    current payload and — against the previously-synced canonical — to detect
    keys that were dropped so they can be explicitly nulled (Shopware MERGES
    customFields, so a removed key keeps its stale value without this)."""
    from ecommerce_integrations.shopware6.constants import (
        SHOPWARE_CUSTOM_FIELD_AI_BENEFITS,
        SHOPWARE_CUSTOM_FIELD_AI_SEO_DESCRIPTION,
        SHOPWARE_CUSTOM_FIELD_AI_SHORT_DESCRIPTION,
    )

    out: dict[str, Any] = {}
    for canonical_key, shopware_key in (
        ("ai_short_description", SHOPWARE_CUSTOM_FIELD_AI_SHORT_DESCRIPTION),
        ("ai_benefits", SHOPWARE_CUSTOM_FIELD_AI_BENEFITS),
        ("ai_seo_description", SHOPWARE_CUSTOM_FIELD_AI_SEO_DESCRIPTION),
    ):
        v = (basic.get(canonical_key) or "").strip()
        if v:
            out[shopware_key] = v
    for k, v in (basic.get("dynamic_custom_fields") or {}).items():
        out[k] = v
    return out


def build_shopware_payload(
    item,
    sync,
    canonical: dict[str, Any],
    *,
    external_id: str | None = None,
    changed_sections: set[str] | None = None,
    prev_canonical: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the Shopware product-payload from canonical + sync settings.

    Shopware's ``_action/sync`` accepts the same product entity shape
    as ``POST /api/product`` — flat dict with ``id``, ``name``,
    ``productNumber``, etc. Missing fields are left untouched on the
    server (partial-update semantics).

    When ``changed_sections`` is supplied the function emits ONLY the
    payload keys whose source canonical section is in the set. This
    keeps update payloads minimal — a delivery-time-only change pushes
    ``{id, deliveryTime}`` instead of every field including images,
    prices, categories, etc. Pass ``None`` (the default) to keep the
    legacy full-payload behaviour, which is what fresh creates need.

    The mapping from canonical section to payload key follows the
    section builders in :mod:`canonical`:

    - ``basic``      → name, productNumber, description, active,
                       deliveryTime, restockTime, minPurchase/purchaseSteps,
                       weight/height/width/length, isCloseout,
                       grundpreisUnit/referenceUnit/purchaseUnit
    - ``inventory``  → stock (+ deliveryTime while only outside stock)
    - ``pricing``    → price, taxId
    - ``categories`` → categories
    - ``properties`` → manufacturer
    - ``parentId`` is always emitted on UPDATE so the variant→template
      link survives a partial push (no canonical section drives it).
    """
    full = changed_sections is None

    def _wants(section: str) -> bool:
        return full or section in (changed_sections or set())
    basic = canonical.get("basic") or {}
    pricing = canonical.get("pricing") or {}
    inventory = canonical.get("inventory") or {}

    payload: dict[str, Any] = {}
    if _wants("basic"):
        payload["name"] = basic.get("name") or item.item_code
        payload["productNumber"] = basic.get("sku") or item.item_code
        # ``None`` = the description template failed → leave the live text.
        if basic.get("description") is not None:
            payload["description"] = basic.get("description") or ""
        payload["active"] = bool(basic.get("is_active", True))
        # Minimum order quantity (carton-based ordering). Always emit
        # when the basic section is pushed so clearing the ERP field
        # resets the live product back to Shopware's defaults (1/1) —
        # canonical only carries the key while moq > 1 (sparse, see
        # PAYLOAD_VERSION v5 note). ``purchaseSteps`` mirrors the MOQ
        # so only carton multiples are orderable.
        try:
            _moq = int(float(basic.get("min_order_qty") or 0))
        except (TypeError, ValueError):
            _moq = 0
        payload["minPurchase"] = _moq if _moq > 1 else 1
        payload["purchaseSteps"] = _moq if _moq > 1 else 1
        # Weight/dimensions (shipping-cost calculation). Sparse in
        # canonical, so only set the key when present; leaving it
        # absent (rather than forcing null) avoids clobbering a value
        # Shopware may have received from a different source for items
        # where ERPNext genuinely has no weight/dimension data.
        if "weight" in basic:
            payload["weight"] = basic["weight"]
        for canonical_key in ("height", "width", "length"):
            if canonical_key in basic:
                payload[canonical_key] = basic[canonical_key]
        # isCloseout: always emitted (reset semantics, like minPurchase/
        # restockTime above) so un-ticking Abverkauf in the ERP clears
        # the flag on the live product too.
        payload["isCloseout"] = bool(basic.get("is_closeout", False))
    if _wants("inventory") and "inventory" in canonical:
        payload["stock"] = int(inventory.get("qty") or 0)
    elif not external_id:
        # Shopware requires stock on create, even when inventory sync is off.
        payload["stock"] = int(inventory.get("qty") or 0)
    if external_id:
        payload["id"] = external_id

    # Visibilities — per-item Sales-Channel list resolved through
    # the Catalog-Mirror / Smart-Collections / per-item-override
    # stack and hashed into ``canonical.visibilities``. The
    # previous hardcoded "broadcast to every ``target_sales_channels``
    # row of the Sync doc" path is gone: it forced every in-scope
    # item onto every channel, so the only way to gate per-item
    # visibility was to narrow the Sync's scope itself (which then
    # blocked the item from being synced at all). Reading from
    # canonical means Smart-Collection membership changes flip the
    # ``visibilities`` section hash and the apply pipeline
    # re-pushes the new channel set for that item alone.
    canonical_vis = canonical.get("visibilities") or []
    if canonical_vis and _wants("visibilities"):
        payload["visibilities"] = [
            {"salesChannelId": v["channel_id"],
             "visibility": v.get("visibility") or _SHOPWARE_VISIBILITY_ALL}
            for v in canonical_vis
            if v.get("channel_id")
        ]
        # NOTE: the adapter strips ``visibilities`` again on UPDATE
        # (``_prepare_upsert_payload`` — re-sending existing
        # ``product_visibility`` rows through /_action/sync trips the
        # unique-key constraint and aborts the whole batch). Updates
        # are covered by the orchestrator's Phase-C
        # ``reconcile_product_visibilities`` call instead; the payload
        # field only takes effect on CREATE.

    # Pricing: single base-price for the system default currency.
    # ``canonical.base_price`` is always normalised to GROSS by
    # ``_canonical_pricing`` (net→gross conversion already applied
    # there when ``erp_is_gross=False``). We derive net from that
    # gross price so Shopware receives both sides correctly.
    if int(getattr(sync, "sync_pricing", 0) or 0) and _wants("pricing"):
        base_price = pricing.get("base_price")
        currency_code = pricing.get("currency") or _default_currency()
        if base_price is not None:
            currency_id = _resolve_shopware_currency_id(currency_code)
            if currency_id:
                tax_rate_pct = _resolve_tax_rate_pct(sync, item=item)
                gross, net = _compute_gross_net(
                    float(base_price),
                    tax_rate_pct,
                    erp_is_gross=True,
                )
                price_row: dict[str, Any] = {
                    "currencyId": currency_id,
                    "gross": gross,
                    "net": net,
                    # ``linked=True`` makes Shopware re-derive one side
                    # from the other whenever its product taxId changes,
                    # so a future tax update on the storefront stays
                    # consistent without a re-push.
                    "linked": True,
                }
                # UVP / Streichpreis. Canonical only emits ``list_price``
                # when it strictly exceeds ``base_price`` (gross), so a
                # presence-check here is sufficient — no extra comparison
                # needed. Both sides are gross, derive net via the same
                # tax-rate the base price uses for symmetry.
                list_price_gross = pricing.get("list_price")
                if list_price_gross:
                    lp_gross, lp_net = _compute_gross_net(
                        float(list_price_gross),
                        tax_rate_pct,
                        erp_is_gross=True,
                    )
                    price_row["listPrice"] = {
                        "currencyId": currency_id,
                        "gross": lp_gross,
                        "net": lp_net,
                        "linked": True,
                    }
                payload["price"] = [price_row]
                advanced = advanced_price_rows(
                    item, pricing.get("advanced"), currency_id, price_row.get("listPrice"),
                )
                if advanced:
                    payload["prices"] = advanced

                # Push the Shopware Tax UUID when we can resolve it
                # from the Sync's tax_template. Without this Shopware
                # falls back to the storefront's default tax which may
                # not match the rate we computed gross from.
                tax_id = _resolve_shopware_tax_id(tax_rate_pct)
                if tax_id:
                    payload["taxId"] = tax_id

    # SEO: metaTitle / metaDescription live directly on the Shopware
    # product entity. The canonical only carries the ``seo`` section
    # when ``sync_seo_fields=1``, so emission is naturally gated on the
    # operator's opt-in. Empty values are sent as ``null`` so clearing
    # the ERP field also clears the live product (emit-only-when-truthy
    # would leave stale meta text in Shopware forever). The slug is NOT
    # pushed here — Shopware SEO URLs are a separate entity with
    # per-channel templates, out of scope for the product upsert.
    seo = canonical.get("seo")
    if seo is not None and _wants("seo"):
        payload["metaTitle"] = seo.get("meta_title") or None
        payload["metaDescription"] = seo.get("meta_description") or None

    # Categories: link the product to its Item-Group's backend category
    # (written by Catalog Mirror on its own apply). When the mapping is
    # missing we skip silently here — the pre-flight check warns the
    # operator up-front, so reaching this branch with no mapping means
    # they consciously chose to push without categories.
    if _wants("categories") and "categories" in canonical:
        category_ids = _resolve_shopware_category_ids(item)
        if category_ids:
            payload["categories"] = [{"id": cid} for cid in category_ids]

    # Images: deliberately NOT included in the sync-API payload.
    # Shopware's sync endpoint with ``media: [{media: {url}}]`` only
    # creates empty media records — it does NOT trigger the URL
    # download. The correct pattern is a separate two-step call
    # (``POST /_action/media/{id}/upload?fileName=&extension=`` with
    # ``{"url": ...}``) which the orchestrator handles after the
    # product upsert. See ``ShopwareProductAdapter.upload_product_images``
    # for the actual fetch path. Including the field here would create
    # empty media entities and trigger forever-drift on the next
    # preview.

    # Delivery time: pass the free-form ``Item.delivery_time`` string
    # ("10-15 Tage" etc.) through as ``deliveryTime``; the adapter
    # resolves it to a Shopware ``delivery_time`` uuid at apply-time
    # via ``get_or_create_delivery_time``, batched per session so the
    # per-item overhead is a cached dict lookup. Setting
    # ``deliveryTimeId`` on the product is what surfaces the
    # "Lieferzeit" badge on the PDP + listing.
    # The inventory section overrides it while only outside stock is
    # available (``inventory_extra_delivery_time``). A stock change re-sends
    # the effective value only when that override is or was in play; when it
    # ends and the item has no delivery time of its own, clear it.
    override = inventory.get("delivery_time")
    prev_override = ((prev_canonical or {}).get("inventory") or {}).get("delivery_time")
    if _wants("basic") or (_wants("inventory") and (override or prev_override)):
        delivery_time_str = (override or basic.get("delivery_time") or "").strip()
        if delivery_time_str:
            payload["deliveryTime"] = delivery_time_str
        elif prev_override:
            payload["deliveryTimeId"] = None

        # Days until back-in-stock — plain int column on the Shopware
        # product entity (no separate entity to resolve, unlike
        # deliveryTime). Canonical already folds in Shopware Setting's
        # default_restock_time fallback, so this is just a pass-through.
        # Always emitted when the basic section is pushed (same reset
        # semantics as minPurchase above): clearing the ERP field drops
        # the key from canonical, flips the basic hash, and this null
        # then clears restockTime on the live product — emit-only-when-
        # truthy would leave the stale value in Shopware forever.
        restock_time = basic.get("restock_time")
        payload["restockTime"] = int(restock_time) if restock_time else None

        # Grundpreis / PAngV (price-per-unit display). ``purchaseUnit``/
        # ``referenceUnit`` are plain floats on the product entity, pushed
        # directly. The unit itself is a separate Shopware ``unit``
        # entity — like ``deliveryTime`` above, canonical carries the
        # free-form name string under a transient ``grundpreisUnit`` key
        # and the adapter resolves it to ``unitId`` at apply-time via
        # ``get_or_create_unit``. Sparse: only present when the operator
        # set ``grundpreis_masseinheit`` (see the v9 canonical note) —
        # absent here means "leave Shopware's existing Grundpreis
        # config, if any, untouched" rather than clearing it, since most
        # items legitimately never carry this data.
        grundpreis_unit = (basic.get("grundpreis_unit") or "").strip()
        if grundpreis_unit:
            payload["grundpreisUnit"] = grundpreis_unit
            payload["referenceUnit"] = basic.get("grundpreis_reference_qty") or 1.0
            payload["purchaseUnit"] = basic.get("grundpreis_purchase_qty") or 1.0

        # AI customFields: surface short description, benefits,
        # SEO meta description and youtube video URL via the
        # Shopware ``customFields`` JSON column. Storefront blocks
        # for "Benefits"/"Short Description"/SEO meta read these.
        # Hashed under ``basic`` (see ``_canonical_basic``) so a
        # Gemini re-run that rewrites them triggers drift through
        # the standard section-delta path. Only non-empty values
        # are emitted — Shopware merges into existing
        # ``customFields`` rather than replacing, so we never
        # accidentally clear an unrelated field set manually in
        # Admin UI.
        # AI fields are hardcoded keys; ``youtube_video_url`` and any further
        # custom-field-style data flow via ``basic.dynamic_custom_fields``
        # (operator mapping rows + ecommerce_properties of type "Custom Field").
        # Booleans land as JSON ``true`` / ``false`` so Shopware product-stream
        # filters work. Skip-If-Empty mappings are already dropped at canonical
        # time so an absent key means "Shopware default wins".
        cf_payload: dict[str, Any] = _shopware_cf_dict(basic)
        # Removal detection: a customField key present in the previously-synced
        # canonical but gone now must be explicitly nulled. Shopware MERGES
        # customFields (it never replaces the JSON), so a dropped property would
        # otherwise keep its stale value on the product forever. Emitting the
        # key with ``None`` clears it (in the main context and every language).
        if prev_canonical is not None:
            prev_cf = _shopware_cf_dict(prev_canonical.get("basic") or {})
            for k in prev_cf:
                if k not in cf_payload:
                    cf_payload[k] = None
        if cf_payload:
            payload["customFields"] = cf_payload
            # ``customFields`` is translatable: the flat assignment above only
            # reaches the API context (system default) language, so other
            # Sales-Channel languages return ``null`` in the Store API.
            # Replicate the same values into every configured language so every
            # storefront returns them (Shopware merges per-language rather than
            # replacing). See ``custom_field_sync_languages`` setting.
            for _lid in _custom_field_sync_language_ids():
                payload.setdefault("translations", {}).setdefault(_lid, {})[
                    "customFields"
                ] = cf_payload

    # Manufacturer (== ``Item.brand`` for our purposes — Shopware has
    # no separate "brand" concept; the manufacturer entity carries
    # that semantically). Nested upsert with a deterministic id keyed
    # off the manufacturer name: same input → same id → Shopware does
    # an UPDATE on the existing row instead of an INSERT-collision,
    # so re-running the sync doesn't spawn duplicate manufacturers
    # and we don't need an out-of-band "ensure manufacturer exists"
    # round-trip per item.
    if _wants("properties"):
        props_canonical = canonical.get("properties") or {}
        brand = props_canonical.get("brand")
        if brand:
            # Use the same deterministic UUID scheme as
            # ``shopware6.export.product_mapper.get_or_create_manufacturer``
            # (and now ``ensure_brand_entities_bulk``) so the m2m link
            # references the manufacturer row that's already enriched
            # with logo + description + link — not a parallel row
            # spawned by an older hash scheme.
            from ecommerce_integrations.shopware6.export.utils import (
                generate_uuid as _gen,
            )
            payload["manufacturer"] = {
                "id": _gen(f"manufacturer_{brand}"),
                "name": brand,
            }

        # Properties m2m — filterable properties from ``ecommerce_properties``.
        # The option entities must already exist server-side (the
        # apply pipeline runs ``ensure_property_options_bulk`` ahead
        # of the product bulk upsert); we just emit the m2m link as
        # nested ``properties: [{id: ...}]`` so Shopware writes the
        # association in the SAME ``_action/sync`` call as the
        # product itself. Cuts an entire round-trip per product.
        from ecommerce_integrations.product_sync.engine.adapters.shopware import (
            property_option_uuid,
        )
        ecom_props = props_canonical.get("ecommerce_properties") or []
        if ecom_props:
            payload["properties"] = [
                {"id": property_option_uuid(p["name"], p["value"], kind="property")}
                for p in ecom_props
                if p.get("name") and p.get("value")
            ]

        # Variant options m2m — for variants only. The attribute set
        # comes from ``canonical.properties.attributes`` (sourced
        # from the Item.attributes child table). Emit as nested
        # ``options: [{id: ...}]`` so Shopware writes the m2m link in
        # the same call instead of a follow-up PATCH per variant.
        if getattr(item, "variant_of", None):
            attrs = props_canonical.get("attributes") or []
            if attrs:
                payload["options"] = [
                    {"id": property_option_uuid(a["name"], a["value"], kind="variant")}
                    for a in attrs
                    if a.get("name") and a.get("value")
                ]

    # Variant link: when this Item is a variant of a template
    # (``Item.variant_of`` set), Shopware needs the template's
    # external_id as ``parentId`` so the variant shows up under its
    # template instead of as a standalone product (the user-reported
    # symptom: PARENT-suffixed templates appearing as orphan landing
    # pages on the storefront because their children weren't linked
    # back). Skip silently when the template hasn't been pushed yet
    # — the next sync round will pick it up once the template lands
    # an external_id.
    if getattr(item, "has_variants", 0) and not external_id:
        # List a new template once, under its own name; later edits of the
        # listing setting in the backend are left alone.
        payload["variantListingConfig"] = {"displayParent": True}
    variant_of = getattr(item, "variant_of", None) or ""
    if variant_of:
        parent_ext = frappe.db.get_value(
            "Ecommerce Item",
            {"erpnext_item_code": variant_of, "integration": "shopware6"},
            "integration_item_code",
        )
        if parent_ext:
            payload["parentId"] = parent_ext

    # TODO Phase-5.1: per-channel prices via Shopware Rule engine
    # TODO Phase-5.1: properties (attributes — Shopware property groups)
    return payload


def build_medusa_payload(
    item, sync, canonical: dict[str, Any], *,
    external_id: str | None = None,
    variant_id: str | None = None,
    prev_canonical: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Medusa v2 product payload.

    Per the Medusa v2 research: only ``title`` is strictly required;
    everything else is optional. We set ``external_id`` to the ERPNext
    item_code so subsequent upserts can find the row by lookup. POST
    semantics (not PATCH) mean nested arrays REPLACE — variants and
    images are sent as full state.

    ``variant_id``: stored on ``tabEcommerce Item.variant_id``. When the
    Medusa product carries MULTIPLE variants (each ERPNext item maps to
    one of them via its own ``variant_id``), passing the id here makes
    Medusa patch that specific variant instead of trying to ADD a new
    one — which would otherwise fail with
    ``"Product variant with sku: X, already exists."`` and abort every
    item that shares the product.
    """
    basic = canonical.get("basic") or {}
    pricing = canonical.get("pricing") or {}
    inventory = canonical.get("inventory") or {}
    properties_canonical = canonical.get("properties") or {}

    # Embed ecommerce_properties into Medusa ``metadata`` in the same
    # order the catalog dictates. Medusa v2 has no first-class
    # property/attribute entity, so the storefront and any downstream
    # plugin read ``metadata.properties`` (list-of-{name,value}) as
    # the canonical attribute set. ``metadata.properties_filterable``
    # mirrors the Shopware filterable distinction — the storefront
    # can render those as facet filters, the rest as a Technische-Daten
    # table on the PDP. Order in both lists follows
    # ``(group_order, name, option_order, value)``.
    ecom_props = properties_canonical.get("ecommerce_properties") or []
    md_props = [{"name": p["name"], "value": p["value"]} for p in ecom_props]
    md_props_filterable: list[dict[str, str]] = []
    if ecom_props:
        catalog = _property_catalog_for_payload()
        for p in ecom_props:
            entry = catalog.get(p["name"])
            if entry and entry.get("filterable") and entry.get("property_type") == "Property":
                md_props_filterable.append({"name": p["name"], "value": p["value"]})

    metadata: dict[str, Any] = {
        "erpnext_item_code": item.item_code,
        "sync_source": sync.name,
    }
    if md_props:
        metadata["properties"] = md_props
    if md_props_filterable:
        metadata["properties_filterable"] = md_props_filterable
    brand = _norm_str(properties_canonical.get("brand"))
    manufacturer = _norm_str(properties_canonical.get("manufacturer"))
    if brand:
        metadata["brand"] = brand
    if manufacturer:
        metadata["manufacturer"] = manufacturer

    # Custom-Field-typed ecommerce_properties flagged for Medusa:
    # machine/integration markers (not customer-facing specs). Surface
    # as top-level ``metadata`` keys so storefront / integration code
    # reads ``metadata.<field>`` directly — distinct from the display
    # ``metadata.properties`` spec list. The payload's own structural
    # keys are never overwritten.
    _reserved_meta = {
        "erpnext_item_code", "sync_source", "properties",
        "properties_filterable", "brand", "manufacturer",
        "meta_title", "meta_description",
    }
    cur_cf = properties_canonical.get("custom_fields") or {}
    for cf_name, cf_value in cur_cf.items():
        if cf_name and cf_name not in _reserved_meta:
            metadata[cf_name] = cf_value

    # Removal detection (symmetric to the Shopware path): a custom-field
    # metadata key present in the previously-synced canonical but dropped now
    # is emitted as ``None`` so the key is cleared. The Medusa sync plugin
    # merges metadata, so without this a removed property would keep its stale
    # value on the product forever.
    if prev_canonical is not None:
        prev_cf = (prev_canonical.get("properties") or {}).get("custom_fields") or {}
        for cf_name in prev_cf:
            if cf_name and cf_name not in _reserved_meta and cf_name not in cur_cf:
                metadata[cf_name] = None

    # SEO: Medusa has no first-class meta fields on the product, so
    # meta title/description ride on ``metadata`` under the same keys
    # the storefront convention reads. Only present when the Sync's
    # ``sync_seo_fields`` opt-in put a ``seo`` section into the
    # canonical; ``None`` clears a previously-pushed value (Medusa
    # merges metadata).
    seo = canonical.get("seo")
    if seo is not None:
        metadata["meta_title"] = seo.get("meta_title") or None
        metadata["meta_description"] = seo.get("meta_description") or None

    payload: dict[str, Any] = {
        "title": basic.get("name") or item.item_code,
        # Handle is derived deterministically from ``title`` +
        # ``item_code`` so two ERPNext items carrying the same
        # ``item_name`` (manufacturer SKU vs internal catalogue id
        # of the "same" product) get different slugs. The earlier
        # "drop handle, let Medusa auto-disambiguate" approach
        # didn't work — Medusa v2 rejects duplicates with
        # ``"Product with handle: <slug>, already exists"`` rather
        # than appending a ``-1`` suffix. The ``item_code``
        # suffix is operator-invisible (storefront URL just gets
        # the SKU at the end) and guaranteed unique because
        # ``Item.name`` is the primary key in ERPNext.
        "handle": _slugify(
            f"{basic.get('name') or item.item_code}-{item.item_code}"
        ),
        "status": "published" if basic.get("is_active") else "draft",
        # external_id is OUR upsert anchor — must always reflect the ERP code.
        "external_id": item.item_code,
        "metadata": metadata,
    }
    # None = the description template failed → leave the live text.
    if basic.get("description") is not None:
        payload["description"] = basic.get("description") or ""

    # Single default variant covering the SKU + price + inventory.
    # Multi-variant products are Phase-7.1 territory.
    #
    # Medusa v2 rejects product CREATE with
    # ``{"type":"invalid_data","message":"Product options are not
    # provided for: [...]"}`` unless the body carries at least one
    # ``options[]`` entry AND every variant references those options
    # via a matching ``options{}`` dict. UPDATE on an existing product
    # tolerates omitted options (Medusa keeps what's already there).
    # We always emit the synthetic single-option pair so the
    # create-path works on every item; the values are constants so
    # repeated upserts stay idempotent on the option entity.
    payload["options"] = [{
        "title": "Default option",
        "values": ["Default value"],
    }]
    variant: dict[str, Any] = {
        "title": basic.get("name") or item.item_code,
        "sku": basic.get("sku") or item.item_code,
        "manage_inventory": True,
        "prices": [],
        "options": {"Default option": "Default value"},
    }
    # Patch-vs-create: include the variant id when we have one. Without
    # it, Medusa interprets the entry as "add a new variant" and rejects
    # with a SKU-conflict 400 when an existing variant already holds the
    # same SKU (which is always the case for an UPDATE on a previously
    # synced item).
    if variant_id:
        variant["id"] = variant_id
    ean = basic.get("ean")
    if ean:
        variant["ean"] = ean

    if int(getattr(sync, "sync_pricing", 0) or 0):
        # Send NET, not gross. Medusa's pricing module computes the
        # display gross by adding the region's tax_rate at
        # render-time, which produces consistent tax-on-sum rounding
        # for multi-line orders. Storing pre-rounded gross per SKU
        # was the source of the 13-cent diff vs ERPNext: summing
        # individually-rounded gross prices tilts off by a few cents
        # from "round(sum(net) × 1.19)".
        net_price = pricing.get("base_net")
        if net_price is None:
            # Backwards-compat with v3 cached canonicals that only
            # carry ``base_price`` (gross) — derive net via the
            # canonical's tax_rate_pct so a cron tick mid-rollout
            # doesn't accidentally send gross.
            base_price = pricing.get("base_price")
            tax_pct = float(pricing.get("tax_rate_pct") or 0.0)
            if base_price is not None:
                factor = 1.0 + tax_pct / 100.0
                net_price = round(float(base_price) / factor, 2) if factor else float(base_price)
        currency = (pricing.get("currency") or "eur").lower()
        if net_price is not None:
            variant["prices"].append({
                "currency_code": currency,
                "amount": round(float(net_price), 2),
            })

    payload["variants"] = [variant]

    # Sales channels — full replacement (Medusa POST semantics).
    # When ``sync_visibilities`` is on, source from the canonical's
    # ``visibilities`` section (driven by Catalog Mirror + Smart
    # Collections + per-item overrides). Otherwise fall back to the
    # legacy "broadcast every ``target_sales_channels`` row of the
    # Sync doc to every item" behaviour so installs that haven't
    # opted in keep their current channel placement.
    canonical_vis = canonical.get("visibilities") or []
    if canonical_vis:
        sc_ids = [v["channel_id"] for v in canonical_vis if v.get("channel_id")]
    else:
        sc_ids = [
            (row.sales_channel_id or "").strip()
            for row in (getattr(sync, "target_sales_channels", []) or [])
        ]
        sc_ids = [s for s in sc_ids if s]
    if sc_ids:
        payload["sales_channels"] = [{"id": s} for s in sc_ids]

    # Categories: same wiring as Shopware — read the Item-Group's
    # ``medusa_category_id`` (written by Catalog Mirror) and ship it
    # in Medusa's ``categories`` array. Missing mappings are silently
    # dropped because the pre-flight check has already warned the
    # operator about the unmapped IGs.
    category_ids = _resolve_medusa_category_ids(item) if "categories" in canonical else []
    if category_ids:
        payload["categories"] = [{"id": cid} for cid in category_ids]

    # TODO Phase-7.1: variants[].inventory_items linking (full Inventory module)
    # TODO Phase-7.1: images[] (url-only push; CDN-side)
    # TODO Phase-7.1: tags / type from properties.brand etc.
    return payload


# ─── Helpers ─────────────────────────────────────────────────────────


def _resolve_shopware_category_ids(item) -> list[str]:
    """Look up the Shopware-category UUIDs for an Item's Item Group and
    its ``additional_item_groups``.

    Reads ``Item Group.shopware_category_id`` — populated by Catalog
    Mirror's apply step. Returns ``[]`` if the Item has no item_group
    or the IG has no mapping (e.g. Catalog Mirror never ran). Failures
    are swallowed so a single broken row can't crash the apply loop.
    """
    from ecommerce_integrations.product_sync.engine.canonical import item_category_ids

    return item_category_ids(item, "shopware_category_id")


def _resolve_medusa_category_ids(item) -> list[str]:
    """Mirror of :func:`_resolve_shopware_category_ids` for Medusa.

    Reads ``Item Group.medusa_category_id`` (Catalog Mirror writes
    this in the Medusa apply path). Same swallow-and-return-empty
    semantics so a broken row doesn't stop the rest of the push.
    """
    from ecommerce_integrations.product_sync.engine.canonical import item_category_ids

    return item_category_ids(item, "medusa_category_id")


def _default_currency() -> str:
    try:
        return frappe.db.get_default("currency") or "EUR"
    except Exception:
        return "EUR"


def _resolve_shopware_currency_id(code: str) -> str | None:
    """Map an ISO currency code (EUR, USD, …) to the Shopware
    ``currency.id`` UUID. Cached per-request.

    The lookup is done via the Shopware Setting's cached values where
    possible; falls back to a per-call API hit. Phase-5 keeps it
    minimal — Phase-5.1 will add a proper currency map on the Setting.
    """
    if not code:
        return None
    code = code.upper().strip()
    cache_key = f"_psync_shopware_currency:{code}"
    cached = frappe.cache().get_value(cache_key)
    if cached:
        return None if cached == "-" else cached
    try:
        from ecommerce_integrations.shopware6.connection import temp_shopware_session

        @temp_shopware_session
        def _lookup(client):
            resp = client.request_post(
                "search/currency",
                payload={
                    "limit": 1,
                    "filter": [{"type": "equals", "field": "isoCode", "value": code}],
                },
            )
            data = (resp.data if resp else None) or []
            if data:
                return (data[0].get("id") or "").strip() or None
            return None

        value = _lookup()
        # A miss is cached too ("-") instead of one lookup per item.
        frappe.cache().set_value(cache_key, value or "-", expires_in_sec=3600)
        return value
    except Exception:
        return None


def _slugify(s: str) -> str:
    """Cheap slug for Medusa handle field. Medusa auto-slugs if we
    don't send one, but explicit-slug helps with idempotent upserts."""
    import re
    return re.sub(r"[^a-z0-9]+", "-", (s or "").lower()).strip("-") or "product"


# ─── Tax + image helpers (Shopware-specific) ─────────────────────────


def _resolve_tax_rate_pct(sync, item=None) -> float:
    """Tax rate (%) the price computation should use.

    Resolution order — narrowest-scope wins, exactly the same order
    ERPNext itself uses on Sales Invoices:

    1. ``Item.taxes[].item_tax_template`` — per-item override.
       Catches mixed-rate catalogues (e.g. books at 7 % alongside
       other goods at 19 %).
    2. ``Sync.tax_template`` — operator-set default for the Sync.
    3. ``Shopware Setting.default_tax_rate`` — legacy fallback for
       installs that still carry the column.
    4. ``19.0`` — German standard rate.

    The "rate" of a template is the highest non-zero ``tax_rate``
    across its child rows — German-style charts of accounts have
    many zero rows (Umsatzsteuer + Vorsteuer + innergem. Erwerb …)
    and a handful at the actual sales-tax rate. Picking the max
    picks the sales-tax rate without having to enumerate per-country
    accounting conventions.

    Returns a percentage (19.0, not 0.19). Never raises.
    """
    # Lazy import — the canonical module's helpers are the source of
    # truth so the two callsites can't drift.
    from ecommerce_integrations.product_sync.engine.canonical import resolve_tax_rate
    return resolve_tax_rate(item, sync)



def _compute_gross_net(
    base_price: float, tax_rate_pct: float, *, erp_is_gross: bool,
) -> tuple[float, float]:
    """Return ``(gross, net)`` rounded to 4 decimals.

    Shopware wants both numbers explicitly. The tax_rate_pct decides
    the conversion factor; ``erp_is_gross`` decides which side ERPNext
    already has.
    """
    factor = 1.0 + (tax_rate_pct / 100.0)
    if erp_is_gross:
        gross = base_price
        net = base_price / factor if factor else base_price
    else:
        net = base_price
        gross = base_price * factor
    return round(gross, 4), round(net, 4)


def _resolve_shopware_tax_id(tax_rate_pct: float) -> str | None:
    """Look up the Shopware ``tax.id`` UUID for a given tax rate.

    Shopware ships a Tax entity per rate ("19 %", "7 %", …). The
    product references one of them. We cache the rate→id map for an
    hour so this is a single cold lookup per sync run, not per item.

    Returns ``None`` on lookup failure — caller leaves ``taxId`` off
    the payload and Shopware uses the storefront's default tax.
    """
    if tax_rate_pct is None or tax_rate_pct < 0:
        return None  # 0 % is a real (tax-free) rate and is looked up too
    cache_key = f"_psync_shopware_tax_id:{tax_rate_pct:.2f}"
    cached = frappe.cache().get_value(cache_key)
    if cached:
        return None if cached == "-" else cached
    try:
        from ecommerce_integrations.shopware6.connection import temp_shopware_session

        @temp_shopware_session
        def _lookup(client):
            resp = client.request_post(
                "search/tax",
                payload={
                    "limit": 1,
                    "filter": [{
                        "type": "equals",
                        "field": "taxRate",
                        "value": tax_rate_pct,
                    }],
                },
            )
            data = (resp.data if resp else None) or []
            if data:
                return (data[0].get("id") or "").strip() or None
            return None

        value = _lookup()
        # A miss is cached too ("-") so tax-free items don't each re-query.
        frappe.cache().set_value(cache_key, value or "-", expires_in_sec=3600)
        return value
    except Exception:  # noqa: BLE001
        return None


def _resolve_image_public_base() -> str:
    """Resolve the public URL base used to absolutize image paths.

    Memoised on ``frappe.local`` for the duration of the current
    request/job — ``frappe.get_single`` re-loads child tables every
    call (no built-in cache), and on a 37k-item apply that adds up
    to hours of pure DB I/O just to read one varchar.
    """
    cached = getattr(getattr(frappe, "local", None), "_shopware_image_base", None)
    if cached is not None:
        return cached
    base = ""
    try:
        base = (
            frappe.db.get_single_value("Shopware Setting", "image_public_base_url")
            or ""
        ).strip()
    except Exception:  # noqa: BLE001
        pass
    if not base:
        try:
            base = (frappe.utils.get_url() or "").strip()
        except Exception:  # noqa: BLE001
            base = ""
    base = base.rstrip("/")
    try:
        frappe.local._shopware_image_base = base  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        pass
    return base


def advanced_price_rows(
    item, advanced: list[dict] | None, currency_id: str, list_price: dict | None = None,
) -> list[dict]:
    """Canonical ``pricing.advanced`` → Shopware ``product.prices``.

    Deterministic ids (item + rule + quantity start) so re-pushes upsert in
    place; ``quantityEnd`` is the next tier's start minus one per rule. The
    apply reconciles away live rows of the same rules that are not in here.
    """
    if not advanced or not currency_id:
        return []
    from ecommerce_integrations.shopware6.export.utils import generate_uuid

    code = getattr(item, "item_code", None) or getattr(item, "name", "")
    rows = []
    for i, a in enumerate(advanced):
        nxt = advanced[i + 1] if i + 1 < len(advanced) else None
        end = nxt["qty"] - 1 if nxt and nxt["rule"] == a["rule"] else None
        rows.append({
            "id": generate_uuid(f"psync_price_{code}_{a['rule']}_{a['qty']}"),
            "ruleId": a["rule"],
            "quantityStart": a["qty"],
            "quantityEnd": end,
            # Shopware shows the strike-through price of the matching row,
            # so every row carries the list price (UVP) too.
            "price": [{
                "currencyId": currency_id,
                "gross": a["gross"],
                "net": a["net"],
                "linked": False,
                **({"listPrice": list_price} if list_price else {}),
            }],
        })
    return rows


def _build_shopware_media(images: list[dict]) -> list[dict]:
    """Translate canonical's image list into Shopware ``media`` format.

    Each entry becomes ``{"media": {"url": <absolute>, "filename": …}}``
    so Shopware fetches the binary from the supplied URL on its side.

    URL resolution:

    1. ``Shopware Setting.image_public_base_url`` — operator-set public
       base (e.g. CDN or reverse-proxy URL). When set, all relative
       URLs are prefixed here.
    2. ``frappe.utils.get_url()`` — the site's own base URL. Only
       useful when Shopware can reach the ERP host.
    3. If the canonical URL is already absolute, pass through unchanged.

    When none of the above produces a URL Shopware could reach, the
    function returns ``[]`` — callers omit the ``media`` field entirely
    so Shopware keeps existing media (POST semantics treat missing
    arrays as "leave alone").
    """
    if not images:
        return []
    public_base = _resolve_image_public_base()

    out: list[dict] = []
    for img in images:
        raw_url = (img.get("url") or "").strip()
        if not raw_url:
            continue
        if raw_url.startswith(("http://", "https://")):
            absolute = raw_url
        elif public_base:
            absolute = public_base + (raw_url if raw_url.startswith("/") else "/" + raw_url)
        else:
            # No way to resolve — skip rather than push a broken ref.
            continue
        # Filename hint helps Shopware name the imported media nicely.
        filename = absolute.rsplit("/", 1)[-1] or "image"
        media = {"url": absolute, "filename": filename}
        for key in ("file", "alt"):
            if img.get(key):
                media[key] = img[key]
        out.append({"media": media})
    return out
