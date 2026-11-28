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
                              weighting), and its signals. Pre-loaded
                              with 4 example parts and 5 example signals
                              so you see the feature working
                              immediately, even before your first real
                              monitor run completes.
  POST /parts/{part_id}/false-alarm — marks a part as a false alarm
                              (mirrors the "Mark as false alarm" button
                              in the Quick app prototype).
"""
import json
import os

from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from db import get_part_by_monitor_id, init_db, insert_signal, list_parts, mark_false_alarm

load_dotenv()

app = FastAPI(title="SignalBOM")

STRENGTH_ORDER = {"strong": 0, "medium": 1, "weak": 2}
RISK_COLOR = {"high": "#b23b3b", "watch": "#9a6b00", "low": "#1e7f4f"}
RISK_LABEL = {"high": "High risk", "watch": "Watch", "low": "Stable"}


@app.on_event("startup")
def startup() -> None:
    init_db()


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


@app.post("/parts/{part_id}/false-alarm")
def false_alarm(part_id: str):
    mark_false_alarm(part_id)
    return RedirectResponse(url="/", status_code=303)


@app.get("/parts.json")
def parts_json():
    return JSONResponse(list_parts())


def _part_row_html(p: dict) -> str:
    color = RISK_COLOR[p["risk"]]
    label = RISK_LABEL[p["risk"]]
    country = p.get("country")
    country_html = f"<div style='font-size:11px;color:#9aa2ac;'>Supplier: {country}</div>" if country else ""

    sorted_signals = sorted(p["signals"], key=lambda s: STRENGTH_ORDER.get(s["strength"], 3))
    signals_html = ""
    for s in sorted_signals:
        stub_tag = '<span style="color:#9aa2ac;font-size:11px;"> (example)</span>' if s["is_stub"] else ""
        signals_html += (
            f"<li><strong>{s['signal_type']}</strong> — {s['source']}: {s['detail']}"
            f" <em>({s['strength']})</em>{stub_tag}</li>"
        )
    if not signals_html:
        signals_html = "<li style='color:#9aa2ac;'>No signals detected.</li>"

    false_alarm_btn = (
        ""
        if p["false_alarm"]
        else f"""<form method="post" action="/parts/{p['id']}/false-alarm" style="display:inline;">
            <button type="submit" style="font-size:12px;padding:4px 10px;border:1px solid #dde1e7;
            background:#fff;border-radius:6px;cursor:pointer;">Mark as false alarm</button>
        </form>"""
    )

    return f"""
    <tr>
        <td style="padding:12px 14px;border-bottom:1px solid #eef0f4;font-family:ui-monospace,monospace;font-weight:600;">
            {p['part_number']}{country_html}
        </td>
        <td style="padding:12px 14px;border-bottom:1px solid #eef0f4;color:#5b6472;">{p['description']}</td>
        <td style="padding:12px 14px;border-bottom:1px solid #eef0f4;">
            <span style="color:{color};font-weight:600;">{label}</span>
        </td>
        <td style="padding:12px 14px;border-bottom:1px solid #eef0f4;font-size:12.5px;color:#5b6472;max-width:260px;">
            {p['risk_explanation']}
        </td>
        <td style="padding:12px 14px;border-bottom:1px solid #eef0f4;">
            <ul style="margin:0;padding-left:18px;font-size:13px;">{signals_html}</ul>
        </td>
        <td style="padding:12px 14px;border-bottom:1px solid #eef0f4;">{false_alarm_btn}</td>
    </tr>
    """


@app.get("/", response_class=HTMLResponse)
def dashboard():
    parts = list_parts()
    rows = "".join(_part_row_html(p) for p in parts)

    html = f"""
    <html>
    <head>
        <title>SignalBOM</title>
        <style>
            body {{ font-family: -apple-system, 'Segoe UI', sans-serif; background:#f7f8fa; color:#1c2533; margin:0; padding:32px; }}
            h1 {{ font-size: 20px; }}
            table {{ width:100%; border-collapse: collapse; background:#fff; border:1px solid #e3e6ec; border-radius:8px; }}
            th {{ text-align:left; font-size:12.5px; color:#5b6472; padding:10px 14px; border-bottom:1px solid #e3e6ec; }}
        </style>
    </head>
    <body>
        <h1>SignalBOM — early-warning component monitoring</h1>
        <p style="font-size:13px;color:#5b6472;">
            Risk is weighted by supplier country when known (see "Why" column) —
            see db.py's COUNTRY_RISK_MULTIPLIER, which is illustrative only.
        </p>
        <table>
            <thead><tr><th>Part</th><th>Description</th><th>Risk</th><th>Why</th><th>Signals</th><th></th></tr></thead>
            <tbody>{rows}</tbody>
        </table>
    </body>
    </html>
    """
    return HTMLResponse(html)
