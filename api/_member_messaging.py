"""Private member preferences and durable, admin-confirmed broadcast delivery.

No channel join records are imported into preferences. Only private /start
creates a preference row. Unknown delivery outcomes are never retried because
Telegram's copy/send API does not provide a deduplication key.
"""
import asyncio
import html
import math
import os
import re
import secrets
import time
from datetime import datetime, timezone
from urllib.parse import quote

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, BotCommand, BotCommandScopeChat
from telegram.error import BadRequest, Forbidden, RetryAfter, NetworkError


def initialize(c):
    c.execute("""CREATE TABLE IF NOT EXISTS tgsub1_private_users (
      user_id BIGINT PRIMARY KEY, started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
      broadcast_opt_in BOOLEAN NOT NULL DEFAULT false,
      renewal_opt_in BOOLEAN NOT NULL DEFAULT false,
      blocked_at TIMESTAMPTZ)""")
    c.execute("ALTER TABLE tgsub1_private_users ADD COLUMN IF NOT EXISTS broadcast_declined BOOLEAN NOT NULL DEFAULT false")
    c.execute("ALTER TABLE tgsub1_private_users ADD COLUMN IF NOT EXISTS renewal_declined BOOLEAN NOT NULL DEFAULT false")
    c.execute("""CREATE TABLE IF NOT EXISTS tgsub1_broadcast_jobs (
      job_id TEXT PRIMARY KEY, owner_id BIGINT NOT NULL, source_chat BIGINT NOT NULL,
      source_message BIGINT NOT NULL, status TEXT NOT NULL DEFAULT 'preview',
      created_at TIMESTAMPTZ NOT NULL DEFAULT now(), lease_until TIMESTAMPTZ,
      not_before TIMESTAMPTZ, UNIQUE(owner_id, source_chat, source_message))""")
    c.execute("""CREATE TABLE IF NOT EXISTS tgsub1_broadcast_deliveries (
      job_id TEXT NOT NULL REFERENCES tgsub1_broadcast_jobs(job_id), user_id BIGINT NOT NULL,
      status TEXT NOT NULL DEFAULT 'pending', PRIMARY KEY(job_id,user_id))""")
    c.execute("""CREATE TABLE IF NOT EXISTS tgsub1_renewal_notices (
      user_id BIGINT NOT NULL, expires_at TIMESTAMPTZ NOT NULL,
      status TEXT NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
      PRIMARY KEY(user_id, expires_at))""")
    c.execute("""CREATE TABLE IF NOT EXISTS tgsub1_member_settings (
      key TEXT PRIMARY KEY,value TEXT NOT NULL)""")


def private(update):
    return bool(update.effective_user and update.effective_chat
                and update.effective_chat.type == "private"
                and update.effective_chat.id == update.effective_user.id)


def admin(update, ids):
    return private(update) and update.effective_user.id in ids


def button(label, data):
    return InlineKeyboardButton(label, callback_data=data)


def keyboard(rows):
    return InlineKeyboardMarkup(rows)


def blocked_error(e):
    return isinstance(e, Forbidden) and "bot was blocked" in str(e).lower()


def classify_error(e):
    if blocked_error(e):
        return "blocked"
    if isinstance(e, RetryAfter):
        return "pending"
    if isinstance(e, (BadRequest, Forbidden)):
        # Telegram explicitly rejected delivery, so a manual retry is safe.
        return "failed"
    return "unknown"  # network timeout/crash: Telegram may have accepted the copy


