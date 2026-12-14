"""Nightly plan email: build tomorrow's plan for every site with a contact email and send it.

Run it once a day after RTE (Tempo, ~11:00) and ENTSO-E (spot, ~13:00) have published, e.g. at
18:00 Paris time:
- `solar-advisor-mcp --nightly` (cron on the server), or
- `POST /admin/nightly` with `Authorization: Bearer <SOLAR_ADVISOR_ADMIN_TOKEN>` (hosted mode;
  .github/workflows/nightly.yml calls it).

SMTP settings: SMTP_HOST, SMTP_PORT (587), SMTP_USER, SMTP_PASSWORD, SMTP_FROM,
SMTP_STARTTLS (1). Without SMTP_HOST nothing is sent: emails are written as .eml files to the
outbox folder (SOLAR_ADVISOR_OUTBOX, default next to the database) so they can be checked first.
"""

from __future__ import annotations

import html
import os
import smtplib
import ssl
from datetime import date, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path

from pydantic import BaseModel

from advisor import planner, store, tracking
from advisor.models import TZ, DailyPlan, Site


class NightlyResult(BaseModel):
    site_id: str
    day: date
    status: str  # sent, saved, skipped, failed
    detail: str = ""
    savings_eur: float | None = None


def outbox_dir() -> Path:
    return Path(os.environ.get("SOLAR_ADVISOR_OUTBOX", store.db_path().parent / "outbox"))


def render(plan: DailyPlan, site: Site) -> EmailMessage:
    fr = site.language == "fr"
    saved = plan.savings_vs_default_eur
    day = plan.day.strftime("%d/%m/%Y") if fr else plan.day.isoformat()
    if fr:
        subject = f"Plan batterie du {day} – {site.name}: {saved:.2f} € d'économie prévue"
        footer = ("Conseil uniquement : rien n'est piloté automatiquement. Les prévisions peuvent se tromper ; "
                  "en cas de doute, le réglage par défaut de l'onduleur reste sûr.")
    else:
        subject = f"Battery plan for {day} – {site.name}: €{saved:.2f} expected saving"
        footer = ("Advice only: nothing is controlled automatically. Forecasts can be wrong; when in doubt, "
                  "the inverter's default setting is safe.")
    lines = [plan.summary]
    if plan.tariff_note:
        lines.append(("Tarif : " if fr else "Tariff: ") + plan.tariff_note)
    if not plan.pv_source.startswith("open-meteo"):
        lines.append(("Prévision solaire approximative (" if fr else "Rough solar forecast (")
                     + plan.pv_source + ")")
    text = "\n\n".join(lines) + "\n\n-- \n" + footer + "\n"

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = os.environ.get("SMTP_FROM", "advisor@localhost")
    msg["To"] = site.contact_email or ""
    msg.set_content(text)
    body = "".join(f"<p>{html.escape(block).replace(chr(10), '<br>')}</p>" for block in lines)
    msg.add_alternative(
        f"<html><body style='font-family:sans-serif;max-width:600px'>{body}"
        f"<p style='color:#666;font-size:12px'>{html.escape(footer)}</p></body></html>",
        subtype="html",
    )
    return msg


def send(msg: EmailMessage) -> tuple[str, str]:
    """Send through SMTP, or save to the outbox when SMTP_HOST is not set. Returns (status, detail)."""
    host = os.environ.get("SMTP_HOST", "").strip()
    if not host:
        folder = outbox_dir()
        folder.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(TZ).strftime("%Y%m%d-%H%M%S")
        safe_to = "".join(c if c.isalnum() else "_" for c in str(msg["To"]))
        path = folder / f"{stamp}-{safe_to}.eml"
        path.write_bytes(bytes(msg))
        return "saved", str(path)
    port = int(os.environ.get("SMTP_PORT", "587"))
    user, password = os.environ.get("SMTP_USER"), os.environ.get("SMTP_PASSWORD")
    ctx = ssl.create_default_context()
    if port == 465:
        smtp: smtplib.SMTP = smtplib.SMTP_SSL(host, port, context=ctx, timeout=30)
    else:
        smtp = smtplib.SMTP(host, port, timeout=30)
    with smtp:
        if port != 465 and os.environ.get("SMTP_STARTTLS", "1") != "0":
            smtp.starttls(context=ctx)
        if user:
            smtp.login(user, password or "")
        smtp.send_message(msg)
    return "sent", str(msg["To"])


def _sync_if_connected(site_id: str) -> str:
    try:
        store.get_credentials(site_id, "solaredge")
    except ValueError:
        return ""
    from advisor.sources import solaredge

    have = store.get_measurements(site_id)
    end = datetime.now(TZ).date() - timedelta(days=1)
    start = (have.index[-1].date() + timedelta(days=1)) if len(have) else end - timedelta(days=27)
    if start > end:
        return ""
    se_id, key = store.get_credentials(site_id, "solaredge")
    try:
        df = solaredge.fetch_power(se_id, key, start, end)
        if len(df):
            store.save_measurements(site_id, df)
        return ""
    except solaredge.SolarEdgeError as exc:
        return f"inverter sync failed: {exc}"


def nightly(day: date | None = None, site_ids: list[str] | None = None) -> list[NightlyResult]:
    """Plan `day` (default tomorrow) for each site with a contact email, store it, email it."""
    day = day or datetime.now(TZ).date() + timedelta(days=1)
    sites = [s for s in store.list_sites() if not site_ids or s.site_id in site_ids]
    results: list[NightlyResult] = []
    for site in sites:
        if not site.contact_email:
            results.append(NightlyResult(site_id=site.site_id, day=day, status="skipped",
                                         detail="no contact_email"))
            continue
        try:
            sync_note = _sync_if_connected(site.site_id)
            plan, _ = planner.build_plan(site, day, load_history=planner.synced_load(site.site_id),
                                         language=site.language)
            store.save_plan(plan)
            tracking.log_plan(plan, "nightly")
            status, detail = send(render(plan, site))
            results.append(NightlyResult(site_id=site.site_id, day=day, status=status,
                                         detail="; ".join(x for x in (detail, sync_note) if x),
                                         savings_eur=plan.savings_vs_default_eur))
        except Exception as exc:  # one broken site must not stop the others  # noqa: BLE001
            results.append(NightlyResult(site_id=site.site_id, day=day, status="failed",
                                         detail=f"{type(exc).__name__}: {exc}"[:300]))
    return results
