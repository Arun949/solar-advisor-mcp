from datetime import date, datetime, time, timedelta

import anyio
import numpy as np
import pandas as pd
import pytest
from mcp import Client

from advisor import planner, sample, store
from advisor.forecast import pv as pv_fc
from advisor.forecast import pv_score
from advisor.models import TZ, Battery, PVSystem, Site, day_slots
from advisor.server import mcp

SITE = Site(site_id="s", name="S", latitude=46.67, longitude=-1.43, pv=PVSystem(peak_kw=36),
            battery=Battery(capacity_kwh=40, max_charge_kw=15, max_discharge_kw=15), subscribed_kva=36,
            tariff_id="edf_hphc_night", daily_load_kwh=180)
DAYS = [date(2026, 10, 13) + timedelta(days=i) for i in range(5)]


@pytest.fixture(scope="module")
def history():
    return sample.synthetic_history(date(2026, 10, 1), 20, seed=3)


def evening_before(d: date) -> datetime:
    return datetime.combine(d - timedelta(days=1), time(18), tzinfo=TZ)


def test_only_weather_forecasts_are_recorded():
    kw = pd.Series(np.ones(96), index=day_slots(DAYS[0]))
    assert not pv_fc.record("s", DAYS[0], kw, "clearsky (Open-Meteo unavailable: ConnectError)")
    assert pv_fc.record("s", DAYS[0], kw, "open-meteo")
    assert len(store.list_pv_forecasts("s", DAYS[0], DAYS[0])) == 1


def test_score_finds_bias_and_beats_persistence(history):
    for d in DAYS:
        actual = history["pv_kw"].reindex(day_slots(d))
        store.save_pv_forecast("s", d, "open-meteo", actual * 1.1, evening_before(d))
        # A later, same-day forecast must not be used for day-ahead scoring.
        store.save_pv_forecast("s", d, "open-meteo", actual * 0.0, datetime.combine(d, time(9), tzinfo=TZ))
    rep = pv_score.score(SITE, history, DAYS[0], DAYS[-1] + timedelta(days=1))
    assert rep.days_scored == 5 and rep.days_without_forecast == [DAYS[-1] + timedelta(days=1)]
    assert rep.bias_pct == pytest.approx(10, abs=0.5)
    assert rep.daily[0].lead_hours == 6.0
    assert rep.skill_vs_persistence is not None
    assert "scored" in rep.verdict
    # Allowing same-day forecasts picks the latest one (all zeros here).
    late = pv_score.score(SITE, history, DAYS[0], DAYS[0], day_ahead_only=False)
    assert late.daily[0].forecast_kwh == 0


def test_no_forecasts_explains_what_to_do(history):
    rep = pv_score.score(SITE, history, DAYS[0], DAYS[1])
    assert rep.days_scored == 0 and "daily_plan" in rep.verdict


def test_daily_plan_records_open_meteo_forecast(monkeypatch):
    def fake_fetch(lat, lon, tilt, az, day, timeout=20.0):
        idx = day_slots(day)
        return pd.DataFrame({"gti_wm2": np.where((idx.hour >= 9) & (idx.hour < 17), 500.0, 0.0),
                             "temp_c": 10.0}, index=idx)

    monkeypatch.setattr("advisor.sources.open_meteo.fetch_tilted_irradiance", fake_fetch)
    store.save_site(SITE)
    plan, used = planner.build_plan(SITE, DAYS[0])
    assert used == "open-meteo"
    saved = store.list_pv_forecasts("s", DAYS[0], DAYS[0])
    assert len(saved) == 1 and saved[0]["kwh"] == pytest.approx(plan.pv_kwh, abs=0.1)


def test_score_tool(history, tmp_path):
    csv = tmp_path / "meter.csv"
    h = history.copy()
    h.index = h.index.tz_convert("UTC")
    h.rename_axis("timestamp").reset_index().to_csv(csv, index=False)
    store.save_site(SITE)
    d = DAYS[2]
    store.save_pv_forecast("s", d, "open-meteo", history["pv_kw"].reindex(day_slots(d)), evening_before(d))

    async def run():
        async with Client(mcp) as c:
            r = await c.call_tool("score_pv_forecasts", {"site_id": "s", "meter_csv_path": str(csv),
                                                         "start": d.isoformat(), "end": d.isoformat(),
                                                         "include_daily": True})
            assert not r.is_error, r.content
            out = r.structured_content
            assert out["days_scored"] == 1 and out["bias_pct"] == pytest.approx(0, abs=0.5)

    anyio.run(run)
