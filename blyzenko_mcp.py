"""Unofficial FastMCP server for Blyzenko grocery catalog, promos, cart preview, and orders."""

from __future__ import annotations

import argparse
import html
import json
import os
import re
from contextlib import asynccontextmanager
from typing import Any

from mcp.server.fastmcp import FastMCP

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
        "Unofficial read/preview MCP for Blyzenko grocery store inventory, promos, barcodes, "
        "stores, and basket calculation. Never places orders or processes payments."
    ),
    lifespan=_lifespan,
)


@mcp.tool()
async def search_products(
    query: str = "",
    category_id: str | None = None,
    promo_only: bool = False,
    in_stock_only: bool = True,
    store_id: str | None = None,
    limit: int = 20,
    offset: int = 0,
    format: str = "md",
) -> str:
    """Search Blyzenko products with live prices, UAH/kg unit cost, discounts, and stock."""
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


@mcp.tool()
async def search_multi(
    queries: list[str],
    store_id: str | None = None,
    limit_per_query: int = 5,
) -> str:
    """Search multiple grocery items in one Blyzenko call for fast basket comparison."""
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


@mcp.tool()
async def get_promos(
    category_id: str | None = None,
    store_id: str | None = None,
    limit: int = 25,
    format: str = "md",
) -> str:
    """List currently discounted Blyzenko products sorted by highest percent off."""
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


@mcp.tool()
async def browse_categories(
    group_id: str | None = None,
    store_id: str | None = None,
    format: str = "md",
) -> str:
    """List Blyzenko aisles and categories (or narrow to one group_id)."""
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


@mcp.tool()
async def get_product(
    product_id_or_barcode: str,
    store_id: str | None = None,
    format: str = "md",
) -> str:
    """Get full details for a Blyzenko item by productId or EAN barcode."""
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


@mcp.tool()
async def find_stores(
    query: str = "",
    lat: float | None = None,
    lng: float | None = None,
    self_pickup_only: bool = False,
    limit: int = 20,
    format: str = "md",
) -> str:
    """Find Blyzenko stores by street/city or coordinates (requires authenticated session)."""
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


@mcp.tool()
async def set_store(store_id: str) -> str:
    """Pin default Blyzenko store Mongo _id locally for inventory and basket calculations."""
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


@mcp.tool()
async def preview_basket(
    items: list[dict[str, Any]],
    delivery_action: str = "self",
    bonuses_to_write_off: float = 0,
    store_id: str | None = None,
) -> str:
    """Calculate live Blyzenko basket total and bonuses via POST /orders/calculate (read-only preview)."""
    try:
        client = _get_client()
        cat = await client.get_store_catalog(store_id)
        by_id = {p.productId: p for p in cat.products}
        calc_items: list[CartCalcItem] = []
        missing: list[str] = []
        for entry in items:
            pid = str(entry.get("productId") or entry.get("id") or "")
            qty = entry.get("quantity", 1)
            prod = by_id.get(pid)
            cash_desk_id = entry.get("cashDeskId") or (prod.cashDeskId if prod else None)
            price = entry.get("price") or (prod.effective_price if prod else None)
            if not pid:
                continue
            if prod is None and cash_desk_id is None:
                missing.append(pid)
            calc_items.append(
                CartCalcItem(
                    productId=pid,
                    quantity=qty,
                    cashDeskId=cash_desk_id,
                    price=price,
                    cashdeskDiscount=float(entry.get("cashdeskDiscount", 0)),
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


@mcp.tool()
async def get_profile_and_orders(limit: int = 10, format: str = "md") -> str:
    """Show authenticated Blyzenko customer profile, saved addresses, and order history."""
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
