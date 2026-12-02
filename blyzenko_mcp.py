"""Unofficial FastMCP server for Blyzenko grocery catalog, promos, cart preview, and orders."""

from __future__ import annotations

import argparse
import html
import json
import os
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import AliasChoices, BaseModel, Field

from blyzenko_api import (
    AsyncBlyzenkoClient,
    BlyzenkoError,
    CartCalcItem,
    Product,
)
from blyzenko_api.render import (
    categories_to_html,
    categories_to_markdown,
    orders_to_markdown,
    product_to_html,
    products_to_html,
    stores_to_html,
    stores_to_markdown,
)

_WEIGHT_RE = re.compile(
    r"(\d+(?:[.,]\d+)?)\s*(кг|kg|г|гр|g|л|l|мл|ml)\b",
    re.IGNORECASE,
)


def extract_unit_price(p: Product) -> str | None:
    """Compute normalized UAH/kg or UAH/L, handling weighted kg items and packaged units."""
    if p.price_per_kg is not None:
        return f"{p.price_per_kg:.2f} UAH/kg"
    price = p.effective_price
    if not price or price <= 0:
        return None
    m = _WEIGHT_RE.search(p.name or "")
    if m:
        qty = float(m.group(1).replace(",", "."))
        u = m.group(2).lower()
        if qty > 0:
            if u in ("кг", "kg"):
                return f"{price / qty:.2f} UAH/kg"
            if u in ("г", "гр", "g"):
                return f"{price / (qty / 1000.0):.2f} UAH/kg"
            if u in ("л", "l"):
                return f"{price / qty:.2f} UAH/L"
            if u in ("мл", "ml"):
                return f"{price / (qty / 1000.0):.2f} UAH/L"
    if p.weightNetto and p.weightNetto > 0:
        return f"{price / p.weightNetto:.2f} UAH/kg"
    return None


def _format_products_ai(
    products: list[Product],
    *,
    header: str,
    store_label: str = "",
    output_format: str = "md",
) -> str:
    if output_format == "json":
        rows = []
        for p in products:
            d = p.model_dump(mode="json")
            d["effectivePrice"] = p.effective_price
            d["discountPercent"] = p.discount_percent
            d["unitPrice"] = extract_unit_price(p)
            rows.append(d)
        return json.dumps({"header": header, "store": store_label, "items": rows}, ensure_ascii=False, indent=2)
    if output_format == "html":
        return products_to_html(products, title=f"{header} {store_label}".strip())

    lines = [f"## {header}" + (f" ({store_label})" if store_label else "")]
    if not products:
        lines.append("_No matching items found._")
        return "\n".join(lines)

    lines.append("| Name | Price | Unit Price | Sale | Stock | ID |")
    lines.append("|---|---:|---:|---:|---:|---|")
    for p in products:
        price = f"{p.effective_price:.2f} UAH" if p.effective_price is not None else "—"
        if p.is_weighted:
            price += f" / {p.step_kg:g}kg"
        unit_p = extract_unit_price(p) or "—"
        reg = p.regular_step_price
        sale = (
            f"-{p.discount_percent:.0f}% (was {reg:.2f})"
            if p.discount_percent > 0 and reg
            else "—"
        )
        stock = str(p.availableQuantity) if p.availableQuantity is not None else ("yes" if p.isAvailable else "no")
        brand = f" ({p.brandName})" if p.brandName else ""
        safe_name = f"{p.name}{brand}".replace("|", "/")
        lines.append(f"| {safe_name} | {price} | {unit_p} | {sale} | {stock} | `{p.productId}` |")
    return "\n".join(lines)


class _State:
    client: AsyncBlyzenkoClient | None = None


_state = _State()


def _get_client() -> AsyncBlyzenkoClient:
    if _state.client is None:
        _state.client = AsyncBlyzenkoClient(
            token=os.environ.get("BLYZENKO_TOKEN"),
            store_id=os.environ.get("BLYZENKO_STORE_ID"),
        )
    return _state.client


@asynccontextmanager
async def _lifespan(_: FastMCP):
    try:
        yield
    finally:
        if _state.client is not None:
            await _state.client.aclose()
            _state.client = None


mcp = FastMCP(
    "blyzenko-mcp",
    instructions=(
        "Unofficial MCP for Blyzenko grocery catalog, promos, barcodes, stores, live basket calculation, "
        "order details, and in-store cash pickup checkout ('Оплата на касі'). "
        "Blyzenko has no tomorrow or time-slot picker: packing starts immediately (~25 min) during ~09:00-21:00 "
        "and orders wait up to 6 hours ('selfPickupWaitMinutes': 360). If the user wants pickup tomorrow, "
        "preview/stage the list now and wait until ~25-30 min before pickup to submit. "
        "Always preview totals, store, items, and pickup wait window and ask for explicit user confirmation "
        "before calling submit_pickup_order(confirm_purchase=True) or cancel_order(confirm_cancel=True)."
    ),
    lifespan=_lifespan,
)


