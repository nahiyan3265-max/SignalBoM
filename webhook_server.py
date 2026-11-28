"""
Webhook receiver + dashboard for SignalBOM.

Run with:

    uvicorn webhook_server:app --reload --port 8001

Endpoints:
  POST /webhook/parallel   — Parallel calls this when a part's monitor
                              detects a signal. Point WEBHOOK_URL (in .env)
                              at this endpoint's public URL.
  GET  /                   — the dashboard: every watched part, its
                              computed risk level (with the reasoning
                              behind it, including any country-risk
                              weighting), its review-by date, and its
                              signals. Pre-loaded with 4 demo parts
                              and 5 demo signals.
  POST /parts                       — adds a part from the dashboard form
                              and creates its Parallel Monitor.
  POST /parts/{part_id}/false-alarm — marks a part as a false alarm.
  POST /parts/{part_id}/delete      — deletes a part AND cancels its
                              Parallel Monitor (client.monitor.cancel),
                              so monitoring actually stops, not just the
                              local row.

ACCESS: on localhost no password is needed. Through a public URL (e.g.
ngrok), everything except the webhook asks for DASHBOARD_PASSWORD (any
username), and is blocked if that isn't set in .env.

NOTE on "expiry": Parallel's Monitor API has no built-in expiry/TTL —
see db.py's module docstring. `review_by` is a date YOU set per part;
it never cancels anything automatically, it only flags the row on the
dashboard as overdue for a human to look at and decide: renew, change
the brief, or delete.

Visual style: deliberately matches the SignalBOM Quick app prototype's
palette and card language (near-white background, slate-navy ink,
electric-blue accent, green/amber/red status) even though this is
plain server-rendered HTML with no build step or JS framework — see
the <style> block in dashboard() below.
"""
import base64
import html as html_lib
import json
import os
import secrets
import threading
import uuid
from datetime import date
from typing import Optional
from urllib.parse import parse_qs, urlsplit

from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from parallel import Parallel

from create_monitors import watch_query_for
from db import (
    add_part,
    delete_part,
    get_part_by_monitor_id,
    init_db,
    insert_signal,
    list_parts,
    mark_false_alarm,
)

load_dotenv()

app = FastAPI(title="SignalBOM")

API_KEY = os.getenv("PARALLEL_API_KEY")
_client = Parallel(api_key=API_KEY) if API_KEY else None
WEBHOOK_URL = os.getenv("WEBHOOK_URL")
FREQUENCY = os.getenv("MONITOR_FREQUENCY", "1d")
LOCAL_HOSTS = {"localhost", "127.0.0.1"}
LOCAL_CLIENTS = {"127.0.0.1", "::1"}
DASHBOARD_PASSWORD = os.getenv("DASHBOARD_PASSWORD")
FORM_FIELDS = ("part_number", "description", "country", "review_by")
_add_lock = threading.Lock()

STRENGTH_ORDER = {"strong": 0, "medium": 1, "weak": 2}
RISK_COLOR = {"high": "#b23b3b", "watch": "#9a6b00", "low": "#1e7f4f"}
RISK_LABEL = {"high": "High risk", "watch": "Watch", "low": "Stable"}
STRENGTH_LABEL = {"strong": "Strong", "medium": "Medium", "weak": "Weak"}


@app.on_event("startup")
def startup() -> None:
    init_db()


def _is_local_request(request: Request) -> bool:
    """True only for the dashboard opened on this machine."""
    host = urlsplit(f"//{request.headers.get('host', '')}").hostname
    client = request.client.host if request.client else None
    return host in LOCAL_HOSTS and client in LOCAL_CLIENTS


def _has_password(request: Request) -> bool:
    scheme, _, encoded = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "basic" or not DASHBOARD_PASSWORD:
        return False
    try:
        _, _, password = base64.b64decode(encoded).decode("utf-8").partition(":")
    except ValueError:
        return False
    return secrets.compare_digest(password.encode(), DASHBOARD_PASSWORD.encode())


