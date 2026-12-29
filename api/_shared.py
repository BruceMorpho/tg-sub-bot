import asyncio
import csv
import html
import io
import logging
import os
import re
import secrets
import json
import time
from datetime import datetime, timezone
from urllib.parse import quote
from zoneinfo import ZoneInfo

import psycopg
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update, User, BotCommand, BotCommandScopeChat, BotCommandScopeDefault
from telegram.error import BadRequest, Forbidden, TelegramError
try:
    from _member_messaging import MemberMessaging, initialize as initialize_member_messaging
except ImportError:
    from api._member_messaging import MemberMessaging, initialize as initialize_member_messaging

from telegram.ext import (
    Application,
    CallbackQueryHandler,
    ChatMemberHandler,
    CommandHandler,
    ContextTypes,
    ExtBot,
)

# httpx logs full request URLs, which contain the bot token. Keep it out of logs.
logging.getLogger("httpx").setLevel(logging.WARNING)

BOT_TOKEN = os.environ["BOT_TOKEN"]
CHANNEL_ID = int(os.environ["CHANNEL_ID"])  # e.g. -1001234567890
DATABASE_URL = os.environ["DATABASE_URL"]
ADMIN_IDS = {int(x) for x in os.environ.get("ADMIN_IDS", "").split(",") if x.strip()}
TZ = ZoneInfo(os.environ.get("TZ_NAME", "Asia/Kolkata"))

# Renewal message template. Placeholders: {name} {when} {date}
RENEW_TEXT = os.environ.get(
    "RENEW_TEXT",
    "Hi {name}, unga channel subscription {when} expire aagudhu ({date}). "
    "Continue panna renew pannunga, payment panni reply pannunga.",
)

# Receipt message template. Placeholders: {name} {plan} {date}
RECEIPT_TEXT = os.environ.get(
    "RECEIPT_TEXT",
    "Hi {name}, unga subscription activate aayiduchu. Plan: {plan}. Expiry: {date}. Thank you!",
)

PAGE_SIZE = 8
BACKUP_DAYS = 14


# ---------------------------------------------------------------- database
_ready = False


def db():
    global _ready
    c = psycopg.connect(DATABASE_URL, autocommit=True)
    if not _ready:
        try:
            with c.transaction():
                # Concurrent cold starts must not race on schema initialization.
                c.execute("SELECT pg_advisory_xact_lock(84932711021)")
                c.execute("""CREATE TABLE IF NOT EXISTS subscriptions (
                    user_id BIGINT PRIMARY KEY, name TEXT, expires_at TIMESTAMPTZ)""")
                c.execute(
                    "ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS name TEXT"
                )
                c.execute(
                    "ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS plan_label TEXT"
                )
                c.execute(
                    """CREATE TABLE IF NOT EXISTS tgsub1_pending_subscriptions (
                    user_id BIGINT PRIMARY KEY, name TEXT NOT NULL,
                    joined_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    action_id TEXT NOT NULL, notified BOOLEAN NOT NULL DEFAULT false)"""
                )
                c.execute("""CREATE TABLE IF NOT EXISTS tgsub1_subscription_actions (
                    action_id TEXT PRIMARY KEY, user_id BIGINT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now())""")
                for col, typ in (("receipt_plan","TEXT"), ("receipt_start","TIMESTAMPTZ"),
                                 ("receipt_expiry","TIMESTAMPTZ"), ("receipt_sent_at","TIMESTAMPTZ")):
                    c.execute(f"ALTER TABLE tgsub1_subscription_actions ADD COLUMN IF NOT EXISTS {col} {typ}")
                c.execute(
                    """CREATE TABLE IF NOT EXISTS tgsub1_removal_requests (
                    action_id TEXT PRIMARY KEY, user_id BIGINT NOT NULL,
                    subscription_exists BOOLEAN NOT NULL, expected_expiry TIMESTAMPTZ,
                    pending_action TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT now())"""
                )
                c.execute("""CREATE TABLE IF NOT EXISTS tgsub1_subscription_backups (
                    backup_date DATE PRIMARY KEY, created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    payload JSONB NOT NULL)""")
                c.execute("""CREATE TABLE IF NOT EXISTS tgsub1_recent_expired (
                    user_id BIGINT NOT NULL, name TEXT, expires_at TIMESTAMPTZ NOT NULL,
                    PRIMARY KEY (user_id,expires_at))""")
                initialize_member_messaging(c)
            _ready = True
        except Exception:
            c.close()
            raise
    return c


def new_action():
    return secrets.token_hex(8)


def lock_user(c, user_id):
    c.execute("SELECT pg_advisory_xact_lock(%s)", (user_id,))


def parse_plan(plan):
    plan = plan.strip().upper()
    if plan in ("L", "LIFE", "LIFETIME"):
        return "L", 0, "Lifetime"
    if plan.startswith("M") and plan[1:].isdigit():
        kind, amount = "M", int(plan[1:])
    elif plan.endswith("M") and plan[:-1].isdigit():
        kind, amount = "M", int(plan[:-1])
    elif plan.isdigit():
        kind, amount = "D", int(plan)
    else:
        raise ValueError("Invalid plan")
    if not 1 <= amount <= (120 if kind == "M" else 3650):
        raise ValueError("Plan duration out of range")
    return (
        kind,
        amount,
        f"{amount} {'month' if kind == 'M' else 'day'}{'s' if amount != 1 else ''}",
    )


def apply_plan(user_id, name, plan, action_id):
    """Atomic exactly-once plan application for a shared button intent or update."""
    kind, amount, label = parse_plan(plan)
    with db() as c, c.transaction():
        lock_user(c, user_id)
        if action_id.startswith("j"):
            intent = c.execute(
                "SELECT action_id FROM tgsub1_pending_subscriptions WHERE user_id=%s",
                (user_id,),
            ).fetchone()
            seen = c.execute(
                "SELECT 1 FROM tgsub1_subscription_actions WHERE action_id=%s", (action_id,)
            ).fetchone()
            if not seen and (not intent or intent[0] != action_id):
                return False, None, "This join approval is no longer current"
        claimed = c.execute(
            """INSERT INTO tgsub1_subscription_actions(action_id, user_id)
            VALUES (%s, %s) ON CONFLICT DO NOTHING RETURNING created_at""",
            (action_id, user_id),
        ).fetchone()
        current = c.execute(
            "SELECT name, expires_at FROM subscriptions WHERE user_id=%s", (user_id,)
        ).fetchone()
        if not claimed:
            return False, current[1] if current else None, "Already handled"
        if current and current[1] is None and kind != "L":
            c.execute("UPDATE tgsub1_subscription_actions SET receipt_plan=%s,receipt_start=%s WHERE action_id=%s",
                      ("Lifetime (unchanged)", claimed[0], action_id))
            # A timed renewal must never demote a lifetime member by accident.
            c.execute("DELETE FROM tgsub1_pending_subscriptions WHERE user_id=%s", (user_id,))
            return True, None, "Lifetime (unchanged)"
        if kind == "L":
            exp = c.execute(
                """INSERT INTO subscriptions(user_id,name,expires_at,plan_label)
                VALUES (%s,%s,NULL,%s) ON CONFLICT(user_id) DO UPDATE SET
                name=EXCLUDED.name,expires_at=NULL,plan_label=EXCLUDED.plan_label
                RETURNING expires_at""",
                (user_id, name, label),
            ).fetchone()[0]
        else:
            interval = "months" if kind == "M" else "days"
            # interval is selected exclusively from the fixed two values above.
            exp = c.execute(
                f"""INSERT INTO subscriptions(user_id,name,expires_at,plan_label)
                VALUES (%s,%s,now()+make_interval({interval} => %s),%s)
                ON CONFLICT(user_id) DO UPDATE SET name=EXCLUDED.name,
                expires_at=GREATEST(subscriptions.expires_at,now())+make_interval({interval} => %s),
                plan_label=EXCLUDED.plan_label RETURNING expires_at""",
                (user_id, name, amount, label, amount),
            ).fetchone()[0]
        start = (max(current[1], claimed[0])
                 if kind != "L" and current and current[1] is not None else claimed[0])
        c.execute("""UPDATE tgsub1_subscription_actions SET receipt_plan=%s,receipt_start=%s,receipt_expiry=%s
                     WHERE action_id=%s""", (label,start,exp,action_id))
        c.execute("DELETE FROM tgsub1_pending_subscriptions WHERE user_id=%s", (user_id,))
        return True, exp, label


