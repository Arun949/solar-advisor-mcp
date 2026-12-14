import sys
import types
from datetime import date

import pytest

from advisor import tracking
from advisor.forecast.pv_score import PVScoreReport


class FakeMlflow(types.ModuleType):
    def __init__(self):
        super().__init__("mlflow")
        self.runs = []

    def set_experiment(self, name):
        self.experiment = name

    def start_run(self, run_name):
        run = {"experiment": self.experiment, "name": run_name, "params": {}, "metrics": {}, "tags": {}}
        self.runs.append(run)
        self.current = run

        class Ctx:
            def __enter__(self):
                return run

            def __exit__(self, *a):
                return False

        return Ctx()

    def log_params(self, p):
        self.current["params"].update(p)

    def log_metrics(self, m):
        self.current["metrics"].update(m)

    def set_tags(self, t):
        self.current["tags"].update(t)


@pytest.fixture
def fake(monkeypatch):
    mod = FakeMlflow()
    monkeypatch.setitem(sys.modules, "mlflow", mod)
    monkeypatch.setenv("MLFLOW_TRACKING_URI", "http://mlflow.example:5000")
    return mod


def test_off_without_uri(monkeypatch):
    monkeypatch.delenv("MLFLOW_TRACKING_URI", raising=False)
    assert not tracking.enabled()
    assert not tracking.log_run("x", "y", metrics={"a": 1})


def test_logs_pv_score_and_drops_none(fake):
    rep = PVScoreReport(site_id="s", start=date(2026, 10, 1), end=date(2026, 10, 31), days_scored=30,
                        days_without_forecast=[], forecast_kwh=100, actual_kwh=95, bias_pct=5.3,
                        nmae_pct=4.1, skill_vs_persistence=None, verdict="", daily=[])
    assert tracking.log_pv_score(rep)
    run = fake.runs[0]
    assert run["experiment"] == "solar-advisor/pv-forecast-skill"
    assert run["metrics"] == {"days_scored": 30.0, "bias_pct": 5.3, "nmae_pct": 4.1}


def test_errors_never_break_advice(fake, monkeypatch):
    def boom(name):
        raise RuntimeError("server down")

    monkeypatch.setattr(fake, "set_experiment", boom)
    assert tracking.log_run("x", "y", metrics={"a": 1}) is False


def test_daily_plan_is_tracked(fake):
    import anyio
    from mcp import Client

    from advisor.server import mcp

    async def run():
        async with Client(mcp) as c:
            await c.call_tool("register_site", {
                "name": "Track", "latitude": 46.67, "longitude": -1.43, "pv_peak_kw": 36,
                "battery_capacity_kwh": 40, "battery_max_charge_kw": 15, "battery_max_discharge_kw": 15,
                "subscribed_kva": 36, "daily_load_kwh": 180})
            r = await c.call_tool("daily_plan", {"site_id": "track", "day": "2026-12-16", "pv_source": "clearsky"})
            assert not r.is_error, r.content

    anyio.run(run)
    (run_,) = [r for r in fake.runs if r["experiment"].endswith("daily-plans")]
    assert run_["params"]["load_forecast"] == "profile" and "savings_vs_default_eur" in run_["metrics"]
    assert run_["tags"]["source"] == "daily_plan"
