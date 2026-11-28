"""
Database layer for SignalBOM.

Stores watched parts, the signals detected for each (from Parallel
Monitor webhooks, plus stub/example signals so the dashboard has
something to show immediately), and computes each part's risk level
by correlating signals rather than trusting any single one — this is
the core "don't cry wolf" logic the product depends on.

Risk is also weighted by the supplier/manufacturer's country, since
the 2026 shortage research found supply risk is already geographically
concentrated (memory, power semiconductors and a few legacy chip
families tied to specific regions). A country multiplier nudges the
score — it never gates risk by country alone, since that would just
move the "cry wolf" problem from weak signals to geography.

IMPORTANT, on "expiry": Parallel's Monitor API has no built-in expiry
or TTL — a monitor runs on its `frequency` indefinitely until you call
`client.monitor.cancel(monitor_id)` (confirmed against
https://docs.parallel.ai/api-reference/monitor/cancel-monitor). There
is nothing to "use" from Parallel for expiry. What's implemented here
instead is `review_by`: a date YOU set per part for when its watch
should be reviewed/renewed — a feature of this app, not a Parallel
concept. A background job or the dashboard can flag parts whose
`review_by` date has passed.
"""
import sqlite3
import os
from datetime import datetime, timedelta, timezone
from typing import Optional

DB_PATH = os.getenv("DB_PATH", "./signalbom.db")
ESCALATION_THRESHOLD = int(os.getenv("ESCALATION_THRESHOLD", "2"))

# How much each signal strength counts toward the escalation threshold.
# A single "strong" signal (e.g. a confirmed factory closure) is treated
# as reliable enough to escalate on its own (see compute_risk). A single
# "weak" or "medium" signal alone never escalates without help from
# either a second signal or an elevated country-risk multiplier.
STRENGTH_WEIGHT = {"weak": 1, "medium": 2, "strong": 3}

# Illustrative only — NOT a verified or sourced risk index. These are
# placeholder multipliers based on the 2026 shortage research noting
# risk concentrated in a few regions (semiconductor fabrication,
# export-control exposure). Replace with a real supply-chain risk index
# or your own historical disruption data before relying on this.
# NOTE on magnitude: with ESCALATION_THRESHOLD=2 (escalation at a
# weighted score of 4), a multiplier has to be >= 4/3 ≈ 1.34 to change
# the outcome for a common 3-point raw score (one medium + one weak
# signal). A multiplier of 1.1–1.3 will shift the number shown but
# rarely flip watch->high on its own at typical scores — tune
# deliberately, not just directionally, once you have real data.
COUNTRY_RISK_MULTIPLIER = {
    "taiwan": 1.4,
    "china": 1.2,
    "default": 1.0,
}


