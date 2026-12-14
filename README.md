# solar-advisor-mcp

An MCP server that tells a small business with solar panels and a battery **what its battery should do tomorrow, and how much money that saves**.

It combines a PV forecast (Open-Meteo + a PV model), a load forecast, and the site's French electricity tariff (Base, HP/HC, Tempo), then solves a linear program over 15-minute slots. The result is a plain-language plan plus its cost against the inverter's default setting.

Advice only: nothing here controls equipment.

```
Battery plan for Atelier Dupont (demo), 2026-12-16 (red Tempo day, demo data)
- 04:15–06:00: charge from the grid (cheap hours) (21.1 kWh)
- 06:00–09:30: use the battery (34.2 kWh)
- 12:00–13:00: charge from solar (2.5 kWh)
- 13:00–14:15: use the battery (2.2 kWh)
- 22:15–24:00: charge from the grid (cheap hours) (16.9 kWh)
Estimated cost: €54.03 vs €73.04 with the default inverter setting, saving €19.01.
```

## Tools

| Tool | What it does |
| --- | --- |
| `register_site` | Save a site: location, PV (kWp, tilt, azimuth), battery (kWh, kW, efficiency), subscribed kVA, tariff, typical daily kWh |
| `list_sites` | List saved sites |
| `get_pv_forecast` | PV kW per 15-min slot for a day (Open-Meteo, or an offline clear-sky estimate) |
| `get_tariff` | Price windows for a tariff on a day (HP/HC hours, Tempo colour) |
| `optimize_battery_schedule` | Optimise raw arrays (PV, load, prices): what-if scenarios without a site |
| `daily_plan` | The full pipeline for a site: forecasts, tariff, optimiser, plain-language plan, savings |

Resources: `tariffs://catalog`, `sites://{site_id}`. Prompts: `explain_plan` (message for the site manager, French by default), `savings_checkup` (a week of plans extrapolated to a yearly estimate).

## Install and run

Requires Python 3.11 to 3.14 (3.13 recommended; the repo pins it in `.python-version`) and [uv](https://docs.astral.sh/uv/).

```bash
uv venv && source .venv/bin/activate
uv pip install -e ".[dev]"
pytest                      # unit + end-to-end tool tests, all offline
python examples/demo.py     # offline demo (clear-sky PV)
solar-advisor-mcp           # stdio server
solar-advisor-mcp --http --port 8000   # Streamable HTTP at http://127.0.0.1:8000/mcp
```

Try it interactively with the MCP Inspector: `npx @modelcontextprotocol/inspector solar-advisor-mcp`.

### Claude Desktop

Add to `claude_desktop_config.json` (use the absolute path of your clone):

```json
{
  "mcpServers": {
    "solar-advisor": {
      "command": "/ABSOLUTE/PATH/solar-advisor-mcp/.venv/bin/solar-advisor-mcp"
    }
  }
}
```

### Claude Code

```bash
claude mcp add solar-advisor -- /ABSOLUTE/PATH/solar-advisor-mcp/.venv/bin/solar-advisor-mcp
```

Then ask: *"Register a workshop in La Roche-sur-Yon with 36 kWp, a 40 kWh battery, 36 kVA, Tempo, 180 kWh a day, and give me tomorrow's plan if it's a red day."*

## Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `SOLAR_ADVISOR_DB` | `~/.solar-advisor/advisor.sqlite3` | Where sites are stored |
| `OPEN_METEO_API_KEY` | unset | Use Open-Meteo's commercial endpoint. **The free API is for non-commercial use only**: get a paid plan before serving paying customers. |

## How it works

```
Open-Meteo GTI ──► PV model (kW)  ─┐
Load profile / CSV ──► load (kW)  ─┼──► LP optimiser (PuLP + HiGHS) ──► plan + savings
Tariff YAML ──► price per slot    ─┘           ▲
                                   default inverter rule (baseline)
```

- **PV:** Open-Meteo 15-min global tilted irradiance and temperature → kWp × irradiance/1000 × performance ratio × temperature derate. If Open-Meteo is unreachable, a pvlib clear-sky estimate scaled by `cloud_factor` is used, and the output says so.
- **Load:** a typical weekday profile (`workshop`, `shop`, `office`, `cold_storage`, `farm`) scaled to the site's daily kWh, or "same weekday last week" from a CSV with columns `timestamp,load_kw`.
- **Tariffs:** YAML files in `src/advisor/tariffs/catalog/`. The prices there are **approximate examples with an as-of date**: replace them with the customer's contract. A Tempo day runs 06:00 to 06:00, so slots before 06:00 use the previous day's colour.
- **Optimiser:** minimises import cost − export revenue + a penalty above subscribed power + a small battery wear cost. Constraints: power balance, state of charge with charge/discharge efficiency, power limits, optional "no grid charging", no battery export, and the battery ends the day at least as full as it started.
- **Savings:** compared with the default self-consumption rule (store solar surplus, discharge when load exceeds solar) on the same forecasts. If the default rule ends the day emptier, refilling it is charged at the day's cheapest price, which keeps the estimate conservative.

## Roadmap

- **M1 (this version):** sites, PV forecast, tariffs (Base, HP/HC, Tempo), optimiser, daily plan.
- **M2:** load forecasting from real history (LightGBM vs last-week baseline), `estimate_savings` on actual data, monthly report.
- **M3:** day-ahead spot prices (ENTSO-E), live Tempo colours (RTE), hosted HTTP deployment.
- **M4 (after customer interviews):** one inverter cloud API, nightly plan email, MLflow tracking.
