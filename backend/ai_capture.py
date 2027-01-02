from __future__ import annotations

import asyncio
import copy
import logging
import re
import secrets
from datetime import datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, Field

from backend.config import Settings
from backend.db import BALANCE_KEYS, LIABILITY_TYPES, migrate_state, recompute_finance
from backend.fx import ALL_CURRENCIES, COIN_DECIMALS_8, round_ccy

logger = logging.getLogger("planner.ai_capture")

VALID_TASK_CATEGORIES = {"deep", "admin", "health", "money", "life", "rest"}
VALID_TX_TYPES = {"income", "expense", "transfer", "debt_payment", "goal_deposit"}
VALID_CURRENCIES = set(ALL_CURRENCIES)
CurrencyCode = Literal["AED", "INR", "USD", "EUR", "GBP", "USDT", "USDC", "BTC", "ETH", "SOL"]

SENSITIVE_KEYWORDS = re.compile(
    r"\b(debt|loan|credit|card|salary|paycheck|bank|rent|tax|visa|medical|doctor|therapy|"
    r"password|bill|transfer|emi|balance|savings|germany fund|income|invoice|owe)\b",
    re.IGNORECASE,
)


class CaptureAction(BaseModel):
    type: Literal[
        "add_task",
        "complete_task",
        "log_expense",
        "log_income",
        "log_transfer",
        "log_debt_payment",
        "log_goal_deposit",
        "log_savings",
        "log_habit",
        "set_focus",
        "add_reminder",
        "log_balance",
    ]
    title: str = Field(description="Concise human-readable description of this action.")
    date: str | None = Field(default=None, description="Local date in YYYY-MM-DD format.")
    time: str | None = Field(default=None, description="Local 24-hour time in HH:MM format.")
    duration_min: int | None = Field(default=None, description="Task duration in minutes (5-480).")
    category: str | None = Field(
        default=None,
        description="Task category, balance bucket, or transaction category matching user's categories list.",
    )
    reason: str | None = Field(
        default=None,
        description="Why the money moved or short transaction description (e.g. 'groceries at Carrefour').",
    )
    amount: float | None = Field(default=None, description="Positive numeric money or crypto amount.")
    currency: CurrencyCode | None = Field(
        default=None,
        description="Currency/ticker code: fiat (AED, INR, USD, EUR, GBP) or crypto (USDT, USDC, BTC, ETH, SOL).",
    )
    account_id: str | None = Field(default=None, description="Matching source account ID from provided accounts list.")
    account_name: str | None = Field(default=None, description="Source account name if ID is uncertain.")
    to_account_id: str | None = Field(default=None, description="Destination account ID for transfers/deposits/debt payments.")
    to_account_name: str | None = Field(default=None, description="Destination account name if ID is uncertain.")
    goal_id: str | None = Field(default=None, description="Matching goal ID from provided goals list.")
    debt_id: str | None = Field(default=None, description="Matching debt ID from provided debts list.")
    goal_key: Literal["debt", "germany", "income"] | None = Field(
        default=None, description="Optional legacy hint if exact goal_id/debt_id is unclear."
    )
    habit_name: str | None = Field(default=None, description="Existing habit name to mark done.")
    hours: float | None = Field(default=None, description="Hours to set for weekly balance.")
    priority: int | None = Field(default=None, description="Task priority 1 (high), 2 (medium), 3 (low).")
    private: bool | None = Field(
        default=None, description="True if sensitive/financial/medical and should be redacted on calendar feed."
    )
    reminder_repeat: Literal["once", "daily"] | None = Field(
        default=None, description="Whether reminder fires once or daily at the specified HH:MM."
    )
    target_task_match: str | None = Field(
        default=None, description="Short phrase matching an existing task title to mark complete."
    )


class CapturePlan(BaseModel):
    summary: str = Field(description="One-sentence summary of what will be logged.")
    confidence: float = Field(description="Parser confidence from 0.0 to 1.0.")
    actions: list[CaptureAction] = Field(description="Ordered structured actions to apply.")
    warnings: list[str] = Field(default_factory=list, description="Any ambiguities or assumptions.")