def get_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    conn = get_connection()
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS parts (
            id TEXT PRIMARY KEY,
            part_number TEXT NOT NULL,
            description TEXT NOT NULL,
            monitor_id TEXT,
            country TEXT,
            review_by TEXT,
            false_alarm INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS signals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            part_id TEXT NOT NULL,
            signal_type TEXT NOT NULL,     -- e.g. 'factory_news', 'forum_mention', 'distributor_stock'
            source TEXT NOT NULL,
            detail TEXT NOT NULL,
            strength TEXT NOT NULL,        -- 'weak' | 'medium' | 'strong'
            detected_at TEXT NOT NULL,
            is_stub INTEGER NOT NULL DEFAULT 0,
            raw_payload TEXT,
            FOREIGN KEY (part_id) REFERENCES parts (id)
        )
        """
    )
    conn.commit()

    # Migrations for databases created before these columns existed.
    existing_cols = [row["name"] for row in conn.execute("PRAGMA table_info(parts)").fetchall()]
    if "country" not in existing_cols:
        conn.execute("ALTER TABLE parts ADD COLUMN country TEXT")
    if "review_by" not in existing_cols:
        conn.execute("ALTER TABLE parts ADD COLUMN review_by TEXT")
    conn.commit()

    existing = conn.execute("SELECT COUNT(*) AS n FROM parts").fetchone()["n"]
    if existing == 0:
        _seed_stub_data(conn)

    conn.close()


def _seed_stub_data(conn: sqlite3.Connection) -> None:
    """Realistic example parts and signals, so the dashboard shows value
    immediately, before any real Parallel Monitor run completes."""
    now = datetime.now(timezone.utc)

    # (id, part_number, description, country, review_by) — country is
    # the manufacturer/supplier's primary fabrication location, used
    # only to look up a risk multiplier. review_by is a YOUR-OWN renewal
    # date (not from Parallel — see module docstring); leave either
    # field empty/None for "no data".
    parts = [
        ("p1", "STM32F103RBT6", "Microcontroller, 32-bit ARM Cortex-M3", "france", now + timedelta(days=90)),
        ("p2", "EVE-21700-50E", "21700 Li-ion cell, 5000mAh", "china", now + timedelta(days=14)),
        ("p3", "TPS54331DR", "Buck converter IC, 3A", "taiwan", now - timedelta(days=3)),  # overdue, on purpose
        ("p4", "GRM188R71H104KA93D", "MLCC capacitor, 0.1uF, X7R", "japan", now + timedelta(days=30)),
    ]
    for part_id, part_number, description, country, review_by in parts:
        conn.execute(
            "INSERT INTO parts (id, part_number, description, monitor_id, country, review_by, false_alarm) VALUES (?, ?, ?, NULL, ?, ?, 0)",
            (part_id, part_number, description, country, review_by.isoformat()),
        )

    stub_signals = [
        ("p2", "distributor_stock", "Mouser", "Stock down to 80 units, no restock date listed", "medium", now - timedelta(days=2)),
        ("p2", "forum_mention", "Battery engineering forum", "1 post noting longer lead times from this cell maker", "weak", now - timedelta(days=1)),
        ("p3", "distributor_stock", "Mouser", "0 units in stock, last restock unknown", "medium", now - timedelta(days=3)),
        ("p3", "forum_mention", "Engineering forums", "1 post about sourcing trouble for this part", "weak", now - timedelta(days=2)),
        ("p4", "lead_time", "Distributor data", "Lead time rose from 8 to 22 weeks over the last month", "medium", now - timedelta(days=5)),
    ]
    for part_id, signal_type, source, detail, strength, detected_at in stub_signals:
        conn.execute(
            """
            INSERT INTO signals (part_id, signal_type, source, detail, strength, detected_at, is_stub, raw_payload)
            VALUES (?, ?, ?, ?, ?, ?, 1, NULL)
            """,
            (part_id, signal_type, source, detail, strength, detected_at.isoformat()),
        )
    conn.commit()


def list_parts() -> list[dict]:
    conn = get_connection()
    rows = conn.execute("SELECT * FROM parts").fetchall()
    parts = []
    for row in rows:
        part = dict(row)
        signals = conn.execute(
            "SELECT * FROM signals WHERE part_id = ? ORDER BY detected_at DESC", (part["id"],)
        ).fetchall()
        part["signals"] = [dict(s) for s in signals]
        part["risk"], part["risk_explanation"] = compute_risk(
            part["signals"], bool(part["false_alarm"]), part.get("country")
        )
        part["review_overdue"] = is_review_overdue(part.get("review_by"))
        parts.append(part)
    conn.close()
    return parts


def is_review_overdue(review_by: Optional[str]) -> bool:
    if not review_by:
        return False
    try:
        review_date = datetime.fromisoformat(review_by)
    except ValueError:
        return False
    if review_date.tzinfo is None:
        review_date = review_date.replace(tzinfo=timezone.utc)
    return review_date < datetime.now(timezone.utc)


def country_multiplier(country: Optional[str]) -> float:
    key = (country or "").strip().lower()
    return COUNTRY_RISK_MULTIPLIER.get(key, COUNTRY_RISK_MULTIPLIER["default"])


def compute_risk(
    signals: list[dict], false_alarm: bool, country: Optional[str] = None
) -> tuple[str, str]:
    """The core correlation logic: don't escalate on a single weak signal.

    Returns (risk_level, explanation) so the UI can show WHY a part
    landed where it did — never a silent multiplier.

    Score = sum of STRENGTH_WEIGHT across all signals, then scaled by
    the supplier country's risk multiplier. A part escalates to 'high'
    if either:
      (a) any single signal is independently 'strong' (e.g. a confirmed
          factory closure) — trusted on its own regardless of country, or
      (b) the country-weighted score crosses ESCALATION_THRESHOLD * 2
          (default threshold 2, so a weighted score of 4+).
    A single weak or medium signal from a low-risk country never
    escalates alone; the same signal from an elevated-risk country can,
    since the multiplier raises its weighted contribution.
    """
    if false_alarm:
        return "low", "Marked as a false alarm."
    if not signals:
        return "low", "No signals yet."

    multiplier = country_multiplier(country)

    if any(s["strength"] == "strong" for s in signals):
        country_note = (
            f" (supplier country: {country}, multiplier not needed — a strong signal escalates on its own)"
            if country
            else ""
        )
        return "high", f"A strong signal was detected on its own.{country_note}"

    raw_score = sum(STRENGTH_WEIGHT.get(s["strength"], 0) for s in signals)
    weighted_score = raw_score * multiplier

    if weighted_score >= ESCALATION_THRESHOLD * 2:
        if multiplier != 1.0:
            explanation = (
                f"Raw signal score {raw_score} alone would not escalate, but the supplier "
                f"country ({country}) carries a {multiplier}x risk multiplier, bringing the "
                f"weighted score to {weighted_score:.1f} — over the threshold."
            )
        else:
            explanation = f"{len(signals)} signals combined to a score of {raw_score}, over the threshold."
        return "high", explanation

    if weighted_score > 0:
        if multiplier != 1.0:
            return (
                "watch",
                f"Raw score {raw_score}, weighted to {weighted_score:.1f} by the supplier "
                f"country's ({country}) {multiplier}x multiplier — below the high-risk threshold.",
            )
        return "watch", f"{len(signals)} signal(s) detected, below the high-risk threshold."

    return "low", "No weighted risk detected."


def insert_signal(
    part_id: str,
    signal_type: str,
    source: str,
    detail: str,
    strength: str,
    raw_payload: Optional[str],
) -> None:
    conn = get_connection()
    conn.execute(
        """
        INSERT INTO signals (part_id, signal_type, source, detail, strength, detected_at, is_stub, raw_payload)
        VALUES (?, ?, ?, ?, ?, ?, 0, ?)
        """,
        (part_id, signal_type, source, detail, strength, datetime.now(timezone.utc).isoformat(), raw_payload),
    )
    conn.commit()
    conn.close()


def mark_false_alarm(part_id: str) -> None:
    conn = get_connection()
    conn.execute("UPDATE parts SET false_alarm = 1 WHERE id = ?", (part_id,))
    conn.commit()
    conn.close()


def add_part(
    part_id: str,
    part_number: str,
    description: str,
    monitor_id: Optional[str] = None,
    country: Optional[str] = None,
    review_by: Optional[str] = None,
) -> None:
    conn = get_connection()
    conn.execute(
        "INSERT OR REPLACE INTO parts (id, part_number, description, monitor_id, country, review_by, false_alarm) VALUES (?, ?, ?, ?, ?, ?, 0)",
        (part_id, part_number, description, monitor_id, country, review_by),
    )
    conn.commit()
    conn.close()


def delete_part(part_id: str) -> Optional[str]:
    """Deletes a part and its signals from the local database.

    Returns the part's monitor_id (if it had one) so the caller can
    cancel the matching Parallel Monitor — this function only touches
    the local database; it does NOT call Parallel's API itself, since
    db.py has no API key or network access by design.
    """
    conn = get_connection()
    row = conn.execute("SELECT monitor_id FROM parts WHERE id = ?", (part_id,)).fetchone()
    monitor_id = row["monitor_id"] if row else None
    conn.execute("DELETE FROM signals WHERE part_id = ?", (part_id,))
    conn.execute("DELETE FROM parts WHERE id = ?", (part_id,))
    conn.commit()
    conn.close()
    return monitor_id


def get_part_by_monitor_id(monitor_id: str) -> Optional[dict]:
    conn = get_connection()
    row = conn.execute("SELECT * FROM parts WHERE monitor_id = ?", (monitor_id,)).fetchone()
    conn.close()
    return dict(row) if row else None