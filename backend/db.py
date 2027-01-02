from __future__ import annotations

import copy
import json
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from backend.fx import FALLBACK_USD_PER_UNIT, convert_amount, get_cached_rates_map, round_ccy

MAX_STATE_BYTES = 2 * 1024 * 1024  # 2 MiB hard cap

BALANCE_KEYS = (
    "sleep",
    "work",
    "health",
    "learning",
    "relationships",
    "admin",
    "rest",
    "transit",
)

ACCOUNT_TYPES = (
    "checking",
    "savings",
    "cash",
    "credit",
    "loan",
    "bills_owed",
    "personal_owed",
    "other_owed",
    "investment",
    "crypto",
)
LIABILITY_TYPES = {"credit", "loan", "bills_owed", "personal_owed", "other_owed"}
LEGACY_ACCOUNT_TYPE_MAP = {"rent": "bills_owed", "business_license": "other_owed"}
TX_TYPES = ("income", "expense", "transfer", "debt_payment", "goal_deposit")
RECURRING_FREQS = ("one_off", "weekly", "monthly", "yearly")
BILL_SCOPES = ("personal", "business")
BILL_STATUSES = ("overdue", "upcoming", "paid")

DEFAULT_CATEGORIES = [
    "Salary",
    "Client Work",
    "Side Hustle",
    "Rent",
    "Food",
    "Transport",
    "Utilities",
    "Business",
    "Subscriptions",
    "Visa/Docs",
    "Health",
    "Fun",
    "Debt Payment",
    "Savings",
    "Transfer",
    "Other",
]


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _num(val: Any, default: float = 0.0) -> float:
    try:
        n = float(val)
        if n != n:  # NaN check
            return default
        return n
    except (TypeError, ValueError):
        return default


def default_state() -> dict[str, Any]:
    return {
        "schema_version": 2,
        "year": 2027,
        "currency": "AED",
        "focus_note": "",
        "tasks": [],
        "habits": [
            {"id": "h-german", "name": "German Study", "category": "learning", "color": "#a855f7"},
            {"id": "h-outreach", "name": "Outreach / Work Sprint", "category": "deep", "color": "#10b981"},
            {"id": "h-expense", "name": "Daily Expense Log", "category": "money", "color": "#f59e0b"},
            {"id": "h-nospend", "name": "Zero Impulse Spend", "category": "money", "color": "#f43f7e"},
            {"id": "h-gym", "name": "Gym / Move", "category": "health", "color": "#fb923c"},
        ],
        "habit_logs": {},
        "categories": list(DEFAULT_CATEGORIES),
        "accounts": [
            {
                "id": "acc-checking",
                "name": "Main Checking",
                "type": "checking",
                "currency": "AED",
                "opening_balance": 0.0,
                "balance": 0.0,
                "institution": "",
                "credit_limit": None,
                "due_day": None,
                "due_date": None,
                "pending_payments": [],
                "include_in_net_worth": True,
            },
            {
                "id": "acc-savings",
                "name": "Germany Vault",
                "type": "savings",
                "currency": "AED",
                "opening_balance": 0.0,
                "balance": 0.0,
                "institution": "",
                "credit_limit": None,
                "due_day": None,
                "due_date": None,
                "pending_payments": [],
                "include_in_net_worth": True,
            },
            {
                "id": "acc-cash",
                "name": "Cash Wallet",
                "type": "cash",
                "currency": "AED",
                "opening_balance": 0.0,
                "balance": 0.0,
                "institution": "",
                "credit_limit": None,
                "due_day": None,
                "due_date": None,
                "pending_payments": [],
                "include_in_net_worth": True,
            },
        ],
        "transactions": [],
        "goals": [
            {
                "id": "goal-germany",
                "title": "Germany Move Fund",
                "pillar": "Germany Fund",
                "target_amount": 60000.0,
                "opening_amount": 0.0,
                "current_amount": 0.0,
                "target_date": "2027-09-01",
                "currency": "AED",
                "linked_account_id": "acc-savings",
                "activities": [
                    {"id": "ga-g1", "text": "Auto-transfer weekly savings", "freq": "Weekly", "done": False},
                    {"id": "ga-g2", "text": "Blocked account & visa checklist", "freq": "Bi-weekly", "done": False},
                ],
            },
            {
                "id": "goal-income",
                "title": "2027 Income Target",
                "pillar": "Income",
                "target_amount": 240000.0,
                "opening_amount": 0.0,
                "current_amount": 0.0,
                "target_date": "2027-12-31",
                "currency": "AED",
                "linked_account_id": "acc-checking",
                "activities": [
                    {"id": "ga-i1", "text": "Outreach sprint (5 prospects)", "freq": "3x / week", "done": False},
                    {"id": "ga-i2", "text": "Deliver client milestone", "freq": "Weekly", "done": False},
                ],
            },
        ],
        "debts": [
            {
                "id": "debt-main",
                "title": "Primary Debt Payoff",
                "total_amount": 50000.0,
                "opening_remaining": 50000.0,
                "remaining_amount": 50000.0,
                "min_payment": 0.0,
                "due_day": None,
                "apr": 0.0,
                "target_date": "2027-06-30",
                "linked_account_id": None,
            }
        ],
        "recurring": [],
        "balance": {
            "week_target": {
                "sleep": 52,
                "work": 45,
                "health": 8,
                "learning": 10,
                "relationships": 15,
                "admin": 8,
                "rest": 22,
                "transit": 8,
            },
            "week_actual": {
                "sleep": 49,
                "work": 48,
                "health": 5,
                "learning": 6,
                "relationships": 12,
                "admin": 10,
                "rest": 28,
                "transit": 10,
            },
            "notes": "",
        },
        "day_ratings": {},
        "reminders": [],
    }