# Shared parameter types: every tool argument carries its own schema description.
Format = Annotated[
    Literal["md", "json", "html"],
    Field(description="Output format: 'md' (compact Markdown table, best for reasoning), 'json' (raw fields), 'html' (standalone page for a human)."),
]
StoreId = Annotated[
    str | None,
    Field(description="Blyzenko store Mongo _id (24 hex chars, from find_stores). Omit to use the store pinned with set_store / BLYZENKO_STORE_ID."),
]
CategoryId = Annotated[
    str | None,
    Field(description="Category id from browse_categories to restrict results to one aisle."),
]

_READ = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True)


class BasketLine(BaseModel):
    """One basket line for preview_basket / submit_pickup_order."""

    productId: str = Field(
        validation_alias=AliasChoices("productId", "id"),
        description="Blyzenko productId from search results (the `ID` column).",
    )
    quantity: float = Field(1, description="Pieces, or kg for weighted goods (use the item's step, e.g. 0.5).")
    cashDeskId: str | int | None = Field(None, description="Optional; filled from the catalog when omitted.")
    price: float | None = Field(None, description="Optional; filled from the catalog when omitted.")
    cashdeskDiscount: float = Field(0, description="Optional extra till discount; normally 0.")


def _lines(items: list[Any]) -> list[BasketLine]:
    """Accept validated lines or plain dicts (direct Python callers skip MCP validation)."""
    return [x if isinstance(x, BasketLine) else BasketLine.model_validate(x) for x in items]


@mcp.tool(title="Search Blyzenko products", annotations=_READ)
async def search_products(
    query: Annotated[str, Field(description="Search text in Ukrainian or English, e.g. 'кабаноси'. Empty with category_id lists that aisle.")] = "",
    category_id: CategoryId = None,
    promo_only: Annotated[bool, Field(description="True = only discounted items.")] = False,
    in_stock_only: Annotated[bool, Field(description="True (default) hides items the store has run out of. Set False to see everything in the catalog.")] = True,
    store_id: StoreId = None,
    limit: Annotated[int, Field(ge=1, le=200, description="Maximum items returned.")] = 20,
    offset: Annotated[int, Field(ge=0, description="Skip this many results, for paging.")] = 0,
    format: Format = "md",
) -> str:
    """Search one Blyzenko store's catalog for a product; returns price (per pack or per kg step), UAH/kg unit price, discount vs regular price, stock count and productId.

    Use for one item or one aisle (with category_id). For a whole shopping list use search_multi; for
    one known id or barcode use get_product. The store catalog is cached in memory, so repeat calls are
    fast. Read-only.
    """
    try:
        client = _get_client()
        cat = await client.get_store_catalog(store_id)
        items = client._filter_and_score_products(
            cat.products,
            query=query,
            category_id=category_id,
            promo_only=promo_only,
            in_stock_only=in_stock_only,
            limit=limit,
            offset=offset,
        )
        store_label = f"#{cat.store.shopNumber or cat.store.resolved_id} · {cat.store.address}".strip(" ·")
        return _format_products_ai(
            items,
            header=f"Blyzenko Search: {query or 'all'}",
            store_label=store_label,
            output_format=format,
        )
    except (BlyzenkoError, ValueError) as exc:
        return f"Blyzenko error: {exc}"


@mcp.tool(title="Search a shopping list at Blyzenko", annotations=_READ)
async def search_multi(
    queries: Annotated[
        list[str],
        Field(min_length=1, description="One search text per list item, e.g. ['рис', 'філе куряче', 'яйця']. Items past the first 30 are ignored."),
    ],
    store_id: StoreId = None,
    limit_per_query: Annotated[int, Field(ge=1, le=20, description="Top in-stock matches returned per query.")] = 5,
) -> str:
    """Search a whole shopping list (up to 30 queries) in one Blyzenko store with a single call.

    Prefer this over repeated search_products when pricing a list or comparing against another store.
    Returns a short section per query with in-stock matches only: name, price, UAH/kg, discount,
    quantity left and productId (feed those ids to preview_basket). Read-only.
    """
    try:
        client = _get_client()
        cat = await client.get_store_catalog(store_id)
        store_label = f"#{cat.store.shopNumber or cat.store.resolved_id} · {cat.store.address}".strip(" ·")
        sections = [f"## Blyzenko Batch Search ({store_label})"]
        for q in queries[:30]:
            hits = client._filter_and_score_products(cat.products, query=q, in_stock_only=True, limit=limit_per_query)
            sections.append(f"\n### {q}")
            if not hits:
                sections.append("_No in-stock matches._")
                continue
            for p in hits:
                price = f"{p.effective_price:.2f} UAH" if p.effective_price is not None else "—"
                if p.is_weighted:
                    price += f"/{p.step_kg:g}kg"
                unit_p = extract_unit_price(p)
                unit_s = f" ({unit_p})" if unit_p else ""
                sale = f" [-{p.discount_percent:.0f}%]" if p.discount_percent > 0 else ""
                sections.append(f"- **{p.name}** — {price}{unit_s}{sale} qty:{p.availableQuantity} `id:{p.productId}`")
        return "\n".join(sections)
    except (BlyzenkoError, ValueError) as exc:
        return f"Blyzenko error: {exc}"


