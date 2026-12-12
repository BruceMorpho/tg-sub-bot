import logging
import os
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import psycopg
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    ChatMemberHandler,
    CommandHandler,
    ContextTypes,
)

# httpx logs full request URLs, which contain the bot token. Keep it out of logs.
logging.getLogger("httpx").setLevel(logging.WARNING)

BOT_TOKEN = os.environ["BOT_TOKEN"]
CHANNEL_ID = int(os.environ["CHANNEL_ID"])  # e.g. -1001234567890
DATABASE_URL = os.environ["DATABASE_URL"]
ADMIN_IDS = {int(x) for x in os.environ.get("ADMIN_IDS", "").split(",") if x.strip()}
TZ = ZoneInfo(os.environ.get("TZ_NAME", "Asia/Kolkata"))


# ---------------------------------------------------------------- database
_ready = False


def db():
    global _ready
    c = psycopg.connect(DATABASE_URL, autocommit=True)
    if not _ready:
        c.execute(
            """CREATE TABLE IF NOT EXISTS subscriptions (
                   user_id BIGINT PRIMARY KEY,
                   name TEXT,
                   expires_at TIMESTAMPTZ)"""  # expires_at NULL = lifetime
        )
        c.execute("ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS name TEXT")
        c.execute("ALTER TABLE subscriptions ALTER COLUMN expires_at DROP NOT NULL")
        _ready = True
    return c


def set_days(user_id: int, name: str, days: int):
    """Create or extend a timed subscription. Returns new expiry."""
    with db() as c:
        return c.execute(
            """INSERT INTO subscriptions (user_id, name, expires_at)
               VALUES (%s, %s, now() + make_interval(days => %s))
               ON CONFLICT (user_id) DO UPDATE
               SET name = EXCLUDED.name,
                   expires_at = GREATEST(COALESCE(subscriptions.expires_at, now()), now())
                                + make_interval(days => %s)
               RETURNING expires_at""",
            (user_id, name, days, days),
        ).fetchone()[0]


def set_months(user_id: int, name: str, months: int):
    """Create or extend a subscription by calendar months. Returns new expiry."""
    with db() as c:
        return c.execute(
            """INSERT INTO subscriptions (user_id, name, expires_at)
               VALUES (%s, %s, now() + make_interval(months => %s))
               ON CONFLICT (user_id) DO UPDATE
               SET name = EXCLUDED.name,
                   expires_at = GREATEST(COALESCE(subscriptions.expires_at, now()), now())
                                + make_interval(months => %s)
               RETURNING expires_at""",
            (user_id, name, months, months),
        ).fetchone()[0]


def set_lifetime(user_id: int, name: str):
    with db() as c:
        c.execute(
            """INSERT INTO subscriptions (user_id, name, expires_at)
               VALUES (%s, %s, NULL)
               ON CONFLICT (user_id) DO UPDATE
               SET name = EXCLUDED.name, expires_at = NULL""",
            (user_id, name),
        )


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
        return c.execute(
            """SELECT user_id, name FROM subscriptions
               WHERE expires_at IS NOT NULL AND expires_at < now()"""
        ).fetchall()


def all_users():
    with db() as c:
        return c.execute(
            """SELECT user_id, name, expires_at FROM subscriptions
               ORDER BY expires_at NULLS LAST LIMIT 50"""
        ).fetchall()


# ----------------------------------------------------------------- helpers
def fmt(exp) -> str:
    if exp is None:
        return "Lifetime"
    return exp.astimezone(TZ).strftime("%d %b %Y, %I:%M %p")


def display_name(user) -> str:
    name = user.full_name or str(user.id)
    return f"{name} (@{user.username})" if user.username else name


async def remove_from_channel(bot, user_id: int):
    """Kick, then unban so the user can rejoin later via a new link."""
    await bot.ban_chat_member(CHANNEL_ID, user_id)
    await bot.unban_chat_member(CHANNEL_ID, user_id, only_if_banned=True)


async def notify_admins(bot, text: str, markup=None):
    for aid in ADMIN_IDS:
        try:
            await bot.send_message(aid, text, reply_markup=markup)
        except Exception as e:
            print(f"notify {aid} failed: {e}")


def is_admin(update: Update) -> bool:
    return bool(update.effective_user and update.effective_user.id in ADMIN_IDS)


