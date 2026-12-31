# Uptime watchdog

Altare can stop the backend and leave it stopped. Nothing inside a stopped app can bring it
back, so the watchdog runs on Cloudflare (`worker/watchdog.js`), next to the website, and
checks `GET /api/ping` every minute, day and night.

| What it sees | What it does |
|---|---|
| No good answer three times in a row | asks Altare to `start` the app |
| Still down 10 minutes later | `restart`, then after 10 more minutes `kill`, then `start` again; slower after the first round if it never recovers in between |
| Memory still above 90% after two cleanups | one clean `restart`, at most every 30 minutes |
| Altare has no room | waits in Altare's line |
| Altare says no (for example HTTP 401 or 403) | tells you why when it refuses `start`, and what is wrong with the key; tries `start` again after 30 minutes |
| The app runs, but the Altare key would not work (unknown, no `servers:power`, another app or team, or ends within 14 days) | tells you once a day, so you can replace it before an outage |
| Altare answers 400 or 409 (not possible right now) | goes on to the next step after 5 minutes |
| Altare is unreachable, overloaded or busy (5xx, 429) | tries every 5 minutes, and tells you after the third time |
| The host refuses the check itself (403 or 429) for 30 minutes | tells you; it does not restart an app it cannot see |

The same message is repeated at most every six hours, except when the app goes down again after it came back. An app that falls over again within
10 minutes continues at the next step instead of starting over.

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

## Worker settings

`BACKEND_ORIGIN`, `ALTARE_TEAM_ID` and `ALTARE_APP_ID` are in `wrangler.jsonc`; change them if
the app moves. `ALTARE_POWER_TOKEN`, `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` are secrets on
the Worker, never in the repository.

## Limits

- Only failures in a row count. An app that answers once between two failures, again and again, is not restarted or reported.
- It repairs an outage, it does not prevent one. Expect about 3 minutes plus the app's start time.
- It cannot help while Altare itself, or the machine the app runs on, is down.
- Its log is in the Cloudflare dashboard (Worker → Logs); search for `watchdog:`.