@mcp.tool(title="List Blyzenko deals", annotations=_READ)
async def get_promos(
    category_id: CategoryId = None,
    store_id: StoreId = None,
    limit: Annotated[int, Field(ge=1, le=200, description="Maximum items returned.")] = 25,
    format: Format = "md",
) -> str:
    """List the discounted, in-stock items at a Blyzenko store, biggest percentage off first.

    Use to answer 'what's on sale' or to hunt deals in one aisle (category_id). Same columns as
    search_products. To check whether one specific item is discounted, search for it instead. Read-only.
    """
    try:
        client = _get_client()
        cat = await client.get_store_catalog(store_id)
        items = client._filter_and_score_products(
            cat.products,
            category_id=category_id,
            promo_only=True,
            in_stock_only=True,
            limit=limit,
        )
        store_label = f"#{cat.store.shopNumber or cat.store.resolved_id} · {cat.store.address}".strip(" ·")
        return _format_products_ai(items, header="Blyzenko Promos", store_label=store_label, output_format=format)
    except (BlyzenkoError, ValueError) as exc:
        return f"Blyzenko error: {exc}"


@mcp.tool(title="Browse Blyzenko categories", annotations=_READ)
async def browse_categories(
    group_id: Annotated[str | None, Field(description="Show only this top-level aisle group. Omit for all groups.")] = None,
    store_id: StoreId = None,
    format: Format = "md",
) -> str:
    """List a Blyzenko store's aisles (groups) and their categories with ids.

    Use the category ids with search_products(category_id=...) or get_promos(category_id=...) to see
    what an aisle holds. Use search_products directly when the user names a product. Read-only.
    """
    try:
        client = _get_client()
        cat = await client.get_store_catalog(store_id)
        groups = [g for g in cat.groups if not group_id or g.groupId == group_id]
        if format == "json":
            return json.dumps([g.model_dump(mode="json") for g in groups], ensure_ascii=False, indent=2)
        if format == "html":
            return categories_to_html(groups, store=cat.store)
        return categories_to_markdown(groups)
    except (BlyzenkoError, ValueError) as exc:
        return f"Blyzenko error: {exc}"


@mcp.tool(title="Get Blyzenko product details", annotations=_READ)
async def get_product(
    product_id_or_barcode: Annotated[
        str,
        Field(description="Blyzenko productId from a search result, or the EAN barcode printed on the pack (8+ digits)."),
    ],
    store_id: StoreId = None,
    format: Format = "md",
) -> str:
    """Get everything about one Blyzenko item: price and discount, UAH/kg, stock and sale step, brand, country, weight, barcode, description.

    Use when you already have an id or barcode (e.g. the user scans a pack); use search_products when
    you only have a name. Prices and stock are for the given store. Returns 'Product not found' if the
    store doesn't carry it. Read-only.
    """
    try:
        client = _get_client()
        key = product_id_or_barcode.strip()
        prod = await client.get_product_by_barcode(key, store_id=store_id) if (key.isdigit() and len(key) >= 8) else None
        if prod is None:
            prod = await client.get_product(key, store_id=store_id)
        if prod is None:
            return f"Product not found: {product_id_or_barcode}"
        if format == "json":
            d = prod.model_dump(mode="json")
            d["unitPrice"] = extract_unit_price(prod)
            return json.dumps(d, ensure_ascii=False, indent=2)
        if format == "html":
            return product_to_html(prod)
        unit_p = extract_unit_price(prod) or "—"
        reg = prod.regular_step_price
        return "\n".join([
            f"## {prod.name}",
            f"- **Price**: {prod.effective_price} UAH (regular: {reg}, sale: -{prod.discount_percent:.0f}%)",
            f"- **Unit price**: {unit_p}",
            f"- **Stock**: {prod.availableQuantity} {prod.measurementUnit or ''} (step: {prod.multiplicityDelivery or 1})",
            f"- **Brand / Country**: {prod.brandName or '—'} / {prod.country or '—'}",
            f"- **Weight**: {prod.weightNetto or prod.weight or '—'} kg | **Barcode**: `{prod.barCode or '—'}`",
            f"- **IDs**: `productId:{prod.productId}` `cashDeskId:{prod.cashDeskId}`",
            f"- **Description**: {prod.description or '—'}",
        ])
    except (BlyzenkoError, ValueError) as exc:
        return f"Blyzenko error: {exc}"


@mcp.tool(title="Find Blyzenko stores", annotations=_READ)
async def find_stores(
    query: Annotated[str, Field(description="Street or city fragment to filter by, e.g. 'Міхновських'. Applied in every mode.")] = "",
    lat: Annotated[float | None, Field(description="Latitude; with lng, lists stores near that point.")] = None,
    lng: Annotated[float | None, Field(description="Longitude; with lat, lists stores near that point.")] = None,
    self_pickup_only: Annotated[bool, Field(description="True = only stores that accept pickup orders (takes precedence over lat/lng).")] = False,
    limit: Annotated[int, Field(ge=1, le=200, description="Maximum stores returned.")] = 20,
    format: Format = "md",
) -> str:
    """Find Blyzenko stores and their ids, by address text, by coordinates, or only those taking pickup orders.

    Use it to get the store_id for set_store and the store_id parameters of other tools. Needs a
    logged-in session (run `blyzenko login` once). Read-only.
    """
    try:
        client = _get_client()
        if self_pickup_only:
            stores = await client.get_self_pickup_stores()
        elif lat is not None and lng is not None:
            stores = await client.get_stores_in_radius(lat, lng)
        else:
            stores = await client.get_stores()
        q_l = query.strip().lower()
        if q_l:
            stores = [
                s
                for s in stores
                if q_l in s.address.lower() or q_l in json.dumps(s.fullAddress, ensure_ascii=False).lower()
            ]
        stores = stores[:limit]
        if format == "json":
            return json.dumps([s.model_dump(mode="json") for s in stores], ensure_ascii=False, indent=2)
        if format == "html":
            return stores_to_html(stores)
        return stores_to_markdown(stores)
    except (BlyzenkoError, ValueError) as exc:
        return f"Blyzenko error: {exc}"