# ------------------------------------------------- 1) someone joins channel
async def on_join(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    cm = update.chat_member
    if cm is None or cm.chat.id != CHANNEL_ID:
        return
    old, new = cm.old_chat_member.status, cm.new_chat_member.status
    joined = old in ("left", "kicked") and new == "member"
    user = cm.new_chat_member.user
    if not joined or user.is_bot or user.id in ADMIN_IDS:
        return

    name = display_name(user)
    text = f"New member joined the channel\n\n{name}\nID: {user.id}\n\nHow long is their subscription?"
    row = get_row(user.id)
    if row:
        text += f"\n\n(Already in DB: {fmt(row[1])})"

    uid = user.id
    markup = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("1 Month", callback_data=f"s:{uid}:M1"),
                InlineKeyboardButton("3 Months", callback_data=f"s:{uid}:M3"),
                InlineKeyboardButton("6 Months", callback_data=f"s:{uid}:M6"),
            ],
            [
                InlineKeyboardButton("Lifetime", callback_data=f"s:{uid}:L"),
                InlineKeyboardButton("Remove now", callback_data=f"k:{uid}"),
            ],
        ]
    )
    await notify_admins(ctx.bot, text, markup)


# --------------------------------------------- 2) owner taps a button
async def on_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if q.from_user.id not in ADMIN_IDS:
        await q.answer("Not allowed", show_alert=True)
        return
    await q.answer()
    parts = q.data.split(":")
    uid = int(parts[1])

    try:
        member = await ctx.bot.get_chat_member(CHANNEL_ID, uid)
        name = display_name(member.user)
    except Exception:
        name = str(uid)

    if parts[0] == "s":
        if parts[2] == "L":
            set_lifetime(uid, name)
            result = "Lifetime"
        elif parts[2].startswith("M"):
            months = int(parts[2][1:])
            result = f"{months} months, expires {fmt(set_months(uid, name, months))}"
        else:  # old day-based buttons from earlier messages
            result = f"{parts[2]} days, expires {fmt(set_days(uid, name, int(parts[2])))}"
        await q.edit_message_text(f"Saved: {name} (ID {uid})\nPlan: {result}")
    elif parts[0] == "k":
        try:
            await remove_from_channel(ctx.bot, uid)
            delete_user(uid)
            await q.edit_message_text(f"Removed: {name} (ID {uid})")
        except Exception as e:
            await q.edit_message_text(f"Couldn't remove {name} (ID {uid}): {e}")


# -------------------------------------------- 3) optional owner commands
async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if is_admin(update):
        await update.message.reply_text(
            "Owner commands:\n"
            "/list - subscribers and expiry\n"
            "/add <user_id> <3m|6m|life> - add manually\n"
            "/revoke <user_id> - remove now\n\n"
            "When someone joins the channel, I'll message you here."
        )
    else:
        await update.message.reply_text("This bot manages channel subscriptions.")


async def list_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return
    rows = all_users()
    if not rows:
        await update.message.reply_text("No subscribers yet.")
        return
    lines = [f"{n or uid} ({uid}) - {fmt(exp)}" for uid, n, exp in rows]
    await update.message.reply_text("\n".join(lines))


async def add_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return
    try:
        uid, plan = int(ctx.args[0]), ctx.args[1].lower()
        if plan in ("life", "lifetime"):
            set_lifetime(uid, str(uid))
            await update.message.reply_text(f"{uid}: Lifetime")
        elif plan.endswith("m"):
            exp = set_months(uid, str(uid), int(plan[:-1]))
            await update.message.reply_text(f"{uid}: expires {fmt(exp)}")
        else:
            exp = set_days(uid, str(uid), int(plan))
            await update.message.reply_text(f"{uid}: expires {fmt(exp)}")
    except (IndexError, ValueError):
        await update.message.reply_text("Usage: /add <user_id> <3m|6m|life>")


async def revoke_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return
    try:
        uid = int(ctx.args[0])
    except (IndexError, ValueError):
        await update.message.reply_text("Usage: /revoke <user_id>")
        return
    try:
        await remove_from_channel(ctx.bot, uid)
        delete_user(uid)
        await update.message.reply_text(f"{uid} removed.")
    except Exception as e:
        await update.message.reply_text(f"Couldn't remove {uid}: {e}")


def build_app() -> Application:
    app = Application.builder().token(BOT_TOKEN).updater(None).build()
    app.add_handler(ChatMemberHandler(on_join, ChatMemberHandler.CHAT_MEMBER))
    app.add_handler(CallbackQueryHandler(on_button, pattern=r"^[sk]:"))
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("list", list_cmd))
    app.add_handler(CommandHandler("add", add_cmd))
    app.add_handler(CommandHandler("revoke", revoke_cmd))
    return app
        
