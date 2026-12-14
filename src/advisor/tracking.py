"""Optional MLflow tracking: every stored plan, savings replay and PV-forecast score becomes a run.

Off unless MLFLOW_TRACKING_URI is set and MLflow is installed (`pip install .[tracking]`,
which pulls the light mlflow-skinny client). Point it at an MLflow server, e.g. one started with
`uvx mlflow server --backend-store-uri sqlite:///mlflow.db --port 5000`. Experiment names get the
prefix SOLAR_ADVISOR_MLFLOW_PREFIX (default "solar-advisor").

Tracking never breaks advice: any MLflow error is logged and ignored.
"""

from __future__ import annotations

import logging
import os
from typing import Any

log = logging.getLogger(__name__)


def _mlflow():
    if not os.environ.get("MLFLOW_TRACKING_URI"):
        return None
    try:
        os.environ.setdefault("MLFLOW_DISABLE_AGENT_HINT", "1")
        os.environ.setdefault("MLFLOW_DISABLE_TELEMETRY", "true")  # no usage pings from customer data jobs
        import mlflow
    except ImportError:
        log.warning("MLFLOW_TRACKING_URI is set but mlflow is not installed (pip install .[tracking])")
        return None
    return mlflow


def enabled() -> bool:
    return _mlflow() is not None


def log_run(
    experiment: str,
    run_name: str,
    params: dict[str, Any] | None = None,
    metrics: dict[str, float | None] | None = None,
    tags: dict[str, Any] | None = None,
) -> bool:
    """Log one run. Returns True if it was logged."""
    mlflow = _mlflow()
    if mlflow is None:
        return False
    prefix = os.environ.get("SOLAR_ADVISOR_MLFLOW_PREFIX", "solar-advisor")
    try:
        mlflow.set_experiment(f"{prefix}/{experiment}")
        with mlflow.start_run(run_name=run_name):
            if params:
                mlflow.log_params({k: str(v) for k, v in params.items() if v is not None})
            clean = {k: float(v) for k, v in (metrics or {}).items() if v is not None}
            if clean:
                mlflow.log_metrics(clean)
            if tags:
                mlflow.set_tags({k: str(v) for k, v in tags.items() if v is not None})
        return True
    except Exception as exc:  # tracking must never break a plan  # noqa: BLE001
        log.warning("MLflow logging failed: %s", type(exc).__name__)
        return False


def log_plan(plan, source: str) -> bool:
    return log_run(
        "daily-plans", f"{plan.site_id} {plan.day.isoformat()}",
        params={"site_id": plan.site_id, "day": plan.day.isoformat(), "tariff_id": plan.tariff_id,
                "pv_source": plan.pv_source, "load_forecast": plan.load_forecast_method,
                "tempo_color": plan.tempo_color},
        metrics={"savings_vs_default_eur": plan.savings_vs_default_eur,
                 "cost_with_plan_eur": plan.cost_with_plan_eur, "cost_default_rule_eur": plan.cost_default_rule_eur,
                 "cost_no_battery_eur": plan.cost_no_battery_eur, "pv_kwh": plan.pv_kwh, "load_kwh": plan.load_kwh},
        tags={"source": source},
    )


def log_savings(report) -> bool:
    return log_run(
        "savings", f"{report.site_id} {report.start.isoformat()}..{report.end.isoformat()}",
        params={"site_id": report.site_id, "start": report.start.isoformat(), "end": report.end.isoformat(),
                "load_forecast": report.load_forecast_method},
        metrics={"days": report.days, "savings_plan_vs_default_eur": report.savings_plan_vs_default_eur,
                 "savings_perfect_vs_default_eur": report.savings_perfect_vs_default_eur,
                 "capture_rate": report.capture_rate, "cost_default_eur": report.cost_default_eur,
                 "cost_plan_eur": report.cost_plan_eur},
    )


def log_pv_score(report) -> bool:
    return log_run(
        "pv-forecast-skill", f"{report.site_id} {report.start.isoformat()}..{report.end.isoformat()}",
        params={"site_id": report.site_id, "start": report.start.isoformat(), "end": report.end.isoformat()},
        metrics={"days_scored": report.days_scored, "bias_pct": report.bias_pct, "nmae_pct": report.nmae_pct,
                 "skill_vs_persistence": report.skill_vs_persistence},
    )


def log_load_backtest(site_id: str, day, report: dict) -> bool:
    if report.get("method") not in ("model", "last_week") or report.get("wape_baseline") is None:
        return False
    return log_run(
        "load-forecast", f"{site_id} {day.isoformat()}",
        params={"site_id": site_id, "day": day.isoformat(), "chosen": report.get("method")},
        metrics={"wape_model": report.get("wape_model"), "wape_baseline": report.get("wape_baseline")},
    )
