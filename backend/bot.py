from __future__ import annotations

import logging
import secrets
from datetime import date, datetime
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from backend.ai_capture import CaptureError, apply_capture_actions, parse_capture, undo_capture_on_state
from backend.config import Settings
from backend.db import LIABILITY_TYPES, Database, finance_totals, migrate_state
from backend.fx import COIN_DECIMALS_8, get_cached_rates_map

logger = logging.getLogger("planner.bot")


def _fmt_amt(val: float, ccy: str) -> str:
    code = str(ccy or "AED").upper()
    if code in COIN_DECIMALS_8:
        return f"{val:,.6f}".rstrip("0").rstrip(".") or "0"
    return f"{val:,.0f}" if abs(val - round(val)) < 0.005 else f"{val:,.2f}"


def _goal_pace_line(label: str, current: float, target: float, currency: str, target_date_str: str, today: date) -> str:
    pct = (current / target * 100) if target > 0 else 0.0
    remaining = max(0.0, target - current)
    try:
        td = date.fromisoformat(target_date_str)
        months_left = max(1.0, (td - today).days / 30.44)
    except ValueError:
        months_left = 1.0
    pace = remaining / months_left
    return f"• {label}: {current:,.0f} / {target:,.0f} {currency} ({pct:.0f}%) — need {pace:,.0f}/mo"


def format_pending_payments(state: dict[str, Any], today: date) -> list[str]:
    """Return overdue and upcoming (<=14d) pending account payment lines for the owner-locked Telegram brief."""
    items: list[tuple[date, str]] = []
    default_ccy = state.get("currency", "AED")
    for acc in state.get("accounts", []):
        if not isinstance(acc, dict):
            continue
        acc_name = str(acc.get("name", "Account"))
        ccy = str(acc.get("currency") or default_ccy)
        for pp in acc.get("pending_payments", []):
            if not isinstance(pp, dict) or pp.get("status", "pending") != "pending":
                continue
            d_str = str(pp.get("due_date", ""))
            try:
                due_d = date.fromisoformat(d_str)
            except ValueError:
                continue
            delta = (due_d - today).days
            if delta <= 14:
                tag = "OVERDUE" if delta < 0 else ("today" if delta == 0 else f"in {delta}d")
                amt = float(pp.get("amount") or 0)
                amt_txt = f" · {_fmt_amt(amt, ccy)} {ccy}" if amt > 0 else ""
                items.append((due_d, f"• {acc_name} — {pp.get('label', 'Payment')} ({d_str}, {tag}){amt_txt}"))
    items.sort(key=lambda x: x[0])
    return [line for _, line in items[:10]]


def format_bills_summary(state: dict[str, Any], today: date) -> list[str]:
    """Return overdue and upcoming bills/renewals within each item's remind_days_before window."""
    items: list[tuple[date, str]] = []
    default_ccy = state.get("currency", "AED")
    for rec in state.get("recurring", []):
        if not isinstance(rec, dict) or not rec.get("active", True):
            continue
        if rec.get("status") == "paid" or rec.get("type", "expense") == "income":
            continue
        d_str = str(rec.get("due_date") or rec.get("next_due_date") or "")
        try:
            due_d = date.fromisoformat(d_str)
        except ValueError:
            continue
        freq = str(rec.get("frequency") or "monthly")
        default_remind = 60 if freq == "yearly" else 7
        remind = int(rec.get("remind_days_before") if rec.get("remind_days_before") is not None else default_remind)
        delta = (due_d - today).days
        if delta <= max(0, remind):
            tag = "OVERDUE" if delta < 0 else ("today" if delta == 0 else f"in {delta}d")
            scope = "[Biz]" if rec.get("scope") == "business" else "[Personal]"
            ccy = str(rec.get("currency") or default_ccy).upper()
            amt = float(rec.get("amount") or 0)
            amt_txt = f" · {_fmt_amt(amt, ccy)} {ccy}" if amt > 0 else ""
            items.append((due_d, f"• {scope} {rec.get('title', 'Bill')} ({d_str}, {tag}){amt_txt}"))
    items.sort(key=lambda x: x[0])
    return [line for _, line in items[:15]]


