# solar-advisor-mcp

An MCP server that tells a small business with solar panels and a battery **what its battery should do tomorrow, and how much money that saves**.

It combines a PV forecast (Open-Meteo + a PV model), a load forecast, and the site's French electricity tariff (Base, HP/HC, Tempo), then solves a linear program over 15-minute slots. The result is a plain-language plan plus its cost against the inverter's default setting.

Advice only: nothing here controls equipment.

```
Battery plan for Atelier Dupont (demo), 2026-12-16 (red Tempo day, demo data)
- 03:45–06:00: charge from the grid (cheap hours) (21.1 kWh)
- 06:00–10:00: use the battery (34.2 kWh)
- 12:00–13:00: charge from solar (2.5 kWh)
- 13:00–14:15: use the battery (2.2 kWh)
Estimated cost: €53.73 vs €73.04 with the default inverter setting, saving €19.31.
```

## Tools

| Tool | What it does |
| --- | --- |
| `register_site` | Save a site: location, PV (kWp, tilt, azimuth), battery (kWh, kW, efficiency), subscribed kVA, tariff, typical daily kWh |
| `list_sites` | List saved sites |
| `get_pv_forecast` | PV kW per 15-min slot for a day (Open-Meteo, or an offline clear-sky estimate) |
| `get_tariff` | Price windows for a tariff on a day (HP/HC hours; for Tempo, the day's real colour is looked up) |
| `connect_solaredge` | Link a site to its SolarEdge monitoring account (read-only API key, checked then stored, never shown) |
| `sync_measurements` | Download measured 15-min PV and consumption from SolarEdge; then savings, PV scoring and load forecasts need no CSV |
| `preview_plan_email` | The nightly email a site would get (subject and text), without sending |
| `upload_csv` | Send a meter or load CSV to a hosted server; returns the path to use in the other tools |
| `score_pv_forecasts` | How good were past PV forecasts? Energy bias, error in % of peak, skill vs "same as yesterday" |
| `get_spot_prices` | French day-ahead prices per 15 min (ENTSO-E), with cheapest and dearest hours |
| `get_tempo_colors` | EDF Tempo colours (blue / white / red) for a range of days, from RTE via Jour Tempo |
| `optimize_battery_schedule` | Optimise raw arrays (PV, load, prices): what-if scenarios without a site |
| `daily_plan` | The full pipeline for a site: forecasts, tariff, optimiser, plain-language plan, savings. Stores the plan |
| `get_load_forecast` | Load kW per 15-min slot: a learned model if it beats "same weekday last week" in a backtest, else the baseline |
| `estimate_savings` | Savings on measured data for a period: default rule vs plan followed vs perfect knowledge |

Resources: `tariffs://catalog`, `sites://{site_id}`, `plans://{site_id}/{day}`. Prompts: `explain_plan` (message for the site manager, French by default), `savings_checkup` (a week of plans extrapolated to a yearly estimate), `monthly_report` (the customer's monthly savings report).

## Install and run

Requires Python 3.12 to 3.14 (3.13 recommended; the repo pins it in `.python-version`) and [uv](https://docs.astral.sh/uv/).

```bash
uv venv && source .venv/bin/activate
uv pip install -e ".[dev]"
pytest                      # unit + end-to-end tool tests, all offline
python examples/demo.py     # offline demo (clear-sky PV)
python examples/make_sample_data.py   # regenerate examples/sample_meter.csv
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

### Hosted (HTTP, for pilots)

In HTTP mode the server lives at `/mcp`. On any non-local address it needs bearer tokens, one per pilot or client, so one can be revoked alone:

```bash
export SOLAR_ADVISOR_TOKENS="$(openssl rand -hex 24),$(openssl rand -hex 24)"
docker run -p 8000:8000 -v advisor-data:/data -e SOLAR_ADVISOR_TOKENS ghcr.io/arun949/solar-advisor-mcp:latest
```

- `GET /healthz` is open (for health checks); everything else needs `Authorization: Bearer <token>` and gets 401 without it.
- The server refuses to start on a public address without tokens (`--no-auth` overrides, not recommended).
- On a public address the tools can only read CSV files uploaded with `upload_csv` (stored under `SOLAR_ADVISOR_DATA_DIR`), never other files on the server.
- Requests are stateless, so restarts don't break clients.

**Deploy on Fly.io (Paris):** `fly.toml` is ready. Install `flyctl`, then:

```bash
fly launch --no-deploy --copy-config --name <your-app-name>
fly volumes create advisor_data --region cdg --size 1
fly secrets set SOLAR_ADVISOR_TOKENS=<token1>,<token2> SOLAR_ADVISOR_PUBLIC_HOSTS=<your-app-name>.fly.dev
fly secrets set ENTSOE_API_TOKEN=<token>      # optional, for spot prices
fly deploy
```

It runs one machine (SQLite is on its volume) that stops when idle and wakes on the next request. Any host that runs a Docker image with a persistent `/data` volume works the same way.

**Connect Claude Code to it:**

```bash
claude mcp add --transport http solar-advisor https://<your-app-name>.fly.dev/mcp \
  --header "Authorization: Bearer <token>"
```

## CI/CD and security

| Workflow | Runs on | Does |
| --- | --- | --- |
| `ci.yml` | push to main, every PR | Ruff; tests on Python 3.12–3.13 (Linux) and 3.13 (macOS); MCP server smoke test; wheel + Docker build; container serves MCP over HTTP |
| `security.yml` | push to main, every PR, Mondays | CodeQL (Python + Actions), pip-audit, Bandit, gitleaks secret scan, dependency review on PRs |
| `release.yml` | tag `vX.Y.Z` | tests, checks the tag matches `pyproject.toml`, GitHub Release with wheel + sdist and build provenance, Docker image to GHCR with SBOM |
| Dependabot | weekly | Python packages, Actions, Docker base image |

To release: bump `version` in `pyproject.toml`, merge, then `git tag v0.9.0 && git push origin v0.9.0`. See [SECURITY.md](SECURITY.md) for reporting issues.

## Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `SOLAR_ADVISOR_DB` | `~/.solar-advisor/advisor.sqlite3` | Where sites, plans and cached Tempo colours are stored |
| `ENTSOE_API_TOKEN` | unset | Needed for spot prices (tariff `spot_indexed`, `get_spot_prices`). Free: register at [transparency.entsoe.eu](https://transparency.entsoe.eu), then email transparency@entsoe.eu with the subject "Restful API access" |
| `SOLAR_ADVISOR_TOKENS` | unset | HTTP mode: comma-separated bearer tokens. Required on a public address |
| `SOLAR_ADVISOR_PUBLIC_HOSTS` | unset | HTTP mode: public host name(s), e.g. `my-app.fly.dev`, checked against the Host header |
| `SOLAR_ADVISOR_DATA_DIR` | `<db folder>/uploads` | Where `upload_csv` stores files |
| `SOLAR_ADVISOR_ADMIN_TOKEN` | unset | Bearer token for `POST /admin/nightly` (hosted nightly emails) |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM`, `SMTP_STARTTLS` | unset, 587, -, -, -, 1 | Mail server for the nightly email. Unset host = save `.eml` files to `SOLAR_ADVISOR_OUTBOX` instead |
| `MLFLOW_TRACKING_URI` | unset | MLflow server to log plans, savings and forecast scores to (needs the `tracking` extra) |
| `SOLAR_ADVISOR_TEMPO` | on | Set to `off` to never fetch Tempo colours (cache only; unknown days count as blue) |
| `SOLAR_ADVISOR_TEMPO_BASE` | `https://jourtempo.fr/api/v1` | Where Tempo colours come from |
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
- **Inverter data (SolarEdge):** `connect_solaredge` checks the key against the site's details (and warns if the kWp differs from the registered size). `sync_measurements` pulls 15-min PV and consumption, 28 days per request (SolarEdge allows 300 requests a day), and continues from the last synced day. With 3+ weeks of synced load, `daily_plan` and `get_load_forecast` learn from it automatically. Sites without a SolarEdge consumption meter only return PV: use a Linky load CSV for consumption. API keys sit in the SQLite file in clear: keep the database on a private volume.
- **Nightly plan email:** sites registered with `contact_email` get tomorrow's plan by email (in the site's `language`, French by default). Run `solar-advisor-mcp --nightly` from cron, or on the hosted server set `SOLAR_ADVISOR_ADMIN_TOKEN` and let `.github/workflows/nightly.yml` call `POST /admin/nightly` at 17:00 UTC (repository secrets `ADVISOR_URL`, `ADVISOR_ADMIN_TOKEN`). The run syncs the inverter first, stores each plan, and one failing site doesn't stop the others. Without `SMTP_HOST` emails are written to an outbox folder as `.eml` files, so you can check them before sending for real.
- **MLflow tracking (optional):** `pip install ".[tracking]"` (the Docker image has it) and set `MLFLOW_TRACKING_URI` to an MLflow server, e.g. `uvx mlflow server --backend-store-uri sqlite:///mlflow.db --port 5000`. Every stored plan (`daily_plan`, nightly), savings replay, PV-forecast score and load-model backtest becomes a run in the experiments `solar-advisor/daily-plans`, `savings`, `pv-forecast-skill` and `load-forecast`, so you can chart savings, forecast error and model wins per site over time. Tracking errors are logged and never break a plan; MLflow telemetry is switched off.
- **PV forecast scoring:** every Open-Meteo forecast made by `get_pv_forecast` or `daily_plan` is saved (clear-sky estimates are not). `score_pv_forecasts` takes the last forecast issued before each day began and compares it with measured PV. A steady energy bias usually means the site's kWp, tilt, azimuth or losses are wrong. Run `daily_plan` every evening to build the record.
- **Spot prices:** tariff `spot_indexed` prices each slot as day-ahead price x `spot_factor` + `adder_eur_kwh` (example values in the catalog: set them from the customer's contract). Prices come from ENTSO-E (France, 15-min since 2025-10-01, published around 13:00 the day before) and are cached. If a day isn't published yet, the most recent cached day of the past week stands in and `tariff_note` says so.
- **Tempo colours:** fetched from the free [Jour Tempo API](https://jourtempo.fr/api/) (data from RTE's Tempo Like Supply Contract, no key) and cached in SQLite, so a day is downloaded once. RTE publishes tomorrow's colour around 11:00; before that `daily_plan` assumes blue and says so in `tariff_note`. `estimate_savings` fetches the period's real colours unless you list red and white days yourself. Credit "RTE, via Jour Tempo" when you show colours publicly.
- **Optimiser:** minimises import cost − export revenue + a penalty above subscribed power + a small battery wear cost − the value of energy left at the end of the day. Constraints: power balance, state of charge with charge/discharge efficiency, power limits, optional "no grid charging", no battery export.
- **Savings:** compared with the default self-consumption rule (store solar surplus, discharge when load exceeds solar) on the same forecasts. Both are compared at equal end-of-day charge: energy drawn from the battery is charged at the day's cheapest refill price.

## Measuring savings (M2)

`estimate_savings` replays a period day by day on measured data (CSV with `timestamp,load_kw,pv_kw`) and compares three ways to run the same battery:

| Schedule | What it is |
| --- | --- |
| Default | The inverter's self-consumption rule: what the site does today |
| Plan | Each evening, a plan is made from the load forecast; the next day the battery charges from the grid when the plan says so and keeps the plan's reserve, otherwise it behaves like the default |
| Perfect | One optimisation over the whole period with full knowledge: the most the battery could have saved |

`capture_rate` = plan savings / perfect savings. Solar is taken as known in the plan (past weather forecasts are not stored yet), so plan savings are slightly optimistic.

Example on 4 weeks of synthetic data for a 36 kWp / 40 kWh workshop (`examples/sample_meter.csv`, 13 Oct to 9 Nov 2026):

| Tariff | Default rule | Plan followed | Perfect | Plan saves |
| --- | --- | --- | --- | --- |
| HP/HC (22:00-06:00) | €435.65 | €415.09 | €412.80 | €20.56 (90% of possible) |
| Tempo, all blue but 1 white day | €347.41 | €337.61 | €335.86 | €9.80 (85% of possible) |
| Tempo (4 red, 3 white days) | €629.51 | €555.86 | €554.12 | €73.65 (98% of possible) |

The lesson for sales: red Tempo days are where a plan pays most; on calm weeks the gain is a few euros.

The optimiser credits energy left in the battery at the end of the day at its refill cost (cheapest price × round-trip efficiency) instead of forcing the battery to end as full as it started. The hard rule made a battery full of free weekend solar buy that energy back from the grid by Monday night (about €4 lost every Monday).

Load forecasting uses scikit-learn's `HistGradientBoostingRegressor` (no system libraries needed on macOS) with features known the evening before: clock slot, weekday, French public holidays, and the same slot 7, 14, 21 and 28 days earlier. It is kept only if its error (WAPE) on the last 14 days beats the baseline.

## Roadmap

- **M1 (this version):** sites, PV forecast, tariffs (Base, HP/HC, Tempo), optimiser, daily plan.
- **M2 (done):** learned load forecast with backtest, `estimate_savings` on measured data, stored plans, monthly report prompt.
- **M3 (done):** live Tempo colours (done), day-ahead spot prices (done), stored PV forecasts with scoring (done), hosted HTTP deployment with tokens (done).
- **M4 (done):** SolarEdge monitoring API, nightly plan email, MLflow tracking.