@app.middleware("http")
async def protect_dashboard(request: Request, call_next):
    """Guards everything except the webhook, which Parallel must reach."""
    if request.url.path == "/webhook/parallel":
        return await call_next(request)

    # Reject form posts sent from other websites.
    origin = request.headers.get("origin")
    if request.method == "POST" and origin is not None:
        if urlsplit(origin).netloc != request.headers.get("host"):
            return Response("Cross-site request blocked.", status_code=403)

    if _is_local_request(request) or _has_password(request):
        return await call_next(request)
    if not DASHBOARD_PASSWORD:
        return Response(
            "Remote access is off. Set DASHBOARD_PASSWORD in .env and restart the server.",
            status_code=403,
        )
    return Response(
        "Password required.",
        status_code=401,
        headers={"WWW-Authenticate": 'Basic realm="SignalBOM"'},
    )


@app.post("/webhook/parallel")
async def parallel_webhook(request: Request):
    """Receives monitor.event.detected notifications from Parallel.

    Defensive parsing: looks for plausible field names rather than
    assuming one exact payload shape (confirm against
    https://docs.parallel.ai for the current schema), and always
    stores the raw payload so nothing is lost if a field differs.
    """
    payload = await request.json()

    monitor_id = payload.get("monitor_id") or payload.get("data", {}).get("monitor_id")
    if not monitor_id:
        return JSONResponse({"status": "ignored", "reason": "no monitor_id in payload"})

    part = get_part_by_monitor_id(monitor_id)
    if not part:
        return JSONResponse({"status": "ignored", "reason": "no matching part for this monitor"})

    summary = (
        payload.get("summary")
        or payload.get("data", {}).get("summary")
        or payload.get("data", {}).get("output", {}).get("content")
        or json.dumps(payload)[:300]
    )

    # A simple heuristic for strength from keywords in the summary. In a
    # real product this classification would itself be a small model
    # call; here it's a deliberately simple stand-in so the pipeline is
    # complete end to end.
    lowered = summary.lower()
    if any(k in lowered for k in ["closure", "discontinu", "end-of-life", "eol", "force majeure"]):
        strength = "strong"
    elif any(k in lowered for k in ["shortage", "lead time", "zero stock", "out of stock"]):
        strength = "medium"
    else:
        strength = "weak"

    insert_signal(
        part_id=part["id"],
        signal_type="monitor_detected",
        source="Parallel Monitor",
        detail=summary,
        strength=strength,
        raw_payload=json.dumps(payload),
    )

    return JSONResponse({"status": "received", "part": part["part_number"], "strength": strength})


def _create_part(values: dict) -> Optional[str]:
    """Creates the Parallel Monitor and saves the part.

    Returns an error message, or None on success.
    """
    part_number = values["part_number"]
    description = values["description"]
    country = values["country"]
    review_by = values["review_by"]

    if not part_number or not description:
        return "Part number and description are both required."
    if review_by:
        try:
            date.fromisoformat(review_by)
        except ValueError:
            return "Review-by date must be in YYYY-MM-DD format."
    if _client is None:
        return "PARALLEL_API_KEY is not set. Add it to .env and restart the server."
    if not WEBHOOK_URL or "your-public-url" in WEBHOOK_URL:
        return "WEBHOOK_URL is not set to a public URL. Add it to .env and restart the server."

    with _add_lock:  # stops two quick submits creating two monitors
        if any(p["part_number"].lower() == part_number.lower() for p in list_parts()):
            return f"{part_number} is already listed. Delete it first if you want to add it again."

        part_id = f"part-{uuid.uuid5(uuid.NAMESPACE_DNS, part_number)}"
        try:
            monitor = _client.monitor.create(
                type="event_stream",
                frequency=FREQUENCY,
                settings={"query": watch_query_for(part_number, description, country)},
                webhook={"url": WEBHOOK_URL, "event_types": ["monitor.event.detected"]},
                metadata={
                    "product": "signalbom",
                    "part_number": part_number,
                    "part_id": part_id,
                    "country": country,
                },
            )
        except Exception as exc:  # noqa: BLE001 — shown to the user on the form
            return f"Parallel could not create the monitor, so nothing was added: {exc}"

        add_part(
            part_id,
            part_number,
            description,
            monitor_id=monitor.monitor_id,
            country=country or None,
            review_by=review_by or None,
        )
    return None


@app.post("/parts")
async def create_part(request: Request):
    form = parse_qs((await request.body()).decode("utf-8"))
    values = {name: form.get(name, [""])[0].strip() for name in FORM_FIELDS}
    error = await run_in_threadpool(_create_part, values)
    if error:
        return HTMLResponse(_render_dashboard(error, values), status_code=400)
    return RedirectResponse(url="/", status_code=303)