class MemberMessaging:
    def __init__(self, db, admin_ids, timezone_label, fmt, channel_id, renewal_text, receipt_reader=None, channel_reader=None):
        self.db = db
        self.admin_ids = admin_ids
        self.timezone_label = timezone_label
        self.fmt = fmt
        self.channel_id = channel_id
        self.renewal_text = renewal_text
        self.receipt_reader = receipt_reader
        self.channel_reader = channel_reader

    def register(self, uid, disclosed=False):
        # Existing preferences are preserved, including all legacy false values.
        with self.db() as c,c.transaction():
            c.execute("SELECT pg_advisory_xact_lock(%s)",(uid,))
            c.execute("""INSERT INTO tgsub1_private_users(user_id,broadcast_opt_in,renewal_opt_in)
                         VALUES (%s,%s,true)
                         ON CONFLICT(user_id) DO UPDATE SET blocked_at=NULL""",(uid,disclosed))

    def preferences(self, uid):
        with self.db() as c:
            return c.execute("""SELECT broadcast_opt_in,renewal_opt_in
                                FROM tgsub1_private_users WHERE user_id=%s""", (uid,)).fetchone()

    def set_preference(self, uid, key, value):
        column,declined = {"updates":("broadcast_opt_in","broadcast_declined"), "renewals":("renewal_opt_in","renewal_declined")}[key]
        with self.db() as c,c.transaction():
            c.execute("SELECT pg_advisory_xact_lock(%s)", (uid,))
            return bool(c.execute(f"""UPDATE tgsub1_private_users SET {column}=%s,{declined}=%s
                       WHERE user_id=%s AND blocked_at IS NULL RETURNING user_id""",
                    (value,not value,uid)).fetchone())

    def renewal_draft(self, channel, expiry, plan):
        if expiry is None:
            return f"Hi, I have a lifetime plan and would like to discuss my membership.\n\nChannel: {channel}\nPlan: Lifetime\nExpiry: No expiry"
        date=self.fmt(expiry).split(",",1)[0]
        return f"Hi, I want to renew my plan.\n\nChannel: {channel}\nPlan: {plan or 'Not recorded'}\nExpiry: {date}"

    def contact_url(self,contact,draft):
        return f"https://t.me/{contact}?text="+quote(draft,safe="") if contact else None

    def user_menu(self):
        return keyboard([[button("My Subscription", "mb:details"),button("Expiry Date","mb:expiry")],
                         [button("My Receipt","mb:receipt"),button("Renew Plan","mb:renew")]])

    @staticmethod
    def welcome(name):
        return f"Welcome to Winston, {name or 'member'}.\n\nManage your membership with ease."

    async def renewal_menu(self,uid,bot):
        contact=self.contact()
        if not contact:
            return "Renewal contact is currently unavailable. Please contact the channel admin.", keyboard([[button("Back","mb:home")]])
        with self.db() as c:
            record=c.execute("SELECT expires_at,plan_label FROM subscriptions WHERE user_id=%s",(uid,)).fetchone()
            if record is None:
                recent=c.execute("SELECT expires_at FROM tgsub1_recent_expired WHERE user_id=%s ORDER BY expires_at DESC LIMIT 1",(uid,)).fetchone()
                if recent:
                    record=(recent[0],None)
        channel="Channel title unavailable"
        if self.channel_reader:
            try:
                channel=await self.channel_reader(bot)
            except Exception:
                pass
        choices=(("1 Month","₹199"),("3 Months","₹399"),("6 Months","₹599"),("Lifetime","₹1,299"))
        buttons=[]
        for selected,price in choices:
            if record is None:
                draft=f"Hi, I want to subscribe.\n\nChannel: {channel}\nPlan: {selected}\nPrice: {price}"
            else:
                expiry,plan=record
                current="Lifetime" if expiry is None else (plan or "Not recorded")
                date="No expiry" if expiry is None else self.fmt(expiry).split(",",1)[0]
                draft=f"Hi, I want to renew my plan.\n\nChannel: {channel}\nCurrent Plan: {current}\nExpiry: {date}\nRenew for: {selected}\nPrice: {price}"
            buttons.append(InlineKeyboardButton(f"{selected} · {price}",url=self.contact_url(contact,draft)))
        return "Choose your renewal plan.",keyboard([buttons[:2],buttons[2:],[button("Back","mb:home")]])

    def expiry_details(self,uid):
        with self.db() as c:
            row=c.execute("SELECT expires_at FROM subscriptions WHERE user_id=%s",(uid,)).fetchone()
        if not row:
            return "Expiry Date\n\nNo active subscription found."
        if row[0] is None:
            return "Expiry Date\n\nLifetime subscription. Never expires."
        remaining=max(0,math.ceil((row[0]-datetime.now(timezone.utc)).total_seconds()/86400))
        return f"Expiry Date\n\nExpiry: {self.fmt(row[0])} ({self.timezone_label})\nDays remaining: {remaining}"

    async def own_receipt(self,bot,uid):
        """Compact, private receipt for the caller's recorded subscription only.

        Keep the admin receipt/link path separate and do not infer dates that
        were never recorded for older subscriptions.
        """
        with self.db() as c:
            row=c.execute("""SELECT s.name,s.expires_at,s.plan_label,
                       a.receipt_start,a.receipt_plan
                FROM subscriptions s LEFT JOIN LATERAL (
                    SELECT created_at,receipt_start,receipt_plan
                    FROM tgsub1_subscription_actions
                    WHERE user_id=s.user_id AND receipt_plan IS NOT NULL
                    AND receipt_expiry IS NOT DISTINCT FROM s.expires_at
                    ORDER BY created_at DESC,action_id DESC LIMIT 1
                ) a ON true WHERE s.user_id=%s""",(uid,)).fetchone()
        if row is None:
            return "Subscription Receipt🧾\n\nNo current subscription found."
        name,expiry,plan,start,receipt_plan=row
        channel="Title unavailable"
        if self.channel_reader:
            try:
                channel=await self.channel_reader(bot)
            except Exception:
                pass  # Do not substitute a made-up title.
        timezone_name="IST" if self.timezone_label=="Asia/Kolkata" else self.timezone_label
        def date(value):
            return f"{self.fmt(value)} {timezone_name}" if value is not None else "Not recorded"
        name=" ".join(str(name or "Not recorded").split())
        channel=" ".join(str(channel).split())
        plan="Lifetime" if expiry is None else (plan or receipt_plan or "Not recorded")
        lines=["Subscription Receipt🧾","",f"Channel: {html.escape(channel)}",
               f"Name: {html.escape(name)}",f"Plan: {html.escape(plan)}",f"Start: {html.escape(date(start))}"]
        lines.append(f"Expiry: {html.escape(date(expiry)) if expiry is not None else 'Never (Lifetime)'}")
        username=getattr(bot,"username",None)
        if username and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{4,31}",username):
            lines.extend(["","Start our official membership bot for subscription details, renewals, reminders and channel updates: "
                          f'<a href="https://t.me/{username}?start=member_updates">Start Winston Bot</a>'])
        return "\n".join(lines)

    async def help(self, update, ctx):
        if private(update):
            await update.message.reply_text("Membership reminders arrive 3 days before expiry. /subscribe opts in to occasional channel announcements. /stop stops both notices and announcements. /reminders re-enables renewal reminders only. Your membership is unchanged.")

    async def subscribe(self,update,ctx):
        if private(update):
            uid=update.effective_user.id
            if self.set_preference(uid,"updates",True):
                await update.message.reply_text("Channel announcements enabled. /stop to unsubscribe.")
            else: await update.message.reply_text("Please /start first.")

    async def reminders(self,update,ctx):
        if private(update):
            if self.set_preference(update.effective_user.id,"renewals",True):
                await update.message.reply_text("Renewal reminders enabled. /stop to unsubscribe.")
            else: await update.message.reply_text("Please /start first.")

    async def stop(self,update,ctx):
        if private(update):
            uid=update.effective_user.id
            with self.db() as c,c.transaction():
                c.execute("SELECT pg_advisory_xact_lock(%s)",(uid,))
                c.execute("""UPDATE tgsub1_private_users SET broadcast_opt_in=false,renewal_opt_in=false,
                    broadcast_declined=true,renewal_declined=true WHERE user_id=%s""",(uid,))
            await update.message.reply_text("Announcements and renewal reminders stopped. Your membership is unchanged.")

    def details(self, uid):
        with self.db() as c:
            row = c.execute("""SELECT expires_at,plan_label FROM subscriptions
                    WHERE user_id=%s""", (uid,)).fetchone()
            if not row:
                recent = c.execute("""SELECT expires_at FROM tgsub1_recent_expired
                      WHERE user_id=%s ORDER BY expires_at DESC LIMIT 1""", (uid,)).fetchone()
                pending = c.execute("""SELECT 1 FROM tgsub1_pending_subscriptions
                       WHERE user_id=%s""", (uid,)).fetchone()
                if pending:
                    return "📋 My Subscription\n\nStatus: Pending approval"
                if recent:
                    return f"📋 My Subscription\n\nStatus: Expired\nExpiry: {self.fmt(recent[0])}"
                return "📋 My Subscription\n\nNo active subscription found."
        expiry, label = row
        if expiry is None:
            return "📋 My Subscription\n\nPlan: Lifetime\nStatus: Active\nExpiry: Never"
        seconds = (expiry-datetime.now(timezone.utc)).total_seconds()
        remaining = max(0, math.ceil(seconds/86400))
        return (f"📋 My Subscription\n\nPlan: {label or 'Timed subscription'}\n"
                f"Status: {'Active' if seconds > 0 else 'Expired'}\n"
                f"Expiry: {self.fmt(expiry)} ({self.timezone_label})\n"
                f"Days remaining: {remaining}")

    async def user_start(self, update, ctx):
        if not private(update):
            return
        uid = update.effective_user.id
        self.register(uid,disclosed=getattr(ctx,"args",[])==["member_updates"])
        name=update.effective_user.first_name or "member"
        await update.message.reply_text(self.welcome(name),
          reply_markup=self.user_menu())
        try:
            if getattr(ctx,"bot",None):
                await ctx.bot.set_my_commands([BotCommand("start","Open membership menu"),
                    BotCommand("mysubscription","View your subscription"),BotCommand("subscribe","Enable announcements"),
                    BotCommand("reminders","Enable renewal reminders"),BotCommand("stop","Stop announcements and reminders"),
                    BotCommand("help","About membership notifications")],scope=BotCommandScopeChat(uid))
        except Exception:
            pass  # Menu remains functional even when command registration fails.

    async def mysubscription(self, update, ctx):
        if private(update):
            uid=update.effective_user.id
            await update.message.reply_text(self.details(uid),reply_markup=self.user_menu())

    async def user_callback(self, update, ctx):
        q=update.callback_query
        if not private(update):
            await q.answer("Private chat only",show_alert=True)
            return
        uid=q.from_user.id
        parts=q.data.split(":")
        markup=self.user_menu()
        if parts[1]=="home" and len(parts)==2:
            text=self.welcome(update.effective_user.first_name)
        elif parts[1]=="details" and len(parts)==2:
            text=self.details(uid)
        elif parts[1]=="expiry" and len(parts)==2:
            text=self.expiry_details(uid)
        elif parts[1]=="receipt" and len(parts)==2:
            text=await self.own_receipt(ctx.bot,uid)
        elif parts[1]=="renew" and len(parts)==2:
            text,markup=await self.renewal_menu(uid,ctx.bot)
        elif len(parts)==3 and parts[1] in ("updates","renewals") and parts[2] in ("0","1"):
            if not self.set_preference(uid,parts[1],parts[2]=="1"):
                await q.answer("Please /start first",show_alert=True)
                return
            label="Channel announcements" if parts[1]=="updates" else "Renewal reminders"
            text=f"{label}: {'ON' if parts[2]=='1' else 'OFF'}\n\nYour membership is unchanged."
        else:
            await q.answer("Invalid action",show_alert=True)
            return
        await q.answer()
        try:
            options={"parse_mode":"HTML","disable_web_page_preview":True} if parts[1]=="receipt" else {}
            await q.edit_message_text(text,reply_markup=markup,**options)
        except BadRequest as e:
            if "message is not modified" not in str(e).lower():
                raise

    def create_job(self, uid, chat_id, message_id):
        new_id=secrets.token_hex(8)
        with self.db() as c,c.transaction():
            job=c.execute("""INSERT INTO tgsub1_broadcast_jobs
                    (job_id,owner_id,source_chat,source_message)
                    VALUES (%s,%s,%s,%s) ON CONFLICT(owner_id,source_chat,source_message)
                    DO NOTHING RETURNING job_id""", (new_id,uid,chat_id,message_id)).fetchone()
            if job:
                c.execute("""INSERT INTO tgsub1_broadcast_deliveries(job_id,user_id)
                      SELECT %s,user_id FROM tgsub1_private_users
                      WHERE broadcast_opt_in AND blocked_at IS NULL AND user_id != ALL(%s::bigint[])""",
                    (new_id,list(self.admin_ids)))
                return new_id
            return c.execute("""SELECT job_id FROM tgsub1_broadcast_jobs
                    WHERE owner_id=%s AND source_chat=%s AND source_message=%s""",
                    (uid,chat_id,message_id)).fetchone()[0]

    def get_job(self, jid, uid):
        with self.db() as c:
            return c.execute("""SELECT source_chat,source_message,status,lease_until,
                       not_before FROM tgsub1_broadcast_jobs WHERE job_id=%s AND owner_id=%s""",
                    (jid,uid)).fetchone()

    def counts(self, jid):
        with self.db() as c:
            counts = dict(c.execute("""SELECT status,count(*) FROM tgsub1_broadcast_deliveries
                                     WHERE job_id=%s GROUP BY status""",(jid,)).fetchall())
        return counts

    def report(self, jid, uid):
        job=self.get_job(jid,uid)
        if not job:
            return "Broadcast not found.",None
        st=job[2]; counts=self.counts(jid); total=sum(counts.values())
        ok=counts.get("sent",0); blocked=counts.get("blocked",0)
        unknown=counts.get("unknown",0); failed=counts.get("failed",0)
        skipped=counts.get("skipped",0); pending=counts.get("pending",0)+counts.get("sending",0)
        if st=="preview":
            rows=[[button("✅ Send",f"bc:send:{jid}")]] if total else []
            rows.append([button("❌ Cancel",f"bc:cancel:{jid}")])
            return f"📢 Broadcast Preview\n\nRecipients: {total}",keyboard(rows)
        if st=="cancelled":
            return "Broadcast cancelled.",None
        title="Broadcast Completed ✓" if not pending else "Broadcast in progress"
        text=(f"{title}\n\nTotal: {total}\n🟢 Successful: {ok}\n🚫 Blocked: {blocked}\n"
              f"🔴 Failed: {failed+unknown}")
        if unknown:
            text+=f"\nUnconfirmed: {unknown} (not retried to avoid duplicates)"
        if skipped:
            text+=f"\nSkipped (opted out): {skipped}"
        if pending:
            text+=f"\nPending: {pending}"
        rows=[]
        if pending:
            rows.append([button("▶ Continue",f"bc:continue:{jid}")])
        elif failed:
            rows.append([button("Retry Failed",f"bc:retry:{jid}")])
        rows.append([button("Main Menu","d:home")])
        return text,keyboard(rows)

    async def broadcast(self, update, ctx):
        if not admin(update,self.admin_ids):
            return
        src=update.message.reply_to_message
        if not src or not any((src.text,src.photo,src.video,src.document,src.audio,
                               src.animation,src.voice,src.video_note,src.sticker)):
            await update.message.reply_text(
                "📢 Broadcast\n\nSend text, photo, video or a file. Reply to it with /broadcast.")
            return
        if src.has_protected_content:
            await update.message.reply_text("Protected content cannot be broadcast.")
            return
        # Only the admin's private chat may source a broadcast.
        uid=update.effective_user.id
        jid=self.create_job(uid,update.effective_chat.id,src.message_id)
        text,markup=self.report(jid,uid)
        await update.message.reply_text(text,reply_to_message_id=src.message_id,reply_markup=markup)

    def lease(self,jid,uid,action):
        with self.db() as c,c.transaction():
            row=c.execute("""SELECT status,lease_until,not_before FROM tgsub1_broadcast_jobs
                  WHERE job_id=%s AND owner_id=%s FOR UPDATE""",(jid,uid)).fetchone()
            if not row:
                return False
            st,lease,not_before=row
            now=datetime.now(timezone.utc)
            if st=="cancelled" or (lease and lease>now) or (not_before and not_before>now):
                return False
            if st=="preview" and action!="send":
                return False
            if st!="preview" and action=="send":
                return False
            if action=="retry":
                if st!="done":
                    return False
                c.execute("""UPDATE tgsub1_broadcast_deliveries SET status='pending'
                        WHERE job_id=%s AND status='failed'""",(jid,))
            elif st=="done":
                return False
            # An abandoned worker might have sent these; never silently retry.
            c.execute("""UPDATE tgsub1_broadcast_deliveries SET status='unknown'
                           WHERE job_id=%s AND status='sending'""",(jid,))
            c.execute("""UPDATE tgsub1_broadcast_jobs SET status='running',
                     lease_until=now()+interval '90 seconds' WHERE job_id=%s""",(jid,))
            return True

    def cancel(self,jid,uid):
        with self.db() as c:
            return bool(c.execute("""UPDATE tgsub1_broadcast_jobs SET status='cancelled'
                  WHERE job_id=%s AND owner_id=%s AND status='preview' RETURNING job_id""",
                  (jid,uid)).fetchone())

    def claim_batch(self,jid):
        with self.db() as c,c.transaction():
            c.execute("""UPDATE tgsub1_broadcast_deliveries d SET status='skipped'
                WHERE d.job_id=%s AND d.status='pending' AND NOT EXISTS
                (SELECT 1 FROM tgsub1_private_users p WHERE p.user_id=d.user_id
                 AND p.broadcast_opt_in AND p.blocked_at IS NULL)""",(jid,))
            return [r[0] for r in c.execute("""UPDATE tgsub1_broadcast_deliveries
               SET status='sending' WHERE (job_id,user_id) IN
               (SELECT job_id,user_id FROM tgsub1_broadcast_deliveries
                WHERE job_id=%s AND status='pending' ORDER BY user_id LIMIT 8 FOR UPDATE SKIP LOCKED)
               RETURNING user_id""",(jid,)).fetchall()]

    def mark_blocked(self,c,uid):
        c.execute("""UPDATE tgsub1_private_users SET blocked_at=now(),
             broadcast_opt_in=false,renewal_opt_in=false WHERE user_id=%s""",(uid,))

    def finish_delivery(self,jid,uid,status):
        with self.db() as c,c.transaction():
            c.execute("""UPDATE tgsub1_broadcast_deliveries SET status=%s
               WHERE job_id=%s AND user_id=%s AND status='sending'""",(status,jid,uid))
            if status=="blocked":
                self.mark_blocked(c,uid)

    async def copy_one(self,bot,jid,chat_id,message_id,uid):
        try:
            # Preference might change between snapshot/claim; serialize this copy
            # with an opt-out so a user never receives a newly initiated send after it.
            with self.db() as c,c.transaction():
                c.execute("SELECT pg_advisory_xact_lock(%s)",(uid,))
                ok=c.execute("""SELECT 1 FROM tgsub1_private_users WHERE user_id=%s
                      AND broadcast_opt_in AND blocked_at IS NULL""",(uid,)).fetchone()
                if not ok:
                    result,delay="skipped",0
                else:
                    try:
                        await asyncio.wait_for(bot.copy_message(
                            chat_id=uid,from_chat_id=chat_id,message_id=message_id),timeout=6)
                        result,delay="sent",0
                    except Exception as e:
                        result=classify_error(e)
                        delay=float(e.retry_after.total_seconds() if hasattr(e.retry_after,"total_seconds")
                                    else e.retry_after) if isinstance(e,RetryAfter) else 0
                if result=="blocked":
                    self.mark_blocked(c,uid)
        except Exception:
            # Do not expose payloads, IDs or exception strings to logs.
            result,delay="unknown",0
        self.finish_delivery(jid,uid,result)
        return delay

    def release(self,jid,delay):
        with self.db() as c,c.transaction():
            pending=c.execute("""SELECT 1 FROM tgsub1_broadcast_deliveries
                       WHERE job_id=%s AND status IN ('pending','sending') LIMIT 1""",(jid,)).fetchone()
            c.execute("""UPDATE tgsub1_broadcast_jobs SET status=%s,lease_until=NULL,
                  not_before=CASE WHEN %s::int>0 THEN now()+make_interval(secs=>%s) ELSE NULL END
                  WHERE job_id=%s""",("running" if pending else "done",math.ceil(delay),math.ceil(delay),jid))

    async def run_batch(self,bot,jid,chat_id,message_id,budget=16):
        deadline=time.monotonic()+budget
        delay=0
        try:
            while time.monotonic()+6<deadline:
                batch=self.claim_batch(jid)
                if not batch:
                    break
                results=await asyncio.gather(*(self.copy_one(bot,jid,chat_id,message_id,uid)
                                               for uid in batch),return_exceptions=True)
                # A database error after an attempted copy leaves a claimed row
                # unknown; no duplicate is sent after lease recovery.
                for uid,result in zip(batch,results):
                    if isinstance(result,BaseException):
                        self.finish_delivery(jid,uid,"unknown")
                    else:
                        delay=max(delay,result)
                if delay:
                    break
                await asyncio.sleep(.5) # <=16 initiated copies/sec
        finally:
            self.release(jid,delay)
        return delay

    async def broadcast_callback(self,update,ctx):
        q=update.callback_query
        if not admin(update,self.admin_ids):
            await q.answer("Not allowed",show_alert=True)
            return
        _,action,jid=q.data.split(":")
        uid=q.from_user.id
        job=self.get_job(jid,uid)
        if not job:
            await q.answer("Broadcast not found",show_alert=True)
            return
        if action=="cancel":
            self.cancel(jid,uid)
            await q.answer()
        elif action in ("send","continue","retry"):
            if not self.lease(jid,uid,action):
                await q.answer("Already handled, running, or rate limited",show_alert=True)
                return
            await q.answer("Broadcast started")
            try:
                await q.edit_message_text("Broadcast in progress…")
            except Exception:
                pass
            delay=await self.run_batch(ctx.bot,jid,job[0],job[1])
        else:
            await q.answer("Invalid action",show_alert=True)
            return
        text,markup=self.report(jid,uid)
        try:
            await q.edit_message_text(text,reply_markup=markup)
        except BadRequest as e:
            if "message is not modified" not in str(e).lower():
                await q.message.reply_text(text,reply_markup=markup)

    def contact(self):
        with self.db() as c:
            row=c.execute("""SELECT value FROM tgsub1_member_settings
                               WHERE key='renewal_contact'""").fetchone()
        value=row[0] if row else os.environ.get("RENEWAL_CONTACT_USERNAME","").lstrip("@")
        return value if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{4,31}",value) else None

    async def set_contact(self,update,ctx):
        if not admin(update,self.admin_ids):
            return
        name=ctx.args[0].lstrip("@") if len(ctx.args)==1 else ""
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{4,31}",name):
            await update.message.reply_text(
                 "Set your own personal Telegram username using /renewalcontact @yourusername.")
            return
        with self.db() as c:
            c.execute("""INSERT INTO tgsub1_member_settings(key,value)
                          VALUES ('renewal_contact',%s)
                          ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value""",(name,))
        await update.message.reply_text("Renewal contact saved. The button opens your Telegram chat.")

    def renewal_candidates(self):
        with self.db() as c:
            return c.execute("""SELECT s.user_id,s.expires_at FROM subscriptions s
                   JOIN tgsub1_private_users p ON p.user_id=s.user_id
                   WHERE p.renewal_opt_in AND p.blocked_at IS NULL AND s.expires_at>now()
                   AND s.expires_at<=now()+interval '3 days'
                   AND NOT EXISTS (SELECT 1 FROM tgsub1_renewal_notices r
                      WHERE r.user_id=s.user_id AND r.expires_at=s.expires_at
                      AND r.status!='retry')
                   ORDER BY s.expires_at,s.user_id""").fetchall()

    async def notice_one(self,bot,uid,expiry,channel,contact):
        # Transaction-level lock is compatible with Neon transaction pooling.
        # Keep it until the send finishes so an opt-out/renewal cannot race.
        # Separately commit a durable claim before any send; a timeout or
        # transaction rollback cannot cause a duplicate reminder.
        with self.db() as c,c.transaction():
            c.execute("SELECT pg_advisory_xact_lock(%s)",(uid,))
            with self.db() as claim_conn:
                claimed=claim_conn.execute("""INSERT INTO tgsub1_renewal_notices(user_id,expires_at,status)
                    SELECT s.user_id,s.expires_at,'claimed' FROM subscriptions s
                    JOIN tgsub1_private_users p ON p.user_id=s.user_id
                    WHERE s.user_id=%s AND s.expires_at=%s AND s.expires_at>now()
                    AND s.expires_at<=now()+interval '3 days' AND p.renewal_opt_in
                    AND p.blocked_at IS NULL
                    ON CONFLICT(user_id,expires_at) DO UPDATE SET status='claimed'
                    WHERE tgsub1_renewal_notices.status='retry' RETURNING user_id""",
                    (uid,expiry)).fetchone()
            if not claimed:
                return False,0
            name,plan=c.execute("""SELECT name,plan_label FROM subscriptions WHERE user_id=%s""",(uid,)).fetchone()
            msg=self.renewal_text(name,expiry,channel)
            if plan:
                msg=msg.replace("Expiry:",f"Plan: {plan}\nExpiry:",1)
            markup=(keyboard([[InlineKeyboardButton("Contact Admin",
                   url=self.contact_url(contact,self.renewal_draft(channel,expiry,plan)))]])
                   if contact else None)
            delay=0
            try:
                await asyncio.wait_for(bot.send_message(uid,msg,reply_markup=markup),timeout=6)
                st="sent"
            except Exception as e:
                st=classify_error(e)
                if st=="pending":
                    st="retry"
                    delay=float(e.retry_after.total_seconds() if hasattr(e.retry_after,"total_seconds")
                                else e.retry_after)
                if st=="blocked":
                    self.mark_blocked(c,uid)
            c.execute("""UPDATE tgsub1_renewal_notices SET status=%s
              WHERE user_id=%s AND expires_at=%s""",(st,uid,expiry))
            return st=="sent",delay

    async def send_renewal_notices(self,bot,channel,budget=24):
        contact=self.contact()
        rows=self.renewal_candidates()
        deadline=time.monotonic()+budget
        sent=0
        for offset in range(0,len(rows),8):
            if time.monotonic()+6>=deadline:
                break
            res=await asyncio.gather(*(self.notice_one(bot,uid,expiry,channel,contact)
                          for uid,expiry in rows[offset:offset+8]),return_exceptions=True)
            paused=False
            for x in res:
                if isinstance(x,BaseException):
                    continue
                sent+=int(x[0])
                paused=paused or x[1]>0
            if paused:
                break
            await asyncio.sleep(.5)
        return sent
