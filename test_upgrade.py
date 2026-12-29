"""Local integration tests: real disposable Postgres, mocked Telegram network."""

import asyncio
import io
import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import unquote

import psycopg
import pytest

os.environ.update(
    BOT_TOKEN="12345:TEST_TOKEN_ONLY",
    CHANNEL_ID="-1001234567890",
    DATABASE_URL="postgresql://unused",
    ADMIN_IDS="42",
    WEBHOOK_SECRET="test-secret",
    CRON_SECRET="test-cron-secret",
    TZ_NAME="Asia/Kolkata",
    RENEWAL_CONTACT_USERNAME="ExampleOwner",
)
from api import _shared as bot  # noqa: E402
from api import index, webhook, cron  # noqa: E402


@pytest.fixture(scope="session")
def database(tmp_path_factory):
    # Only a locally hosted, explicitly named disposable CI database is accepted.
    supplied = os.environ.get("TEST_DATABASE_URL")
    server = None
    if supplied:
        cfg = psycopg.conninfo.conninfo_to_dict(supplied)
        assert (
            cfg.get("host") in ("localhost", "127.0.0.1")
            and cfg.get("dbname") == "bot_test"
        )
        uri = supplied
    else:
        import pgserver

        server = pgserver.get_server(
            tmp_path_factory.mktemp("postgres"), cleanup_mode="stop"
        )
        uri = server.get_uri()
    bot.DATABASE_URL = uri
    bot._ready = False
    yield uri
    if server is not None:
        server.cleanup()


@pytest.fixture
def clean(database):
    with bot.db() as conn:
        conn.execute(
            "TRUNCATE subscriptions,tgsub1_pending_subscriptions,tgsub1_subscription_actions,tgsub1_removal_requests,tgsub1_subscription_backups,tgsub1_recent_expired,tgsub1_private_users,tgsub1_broadcast_deliveries,tgsub1_broadcast_jobs,tgsub1_renewal_notices,tgsub1_member_settings"
        )


def test_admin_menu_and_private_chat_guard():
    labels = [b.text for row in bot.menu().inline_keyboard for b in row]
    assert any("Pending" in b for b in labels)
    assert any("Backups" in b for b in labels)
    assert all(
        len(b.callback_data.encode()) <= 64
        for row in bot.menu().inline_keyboard
        for b in row
    )
    assert bot.is_admin(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=42),
            effective_chat=SimpleNamespace(type="private"),
        )
    )
    assert not bot.is_admin(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=42),
            effective_chat=SimpleNamespace(type="group"),
        )
    )
    assert not bot.is_admin(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=43),
            effective_chat=SimpleNamespace(type="private"),
        )
    )


@pytest.mark.usefixtures("clean")
def test_pending_and_reminder():
    token, notified, pending = bot.record_pending(101, "Fresh member")
    assert pending and not notified and token.startswith("j")
    same, _, _ = bot.record_pending(101, "Fresh member")
    assert same == token and bot.pending_count() == 1
    fake = SimpleNamespace(send_message=AsyncMock())
    assert asyncio.run(bot.send_pending_reminder(fake)) == 1
    fake.send_message.assert_awaited_once()
    assert "1 channel member" in fake.send_message.call_args.args[1]
    assert bot.stats()[0] == 0 and "Total: 0" in bot.dashboard_text()
    bot.pending_notified(101, token)
    assert bot.record_pending(101, "Fresh member")[1]
    bot.clear_pending(101)
    assert bot.pending_count() == 0
    assert not bot.apply_plan(101, "Fresh member", "M1", token)[0]


@pytest.mark.usefixtures("clean")
def test_duplicate_approval_is_atomic():
    token, _, _ = bot.record_pending(102, "Example subscriber")
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(
                lambda _: bot.apply_plan(102, "Example subscriber", "M1", token),
                range(2),
            )
        )
    assert sum(r[0] for r in results) == 1
    assert results[0][1] == results[1][1]
    assert bot.pending_count() == 0 and bot.stats()[0] == 1
    first = bot.get_row(102)[1]
    assert not bot.apply_plan(102, "Example subscriber", "M6", token)[0]
    assert bot.get_row(102)[1] == first
    assert bot.apply_plan(102, "Example subscriber", "M1", bot.new_action())[1] > first


@pytest.mark.usefixtures("clean")
def test_lifetime_never_downgraded_and_plan_validation():
    bot.apply_plan(103, "Lifetime member", "L", bot.new_action())
    assert bot.apply_plan(103, "Lifetime member", "M1", bot.new_action())[1] is None
    assert bot.get_row(103)[1] is None
    for bad in ("M0", "-10", "0", "M9999", "blah"):
        with pytest.raises(ValueError):
            bot.parse_plan(bad)


@pytest.mark.usefixtures("clean")
def test_removal_requires_confirmation_and_invalidates_if_renewed():
    bot.apply_plan(104, "Member", "M1", bot.new_action())
    first = bot.request_removal(104)
    tg = SimpleNamespace(ban_chat_member=AsyncMock(), unban_chat_member=AsyncMock())
    assert not asyncio.run(bot.confirm_removal(tg, 104, "invalid"))
    bot.apply_plan(104, "Member", "M1", bot.new_action())
    assert not asyncio.run(bot.confirm_removal(tg, 104, first))
    tg.ban_chat_member.assert_not_awaited()
    second = bot.request_removal(104)
    assert asyncio.run(bot.confirm_removal(tg, 104, second))
    assert not asyncio.run(bot.confirm_removal(tg, 104, second))
    tg.ban_chat_member.assert_awaited_once_with(bot.CHANNEL_ID, 104)
    assert bot.get_row(104) is None


@pytest.mark.usefixtures("clean")
def test_cron_rechecks_expiry_and_keeps_lifetime():
    tg = SimpleNamespace(ban_chat_member=AsyncMock(), unban_chat_member=AsyncMock())
    bot.apply_plan(105, "Member", "M1", bot.new_action())
    bot.apply_plan(106, "Lifetime", "L", bot.new_action())
    assert not asyncio.run(bot.remove_if_expired(tg, 105))
    assert not asyncio.run(bot.remove_if_expired(tg, 106))
    with bot.db() as c:
        c.execute(
            "UPDATE subscriptions SET expires_at=now()-interval '1 day' WHERE user_id=105"
        )
    assert asyncio.run(bot.remove_if_expired(tg, 105))
    assert bot.get_row(105) is None and bot.get_row(106)