@app.post("/parts/{part_id}/false-alarm")
def false_alarm(part_id: str):
    mark_false_alarm(part_id)
    return RedirectResponse(url="/", status_code=303)


@app.post("/parts/{part_id}/delete")
def delete(part_id: str):
    """Deletes the part locally, then cancels its Parallel Monitor if it
    had one. Cancellation is irreversible on Parallel's side (confirmed
    against their API docs) — there's no "undo" once this runs.
    """
    monitor_id = delete_part(part_id)
    if monitor_id and _client is not None:
        try:
            _client.monitor.cancel(monitor_id)
        except Exception as exc:  # noqa: BLE001 — surfaced to the user, not swallowed
            return JSONResponse(
                {
                    "status": "part_deleted_monitor_cancel_failed",
                    "monitor_id": monitor_id,
                    "error": str(exc),
                },
                status_code=502,
            )
    return RedirectResponse(url="/", status_code=303)


@app.get("/parts.json")
def parts_json():
    return JSONResponse(list_parts())


def _signal_strength_pct(signals: list[dict]) -> int:
    weight = {"weak": 1, "medium": 2, "strong": 3}
    if not signals:
        return 4
    total = sum(weight.get(s["strength"], 0) for s in signals)
    return min(100, total * 18)


def _esc(value) -> str:
    return html_lib.escape(str(value), quote=True)


def _add_form_html(error: Optional[str], values: dict) -> str:
    v = {name: _esc(values.get(name, "")) for name in FORM_FIELDS}
    error_html = f'<div class="form-error" role="alert">{_esc(error)}</div>' if error else ""
    return f"""
    <div class="part-card">
        <h2>Add a part</h2>
        {error_html}
        <form method="post" action="/parts" class="add-form"
            onsubmit="this.querySelector('button').disabled = true;">
            <label>Part number
                <input name="part_number" value="{v['part_number']}" required placeholder="NE555DR">
            </label>
            <label>Description
                <input name="description" value="{v['description']}" required placeholder="Timer IC">
            </label>
            <label>Supplier country (optional)
                <input name="country" value="{v['country']}" placeholder="usa">
            </label>
            <label>Review by (optional)
                <input type="date" name="review_by" value="{v['review_by']}">
            </label>
            <button type="submit" class="btn btn-primary">Add part</button>
        </form>
    </div>
    """


def _part_card_html(p: dict) -> str:
    color = RISK_COLOR[p["risk"]]
    label = RISK_LABEL[p["risk"]]
    country = p.get("country")
    country_html = f'<div class="muted-tag">Supplier: {_esc(country)}</div>' if country else ""

    review_by = p.get("review_by")
    if review_by:
        review_date = review_by[:10]
        overdue = p.get("review_overdue")
        review_class = "review-tag overdue" if overdue else "review-tag"
        overdue_suffix = " (overdue)" if overdue else ""
        review_html = f'<div class="{review_class}">Review by: {review_date}{overdue_suffix}</div>'
    else:
        review_html = ""

    sorted_signals = sorted(p["signals"], key=lambda s: STRENGTH_ORDER.get(s["strength"], 3))
    signal_rows = ""
    for s in sorted_signals:
        strength_label = STRENGTH_LABEL.get(s["strength"], s["strength"])
        signal_rows += f"""
        <tr>
            <td class="sig-td sig-strong">{_esc(s['signal_type'])}</td>
            <td class="sig-td muted">{_esc(s['source'])}</td>
            <td class="sig-td">{_esc(s['detail'])}</td>
            <td class="sig-td"><span class="strength-chip strength-{s['strength']}">{strength_label}</span></td>
        </tr>
        """
    if not signal_rows:
        signal_table_html = '<p class="empty-assessment">No signals yet — nothing detected for this part.</p>'
    else:
        signal_table_html = f"""
        <table class="signal-table">
            <thead><tr><th>Signal</th><th>Source</th><th>Detail</th><th>Strength</th></tr></thead>
            <tbody>{signal_rows}</tbody>
        </table>
        """

    false_alarm_btn = (
        ""
        if p["false_alarm"]
        else f"""<form method="post" action="/parts/{p['id']}/false-alarm" class="inline-form">
            <button type="submit" class="btn btn-secondary">Mark as false alarm</button>
        </form>"""
    )
    confirm_text = json.dumps(
        f"Delete {p['part_number']}? This also cancels its Parallel monitor and cannot be undone."
    )
    delete_btn = f"""<form method="post" action="/parts/{p['id']}/delete" class="inline-form"
        onsubmit="return confirm({_esc(confirm_text)});">
        <button type="submit" class="btn btn-danger">Delete</button>
    </form>"""

    pct = _signal_strength_pct(p["signals"])

    return f"""
    <div class="part-card">
        <div class="part-card-header">
            <div>
                <div class="part-number">{_esc(p['part_number'])}</div>
                <div class="part-desc">{_esc(p['description'])}</div>
                {country_html}
                {review_html}
            </div>
            <span class="risk-chip" style="color:{color};">
                <span class="risk-dot" style="background:{color};"></span>{label}
            </span>
        </div>
        <div class="bar-outer"><div class="bar-inner" style="width:{pct}%;background:{color};"></div></div>
        <p class="assessment">{_esc(p['risk_explanation'])}</p>
        {signal_table_html}
        <div class="actions-row">{false_alarm_btn}{delete_btn}</div>
    </div>
    """


