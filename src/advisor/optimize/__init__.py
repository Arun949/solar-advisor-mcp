"""Battery schedule optimiser (linear program) and the default self-consumption rule."""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
import pulp

from advisor.models import SLOT_HOURS, Battery


@dataclass
class Schedule:
    charge_kw: np.ndarray
    discharge_kw: np.ndarray
    grid_import_kw: np.ndarray
    grid_export_kw: np.ndarray
    soc_kwh: np.ndarray  # state of charge at the END of each slot
    cost_eur: float  # energy bill for the day (import - export revenue), excluding penalties


def _split_efficiency(battery: Battery) -> float:
    return math.sqrt(battery.round_trip_efficiency)


def bill(grid_import_kw, grid_export_kw, price_import, price_export) -> float:
    return float(np.sum(np.asarray(price_import) * grid_import_kw - np.asarray(price_export) * grid_export_kw)
                 * SLOT_HOURS)


def default_rule(pv_kw, load_kw, price_import, price_export, battery: Battery, initial_soc_kwh: float) -> Schedule:
    """What most inverters do out of the box: store solar surplus, use it when load exceeds solar.

    No grid charging, no look-ahead. This is the baseline the savings are measured against.
    """
    eta = _split_efficiency(battery)
    smin = battery.capacity_kwh * battery.min_soc_pct / 100
    smax = battery.capacity_kwh * battery.max_soc_pct / 100
    n = len(pv_kw)
    c, d, gi, ge, s = (np.zeros(n) for _ in range(5))
    soc = initial_soc_kwh
    for t in range(n):
        net = pv_kw[t] - load_kw[t]
        if net > 0:
            c[t] = min(net, battery.max_charge_kw, max(smax - soc, 0) / (eta * SLOT_HOURS))
            ge[t] = net - c[t]
        else:
            d[t] = min(-net, battery.max_discharge_kw, max(soc - smin, 0) * eta / SLOT_HOURS)
            gi[t] = -net - d[t]
        soc += (eta * c[t] - d[t] / eta) * SLOT_HOURS
        s[t] = soc
    return Schedule(c, d, gi, ge, s, bill(gi, ge, price_import, price_export))


def optimize(
    pv_kw,
    load_kw,
    price_import,
    price_export,
    battery: Battery,
    subscribed_kw: float,
    initial_soc_kwh: float,
    over_power_penalty_eur_per_kw: float = 1.0,
    degradation_eur_per_kwh: float = 0.01,
    allow_battery_export: bool = False,
    terminal_value_eur_per_kwh: float | None = None,
    end_at_least_start: bool = False,
) -> Schedule:
    """Cheapest charge/discharge schedule for one day, as a linear program solved with HiGHS.

    Minimises import cost - export revenue + a penalty for power above the subscription
    + a small wear cost per kWh discharged (avoids pointless cycling).

    Energy left in the battery at the end of the horizon is credited at `terminal_value_eur_per_kwh`
    (default: the cheapest import price x round-trip efficiency, i.e. what it would cost to refill).
    This replaces a hard "end as full as you started" rule, which made a battery that started full of
    free weekend solar pay to refill itself from the grid by Monday night. Set `end_at_least_start`
    to keep that hard rule (used for multi-day hindsight runs).
    """
    pv = np.asarray(pv_kw, dtype=float)
    load = np.asarray(load_kw, dtype=float)
    p_imp = np.asarray(price_import, dtype=float)
    p_exp = np.asarray(price_export, dtype=float)
    n = len(pv)
    T = range(n)
    eta = _split_efficiency(battery)
    smin = battery.capacity_kwh * battery.min_soc_pct / 100
    smax = battery.capacity_kwh * battery.max_soc_pct / 100
    s0 = min(max(initial_soc_kwh, smin), smax)
    dt = SLOT_HOURS

    m = pulp.LpProblem("battery_day", pulp.LpMinimize)

    def var(name, lo, hi=None):
        return [m.add_variable(f"{name}_{t}", lo, hi) for t in T]

    c = var("charge", 0, battery.max_charge_kw)
    d = var("discharge", 0, battery.max_discharge_kw)
    gi = var("grid_import", 0)
    ge = var("grid_export", 0)
    s = var("soc", smin, smax)
    over = var("over_power", 0)

    if terminal_value_eur_per_kwh is None:
        terminal_value_eur_per_kwh = float(p_imp.min()) * battery.round_trip_efficiency
    m += pulp.lpSum(
        (p_imp[t] * gi[t] - p_exp[t] * ge[t]) * dt
        + over_power_penalty_eur_per_kw * over[t]
        + degradation_eur_per_kwh * d[t] * dt
        for t in T
    ) - terminal_value_eur_per_kwh * s[n - 1]
    for t in T:
        m += pv[t] + gi[t] + d[t] == load[t] + c[t] + ge[t], f"balance_{t}"
        prev = s0 if t == 0 else s[t - 1]
        m += s[t] == prev + (eta * c[t] - d[t] * (1 / eta)) * dt, f"soc_{t}"
        m += gi[t] <= subscribed_kw + over[t], f"subscribed_{t}"
        if not battery.allow_grid_charging:
            # Battery may only absorb what would otherwise be exported.
            m += c[t] <= max(pv[t] - load[t], 0.0), f"solar_only_{t}"
        if not allow_battery_export:
            m += d[t] <= load[t], f"no_export_{t}"
            # Solar surplus can be exported, battery energy cannot.
            m += ge[t] <= max(pv[t] - load[t], 0.0), f"export_cap_{t}"
    if end_at_least_start:
        m += s[n - 1] >= s0, "end_soc"

    stats = m.solve(pulp.HiGHS(msg=False))
    if stats.status != pulp.LpSolveStatus.Optimal:
        raise RuntimeError(f"Optimiser did not find a solution: {stats.status.name}")

    def arr(v):
        return np.array([max(v[t].value() or 0.0, 0.0) for t in T])

    charge, discharge, imp, exp_ = arr(c), arr(d), arr(gi), arr(ge)
    soc = np.array([s[t].value() for t in T])
    return Schedule(charge, discharge, imp, exp_, soc, bill(imp, exp_, p_imp, p_exp))


def no_battery_cost(pv_kw, load_kw, price_import, price_export) -> float:
    net = np.asarray(pv_kw) - np.asarray(load_kw)
    return bill(np.clip(-net, 0, None), np.clip(net, 0, None), price_import, price_export)


def refill_cost(final_soc_kwh: float, initial_soc_kwh: float, price_import, battery: Battery) -> float:
    """Cost of bringing the battery back to its starting charge at the cheapest price (negative = credit)."""
    drawn = initial_soc_kwh - final_soc_kwh
    cheapest = float(np.min(price_import))
    if drawn >= 0:
        return drawn / battery.round_trip_efficiency * cheapest
    return drawn * battery.round_trip_efficiency * cheapest