def set_days(user_id: int, name: str, days: int):
    return apply_plan(user_id, name, str(days), new_action())[1]


def set_months(user_id: int, name: str, months: int):
    return apply_plan(user_id, name, f"M{months}", new_action())[1]


def set_lifetime(user_id: int, name: str):
    return apply_plan(user_id, name, "L", new_action())[1]


def record_pending(user_id, name):
    with db() as c, c.transaction():
        lock_user(c, user_id)
        active = c.execute(
            """SELECT 1 FROM subscriptions WHERE user_id=%s
            AND (expires_at IS NULL OR expires_at>=now())""",
            (user_id,),
        ).fetchone()
        if active:
            return (
                new_action(),
                True,
                False,
            )  # active member: optional renewal, not pending
        row = c.execute(
            """INSERT INTO tgsub1_pending_subscriptions(user_id,name,action_id)
            VALUES (%s,%s,%s) ON CONFLICT(user_id) DO UPDATE SET name=EXCLUDED.name
            RETURNING action_id,notified""",
            (user_id, name, "j" + new_action()),
        ).fetchone()
        return row[0], row[1], True


def pending_notified(user_id, action_id):
    with db() as c:
        c.execute(
            "UPDATE tgsub1_pending_subscriptions SET notified=true WHERE user_id=%s AND action_id=%s",
            (user_id, action_id),
        )


def clear_pending(user_id):
    with db() as c, c.transaction():
        lock_user(c, user_id)
        c.execute("DELETE FROM tgsub1_pending_subscriptions WHERE user_id=%s", (user_id,))