@app.get("/", response_class=HTMLResponse)
def dashboard():
    return HTMLResponse(_render_dashboard())


def _render_dashboard(error: Optional[str] = None, values: Optional[dict] = None) -> str:
    parts = list_parts()
    overdue_count = sum(1 for p in parts if p.get("review_overdue"))
    high_count = sum(1 for p in parts if p["risk"] == "high")
    watch_count = sum(1 for p in parts if p["risk"] == "watch")
    stable_count = sum(1 for p in parts if p["risk"] == "low")

    cards_html = "".join(_part_card_html(p) for p in parts)

    overdue_banner = (
        f'<div class="overdue-banner">{overdue_count} part(s) overdue for review</div>'
        if overdue_count
        else ""
    )

    html = f"""
    <html>
    <head>
        <meta charset="utf-8">
        <title>SignalBOM</title>
        <style>
            * {{ box-sizing: border-box; }}
            body {{
                font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif;
                background: #f7f8fa;
                color: #1c2533;
                margin: 0;
                padding: 32px;
            }}
            .page-wrap {{ max-width: 1080px; margin: 0 auto; }}
            h1 {{ font-size: 20px; font-weight: 650; margin: 0 0 4px; }}
            .subtitle {{ font-size: 13px; color: #5b6472; margin: 0 0 20px; max-width: 720px; }}
            .overdue-banner {{
                font-size: 13px; color: #b23b3b; background: #fdeeea;
                padding: 8px 14px; border-radius: 7px; display: inline-block; margin-bottom: 18px;
                font-weight: 600;
            }}
            .stat-row {{ display: flex; gap: 14px; flex-wrap: wrap; margin-bottom: 24px; }}
            .stat-card {{
                flex: 1 1 150px; background: #ffffff; border: 1px solid #e3e6ec; border-radius: 10px;
                padding: 14px 16px; box-shadow: 0 1px 2px rgba(28,37,51,0.04), 0 4px 10px rgba(28,37,51,0.03);
            }}
            .stat-label {{ font-size: 12px; color: #5b6472; font-weight: 600; margin-bottom: 6px; }}
            .stat-value {{ font-size: 24px; font-weight: 650; margin: 0; }}
            .part-card {{
                background: #ffffff; border: 1px solid #e3e6ec; border-radius: 10px;
                padding: 18px 20px; margin-bottom: 16px;
                box-shadow: 0 1px 2px rgba(28,37,51,0.04), 0 8px 20px rgba(28,37,51,0.05);
            }}
            .part-card-header {{ display: flex; justify-content: space-between; align-items: flex-start; gap: 12px; flex-wrap: wrap; margin-bottom: 10px; }}
            .part-number {{ font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-weight: 600; font-size: 15px; }}
            .part-desc {{ font-size: 13px; color: #5b6472; margin-top: 2px; }}
            .muted-tag {{ font-size: 11px; color: #9aa2ac; margin-top: 4px; }}
            .review-tag {{ font-size: 11px; color: #9aa2ac; margin-top: 2px; }}
            .review-tag.overdue {{ color: #b23b3b; font-weight: 600; }}
            .risk-chip {{ display: inline-flex; align-items: center; gap: 6px; font-size: 12.5px; font-weight: 600; white-space: nowrap; }}
            .risk-dot {{ width: 7px; height: 7px; border-radius: 50%; display: inline-block; }}
            .bar-outer {{ width: 140px; height: 7px; border-radius: 4px; background: #eef0f4; overflow: hidden; margin-bottom: 12px; }}
            .bar-inner {{ height: 100%; }}
            .assessment {{ font-size: 13.5px; background: #f4f6fb; border-radius: 7px; padding: 10px 14px; margin: 0 0 14px; }}
            .empty-assessment {{ font-size: 13.5px; color: #5b6472; background: #f4f6fb; border-radius: 7px; padding: 10px 14px; margin: 0 0 14px; }}
            .signal-table {{ width: 100%; border-collapse: collapse; margin-bottom: 14px; }}
            .signal-table th {{ text-align: left; font-size: 12px; color: #5b6472; font-weight: 600; padding: 6px 10px; border-bottom: 1px solid #eef0f4; }}
            .sig-td {{ font-size: 13px; padding: 8px 10px; border-bottom: 1px solid #f3f4f7; vertical-align: top; }}
            .sig-strong {{ font-weight: 600; }}
            .muted {{ color: #5b6472; }}
            .strength-chip {{ font-size: 12px; font-weight: 600; }}
            .strength-strong {{ color: #b23b3b; }}
            .strength-medium {{ color: #9a6b00; }}
            .strength-weak {{ color: #5b6472; }}
            .actions-row {{ display: flex; gap: 10px; flex-wrap: wrap; }}
            .inline-form {{ display: inline; }}
            .btn {{
                appearance: none; border-radius: 7px; padding: 9px 16px; font-size: 13.5px;
                font-weight: 600; cursor: pointer; font-family: inherit;
            }}
            h2 {{ font-size: 15px; margin: 0 0 12px; }}
            .add-form {{ display: flex; gap: 12px; flex-wrap: wrap; align-items: flex-end; }}
            .add-form label {{ display: flex; flex-direction: column; gap: 4px; flex: 1 1 180px; font-size: 12px; color: #5b6472; font-weight: 600; }}
            .add-form input {{ font: inherit; font-size: 13.5px; font-weight: 400; color: #1c2533; padding: 8px 10px; border: 1px solid #dde1e7; border-radius: 7px; }}
            .form-error {{ font-size: 13px; color: #b23b3b; background: #fdeeea; padding: 8px 14px; border-radius: 7px; margin-bottom: 12px; }}
            .btn-primary {{ border: 1px solid #2563eb; background: #2563eb; color: #ffffff; }}
            .btn-secondary {{ border: 1px solid #dde1e7; background: #ffffff; color: #1c2533; }}
            .btn-danger {{ border: 1px solid #f0c9c2; background: #ffffff; color: #b23b3b; }}
        </style>
    </head>
    <body>
        <div class="page-wrap">
            <h1>SignalBOM</h1>
            <p class="subtitle">
                Early-warning component monitoring, before the official notice lands. Risk is weighted by
                supplier country when known (see each part's explanation) — see db.py's
                COUNTRY_RISK_MULTIPLIER, which is illustrative only. "Review by" is a date you set
                yourself; Parallel has no built-in expiry, so nothing is cancelled automatically when it passes.
            </p>
            {overdue_banner}
            <div class="stat-row">
                <div class="stat-card">
                    <div class="stat-label">Total parts watched</div>
                    <p class="stat-value">{len(parts)}</p>
                </div>
                <div class="stat-card">
                    <div class="stat-label" style="color:#b23b3b;">High risk</div>
                    <p class="stat-value" style="color:#b23b3b;">{high_count}</p>
                </div>
                <div class="stat-card">
                    <div class="stat-label" style="color:#9a6b00;">Watch</div>
                    <p class="stat-value" style="color:#9a6b00;">{watch_count}</p>
                </div>
                <div class="stat-card">
                    <div class="stat-label" style="color:#1e7f4f;">Stable</div>
                    <p class="stat-value" style="color:#1e7f4f;">{stable_count}</p>
                </div>
            </div>
            {_add_form_html(error, values or {})}
            {cards_html}
        </div>
    </body>
    </html>
    """
    return html