def migrate_state(raw: Any, usd_per_unit: dict[str, float] | None = None) -> dict[str, Any]:
    """Upgrade legacy v1 app_state safely in place without ever re-seeding deleted data."""
    if not isinstance(raw, dict):
        raise ValueError("Stored state must be a JSON object.")
    s = copy.deepcopy(raw)
    base_ccy = str(s.get("currency") or "AED").upper()
    s.setdefault("year", 2027)
    s["currency"] = base_ccy
    s.setdefault("focus_note", "")
    s.setdefault("tasks", [])
    s.setdefault("habits", [])
    s.setdefault("habit_logs", {})
    s.setdefault("day_ratings", {})
    s.setdefault("reminders", [])
    s.setdefault(
        "balance",
        {
            "week_target": {k: 0 for k in BALANCE_KEYS},
            "week_actual": {k: 0 for k in BALANCE_KEYS},
            "notes": "",
        },
    )

    if not isinstance(s.get("categories"), list):
        s["categories"] = []

    if not isinstance(s.get("accounts"), list):
        s["accounts"] = []
    for acc in s["accounts"]:
        raw_type = acc.get("type") or "checking"
        acc["type"] = LEGACY_ACCOUNT_TYPE_MAP.get(raw_type, raw_type)
        acc["currency"] = str(acc.get("currency") or base_ccy).upper()
        if "opening_balance" not in acc:
            acc["opening_balance"] = round_ccy(_num(acc.get("balance", 0)), acc["currency"])
        else:
            acc["opening_balance"] = round_ccy(_num(acc.get("opening_balance", 0)), acc["currency"])
        acc.setdefault("institution", "")
        acc.setdefault("credit_limit", None)
        acc.setdefault("due_day", None)
        acc.setdefault("due_date", None)
        acc.setdefault("target_date", None)
        acc.setdefault("apr", None)
        acc.setdefault("min_payment", None)
        acc.setdefault("original_amount", None)
        if not isinstance(acc.get("pending_payments"), list):
            acc["pending_payments"] = []
        norm_payments: list[dict[str, Any]] = []
        for idx, pp in enumerate(acc["pending_payments"]):
            if not isinstance(pp, dict):
                continue
            status = pp.get("status") if pp.get("status") in ("pending", "paid") else "pending"
            norm_payments.append(
                {
                    "id": str(pp.get("id") or f"pp-{acc.get('id', 'acc')}-{idx}"),
                    "label": str(pp.get("label") or "Payment")[:80],
                    "amount": round_ccy(max(0.0, _num(pp.get("amount"), 0.0)), acc["currency"]),
                    "due_date": str(pp.get("due_date") or "")[:10],
                    "status": status,
                }
            )
        acc["pending_payments"] = norm_payments
        acc.setdefault("include_in_net_worth", True)

    if not isinstance(s.get("debts"), list):
        s["debts"] = []

    if not isinstance(s.get("recurring"), list):
        s["recurring"] = []
    for rec in s["recurring"]:
        if isinstance(rec, dict):
            rec["currency"] = str(rec.get("currency") or base_ccy).upper()
            freq = str(rec.get("frequency") or "monthly")
            rec["frequency"] = freq if freq in RECURRING_FREQS else "monthly"
            rec["amount"] = round_ccy(max(0.0, _num(rec.get("amount"), 0.0)), rec["currency"])
            rec["scope"] = "business" if rec.get("scope") == "business" else "personal"
            due = str(rec.get("due_date") or rec.get("next_due_date") or "")[:10]
            rec["due_date"] = due
            rec["next_due_date"] = due
            status = str(rec.get("status") or "upcoming")
            rec["status"] = status if status in BILL_STATUSES else "upcoming"
            default_remind = 60 if rec["frequency"] == "yearly" else 7
            raw_remind = rec.get("remind_days_before")
            rec["remind_days_before"] = (
                max(0, int(_num(raw_remind, default_remind))) if raw_remind is not None else default_remind
            )
            rec.setdefault("category", "Business" if rec["scope"] == "business" else "Other")
            rec.setdefault("active", True)

    # Migrate legacy dict-based goals: { debt: {...}, germany: {...}, income: {...} }
    raw_goals = s.get("goals")
    legacy_goal_map: dict[str, str] = {}
    if isinstance(raw_goals, dict):
        migrated_goals: list[dict[str, Any]] = []
        debt_dict = raw_goals.get("debt")
        if isinstance(debt_dict, dict):
            total = round(max(0.0, _num(debt_dict.get("target_total") or debt_dict.get("starting_balance"), 50000.0)), 2)
            paid = round(max(0.0, _num(debt_dict.get("paid_total"), 0.0)), 2)
            rem = round(max(0.0, total - paid), 2)
            s["debts"].append(
                {
                    "id": "debt-main",
                    "title": str(debt_dict.get("label") or "Debt Payoff"),
                    "total_amount": total,
                    "opening_remaining": rem,
                    "remaining_amount": rem,
                    "min_payment": round(max(0.0, _num(debt_dict.get("min_payment"), 0.0)), 2),
                    "due_day": debt_dict.get("due_day"),
                    "apr": round(max(0.0, _num(debt_dict.get("apr"), 0.0)), 2),
                    "target_date": str(debt_dict.get("target_date") or "2027-06-30"),
                    "linked_account_id": None,
                }
            )
            legacy_goal_map["debt"] = "debt-main"

        germ_dict = raw_goals.get("germany")
        if isinstance(germ_dict, dict):
            saved = round(max(0.0, _num(germ_dict.get("saved_total"), 0.0)), 2)
            migrated_goals.append(
                {
                    "id": "goal-germany",
                    "title": str(germ_dict.get("label") or "Germany Move Fund"),
                    "pillar": "Germany Fund",
                    "target_amount": round(max(1.0, _num(germ_dict.get("target_total"), 60000.0)), 2),
                    "opening_amount": saved,
                    "current_amount": saved,
                    "target_date": str(germ_dict.get("target_date") or "2027-09-01"),
                    "currency": str(germ_dict.get("currency") or base_ccy).upper(),
                    "linked_account_id": s["accounts"][1]["id"] if len(s["accounts"]) > 1 else None,
                    "activities": germ_dict.get("activities") if isinstance(germ_dict.get("activities"), list) else [],
                }
            )
            legacy_goal_map["germany"] = "goal-germany"

        inc_dict = raw_goals.get("income")
        if isinstance(inc_dict, dict):
            earned = round(max(0.0, _num(inc_dict.get("earned_total"), 0.0)), 2)
            migrated_goals.append(
                {
                    "id": "goal-income",
                    "title": str(inc_dict.get("label") or "2027 Income Target"),
                    "pillar": "Income",
                    "target_amount": round(max(1.0, _num(inc_dict.get("target_total"), 240000.0)), 2),
                    "opening_amount": earned,
                    "current_amount": earned,
                    "target_date": str(inc_dict.get("target_date") or "2027-12-31"),
                    "currency": str(inc_dict.get("currency") or base_ccy).upper(),
                    "linked_account_id": s["accounts"][0]["id"] if s["accounts"] else None,
                    "activities": inc_dict.get("activities") if isinstance(inc_dict.get("activities"), list) else [],
                }
            )
            legacy_goal_map["income"] = "goal-income"
        s["goals"] = migrated_goals
    elif not isinstance(raw_goals, list):
        s["goals"] = []

    # Normalize goal & debt opening markers so recomputation never double-counts migrated totals.
    for g in s["goals"]:
        g["currency"] = str(g.get("currency") or base_ccy).upper()
        if "target_amount" not in g:
            g["target_amount"] = round_ccy(max(0.0, _num(g.get("target_total"), 0.0)), g["currency"])
        if "opening_amount" not in g:
            g["opening_amount"] = round_ccy(max(0.0, _num(g.get("current_amount"), 0.0)), g["currency"])
        g.setdefault("title", g.get("label") or "Goal")
        g.setdefault("pillar", "Germany Fund")
        g.setdefault("target_date", "2027-12-31")
        g.setdefault("linked_account_id", None)
        if not isinstance(g.get("activities"), list):
            g["activities"] = []

    for d in s["debts"]:
        d.setdefault("title", "Debt")
        d["currency"] = str(d.get("currency") or base_ccy).upper()
        total = round_ccy(max(0.0, _num(d.get("total_amount"), 0.0)), d["currency"])
        d["total_amount"] = total
        if "opening_remaining" not in d:
            d["opening_remaining"] = round_ccy(max(0.0, _num(d.get("remaining_amount", total), total)), d["currency"])
        d.setdefault("min_payment", 0.0)
        d.setdefault("due_day", None)
        d.setdefault("apr", 0.0)
        d.setdefault("target_date", "2027-12-31")
        d.setdefault("linked_account_id", None)

    # Normalize transactions (only remap unmigrated legacy txs when legacy dict was converted).
    if not isinstance(s.get("transactions"), list):
        s["transactions"] = []
    default_acc_id = s["accounts"][0]["id"] if s["accounts"] else None
    had_legacy_dict = bool(legacy_goal_map)
    for tx in s["transactions"]:
        tx_type = str(tx.get("type") or "expense")
        if tx_type == "savings":
            tx_type = "goal_deposit"
        tx["type"] = tx_type if tx_type in TX_TYPES else "expense"
        tx["currency"] = str(tx.get("currency") or base_ccy).upper()
        tx["amount"] = round_ccy(max(0.0, _num(tx.get("amount"), 0.0)), tx["currency"])
        tx.setdefault("account_id", default_acc_id)
        tx.setdefault("to_account_id", None)
        reason = tx.get("reason") if tx.get("reason") is not None else tx.get("note", "")
        tx["reason"] = str(reason or "")[:200]
        tx["note"] = tx["reason"]
        tx.setdefault("category", "Other")
        tx.setdefault("tags", [])
        gid = tx.get("goal_id")
        if had_legacy_dict:
            # Legacy v1 goals already baked historical totals into opening_amount/opening_remaining.
            tx.setdefault("_legacy_baked", True)
            if gid == "debt" or tx["type"] == "debt_payment":
                tx["debt_id"] = tx.get("debt_id") or legacy_goal_map.get("debt")
                tx["goal_id"] = None
            elif gid in legacy_goal_map:
                tx["goal_id"] = legacy_goal_map[gid]
        else:
            tx.setdefault("debt_id", None)

    s["schema_version"] = 2
    return recompute_finance(s, usd_per_unit)