@pytest.mark.usefixtures("clean")
def test_snapshot_is_daily_and_before_removal():
    bot.apply_plan(107, "Member", "M1", bot.new_action())
    bot.record_pending(108, "Pending")
    bot.backup_daily()
    date, snapshot = bot.latest_backup()
    assert len(snapshot["subscriptions"]) == 1 and len(snapshot["pending"]) == 1
    bot.apply_plan(109, "Another", "L", bot.new_action())
    bot.backup_daily()
    assert bot.latest_backup() == (date, snapshot)
    assert bot.csv_safe("=1+1") == "'=1+1"


@pytest.mark.usefixtures("clean")
def test_pagination_out_of_range_and_member_details():
    bot.apply_plan(110, "Member", "M1", bot.new_action())
    assert bot.users_page(999)[0][0][0] == 110
    message = SimpleNamespace(reply_text=AsyncMock(), edit_text=AsyncMock())
    asyncio.run(bot.send_list_page(message, 999))
    assert "Page 1/1" in message.reply_text.call_args.args[0]
    asyncio.run(bot.show_subscriber(message, 110))
    assert "Plan: 1 month" in message.reply_text.call_args.args[0]


def make_handler(secret="test-secret", body=b'{"update_id": 1}'):
    request = index.handler.__new__(index.handler)
    request.path = "/api/webhook"
    request.headers = {
        "X-Telegram-Bot-Api-Secret-Token": secret,
        "Content-Length": str(len(body)),
    }
    request.rfile = io.BytesIO(body)
    request._reply = Mock()
    return request


def test_webhook_returns_failure_for_retry_and_alerts(monkeypatch):
    monkeypatch.setattr(
        index, "process", AsyncMock(side_effect=RuntimeError("sensitive details"))
    )
    alert = AsyncMock()
    monkeypatch.setattr(index, "report_failure", alert)
    handler = make_handler()
    handler.do_POST()
    handler._reply.assert_called_once_with(503)
    alert.assert_awaited_once()
    handler = make_handler("wrong")
    handler.do_POST()
    handler._reply.assert_called_once_with(403)
    handler = make_handler(body=b"not JSON")
    handler.do_POST()
    handler._reply.assert_called_once_with(400)
    monkeypatch.setattr(index, "WEBHOOK_SECRET", "")
    handler = make_handler("")
    handler.do_POST()
    handler._reply.assert_called_once_with(403)


def test_ptb_handler_errors_propagate(monkeypatch):
    async def fake_update(_):
        app.bot_data["processing_errors"] = [ValueError("test")]

    app = SimpleNamespace(
        initialize=AsyncMock(),
        shutdown=AsyncMock(),
        process_update=fake_update,
        bot=Mock(),
        bot_data={},
    )
    monkeypatch.setattr(webhook, "build_app", lambda: app)
    monkeypatch.setattr(webhook.Update, "de_json", lambda data, b: object())
    with pytest.raises(ValueError):
        asyncio.run(webhook.process({"update_id": 1}))
    app.shutdown.assert_awaited_once()


def test_preview_cannot_run_cron_or_reset_webhook(monkeypatch):
    monkeypatch.setenv("VERCEL_ENV", "preview")
    for path in ("/api/cron", "/api/setup?key=test-secret"):
        req = make_handler()
        req.path = path
        req.headers["Authorization"] = "Bearer test-cron-secret"
        req.do_GET()
        assert req._reply.call_args.args[0] == (404 if "/api/setup" in path else 403)


def test_app_registers_expected_callbacks():
    app = bot.build_app()
    patterns = [h.pattern for h in app.handlers[0] if getattr(h, "pattern", None)]
    for tag in ("d:home", "n:0", "u:1", "x:1:abc", "s:1:M1:abc", "p:0", "r:1", "k:1"):
        assert any(p.match(tag) for p in patterns), tag


def test_plan_menu_has_only_requested_buttons():
    buttons = [b for row in bot.plan_buttons(123, "abc").inline_keyboard for b in row]
    assert [b.text for b in buttons] == [
        "1 Month", "3 Months", "6 Months", "Lifetime", "Remove now"
    ]
    assert buttons[-1].callback_data == "k:123:abc"


@pytest.mark.usefixtures("clean")
def test_remove_now_one_tap_is_idempotent():
    bot.apply_plan(201, "Member", "M1", bot.new_action())
    tg = SimpleNamespace(ban_chat_member=AsyncMock(), unban_chat_member=AsyncMock())
    message = SimpleNamespace(chat_id=42, message_id=12, edit_text=AsyncMock())
    q = SimpleNamespace(data="k:201:abc", answer=AsyncMock(), message=message)
    update = SimpleNamespace(callback_query=q, effective_user=SimpleNamespace(id=42),
                             effective_chat=SimpleNamespace(type="private"))
    ctx = SimpleNamespace(bot=tg)
    asyncio.run(bot.on_button(update, ctx))
    tg.ban_chat_member.assert_awaited_once_with(bot.CHANNEL_ID, 201)
    assert bot.get_row(201) is None
    assert "Removed member" in message.edit_text.call_args.args[0]
    assert message.edit_text.call_args.kwargs["reply_markup"] is None
    bot.apply_plan(201, "Member", "M1", bot.new_action())
    asyncio.run(bot.on_button(update, ctx))
    tg.ban_chat_member.assert_awaited_once()
    assert bot.get_row(201) is not None


@pytest.mark.usefixtures("clean")
def test_approval_uses_stored_member_name_without_telegram_lookup():
    token, _, _ = bot.record_pending(202, "New Member (@new_member)")
    message = SimpleNamespace(chat_id=42, message_id=13, edit_text=AsyncMock())
    q = SimpleNamespace(data=f"s:202:M1:{token}", answer=AsyncMock(), message=message)
    update = SimpleNamespace(callback_query=q, effective_user=SimpleNamespace(id=42),
                             effective_chat=SimpleNamespace(type="private"))
    tg = SimpleNamespace(get_chat_member=AsyncMock())
    asyncio.run(bot.on_button(update, SimpleNamespace(bot=tg)))
    tg.get_chat_member.assert_not_awaited()
    assert bot.get_row(202)[0] == "New Member (@new_member)"
    assert "Saved:" in message.edit_text.call_args.args[0]


def test_expired_callback_ack_does_not_drop_action():
    from telegram.error import BadRequest
    q = SimpleNamespace(answer=AsyncMock(side_effect=BadRequest("Query is too old and response timeout expired or query ID is invalid")))
    asyncio.run(bot.answer_callback(q))


