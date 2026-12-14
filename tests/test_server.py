import json

import anyio
from mcp import Client

from advisor.server import mcp
from advisor.sources import open_meteo

SITE = {
    "name": "Atelier Test", "latitude": 46.67, "longitude": -1.43, "pv_peak_kw": 36,
    "battery_capacity_kwh": 40, "battery_max_charge_kw": 15, "battery_max_discharge_kw": 15,
    "subscribed_kva": 36, "daily_load_kwh": 180, "tariff_id": "edf_tempo",
}


async def _run():
    async with Client(mcp) as c:
        names = {t.name for t in (await c.list_tools()).tools}
        assert {"register_site", "daily_plan", "get_pv_forecast", "get_tariff", "optimize_battery_schedule"} <= names

        r = await c.call_tool("register_site", SITE)
        assert not r.is_error

        r = await c.call_tool("daily_plan", {"site_id": "atelier-test", "day": "2026-12-16", "tempo_color": "red",
                                             "tempo_color_previous_day": "blue", "pv_source": "clearsky",
                                             "cloud_factor": 0.6})
        assert not r.is_error
        plan = r.structured_content
        assert plan["savings_vs_default_eur"] > 0
        assert plan["cost_with_plan_eur"] <= plan["cost_default_rule_eur"]
        assert "Battery plan for Atelier Test" in plan["summary"]
        assert plan["pv_source"] == "clearsky"

        r = await c.call_tool("get_tariff", {"tariff_id": "edf_hphc_night", "day": "2026-12-16"})
        assert r.structured_content["windows"][0]["period"] == "HC"

        r = await c.call_tool("optimize_battery_schedule", {
            "pv_kw": [0.0] * 4, "load_kw": [1.0] * 4, "price_import_eur_kwh": [0.1, 0.1, 0.3, 0.3],
            "battery_capacity_kwh": 4, "battery_max_charge_kw": 2, "battery_max_discharge_kw": 2,
            "subscribed_kw": 9, "initial_soc_pct": 10,
        })
        assert not r.is_error and r.structured_content["savings_vs_default_eur"] >= 0

        res = await c.read_resource("tariffs://catalog")
        assert "edf_tempo" in json.loads(res.contents[0].text)


def test_tools_end_to_end():
    anyio.run(_run)


def test_open_meteo_parse_shifts_to_slot_start():
    payload = {"minutely_15": {
        "time": ["2026-12-16T10:15", "2026-12-16T10:30"],
        "global_tilted_irradiance": [400.0, None],
        "temperature_2m": [8.0, 8.5],
    }}
    from datetime import date
    df = open_meteo.parse_response(payload, date(2026, 12, 16))
    first = df.index[0]
    assert first.strftime("%H:%M") == "11:00"  # 10:00 UTC slot start = 11:00 Paris in winter
    assert df["gti_wm2"].tolist() == [400.0, 0.0]


def test_expected_errors_reach_the_model():
    async def run():
        async with Client(mcp) as c:
            r = await c.call_tool("daily_plan", {"site_id": "nope"})
            assert r.is_error and "register_site" in r.content[0].text

    anyio.run(run)
