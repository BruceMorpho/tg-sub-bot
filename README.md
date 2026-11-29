# Telegram channel subscription bot (GitHub + Vercel)

Flow:
1. Someone joins your channel using your invite link.
2. Bot messages **you only** (no DM to the user): "Who joined, how long?"
3. You tap **30 days / 60 days / Lifetime / Remove now**.
4. Daily cron removes anyone whose time is up. Lifetime users are never removed.

## 1. Telegram setup
- Create bot with @BotFather -> `BOT_TOKEN`
- Add the bot to your channel as **admin** (needs "Ban users" + "Invite users").
  Being admin is also what makes Telegram send join events to the bot.
- `CHANNEL_ID`: looks like `-100xxxxxxxxxx`. Easy way: forward a channel post to @RawDataBot.
- `ADMIN_IDS`: your own Telegram user ID (get it from @userinfobot).
- Open the bot once and press Start, otherwise it can't message you.
- Use a **private invite link** for subscribers (not a public @username channel).

## 2. Database
Vercel dashboard -> Storage / Marketplace -> **Neon** (free) -> gives `DATABASE_URL`.
Tables are created automatically.

## 3. Deploy
1. Push this folder to GitHub.
2. Vercel -> New Project -> import repo.
3. Add environment variables (see `.env.example`):
   `BOT_TOKEN, CHANNEL_ID, DATABASE_URL, ADMIN_IDS, WEBHOOK_SECRET, CRON_SECRET, TZ_NAME`
4. Deploy, then register the webhook **once** (note `chat_member` in allowed_updates):

```
curl -X POST "https://api.telegram.org/bot<BOT_TOKEN>/setWebhook" \
  -H "Content-Type: application/json" \
  -d '{"url":"https://<your-app>.vercel.app/api/webhook","secret_token":"<WEBHOOK_SECRET>","allowed_updates":["message","callback_query","chat_member"]}'
```

## 4. Owner commands (optional)
- `/list` - all subscribers with expiry
- `/add <user_id> <days|life>` - add manually
- `/revoke <user_id>` - remove now

## Notes
- Cron: `vercel.json` runs `/api/cron` daily at 00:00 UTC (05:30 AM IST). On the Hobby plan Vercel may run it any time within that hour.
- Removal = ban then unban, so the person can rejoin with a new link after renewing.
- If a removal fails, the user stays in the DB and is retried next day.
- Anyone who joins is asked about, until you decide. They stay in the channel meanwhile.
- # tg-sub-bot