@mcp.tool(
    title="Set default Blyzenko store",
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True),
)
async def set_store(
    store_id: Annotated[str, Field(description="Store Mongo _id (24 hex chars) from find_stores.")],
) -> str:
    """Make a Blyzenko store the default for every other tool.

    Saves the id to the local session file (persists across restarts, replaces the previous default)
    and reloads that store's catalog. Only changes local state, not the Blyzenko account. Get the id
    from find_stores first.
    """
    try:
        client = _get_client()
        client.session.store_id = store_id.strip()
        client.session_store.save(client.session)
        cat = await client.get_store_catalog(client.session.store_id, force_refresh=True)
        return (
            f"Pinned Blyzenko store `{client.session.store_id}` "
            f"(#{cat.store.shopNumber} · {cat.store.address}, {len(cat.products)} products)."
        )
    except (BlyzenkoError, ValueError) as exc:
        return f"Blyzenko error: {exc}"


def _basket_file(client: AsyncBlyzenkoClient) -> Path:
    env_p = os.environ.get("BLYZENKO_BASKET_FILE")
    if env_p:
        return Path(env_p)
    sess_path = getattr(getattr(client, "session_store", None), "path", None)
    base_dir = sess_path.parent if isinstance(sess_path, Path) else (Path.home() / ".config" / "blyzenko")
    return base_dir / "basket.json"


def _load_saved_basket(client: AsyncBlyzenkoClient) -> list[BasketLine]:
    path = _basket_file(client)
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        rows = raw.get("items", []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
        return _lines([r for r in rows if isinstance(r, (dict, BasketLine))])
    except Exception:
        return []


def _save_saved_basket(client: AsyncBlyzenkoClient, saved: list[BasketLine]) -> None:
    path = _basket_file(client)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"items": [ln.model_dump(mode="json") for ln in saved]}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _resolve_basket_lines(items: list[Any] | None, client: AsyncBlyzenkoClient) -> list[BasketLine]:
    return _load_saved_basket(client) if items is None else _lines(items)


@mcp.tool(
    title="Manage saved Blyzenko basket",
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=True),
)
async def manage_basket(
    action: Annotated[
        Literal["get", "set", "add", "remove", "clear", "reorder"],
        Field(description="'get' reads saved basket; 'set' replaces lines; 'add' merges quantities; 'remove' drops productIds; 'clear' empties; 'reorder' copies items from order_id."),
    ] = "get",
    items: Annotated[
        list[BasketLine] | None,
        Field(description="Lines for 'set', 'add', or 'remove'. Setting quantity<=0 drops that line."),
    ] = None,
    order_id: Annotated[
        str | None,
        Field(description="Past order id from get_profile_and_orders, required when action='reorder'."),
    ] = None,
    clear: Annotated[bool, Field(description="True empties saved basket before applying action/items.")] = False,
    store_id: StoreId = None,
    format: Annotated[Literal["md", "json"], Field(description="'md' for a readable summary with live store prices, 'json' for raw lines.")] = "md",
) -> str:
    """Build, save locally, or reorder a Blyzenko shopping basket across turns (e.g. stage tonight for tomorrow's pickup).

    Blyzenko has no server-side cart API, so this persists lines locally beside the session and lets
    preview_basket and submit_pickup_order run without re-passing items. Reads the store catalog to
    show live prices and stock. Never places an order.
    """
    try:
        client = _get_client()
        saved = [] if (clear or action == "clear") else _load_saved_basket(client)
        incoming = _lines(items) if items else []

        if action == "reorder":
            if not order_id or not order_id.strip():
                return "Blyzenko error: order_id is required when action='reorder'."
            order = await client.get_order(order_id.strip())
            order_prods = order.get("products", []) if isinstance(order, dict) else []
            saved = [
                BasketLine(productId=str(p["productId"]), quantity=float(p.get("quantity") or 1))
                for p in order_prods
                if isinstance(p, dict) and p.get("productId")
            ]
        elif action == "set":
            saved = [ln for ln in incoming if ln.quantity > 0]
        elif action == "add":
            by_pid: dict[str, BasketLine] = {ln.productId: ln for ln in saved}
            for ln in incoming:
                if ln.quantity <= 0:
                    by_pid.pop(ln.productId, None)
                elif ln.productId in by_pid:
                    prev = by_pid[ln.productId]
                    by_pid[ln.productId] = BasketLine(
                        productId=ln.productId,
                        quantity=round(prev.quantity + ln.quantity, 4),
                        cashDeskId=ln.cashDeskId or prev.cashDeskId,
                        price=ln.price if ln.price is not None else prev.price,
                        cashdeskDiscount=ln.cashdeskDiscount,
                    )
                else:
                    by_pid[ln.productId] = ln
            saved = list(by_pid.values())
        elif action == "remove":
            drop_ids = {ln.productId for ln in incoming}
            saved = [ln for ln in saved if ln.productId not in drop_ids]

        if action != "get" or clear:
            _save_saved_basket(client, saved)

        if not saved:
            return json.dumps({"items": [], "estimatedTotalUah": 0.0}, indent=2) if format == "json" else "## Blyzenko Saved Basket\n_Basket is empty._"

        cat = await client.get_store_catalog(store_id)
        by_id = {p.productId: p for p in cat.products}
        enriched: list[dict[str, Any]] = []
        est_total = 0.0
        for ln in saved:
            p = by_id.get(ln.productId)
            unit_p = (p.effective_price if p else None) or ln.price or 0.0
            line_sum = round(float(unit_p) * float(ln.quantity), 2)
            est_total += line_sum
            enriched.append(
                {
                    "productId": ln.productId,
                    "name": p.name if p else ln.productId,
                    "quantity": ln.quantity,
                    "unitPriceUah": unit_p,
                    "lineTotalUah": line_sum,
                    "inStock": bool(p and p.isAvailable) if p else None,
                }
            )
        est_total = round(est_total, 2)
        if format == "json":
            return json.dumps({"store": f"#{cat.store.shopNumber} · {cat.store.address}", "items": enriched, "estimatedTotalUah": est_total}, ensure_ascii=False, indent=2)
        md_lines = [f"## Blyzenko Saved Basket (#{cat.store.shopNumber} · {cat.store.address})"]
        for row in enriched:
            stock_note = "" if row["inStock"] is not False else " **[OUT OF STOCK]**"
            md_lines.append(f"- **{row['name']}** × {row['quantity']} — {row['lineTotalUah']:.2f} UAH{stock_note} `id:{row['productId']}`")
        md_lines.append(f"\nEstimated subtotal: **{est_total:.2f} UAH** (call `preview_basket()` for live loyalty discounts)")
        return "\n".join(md_lines)
    except (BlyzenkoError, ValueError) as exc:
        return f"Blyzenko error: {exc}"


