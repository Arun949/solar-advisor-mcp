"""Synthetic meter data for demos and tests: load and PV every 15 min, with noise and cloudy days."""

from __future__ import annotations

from datetime import date, timedelta

import numpy as np
import pandas as pd

from advisor.forecast import load as load_fc
from advisor.forecast import pv as pv_fc
from advisor.models import PVSystem


def synthetic_history(
    start: date,
    days: int,
    profile: str = "workshop",
    daily_load_kwh: float = 180,
    pv: PVSystem | None = None,
    latitude: float = 46.67,
    longitude: float = -1.43,
    seed: int = 0,
) -> pd.DataFrame:
    """Columns load_kw and pv_kw on a Europe/Paris 15-min index. French public holidays run at weekend level."""
    rng = np.random.default_rng(seed)
    pv = pv or PVSystem(peak_kw=36)
    hdays = load_fc._fr_holidays([start.year, (start + timedelta(days=days)).year])
    frames = []
    for i in range(days):
        d = start + timedelta(days=i)
        base = load_fc.profile_load(profile, daily_load_kwh, d)
        if d in hdays:
            base = base * load_fc.WEEKEND_FACTOR[profile]
        load = base * rng.normal(1.0, 0.08) * rng.normal(1.0, 0.10, len(base))
        cloud = float(rng.choice([0.2, 0.5, 0.8, 1.0], p=[0.3, 0.3, 0.25, 0.15]))
        sky = pv_fc.clearsky_tilted(latitude, longitude, pv, d)
        pv_kw = pv_fc.irradiance_to_kw(sky["gti_wm2"] * cloud, sky["temp_c"], pv)
        frames.append(pd.DataFrame({"load_kw": load.clip(lower=0).to_numpy(), "pv_kw": pv_kw.to_numpy()},
                                   index=base.index))
    return pd.concat(frames)


def write_csv(df: pd.DataFrame, path: str) -> None:
    out = df.copy()
    out.index = out.index.map(lambda ts: ts.isoformat())
    out.index.name = "timestamp"
    out.round(3).to_csv(path)