def pending_page(page):
    with db() as c:
        total = c.execute("SELECT count(*) FROM tgsub1_pending_subscriptions").fetchone()[0]
        page = min(max(page, 0), max(0, (total - 1) // PAGE_SIZE))
        rows = c.execute(
            """SELECT user_id,name,joined_at,action_id FROM tgsub1_pending_subscriptions
            ORDER BY joined_at,user_id LIMIT %s OFFSET %s""",
            (PAGE_SIZE, page * PAGE_SIZE),
        ).fetchall()
        return rows, total, page


def pending_count():
    with db() as c:
        return c.execute("SELECT count(*) FROM tgsub1_pending_subscriptions").fetchone()[0]


def subscriber_detail(user_id):
    with db() as c:
        return c.execute(
            "SELECT name,expires_at,plan_label FROM subscriptions WHERE user_id=%s",
            (user_id,),
        ).fetchone()


def pending_detail(user_id):
    with db() as c:
        return c.execute(
            "SELECT name,joined_at,action_id FROM tgsub1_pending_subscriptions WHERE user_id=%s",
            (user_id,),
        ).fetchone()


def member_records(user_id):
    """Fetch subscription and pending records in one database round trip."""
    with db() as c:
        record = c.execute(
            """SELECT s.user_id,s.name,s.expires_at,s.plan_label,
                      p.user_id,p.name,p.joined_at,p.action_id
               FROM (VALUES (%s::bigint)) v(uid)
               LEFT JOIN subscriptions s ON s.user_id=v.uid
               LEFT JOIN tgsub1_pending_subscriptions p ON p.user_id=v.uid""",
            (user_id,),
        ).fetchone()
        return (record[1:4] if record[0] is not None else None,
                record[5:8] if record[4] is not None else None)


async def remove_now(bot, user_id, action_id):
    """Direct administrator action; duplicate deliveries cannot remove twice."""
    with db() as c, c.transaction():
        lock_user(c, user_id)
        if c.execute(
            "SELECT 1 FROM tgsub1_subscription_actions WHERE action_id=%s", (action_id,)
        ).fetchone():
            return False
        exists = c.execute(
            """SELECT EXISTS(SELECT 1 FROM subscriptions WHERE user_id=%s)
                   OR EXISTS(SELECT 1 FROM tgsub1_pending_subscriptions WHERE user_id=%s)""",
            (user_id, user_id),
        ).fetchone()[0]
        if not exists:
            return False
        await remove_from_channel(bot, user_id)
        c.execute("DELETE FROM subscriptions WHERE user_id=%s", (user_id,))
        c.execute("DELETE FROM tgsub1_pending_subscriptions WHERE user_id=%s", (user_id,))
        c.execute("DELETE FROM tgsub1_removal_requests WHERE user_id=%s", (user_id,))
        c.execute(
            "INSERT INTO tgsub1_subscription_actions(action_id,user_id) VALUES (%s,%s)",
            (action_id, user_id),
        )
        return True


def request_removal(user_id):
    with db() as c, c.transaction():
        lock_user(c, user_id)
        row = c.execute(
            "SELECT expires_at FROM subscriptions WHERE user_id=%s", (user_id,)
        ).fetchone()
        pending = c.execute(
            "SELECT action_id FROM tgsub1_pending_subscriptions WHERE user_id=%s", (user_id,)
        ).fetchone()
        if not row and not pending:
            return None
        token = new_action()
        c.execute(
            """INSERT INTO tgsub1_removal_requests(action_id,user_id,subscription_exists,expected_expiry,pending_action)
            VALUES (%s,%s,%s,%s,%s)""",
            (
                token,
                user_id,
                bool(row),
                row[0] if row else None,
                pending[0] if pending else None,
            ),
        )
        return token


async def confirm_removal(bot, user_id, token):
    with db() as c, c.transaction():
        lock_user(c, user_id)
        intent = c.execute(
            """SELECT subscription_exists,expected_expiry,pending_action FROM tgsub1_removal_requests
            WHERE action_id=%s AND user_id=%s AND created_at>=now()-interval '15 minutes'""",
            (token, user_id),
        ).fetchone()
        if not intent:
            return False
        row = c.execute(
            "SELECT expires_at FROM subscriptions WHERE user_id=%s", (user_id,)
        ).fetchone()
        pending = c.execute(
            "SELECT action_id FROM tgsub1_pending_subscriptions WHERE user_id=%s", (user_id,)
        ).fetchone()
        if (
            bool(row),
            row[0] if row else None,
            pending[0] if pending else None,
        ) != tuple(intent):
            return False
        await remove_from_channel(bot, user_id)
        c.execute("DELETE FROM subscriptions WHERE user_id=%s", (user_id,))
        c.execute("DELETE FROM tgsub1_pending_subscriptions WHERE user_id=%s", (user_id,))
        c.execute("DELETE FROM tgsub1_removal_requests WHERE user_id=%s", (user_id,))
        return True


async def remove_if_expired(bot, user_id):
    """Re-check under the same lock as renewals; never kick a renewed member."""
    with db() as c, c.transaction():
        lock_user(c, user_id)
        row = c.execute(
            "SELECT name,expires_at FROM subscriptions WHERE user_id=%s AND expires_at<now()",
            (user_id,),
        ).fetchone()
        if not row:
            return False
        # Record only removals confirmed by Telegram; the archive and active-row removal
        # commit together under the existing per-user lock.
        await remove_from_channel(bot, user_id)
        c.execute("""INSERT INTO tgsub1_recent_expired(user_id,name,expires_at)
                     SELECT %s,%s,%s::timestamptz
                     WHERE %s::timestamptz >= now()-interval '7 days'
                     ON CONFLICT DO NOTHING""", (user_id,row[0],row[1],row[1]))
        c.execute("DELETE FROM subscriptions WHERE user_id=%s", (user_id,))
        c.execute("DELETE FROM tgsub1_pending_subscriptions WHERE user_id=%s", (user_id,))
        return True


def backup_daily():
    """One daily internal recovery snapshot, before destructive expiry work."""
    day = datetime.now(TZ).date()
    with db() as c, c.transaction():
        c.execute(
            """INSERT INTO tgsub1_subscription_backups(backup_date,payload) VALUES (%s,
            jsonb_build_object('subscriptions',COALESCE((SELECT jsonb_agg(to_jsonb(s)) FROM subscriptions s),'[]'::jsonb),
            'pending',COALESCE((SELECT jsonb_agg(to_jsonb(p)) FROM tgsub1_pending_subscriptions p),'[]'::jsonb)))
            ON CONFLICT(backup_date) DO NOTHING""",
            (day,),
        )
        c.execute(
            "DELETE FROM tgsub1_subscription_backups WHERE backup_date < %s - %s",
            (day, BACKUP_DAYS - 1),
        )
        c.execute("DELETE FROM tgsub1_recent_expired WHERE expires_at < now()-interval '7 days'")
        # Old confirmation records are non-sensitive expiry metadata, not subscriber data.
        c.execute(
            "DELETE FROM tgsub1_removal_requests WHERE created_at < now()-interval '1 day'"
        )


def latest_backup():
    with db() as c:
        return c.execute(
            "SELECT backup_date,payload FROM tgsub1_subscription_backups ORDER BY backup_date DESC LIMIT 1"
        ).fetchone()


def get_row(user_id: int):
    with db() as c:
        return c.execute(
            "SELECT name, expires_at FROM subscriptions WHERE user_id=%s", (user_id,)
        ).fetchone()


def delete_user(user_id: int):
    with db() as c:
        c.execute("DELETE FROM subscriptions WHERE user_id=%s", (user_id,))


def expired_users():
    with db() as c:
        return c.execute("""SELECT user_id, name FROM subscriptions
               WHERE expires_at IS NOT NULL AND expires_at < now()""").fetchall()


def all_users():
    """Every subscriber, soonest expiry first, lifetime last."""
    with db() as c:
        return c.execute("""SELECT user_id, name, expires_at FROM subscriptions
               ORDER BY expires_at NULLS LAST, user_id""").fetchall()


def users_page(page: int):
    """One page of subscribers plus the total count."""
    with db() as c:
        total = c.execute("SELECT count(*) FROM subscriptions").fetchone()[0]
        page = min(max(page, 0), max(0, (total - 1) // PAGE_SIZE))
        rows = c.execute(
            """SELECT user_id, name, expires_at FROM subscriptions
               ORDER BY expires_at NULLS LAST, user_id
               LIMIT %s OFFSET %s""",
            (PAGE_SIZE, page * PAGE_SIZE),
        ).fetchall()
    return rows, total


def find_users(term: str):
    """Search by name/username (case-insensitive) or exact user id."""
    with db() as c:
        if term.isdigit():
            return c.execute(
                """SELECT user_id, name, expires_at FROM subscriptions
                   WHERE user_id = %s OR name ILIKE %s
                   ORDER BY expires_at NULLS LAST LIMIT 20""",
                (int(term), f"%{term}%"),
            ).fetchall()
        return c.execute(
            """SELECT user_id, name, expires_at FROM subscriptions
               WHERE name ILIKE %s
               ORDER BY expires_at NULLS LAST LIMIT 20""",
            (f"%{term}%",),
        ).fetchall()


def stats(include_pending=False):
    with db() as c:
        counts = c.execute("""SELECT
                 count(*),
                 count(*) FILTER (WHERE expires_at IS NULL),
                 count(*) FILTER (WHERE expires_at IS NOT NULL AND expires_at >= now()),
                 count(*) FILTER (WHERE expires_at >= now()
                                  AND expires_at < now() + interval '7 days'),
                 count(*) FILTER (WHERE expires_at < now()),
                 (SELECT count(*) FROM tgsub1_pending_subscriptions)
               FROM subscriptions""").fetchone()
        return counts if include_pending else counts[:5]


def expiring_soon(days: int = 3):
    """Read-only: subscriptions that expire within the next `days` days."""
    with db() as c:
        return c.execute(
            """SELECT user_id, name, expires_at FROM subscriptions
               WHERE expires_at IS NOT NULL
                 AND expires_at >= now()
                 AND expires_at < now() + make_interval(days => %s)
               ORDER BY expires_at""",
            (days,),
        ).fetchall()


def recent_expired_page(page: int):
    """Confirmed expiry removals within seven days, independent of active records."""
    with db() as c:
        total = c.execute("""SELECT count(*) FROM tgsub1_recent_expired
                             WHERE expires_at>=now()-interval '7 days'""").fetchone()[0]
        page = min(max(page, 0), max(0, (total - 1) // PAGE_SIZE))
        rows = c.execute("""SELECT user_id,name,expires_at FROM tgsub1_recent_expired
                            WHERE expires_at>=now()-interval '7 days'
                            ORDER BY expires_at DESC,user_id LIMIT %s OFFSET %s""",
                         (PAGE_SIZE,page*PAGE_SIZE)).fetchall()
        return rows,total,page


# ----------------------------------------------------------------- helpers
def fmt(exp) -> str:
    if exp is None:
        return "Lifetime"
    return exp.astimezone(TZ).strftime("%d %b %Y, %I:%M %p")


def display_name(user) -> str:
    name = user.full_name or str(user.id)
    return f"{name} (@{user.username})" if user.username else name


def username_of(name):
    m = re.search(r"\(@(\w+)\)\s*$", name or "")
    return m.group(1) if m else None


def plain_name(name):
    return re.sub(r"\s*\(@\w+\)\s*$", "", name or "").strip() or "there"


def renewal_text(name, exp, channel):
    expired = exp < datetime.now(timezone.utc)
    status = "has expired" if expired else "is due to expire"
    return (
        f"Hello {plain_name(name)},\n\n"
        f"Your subscription to {channel} {status}.\n"
        f"Expiry: {fmt(exp)} ({TZ.key})\n\n"
        "Please renew your subscription to continue accessing the channel. "
        "Contact the channel admin to renew. Thank you!"
    )


def receipt_text(name, exp) -> str:
    plan = "Lifetime" if exp is None else "Timed"
    date = (
        "Never (Lifetime)" if exp is None else exp.astimezone(TZ).strftime("%d %b %Y")
    )
    try:
        return RECEIPT_TEXT.format(name=plain_name(name), plan=plan, date=date)
    except Exception:
        return f"Hi {plain_name(name)}, your subscription is active. Expiry: {date}. Thank you!"


RECEIPT_CTA = "Start our official membership bot for subscription details, renewals, reminders and channel updates: "
RECEIPT_URL = re.compile(r"https://t\.me/[A-Za-z][A-Za-z0-9_]{4,31}\?start=member_updates")


def detailed_receipt(channel, plan, assigned, start, expiry, name, bot_username):
    # The activation timestamp remains recorded, but it is not displayed.
    tz = "IST" if TZ.key == "Asia/Kolkata" else TZ.key
    def date(value):
        return f"{fmt(value)} {tz}" if value is not None else "Not recorded"
    channel, name, plan = (" ".join(str(value or "Not recorded").split())
                           for value in (channel, name, plan))
    if expiry is None:
        plan = "Lifetime"
    return (f"Subscription Receipt🧾\n\nChannel: {channel}\nName: {name}\nPlan: {plan}\n"
            f"Start: {date(start)}\nExpiry: {date(expiry) if expiry is not None else 'Never (Lifetime)'}\n\n"
            f"{RECEIPT_CTA}https://t.me/{bot_username}?start=member_updates")


def receipt_html(text):
    """Display an inline clickable label while copy payload stays plaintext."""
    body, sep, url = text.rpartition("\n"+RECEIPT_CTA)
    if not sep or not RECEIPT_URL.fullmatch(url):
        return html.escape(text)
    return html.escape(body+sep)+f'<a href="{html.escape(url,quote=True)}">Start Winston Bot</a>'


_channel_title = None


async def channel_title(bot):
    global _channel_title
    now = time.monotonic()
    if _channel_title and now - _channel_title[0] < 300:
        return _channel_title[1]
    chat = await bot.get_chat(CHANNEL_ID)
    if not chat.title:
        raise RuntimeError("Channel title unavailable")
    _channel_title = (now, chat.title)
    return chat.title


def compact_receipt(text):
    """Shorten presentation only; retain all five fields and actual opt-in URL."""
    lines=text.splitlines()
    if len(lines)!=9 or lines[0]!="Subscription Receipt🧾" or lines[1] or lines[7]:
        return None
    fields={}
    for key,line in zip(("Channel","Name","Plan","Start","Expiry"),lines[2:7]):
        prefix=key+": "
        if not line.startswith(prefix):
            return None
        fields[key]=line[len(prefix):]
    if not lines[8].startswith(RECEIPT_CTA):
        return None
    link=lines[8][len(RECEIPT_CTA):]
    if not RECEIPT_URL.fullmatch(link):
        return None
    tz = "IST" if TZ.key == "Asia/Kolkata" else TZ.key
    for key in ("Start","Expiry"):
        if fields[key] in ("Not recorded","Never (Lifetime)"):
            continue
        suffix=" "+tz
        if not fields[key].endswith(suffix):
            return None
        try:
            fields[key]=datetime.strptime(fields[key][:-len(suffix)],"%d %b %Y, %I:%M %p").strftime("%Y-%m-%d %H:%M")+" "+tz
        except ValueError:
            return None
    for separator,title,instruction in (
        (": ","Receipt🧾","Start bot for renewals & channel announcements:"),
        (":","Receipt","Start bot: renewals & announcements:")
    ):
        value="\n".join([title]+[f"{k}{separator}{v}" for k,v in fields.items()]
                          +[instruction,link])
        if 1<=len(value)<=256:
            return value
    return None


def receipt_buttons(uid, name, text, copy_label="Copy Receipt", include_chat=True,
                    manual_callback=None):
    rows = []
    if 1 <= len(text) <= 256:
        rows.append([InlineKeyboardButton(copy_label, api_kwargs={"copy_text":{"text":text}})])
    elif copy_label == "Copy Receipt":
        compact=compact_receipt(text)
        if compact:
            rows.append([InlineKeyboardButton("Copy Compact Receipt",api_kwargs={"copy_text":{"text":compact}})])
        elif manual_callback and len(manual_callback.encode())<=64:
            rows.append([InlineKeyboardButton("Show plain-text receipt",callback_data=manual_callback)])
    if include_chat:
        rows.append([chat_button("Open user chat", uid, name, text)])
    return InlineKeyboardMarkup(rows) if rows else None


async def prepare_receipt(bot, uid, token):
    """Read exact saved receipt data; only the admin sends the message."""
    title = await channel_title(bot)
    bot_username=bot.username
    if not bot_username or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{4,31}",bot_username):
        raise RuntimeError("Bot username unavailable")
    with db() as c:
        row = c.execute("""SELECT created_at,receipt_plan,receipt_start,receipt_expiry
                           FROM tgsub1_subscription_actions WHERE action_id=%s AND user_id=%s""",
                        (token, uid)).fetchone()
        if not row or not row[1]:
            return "unavailable", None, None
        assigned, plan, start, expiry = row
        current = c.execute("SELECT name,expires_at FROM subscriptions WHERE user_id=%s",(uid,)).fetchone()
        if not current or current[1] != expiry:
            return "changed", None, None
        name = current[0] or str(uid)
        return "ready", detailed_receipt(title,plan,assigned,start,expiry,name,bot_username), name


def chat_button(label: str, uid: int, name, text: str) -> InlineKeyboardButton:
    """Button that opens the user's chat with `text` pre-typed (sent from the owner's own account)."""
    uname = username_of(name)
    if uname:
        return InlineKeyboardButton(
            label, url=f"https://t.me/{uname}?text={quote(text, safe='')}"
        )
    return InlineKeyboardButton("Open user profile", url=f"tg://user?id={uid}")


async def remove_from_channel(bot, user_id: int):
    """Kick, then unban so the user can rejoin later via a new link."""
    await bot.ban_chat_member(CHANNEL_ID, user_id)
    await bot.unban_chat_member(CHANNEL_ID, user_id, only_if_banned=True)


async def notify_admins(bot, text: str, markup=None, parse_mode=None):
    delivered = 0
    for aid in ADMIN_IDS:
        try:
            await bot.send_message(
                aid, text, reply_markup=markup, parse_mode=parse_mode
            )
            delivered += 1
        except Exception as e:
            print(f"admin notification failed: {type(e).__name__}")
    return delivered


async def send_expiry_alerts(bot, rows):
    """One separate message per expiring user, with renewal text + buttons."""
    title = await channel_title(bot) if rows else ""
    for uid, name, exp in rows:
        text = renewal_text(name, exp, title)
        msg = (
            f"<b>Expiring</b>\n{html.escape(name or str(uid))}\n"
            f"ID: <code>{uid}</code>\nExpires: {fmt(exp)}\n\n"
            f"<b>Renewal message:</b>\n<code>{html.escape(text)}</code>"
        )
        via_bot = InlineKeyboardButton("Send via bot", callback_data=f"r:{uid}")
        uname = username_of(name)
        if uname:
            open_btn = InlineKeyboardButton(
                "Open chat with message",
                url=f"https://t.me/{uname}?text={quote(text, safe='')}",
            )
        else:
            open_btn = InlineKeyboardButton("Open chat", url=f"tg://user?id={uid}")
        full = InlineKeyboardMarkup([[open_btn], [via_bot]])
        basic = InlineKeyboardMarkup([[via_bot]])
        for aid in ADMIN_IDS:
            try:
                await bot.send_message(aid, msg, reply_markup=full, parse_mode="HTML")
            except Exception as e:
                print(f"expiry alert failed, retrying without link: {type(e).__name__}")
                try:
                    await bot.send_message(
                        aid, msg, reply_markup=basic, parse_mode="HTML"
                    )
                except Exception as e2:
                    print(f"expiry alert failed: {type(e2).__name__}")


def is_admin(update: Update) -> bool:
    return bool(
        update.effective_user
        and update.effective_user.id in ADMIN_IDS
        and update.effective_chat
        and update.effective_chat.type == "private"
    )


# ------------------------------------------------- dashboard & member administration


member_messaging = MemberMessaging(db, ADMIN_IDS, TZ.key, fmt, CHANNEL_ID, renewal_text, prepare_receipt, channel_title)


async def send_member_renewal_notices(bot):
    return await member_messaging.send_renewal_notices(bot,await channel_title(bot))


def menu():
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("📊 Dashboard", callback_data="d:stats"),
                InlineKeyboardButton("👥 Subscribers", callback_data="p:0"),
            ],
            [
                InlineKeyboardButton("🕒 Pending approvals", callback_data="n:0"),
                InlineKeyboardButton("⏳ Expiring soon", callback_data="d:expiring"),
            ],
            [InlineKeyboardButton("🕘 Recently expired (7 days)", callback_data="d:recent_expired:0")],
            [InlineKeyboardButton("📢 Broadcast", callback_data="d:broadcast"),
             InlineKeyboardButton("Bot Users", callback_data="d:bot_users:0")],
            [
                InlineKeyboardButton("➕ Add / renew", callback_data="d:add"),
                InlineKeyboardButton("🔎 Find", callback_data="d:find"),
            ],
            [
                InlineKeyboardButton("💾 Backups", callback_data="d:backup"),
                InlineKeyboardButton("⚙️ Settings", callback_data="d:settings"),
            ],
        ]
    )


def back():
    return InlineKeyboardButton("🏠 Menu", callback_data="d:home")


def plan_buttons(uid, token):
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(label, callback_data=f"s:{uid}:{plan}:{token}")
                for label, plan in (
                    ("1 Month", "M1"),
                    ("3 Months", "M3"),
                    ("6 Months", "M6"),
                )
            ],
            [
                InlineKeyboardButton("Lifetime", callback_data=f"s:{uid}:L:{token}"),
                InlineKeyboardButton("Remove now", callback_data=f"k:{uid}:{token}"),
            ],
        ]
    )


