# SignalBOM — Early-Warning Component Monitoring

A small, runnable prototype of SignalBOM: watches your BOM's parts for
early supply-risk signals using Parallel's Monitor API, and correlates
multiple weak signals before calling something "high risk" — so a
trigger a false alarm.

## What it does

1. `create_monitors.py` reads a BOM from a CSV file and creates one
   Parallel Monitor per part, each watching for shortage/EOL/factory-
   closure signals from scattered public sources.
2. `webhook_server.py` runs a small web server that:
   - Receives signals from Parallel whenever a part's monitor detects
     something (`POST /webhook/parallel`)
   - Computes each part's risk level by correlating signal strength —
     one weak signal never escalates a part; two medium signals, or
     one strong one, does (`db.py`'s `compute_risk`)
   - Shows a dashboard of all watched parts, pre-loaded with 4 example
     parts and 6 example signals so you see the feature working
     immediately (`GET /`)
   - Lets you delete a part (`POST /parts/{id}/delete`) — this removes
     it locally AND cancels its Parallel Monitor
     (`client.monitor.cancel`), so monitoring actually stops rather
     than just disappearing from the dashboard. Cancellation is
     permanent on Parallel's side; there's a confirm prompt before it
     runs.
3. `db.py` stores everything in a local SQLite file (`signalbom.db`).

## About "expiry"

Parallel's Monitor API has **no built-in expiry or TTL** — confirmed
against https://docs.parallel.ai/api-reference/monitor/cancel-monitor:
a monitor runs on its `frequency` indefinitely until you explicitly
call `client.monitor.cancel(monitor_id)`, and cancellation is
irreversible. There was nothing to "use" from Parallel for this.

What's built instead is `review_by`: an optional date **you** set per
part (in the CSV, or when adding a part) for when its watch should be
reviewed. It's a local reminder only — the dashboard flags an overdue
part in red ("Review by: 2026-11-25 (overdue)") and a banner shows the
overdue count, but nothing is cancelled automatically when the date
passes. You decide: renew it (just leave it as is), change the watch
brief, or delete it.

## Setup

1. **Install dependencies** (Python 3.10+):
   ```bash
   pip install -r requirements.txt
   ```

2. **Get a Parallel API key** at https://platform.parallel.ai

3. **Copy the env file and fill it in:**
   ```bash
   cp .env.example .env
   ```
   Set `PARALLEL_API_KEY`. Leave `WEBHOOK_URL` for step 5.

4. **Start the webhook server:**
   ```bash
   uvicorn webhook_server:app --reload --port 8001
   ```
   Open http://localhost:8001 — you'll immediately see 4 example parts,
   including one marked "High risk" with a factory-closure signal and
   two supporting signals, labeled "(example)". This works even before
   you create a real monitor.

5. **Expose the server publicly** (Parallel needs a real URL to call).
   The simplest way for testing is [ngrok](https://ngrok.com):
   ```bash
   ngrok http 8001
   ```
   Put the resulting URL in `.env`:
   ```
   WEBHOOK_URL=https://your-ngrok-url.ngrok.io/webhook/parallel
   ```

6. **Create monitors for your own BOM:**
   ```bash
   python create_monitors.py example_bom.csv
   ```
   Or make your own CSV with the same four columns
   (`part_number,description,country,review_by` — both country and
   review_by are optional; review_by is a YYYY-MM-DD reminder date, see
   "About expiry" below) and point the script at it. Each
   monitor runs once immediately, then on the schedule you set
   (`MONITOR_FREQUENCY` in `.env`, default `1d`).

## Files

| File | Purpose |
|---|---|
| `requirements.txt` | Python dependencies |
| `.env.example` | Copy to `.env` — API key, webhook URL, escalation threshold |
| `db.py` | SQLite storage, the stub signals, and the country-weighted risk-correlation logic |
| `create_monitors.py` | Creates one Parallel Monitor per part in a CSV BOM |
| `example_bom.csv` | A small 4-part BOM to try the script with |
| `example_bom_larger.csv` | A 10-part BOM with a wider mix of supplier countries (USA, UK, China, Taiwan, Japan, France) — use this one if you want more rows to watch |
| `webhook_server.py` | Always-running service: receives signals, serves the dashboard |

## How the risk correlation works

Each signal has a strength: `weak`, `medium`, or `strong`. A part's
score is the sum of its signals' weights (weak=1, medium=2, strong=3).
A part escalates to "High risk" if either: (a) any single signal is
independently `strong` (e.g. a confirmed factory closure — trusted on
its own), or (b) the combined score crosses `ESCALATION_THRESHOLD * 2`
(default threshold is 2, so a score of 4+ — meaning two medium
signals, or one medium plus one weak-but-not-quite). A single weak or
medium signal alone never escalates. Below the threshold but above
zero, a part shows as "Watch". This is the deliberately simple version
of the "don't cry wolf on one weak signal" logic from our design
discussion — tune `STRENGTH_WEIGHT` and `ESCALATION_THRESHOLD` in
`db.py` / `.env` as you learn what actually predicts real shortages.

## How country weighting works

Each part can optionally have a `country` (its manufacturer/supplier's
primary location). `db.py`'s `COUNTRY_RISK_MULTIPLIER` maps a country
to a multiplier applied to the raw signal score before the escalation
check — e.g. Taiwan's `1.4` turns a raw score of 3 (weighted to 4.2)
into "High risk," where the same two signals from an unlisted country
(multiplier `1.0`) stay at "Watch" (weighted 3.0). A single `strong`
signal still escalates on its own regardless of country — the
multiplier only affects borderline `watch`-level scores, it never
gates risk by country alone, and the dashboard's "Why" column always
states explicitly when a country multiplier was the deciding factor.

**The multipliers in `db.py` (Taiwan 1.4, China 1.2) are illustrative
placeholders, not a sourced risk index.** They're sized so the demo
data visibly shows the feature working (see `p3`/`TPS54331DR` in the
seed data), not because they reflect verified real-world risk. Replace
them with a real supply-chain risk index, or your own historical
disruption data, before relying on this for actual decisions.

The webhook handler's strength classifier (in `webhook_server.py`) is a
basic keyword check, not a real model call — a production version
would replace this with a small classification prompt or a more
careful rule set.

## Notes on scope

- This covers the monitoring/alerting core only — it does not include
  distributor stock/price API integration (Mouser, Digikey), BOM/ERP
  import beyond CSV, or the suggested-alternates feature from the
  visual prototype.
- The webhook payload parser is defensive but should be confirmed
  against Parallel's current docs (https://docs.parallel.ai) before
  relying on it in production.
- `signalbom.db` is created automatically on first run. Delete it to
  reset back to just the 4 example parts.
- For real use beyond testing, replace ngrok with a permanent public
  URL so the webhook keeps working when your laptop is off.
