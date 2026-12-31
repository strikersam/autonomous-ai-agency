# Uptime watchdog

Altare can stop the backend and leave it stopped. Nothing inside a stopped app can bring it
back, so the watchdog runs on Cloudflare (`worker/watchdog.js`), next to the website, and
checks `GET /api/ping` every minute, day and night.

| What it sees | What it does |
|---|---|
| No good answer three times in a row | asks Altare to `start` the app |
| Still down 10 minutes later | `restart`, then after 10 more minutes `kill`, then `start` again; slower after the first round |
| Memory still above 90% after two cleanups | one clean `restart`, at most every 30 minutes |
| Altare has no room | waits in Altare's line |
| Altare refuses (HTTP 4xx) | tells you why, and tries again every 30 minutes |

Memory cleanup itself runs in the app (`services/memory_guard.py`), every 3 minutes.

## Turn it on (once)

1. Altare console → **Team → Settings → API tokens → Create token**. Choose **Custom**, only
   `servers:power`, and limit it to this app.
2. Cloudflare dashboard → **Workers & Pages → autonomous-ai-agency → Settings → Variables and
   Secrets**. Add it as a **Secret** named `ALTARE_POWER_TOKEN`.
3. Optional, for messages: add `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` as secrets too.

Without step 2 the watchdog only reports that the app is down. Altare also asks for a linked
Matador account before it starts apps, which only the account owner can link.

## Stop the app on purpose

Turn off **Uptime watchdog** in Settings → Platform controls and wait two minutes. The
watchdog remembers that until it sees the app running with the switch on again.

## Limits

- It repairs an outage, it does not prevent one. Expect about 3 minutes plus the app's start time.
- It cannot help while Altare itself, or the machine the app runs on, is down.
- Its log is in the Cloudflare dashboard (Worker → Logs); search for `watchdog:`.