def recompute_finance(state: dict[str, Any], usd_per_unit: dict[str, float] | None = None) -> dict[str, Any]:
    """Deterministically derive account balances, goal progress, and debt remaining using live FX conversion."""
    rates = usd_per_unit or FALLBACK_USD_PER_UNIT
    base_ccy = str(state.get("currency") or "AED").upper()
    acc_map = {a["id"]: a for a in state.get("accounts", []) if isinstance(a, dict) and a.get("id")}
    goal_map = {g["id"]: g for g in state.get("goals", []) if isinstance(g, dict) and g.get("id")}
    debt_map = {d["id"]: d for d in state.get("debts", []) if isinstance(d, dict) and d.get("id")}

    for a in acc_map.values():
        a["balance"] = round_ccy(_num(a.get("opening_balance", 0)), a.get("currency", base_ccy))
    for g in goal_map.values():
        g["current_amount"] = round_ccy(max(0.0, _num(g.get("opening_amount", 0))), g.get("currency", base_ccy))
    for d in debt_map.values():
        d["remaining_amount"] = round_ccy(
            max(0.0, _num(d.get("opening_remaining", d.get("total_amount", 0)))),
            d.get("currency", base_ccy),
        )

    def apply_out(acc_id: str | None, amt: float, tx_ccy: str) -> None:
        a = acc_map.get(acc_id) if acc_id else None
        if not a:
            return
        ac = a.get("currency", base_ccy)
        delta = convert_amount(amt, tx_ccy, ac, rates)
        if a.get("type") in LIABILITY_TYPES:
            a["balance"] = round_ccy(a["balance"] + delta, ac)  # spending on card increases owed
        else:
            a["balance"] = round_ccy(a["balance"] - delta, ac)

    def apply_in(acc_id: str | None, amt: float, tx_ccy: str) -> None:
        a = acc_map.get(acc_id) if acc_id else None
        if not a:
            return
        ac = a.get("currency", base_ccy)
        delta = convert_amount(amt, tx_ccy, ac, rates)
        if a.get("type") in LIABILITY_TYPES:
            a["balance"] = round_ccy(a["balance"] - delta, ac)  # payment reduces owed
        else:
            a["balance"] = round_ccy(a["balance"] + delta, ac)

    for tx in state.get("transactions", []):
        if not isinstance(tx, dict):
            continue
        tx_ccy = str(tx.get("currency") or base_ccy).upper()
        amt = round_ccy(max(0.0, _num(tx.get("amount"), 0.0)), tx_ccy)
        if amt <= 0:
            continue
        t_type = tx.get("type")
        if t_type == "savings":
            t_type = "goal_deposit"
        src = tx.get("account_id")
        dst = tx.get("to_account_id")
        gid = tx.get("goal_id")
        did = tx.get("debt_id")
        baked = bool(tx.get("_legacy_baked"))

        if t_type == "income":
            apply_in(src, amt, tx_ccy)
            if not baked and gid in goal_map:
                gc = goal_map[gid].get("currency", base_ccy)
                goal_map[gid]["current_amount"] = round_ccy(
                    goal_map[gid]["current_amount"] + convert_amount(amt, tx_ccy, gc, rates), gc
                )

        elif t_type == "expense":
            apply_out(src, amt, tx_ccy)

        elif t_type == "transfer":
            if src and dst and src != dst:
                apply_out(src, amt, tx_ccy)
                apply_in(dst, amt, tx_ccy)

        elif t_type == "debt_payment":
            if src:
                apply_out(src, amt, tx_ccy)
            debt = debt_map.get(did) if did else None
            if dst and dst != src:
                apply_in(dst, amt, tx_ccy)
            elif debt and debt.get("linked_account_id") and debt["linked_account_id"] != src:
                apply_in(debt["linked_account_id"], amt, tx_ccy)
            if not baked and debt:
                dc = debt.get("currency", base_ccy)
                debt["remaining_amount"] = round_ccy(
                    max(0.0, debt["remaining_amount"] - convert_amount(amt, tx_ccy, dc, rates)), dc
                )

        elif t_type == "goal_deposit":
            goal = goal_map.get(gid) if gid else None
            dest_acc = dst or (goal.get("linked_account_id") if goal else None)
            if src and dest_acc and src != dest_acc:
                apply_out(src, amt, tx_ccy)
                apply_in(dest_acc, amt, tx_ccy)
            elif src and not dest_acc:
                apply_out(src, amt, tx_ccy)
            elif not src and dest_acc:
                apply_in(dest_acc, amt, tx_ccy)
            if not baked and goal:
                gc = goal.get("currency", base_ccy)
                goal_map[gid]["current_amount"] = round_ccy(
                    goal_map[gid]["current_amount"] + convert_amount(amt, tx_ccy, gc, rates), gc
                )

    return state


