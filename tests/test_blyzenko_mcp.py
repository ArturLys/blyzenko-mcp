"""Tests for blyzenko-mcp: keyless stdio boot, unit pricing, and live tool calls."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

import blyzenko_mcp
from blyzenko_api import Product
from blyzenko_mcp import extract_unit_price, mcp


def test_extract_unit_price() -> None:
    p1 = Product(productId="1", name="Молоко Галичина 900г", price=45.0, weightNetto=0.9)
    assert extract_unit_price(p1) == "50.00 UAH/kg"
    p2 = Product(productId="2", name="Вода Моршинська 1.5л", price=22.5)
    assert extract_unit_price(p2) == "15.00 UAH/L"
    p3 = Product(
        productId="3",
        name="Філе Куряче ваг ~500г",
        measurementUnit="кг",
        multiplicityDelivery=0.5,
        weightNetto=0.5,
        price=137.495,
        discount={"amount": 27.499, "amountPerKg": 274.99, "percent": 20.29},
    )
    assert extract_unit_price(p3) == "274.99 UAH/kg"


def test_keyless_stdio_boot_and_list_tools(tmp_path: Path) -> None:
    async def _run() -> None:
        env = {k: v for k, v in os.environ.items() if not k.startswith("BLYZENKO_")}
        env["BLYZENKO_SESSION_FILE"] = str(tmp_path / "nonexistent.json")
        server = StdioServerParameters(
            command=sys.executable,
            args=["-m", "blyzenko_mcp"],
            cwd=str(Path(blyzenko_mcp.__file__).resolve().parent),
            env=env,
        )
        async with stdio_client(server) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools_resp = await session.list_tools()
                names = {t.name for t in tools_resp.tools}
                assert {
                    "search_products",
                    "search_multi",
                    "get_promos",
                    "browse_categories",
                    "get_product",
                    "find_stores",
                    "set_store",
                    "manage_basket",
                    "preview_basket",
                    "get_profile_and_orders",
                    "get_order_details",
                    "submit_pickup_order",
                    "cancel_order",
                }.issubset(names)
                for t in tools_resp.tools:
                    # Glama TDQS: say when to use it, describe every parameter, declare side effects.
                    assert t.description and 120 < len(t.description) < 700, t.name
                    assert t.annotations is not None and t.annotations.readOnlyHint is not None, t.name
                    for pname, prop in t.inputSchema.get("properties", {}).items():
                        assert prop.get("description"), f"{t.name}.{pname} has no description"

                prompts_resp = await session.list_prompts()
                assert {"shop_blyzenko_list", "prepare_blyzenko_pickup"}.issubset({p.name for p in prompts_resp.prompts})
                resources_resp = await session.list_resources()
                assert any(str(r.uri) == "blyzenko://guide/pickup-rules" for r in resources_resp.resources)

                # Keyless search works via guest catalog
                res = await session.call_tool("search_products", {"query": "молоко", "limit": 3})
                text = res.content[0].text
                assert "| Name | Price |" in text
                assert "UAH" in text

                # Auth-required tool fails politely instead of crashing server
                res_auth = await session.call_tool("find_stores", {})
                assert "Authentication required" in res_auth.content[0].text

    asyncio.run(_run())


def test_live_authenticated_mcp_tools() -> None:
    async def _run() -> None:
        res_batch = await blyzenko_mcp.search_multi(["молоко", "яйця"], limit_per_query=2)
        assert "Blyzenko Batch Search" in res_batch
        assert "### молоко" in res_batch

        res_html = await blyzenko_mcp.search_products("сир", limit=3, format="html")
        assert "<!DOCTYPE html>" in res_html

        res_promos = await blyzenko_mcp.get_promos(limit=5)
        assert "## Blyzenko Promos" in res_promos

        res_prof = await blyzenko_mcp.get_profile_and_orders(limit=3)
        if blyzenko_mcp._get_client().session.is_authenticated:
            assert "Blyzenko Account" in res_prof

    asyncio.run(_run())


def test_submit_pickup_order_and_cancel_safeguards(monkeypatch) -> None:
    from blyzenko_api import BlyzenkoClient, Product, Store, StoreCatalog

    async def _run() -> None:
        calls: list[str] = []
        sample_prod = Product(
            productId="101",
            cashDeskId=1001,
            name="Вода Моршинська 1.5л",
            measurementUnit="шт",
            weight=1.5,
            price=22.5,
            isAvailable=True,
            _id="mongo-prod-101",
        )
        cat = StoreCatalog(
            store=Store(storeId="37", shopNumber=37, address="Міхновських 23", _id="store-37"),
            products=[sample_prod],
        )

        class FakeClient:
            session = type("S", (), {"store_id": "store-37"})()

            async def get_store_catalog(self, store_id=None):  # type: ignore[no-untyped-def]
                return cat

            async def get_global_settings(self):  # type: ignore[no-untyped-def]
                return {
                    "packingPrice": 0,
                    "deliveryPrice": 55,
                    "selfPickupWaitMinutes": 360,
                    "statusTimings": {"created": 5, "pickup": 20},
                }

            async def calculate_order(self, items, **kwargs):  # type: ignore[no-untyped-def]
                return {"Amount": 4500, "DiscountAmount": 0, "BonusesPaidAmount": 0, "BonusesAccrued": 0}

            async def cancel_calculate(self):  # type: ignore[no-untyped-def]
                return {"success": True}

            def build_order_payload(self, items, **kwargs):  # type: ignore[no-untyped-def]
                return BlyzenkoClient.build_order_payload(items, **kwargs)

            async def create_order(self, payload, *, confirm_purchase: bool = False):  # type: ignore[no-untyped-def]
                calls.append(f"create:{confirm_purchase}:{payload['actions']['payment']}")
                return {"_id": "order-abc", "status": "created"}

            async def get_cancel_reasons(self):  # type: ignore[no-untyped-def]
                return [{"id": "01a1818f-dc8a-72ab-acbd-9d0c7ed9bdbc", "title": "Передумав/-ла замовляти"}]

            async def cancel_order(self, oid, **kwargs):  # type: ignore[no-untyped-def]
                calls.append(f"cancel:{oid}:{kwargs.get('confirm_cancel')}")
                return {"status": "canceled"}

        monkeypatch.setattr(blyzenko_mcp, "_get_client", lambda: FakeClient())

        staged = await blyzenko_mcp.submit_pickup_order([{"productId": "101", "quantity": 2}], confirm_purchase=False)
        assert '"status": "staged_review_required"' in staged
        assert "Оплата на касі" in staged
        assert '"total": 45.0' in staged
        assert calls == []

        submitted = await blyzenko_mcp.submit_pickup_order(
            [{"productId": "101", "quantity": 2}],
            confirm_purchase=True,
        )
        assert '"status": "submitted"' in submitted
        assert calls == ["create:True:cash"]

        cancel_guard = await blyzenko_mcp.cancel_order("order-abc", confirm_cancel=False)
        assert '"status": "confirmation_required"' in cancel_guard
        assert calls == ["create:True:cash"]

    asyncio.run(_run())


def test_manage_basket_persistence_and_reorder(tmp_path: Path, monkeypatch) -> None:
    from blyzenko_api import BlyzenkoClient, Product, Store, StoreCatalog

    monkeypatch.setenv("BLYZENKO_BASKET_FILE", str(tmp_path / "basket.json"))
    sample_prod = Product(
        productId="101",
        cashDeskId=1001,
        name="Вода Моршинська 1.5л",
        measurementUnit="шт",
        weight=1.5,
        price=22.5,
        isAvailable=True,
        _id="mongo-prod-101",
    )
    cat = StoreCatalog(
        store=Store(storeId="37", shopNumber=37, address="Міхновських 23", _id="store-37"),
        products=[sample_prod],
    )

    class FakeClient:
        session = type("S", (), {"store_id": "store-37"})()

        async def get_store_catalog(self, store_id=None):  # type: ignore[no-untyped-def]
            return cat

        async def get_global_settings(self):  # type: ignore[no-untyped-def]
            return {"packingPrice": 0, "deliveryPrice": 55, "selfPickupWaitMinutes": 360, "statusTimings": {"created": 5, "pickup": 20}}

        async def calculate_order(self, items, **kwargs):  # type: ignore[no-untyped-def]
            total = sum(int(round(i.price * i.quantity * 100)) for i in items)
            return {
                "Amount": total,
                "TotalPaidAmount": total,
                "DiscountAmount": 0,
                "BonusesPaidAmount": 0,
                "BonusesAccrued": 0,
            }

        async def cancel_calculate(self):  # type: ignore[no-untyped-def]
            return {"success": True}

        async def get_order(self, oid):  # type: ignore[no-untyped-def]
            return {"_id": oid, "products": [{"productId": "101", "quantity": 3}]}

        def build_order_payload(self, items, **kwargs):  # type: ignore[no-untyped-def]
            return BlyzenkoClient.build_order_payload(items, **kwargs)

    monkeypatch.setattr(blyzenko_mcp, "_get_client", lambda: FakeClient())

    async def _run() -> None:
        out_set = await blyzenko_mcp.manage_basket(action="set", items=[{"productId": "101", "quantity": 2}])
        assert "Estimated subtotal: **45.00 UAH**" in out_set

        out_add = await blyzenko_mcp.manage_basket(action="add", items=[{"productId": "101", "quantity": 1}])
        assert "Estimated subtotal: **67.50 UAH**" in out_add

        # preview_basket and submit_pickup_order fall back to saved basket automatically
        prev = await blyzenko_mcp.preview_basket()
        assert '"totalPaidUah": 67.5' in prev

        staged = await blyzenko_mcp.submit_pickup_order(confirm_purchase=False)
        assert '"status": "staged_review_required"' in staged
        assert '"qty": 3.0' in staged

        reordered = await blyzenko_mcp.manage_basket(action="reorder", order_id="order-prev", format="json")
        assert '"quantity": 3.0' in reordered

        cleared = await blyzenko_mcp.manage_basket(action="clear")
        assert "Basket is empty" in cleared

    asyncio.run(_run())
