from datetime import date

import anyio
import httpx
import pandas as pd
import pytest
from mcp import Client

from advisor import store, tariffs
from advisor.models import day_slots
from advisor.server import mcp
from advisor.sources import entsoe

NS = 'xmlns="urn:iec62325.351:tc57wg16:451-3:publicationdocument:7:3"'


def doc(start_utc: str, end_utc: str, resolution: str, prices: dict[int, float], curve="A03") -> str:
    points = "".join(f"<Point><position>{p}</position><price.amount>{v}</price.amount></Point>"
                     for p, v in prices.items())
    return (f'<?xml version="1.0" encoding="UTF-8"?><Publication_MarketDocument {NS}><TimeSeries>'
            f"<curveType>{curve}</curveType><Period><timeInterval><start>{start_utc}</start>"
            f"<end>{end_utc}</end></timeInterval><resolution>{resolution}</resolution>{points}"
            "</Period></TimeSeries></Publication_MarketDocument>")


# 2026-12-16 local = 2026-12-15T23:00Z .. 2026-12-16T23:00Z, 96 quarters.
DAY = date(2026, 12, 16)
FULL = doc("2026-12-15T23:00Z", "2026-12-16T23:00Z", "PT15M",
           {p: (-5.0 if 50 <= p <= 53 else 80.0 + p) for p in range(1, 97)})


def test_parse_a03_repeats_missing_positions():
    s = entsoe.parse_prices(doc("2026-12-15T23:00Z", "2026-12-16T00:00Z", "PT15M", {1: 10.0, 3: 30.0}))
    assert list(s) == [10.0, 10.0, 30.0, 30.0]


def test_parse_hourly_spreads_over_quarters():
    s = entsoe.parse_prices(doc("2026-12-15T23:00Z", "2026-12-16T01:00Z", "PT60M", {1: 50.0, 2: 60.0}, "A01"))
    assert len(s) == 8 and list(s[:4]) == [50.0] * 4 and s.iloc[-1] == 60.0


def test_acknowledgement_is_unavailable():
    ack = ('<Acknowledgement_MarketDocument><Reason><code>999</code>'
           '<text>No matching data found</text></Reason></Acknowledgement_MarketDocument>')
    with pytest.raises(entsoe.SpotUnavailable, match="No matching data"):
        entsoe.parse_prices(ack)


def test_no_token_is_unavailable():
    with pytest.raises(entsoe.SpotUnavailable, match="ENTSOE_API_TOKEN"):
        entsoe.day_prices(DAY)


def test_fetch_caches_and_prices_tariff(monkeypatch):
    monkeypatch.setenv("ENTSOE_API_TOKEN", "test-token")
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(dict(req.url.params))
        return httpx.Response(200, text=FULL)

    with httpx.Client(transport=httpx.MockTransport(handler)) as c:
        s = entsoe.day_prices(DAY, client=c)
    assert len(s) == 96 and s.index[0] == day_slots(DAY)[0]
    p = seen[0]
    assert p["documentType"] == "A44" and p["in_Domain"] == entsoe.FRANCE
    assert p["periodStart"] == "202612152300" and p["periodEnd"] == "202612162300"
    # Cached: works with no token.
    monkeypatch.setenv("ENTSOE_API_TOKEN", "")
    prices, color, note = tariffs.price_day("spot_indexed", DAY)
    assert color is None and "day-ahead" in note
    assert prices["price"].iloc[0] == pytest.approx(81 / 1000 * 1.2 + 0.11)
    assert prices["price"].min() < 0.11  # negative spot hours are cheap


def test_missing_day_falls_back_to_recent_cache():
    idx = day_slots(DAY)
    store.save_spot_prices(pd.Series(range(96), index=idx, dtype=float))
    prices, _, note = tariffs.price_day("spot_indexed", date(2026, 12, 18))
    assert "2026-12-16" in note and len(prices) == 96
    with pytest.raises(ValueError, match="No recent prices"):
        tariffs.price_day("spot_indexed", date(2027, 3, 1))


def test_spot_tools_and_plan():
    store.save_spot_prices(entsoe.parse_prices(FULL))

    async def run():
        async with Client(mcp) as c:
            r = await c.call_tool("get_spot_prices", {"day": DAY.isoformat()})
            out = r.structured_content
            assert out["negative_slots"] == 4 and out["min_eur_mwh"] == -5.0
            r = await c.call_tool("register_site", {
                "name": "Spot Test", "latitude": 46.67, "longitude": -1.43, "pv_peak_kw": 36,
                "battery_capacity_kwh": 40, "battery_max_charge_kw": 15, "battery_max_discharge_kw": 15,
                "subscribed_kva": 36, "daily_load_kwh": 180, "tariff_id": "spot_indexed"})
            assert not r.is_error
            r = await c.call_tool("daily_plan", {"site_id": "spot-test", "day": DAY.isoformat(),
                                                 "pv_source": "clearsky"})
            assert not r.is_error, r.content
            plan = r.structured_content
            assert plan["tempo_color"] is None and "day-ahead" in plan["tariff_note"]
            assert plan["cost_with_plan_eur"] <= plan["cost_default_rule_eur"]

    anyio.run(run)