def test_cached_bot_identity_no_additional_network(monkeypatch):
    from telegram import User
    b = bot.CachedIdentityBot(bot.BOT_TOKEN)
    identity = User(12345,"Test bot",True,username="example_bot")
    monkeypatch.setattr(bot,"_bot_identity",(bot.BOT_TOKEN,bot.time.monotonic(),identity.to_dict()))
    assert asyncio.run(b.get_me()).id == 12345
    assert b.bot.username == "example_bot"


@pytest.mark.usefixtures("clean")
def test_receipt_prepares_dates_never_dms_subscriber(monkeypatch):
    monkeypatch.setattr(bot,"_channel_title",None)
    action=bot.new_action()
    bot.apply_plan(301,"Member","M1",action)
    tg=SimpleNamespace(username="example_bot",get_chat=AsyncMock(return_value=SimpleNamespace(title="Example channel")),send_message=AsyncMock())
    outcome,text,name=asyncio.run(bot.prepare_receipt(tg,301,action))
    assert outcome=="ready"
    assert "Example channel" in text and "Activated:" not in text and "Start:" in text and "Expiry:" in text
    tg.send_message.assert_not_awaited()
    assert "https://t.me/example_bot" in text and "Thank you for subscribing!" not in text
    assert "Start our official membership bot for subscription details, renewals, reminders and channel updates: " in text
    assert '<a href="https://t.me/example_bot?start=member_updates">Start Winston Bot</a>' in bot.receipt_html(text)
    assert any(x.url == "tg://user?id=301" for row in bot.receipt_buttons(301,name,text).inline_keyboard for x in row)
    compact=bot.receipt_buttons(301,name,text).inline_keyboard[0][0]
    assert compact.text=="Copy Compact Receipt"
    copied=compact.to_dict()["copy_text"]["text"]
    assert len(copied)<=256 and all(k in copied for k in ("Channel","Name","Plan","Start","Expiry","https://t.me/example_bot?start=member_updates","announcements"))
    assert bot.receipt_buttons(301,name,"Exact short receipt").inline_keyboard[0][0].to_dict()["copy_text"]["text"]=="Exact short receipt"
    huge=text.replace("Example channel","X"*300)
    huge_buttons=bot.receipt_buttons(301,name,huge,manual_callback="y:301:"+action).inline_keyboard
    assert not any("copy_text" in b.to_dict() for row in huge_buttons for b in row)
    assert huge_buttons[0][0].text=="Show plain-text receipt"
    bot.apply_plan(301,"Member","M1",bot.new_action())
    assert asyncio.run(bot.prepare_receipt(tg,301,action))[0]=="changed"
    tg.send_message.assert_not_awaited()


def test_legacy_migration_preserves_all_470_existing_rows(database,monkeypatch):
    # Real local disposable PostgreSQL fixture only; no production access.
    schema = "legacy_upgrade_safety_test"
    with psycopg.connect(database,autocommit=True) as c:
        c.execute(f"CREATE SCHEMA {schema}")
    uri=psycopg.conninfo.make_conninfo(database,options=f"-csearch_path={schema}")
    with psycopg.connect(uri,autocommit=True) as c:
        c.execute("CREATE TABLE subscriptions (user_id BIGINT PRIMARY KEY,name TEXT,expires_at TIMESTAMPTZ)")
        for n in range(1,471):
            exp=None if n%4==0 else datetime(2027,1,1,tzinfo=timezone.utc)+timedelta(days=n%30)
            c.execute("INSERT INTO subscriptions VALUES (%s,%s,%s)",(n,f"Synthetic member {n}",exp))
        before=c.execute("SELECT user_id,name,expires_at FROM subscriptions ORDER BY user_id").fetchall()
    monkeypatch.setattr(bot,"DATABASE_URL",uri)
    monkeypatch.setattr(bot,"_ready",False)
    with bot.db() as c:
        after=c.execute("SELECT user_id,name,expires_at FROM subscriptions ORDER BY user_id").fetchall()
    assert len(before)==470 and after==before
    assert bot.stats()[0]==470
    assert bot.stats()[1]==117
    bot.backup_daily()
    _,snapshot=bot.latest_backup()
    assert len(snapshot["subscriptions"])==470
    with bot.db() as c:
        assert c.execute("SELECT user_id,name,expires_at FROM subscriptions ORDER BY user_id").fetchall()==before


@pytest.mark.usefixtures("clean")
def test_existing_active_member_rejoins_without_changing_subscription():
    bot.apply_plan(401,"Returning member","M1",bot.new_action())
    before=bot.get_row(401)
    member=SimpleNamespace(is_bot=False,id=401,full_name="Returning member",username=None)
    cm=SimpleNamespace(chat=SimpleNamespace(id=bot.CHANNEL_ID),
        old_chat_member=SimpleNamespace(status="left"),
        new_chat_member=SimpleNamespace(status="member",user=member))
    tg=SimpleNamespace(send_message=AsyncMock())
    asyncio.run(bot.on_join(SimpleNamespace(chat_member=cm,update_id=123),SimpleNamespace(bot=tg)))
    tg.send_message.assert_awaited_once()
    assert "Existing subscriber rejoined" in tg.send_message.call_args.args[1]
    assert bot.get_row(401)==before
    assert bot.pending_count()==0


def test_renewal_reminder_is_english_and_has_channel_expiry():
    exp=datetime.now(timezone.utc)+timedelta(days=3)
    text=bot.renewal_text("Example (@example) ", exp, "Example Channel")
    assert "Example Channel" in text and "due to expire" in text and bot.fmt(exp) in text
    assert "has expired" in bot.renewal_text("Example",datetime.now(timezone.utc)-timedelta(days=1),"Example Channel")


def test_admin_commands_are_scoped_not_public(monkeypatch):
    monkeypatch.setattr(bot,"_command_menu_cache",{})
    tg=SimpleNamespace(set_my_commands=AsyncMock())
    asyncio.run(bot.ensure_command_menu(tg,42))
    calls=tg.set_my_commands.await_args_list
    admin=next(c for c in calls if getattr(c.kwargs["scope"],"chat_id",None)==42)
    public=next(c for c in calls if c.kwargs["scope"].type=="default")
    assert "revoke" in [x.command for x in admin.args[0]]
    assert [x.command for x in public.args[0]]==["start","mysubscription"]


