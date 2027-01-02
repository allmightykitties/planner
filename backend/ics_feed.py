from __future__ import annotations

import hashlib
import hmac
import re
from datetime import date, datetime, timedelta

from icalendar import Calendar, Event, vDuration

from backend.ai_capture import SENSITIVE_KEYWORDS
from backend.config import Settings

CATEGORY_SAFE_LABELS = {
    "deep": "Focus Block",
    "admin": "Personal Admin",
    "health": "Health Block",
    "money": "Financial Check-in",
    "life": "Personal Block",
    "rest": "Rest Block",
}

AMOUNT_PATTERN = re.compile(
    r"(?:[$€£₹]|AED|EUR|USD|GBP|INR)\s*\d[\d,.]*|\d[\d,.]*\s*(?:AED|EUR|USD|GBP|INR|k\b)",
    re.IGNORECASE,
)


def verify_ics_token(provided: str, settings: Settings) -> bool:
    if not settings.ics_enabled:
        return False
    return hmac.compare_digest(provided, settings.ics_feed_token)


def sanitize_ics_title(title: str, category: str = "life", private: bool = False) -> str:
    """Return a non-sensitive calendar title with zero amounts, balances, or private details."""
    cat = (category or "life").lower()
    fallback = CATEGORY_SAFE_LABELS.get(cat, "Scheduled Block")
    if private or cat == "money":
        return fallback
    cleaned = (title or "").strip()
    if not cleaned or SENSITIVE_KEYWORDS.search(cleaned):
        return fallback
    cleaned = AMOUNT_PATTERN.sub("", cleaned).strip(" -—:,.")
    if len(cleaned) < 2:
        return fallback
    return cleaned[:64]


def build_ics_feed(state: dict, settings: Settings) -> bytes:
    cal = Calendar()
    cal.add("prodid", "-//planner//fiyazkoya.com//EN")
    cal.add("version", "2.0")
    cal.add("calscale", "GREGORIAN")
    cal.add("method", "PUBLISH")
    cal.add("X-WR-CALNAME", settings.app_name)
    cal.add("X-WR-TIMEZONE", settings.timezone_name)
    cal.add("X-PUBLISHED-TTL", "PT1H")
    cal.add("REFRESH-INTERVAL", vDuration(timedelta(hours=1)))
    cal["REFRESH-INTERVAL"].params["VALUE"] = "DURATION"

    tz = settings.timezone
    cutoff = (datetime.now(tz).date() - timedelta(days=7)).isoformat()

    for task in state.get("tasks", []):
        if task.get("done"):
            continue
        date_str = str(task.get("date", ""))
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_str) or date_str < cutoff:
            continue
        try:
            d = date.fromisoformat(date_str)
        except ValueError:
            continue

        ev = Event()
        uid = re.sub(r"[^a-zA-Z0-9_-]", "", str(task.get("id", "task")))
        ev.add("uid", f"planner-{uid}@fiyazkoya.com")
        ev.add(
            "summary",
            sanitize_ics_title(
                task.get("title", ""),
                task.get("category", "life"),
                bool(task.get("private", False)),
            ),
        )
        ev.add("description", "planner block — open dashboard for details.")
        ev.add("class", "PRIVATE")
        ev.add("dtstamp", datetime.now(tz))

        time_str = str(task.get("time", "")).strip()
        if re.fullmatch(r"\d{2}:\d{2}", time_str):
            hh, mm = int(time_str[:2]), int(time_str[3:])
            if 0 <= hh <= 23 and 0 <= mm <= 59:
                start_dt = datetime(d.year, d.month, d.day, hh, mm, tzinfo=tz)
                dur = max(15, min(480, int(task.get("duration_min") or 30)))
                ev.add("dtstart", start_dt)
                ev.add("dtend", start_dt + timedelta(minutes=dur))
            else:
                ev.add("dtstart", d)
                ev.add("dtend", d + timedelta(days=1))
        else:
            ev.add("dtstart", d)
            ev.add("dtend", d + timedelta(days=1))

        cal.add_component(ev)

    # Neutral all-day reminders for account pending_payments & single due_date (never expose amounts/names).
    pay_min = (datetime.now(tz).date() - timedelta(days=30)).isoformat()
    pay_max = (datetime.now(tz).date() + timedelta(days=365)).isoformat()
    for acc in state.get("accounts", []):
        if not isinstance(acc, dict):
            continue
        acc_uid = re.sub(r"[^a-zA-Z0-9_-]", "", str(acc.get("id", "acc")))
        pending = [p for p in acc.get("pending_payments", []) if isinstance(p, dict) and p.get("status", "pending") == "pending"]
        if pending:
            for pp in pending:
                d_str = str(pp.get("due_date", ""))
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", d_str) or d_str < pay_min or d_str > pay_max:
                    continue
                try:
                    d = date.fromisoformat(d_str)
                except ValueError:
                    continue
                pp_hash = hashlib.sha256(f"{acc_uid}:{pp.get('id', '')}".encode("utf-8")).hexdigest()[:16]
                ev = Event()
                ev.add("uid", f"planner-pay-{pp_hash}@fiyazkoya.com")
                ev.add("summary", "Payment Due")
                ev.add("description", "planner payment reminder — open dashboard for details.")
                ev.add("class", "PRIVATE")
                ev.add("dtstamp", datetime.now(tz))
                ev.add("dtstart", d)
                ev.add("dtend", d + timedelta(days=1))
                cal.add_component(ev)
        else:
            d_str = str(acc.get("due_date") or "")
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", d_str) and pay_min <= d_str <= pay_max:
                try:
                    d = date.fromisoformat(d_str)
                    due_hash = hashlib.sha256(f"due:{acc_uid}".encode("utf-8")).hexdigest()[:16]
                    ev = Event()
                    ev.add("uid", f"planner-due-{due_hash}@fiyazkoya.com")
                    ev.add("summary", "Payment Due")
                    ev.add("description", "planner payment reminder — open dashboard for details.")
                    ev.add("class", "PRIVATE")
                    ev.add("dtstamp", datetime.now(tz))
                    ev.add("dtstart", d)
                    ev.add("dtend", d + timedelta(days=1))
                    cal.add_component(ev)
                except ValueError:
                    pass

    # Neutral all-day reminders for unpaid yearly renewals (no titles, amounts, or license numbers exposed).
    for rec in state.get("recurring", []):
        if not isinstance(rec, dict) or not rec.get("active", True):
            continue
        if rec.get("frequency") != "yearly" or rec.get("status") == "paid" or rec.get("type") == "income":
            continue
        d_str = str(rec.get("due_date") or rec.get("next_due_date") or "")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", d_str) or d_str < pay_min or d_str > pay_max:
            continue
        try:
            d = date.fromisoformat(d_str)
        except ValueError:
            continue
        rec_uid = re.sub(r"[^a-zA-Z0-9_-]", "", str(rec.get("id", "rec")))
        ren_hash = hashlib.sha256(f"ren:{rec_uid}:{d_str}".encode("utf-8")).hexdigest()[:16]
        ev = Event()
        ev.add("uid", f"planner-ren-{ren_hash}@fiyazkoya.com")
        ev.add("summary", "Renewal Due")
        ev.add("description", "planner renewal reminder — open dashboard for details.")
        ev.add("class", "PRIVATE")
        ev.add("dtstamp", datetime.now(tz))
        ev.add("dtstart", d)
        ev.add("dtend", d + timedelta(days=1))
        cal.add_component(ev)

    return cal.to_ical()