def dashboard_text():
    total, life, timed, week, expired, pending = stats(include_pending=True)
    return (
        "📊 Subscription dashboard\n\n"
        f"Total: {total}\nLifetime: {life}\nActive (timed): {timed}\n"
        f"Expiring in 7 days: {week}\nExpired, waiting for removal: {expired}\n"
        f"Pending approvals: {pending}\n\nChoose an action below."
    )


async def render(message, text, markup=None, edit=False):
    if edit:
        from telegram.error import BadRequest

        try:
            await message.edit_text(text, reply_markup=markup)
        except BadRequest as e:
            reason = str(e).lower()
            if "message is not modified" in reason:
                return
            if "message can't be edited" in reason or "message to edit not found" in reason:
                await message.reply_text(text,reply_markup=markup)
                return
            raise
    else:
        await message.reply_text(text, reply_markup=markup)


async def report_failure(kind, error):
    # Don't expose tokens, connection strings, SQL details, or user messages.
    now = time.monotonic()
    code = ""
    if isinstance(error, BadRequest):
        reason = str(error).lower()
        for marker in ("query is too old", "query id is invalid", "button_user_invalid",
                       "button_url_invalid", "message can't be edited", "message to edit not found",
                       "chat not found", "message is not modified"):
            if marker in reason:
                code = f" ({marker})"
                break
    print(f"{kind} failed: {type(error).__name__}{code}")
    if now - _last_alert.get(kind, -1e9) < 300:
        return
    _last_alert[kind] = now
    try:
        from telegram import Bot

        async with Bot(BOT_TOKEN) as bot:
            await notify_admins(
                bot,
                f"⚠️ {kind} failed ({type(error).__name__}). Check Vercel runtime logs.",
            )
    except Exception as e:
        print(f"failure alert unavailable: {type(e).__name__}")