def format_today_summary(state: dict[str, Any], now_local: datetime) -> str:
    today = now_local.strftime("%Y-%m-%d")
    tasks = [t for t in state.get("tasks", []) if t.get("date") == today]
    open_tasks = sorted([t for t in tasks if not t.get("done")], key=lambda t: (t.get("priority", 2), t.get("time") or "99:99"))
    done_count = len(tasks) - len(open_tasks)
    habits_total = len(state.get("habits", []))
    habits_done = len(state.get("habit_logs", {}).get(today, []))

    lines = [f"planner · {now_local.strftime('%a %d %b %Y')}"]
    focus = (state.get("focus_note") or "").strip()
    if focus:
        lines.append(f"Focus: {focus}")
    lines.append(f"Tasks: {done_count} done, {len(open_tasks)} open · Habits: {habits_done}/{habits_total}")
    if open_tasks:
        lines.append("")
        for i, t in enumerate(open_tasks[:10], start=1):
            when = f"{t['time']} " if t.get("time") else ""
            lines.append(f"{i}. {when}{t.get('title', '')}")
    due_lines = format_pending_payments(state, now_local.date())
    if due_lines:
        lines.append("\nUpcoming / Overdue Payments:")
        lines.extend(due_lines)
    bill_lines = format_bills_summary(state, now_local.date())
    if bill_lines:
        lines.append("\nBills & Renewals (Overdue / Upcoming):")
        lines.extend(bill_lines)
    return "\n".join(lines)


def format_goals_summary(
    state: dict[str, Any],
    now_local: datetime,
    usd_per_unit: dict[str, float] | None = None,
) -> str:
    s = migrate_state(state, usd_per_unit)
    today = now_local.date()
    ccy = s.get("currency", "AED")
    totals = finance_totals(s, usd_per_unit)
    lines = [
        "2027 Pace & Net Worth",
        f"Net Worth: {_fmt_amt(totals['net_worth'], ccy)} {ccy} · Cash: {_fmt_amt(totals['liquid_cash'], ccy)} {ccy}",
    ]
    if totals.get("crypto_total", 0) > 0:
        lines.append(f"Crypto: {_fmt_amt(totals['crypto_total'], ccy)} {ccy}")
    lines.append(f"Total Remaining Debt: {_fmt_amt(totals['total_debt'], ccy)} {ccy}")
    lines.append(f"Total Goal Savings: {_fmt_amt(totals['total_goal_savings'], ccy)} {ccy}")
    liab_accs = [a for a in s.get("accounts", []) if a.get("type") in LIABILITY_TYPES]
    liab_ids = {a.get("id") for a in liab_accs}
    standalone_debts = [
        d for d in s.get("debts", []) if not d.get("linked_account_id") or d.get("linked_account_id") not in liab_ids
    ]
    if liab_accs or standalone_debts:
        lines.append("\nDebts:")
        for a in liab_accs:
            rem = max(0.0, float(a.get("balance", 0)))
            ac = a.get("currency", ccy)
            tot = max(rem, float(a.get("original_amount") or a.get("credit_limit") or rem))
            paid = max(0.0, tot - rem)
            lines.append(_goal_pace_line(a.get("name", "Debt"), paid, tot, ac, a.get("target_date") or "2027-06-30", today))
        for d in standalone_debts:
            dc = d.get("currency", ccy)
            total = max(0.0, float(d.get("total_amount", 0)))
            rem = max(0.0, float(d.get("remaining_amount", 0)))
            paid = max(0.0, total - rem)
            lines.append(_goal_pace_line(d.get("title", "Debt"), paid, total, dc, d.get("target_date", "2027-12-31"), today))
    goals = s.get("goals", [])
    if goals:
        lines.append("\nGoals:")
        for g in goals:
            lines.append(
                _goal_pace_line(
                    g.get("title", "Goal"),
                    float(g.get("current_amount", 0)),
                    float(g.get("target_amount", 0)),
                    g.get("currency", ccy),
                    g.get("target_date", "2027-12-31"),
                    today,
                )
            )
    return "\n".join(lines)