def test_expiring_review_prepares_reminder_not_plan_actions(monkeypatch):
    expiry=datetime.now(timezone.utc)+timedelta(days=2)
    monkeypatch.setattr(bot,"get_row",lambda uid:("Member (@member)",expiry))
    monkeypatch.setattr(bot,"expiring_soon",lambda days:[(123,"Member (@member)",expiry)])
    monkeypatch.setattr(bot,"_channel_title",None)
    tg=SimpleNamespace(get_chat=AsyncMock(return_value=SimpleNamespace(title="First Channel")),send_message=AsyncMock())
    msg=SimpleNamespace(edit_text=AsyncMock())
    q=SimpleNamespace(data="d:expiring",answer=AsyncMock(),message=msg)
    update=SimpleNamespace(callback_query=q,effective_user=SimpleNamespace(id=42),effective_chat=SimpleNamespace(type="private"))
    ctx=SimpleNamespace(bot=tg)
    asyncio.run(bot.on_button(update,ctx))
    buttons=[b for row in msg.edit_text.call_args.kwargs["reply_markup"].inline_keyboard for b in row]
    assert buttons[0].callback_data=="w:123" and buttons[-1].callback_data=="d:home"
    q.data="w:123"
    asyncio.run(bot.on_button(update,ctx))
    args=msg.edit_text.call_args
    assert "First Channel" in args.args[0] and "due to expire" in args.args[0]
    buttons=[b for row in args.kwargs["reply_markup"].inline_keyboard for b in row]
    assert buttons[-1].text=="🏠 Menu" and buttons[-1].callback_data=="d:home"
    assert any(b.text=="Copy reminder" for b in buttons)
    assert not any(b.callback_data and b.callback_data.startswith(("s:","k:")) for b in buttons)
    tg.send_message.assert_not_awaited()


def test_recent_expired_history_only_successful_expiry_removals(clean):
    tg = AsyncMock()
    with bot.db() as c:
        c.execute("TRUNCATE tgsub1_recent_expired")
        c.execute("""INSERT INTO subscriptions(user_id,name,expires_at) VALUES
                     (321,'Recent expiry',now()-interval '2 days'),
                     (322,'Failed expiry',now()-interval '3 days'),
                     (323,'Too old',now()-interval '8 days'),
                     (324,'Active',now()+interval '1 day')""")
    assert asyncio.run(bot.remove_if_expired(tg,321))
    assert not asyncio.run(bot.remove_if_expired(tg,321))
    failing_tg = AsyncMock()
    failing_tg.ban_chat_member.side_effect = RuntimeError("Telegram test failure")
    with pytest.raises(RuntimeError):
        asyncio.run(bot.remove_if_expired(failing_tg,322))
    assert bot.get_row(322) is not None
    assert asyncio.run(bot.remove_if_expired(tg,323))
    assert not asyncio.run(bot.remove_if_expired(tg,324))
    rows,total,page = bot.recent_expired_page(0)
    assert total == 1 and page == 0
    assert rows[0][:2] == (321,"Recent expiry")
    assert bot.get_row(324) is not None
    with bot.db() as c:
        c.execute("""INSERT INTO tgsub1_recent_expired(user_id,name,expires_at)
                     VALUES (325,'Old history',now()-interval '8 days')""")
    assert bot.recent_expired_page(0)[1] == 1
    bot.backup_daily()
    with bot.db() as c:
        assert c.execute("SELECT user_id FROM tgsub1_recent_expired ORDER BY user_id").fetchall() == [(321,)]
    assert any("Recently expired" in b.text for row in bot.menu().inline_keyboard for b in row)


def test_recent_expired_admin_list_read_only(clean):
    with bot.db() as c:
        c.execute("""INSERT INTO tgsub1_recent_expired(user_id,name,expires_at)
                     SELECT x,'Example '||x,now()-interval '1 day'
                     FROM generate_series(1,10) x""")
    msg = SimpleNamespace(edit_text=AsyncMock())
    q = SimpleNamespace(data="d:recent_expired:0",answer=AsyncMock(),message=msg)
    update = SimpleNamespace(callback_query=q,effective_user=SimpleNamespace(id=42),
        effective_chat=SimpleNamespace(type="private"))
    tg = AsyncMock()
    asyncio.run(bot.on_button(update,SimpleNamespace(bot=tg)))
    args = msg.edit_text.call_args
    assert "Recently expired (7 days)" in args.args[0] and "Example 1 —" in args.args[0]
    buttons = [b for row in args.kwargs["reply_markup"].inline_keyboard for b in row]
    assert [b.callback_data for b in buttons]==["d:recent_expired:1","d:home"]
    q.data = "d:recent_expired:1"
    asyncio.run(bot.on_button(update,SimpleNamespace(bot=tg)))
    args = msg.edit_text.call_args
    assert "Example 9 —" in args.args[0] and "Example 1 —" not in args.args[0]
    update.effective_user.id=43
    msg.edit_text.reset_mock()
    asyncio.run(bot.on_button(update,SimpleNamespace(bot=tg)))
    msg.edit_text.assert_not_called()
    tg.send_message.assert_not_called()


@pytest.mark.usefixtures("clean")
def test_member_opt_in_is_private_and_independent():
    from api._member_messaging import private
    mm=bot.member_messaging
    bot.apply_plan(500,"Old member","M1",bot.new_action())
    assert mm.preferences(500) is None
    assert not mm.set_preference(500,"updates",True)
    assert not private(SimpleNamespace(effective_user=SimpleNamespace(id=500),
                    effective_chat=SimpleNamespace(type="group",id=500)))
    mm.register(500)
    assert mm.preferences(500)==(False,True)
    assert mm.set_preference(500,"updates",True)
    assert mm.preferences(500)==(True,True)
    assert mm.set_preference(500,"renewals",True)
    assert mm.preferences(500)==(True,True)
    mm.register(500)
    assert mm.preferences(500)==(True,True)
    assert "Plan: 1 month" in mm.details(500) and "Status: Active" in mm.details(500)
    assert "No active subscription" in mm.details(501)
    bot.apply_plan(501,"Lifetime","L",bot.new_action())
    assert "Lifetime" in mm.details(501) and "Never" in mm.details(501)
    assert mm.set_preference(500,"updates",False)
    assert mm.preferences(500)==(False,True)