@mcp.tool(title="Price a Blyzenko basket", annotations=_READ)
async def preview_basket(
    items: Annotated[
        list[BasketLine] | None,
        Field(description="Optional basket lines. Omit to price the saved basket from manage_basket."),
    ] = None,
    delivery_action: Annotated[
        Literal["self", "in-market", "courier"],
        Field(description="How the order would be received: 'self' = pickup (default), 'in-market' = in-store, 'courier' = delivery."),
    ] = "self",
    bonuses_to_write_off: Annotated[float, Field(ge=0, description="Loyalty bonuses (UAH) to spend; 0 = keep them.")] = 0,
    store_id: StoreId = None,
) -> str:
    """Ask Blyzenko to price a basket exactly as checkout would: total, discounts, loyalty bonuses available. Places nothing.

    Uses passed items or the saved basket from manage_basket. Use this to check a planned list's
    real total (till discounts included) before proposing it. submit_pickup_order with
    confirm_purchase=False then gives the full order review. Needs login.
    """
    try:
        client = _get_client()
        resolved = _resolve_basket_lines(items, client)
        if not resolved:
            return "Provide at least one item like [{'productId': '...', 'quantity': 1}] or save items via manage_basket first."
        cat = await client.get_store_catalog(store_id)
        by_id = {p.productId: p for p in cat.products}
        calc_items: list[CartCalcItem] = []
        missing: list[str] = []
        for line in resolved:
            pid = line.productId.strip()
            prod = by_id.get(pid)
            cash_desk_id = line.cashDeskId or (prod.cashDeskId if prod else None)
            price = line.price or (prod.effective_price if prod else None)
            if not pid:
                continue
            if prod is None and cash_desk_id is None:
                missing.append(pid)
            calc_items.append(
                CartCalcItem(
                    productId=pid,
                    quantity=line.quantity,
                    cashDeskId=cash_desk_id,
                    price=price,
                    cashdeskDiscount=line.cashdeskDiscount,
                )
            )
        if not calc_items:
            return "Provide at least one item like [{'productId': '...', 'quantity': 1}]."
        target_sid = store_id or cat.store.resolved_id or client.session.store_id
        res = await client.calculate_order(
            calc_items,
            store_id=target_sid,
            delivery_action=delivery_action,
            bonuses_to_write_off=bonuses_to_write_off,
        )
        try:
            await client.cancel_calculate()
        except Exception:
            pass
        if isinstance(res, dict):
            # Blyzenko /orders/calculate returns money amounts in kopiykas (1 UAH = 100).
            amount_kop = res.get("Amount")
            total_kop = res.get("TotalPaidAmount")
            bonus_kop = res.get("AvailableBonuses")
            summary = {
                "store": f"#{cat.store.shopNumber} · {cat.store.address}",
                "amountUah": round(amount_kop / 100.0, 2) if isinstance(amount_kop, (int, float)) else None,
                "totalPaidUah": round(total_kop / 100.0, 2) if isinstance(total_kop, (int, float)) else None,
                "availableBonusesUah": round(bonus_kop / 100.0, 2) if isinstance(bonus_kop, (int, float)) else None,
                "unmatchedCatalogIds": missing,
                "raw": res,
            }
            return json.dumps(summary, ensure_ascii=False, indent=2)
        return json.dumps(res, ensure_ascii=False, indent=2)
    except (BlyzenkoError, ValueError) as exc:
        return f"Blyzenko error: {exc}"