class PlannerRuntime:
    """Manages APScheduler jobs (always backup) and optional private Telegram bot."""

    def __init__(self, settings: Settings, db: Database) -> None:
        self.settings = settings
        self.db = db
        self.scheduler = AsyncIOScheduler(timezone=settings.timezone)
        self.tg_app = None

    def _is_authorized(self, update: Any) -> bool:
        user = getattr(update, "effective_user", None)
        chat = getattr(update, "effective_chat", None)
        if not user or not chat:
            return False
        return (
            chat.type == "private"
            and user.id == self.settings.telegram_allowed_user_id
        )

    async def _send_owner_message(self, text: str) -> None:
        if not self.tg_app or not self.settings.telegram_allowed_user_id:
            return
        try:
            await self.tg_app.bot.send_message(
                chat_id=self.settings.telegram_allowed_user_id,
                text=text[:4000],
            )
        except Exception as exc:
            logger.warning("Telegram send failed: %s", type(exc).__name__)

    async def _job_backup(self) -> None:
        try:
            dest = self.db.create_backup(self.settings.backup_dir, self.settings.backup_keep)
            self.db.log_audit("scheduler", "backup", dest.name)
        except Exception as exc:
            logger.error("Scheduled backup failed: %s", exc)

    async def _job_morning_brief(self) -> None:
        now_local = datetime.now(self.settings.timezone)
        state = self.db.get_state()["state"]
        await self._send_owner_message("Morning brief\n" + format_today_summary(state, now_local))

    async def _job_evening_checkin(self) -> None:
        now_local = datetime.now(self.settings.timezone)
        state = self.db.get_state()["state"]
        msg = "Evening check-in\n" + format_today_summary(state, now_local)
        msg += "\n\nReply with what you finished or spent to log via Magic Capture."
        await self._send_owner_message(msg)

    async def _job_check_reminders(self) -> None:
        if not self.tg_app:
            return
        now_local = datetime.now(self.settings.timezone)
        now_stamp = now_local.strftime("%Y-%m-%dT%H:%M")
        now_hhmm = now_local.strftime("%H:%M")
        today = now_local.strftime("%Y-%m-%d")

        # Read-only fast path: skip write transaction completely when nothing is due.
        snapshot = self.db.get_state()["state"]
        has_due = any(
            r.get("enabled", True)
            and (
                (r.get("repeat", "once") == "once" and not r.get("sent", False) and r.get("fire_at") and str(r["fire_at"]) <= now_stamp)
                or (r.get("repeat", "once") == "daily" and str(r.get("fire_at", "")) == now_hhmm and r.get("last_sent_date") != today)
            )
            for r in snapshot.get("reminders", [])
        )
        if not has_due:
            return

        def pick_due(state: dict[str, Any], _ver: int) -> tuple[dict[str, Any], list[str]]:
            due: list[str] = []
            for r in state.get("reminders", []):
                if not r.get("enabled", True):
                    continue
                repeat = r.get("repeat", "once")
                fire_at = str(r.get("fire_at", ""))
                if repeat == "once" and not r.get("sent", False) and fire_at and fire_at <= now_stamp:
                    r["sent"] = True
                    due.append(str(r.get("text", "Reminder")))
                elif repeat == "daily" and fire_at == now_hhmm and r.get("last_sent_date") != today:
                    r["last_sent_date"] = today
                    due.append(str(r.get("text", "Reminder")))
            return state, due

        _, due_texts = self.db.mutate_state(pick_due)
        for text in due_texts:
            await self._send_owner_message(f"⏰ Reminder: {text}")

    async def start(self) -> None:
        # Always run daily SQLite online backups even when Telegram is disabled.
        self.scheduler.add_job(
            self._job_backup,
            CronTrigger(hour=3, minute=30, timezone=self.settings.timezone),
            id="daily_backup",
            replace_existing=True,
        )

        if self.settings.telegram_enabled:
            await self._start_telegram()
            self.scheduler.add_job(
                self._job_morning_brief,
                CronTrigger(hour=self.settings.daily_morning_hour, minute=0, timezone=self.settings.timezone),
                id="morning_brief",
                replace_existing=True,
            )
            self.scheduler.add_job(
                self._job_evening_checkin,
                CronTrigger(hour=self.settings.daily_evening_hour, minute=0, timezone=self.settings.timezone),
                id="evening_checkin",
                replace_existing=True,
            )
            self.scheduler.add_job(
                self._job_check_reminders,
                IntervalTrigger(seconds=60),
                id="custom_reminders",
                replace_existing=True,
            )
        else:
            logger.info("Telegram bot disabled (TELEGRAM_BOT_TOKEN or TELEGRAM_ALLOWED_USER_ID unset).")

        self.scheduler.start()

    async def stop(self) -> None:
        if self.scheduler.running:
            self.scheduler.shutdown(wait=False)
        if self.tg_app is not None:
            try:
                if self.tg_app.updater and self.tg_app.updater.running:
                    await self.tg_app.updater.stop()
                await self.tg_app.stop()
                await self.tg_app.shutdown()
            except Exception as exc:
                logger.warning("Telegram shutdown error: %s", exc)
            self.tg_app = None

    async def _start_telegram(self) -> None:
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
        from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

        app = Application.builder().token(self.settings.telegram_bot_token).build()

        def deny_log(update: Update) -> None:
            uid = update.effective_user.id if update.effective_user else "none"
            cid = update.effective_chat.id if update.effective_chat else "none"
            self.db.log_audit("telegram", "unauthorized", f"user={uid} chat={cid}")

        async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            if not self._is_authorized(update):
                deny_log(update)
                return
            await update.message.reply_text(
                "planner bot ready.\n"
                "/today — today's tasks & habits\n"
                "/pace — goals, debts & net worth pace\n"
                "/undo — undo last confirmed capture\n"
                "/backup — run SQLite backup now\n"
                "Or send any message to log with Gemini Magic Capture."
            )

        async def cmd_today(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            if not self._is_authorized(update):
                deny_log(update)
                return
            now_local = datetime.now(self.settings.timezone)
            await update.message.reply_text(format_today_summary(self.db.get_state()["state"], now_local))

        async def cmd_goals(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            if not self._is_authorized(update):
                deny_log(update)
                return
            now_local = datetime.now(self.settings.timezone)
            await update.message.reply_text(
                format_goals_summary(self.db.get_state()["state"], now_local, get_cached_rates_map(self.db))
            )

        async def cmd_backup(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            if not self._is_authorized(update):
                deny_log(update)
                return
            dest = self.db.create_backup(self.settings.backup_dir, self.settings.backup_keep)
            self.db.log_audit("telegram", "backup", dest.name)
            await update.message.reply_text(f"Backup created: {dest.name}")

        async def cmd_undo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            if not self._is_authorized(update):
                deny_log(update)
                return
            entry = self.db.get_last_applied_capture()
            if not entry:
                await update.message.reply_text("Nothing to undo.")
                return
            self._undo_entry(entry)
            await update.message.reply_text(f"Undone: {entry['summary']}")

        async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            if not self._is_authorized(update):
                deny_log(update)
                return
            text = (update.message.text or "").strip()
            if not text:
                return
            if not self.settings.ai_enabled:
                await update.message.reply_text("GEMINI_API_KEY is not configured yet.")
                return
            now_local = datetime.now(self.settings.timezone)
            state = self.db.get_state()["state"]
            try:
                plan = await parse_capture(self.settings, text, state, now_local)
            except CaptureError as exc:
                await update.message.reply_text(f"Could not parse: {exc}")
                return
            if not plan.actions:
                await update.message.reply_text(plan.summary or "No actionable items detected.")
                return
            cap_id = f"cap-{secrets.token_hex(6)}"
            plan_dict = plan.model_dump()
            self.db.create_capture(cap_id, "telegram", text, plan.summary, plan_dict)

            preview_lines = [f"Magic Capture ({int(plan.confidence * 100)}%): {plan.summary}"]
            for act in plan.actions:
                ac_code = act.currency or state.get("currency", "AED")
                amt = f" {_fmt_amt(act.amount, ac_code)} {ac_code}" if act.amount else ""
                meta_bits = [b for b in [act.category, act.account_name, f"→ {act.to_account_name}" if act.to_account_name else ""] if b]
                meta_txt = f" ({', '.join(meta_bits)})" if meta_bits else ""
                when = f" [{act.date or ''} {act.time or ''}]".rstrip()
                reason = f" — {act.reason}" if act.reason and act.reason != act.title else ""
                preview_lines.append(f"• {act.type}: {act.title}{amt}{meta_txt}{reason}{when if when != ' [' else ''}")
            if plan.warnings:
                preview_lines.append("Note: " + "; ".join(plan.warnings))

            kb = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("Confirm", callback_data=f"cap:ok:{cap_id}"),
                        InlineKeyboardButton("Cancel", callback_data=f"cap:no:{cap_id}"),
                    ]
                ]
            )
            await update.message.reply_text("\n".join(preview_lines)[:4000], reply_markup=kb)

        async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            if not self._is_authorized(update):
                deny_log(update)
                if update.callback_query:
                    await update.callback_query.answer()
                return
            q = update.callback_query
            await q.answer()
            parts = (q.data or "").split(":", 2)
            if len(parts) != 3 or parts[0] != "cap":
                return
            op, cap_id = parts[1], parts[2]
            entry = self.db.get_capture(cap_id)
            if not entry:
                await q.edit_message_text("Capture expired or not found.")
                return

            if op == "no":
                self.db.mark_capture_status(cap_id, "cancelled", expected_status="pending")
                await q.edit_message_text(f"Cancelled: {entry['summary']}")
                return

            if op == "ok":
                if not self.db.mark_capture_status(cap_id, "applying", expected_status="pending"):
                    await q.edit_message_text(f"Already processed: {entry['summary']}")
                    return
                now_local = datetime.now(self.settings.timezone)
                actions = entry["plan"].get("actions", [])
                try:
                    rates = get_cached_rates_map(self.db)
                    res, meta = self.db.mutate_state(lambda s, _v: apply_capture_actions(s, actions, now_local, rates))
                except Exception:
                    self.db.mark_capture_status(cap_id, "pending", expected_status="applying")
                    raise
                self.db.mark_capture_applied(cap_id, res["prev_state"], res["version"], meta)
                self.db.log_audit("telegram", "capture_confirm", cap_id)
                kb = InlineKeyboardMarkup([[InlineKeyboardButton("Undo", callback_data=f"cap:undo:{cap_id}")]])
                await q.edit_message_text(f"Saved:\n{meta['summary']}"[:4000], reply_markup=kb)
                return

            if op == "undo":
                if not self.db.mark_capture_status(cap_id, "undoing", expected_status="applied"):
                    await q.edit_message_text(f"Already processed: {entry['summary']}")
                    return
                self._undo_entry(entry)
                await q.edit_message_text(f"Undone: {entry['summary']}")

        app.add_handler(CommandHandler(["start", "help"], cmd_help))
        app.add_handler(CommandHandler("today", cmd_today))
        app.add_handler(CommandHandler(["goals", "pace"], cmd_goals))
        app.add_handler(CommandHandler("undo", cmd_undo))
        app.add_handler(CommandHandler("backup", cmd_backup))
        app.add_handler(CallbackQueryHandler(on_callback))
        app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))

        await app.initialize()
        await app.start()
        await app.updater.start_polling(drop_pending_updates=True)
        self.tg_app = app
        logger.info("Telegram bot polling started (locked to user ID %s).", self.settings.telegram_allowed_user_id)

    def _undo_entry(self, entry: dict[str, Any]) -> dict[str, Any]:
        rates = get_cached_rates_map(self.db)
        res, _ = self.db.mutate_state(
            lambda s, ver: (undo_capture_on_state(s, ver, entry, rates), None)
        )
        self.db.mark_capture_status(entry["id"], "undone")
        self.db.log_audit("owner", "capture_undo", entry["id"])
        return res