@pytest.mark.usefixtures("clean")
def test_broadcast_no_delivery_before_confirmation_and_retry_no_duplicates():
    from telegram.error import Forbidden, BadRequest, TimedOut
    mm=bot.member_messaging
    for uid in (100,101,102,103,104,42,999):
        mm.register(uid)
    for uid in (100,101,102,103,104,42):
        mm.set_preference(uid,"updates",True)
    # Active subscription and join records alone never enter the audience.
    bot.apply_plan(888,"Old member","M1",bot.new_action())
    bot.record_pending(887,"Join only")
    jid=mm.create_job(42,42,700)
    assert mm.create_job(42,42,700)==jid
    assert mm.counts(jid)=={"pending":5}
    assert mm.get_job(jid,43) is None
    assert not mm.lease(jid,42,"continue")
    assert not mm.lease(jid,43,"send")
    assert mm.lease(jid,42,"send")
    assert not mm.lease(jid,42,"send")
    mm.set_preference(104,"updates",False)
    async def copy_message(chat_id,**kw):
        if chat_id==101: raise Forbidden("Forbidden: bot was blocked by the user")
        if chat_id==102: raise BadRequest("Bad Request: chat not found")
        if chat_id==103: raise TimedOut("Timeout")
    tg=SimpleNamespace(copy_message=AsyncMock(side_effect=copy_message))
    asyncio.run(mm.run_batch(tg,jid,42,700,budget=8))
    assert mm.counts(jid)=={"sent":1,"blocked":1,"failed":1,"unknown":1,"skipped":1}
    assert mm.preferences(101)==(False,False)
    assert "Successful: 1" in mm.report(jid,42)[0]
    assert "Unconfirmed: 1" in mm.report(jid,42)[0]
    assert mm.lease(jid,42,"retry")
    tg.copy_message=AsyncMock()
    asyncio.run(mm.run_batch(tg,jid,42,700,budget=8))
    tg.copy_message.assert_awaited_once()
    assert tg.copy_message.call_args.kwargs["chat_id"]==102
    assert mm.counts(jid)=={"sent":2,"blocked":1,"unknown":1,"skipped":1}
    assert not mm.lease(jid,42,"continue")


@pytest.mark.usefixtures("clean")
def test_broadcast_abandoned_claim_is_never_retried_and_rate_limit_is_pending():
    from telegram.error import RetryAfter
    mm=bot.member_messaging
    for uid in (100,101):
        mm.register(uid); mm.set_preference(uid,"updates",True)
    jid=mm.create_job(42,42,800)
    assert mm.cancel(jid,42)
    assert not mm.lease(jid,42,"send")
    jid=mm.create_job(42,42,801)
    assert mm.lease(jid,42,"send")
    assert set(mm.claim_batch(jid))=={100,101}
    with bot.db() as c:
        c.execute("UPDATE tgsub1_broadcast_jobs SET lease_until=now()-interval '1 second' WHERE job_id=%s",(jid,))
    assert mm.lease(jid,42,"continue")
    assert mm.counts(jid)=={"unknown":2}
    mm.release(jid,0)
    jid=mm.create_job(42,42,802)
    assert mm.lease(jid,42,"send")
    tg=SimpleNamespace(copy_message=AsyncMock(side_effect=RetryAfter(15)))
    assert asyncio.run(mm.run_batch(tg,jid,42,802,budget=8))==15
    assert mm.counts(jid)=={"pending":2}
    assert not mm.lease(jid,42,"continue")


@pytest.mark.usefixtures("clean")
def test_renewal_once_per_expiry_only_consented_and_contact_button():
    mm=bot.member_messaging
    exp=datetime.now(timezone.utc)+timedelta(days=2)
    for uid in (700,701,702,703,704):
        mm.register(uid)
    for uid in (700,701,702,703):
        mm.set_preference(uid,"renewals",True)
    mm.set_preference(704,"renewals",False)
    with bot.db() as c:
        for uid,expiry in [(700,exp),(701,None),(702,exp+timedelta(days=5)),
                           (703,exp-timedelta(days=5)),(704,exp),(705,exp)]:
            c.execute("INSERT INTO subscriptions(user_id,name,expires_at,plan_label) VALUES (%s,'Example member',%s,'1 month')",(uid,expiry))
    assert mm.renewal_candidates()==[(700,exp)]
    tg=SimpleNamespace(send_message=AsyncMock())
    asyncio.run(mm.send_renewal_notices(tg,"Example Channel",budget=8))
    tg.send_message.assert_awaited_once()
    args=tg.send_message.call_args
    assert args.args[0]==700
    assert "Example member" in args.args[1] and "Example Channel" in args.args[1]
    assert "Plan: 1 month" in args.args[1] and "Expiry:" in args.args[1]
    btn=args.kwargs["reply_markup"].inline_keyboard[0][0]
    assert btn.text=="Contact Admin"
    assert unquote(btn.url)=="https://t.me/ExampleOwner?text=Hi, I want to renew my plan.\n\nChannel: Example Channel\nPlan: 1 month\nExpiry: "+bot.fmt(exp).split(",")[0]
    asyncio.run(mm.send_renewal_notices(tg,"Example Channel",budget=8))
    tg.send_message.assert_awaited_once()
    with bot.db() as c:
        c.execute("UPDATE subscriptions SET expires_at=%s WHERE user_id=700",(exp+timedelta(hours=1),))
    asyncio.run(mm.send_renewal_notices(tg,"Example Channel",budget=8))
    assert tg.send_message.await_count==2


@pytest.mark.usefixtures("clean")
def test_no_private_subscription_leak_and_admin_only_broadcast():
    mm=bot.member_messaging
    msg=SimpleNamespace(reply_text=AsyncMock())
    update=SimpleNamespace(effective_user=SimpleNamespace(id=123),effective_chat=SimpleNamespace(id=123,type="private"),message=msg)
    ctx=SimpleNamespace(args=["@OtherPerson"])
    asyncio.run(mm.broadcast(update,ctx))
    asyncio.run(mm.set_contact(update,ctx))
    msg.reply_text.assert_not_awaited()
    assert mm.contact()=="ExampleOwner"
    assert mm.preferences(123) is None



