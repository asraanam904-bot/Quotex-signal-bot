"""Conservative Forex Factory weekly calendar reader.

The public weekly export is polled no more often than every 30 minutes.
It contains scheduled events, impact, forecast and previous values; it does
not contain live actuals. A stale or unavailable feed blocks real-market
signals rather than silently treating the calendar as empty.
"""
import threading
import time
from datetime import datetime, timezone, timedelta

import requests

FEED_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
FALLBACK_URL = "https://showmytrades.com/api/public/calendar/v1?impact=high,medium&days=7"
REFRESH_SECONDS = 60 * 60
RETRY_SECONDS = 15 * 60
MAX_STALE_SECONDS = 2 * 60 * 60
_HIGH_BEFORE = 30
_HIGH_AFTER = 30
_MEDIUM_BEFORE = 15
_MEDIUM_AFTER = 15

_LOCK = threading.Lock()
_CACHE = {"events": [], "fetched_at": 0.0, "last_attempt": 0.0, "last_error": None, "source": None, "source_url": None}

def _parse_event_time(value):
    raw = str(value or "").strip()
    if not raw:
        return None, True
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc), False
    except ValueError:
        try:
            day = datetime.fromisoformat(raw[:10]).date()
            return datetime(day.year, day.month, day.day, tzinfo=timezone.utc), True
        except ValueError:
            return None, True

def _fetch_forexfactory():
    response = requests.get(FEED_URL, headers={"Accept": "application/json", "User-Agent": "QuotexSignalAssistant/1.0"}, timeout=12)
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, list):
        raise ValueError("Forex Factory weekly export returned an unexpected format")
    events, valid_rows = [], 0
    for item in payload:
        if not isinstance(item, dict):
            continue
        event_time, all_day = _parse_event_time(item.get("date"))
        if event_time is not None:
            valid_rows += 1
        currency = str(item.get("country") or "").strip().upper()
        impact = str(item.get("impact") or "").strip().title()
        if not currency or impact not in ("High", "Medium") or event_time is None:
            continue
        events.append({
            "title": str(item.get("title") or "Economic event"), "currency": currency,
            "impact": impact, "time_utc": event_time.isoformat(), "all_day": all_day,
            "forecast": str(item.get("forecast") or ""), "previous": str(item.get("previous") or ""),
            "actual": str(item.get("actual") or ""),
        })
    if not valid_rows:
        raise ValueError("Forex Factory feed had no parseable scheduled events")
    return events, "Forex Factory weekly JSON export", FEED_URL


def _fetch_fallback():
    response = requests.get(FALLBACK_URL, headers={"Accept": "application/json"}, timeout=12)
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict) or not isinstance(payload.get("events"), list) or not payload.get("server_time"):
        raise ValueError("Fallback economic calendar returned an unexpected or undated format")
    events = []
    for item in payload["events"]:
        if not isinstance(item, dict):
            continue
        currency = str(item.get("currency") or "").strip().upper()
        impact = str(item.get("impact") or "").strip().title()
        raw_time = item.get("time") or item.get("ts")
        if isinstance(raw_time, (int, float)):
            event_time, all_day = datetime.fromtimestamp(raw_time, timezone.utc), False
        else:
            event_time, all_day = _parse_event_time(raw_time)
        if not currency or impact not in ("High", "Medium") or event_time is None:
            continue
        events.append({
            "title": str(item.get("title") or "Economic event"), "currency": currency,
            "impact": impact, "time_utc": event_time.isoformat(), "all_day": all_day,
            "forecast": str(item.get("forecast") or ""), "previous": str(item.get("previous") or ""),
            "actual": str(item.get("actual") or ""),
        })
    return events, "ShowMyTrades economic calendar (fallback)", FALLBACK_URL


def refresh_calendar(force=False):
    now = time.time()
    with _LOCK:
        age = now - _CACHE["fetched_at"] if _CACHE["fetched_at"] else None
        attempt_age = now - _CACHE["last_attempt"] if _CACHE["last_attempt"] else None
        if not force and age is not None and age < REFRESH_SECONDS:
            return status()
        if not force and attempt_age is not None and attempt_age < RETRY_SECONDS:
            return status()
        _CACHE["last_attempt"] = now
        errors = []
        for fetcher in (_fetch_forexfactory, _fetch_fallback):
            try:
                events, source, source_url = fetcher()
                _CACHE.update({"events": events, "fetched_at": now, "last_error": None, "source": source, "source_url": source_url})
                return status()
            except Exception as exc:
                errors.append(str(exc))
        _CACHE["last_error"] = "Forex Factory: " + errors[0] + " | Fallback: " + errors[1]
        return status()

def status():
    fetched = _CACHE["fetched_at"]
    age = max(0, int(time.time() - fetched)) if fetched else None
    fresh = fetched > 0 and age <= MAX_STALE_SECONDS
    return {
        "ok": fresh,
        "source": _CACHE.get("source") or "No calendar source available",
        "source_url": _CACHE.get("source_url") or FEED_URL,
        "last_updated_utc": datetime.fromtimestamp(fetched, timezone.utc).isoformat() if fetched else None,
        "age_seconds": age,
        "events_loaded": len(_CACHE["events"]),
        "refresh_interval_seconds": REFRESH_SECONDS,
        "last_error": _CACHE["last_error"],
        "note": "Forex Factory primary with ShowMyTrades fallback; scheduled event times and impact drive the news blackout.",
    }

def _pair_currencies(symbol):
    symbol = "".join(ch for ch in str(symbol or "").upper() if ch.isalpha())
    if symbol.startswith(("XAU", "XAG")):
        return {"USD"}
    if len(symbol) >= 6:
        return {symbol[:3], symbol[3:6]}
    return set()

def check_news(symbol, now=None):
    """Return a block decision for events affecting either currency in a pair."""
    info = refresh_calendar()
    if not info["ok"]:
        return {
            "blocked": True,
            "status": "NEWS DATA STALE / UNAVAILABLE",
            "reason": "Forex Factory calendar is not fresh; refusing to issue a real-market signal.",
            "events": [],
            "feed": info,
        }
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now = now.astimezone(timezone.utc)
    currencies = _pair_currencies(symbol)
    if not currencies:
        return {
            "blocked": True,
            "status": "UNMAPPED SYMBOL",
            "reason": "Cannot map this instrument to calendar currencies; refusing to bypass the news filter.",
            "events": [],
            "feed": info,
        }
    matched = []
    for event in _CACHE["events"]:
        if event["currency"] not in currencies:
            continue
        event_time = datetime.fromisoformat(event["time_utc"]).astimezone(timezone.utc)
        if event["all_day"]:
            if event_time.date() == now.date():
                matched.append(event)
            continue
        before = _HIGH_BEFORE if event["impact"] == "High" else _MEDIUM_BEFORE
        after = _HIGH_AFTER if event["impact"] == "High" else _MEDIUM_AFTER
        if event_time - timedelta(minutes=before) <= now <= event_time + timedelta(minutes=after):
            matched.append(event)
    return {
        "blocked": bool(matched),
        "status": "NEWS BLOCK" if matched else "CLEAR",
        "reason": "Affected-currency economic event inside blackout window" if matched else "No high/medium impact event in blackout window",
        "events": matched,
        "feed": info,
    }