_last_alert = {}


async def on_join(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    cm = update.chat_member
    if cm is None or cm.chat.id != CHANNEL_ID:
        return
    old, new = cm.old_chat_member.status, cm.new_chat_member.status
    user = cm.new_chat_member.user
    if user.is_bot or user.id in ADMIN_IDS:
        return
    if new in ("left", "kicked"):
        # Preserve subscription history; an unassigned member who left no longer needs approval.
        clear_pending(user.id)
        return
    if not (old in ("left", "kicked") and new == "member"):
        return
    name = display_name(user)
    token, notified, is_pending = record_pending(user.id, name)
    if not is_pending:
        row = get_row(user.id)
        token = f"a{update.update_id}"
        text = (f"🆕 Existing subscriber rejoined\n\n{name}\nID: {user.id}\n"
                f"Current expiry: {fmt(row[1]) if row else 'Unknown'}\n\n"
                "Choose a plan only if you want to renew. Otherwise leave unchanged.")
        if not await notify_admins(ctx.bot, text, plan_buttons(user.id, token)):
            raise RuntimeError("Join notification could not be delivered")
        return
    if notified:
        return
    text = f"🆕 New member joined\n\n{name}\nID: {user.id}\n\nChoose their subscription duration."
    if await notify_admins(ctx.bot, text, plan_buttons(user.id, token)):
        pending_notified(user.id, token)
    else:
        raise RuntimeError("Join notification could not be delivered")


async def pending_page_ui(message, page=0, edit=False):
    rows, total, page = pending_page(page)
    text = f"🕒 Pending approvals ({total})\n\n"
    buttons = []
    for uid, name, joined, token in rows:
        text += f"• {name[:100]} — since {fmt(joined)}\n"
        buttons.append(
            [InlineKeyboardButton(f"Review {name[:34]}", callback_data=f"u:{uid}")]
        )
    if not rows:
        text += "Nobody is waiting for approval."
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("‹ Previous", callback_data=f"n:{page-1}"))
    if (page + 1) * PAGE_SIZE < total:
        nav.append(InlineKeyboardButton("Next ›", callback_data=f"n:{page+1}"))
    if nav:
        buttons.append(nav)
    buttons.append([back()])
    await render(message, text, InlineKeyboardMarkup(buttons), edit)


async def send_pending_reminder(bot):
    rows, total, _ = pending_page(0)
    if not total:
        return 0
    buttons = [
        [InlineKeyboardButton(f"Review {name[:34]}", callback_data=f"u:{uid}")]
        for uid, name, _, _ in rows
    ]
    buttons.append([InlineKeyboardButton("All pending approvals", callback_data="n:0")])
    delivered = await notify_admins(
        bot,
        f"🕒 Reminder: {total} channel member(s) still need a subscription decision.",
        InlineKeyboardMarkup(buttons),
    )
    if not delivered:
        raise RuntimeError("Pending reminder could not be delivered")
    return total


async def show_subscriber(message, uid, edit=False):
    row, pending = member_records(uid)
    if pending:
        name, joined, token = pending
        text = f"🕒 Pending approval\n{name[:180]}\nID: {uid}\nJoined: {fmt(joined)}"
        if row:
            text += f"\nPrevious expiry: {fmt(row[1])}"
    elif row:
        name, exp, label = row
        token = new_action()
        status = (
            "Lifetime"
            if exp is None
            else ("Active" if exp >= datetime.now(timezone.utc) else "Expired")
        )
        text = f"👤 {str(name or uid)[:180]}\nID: {uid}\nStatus: {status}\nPlan: {label or ('Lifetime' if exp is None else 'Timed')}\nExpiry: {fmt(exp)}"
    else:
        name = str(uid)
        token = new_action()
        text = f"👤 ID: {uid}\nNo subscription recorded. Select a plan to add this member manually."
    await render(message, text, plan_buttons(uid, token), edit)


async def show_renewal_reminder(message, bot, uid):
    row = get_row(uid)
    if not row or row[1] is None:
        await render(message,"No timed subscription found.",InlineKeyboardMarkup([[back()]]),True)
        return
    name,expiry = row
    text = renewal_text(name or str(uid),expiry,await channel_title(bot))
    controls = receipt_buttons(uid,name or str(uid),text,copy_label="Copy reminder")
    rows = list(controls.inline_keyboard)
    copy_id = InlineKeyboardButton(f"Copy user ID: {uid}", api_kwargs={"copy_text":{"text":str(uid)}})
    if not username_of(name):
        rows.append([copy_id])
    rows.append([back()])
    try:
        await render(message,text,InlineKeyboardMarkup(rows),True)
    except BadRequest:
        # Preserve a usable manual reminder even when Telegram rejects a profile link.
        # The text is deliberately unchanged so the admin can long-press and copy it.
        fallback = [[row[0]] for row in controls.inline_keyboard if row[0].text == "Copy reminder"]
        fallback.extend([[copy_id], [back()]])
        try:
            await render(message,text,InlineKeyboardMarkup(fallback),True)
        except BadRequest:
            # Some clients/API versions may not support clipboard controls.
            await render(message,text + f"\n\nUser ID: {uid}\nFind this user in channel members and copy the renewal text manually.",InlineKeyboardMarkup([[back()]]),True)


async def direct_remove(message, bot, uid, token, edit=False):
    removed = await remove_now(bot, uid, token)
    text = (f"✅ Removed member {uid}." if removed
            else f"No active or pending record for {uid}, or already handled.")
    await render(message, text, None, edit)


async def answer_callback(q, *args, **kwargs):
    try:
        await q.answer(*args, **kwargs)
    except BadRequest as e:
        reason = str(e).lower()
        if any(x in reason for x in ("query is too old", "query id is invalid", "query_id_invalid")):
            print("callback acknowledgement expired; continuing safely")
            return
        raise