@pytest.mark.usefixtures("clean")
def test_reply_broadcast_entrypoint_and_preservation(monkeypatch):
    mm=bot.member_messaging
    before=[(901,"Old member",None,"Lifetime"),(902,"Timed member",datetime.now(timezone.utc)+timedelta(days=30),"1 month")]
    with bot.db() as c:
        for r in before:
            c.execute("INSERT INTO subscriptions(user_id,name,expires_at,plan_label) VALUES (%s,%s,%s,%s)",r)
    mm.register(901); mm.set_preference(901,"updates",True)
    src=SimpleNamespace(text="Example broadcast",photo=None,video=None,document=None,
          audio=None,animation=None,voice=None,video_note=None,sticker=None,
          has_protected_content=False,message_id=123)
    msg=SimpleNamespace(reply_to_message=src,reply_text=AsyncMock())
    update=SimpleNamespace(effective_user=SimpleNamespace(id=42),effective_chat=SimpleNamespace(id=42,type="private"),message=msg)
    tg=SimpleNamespace(copy_message=AsyncMock())
    ctx=SimpleNamespace(bot=tg)
    asyncio.run(mm.broadcast(update,ctx))
    tg.copy_message.assert_not_awaited()
    preview=msg.reply_text.call_args
    assert preview.kwargs["reply_to_message_id"]==123
    assert "Recipients: 1" in preview.args[0]
    btn=preview.kwargs["reply_markup"].inline_keyboard[0][0]
    cb=SimpleNamespace(data=btn.callback_data,from_user=SimpleNamespace(id=42),answer=AsyncMock(),
                edit_message_text=AsyncMock(),message=msg)
    update.callback_query=cb
    asyncio.run(mm.broadcast_callback(update,ctx))
    assert tg.copy_message.await_count==1
    assert tg.copy_message.call_args.kwargs==dict(chat_id=901,from_chat_id=42,message_id=123)
    asyncio.run(mm.broadcast_callback(update,ctx))
    assert tg.copy_message.await_count==1
    with bot.db() as c:
        after=c.execute("SELECT user_id,name,expires_at,plan_label FROM subscriptions ORDER BY user_id").fetchall()
    assert after==before


@pytest.mark.usefixtures("clean")
def test_winston_compact_member_menu_receipts_and_commands(monkeypatch):
    mm=bot.member_messaging
    monkeypatch.setattr(bot,"_channel_title",None)
    bot.apply_plan(701,"Alex","M1",bot.new_action())
    bot.apply_plan(702,"Other person","L",bot.new_action())
    msg=SimpleNamespace(reply_text=AsyncMock())
    tg=SimpleNamespace(username="example_bot",get_chat=AsyncMock(return_value=SimpleNamespace(title="Example channel")),set_my_commands=AsyncMock())
    upd=SimpleNamespace(effective_user=SimpleNamespace(id=701,first_name="Alex"),effective_chat=SimpleNamespace(id=701,type="private"),message=msg)
    ctx=SimpleNamespace(args=["member_updates"],bot=tg)
    asyncio.run(mm.user_start(upd,ctx))
    assert msg.reply_text.call_args.args[0]=="Welcome to Winston, Alex.\n\nManage your membership with ease."
    kb=msg.reply_text.call_args.kwargs["reply_markup"].inline_keyboard
    assert [[b.text for b in r] for r in kb]==[["My Subscription","Expiry Date"],["My Receipt","Renew Plan"]]
    assert kb[1][1].callback_data=="mb:renew"
    chooser_text,chooser=asyncio.run(mm.renewal_menu(701,tg))
    assert chooser_text=="Choose your renewal plan."
    assert [[b.text for b in r] for r in chooser.inline_keyboard]==[["1 Month · ₹199","3 Months · ₹399"],["6 Months · ₹599","Lifetime · ₹1,299"],["Back"]]
    assert chooser.inline_keyboard[2][0].callback_data=="mb:home"
    with bot.db() as c:
        expiry=c.execute("SELECT expires_at FROM subscriptions WHERE user_id=701").fetchone()[0]
    assert unquote(chooser.inline_keyboard[0][0].url)=="https://t.me/ExampleOwner?text=Hi, I want to renew my plan.\n\nChannel: Example channel\nCurrent Plan: 1 month\nExpiry: "+bot.fmt(expiry).split(",")[0]+"\nRenew for: 1 Month\nPrice: ₹199"
    _,lifetime=asyncio.run(mm.renewal_menu(702,tg))
    assert "Current Plan: Lifetime\nExpiry: No expiry" in unquote(lifetime.inline_keyboard[1][1].url)
    _,new=asyncio.run(mm.renewal_menu(703,tg))
    assert unquote(new.inline_keyboard[0][0].url)=="https://t.me/ExampleOwner?text=Hi, I want to subscribe.\n\nChannel: Example channel\nPlan: 1 Month\nPrice: ₹199"
    callback=SimpleNamespace(data="mb:renew",from_user=upd.effective_user,answer=AsyncMock(),edit_message_text=AsyncMock())
    upd.callback_query=callback
    asyncio.run(mm.user_callback(upd,ctx))
    assert callback.edit_message_text.call_args.args[0]=="Choose your renewal plan."
    callback.data="mb:home"
    asyncio.run(mm.user_callback(upd,ctx))
    assert callback.edit_message_text.call_args.args[0]=="Welcome to Winston, Alex.\n\nManage your membership with ease."
    assert mm.preferences(701)==(True,True)
    callback.data="mb:receipt"
    asyncio.run(mm.user_callback(upd,ctx))
    own=callback.edit_message_text.call_args.args[0]
    assert own==asyncio.run(mm.own_receipt(tg,701))
    assert "Channel: Example channel" in own and "Name: Alex" in own and "Plan: 1 month" in own
    assert "Start:" in own and "Expiry:" in own and "IST" in own
    assert "Activated:" not in own
    assert "Start our official membership bot for subscription details, renewals, reminders and channel updates: " in own
    assert '<a href="https://t.me/example_bot?start=member_updates">Start Winston Bot</a>' in own
    assert callback.edit_message_text.call_args.kwargs["parse_mode"]=="HTML"
    assert callback.edit_message_text.call_args.kwargs["disable_web_page_preview"] is True
    assert all(x not in own for x in ("Other person","Thank you","Please start our official bot"))
    assert "Days remaining:" in mm.expiry_details(701)
    assert "Lifetime" in mm.expiry_details(702)
    assert "No active" in mm.expiry_details(703)
    assert asyncio.run(mm.own_receipt(tg,703))=="Subscription Receipt🧾\n\nNo current subscription found."
    with bot.db() as c:
        before=c.execute("SELECT * FROM subscriptions ORDER BY user_id").fetchall()
        c.execute("INSERT INTO tgsub1_private_users(user_id,broadcast_opt_in,renewal_opt_in) VALUES (700,false,false)")
    asyncio.run(mm.stop(upd,ctx))
    assert mm.preferences(701)==(False,False)
    asyncio.run(mm.user_start(upd,ctx))
    assert mm.preferences(701)==(False,False)
    mm.register(700,disclosed=True)
    assert mm.preferences(700)==(False,False)
    mm.register(704)
    assert mm.preferences(704)==(False,True)
    asyncio.run(mm.subscribe(upd,ctx))
    assert mm.preferences(701)==(True,False)
    asyncio.run(mm.reminders(upd,ctx))
    assert mm.preferences(701)==(True,True)
    with bot.db() as c:
        assert c.execute("SELECT * FROM subscriptions ORDER BY user_id").fetchall()==before