class CaptureError(RuntimeError):
    """User-safe Magic Capture error."""


class CaptureTimeoutError(CaptureError):
    """Gemini request timed out before Cloudflare's gateway limit."""


def _is_valid_date(val: str | None) -> bool:
    if not val or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", val):
        return False
    try:
        datetime.strptime(val, "%Y-%m-%d")
        return True
    except ValueError:
        return False


def _is_valid_time(val: str | None) -> bool:
    if not val or not re.fullmatch(r"\d{2}:\d{2}", val):
        return False
    hh, mm = int(val[:2]), int(val[3:])
    return 0 <= hh <= 23 and 0 <= mm <= 59


def _build_system_instruction(state: dict[str, Any], now_local: datetime) -> str:
    s = migrate_state(state)
    habits = [h.get("name", "") for h in s.get("habits", []) if h.get("name")]
    open_tasks = [
        f"{t.get('title', '')} ({t.get('date', '')})"
        for t in s.get("tasks", [])
        if not t.get("done")
    ][:15]
    accounts = [
        f"{a.get('id')}: {a.get('name')} ({a.get('type')}, {a.get('currency')})"
        for a in s.get("accounts", [])
    ][:20]
    goals = [f"{g.get('id')}: {g.get('title')}" for g in s.get("goals", [])][:20]
    debts = [f"{d.get('id')}: {d.get('title')}" for d in s.get("debts", [])][:20]
    categories = [str(c) for c in s.get("categories", [])][:30]
    default_ccy = s.get("currency", "AED")
    return (
        "You are the Magic Capture parser for 'planner', a private personal life & money dashboard.\n"
        f"Current local date/time: {now_local.strftime('%Y-%m-%d %H:%M %A')} ({now_local.tzinfo}).\n"
        f"Default currency: {default_ccy}.\n"
        f"Supported currencies — Fiat: AED, INR, USD, EUR, GBP; Crypto: USDT, USDC, BTC, ETH, SOL.\n"
        f"Accounts (read-only): {'; '.join(accounts) if accounts else 'none'}.\n"
        f"Goals (read-only): {'; '.join(goals) if goals else 'none'}.\n"
        f"Debts (read-only): {'; '.join(debts) if debts else 'none'}.\n"
        f"Categories: {', '.join(categories) if categories else 'Other'}.\n"
        f"Existing habits: {', '.join(habits) if habits else 'none'}.\n"
        f"Open tasks: {', '.join(open_tasks) if open_tasks else 'none'}.\n"
        "Rules:\n"
        "- Extract every discrete action mentioned by the user into actions.\n"
        "- Recognize fiat (AED, INR, USD, EUR, GBP) and crypto tickers (USDT, USDC, BTC, ETH, SOL) accurately.\n"
        "- Route crypto income, purchases, or transfers to the matching crypto wallet account (type 'crypto') when present.\n"
        "- Resolve relative dates ('today', 'tomorrow', 'next Monday') to YYYY-MM-DD.\n"
        "- Set private=true on tasks involving money, debt, loans, medical/health appointments, bills, or visas.\n"
        "- Match account_id/to_account_id, goal_id, debt_id, and category from the read-only lists above when mentioned.\n"
        "- For transfers between accounts use log_transfer with account_id (from) and to_account_id (to).\n"
        "- For debt/card/BNPL payments use log_debt_payment with account_id (source) and to_account_id (matching credit/loan account) and/or debt_id.\n"
        "- For goal/savings deposits (e.g. Germany move fund) use log_goal_deposit with goal_id.\n"
        "- Always fill reason with a concise explanation of why the money moved.\n"
        "- Do not invent actions the user did not imply. If unsure, add a brief warning."
    )


