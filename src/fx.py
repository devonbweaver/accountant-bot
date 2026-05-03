"""USD->CAD exchange rate via Open Exchange Rates, with per-date DB caching.

Falls back to FALLBACK_USD_CAD env when OXR_APP_ID is not configured. Rates
are cached in the `fx_rates` table keyed by (base, target, date) so we don't
re-hit OXR for the same day.

OXR free tier:
  - 1,000 requests/month (plenty)
  - Hourly updates on the latest endpoint
  - Historical (yyyy-mm-dd) endpoint included
"""
from __future__ import annotations
import logging
import os
from datetime import datetime, timezone
from typing import Optional

import httpx

import db


log = logging.getLogger("accountant.fx")

OXR_APP_ID = os.getenv("OXR_APP_ID", "").strip()
OXR_BASE = "https://openexchangerates.org/api"
FALLBACK_USD_CAD = float(os.getenv("FALLBACK_USD_CAD", "1.38"))


def _ensure_fx_schema() -> None:
    conn = db.get_db()
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS fx_rates (
            base TEXT NOT NULL,
            target TEXT NOT NULL,
            date TEXT NOT NULL,
            rate REAL NOT NULL,
            fetched_at TEXT NOT NULL,
            source TEXT NOT NULL DEFAULT 'oxr',
            PRIMARY KEY (base, target, date)
        );
        """
    )
    conn.commit()
    conn.close()


_ensure_fx_schema()


def _cached(base: str, target: str, date: str) -> Optional[float]:
    conn = db.get_db()
    try:
        row = conn.execute(
            "SELECT rate FROM fx_rates WHERE base=? AND target=? AND date=?",
            (base, target, date),
        ).fetchone()
        return float(row["rate"]) if row else None
    finally:
        conn.close()


def _cache(base: str, target: str, date: str, rate: float, source: str) -> None:
    conn = db.get_db()
    try:
        conn.execute(
            """
            INSERT INTO fx_rates (base, target, date, rate, fetched_at, source)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(base, target, date) DO UPDATE SET
                rate = excluded.rate,
                fetched_at = excluded.fetched_at,
                source = excluded.source
            """,
            (base, target, date, rate, datetime.now(timezone.utc).isoformat(), source),
        )
        conn.commit()
    finally:
        conn.close()


async def _fetch_oxr(date: str) -> Optional[float]:
    """Fetch USD->CAD for `date` (YYYY-MM-DD). Returns None on any error."""
    if not OXR_APP_ID:
        return None
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if date >= today:
        url = f"{OXR_BASE}/latest.json"
    else:
        url = f"{OXR_BASE}/historical/{date}.json"
    params = {"app_id": OXR_APP_ID, "symbols": "CAD"}
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.get(url, params=params)
        if r.status_code != 200:
            log.warning("OXR HTTP %s: %s", r.status_code, r.text[:200])
            return None
        data = r.json()
        rate = data.get("rates", {}).get("CAD")
        return float(rate) if rate else None
    except Exception as e:
        log.warning("OXR fetch failed: %s", e)
        return None


async def usd_to_cad(date: Optional[str] = None) -> float:
    """Return USD->CAD rate for `date` (defaults to today). Cached per date.

    Falls back to FALLBACK_USD_CAD if OXR isn't configured or fails.
    """
    date = date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    cached = _cached("USD", "CAD", date)
    if cached is not None:
        return cached

    fetched = await _fetch_oxr(date)
    if fetched is not None and fetched > 0:
        _cache("USD", "CAD", date, fetched, "oxr")
        return fetched

    # Fallback — also cache so we don't keep hammering OXR
    _cache("USD", "CAD", date, FALLBACK_USD_CAD, "fallback")
    log.info("Using fallback USD/CAD rate %.4f for %s", FALLBACK_USD_CAD, date)
    return FALLBACK_USD_CAD


async def resolve_rate(currency: str, date: Optional[str] = None) -> float:
    """Generic resolve — currently supports USD->CAD; CAD returns 1.0."""
    cur = (currency or "").upper().strip()
    if cur == "CAD":
        return 1.0
    if cur == "USD":
        return await usd_to_cad(date)
    return 1.0
