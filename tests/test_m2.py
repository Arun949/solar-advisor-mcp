from datetime import date

import anyio
import numpy as np
import pytest
from mcp import Client

from advisor import optimize, sample, savings
from advisor.forecast import load as load_fc
from advisor.models import Battery, PVSystem, Site
from advisor.server import mcp

SITE = Site(site_id="t", name="T", latitude=46.67, longitude=-1.43, pv=PVSystem(peak_kw=36),
            battery=Battery(capacity_kwh=40, max_charge_kw=15, max_discharge_kw=15), subscribed_kva=36,
            tariff_id="edf_tempo", daily_load_kwh=180)


@pytest.fixture(scope="module")
def history():
    return sample.synthetic_history(date(2026, 9, 1), 49, seed=1)


def test_short_history_falls_back_to_last_week(history):
    short = history["load_kw"][history.index.date < date(2026, 9, 21)]
    fc, rep = load_fc.forecast_load(short, date(2026, 9, 22))
    assert rep["method"] == "last_week" and len(fc) == 96


def test_model_is_backtested_against_baseline(history):
    fc, rep = load_fc.forecast_load(history["load_kw"], date(2026, 10, 20))
    assert rep["method"] in {"model", "last_week"}
    assert 0 < rep["wape_model"] < 1 and 0 < rep["wape_baseline"] < 1
    assert len(fc) == 96 and fc.min() >= 0


def test_follow_plan_respects_battery_limits():
    n = 96
    plan = optimize.Schedule(np.full(n, 50.0), np.zeros(n), np.zeros(n), np.zeros(n), np.zeros(n), 0)
    out = savings.follow_plan(plan, np.zeros(n), np.full(n, 3.0), SITE.battery, 20)
    assert out.charge_kw.max() <= 15 + 1e-9 and out.soc_kwh.max() <= 40 + 1e-6


def test_follow_plan_never_exports_battery_energy():
    n = 4
    plan = optimize.Schedule(np.zeros(n), np.full(n, 10.0), np.zeros(n), np.zeros(n), np.zeros(n), 0)
    out = savings.follow_plan(plan, np.zeros(n), np.full(n, 2.0), SITE.battery, 30)
    assert np.allclose(out.discharge_kw, 2.0) and out.grid_export_kw.sum() == 0


def test_estimate_savings_orders_the_three_schedules(history):
    rep = savings.estimate(SITE, history, date(2026, 10, 13), date(2026, 10, 19),
                           tempo_red_days=[date(2026, 10, 14)])
    assert rep.days == 7
    assert rep.cost_perfect_eur <= rep.cost_default_eur + 1e-6
    assert rep.savings_perfect_vs_default_eur >= rep.savings_plan_vs_default_eur - 0.5
    assert rep.cost_plan_eur <= rep.cost_no_battery_eur
    assert len(rep.daily) == 7


async def _tools(csv_path):
    async with Client(mcp) as c:
        site = {"name": "Atelier M2", "latitude": 46.67, "longitude": -1.43, "pv_peak_kw": 36,
                "battery_capacity_kwh": 40, "battery_max_charge_kw": 15, "battery_max_discharge_kw": 15,
                "subscribed_kva": 36, "daily_load_kwh": 180, "tariff_id": "edf_hphc_night"}
        assert not (await c.call_tool("register_site", site)).is_error

        r = await c.call_tool("get_load_forecast", {"site_id": "atelier-m2", "day": "2026-10-20",
                                                    "load_csv_path": csv_path})
        assert not r.is_error and r.structured_content["method"] in {"model", "last_week"}

        r = await c.call_tool("estimate_savings", {"site_id": "atelier-m2", "meter_csv_path": csv_path,
                                                   "start": "2026-10-14", "end": "2026-10-16"})
        assert not r.is_error and r.structured_content["days"] == 3

        r = await c.call_tool("daily_plan", {"site_id": "atelier-m2", "day": "2026-10-20", "pv_source": "clearsky"})
        assert not r.is_error
        res = await c.read_resource("plans://atelier-m2/2026-10-20")
        assert "atelier-m2" in res.contents[0].text

        p = await c.get_prompt("monthly_report", {"site_id": "atelier-m2", "month": "2026-10",
                                                  "meter_csv_path": csv_path})
        assert "estimate_savings" in p.messages[0].content.text


def test_m2_tools_end_to_end(history, tmp_path):
    path = tmp_path / "meter.csv"
    sample.write_csv(history, str(path))
    anyio.run(_tools, str(path))


def test_estimate_savings_on_spot_prices(history):
    import pandas as pd

    from advisor.models import day_slots

    days = [date(2026, 10, d) for d in range(13, 17)]
    idx = day_slots(days[0]).append([day_slots(d) for d in days[1:]])
    # Cheap nights and midday, dear evening peak; one missing day is skipped.
    hour = idx.hour.to_numpy()
    spot = pd.Series(np.where((hour >= 18) & (hour < 21), 250.0, np.where(hour < 6, 40.0, 90.0)), index=idx)
    site = SITE.model_copy(update={"tariff_id": "spot_indexed"})
    rep = savings.estimate(site, history, days[0], date(2026, 10, 17), spot_eur_mwh=spot)
    assert rep.days == 4
    assert rep.cost_perfect_eur <= rep.cost_default_eur + 1e-6
    assert rep.savings_plan_vs_default_eur > 0