def _friendly_gemini_error(exc: Exception, model: str) -> str:
    msg = str(exc)
    low = msg.lower()
    code = getattr(exc, "code", None)
    status = str(getattr(exc, "status", "") or "").upper()
    if code in (401, 403) or "api_key" in low or "api key" in low or "permission_denied" in status or "unauthenticated" in status:
        return "Gemini API key is invalid or unauthorized. Check GEMINI_API_KEY in .env."
    if code == 429 or "resource_exhausted" in status or "quota" in low or "rate limit" in low:
        return "Gemini rate limit or quota exceeded. Wait a moment and try again."
    if code == 404 or "not_found" in status or "not found" in low or "deprecated" in low or "no longer available" in low:
        return f"Gemini model '{model}' is unavailable or deprecated. Set GEMINI_MODEL=gemini-3.5-flash-lite."
    if "timeout" in low or "timed out" in low or "deadline_exceeded" in status:
        return "Gemini request timed out. Try again with a shorter note."
    suffix = f"HTTP {code}" if code else type(exc).__name__
    return f"Gemini model error ({suffix}). Check server logs for details."


def _parse_sync(settings: Settings, text: str, state: dict[str, Any], now_local: datetime) -> CapturePlan:
    if not settings.gemini_api_key:
        raise CaptureError("GEMINI_API_KEY is not configured on the server.")
    cleaned = (text or "").strip()
    if not cleaned:
        raise CaptureError("Enter something to capture.")
    if len(cleaned) > 1500:
        raise CaptureError("Input is too long (max 1500 characters).")

    try:
        from google import genai
        from google.genai import types
    except ImportError as exc:
        raise CaptureError("google-genai SDK is not installed.") from exc

    model = settings.gemini_model or "gemini-3.5-flash-lite"
    client = genai.Client(
        api_key=settings.gemini_api_key,
        http_options=types.HttpOptions(
            timeout=20_000,
            retry_options=types.HttpRetryOptions(attempts=1),
        ),
    )
    system_instruction = _build_system_instruction(state, now_local)
    cfg_kwargs: dict[str, Any] = {
        "system_instruction": system_instruction,
        "temperature": 0.1,
        "response_mime_type": "application/json",
        "response_json_schema": CapturePlan.model_json_schema(),
    }
    if "flash-lite" in model or "3." in model:
        cfg_kwargs["thinking_config"] = types.ThinkingConfig(thinking_level="minimal")
    try:
        response = client.models.generate_content(
            model=model,
            contents=cleaned,
            config=types.GenerateContentConfig(**cfg_kwargs),
        )
    except Exception as exc:
        logger.exception("Gemini Magic Capture failed (model=%s)", model)
        friendly = _friendly_gemini_error(exc, model)
        if "timed out" in friendly.lower():
            raise CaptureTimeoutError(friendly) from exc
        raise CaptureError(friendly) from exc

    raw = getattr(response, "text", None) or ""
    if not raw:
        logger.error("Gemini Magic Capture returned empty text (model=%s)", model)
        raise CaptureError("Gemini returned an empty response. Try rephrasing.")
    try:
        plan = CapturePlan.model_validate_json(raw)
    except Exception as exc:
        logger.exception("Gemini JSON validation failed (model=%s, raw=%r)", model, raw[:500])
        raise CaptureError("Gemini returned invalid JSON for Magic Capture. Try rephrasing.") from exc

    plan.confidence = max(0.0, min(1.0, float(plan.confidence)))
    plan.actions = plan.actions[:12]
    return plan


async def parse_capture(
    settings: Settings,
    text: str,
    state: dict[str, Any],
    now_local: datetime,
) -> CapturePlan:
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(_parse_sync, settings, text, state, now_local),
            timeout=25.0,
        )
    except asyncio.TimeoutError as exc:
        logger.error("Gemini Magic Capture exceeded 25s timeout (model=%s)", settings.gemini_model)
        raise CaptureTimeoutError(
            "Gemini request timed out after 25 seconds. Please try again with a shorter note."
        ) from exc


def _new_id(prefix: str) -> str:
    return f"{prefix}-{secrets.token_hex(4)}"


def _match_by_id_or_name(items: list[dict[str, Any]], item_id: str | None, name: str | None, label_key: str) -> dict[str, Any] | None:
    if item_id:
        for it in items:
            if it.get("id") == item_id:
                return it
    q = (name or "").strip().lower()
    if not q:
        return None
    for it in items:
        lbl = str(it.get(label_key) or "").lower()
        if q == lbl or q in lbl or lbl in q:
            return it
    return None


