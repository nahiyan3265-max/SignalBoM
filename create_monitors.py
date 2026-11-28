"""
Creates one Parallel Monitor per part in your BOM, each watching for
early shortage/EOL/factory-closure signals from scattered public
sources — the part structured parts-databases don't cover.

Usage:

    python create_monitors.py bom.csv

bom.csv must have columns: part_number,description,country,review_by
(country and review_by are both optional — leave either blank; see
example_bom.csv for the format). `review_by` is a YYYY-MM-DD date for
when YOU want to re-check this watch — Parallel's monitors have no
built-in expiry (see db.py's module docstring), so this is purely a
local reminder flagged on the dashboard, not something enforced by
Parallel's API.

Run this once per BOM. Re-running it for the same part_number is safe
— it replaces that part's monitor rather than creating a duplicate.
"""
import csv
import os
import sys
import uuid

from dotenv import load_dotenv
from parallel import Parallel

from db import add_part, init_db

load_dotenv()

API_KEY = os.getenv("PARALLEL_API_KEY")
WEBHOOK_URL = os.getenv("WEBHOOK_URL")
FREQUENCY = os.getenv("MONITOR_FREQUENCY", "1d")


def watch_query_for(part_number: str, description: str, country: str) -> str:
    """The watch brief, built per part. Edit this template to tune what
    counts as a signal — this is the whole configuration surface."""
    country_clause = (
        f" The manufacturer's primary production location is reported as {country}; "
        f"prioritize news about disruptions, policy changes, or events affecting that region "
        f"relevant to electronics manufacturing."
        if country
        else ""
    )
    return (
        f"Monitor for early warning signs of a supply shortage, discontinuation, "
        f"or end-of-life for the electronic component '{part_number}' ({description}). "
        f"Look specifically for: distributor stock dropping to zero or lead times "
        f"lengthening sharply; regional trade press or news about the manufacturer's "
        f"factory closures, force-majeure events, or production disruptions; "
        f"engineering forum posts (e.g. EEVblog, Reddit r/electronics, element14) "
        f"reporting sourcing trouble for this specific part or its manufacturer; "
        f"and any official product-change notice (PCN) or end-of-life announcement."
        f"{country_clause} "
        f"Only report events specific to this part or its direct manufacturer — "
        f"not general industry commentary unrelated to this component."
    )


def main() -> None:
    if len(sys.argv) < 2:
        raise SystemExit("Usage: python create_monitors.py <bom.csv>")
    bom_path = sys.argv[1]

    if not API_KEY:
        raise SystemExit("PARALLEL_API_KEY is not set. Copy .env.example to .env and add your key.")
    if not WEBHOOK_URL or "your-public-url" in WEBHOOK_URL:
        raise SystemExit(
            "WEBHOOK_URL is not set to a real public URL. Start webhook_server.py, "
            "expose it publicly (e.g. with ngrok), and put that URL in .env."
        )

    init_db()
    client = Parallel(api_key=API_KEY)

    with open(bom_path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        rows = list(reader)

    if not rows:
        raise SystemExit(f"No rows found in {bom_path}. Expected columns: part_number,description,country,review_by")

    for row in rows:
        part_number = row["part_number"].strip()
        description = row.get("description", "").strip()
        country = (row.get("country") or "").strip()
        review_by = (row.get("review_by") or "").strip() or None
        part_id = f"part-{uuid.uuid5(uuid.NAMESPACE_DNS, part_number)}"

        monitor = client.monitor.create(
            type="event_stream",
            frequency=FREQUENCY,
            settings={"query": watch_query_for(part_number, description, country)},
            webhook={
                "url": WEBHOOK_URL,
                "event_types": ["monitor.event.detected"],
            },
            metadata={"product": "signalbom", "part_number": part_number, "part_id": part_id, "country": country},
        )

        add_part(
            part_id,
            part_number,
            description,
            monitor_id=monitor.monitor_id,
            country=country or None,
            review_by=review_by,
        )
        extras = []
        if country:
            extras.append(f"country={country}")
        if review_by:
            extras.append(f"review_by={review_by}")
        extra_note = f" ({', '.join(extras)})" if extras else ""
        print(f"Watching {part_number}{extra_note}: monitor {monitor.monitor_id} ({monitor.status})")

    print(f"\nCreated/updated {len(rows)} monitor(s). Keep webhook_server.py running to receive alerts.")


if __name__ == "__main__":
    main()