@pytest.mark.usefixtures("clean")
def test_copy_receipt_entrypoint_and_profile_fallback(monkeypatch):
    from telegram.error import BadRequest
    monkeypatch.setattr(bot,"_channel_title",None)
    action=bot.new_action()
    bot.apply_plan(301,"Member","M1",action)
    tg=SimpleNamespace(username="example_bot",get_chat=AsyncMock(return_value=SimpleNamespace(title="Example channel")),send_message=AsyncMock())
    reply=AsyncMock(side_effect=[BadRequest("BUTTON_USER_INVALID"),None])
    msg=SimpleNamespace(reply_text=reply)
    q=SimpleNamespace(data=f"t:301:{action}",answer=AsyncMock(),message=msg)
    upd=SimpleNamespace(callback_query=q,effective_user=SimpleNamespace(id=42),effective_chat=SimpleNamespace(type="private"))
    asyncio.run(bot.on_button(upd,SimpleNamespace(bot=tg)))
    assert reply.await_count==2
    first,second=reply.await_args_list
    assert first.args[0]==second.args[0]
    assert first.kwargs["parse_mode"]=="HTML" and first.kwargs["disable_web_page_preview"] is True
    assert '<a href="https://t.me/example_bot?start=member_updates">Start Winston Bot</a>' in first.args[0]
    assert "Activated:" not in first.args[0]
    assert second.kwargs["reply_markup"].inline_keyboard[0][0].text=="Copy Compact Receipt"
    assert not any(b.url for row in second.kwargs["reply_markup"].inline_keyboard for b in row)
    tg.send_message.assert_not_awaited()


@pytest.mark.usefixtures("clean")
def test_bot_users_menu_entrypoint_only_started_and_admin_guard():
    mm=bot.member_messaging
    bot.apply_plan(301,"Example (@example)","M1",bot.new_action())
    bot.apply_plan(302,"Never started","M3",bot.new_action())
    bot.record_pending(303,"Join only")
    for uid in (301,304,305,306,307,308,309,310,311,42):
        mm.register(uid)
    mm.set_preference(301,"updates",True)
    with bot.db() as c:
        c.execute("UPDATE tgsub1_private_users SET blocked_at=now() WHERE user_id=304")
        c.execute("UPDATE tgsub1_private_users SET started_at=now() WHERE user_id!=42")
        before=c.execute("SELECT * FROM subscriptions ORDER BY user_id").fetchall()
        prefs=c.execute("SELECT * FROM tgsub1_private_users ORDER BY user_id").fetchall()
    btn=next(b for row in bot.menu().inline_keyboard for b in row if b.text=="Bot Users")
    msg=SimpleNamespace(edit_text=AsyncMock())
    q=SimpleNamespace(data=btn.callback_data,answer=AsyncMock(),message=msg)
    upd=SimpleNamespace(callback_query=q,effective_user=SimpleNamespace(id=42),effective_chat=SimpleNamespace(type="private"))
    tg=SimpleNamespace(send_message=AsyncMock())
    ctx=SimpleNamespace(bot=tg)
    asyncio.run(bot.on_button(upd,ctx))
    args=msg.edit_text.call_args
    assert "Bot Users (9)\n\nRecorded blocked: 1 | Announcements ON: 1 | Reminders ON: 8\n\nPage 1/2 · private bot starts only" in args.args[0]
    assert "Example (@example)\nID: 301 | Not known blocked\nStarted:" in args.args[0]
    assert "Channel: Active · 1 month" in args.args[0]
    assert "ID: 304 | Blocked" in args.args[0]
    assert "Never started" not in args.args[0] and "Join only" not in args.args[0]
    q.data="d:bot_users:1"
    asyncio.run(bot.on_button(upd,ctx))
    assert "Page 2/2" in msg.edit_text.call_args.args[0]
    assert "ID: 311" in msg.edit_text.call_args.args[0]
    msg.edit_text.reset_mock()
    upd.effective_user.id=43
    asyncio.run(bot.on_button(upd,ctx))
    msg.edit_text.assert_not_awaited()
    tg.send_message.assert_not_awaited()
    with bot.db() as c:
        assert c.execute("SELECT * FROM subscriptions ORDER BY user_id").fetchall()==before
        assert c.execute("SELECT * FROM tgsub1_private_users ORDER BY user_id").fetchall()==prefs

@pytest.mark.parametrize("message", [
    "Forbidden: bot was blocked by the user",
    "User is deactivated",
    "Forbidden: bot can't initiate conversation with a user",
])
def test_webhook_refused_own_private_response_acks_preserves_subscription(clean, monkeypatch, message, capsys):
    from telegram.error import Forbidden
    uid=34567
    bot.apply_plan(uid,"Member","M3","prior")
    bot.member_messaging.register(uid,disclosed=True)
    with bot.db() as c:
        prior=c.execute("SELECT * FROM subscriptions WHERE user_id=%s",(uid,)).fetchone()
        prefs=c.execute("SELECT broadcast_opt_in,renewal_opt_in,broadcast_declined,renewal_declined FROM tgsub1_private_users WHERE user_id=%s",(uid,)).fetchone()
    exc=Forbidden(message)
    exc._winston_outbound=("sendMessage",uid)
    update=SimpleNamespace(effective_chat=SimpleNamespace(type="private",id=uid),
        effective_user=SimpleNamespace(id=uid), message=object())
    ctx=SimpleNamespace(error=exc,application=SimpleNamespace(bot_data={}))
    asyncio.run(bot.capture_processing_error(update,ctx))
    assert not ctx.application.bot_data.get("processing_errors")
    with bot.db() as c:
        assert c.execute("SELECT * FROM subscriptions WHERE user_id=%s",(uid,)).fetchone()==prior
        assert c.execute("SELECT broadcast_opt_in,renewal_opt_in,broadcast_declined,renewal_declined FROM tgsub1_private_users WHERE user_id=%s",(uid,)).fetchone()==prefs
        blocked=c.execute("SELECT blocked_at FROM tgsub1_private_users WHERE user_id=%s",(uid,)).fetchone()[0]
    assert bool(blocked)==("can't initiate" not in message)
    logs=capsys.readouterr().out
    assert "delivery=refused" in logs and str(uid) not in logs and "Member" not in logs