def _match_habit(state: dict[str, Any], query: str) -> dict[str, Any] | None:
    return _match_by_id_or_name(state.get("habits", []), None, query, "name")


def _match_task(state: dict[str, Any], query: str) -> dict[str, Any] | None:
    q = (query or "").strip().lower()
    if not q:
        return None
    for t in state.get("tasks", []):
        if not t.get("done") and q in t.get("title", "").lower():
            return t
    return None


def apply_capture_actions(
    state: dict[str, Any],
    actions: list[dict[str, Any]],
    now_local: datetime,
    usd_per_unit: dict[str, float] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Apply validated CaptureActions and recompute all account/goal/debt balances."""
    s = migrate_state(copy.deepcopy(state), usd_per_unit)
    today = now_local.strftime("%Y-%m-%d")
    default_ccy = s.get("currency", "AED")
    default_acc_id = s["accounts"][0]["id"] if s.get("accounts") else None
    lines: list[str] = []
    undo_ops: list[dict[str, Any]] = []

    for raw in actions[:12]:
        a = CaptureAction.model_validate(raw)
        action_date = a.date if _is_valid_date(a.date) else today
        action_time = a.time if _is_valid_time(a.time) else ""
        ccy = (a.currency or default_ccy).upper()
        if ccy not in VALID_CURRENCIES:
            ccy = default_ccy

        if a.type == "add_task":
            cat = (a.category or "life").lower()
            if cat not in VALID_TASK_CATEGORIES:
                cat = "life"
            dur = max(5, min(480, int(a.duration_min) if a.duration_min is not None else 30))
            prio = int(a.priority) if a.priority in (1, 2, 3) else 2
            title = a.title.strip()[:160]
            if not title:
                continue
            is_private = bool(a.private) or cat == "money" or bool(SENSITIVE_KEYWORDS.search(title))
            tid = _new_id("t")
            s["tasks"].append(
                {
                    "id": tid,
                    "title": title,
                    "date": action_date,
                    "time": action_time,
                    "duration_min": dur,
                    "category": cat,
                    "done": False,
                    "priority": prio,
                    "private": is_private,
                }
            )
            undo_ops.append({"op": "remove_task", "id": tid})
            when = f"{action_date} {action_time}".strip()
            lines.append(f"+ Task: {title} ({when})")

        elif a.type == "complete_task":
            target = _match_task(s, a.target_task_match or a.title)
            if target:
                target["done"] = True
                undo_ops.append({"op": "uncheck_task", "id": target["id"]})
                lines.append(f"✓ Done: {target['title']}")
                _bump_day_rating(s, action_date, undo_ops)

        elif a.type in ("log_expense", "log_income", "log_transfer", "log_debt_payment", "log_goal_deposit", "log_savings"):
            if a.amount is None or a.amount <= 0 or a.amount > 100_000_000:
                continue
            amount = round_ccy(float(a.amount), ccy)
            if amount <= 0:
                continue
            tx_type = "goal_deposit" if a.type == "log_savings" else a.type.removeprefix("log_")
            if tx_type not in VALID_TX_TYPES:
                continue

            src_acc = _match_by_id_or_name(s["accounts"], a.account_id, a.account_name, "name")
            dst_acc = _match_by_id_or_name(s["accounts"], a.to_account_id, a.to_account_name, "name")
            if tx_type in ("income", "expense") and not src_acc and ccy in ("USDT", "USDC", "BTC", "ETH", "SOL"):
                # Prefer matching crypto wallet holding this ticker when user omits wallet name.
                src_acc = next(
                    (ac for ac in s["accounts"] if ac.get("type") == "crypto" and ac.get("currency") == ccy),
                    next((ac for ac in s["accounts"] if ac.get("type") == "crypto"), None),
                )
            account_id = src_acc["id"] if src_acc else default_acc_id
            to_account_id = dst_acc["id"] if dst_acc else None

            goal = _match_by_id_or_name(s["goals"], a.goal_id, a.title if tx_type == "goal_deposit" else None, "title")
            debt = _match_by_id_or_name(s["debts"], a.debt_id, a.title if tx_type == "debt_payment" else None, "title")

            dst_is_liab = bool(dst_acc and dst_acc.get("type") in LIABILITY_TYPES)
            if not debt and tx_type == "debt_payment" and dst_is_liab:
                debt = next((d for d in s["debts"] if d.get("linked_account_id") == dst_acc["id"]), None)
            elif not debt and tx_type == "debt_payment" and not dst_acc:
                liab_match = _match_by_id_or_name(
                    [ac for ac in s["accounts"] if ac.get("type") in LIABILITY_TYPES],
                    None,
                    a.to_account_name or a.title,
                    "name",
                )
                if liab_match:
                    dst_acc = liab_match
                    to_account_id = liab_match["id"]
                    dst_is_liab = True
                    debt = next((d for d in s["debts"] if d.get("linked_account_id") == liab_match["id"]), None)
                elif a.goal_key == "debt" and s["debts"]:
                    debt = s["debts"][0]
            if not goal and tx_type == "goal_deposit":
                if a.goal_key == "germany":
                    goal = _match_by_id_or_name(s["goals"], None, "germany", "title")
                if not goal and s["goals"]:
                    goal = next((g for g in s["goals"] if g.get("pillar") != "Income"), s["goals"][0])
            if not goal and tx_type == "income":
                goal = next((g for g in s["goals"] if g.get("pillar") == "Income"), None)

            if tx_type == "goal_deposit" and goal and not to_account_id and goal.get("linked_account_id") != account_id:
                to_account_id = goal.get("linked_account_id")
            if tx_type == "debt_payment" and debt and not to_account_id and debt.get("linked_account_id") != account_id:
                to_account_id = debt.get("linked_account_id")

            reason = (a.reason or a.title or "").strip()[:200]
            cat_default = {
                "income": "Salary",
                "expense": "Other",
                "transfer": "Transfer",
                "debt_payment": "Debt Payment",
                "goal_deposit": "Savings",
            }[tx_type]
            category = (a.category or cat_default).strip()[:40]
            txid = _new_id("tx")
            s["transactions"].insert(
                0,
                {
                    "id": txid,
                    "date": action_date,
                    "type": tx_type,
                    "amount": amount,
                    "currency": ccy,
                    "account_id": account_id,
                    "to_account_id": to_account_id,
                    "category": category,
                    "reason": reason,
                    "note": reason,
                    "goal_id": goal["id"] if goal else None,
                    "debt_id": debt["id"] if debt else None,
                    "tags": [],
                },
            )
            undo_ops.append({"op": "remove_tx", "id": txid})
            extra = f" → {dst_acc['name']}" if dst_acc and tx_type in ("transfer", "debt_payment") else ""
            if debt and tx_type == "debt_payment" and not dst_acc:
                extra = f" → {debt['title']}"
            elif goal and tx_type == "goal_deposit":
                extra = f" → {goal['title']}"
            amt_txt = f"{amount:,.8f}".rstrip("0").rstrip(".") if ccy in COIN_DECIMALS_8 else f"{amount:,.2f}"
            lines.append(f"+ {tx_type.replace('_', ' ').title()}: {amt_txt} {ccy} ({category}){extra} — {reason}")

        elif a.type == "log_habit":
            habit = _match_habit(s, a.habit_name or a.title)
            if habit:
                logs = s["habit_logs"].setdefault(action_date, [])
                if habit["id"] not in logs:
                    logs.append(habit["id"])
                    undo_ops.append({"op": "unlog_habit", "date": action_date, "id": habit["id"]})
                    lines.append(f"✓ Habit: {habit['name']} ({action_date})")
                    _bump_day_rating(s, action_date, undo_ops)

        elif a.type == "set_focus":
            prev_focus = s.get("focus_note", "")
            focus = a.title.strip()[:200]
            if focus:
                s["focus_note"] = focus
                undo_ops.append({"op": "restore_focus", "value": prev_focus})
                lines.append(f"◎ Focus: {focus}")

        elif a.type == "add_reminder":
            text = a.title.strip()[:200]
            if not text:
                continue
            repeat = a.reminder_repeat if a.reminder_repeat in ("once", "daily") else "once"
            rem_time = action_time or "09:00"
            if repeat == "once":
                fire_dt = datetime.strptime(f"{action_date} {rem_time}", "%Y-%m-%d %H:%M").replace(
                    tzinfo=now_local.tzinfo
                )
                if fire_dt <= now_local and not _is_valid_date(a.date):
                    fire_dt += timedelta(days=1)
                fire_at = fire_dt.strftime("%Y-%m-%dT%H:%M")
            else:
                fire_at = rem_time
            rid = _new_id("r")
            s["reminders"].append(
                {
                    "id": rid,
                    "text": text,
                    "fire_at": fire_at,
                    "repeat": repeat,
                    "enabled": True,
                    "sent": False,
                }
            )
            undo_ops.append({"op": "remove_reminder", "id": rid})
            lines.append(f"⏰ Reminder ({repeat}): {text} at {fire_at}")

        elif a.type == "log_balance":
            bucket = (a.category or "").lower()
            if bucket in BALANCE_KEYS and a.hours is not None and 0 <= a.hours <= 168:
                actual = s["balance"]["week_actual"]
                prev_val = float(actual.get(bucket, 0))
                new_val = round(float(a.hours), 1)
                actual[bucket] = new_val
                undo_ops.append({"op": "restore_balance", "bucket": bucket, "value": prev_val})
                lines.append(f"◔ Balance: {bucket} → {new_val}h/wk")

    recompute_finance(s, usd_per_unit)
    summary = "\n".join(lines) if lines else "No changes applied."
    return s, {"summary": summary, "undo_ops": undo_ops}


def _bump_day_rating(state: dict[str, Any], date_str: str, undo_ops: list[dict[str, Any]]) -> None:
    prev = state["day_ratings"].get(date_str)
    cur = int(prev) if isinstance(prev, (int, float)) else 0
    if cur < 4:
        state["day_ratings"][date_str] = cur + 1
        undo_ops.append({"op": "restore_rating", "date": date_str, "value": prev})


def undo_capture_on_state(
    current_state: dict[str, Any],
    current_version: int,
    entry: dict[str, Any],
    usd_per_unit: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Exact snapshot restore if version unchanged; otherwise apply inverse undo_ops and recompute balances."""
    if (
        entry.get("prev_state") is not None
        and entry.get("applied_version") == current_version
    ):
        return recompute_finance(migrate_state(copy.deepcopy(entry["prev_state"]), usd_per_unit), usd_per_unit)

    s = migrate_state(copy.deepcopy(current_state), usd_per_unit)
    meta = entry.get("created_ids") or {}
    ops = meta.get("undo_ops", [])
    for op in reversed(ops):
        kind = op.get("op")
        if kind == "remove_task":
            s["tasks"] = [t for t in s["tasks"] if t.get("id") != op["id"]]
        elif kind == "uncheck_task":
            for t in s["tasks"]:
                if t.get("id") == op["id"]:
                    t["done"] = False
        elif kind == "remove_tx":
            s["transactions"] = [tx for tx in s["transactions"] if tx.get("id") != op["id"]]
        elif kind == "unlog_habit":
            logs = s["habit_logs"].get(op["date"], [])
            if op["id"] in logs:
                logs.remove(op["id"])
        elif kind == "restore_focus":
            s["focus_note"] = op.get("value", "")
        elif kind == "remove_reminder":
            s["reminders"] = [r for r in s["reminders"] if r.get("id") != op["id"]]
        elif kind == "restore_balance":
            s["balance"]["week_actual"][op["bucket"]] = op["value"]
        elif kind == "restore_rating":
            if op.get("value") is None:
                s["day_ratings"].pop(op["date"], None)
            else:
                s["day_ratings"][op["date"]] = op["value"]
    return recompute_finance(s, usd_per_unit)
