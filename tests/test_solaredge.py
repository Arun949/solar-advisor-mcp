from datetime import date

import anyio
import httpx
import pytest
from mcp import Client

from advisor import sample, store
from advisor.models import Battery, PVSystem, Site
from advisor.server import mcp
from advisor.sources import solaredge

SITE = Site(site_id="se", name="SE", latitude=46.67, longitude=-1.43, pv=PVSystem(peak_kw=36),
            battery=Battery(capacity_kwh=40, max_charge_kw=15, max_discharge_kw=15), subscribed_kva=36,
            tariff_id="edf_hphc_night", daily_load_kwh=180)
HIST = sample.synthetic_history(date(2026, 9, 1), 35, seed=4)


def power_payload(start: str, end: str) -> dict:
    day0, day1 = date.fromisoformat(start[:10]), date.fromisoformat(end[:10])
    h = HIST[(HIST.index.date >= day0) & (HIST.index.date <= day1)]
    local = h.index.tz_localize(None).strftime("%Y-%m-%d %H:%M:%S")
    return {"powerDetails": {"timeUnit": "QUARTER_OF_AN_HOUR", "unit": "W", "meters": [
        {"type": "Production", "values": [{"date": t, "value": v * 1000} for t, v in zip(local, h["pv_kw"])]},
        {"type": "Consumption", "values": [{"date": t, "value": v * 1000} for t, v in zip(local, h["load_kw"])]},
    ]}}


@pytest.fixture
def fake_solaredge(monkeypatch):
    calls = []
    real = httpx.Client

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        if req.url.params.get("api_key") != "good-key":
            return httpx.Response(403)
        if req.url.path.endswith("/details"):
            return httpx.Response(200, json={"details": {"name": "Atelier", "peakPower": 36.0, "status": "Active",
                                                         "location": {"timeZone": "Europe/Paris"}}})
        p = req.url.params
        return httpx.Response(200, json=power_payload(p["startTime"], p["endTime"]))

    monkeypatch.setattr(solaredge.httpx, "Client",
                        lambda *a, **k: real(transport=httpx.MockTransport(handler)))
    return calls


def test_parse_power_details_converts_w_to_kw_and_skips_missing():
    df = solaredge.parse_power_details({"powerDetails": {"unit": "W", "meters": [
        {"type": "Production", "values": [{"date": "2026-10-01 12:00:00", "value": 5000.0},
                                          {"date": "2026-10-01 12:15:00"}]}]}})
    assert df["pv_kw"].iloc[0] == 5.0 and df["pv_kw"].isna().iloc[1]
    assert str(df.index.tz) == "Europe/Paris"


def test_fetch_power_chunks_by_28_days(fake_solaredge):
    df = solaredge.fetch_power("123", "good-key", date(2026, 9, 1), date(2026, 10, 5))
    assert len(fake_solaredge) == 2
    assert len(df) == 35 * 96 and {"pv_kw", "load_kw"} <= set(df.columns)


def test_bad_key_message_has_no_key(fake_solaredge):
    with pytest.raises(solaredge.SolarEdgeError) as exc:
        solaredge.site_details("123", "bad-key-SECRET")
    assert "403" in str(exc.value) and "SECRET" not in str(exc.value)


def test_connect_sync_and_use_synced_data(fake_solaredge):
    store.save_site(SITE)

    async def run():
        async with Client(mcp) as c:
            r = await c.call_tool("connect_solaredge", {"site_id": "se", "solaredge_site_id": "123",
                                                        "api_key": "good-key"})
            assert not r.is_error, r.content
            assert "good-key" not in str(r.structured_content)
            r = await c.call_tool("sync_measurements", {"site_id": "se", "start": "2026-09-01",
                                                        "end": "2026-10-05"})
            out = r.structured_content
            assert out["synced_slots"] == 35 * 96 and out["load_kwh"] > 0
            # Up to date afterwards when end is the last synced day.
            r = await c.call_tool("sync_measurements", {"site_id": "se", "end": "2026-10-05"})
            assert r.structured_content["synced_slots"] == 0
            # Savings and load forecast use the synced data without a CSV.
            r = await c.call_tool("estimate_savings", {"site_id": "se", "start": "2026-09-29",
                                                       "end": "2026-10-05"})
            assert not r.is_error, r.content
            assert r.structured_content["days"] == 7
            r = await c.call_tool("get_load_forecast", {"site_id": "se", "day": "2026-10-06"})
            assert r.structured_content["method"] in {"model", "last_week"}

    anyio.run(run)


def test_tools_explain_missing_data():
    store.save_site(SITE)

    async def run():
        async with Client(mcp) as c:
            r = await c.call_tool("estimate_savings", {"site_id": "se", "start": "2026-09-29", "end": "2026-10-05"})
            assert r.is_error and "sync_measurements" in str(r.content)
            r = await c.call_tool("sync_measurements", {"site_id": "se"})
            assert r.is_error and "not connected" in str(r.content)

    anyio.run(run)


def test_site_resource_never_shows_the_key(fake_solaredge):
    store.save_site(SITE)
    store.save_credentials("se", "solaredge", "123", "good-key")
    assert "good-key" not in store.get_site("se").model_dump_json()