def bot_users_page(page):
    """Only private started-user registry rows are eligible, never join-only records."""
    with db() as c:
        total,blocked,updates,reminders=c.execute("""SELECT count(*),
            count(*) FILTER (WHERE blocked_at IS NOT NULL),
            count(*) FILTER (WHERE broadcast_opt_in AND blocked_at IS NULL),
            count(*) FILTER (WHERE renewal_opt_in AND blocked_at IS NULL)
            FROM tgsub1_private_users WHERE user_id != ALL(%s::bigint[])""",(list(ADMIN_IDS),)).fetchone()
        pages=max(1,-(-total//PAGE_SIZE))
        page=min(max(0,page),pages-1)
        rows=c.execute("""SELECT p.user_id,COALESCE(s.name,j.name),
            CASE WHEN s.user_id IS NOT NULL AND s.expires_at IS NULL THEN 'Active'
                 WHEN s.expires_at>now() THEN 'Active'
                 WHEN s.user_id IS NOT NULL THEN 'Expired'
                 WHEN j.user_id IS NOT NULL THEN 'Pending'
                 ELSE 'No current subscription' END,
            p.blocked_at IS NOT NULL,p.started_at,
            CASE WHEN s.user_id IS NOT NULL AND s.expires_at IS NULL THEN 'Lifetime' ELSE s.plan_label END
            FROM tgsub1_private_users p
            LEFT JOIN subscriptions s ON s.user_id=p.user_id
            LEFT JOIN tgsub1_pending_subscriptions j ON j.user_id=p.user_id
            WHERE p.user_id != ALL(%s::bigint[])
            ORDER BY p.started_at DESC,p.user_id LIMIT %s OFFSET %s""",
            (list(ADMIN_IDS),PAGE_SIZE,page*PAGE_SIZE)).fetchall()
    return rows,total,blocked,updates,reminders,page,pages


async def show_bot_users(message,page,edit=False):
    rows,total,blocked,updates,reminders,page,pages=bot_users_page(page)
    text=(f"Bot Users ({total})\n\n"
          f"Recorded blocked: {blocked} | Announcements ON: {updates} | Reminders ON: {reminders}\n\n"
          f"Page {page+1}/{pages} · private bot starts only\n\n")
    for uid,name,status,is_blocked,started_at,plan in rows:
        display=" ".join(str(name or "Name not recorded").split())[:100]
        channel_status=f"{status} · {plan}" if plan else status
        text+=(f"{display}\nID: {uid} | {'Blocked' if is_blocked else 'Not known blocked'}\n"
               f"Started: {fmt(started_at)}\nChannel: {channel_status}\n\n")
    if not rows:
        text+="No private bot starts recorded yet."
    nav=[]
    if page:
        nav.append(InlineKeyboardButton("◀ Previous",callback_data=f"d:bot_users:{page-1}"))
    if page+1<pages:
        nav.append(InlineKeyboardButton("Next ▶",callback_data=f"d:bot_users:{page+1}"))
    buttons=([nav] if nav else [])+[[back()]]
    await render(message,text,InlineKeyboardMarkup(buttons),edit)


async def bot_users_cmd(update,ctx):
    if is_admin(update):
        await show_bot_users(update.message,0)


async def on_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not is_admin(update):
        await answer_callback(q, "Not allowed", show_alert=True)
        return
    await answer_callback(q)
    parts = q.data.split(":")
    action = parts[0]
    if action == "d":
        view = parts[1]
        if view in ("home", "stats"):
            await render(q.message, dashboard_text(), menu(), True)
        elif view == "expiring":
            rows = expiring_soon(7)
            text = f"⏳ Expiring within 7 days ({len(rows)})\n\n"
            for uid, name, exp in rows[:PAGE_SIZE]:
                text += f"{str(name or uid)[:100]} — {fmt(exp)}\n"
            buttons = [
                [
                    InlineKeyboardButton(
                        f"Remind {str(name or uid)[:34]}", callback_data=f"w:{uid}"
                    )
                ]
                for uid, name, _ in rows[:PAGE_SIZE]
            ]
            if len(rows) > PAGE_SIZE:
                text += "\nUse /expiring 7 for all upcoming expirations."
            if not rows:
                text += "No upcoming expirations."
            buttons.append([back()])
            await render(q.message, text, InlineKeyboardMarkup(buttons), True)
        elif view == "recent_expired":
            rows,total,page = recent_expired_page(int(parts[2]) if len(parts)>2 else 0)
            text = f"🕘 Recently expired (7 days) — {total}\n\n"
            if rows:
                for uid,name,exp in rows:
                    text += f"{str(name or uid)[:100]} — {fmt(exp)}\nID: {uid}\n\n"
            else:
                text += "No confirmed expiry removals recorded in the past 7 days. History begins when this feature goes live."
            buttons = []
            nav = []
            if page > 0:
                nav.append(InlineKeyboardButton("◀ Previous", callback_data=f"d:recent_expired:{page-1}"))
            if (page+1)*PAGE_SIZE < total:
                nav.append(InlineKeyboardButton("Next ▶", callback_data=f"d:recent_expired:{page+1}"))
            if nav:
                buttons.append(nav)
            buttons.append([back()])
            await render(q.message,text,InlineKeyboardMarkup(buttons),True)
        elif view=="bot_users":
            await show_bot_users(q.message,int(parts[2]) if len(parts)>2 and parts[2].isdigit() else 0,True)
        elif view == "broadcast":
            await render(q.message,"📢 Broadcast\n\nSend text, photo, video or a file. Reply to it with /broadcast.",InlineKeyboardMarkup([[back()]]),True)
        elif view == "add":
            await render(
                q.message,
                "➕ Add or renew\n\nFind an existing subscriber using /find <name or ID>, or enter /add <Telegram user ID> to choose a plan with buttons.\nExample: /add 123456789",
                InlineKeyboardMarkup([[back()]]),
                True,
            )
        elif view == "find":
            await render(
                q.message,
                "🔎 Search subscribers\n\nType /find followed by a name, username or Telegram user ID.",
                InlineKeyboardMarkup([[back()]]),
                True,
            )
        elif view == "settings":
            await render(
                q.message,
                f"⚙️ Settings\n\nTime zone: {TZ.key}\nDaily expiry check: 00:00 UTC\nPending approvals: daily reminder\nBackups: {BACKUP_DAYS} daily internal snapshots\nPayment integration: off\n\nDeployment settings are managed in Vercel.",
                InlineKeyboardMarkup([[back()]]),
                True,
            )
        elif view == "backup":
            snapshot = latest_backup()
            status = (
                f"Last snapshot: {snapshot[0]}"
                if snapshot
                else "First daily snapshot not created yet."
            )
            await render(
                q.message,
                f"💾 Backups\n\n{status}\nDaily snapshots retained for {BACKUP_DAYS} days inside this bot’s database. Export a copy separately for disaster recovery.",
                InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                "Export current CSV", callback_data="d:export"
                            )
                        ],
                        [
                            InlineKeyboardButton(
                                "Download last snapshot", callback_data="d:snapshot"
                            )
                        ],
                        [back()],
                    ]
                ),
                True,
            )
        elif view == "export":
            await export_message(q.message)
        elif view == "snapshot":
            snapshot = latest_backup()
            if not snapshot:
                await q.message.reply_text("No daily snapshot yet.")
            else:
                payload = io.BytesIO(
                    json.dumps(
                        snapshot[1], ensure_ascii=False, default=str, indent=2
                    ).encode()
                )
                payload.name = f"subscription-backup-{snapshot[0]}.json"
                await q.message.reply_document(
                    payload, caption=f"Daily snapshot: {snapshot[0]}"
                )
        return
    if action == "p":
        await send_list_page(q.message, int(parts[1]), edit=True)
        return
    if action == "n":
        await pending_page_ui(q.message, int(parts[1]), edit=True)
        return
    uid = int(parts[1])
    if action in ("t", "y"):
        token=":".join(parts[2:])
        result, receipt, name = await prepare_receipt(ctx.bot, uid, token)
        if result == "ready":
            if action=="y":
                # Long-press copies a literal URL even when clipboard buttons cannot fit.
                await q.message.reply_text(receipt,disable_web_page_preview=True)
                return
            text=receipt_html(receipt)
            manual=f"y:{uid}:{token}"
            options={"parse_mode":"HTML","disable_web_page_preview":True}
            try:
                await q.message.reply_text(text,reply_markup=receipt_buttons(uid,name,receipt,manual_callback=manual),**options)
            except BadRequest:
                # Privacy-dependent profile URLs may be rejected; preserve clipboard.
                try:
                    await q.message.reply_text(text,reply_markup=receipt_buttons(uid,name,receipt,include_chat=False,manual_callback=manual),**options)
                except BadRequest:
                    # Retain all content and literal link for native copy if the
                    # client/API rejects markup or clipboard controls.
                    await q.message.reply_text(receipt,disable_web_page_preview=True)
        else:
            await q.message.reply_text("This receipt is no longer available. Open the current subscription first.")
        return
    if action == "w":
        await show_renewal_reminder(q.message,ctx.bot,uid)
        return
    if action == "u":
        await show_subscriber(q.message, uid, True)
        return
    if action == "k":
        intent = parts[2] if len(parts) > 2 else f"{q.message.chat_id}:{q.message.message_id}"
        await direct_remove(q.message, ctx.bot, uid, f"remove:{uid}:{intent}", True)
        return
    if action == "x":
        if await confirm_removal(ctx.bot, uid, parts[2]):
            await render(q.message, f"✅ Removed member {uid}.", menu(), True)
        else:
            await render(
                q.message,
                "Confirmation expired or the record changed. No one was removed.",
                menu(),
                True,
            )
        return
    if action == "s":
        row, pending = member_records(uid)
        name = (pending[0] if pending else row[0] if row else None)
        if not name:
            try:
                member = await ctx.bot.get_chat_member(CHANNEL_ID, uid)
                name = display_name(member.user)
            except Exception:
                name = str(uid)
        # All copies of a new plan prompt have the same random ID. Legacy buttons
        # share one deterministic per-message intent, preventing double taps.
        token = (
            parts[3]
            if len(parts) == 4
            else f"legacy:{q.message.chat_id}:{q.message.message_id}:{uid}"
        )
        applied, exp, label = apply_plan(uid, name, parts[2], token)
        if not applied:
            rows = [[back()]]
            receipt_data = f"t:{uid}:{token}"
            if label == "Already handled" and len(receipt_data.encode()) <= 64:
                rows.insert(0,[InlineKeyboardButton("Prepare receipt",callback_data=receipt_data)])
            await render(q.message, f"ℹ️ {label}. No duplicate renewal was applied.",
                         InlineKeyboardMarkup(rows), True)
            return
        receipt_data = f"t:{uid}:{token}"
        rows = [[InlineKeyboardButton("Prepare receipt", callback_data=receipt_data)]] if len(receipt_data.encode()) <= 64 else []
        rows.append([InlineKeyboardButton("View member", callback_data=f"u:{uid}"),back()])
        await render(
            q.message,
            f"✅ Saved: {name[:180]} (ID {uid})\nPlan: {label}\nExpiry: {fmt(exp)}",
            InlineKeyboardMarkup(rows),
            True,
        )
    elif action == "r":
        row = get_row(uid)
        if not row or row[1] is None:
            await q.message.reply_text(f"{uid}: no timed subscription found.")
            return
        name = row[0] or str(uid)
        text = renewal_text(name,row[1],await channel_title(ctx.bot))
        try:
            await ctx.bot.send_message(uid,text)
            await q.message.reply_text("✅ Renewal reminder sent.")
        except (Forbidden, BadRequest) as e:
            if isinstance(e,BadRequest) and not any(x in str(e).lower() for x in ("chat not found","user is deactivated")):
                raise
            fallback = "Telegram doesn't allow this bot to DM this user yet. You can copy and send the reminder yourself.\n\n"+text
            try:
                await q.message.reply_text(fallback,reply_markup=receipt_buttons(uid,name,text))
            except BadRequest:
                await q.message.reply_text(fallback)