def finance_totals(state: dict[str, Any], usd_per_unit: dict[str, float] | None = None) -> dict[str, float]:
    """Compute Net Worth, Liquid Cash, Crypto, Total Debt (single source of truth), and Total Goal Savings."""
    rates = usd_per_unit or FALLBACK_USD_PER_UNIT
    base_ccy = str(state.get("currency") or "AED").upper()
    accounts = state.get("accounts", [])
    debts = state.get("debts", [])
    goals = state.get("goals", [])
    liab_acc_ids = {a.get("id") for a in accounts if a.get("type") in LIABILITY_TYPES and a.get("id")}

    assets = 0.0
    liquid_cash = 0.0
    crypto_total = 0.0
    acc_liabilities = 0.0
    for a in accounts:
        ac = str(a.get("currency") or base_ccy).upper()
        bal = convert_amount(_num(a.get("balance", 0)), ac, base_ccy, rates)
        a_type = a.get("type", "checking")
        if a_type in LIABILITY_TYPES:
            if a.get("include_in_net_worth", True):
                acc_liabilities += max(0.0, bal)
        else:
            if a.get("include_in_net_worth", True):
                assets += bal
            if a_type in ("checking", "cash", "savings"):
                liquid_cash += bal
            elif a_type == "crypto":
                crypto_total += bal

    # Only include standalone debts NOT already represented by a credit/loan account.
    standalone_debt = sum(
        max(0.0, convert_amount(_num(d.get("remaining_amount", 0)), d.get("currency", base_ccy), base_ccy, rates))
        for d in debts
        if not d.get("linked_account_id") or d.get("linked_account_id") not in liab_acc_ids
    )
    total_debt = acc_liabilities + standalone_debt
    total_goal_savings = sum(
        max(0.0, convert_amount(_num(g.get("current_amount", 0)), g.get("currency", base_ccy), base_ccy, rates))
        for g in goals
        if g.get("pillar") != "Income"
    )
    return {
        "assets": round_ccy(assets, base_ccy),
        "liquid_cash": round_ccy(liquid_cash, base_ccy),
        "crypto_total": round_ccy(crypto_total, base_ccy),
        "total_debt": round_ccy(total_debt, base_ccy),
        "net_worth": round_ccy(assets - total_debt, base_ccy),
        "total_goal_savings": round_ccy(total_goal_savings, base_ccy),
    }


