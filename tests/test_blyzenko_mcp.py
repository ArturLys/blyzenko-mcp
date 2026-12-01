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
                    "preview_basket",
                    "get_profile_and_orders",
                }.issubset(names)
                for t in tools_resp.tools:
                    assert t.description and len(t.description) < 220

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