ADMIN_COMMANDS = [
    BotCommand("start","Open subscription dashboard"),
    BotCommand("stats","Show subscription statistics"),
    BotCommand("list","List subscribers"),
    BotCommand("pending","Review pending approvals"),
    BotCommand("expiring","View upcoming expirations"),
    BotCommand("find","Find a subscriber"),
    BotCommand("add","Add or renew a subscription"),
    BotCommand("revoke","Remove a subscriber now"),
    BotCommand("export","Export subscriber records"),
    BotCommand("broadcast","Reply to a message to broadcast"),
    BotCommand("botusers","List private bot users"),
    BotCommand("renewalcontact","Set personal renewal contact"),
]
_command_menu_cache = {}


async def ensure_command_menu(bot, admin_id):
    now = time.monotonic()
    if now - _command_menu_cache.get(admin_id,-1e9) < 3600:
        return
    try:
        await asyncio.gather(
            bot.set_my_commands(ADMIN_COMMANDS,scope=BotCommandScopeChat(admin_id)),
            bot.set_my_commands([BotCommand("start","Start the bot"),BotCommand("mysubscription","View your subscription")],scope=BotCommandScopeDefault()),
        )
        _command_menu_cache[admin_id] = now
    except Exception as e:
        print(f"command menu registration failed: {type(e).__name__}")


async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if is_admin(update):
        await update.message.reply_text(
            "👋 Subscription manager\n\nChoose an admin action. Existing slash commands still work.",
            reply_markup=menu(),
        )
        await ensure_command_menu(ctx.bot, update.effective_chat.id)
    else:
        await member_messaging.user_start(update,ctx)


async def stats_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if is_admin(update):
        await render(update.message, dashboard_text(), menu())


async def find_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return
    term = " ".join(ctx.args).strip().lstrip("@")
    if not term:
        await update.message.reply_text("Usage: /find <name, username or id>")
        return
    rows = find_users(term)
    if not rows:
        await update.message.reply_text(f"No subscriber found for '{term}'.")
        return
    if len(rows) == 1:
        await show_subscriber(update.message, rows[0][0])
        return
    buttons = [
        [InlineKeyboardButton(f"{str(name or uid)[:34]}", callback_data=f"u:{uid}")]
        for uid, name, _ in rows[:20]
    ]
    buttons.append([back()])
    await render(
        update.message,
        f"🔎 {len(rows)} matching subscribers",
        InlineKeyboardMarkup(buttons),
    )


