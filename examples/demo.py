"""Offline demo: register a Vendée workshop and print plans for a blue and a red Tempo day.

    python examples/demo.py
"""

import anyio
from mcp import Client

from advisor.server import mcp

SITE = {
    "name": "Atelier Dupont (demo)", "site_id": "demo-atelier",
    "latitude": 46.67, "longitude": -1.43,  # La Roche-sur-Yon
    "pv_peak_kw": 36, "battery_capacity_kwh": 40,
    "battery_max_charge_kw": 15, "battery_max_discharge_kw": 15,
    "subscribed_kva": 36, "daily_load_kwh": 180,
    "tariff_id": "edf_tempo", "load_profile": "workshop",
}


async def main():
    async with Client(mcp) as c:
        await c.call_tool("register_site", SITE)
        for colour in ("blue", "red"):
            r = await c.call_tool("daily_plan", {
                "site_id": "demo-atelier", "day": "2026-12-16", "tempo_color": colour,
                "tempo_color_previous_day": "blue", "pv_source": "clearsky", "cloud_factor": 0.6,
            })
            print(r.structured_content["summary"], end="\n\n")


anyio.run(main)