_ORDER_STATUS_LABELS: dict[str, str] = {
    "created": "Замовлення створено",
    "pickup": "Збір замовлення (~20 хв)",
    "pickuped": "Очікує фіскалізації чеку",
    "checked": "Готове — можна забирати на касі",
    "payment-waiting": "Очікує оплати",
    "paid": "Сплачено",
    "delivery": "Кур'єр доставляє",
    "completed": "Виконано",
    "canceled": "Скасовано",
}


@mcp.tool(title="Get Blyzenko account and orders", annotations=_READ)
async def get_profile_and_orders(
    limit: Annotated[int, Field(ge=1, le=100, description="How many past orders to include (newest first). Active orders are always shown.")] = 10,
    format: Annotated[Literal["md", "json"], Field(description="'md' for a readable summary, 'json' for raw profile and order data.")] = "md",
) -> str:
    """Show the logged-in Blyzenko account: name, phone, loyalty card, saved addresses, active orders and order history.

    Use it to find order ids or see what the user bought before. For one order's full detail (items,
    status, pickup window, receipt) use get_order_details. Needs login. Read-only.
    """
    try:
        client = _get_client()
        prof = await client.get_profile()
        orders = await client.get_orders()
        active = await client.get_active_orders()
        if format == "json":
            return json.dumps(
                {
                    "profile": prof,
                    "active_orders": [o.model_dump(mode="json") for o in active],
                    "orders": [o.model_dump(mode="json") for o in orders[:limit]],
                },
                ensure_ascii=False,
                indent=2,
            )
        addrs = (prof.get("addresses") or []) if isinstance(prof, dict) else []
        lines = [
            f"## Blyzenko Account ({prof.get('name') or '?'} · {prof.get('phone') or ''})",
            f"- Loyalty: `{prof.get('loyality')}` | Saved addresses: {len(addrs)}",
        ]
        if active:
            lines.append("\n### Active Orders")
            lines.append(orders_to_markdown(active))
        lines.append(f"\n### Order History ({len(orders)} total)")
        lines.append(orders_to_markdown(orders[:limit]))
        return "\n".join(lines)
    except (BlyzenkoError, ValueError) as exc:
        return f"Blyzenko error: {exc}"


@mcp.tool(title="Get one Blyzenko order", annotations=_READ)
async def get_order_details(
    order_id: Annotated[str, Field(description="Order id from get_profile_and_orders or from submit_pickup_order's response.")],
    include_receipt: Annotated[bool, Field(description="Also fetch the till receipt (exists once the order is paid).")] = True,
) -> str:
    """Show one Blyzenko order in full: status with a Ukrainian label (e.g. 'checked' = ready to collect), items, how long the store holds it, and the receipt.

    Use after submit_pickup_order to tell the user when to walk over, or to inspect a past order.
    Needs login. Read-only.
    """
    try:
        client = _get_client()
        order = await client.get_order(order_id)
        settings: dict[str, Any] = {}
        try:
            gs = await client.get_global_settings()
            if isinstance(gs, dict):
                settings = gs
        except BlyzenkoError:
            pass
        receipt: Any = None
        if include_receipt:
            try:
                receipt = await client.get_order_receipt(order_id)
            except BlyzenkoError:
                pass
        status_code = str(order.get("status") or "") if isinstance(order, dict) else ""
        return json.dumps(
            {
                "order_id": order_id,
                "status": status_code,
                "status_label": _ORDER_STATUS_LABELS.get(status_code, status_code),
                "self_pickup_wait_minutes": settings.get("selfPickupWaitMinutes"),
                "status_timings_minutes": settings.get("statusTimings"),
                "order": order,
                "receipt": receipt,
            },
            ensure_ascii=False,
            indent=2,
        )
    except (BlyzenkoError, ValueError) as exc:
        return f"Blyzenko error: {exc}"