@pytest.mark.parametrize("message,method,target,chat_type", [
    ("Forbidden: bot was blocked by the user","sendMessage",8888,"private"),
    ("Forbidden: bot was blocked by the user","sendMessage",34567,"channel"),
    ("Forbidden: bot is not a member of the channel","getChat",-1001234567890,"private"),
    ("Forbidden: unknown reason","sendMessage",34567,"private"),
    ("Forbidden: bot was blocked by the user","answerCallbackQuery",None,"private"),
])
def test_webhook_unknown_or_channel_forbidden_still_retries(message,method,target,chat_type,monkeypatch):
    from telegram.error import Forbidden
    exc=Forbidden(message)
    exc._winston_outbound=(method,target)
    update=SimpleNamespace(effective_chat=SimpleNamespace(type=chat_type,id=34567),
        effective_user=SimpleNamespace(id=34567),message=object())
    ctx=SimpleNamespace(error=exc,application=SimpleNamespace(bot_data={}))
    mark=Mock()
    monkeypatch.setattr(bot,"record_private_unreachable",mark)
    asyncio.run(bot.capture_processing_error(update,ctx))
    assert ctx.application.bot_data["processing_errors"]==[exc]
    mark.assert_not_called()


def test_terminal_registry_failure_retains_webhook_retry(monkeypatch):
    from telegram.error import Forbidden
    exc=Forbidden("bot was blocked by the user")
    exc._winston_outbound=("editMessageText",34567)
    update=SimpleNamespace(effective_chat=SimpleNamespace(type="private",id=34567),
        effective_user=SimpleNamespace(id=34567),callback_query=object())
    ctx=SimpleNamespace(error=exc,application=SimpleNamespace(bot_data={}))
    db_error=RuntimeError("database unavailable")
    monkeypatch.setattr(bot,"record_private_unreachable",Mock(side_effect=db_error))
    asyncio.run(bot.capture_processing_error(update,ctx))
    assert ctx.application.bot_data["processing_errors"]==[db_error]


def test_outbound_context_logs_only_allowlisted_fields(monkeypatch,capsys):
    from telegram.error import TimedOut
    from telegram.ext import ExtBot
    failure=TimedOut("secret test text and token")
    monkeypatch.setattr(ExtBot,"_do_post",AsyncMock(side_effect=failure))
    api=bot.CachedIdentityBot("12345:TEST_TOKEN_ONLY")
    with pytest.raises(TimedOut) as caught:
        asyncio.run(api._do_post("sendMessage",{"chat_id":34567,"text":"secret content"}))
    assert caught.value._winston_outbound==("sendMessage",34567)
    log=capsys.readouterr().out
    assert "method=sendMessage scope=private error=TimedOut" in log
    assert all(x not in log for x in ("34567","secret","TEST_TOKEN_ONLY"))

@pytest.mark.usefixtures("clean")
def test_compact_private_receipt_legacy_current_renewal_and_admin_unchanged(monkeypatch):
    mm=bot.member_messaging
    monkeypatch.setattr(bot,"_channel_title",None)
    tg=SimpleNamespace(username="example_bot",get_chat=AsyncMock(return_value=SimpleNamespace(title="Own channel & friends")))
    # A nonmember and a merely pending member must not reveal the channel or other members.
    bot.record_pending(811,"Pending")
    for uid in (810,811):
        assert asyncio.run(mm.own_receipt(tg,uid))=="Subscription Receipt🧾\n\nNo current subscription found."
    tg.get_chat.assert_not_awaited()
    bot.apply_plan(812,"Recorded Member","M1","first")
    bot.apply_plan(812,"Recorded Member","M3","renewed")
    bot.apply_plan(813,"Unrelated Person","L","other")
    with bot.db() as c:
        c.execute("INSERT INTO subscriptions(user_id,name,expires_at) VALUES (814,'Legacy',now()+interval '5 days')")
        before=c.execute("SELECT * FROM subscriptions ORDER BY user_id").fetchall()
        actions=c.execute("SELECT * FROM tgsub1_subscription_actions ORDER BY action_id").fetchall()
    renewal=asyncio.run(mm.own_receipt(tg,812))
    assert "Plan: 3 months" in renewal and "Activated:" not in renewal and "Channel: Own channel &amp; friends" in renewal
    assert "Unrelated Person" not in renewal and "https://t.me/example_bot?start=member_updates" in renewal
    legacy=asyncio.run(mm.own_receipt(tg,814))
    assert "Plan: Not recorded" in legacy and "Start: Not recorded" in legacy and "Activated:" not in legacy
    life=asyncio.run(mm.own_receipt(tg,813))
    assert "Plan: Lifetime" in life and "Expiry: Never (Lifetime)" in life
    status,admin_text,_=asyncio.run(bot.prepare_receipt(tg,812,"renewed"))
    assert status=="ready" and "https://t.me/example_bot?start=member_updates" in admin_text
    assert "Thank you for subscribing!" not in admin_text and "Activated:" not in admin_text
    assert bot.receipt_html(admin_text)==renewal
    with bot.db() as c:
        assert c.execute("SELECT * FROM subscriptions ORDER BY user_id").fetchall()==before
        assert c.execute("SELECT * FROM tgsub1_subscription_actions ORDER BY action_id").fetchall()==actions

@pytest.mark.usefixtures("clean")
def test_admin_plain_receipt_fallback_is_read_only_and_admin_guarded(monkeypatch):
    monkeypatch.setattr(bot,"_channel_title",None)
    token=bot.new_action()
    bot.apply_plan(851,"Name & <tag>","M1",token)
    tg=SimpleNamespace(username="example_bot",get_chat=AsyncMock(return_value=SimpleNamespace(title="Example <channel>")),send_message=AsyncMock())
    msg=SimpleNamespace(reply_text=AsyncMock())
    q=SimpleNamespace(data=f"y:851:{token}",answer=AsyncMock(),message=msg)
    update=SimpleNamespace(callback_query=q,effective_user=SimpleNamespace(id=42),effective_chat=SimpleNamespace(type="private"))
    ctx=SimpleNamespace(bot=tg)
    with bot.db() as c:
        before=c.execute("SELECT * FROM subscriptions ORDER BY user_id").fetchall()
    asyncio.run(bot.on_button(update,ctx))
    assert "Name & <tag>" in msg.reply_text.call_args.args[0]
    assert "https://t.me/example_bot?start=member_updates" in msg.reply_text.call_args.args[0]
    assert msg.reply_text.call_args.kwargs=={"disable_web_page_preview":True}
    msg.reply_text.reset_mock()
    update.effective_user.id=999
    asyncio.run(bot.on_button(update,ctx))
    msg.reply_text.assert_not_awaited()
    with bot.db() as c:
        assert c.execute("SELECT * FROM subscriptions ORDER BY user_id").fetchall()==before
    tg.send_message.assert_not_awaited()