async def send_list_page(message, page: int, edit: bool = False):
    rows, total = users_page(page)
    pages = max(1, -(-total // PAGE_SIZE))
    page = min(max(page, 0), pages - 1)
    text = f"👥 Subscribers ({total})\nPage {page+1}/{pages}\n\n"
    buttons = []
    for uid, name, exp in rows:
        text += f"• {str(name or uid)[:100]} — {fmt(exp)}\n"
        buttons.append(
            [
                InlineKeyboardButton(
                    f"View {str(name or uid)[:34]}", callback_data=f"u:{uid}"
                )
            ]
        )
    if not rows:
        text += "No subscribers yet."
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("‹ Previous", callback_data=f"p:{page-1}"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton("Next ›", callback_data=f"p:{page+1}"))
    if nav:
        buttons.append(nav)
    buttons.append([back()])
    await render(message, text, InlineKeyboardMarkup(buttons), edit)


async def list_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if is_admin(update):
        await send_list_page(update.message, 0)


async def export_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if is_admin(update):
        await export_message(update.message)


def csv_safe(value):
    value = value or ""
    return "'" + value if value.lstrip()[:1] in ("=", "+", "-", "@") else value


async def export_message(message):
    rows = all_users()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["user_id", "name", "expires_at_utc", "plan"])
    for uid, name, exp in rows:
        w.writerow(
            [
                uid,
                csv_safe(name),
                "" if exp is None else exp.isoformat(),
                "lifetime" if exp is None else "timed",
            ]
        )
    data = io.BytesIO(buf.getvalue().encode("utf-8"))
    data.name = f"subscribers_{datetime.now(TZ).strftime('%Y%m%d')}.csv"
    life = sum(1 for _, _, e in rows if e is None)
    await message.reply_document(
        data,
        caption=f"Total: {len(rows)} | Lifetime: {life} | Timed: {len(rows) - life}",
    )


async def expiring_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return
    try:
        days = int(ctx.args[0]) if ctx.args else 3
    except ValueError:
        days = 3
    rows = expiring_soon(days)
    if not rows:
        await update.message.reply_text(
            f"No subscriptions expiring in the next {days} day(s)."
        )
        return
    await send_expiry_alerts(ctx.bot, rows)


async def add_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return
    try:
        uid = int(ctx.args[0])
        if uid <= 0 or uid > 2**63 - 1:
            raise ValueError()
        if len(ctx.args) == 1:
            await show_subscriber(update.message, uid)
            return
        row = get_row(uid)
        name = (row[0] or str(uid)) if row else str(uid)
        applied, exp, label = apply_plan(
            uid, name, ctx.args[1], f"command:{update.update_id}"
        )
        await update.message.reply_text(
            f"{uid}: {label}. Expiry: {fmt(exp)}" if applied else f"{uid}: {label}."
        )
    except (ValueError, IndexError):
        await update.message.reply_text("Usage: /add <user_id> [1m|3m|6m|life|days]")


async def revoke_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return
    try:
        uid = int(ctx.args[0])
        if uid <= 0 or uid > 2**63 - 1:
            raise ValueError()
    except (IndexError, ValueError):
        await update.message.reply_text("Usage: /revoke <user_id>")
        return
    await direct_remove(update.message, ctx.bot, uid, f"remove-command:{update.update_id}")


async def pending_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if is_admin(update):
        await pending_page_ui(update.message)


# Only exact, documented recipient-specific reasons are terminal. Never
# acknowledge a channel/admin-rights error or a transport timeout as success.
_PRIVATE_DELIVERY_METHODS = frozenset({
    "sendMessage", "editMessageText", "sendDocument", "copyMessage",
    "sendPhoto", "sendVideo", "sendAudio", "sendAnimation", "sendVoice",
})
_DIAGNOSTIC_METHODS = _PRIVATE_DELIVERY_METHODS | {
    "getMe", "getChat", "getChatMember", "banChatMember", "unbanChatMember",
    "answerCallbackQuery", "setMyCommands", "deleteMessage",
}
_TERMINAL_RECIPIENT_REASONS = {
    "bot was blocked by the user": "blocked",
    "user is deactivated": "deactivated",
    "bot can't initiate conversation with a user": "cannot_initiate",
}


def terminal_recipient_reason(error):
    if not isinstance(error, Forbidden):
        return None
    reason = str(error).strip().lower().removeprefix("forbidden: ").rstrip(".")
    return _TERMINAL_RECIPIENT_REASONS.get(reason)


def record_private_unreachable(uid):
    # Existing registry only: preserve subscriptions, all preferences, and
    # explicit opt-outs. A fresh /start already clears blocked_at.
    with db() as c, c.transaction():
        lock_user(c, uid)
        c.execute("""UPDATE tgsub1_private_users SET blocked_at=COALESCE(blocked_at,now())
                     WHERE user_id=%s""", (uid,))


def update_kind(update):
    if getattr(update, "callback_query", None):
        return "callback"
    if getattr(update, "chat_member", None):
        return "channel_membership"
    if getattr(update, "message", None):
        return "message"
    return "other"


async def capture_processing_error(update, ctx):
    error = ctx.error
    method, target = getattr(error, "_winston_outbound", (None, None))
    reason = terminal_recipient_reason(error)
    chat = getattr(update, "effective_chat", None)
    user = getattr(update, "effective_user", None)
    # Match the outbound chat to the incoming private chat and its owner:
    # a failure elsewhere in the same update is not an own-response failure.
    own_response = bool(chat and user and chat.type == "private"
                        and chat.id == user.id == target
                        and method in _PRIVATE_DELIVERY_METHODS)
    if reason and own_response:
        if reason in ("blocked", "deactivated") and user.id not in ADMIN_IDS:
            try:
                record_private_unreachable(user.id)
            except Exception as persistence_error:
                # PTB catches errors thrown by error handlers; explicitly
                # propagate failed persistence into the webhook's 503 path.
                ctx.application.bot_data.setdefault("processing_errors", []).append(persistence_error)
                print("webhook terminal recipient registry update failed")
                return
        # Telegram definitively refused this response. Replaying the entire
        # update cannot deliver it and can repeat previously completed actions.
        # Log failure explicitly; HTTP 200 acknowledges only update consumption.
        print(f"webhook terminal private delivery: kind={update_kind(update)} "
              f"method={method} reason={reason} delivery=refused")
        return
    print(f"webhook handler failure: kind={update_kind(update)} "
          f"method={method if method in _DIAGNOSTIC_METHODS else 'unknown'} "
          f"error={type(error).__name__} terminal_reason={reason or 'none'}")
    ctx.application.bot_data.setdefault("processing_errors", []).append(error)


_bot_identity = None


class CachedIdentityBot(ExtBot):
    async def _do_post(self, endpoint, data, **kwargs):
        try:
            return await super()._do_post(endpoint, data, **kwargs)
        except TelegramError as error:
            # Attached only to this exception in memory. Never print IDs, raw
            # error strings, payloads, request URLs, tokens or user content.
            target = data.get("chat_id")
            target = target if type(target) is int else None
            method = endpoint if endpoint in _DIAGNOSTIC_METHODS else "other"
            error._winston_outbound = (method, target)
            scope = ("channel" if target == CHANNEL_ID else
                     "private" if target is not None and target > 0 else "unknown")
            reason = terminal_recipient_reason(error) or "none"
            print(f"Telegram API failure: method={method} scope={scope} "
                  f"error={type(error).__name__} terminal_reason={reason}")
            raise

    async def get_me(self, **kwargs):
        global _bot_identity
        now = time.monotonic()
        if (not self._initialized and _bot_identity and
                _bot_identity[0] == self.token and now - _bot_identity[1] < 300):
            self._bot_user = User.de_json(_bot_identity[2], self)
            return self._bot_user
        user = await super().get_me(**kwargs)
        _bot_identity = (self.token, now, user.to_dict())
        return user


def build_app() -> Application:
    app = Application.builder().bot(CachedIdentityBot(BOT_TOKEN)).updater(None).build()
    app.add_handler(ChatMemberHandler(on_join, ChatMemberHandler.CHAT_MEMBER))
    app.add_handler(CallbackQueryHandler(member_messaging.user_callback, pattern=r"^mb:(?:home|details|expiry|receipt|renew|(?:updates|renewals):[01])$"))
    app.add_handler(CallbackQueryHandler(member_messaging.broadcast_callback,pattern=r"^bc:(?:send|continue|retry|cancel):[a-f0-9]{16}$"))
    app.add_handler(CallbackQueryHandler(on_button, pattern=r"^[skrpdunxtwy]:"))
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("stats", stats_cmd))
    app.add_handler(CommandHandler("find", find_cmd))
    app.add_handler(CommandHandler("list", list_cmd))
    app.add_handler(CommandHandler("export", export_cmd))
    app.add_handler(CommandHandler("expiring", expiring_cmd))
    app.add_handler(CommandHandler("add", add_cmd))
    app.add_handler(CommandHandler("revoke", revoke_cmd))
    app.add_handler(CommandHandler("pending", pending_cmd))
    app.add_handler(CommandHandler("mysubscription",member_messaging.mysubscription))
    app.add_handler(CommandHandler("subscribe",member_messaging.subscribe))
    app.add_handler(CommandHandler("reminders",member_messaging.reminders))
    app.add_handler(CommandHandler("stop",member_messaging.stop))
    app.add_handler(CommandHandler("help",member_messaging.help))
    app.add_handler(CommandHandler("broadcast",member_messaging.broadcast))
    app.add_handler(CommandHandler("botusers",bot_users_cmd))
    app.add_handler(CommandHandler("renewalcontact",member_messaging.set_contact))
    app.add_error_handler(capture_processing_error)
    return app
