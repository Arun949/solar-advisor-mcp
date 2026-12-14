"""Turn a slot-by-slot schedule into a short plan people can follow."""

from __future__ import annotations

from typing import Literal

import numpy as np
import pandas as pd

from advisor.models import SLOT_HOURS, Block

MIN_KW = 0.05  # below this, a slot counts as idle

ACTION_TEXT = {
    "en": {
        "charge_from_solar": "charge from solar",
        "charge_from_grid": "charge from the grid (cheap hours)",
        "discharge": "use the battery",
        "hold": "hold the battery",
    },
    "fr": {
        "charge_from_solar": "charger avec le solaire",
        "charge_from_grid": "charger sur le réseau (heures creuses)",
        "discharge": "utiliser la batterie",
        "hold": "garder la batterie",
    },
}


def classify(charge_kw: float, discharge_kw: float, pv_kw: float, load_kw: float) -> str:
    if discharge_kw > MIN_KW:
        return "discharge"
    if charge_kw > MIN_KW:
        surplus = max(pv_kw - load_kw, 0.0)
        return "charge_from_solar" if charge_kw <= surplus + MIN_KW else "charge_from_grid"
    return "hold"


def blocks(index: pd.DatetimeIndex, charge, discharge, pv, load) -> list[Block]:
    """Group consecutive slots with the same action into time blocks."""
    out: list[Block] = []
    for i, ts in enumerate(index):
        action = classify(charge[i], discharge[i], pv[i], load[i])
        energy = (charge[i] if action.startswith("charge") else discharge[i]) * SLOT_HOURS
        end = (ts + pd.Timedelta(minutes=15)).strftime("%H:%M")
        end = "24:00" if end == "00:00" else end
        if out and out[-1].action == action:
            out[-1].end = end
            out[-1].energy_kwh = round(out[-1].energy_kwh + energy, 2)
        else:
            out.append(Block(action=action, start=ts.strftime("%H:%M"), end=end, energy_kwh=round(energy, 2)))
    # Short holds between two blocks of the same action read as noise: merge them.
    merged: list[Block] = []
    for b in out:
        if merged and b.action != "hold" and len(merged) >= 2 and merged[-1].action == "hold" \
                and merged[-2].action == b.action and _minutes(merged[-1]) <= 30:
            merged.pop()
            merged[-1].end = b.end
            merged[-1].energy_kwh = round(merged[-1].energy_kwh + b.energy_kwh, 2)
        else:
            merged.append(b)
    return merged


def _minutes(b: Block) -> int:
    def m(s: str) -> int:
        h, mi = s.split(":")
        return int(h) * 60 + int(mi)
    return m(b.end) - m(b.start)


def summary_text(
    site_name: str,
    day: str,
    plan_blocks: list[Block],
    cost_plan: float,
    cost_default: float,
    language: Literal["en", "fr"] = "en",
) -> str:
    words = ACTION_TEXT[language]
    steps = [
        f"{b.start}–{b.end}: {words[b.action]} ({b.energy_kwh:.1f} kWh)"
        for b in plan_blocks
        if b.action != "hold" and b.energy_kwh >= 0.1
    ]
    saved = cost_default - cost_plan
    if language == "fr":
        head = f"Plan batterie pour {site_name}, {day}"
        tail = (f"Coût estimé : {cost_plan:.2f} € contre {cost_default:.2f} € avec le "
                f"réglage par défaut, soit {saved:.2f} € d'économie.")
        empty = "Rien à changer demain : le réglage par défaut est déjà optimal."
    else:
        head = f"Battery plan for {site_name}, {day}"
        tail = (f"Estimated cost: €{cost_plan:.2f} vs €{cost_default:.2f} with the default "
                f"inverter setting, saving €{saved:.2f}.")
        empty = "Nothing to change tomorrow: the default setting is already optimal."
    body = "\n".join(f"- {s}" for s in steps) if steps else empty
    return f"{head}\n{body}\n{tail}"


def round_list(a) -> list[float]:
    return [round(float(x), 3) for x in np.asarray(a)]