def validate_state(data: Any, usd_per_unit: dict[str, float] | None = None) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ValueError("State must be a JSON object.")
    s = migrate_state(data, usd_per_unit)
    encoded = json.dumps(s, ensure_ascii=False)
    if len(encoded.encode("utf-8")) > MAX_STATE_BYTES:
        raise ValueError("State payload exceeds maximum allowed size.")

    required_keys = {
        "tasks": list,
        "habits": list,
        "habit_logs": dict,
        "transactions": list,
        "accounts": list,
        "goals": list,
        "debts": list,
        "recurring": list,
        "categories": list,
        "balance": dict,
        "day_ratings": dict,
        "reminders": list,
    }
    for key, expected_type in required_keys.items():
        if key not in s or not isinstance(s[key], expected_type):
            raise ValueError(f"State field {key!r} must be a {expected_type.__name__}.")

    for acc in s["accounts"]:
        if not isinstance(acc, dict) or not acc.get("id") or not acc.get("name"):
            raise ValueError("Each account must have an id and name.")
        if acc.get("type") not in ACCOUNT_TYPES:
            raise ValueError(f"Invalid account type: {acc.get('type')!r}.")

    for rec in s["recurring"]:
        if not isinstance(rec, dict) or rec.get("frequency", "monthly") not in RECURRING_FREQS:
            raise ValueError("Invalid recurring item frequency.")

    for bucket in ("week_target", "week_actual"):
        if bucket not in s["balance"] or not isinstance(s["balance"][bucket], dict):
            raise ValueError(f"balance.{bucket} must be an object.")
        for k in BALANCE_KEYS:
            val = s["balance"][bucket].get(k, 0)
            if not isinstance(val, (int, float)) or val < 0 or val > 168:
                raise ValueError(f"balance.{bucket}.{k} must be between 0 and 168.")

    return s