@mcp.tool(
    title="Place a Blyzenko pickup order",
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True),
)
async def submit_pickup_order(
    items: Annotated[
        list[BasketLine] | None,
        Field(description="Optional basket lines. Omit to submit the saved basket from manage_basket."),
    ] = None,
    store_id: StoreId = None,
    delivery_action: Annotated[
        Literal["self", "in-market"],
        Field(description="'self' = pickup order (default); 'in-market' = in-store order. Courier delivery is not supported here."),
    ] = "self",
    payment: Annotated[Literal["cash"], Field(description="Only 'cash' (pay at till on pickup / Оплата на касі). Online card payment is disabled.")] = "cash",
    no_products: Annotated[
        Literal["phone", "offer", "skip"],
        Field(description="If an item is out of stock: 'phone' = staff call the user, 'offer' = staff offer a replacement (app default), 'skip' = drop the item."),
    ] = "offer",
    no_feedback: Annotated[
        Literal["cancel", "relative"],
        Field(description="If the user doesn't answer about a missing item: 'cancel' = leave it out, 'relative' = put in a similar item."),
    ] = "cancel",
    bonuses_to_write_off: Annotated[float, Field(ge=0, description="Loyalty bonuses (UAH) to spend; 0 = keep them.")] = 0,
    is_include_package: Annotated[bool, Field(description="True = store packs into a bag (may be charged); False = no bag.")] = True,
    comment: Annotated[str, Field(description="Optional note for the picker.")] = "",
    confirm_purchase: Annotated[
        bool,
        Field(description="False (default) = dry run that returns the full order for review. True = really place it; only after the user approved that exact review."),
    ] = False,
) -> str:
    """Place a Blyzenko pickup order for the given items, paid in cash at the till. Two steps.

    1) confirm_purchase=False: nothing is sent; returns store, items, priced total, estimated ready
    time and how long the store holds it. 2) After an explicit yes, the same call with
    confirm_purchase=True creates a real order. Blyzenko has no time slots: picking starts at once
    (~25 min, roughly 09:00-21:00) and the order waits up to 6 h, so for a later pickup submit shortly
    before the user wants to go. Needs login.
    """
    try:
        client = _get_client()
        resolved = _resolve_basket_lines(items, client)
        if not resolved:
            return "Blyzenko error: Basket is empty. Pass items or save a basket with manage_basket first."
        cat = await client.get_store_catalog(store_id)
        by_id = {p.productId: p for p in cat.products}
        target_sid = store_id or cat.store.resolved_id or client.session.store_id
        if not target_sid:
            return "Blyzenko error: No store_id resolved."

        order_items: list[tuple[Product, float | int]] = []
        calc_items: list[CartCalcItem] = []
        missing: list[str] = []
        for line in resolved:
            pid = line.productId.strip()
            qty = line.quantity
            if not pid:
                continue
            prod = by_id.get(pid)
            if prod is None:
                missing.append(pid)
                continue
            order_items.append((prod, qty))
            calc_items.append(
                CartCalcItem(
                    productId=prod.productId,
                    quantity=qty,
                    cashDeskId=prod.cashDeskId,
                    price=prod.price if prod.price is not None else prod.effective_price,
                    cashdeskDiscount=line.cashdeskDiscount,
                )
            )

        if not order_items:
            return "Blyzenko error: Provide valid catalog items like [{'productId': '...', 'quantity': 1}]."

        gs: dict[str, Any] = {}
        try:
            raw_gs = await client.get_global_settings()
            if isinstance(raw_gs, dict):
                gs = raw_gs
        except BlyzenkoError:
            pass

        calc = await client.calculate_order(
            calc_items,
            store_id=target_sid,
            delivery_action=delivery_action,
            bonuses_to_write_off=bonuses_to_write_off,
        )
        try:
            await client.cancel_calculate()
        except Exception:
            pass

        payload = client.build_order_payload(
            order_items,
            store_id=target_sid,
            calc_response=calc if isinstance(calc, dict) else None,
            global_settings=gs,
            delivery=delivery_action,
            payment=payment,
            no_products=no_products,
            no_feedback=no_feedback,
            bonuses_to_write_off=bonuses_to_write_off,
            comment=comment,
            is_include_package=is_include_package,
        )

        if not confirm_purchase or missing:
            timings = gs.get("statusTimings") or {}
            est_prep = int(timings.get("created", 5)) + int(timings.get("pickup", 20))
            return json.dumps(
                {
                    "status": "staged_review_required" if not missing else "unmatched_items",
                    "action_required": (
                        "Ask user to confirm store, exact items, total UAH, 'Оплата на касі' ('cash'), "
                        "replacement preference, and pickup window before calling submit_pickup_order(confirm_purchase=True)."
                    ),
                    "store": f"#{cat.store.shopNumber} · {cat.store.address}",
                    "store_id": target_sid,
                    "unmatchedCatalogIds": missing,
                    "estimated_ready_minutes": est_prep,
                    "pickup_hold_minutes": gs.get("selfPickupWaitMinutes", 360),
                    "pickup_hours_utc": gs.get("self"),
                    "payment_label": "Оплата на касі" if payment == "cash" else "Онлайн оплата",
                    "price_summary": payload["price"],
                    "weight_kg": payload["weight"],
                    "actions": payload["actions"],
                    "items": [
                        {
                            "productId": line["productId"],
                            "name": line["name"],
                            "qty": line["quantity"],
                            "unit": line["measurementUnit"],
                            "price": line["price"],
                            "sum": line["sum"],
                        }
                        for line in payload["products"]
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )

        res = await client.create_order(payload, confirm_purchase=True)
        return json.dumps(
            {
                "status": "submitted",
                "store": f"#{cat.store.shopNumber} · {cat.store.address}",
                "price": payload["price"],
                "actions": payload["actions"],
                "response": res,
            },
            ensure_ascii=False,
            indent=2,
        )
    except (BlyzenkoError, ValueError) as exc:
        return f"Blyzenko error: {exc}"


@mcp.tool(
    title="Cancel a Blyzenko order",
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=True),
)
async def cancel_order(
    order_id: Annotated[str, Field(description="Active order id from get_profile_and_orders. Leave empty to just list cancel reasons.")] = "",
    cancel_reason: Annotated[str | None, Field(description="Reason value from the cancel_reasons list this tool returns, e.g. 'Передумав/-ла замовляти'.")] = None,
    comment: Annotated[str, Field(description="Optional free-text explanation sent with the cancellation.")] = "",
    confirm_cancel: Annotated[bool, Field(description="False (default) = only returns the reasons list and asks for confirmation. True = really cancel.")] = False,
) -> str:
    """Cancel an active Blyzenko order. Two steps, and cancelling cannot be undone.

    1) Call without confirm_cancel: nothing changes; returns Blyzenko's cancel reasons. 2) After the
    user explicitly agrees, call with order_id, a reason and confirm_cancel=True. Only orders not yet
    completed can be cancelled. Needs login.
    """
    try:
        client = _get_client()
        reasons = await client.get_cancel_reasons()
        if not confirm_cancel or not order_id.strip():
            return json.dumps(
                {
                    "status": "confirmation_required",
                    "order_id": order_id or None,
                    "cancel_reasons": reasons,
                    "note": "Call again with confirm_cancel=True only after user confirms canceling this Blyzenko order.",
                },
                ensure_ascii=False,
                indent=2,
            )
        res = await client.cancel_order(
            order_id,
            cancel_reason=cancel_reason,
            comment=comment,
            confirm_cancel=True,
        )
        return json.dumps({"status": "canceled", "order_id": order_id, "response": res}, ensure_ascii=False, indent=2)
    except (BlyzenkoError, ValueError) as exc:
        return f"Blyzenko error: {exc}"


@mcp.resource(
    "blyzenko://guide/pickup-rules",
    name="blyzenko_pickup_rules",
    title="Blyzenko Pickup Timing & Checkout Rules",
    description="Reference guide for Blyzenko instant packing, 6-hour pickup hold window, replacement actions, and status flow.",
    mime_type="application/json",
)
def blyzenko_pickup_rules_resource() -> str:
    """Return structured pickup constraints and action enums for Blyzenko orders."""
    return json.dumps(
        {
            "scheduling": "No tomorrow or hourly time-slot picker. Packing starts immediately (~25 min) during ~09:00-21:00 and waits up to 360 minutes (6 hours).",
            "tomorrow_workflow": "Use manage_basket to save the shopping list tonight, then call submit_pickup_order ~25-30 min before pickup tomorrow.",
            "payment_supported_in_mcp": {"cash": "Оплата на касі (pay at pickup till)"},
            "no_products": {"offer": "Offer replacement", "skip": "Remove missing item", "phone": "Call user"},
            "no_feedback": {"cancel": "Drop item if unreachable", "relative": "Pick similar replacement"},
            "two_step_gate": "Call submit_pickup_order(confirm_purchase=False) first; submit only after explicit user confirmation.",
        },
        ensure_ascii=False,
        indent=2,
    )


@mcp.prompt(
    name="shop_blyzenko_list",
    title="Optimize Blyzenko Shopping List",
    description="Search a multi-item list at Blyzenko, compare UAH/kg unit prices, and save the chosen picks into manage_basket.",
)
def shop_blyzenko_list_prompt(
    items_query: Annotated[str, Field(description="Comma-separated grocery items to search and compare, e.g. 'молоко, яйця, хліб'.")],
) -> str:
    """Prompt template guiding batch search, deal ranking, and local basket staging at Blyzenko."""
    return (
        f"Compare in-stock prices at the pinned Blyzenko store for: {items_query}.\n"
        "1. Call search_multi in one call (add get_promos if checking yellow-label deals).\n"
        "2. Compare UAH/kg or UAH/L unit prices and pick only in-stock items.\n"
        "3. Save approved picks with manage_basket(action='set') and run preview_basket() for real till discounts."
    )


@mcp.prompt(
    name="prepare_blyzenko_pickup",
    title="Prepare Blyzenko Cash Pickup",
    description="Review saved basket, live till total, immediate-prep timing, and 6-hour hold window before submitting cash pickup.",
)
def prepare_blyzenko_pickup_prompt(
    notes: Annotated[str, Field(description="Optional timing note, e.g. 'collecting in 30 minutes' or 'planning for tomorrow morning'.")] = "",
) -> str:
    """Prompt template enforcing immediate-prep timing checks and two-step cash pickup confirmation."""
    return (
        f"Prepare Blyzenko cash-on-pickup order ('Оплата на касі'). User note: {notes or 'none'}.\n"
        "1. Call manage_basket(action='get').\n"
        "2. If user plans to collect tomorrow, stop after preview_basket() — do NOT submit tonight since Blyzenko packs immediately and holds 6 hours.\n"
        "3. For pickup now (~25 min prep, ~09:00-21:00), call submit_pickup_order(confirm_purchase=False) and ask explicit confirmation before confirm_purchase=True."
    )


def main() -> None:
    """Run blyzenko-mcp stdio MCP server (boots cleanly even without auth)."""
    parser = argparse.ArgumentParser(prog="blyzenko-mcp")
    parser.add_argument("--store-id", help="Default Blyzenko store Mongo _id")
    args, _ = parser.parse_known_args()
    if args.store_id:
        os.environ["BLYZENKO_STORE_ID"] = args.store_id
    mcp.run()


if __name__ == "__main__":
    main()