class Database:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()

    def connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.path), timeout=10.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def init_db(self) -> None:
        with self._lock, self.connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS app_state (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    version INTEGER NOT NULL DEFAULT 1,
                    data_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS capture_history (
                    id TEXT PRIMARY KEY,
                    source TEXT NOT NULL,
                    raw_text TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    plan_json TEXT NOT NULL,
                    prev_state_json TEXT,
                    applied_version INTEGER,
                    created_ids_json TEXT,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at TEXT NOT NULL,
                    resolved_at TEXT
                );

                CREATE TABLE IF NOT EXISTS sessions (
                    token_hash TEXT PRIMARY KEY,
                    username TEXT NOT NULL,
                    csrf_token TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    ip TEXT,
                    user_agent TEXT
                );

                CREATE TABLE IF NOT EXISTS login_attempts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ip TEXT NOT NULL,
                    attempted_at REAL NOT NULL,
                    success INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_login_attempts_time
                    ON login_attempts(attempted_at);

                CREATE TABLE IF NOT EXISTS audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    action TEXT NOT NULL,
                    detail TEXT
                );

                CREATE TABLE IF NOT EXISTS fx_cache (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    data_json TEXT NOT NULL,
                    fetched_at REAL NOT NULL
                );
                """
            )
            row = conn.execute("SELECT id, data_json FROM app_state WHERE id = 1").fetchone()
            if row is None:
                now = utc_now_iso()
                conn.execute(
                    "INSERT INTO app_state (id, version, data_json, updated_at) VALUES (1, 1, ?, ?)",
                    (json.dumps(default_state(), ensure_ascii=False), now),
                )
            else:
                parsed = json.loads(row["data_json"])
                if parsed.get("schema_version") != 2 or not isinstance(parsed.get("goals"), list):
                    migrated = migrate_state(parsed)
                    conn.execute(
                        "UPDATE app_state SET data_json = ?, updated_at = ? WHERE id = 1",
                        (json.dumps(migrated, ensure_ascii=False), utc_now_iso()),
                    )

    def get_fx_cache(self) -> tuple[dict[str, Any], float] | None:
        with self._lock, self.connect() as conn:
            row = conn.execute(
                "SELECT data_json, fetched_at FROM fx_cache WHERE id = 1"
            ).fetchone()
            if not row:
                return None
            return json.loads(row["data_json"]), float(row["fetched_at"])

    def save_fx_cache(self, payload: dict[str, Any], fetched_at: float) -> None:
        with self._lock, self.connect() as conn:
            conn.execute(
                "INSERT INTO fx_cache (id, data_json, fetched_at) VALUES (1, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET data_json = excluded.data_json, fetched_at = excluded.fetched_at",
                (json.dumps(payload, ensure_ascii=False), float(fetched_at)),
            )

    def get_state(self) -> dict[str, Any]:
        rates = get_cached_rates_map(self)
        with self._lock, self.connect() as conn:
            row = conn.execute(
                "SELECT version, data_json, updated_at FROM app_state WHERE id = 1"
            ).fetchone()
            if row is None:
                self.init_db()
                row = conn.execute(
                    "SELECT version, data_json, updated_at FROM app_state WHERE id = 1"
                ).fetchone()
            state = migrate_state(json.loads(row["data_json"]), rates)
            return {
                "version": row["version"],
                "updated_at": row["updated_at"],
                "state": state,
            }

    def save_state(self, new_state: dict[str, Any], expected_version: int) -> dict[str, Any]:
        rates = get_cached_rates_map(self)
        validated = validate_state(new_state, rates)
        encoded = json.dumps(validated, ensure_ascii=False)
        now = utc_now_iso()
        with self._lock, self.connect() as conn:
            cur = conn.execute(
                "UPDATE app_state SET version = version + 1, data_json = ?, updated_at = ? "
                "WHERE id = 1 AND version = ?",
                (encoded, now, expected_version),
            )
            if cur.rowcount == 0:
                latest = conn.execute(
                    "SELECT version, data_json, updated_at FROM app_state WHERE id = 1"
                ).fetchone()
                raise ConflictError(
                    latest["version"],
                    latest["updated_at"],
                    migrate_state(json.loads(latest["data_json"]), rates),
                )
            return {
                "version": expected_version + 1,
                "updated_at": now,
                "state": validated,
            }

    def mutate_state(
        self, mutator: Callable[[dict[str, Any], int], tuple[dict[str, Any], Any]]
    ) -> tuple[dict[str, Any], Any]:
        """Atomically read, migrate, mutate, validate, recompute, and persist app_state under RLock."""
        rates = get_cached_rates_map(self)
        with self._lock, self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT version, data_json, updated_at FROM app_state WHERE id = 1"
            ).fetchone()
            current_version = row["version"]
            current_raw = row["data_json"]
            current_state = migrate_state(json.loads(current_raw), rates)
            updated_state, extra = mutator(copy.deepcopy(current_state), current_version)
            validated = validate_state(updated_state, rates)
            new_raw = json.dumps(validated, ensure_ascii=False)
            # Do not bump version or rewrite SQLite when nothing actually changed.
            if new_raw == current_raw or validated == current_state:
                conn.rollback()
                return {
                    "version": current_version,
                    "updated_at": row["updated_at"],
                    "state": current_state,
                    "prev_state": current_state,
                    "prev_version": current_version,
                }, extra
            now = utc_now_iso()
            new_version = current_version + 1
            conn.execute(
                "UPDATE app_state SET version = ?, data_json = ?, updated_at = ? WHERE id = 1",
                (new_version, new_raw, now),
            )
            conn.commit()
            return {
                "version": new_version,
                "updated_at": now,
                "state": validated,
                "prev_state": current_state,
                "prev_version": current_version,
            }, extra

    def create_capture(
        self,
        capture_id: str,
        source: str,
        raw_text: str,
        summary: str,
        plan: dict[str, Any],
    ) -> dict[str, Any]:
        now = utc_now_iso()
        with self._lock, self.connect() as conn:
            conn.execute(
                """
                INSERT INTO capture_history (id, source, raw_text, summary, plan_json, status, created_at)
                VALUES (?, ?, ?, ?, ?, 'pending', ?)
                """,
                (capture_id, source, raw_text[:2000], summary[:500], json.dumps(plan, ensure_ascii=False), now),
            )
        return {
            "id": capture_id,
            "source": source,
            "raw_text": raw_text[:2000],
            "summary": summary[:500],
            "plan": plan,
            "status": "pending",
            "created_at": now,
        }

    def get_capture(self, capture_id: str) -> dict[str, Any] | None:
        with self._lock, self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM capture_history WHERE id = ?", (capture_id,)
            ).fetchone()
            if not row:
                return None
            return self._row_to_capture(row)

    def get_last_applied_capture(self) -> dict[str, Any] | None:
        with self._lock, self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM capture_history WHERE status = 'applied' "
                "ORDER BY resolved_at DESC, created_at DESC LIMIT 1"
            ).fetchone()
            return self._row_to_capture(row) if row else None

    def list_captures(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock, self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM capture_history ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
            return [self._row_to_capture(r, include_snapshot=False) for r in rows]

    def mark_capture_applied(
        self,
        capture_id: str,
        prev_state: dict[str, Any],
        applied_version: int,
        created_ids: dict[str, Any],
    ) -> None:
        now = utc_now_iso()
        with self._lock, self.connect() as conn:
            conn.execute(
                """
                UPDATE capture_history
                SET status = 'applied',
                    prev_state_json = ?,
                    applied_version = ?,
                    created_ids_json = ?,
                    resolved_at = ?
                WHERE id = ? AND status IN ('pending', 'applying')
                """,
                (
                    json.dumps(prev_state, ensure_ascii=False),
                    applied_version,
                    json.dumps(created_ids, ensure_ascii=False),
                    now,
                    capture_id,
                ),
            )

    def mark_capture_status(self, capture_id: str, new_status: str, expected_status: str | None = None) -> bool:
        now = utc_now_iso()
        with self._lock, self.connect() as conn:
            if expected_status:
                cur = conn.execute(
                    "UPDATE capture_history SET status = ?, resolved_at = ? WHERE id = ? AND status = ?",
                    (new_status, now, capture_id, expected_status),
                )
            else:
                cur = conn.execute(
                    "UPDATE capture_history SET status = ?, resolved_at = ? WHERE id = ?",
                    (new_status, now, capture_id),
                )
            return cur.rowcount > 0

    def _row_to_capture(self, row: sqlite3.Row, *, include_snapshot: bool = True) -> dict[str, Any]:
        item: dict[str, Any] = {
            "id": row["id"],
            "source": row["source"],
            "raw_text": row["raw_text"],
            "summary": row["summary"],
            "plan": json.loads(row["plan_json"]),
            "status": row["status"],
            "applied_version": row["applied_version"],
            "created_at": row["created_at"],
            "resolved_at": row["resolved_at"],
        }
        if include_snapshot:
            item["prev_state"] = json.loads(row["prev_state_json"]) if row["prev_state_json"] else None
            item["created_ids"] = json.loads(row["created_ids_json"]) if row["created_ids_json"] else {}
        return item

    # --- Sessions ---
    def create_session(
        self,
        token_hash: str,
        username: str,
        csrf_token: str,
        expires_at: str,
        ip: str,
        user_agent: str,
    ) -> None:
        now = utc_now_iso()
        with self._lock, self.connect() as conn:
            conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))
            conn.execute(
                """
                INSERT INTO sessions (token_hash, username, csrf_token, created_at, expires_at, last_seen_at, ip, user_agent)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (token_hash, username, csrf_token, now, expires_at, now, ip[:64], user_agent[:256]),
            )

    def get_session(self, token_hash: str) -> dict[str, Any] | None:
        now = utc_now_iso()
        with self._lock, self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM sessions WHERE token_hash = ?", (token_hash,)
            ).fetchone()
            if not row:
                return None
            if row["expires_at"] <= now:
                conn.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))
                return None
            conn.execute(
                "UPDATE sessions SET last_seen_at = ? WHERE token_hash = ?",
                (now, token_hash),
            )
            return dict(row)

    def delete_session(self, token_hash: str) -> None:
        with self._lock, self.connect() as conn:
            conn.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))

    # --- Login rate limiting ---
    def record_login_attempt(self, ip: str, success: bool) -> None:
        now = time.time()
        cutoff = now - 86400
        with self._lock, self.connect() as conn:
            conn.execute("DELETE FROM login_attempts WHERE attempted_at < ?", (cutoff,))
            conn.execute(
                "INSERT INTO login_attempts (ip, attempted_at, success) VALUES (?, ?, ?)",
                (ip[:64], now, 1 if success else 0),
            )

    def count_recent_failures(self, ip: str, window_seconds: int = 900) -> tuple[int, int]:
        since = time.time() - window_seconds
        with self._lock, self.connect() as conn:
            ip_fails = conn.execute(
                "SELECT COUNT(*) FROM login_attempts WHERE ip = ? AND success = 0 AND attempted_at >= ?",
                (ip[:64], since),
            ).fetchone()[0]
            global_fails = conn.execute(
                "SELECT COUNT(*) FROM login_attempts WHERE success = 0 AND attempted_at >= ?",
                (since,),
            ).fetchone()[0]
            return int(ip_fails), int(global_fails)

    # --- Audit log ---
    def log_audit(self, actor: str, action: str, detail: str = "") -> None:
        with self._lock, self.connect() as conn:
            conn.execute(
                "INSERT INTO audit_log (ts, actor, action, detail) VALUES (?, ?, ?, ?)",
                (utc_now_iso(), actor[:64], action[:64], detail[:400]),
            )

    # --- Online SQLite backup ---
    def create_backup(self, backup_dir: Path, keep: int = 14) -> Path:
        backup_dir = Path(backup_dir)
        backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        dest_path = backup_dir / f"planner-{stamp}.db"
        with self._lock, self.connect() as src:
            dest = sqlite3.connect(str(dest_path))
            try:
                src.backup(dest)
            finally:
                dest.close()
        try:
            dest_path.chmod(0o600)
        except OSError:
            pass
        backups = sorted(backup_dir.glob("planner-*.db"))
        while len(backups) > keep:
            old = backups.pop(0)
            old.unlink(missing_ok=True)
        return dest_path


class ConflictError(Exception):
    def __init__(self, version: int, updated_at: str, state: dict[str, Any]) -> None:
        super().__init__(f"Version conflict; latest version is {version}.")
        self.version = version
        self.updated_at = updated_at
        self.state = state
