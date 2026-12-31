/**
 * Watchdog for the backend, running outside its host.
 *
 * Altare can stop the app and leave it stopped (2026-12-31: down for hours, 3.6 GB of
 * memory free). Nothing inside a stopped app can bring it back, so this runs on
 * Cloudflare: the cron asks once a minute whether the backend answers, and when it stays
 * silent the watchdog uses Altare's power API. The state lives in one Durable Object,
 * because cron runs share no memory and two of them must never act at once.
 */
const MINUTE = 60_000;
const PROBE_TIMEOUT_MS = 25_000;
const CONFIRM_FAILURES = 3;      // about three minutes; a normal deploy restart is shorter
const BLOCKED_WAIT = 30 * MINUTE; // Altare refused: asking faster does not help
const MEMORY_WAIT = 30 * MINUTE;
const REMIND_EVERY = 6 * 60 * MINUTE;
// Tried in this order while the app stays down. `start` first: it is harmless when the
// app is only slow. `kill` is for a process that ignores a clean stop.
const STEPS = [
  { signal: 'start', wait: 10 * MINUTE },
  { signal: 'restart', wait: 10 * MINUTE },
  { signal: 'kill', wait: 2 * MINUTE },
];

export const freshState = () => ({ failures: 0, downSince: 0, attempts: 0, nextAt: 0, paused: false, toldAt: 0, blocked: '' });

/** What the backend's answer means: up, down, or unknown (its edge refused this request). */
export async function probe(origin, fetcher = fetch) {
  try {
    const r = await fetcher(origin + '/api/ping', { signal: AbortSignal.timeout(PROBE_TIMEOUT_MS) });
    if (r.status === 403 || r.status === 429) return { status: 'unknown' };
    if (r.status !== 200) return { status: 'down', detail: `HTTP ${r.status}` };
    const body = await r.json();
    if (body.pong !== true) return { status: 'down', detail: 'unexpected answer' };
    return { status: 'up', paused: body.watchdog === false, restart: body.restart_wanted === true };
  } catch (e) {
    return { status: 'down', detail: e?.name === 'TimeoutError' ? 'no answer in 25 s' : 'no usable answer' };
  }
}

/** Pure decision: the next state, the power signal to send (or null) and what to tell. */
export function decide(state, seen, now) {
  if (seen.status === 'unknown') return { state, signal: null, message: null };
  if (seen.status === 'up') {
    const recovered = state.failures >= CONFIRM_FAILURES
      ? `The agency is back after ${Math.max(1, Math.round((now - state.downSince) / MINUTE))} minutes.` : null;
    const next = { ...freshState(), paused: seen.paused, nextAt: recovered ? 0 : state.nextAt };
    if (seen.restart && !seen.paused && now >= next.nextAt) {
      return { state: next, signal: 'restart', reason: 'memory', message: recovered };
    }
    return { state: next, signal: null, message: recovered };
  }
  const next = { ...state, failures: state.failures + 1, downSince: state.downSince || now };
  // nextAt may still hold the pause after a memory restart. That must not delay recovery.
  if (state.failures === 0) next.nextAt = 0;
  if (next.paused || next.failures < CONFIRM_FAILURES || now < next.nextAt) return { state: next, signal: null, message: null };
  return { state: next, signal: STEPS[next.attempts % STEPS.length].signal, reason: 'down', message: null };
}

/** State after Altare answered a signal, and what to tell. */
export function settle(state, signal, reason, result, now) {
  const tell = (text, next) => (now - state.toldAt >= REMIND_EVERY || state.blocked !== next.blocked
    ? { state: { ...next, toldAt: now }, message: text } : { state: next, message: null });
  if (result.kind === 'sent') {
    if (reason === 'memory') {
      return { state: { ...state, nextAt: now + MEMORY_WAIT }, message: 'Memory stayed nearly full after a cleanup, so the agency was restarted.' };
    }
    const wait = STEPS[state.attempts % STEPS.length].wait * (state.attempts >= STEPS.length && signal !== 'kill' ? 3 : 1);
    const next = { ...state, attempts: state.attempts + 1, nextAt: now + wait, blocked: '' };
    return state.attempts === 0 ? tell('The agency stopped answering. The watchdog asked Altare to start it.', next) : { state: next, message: null };
  }
  if (result.kind === 'queued') {
    // Another signal could lose the place in Altare's line, so only `start` is repeated.
    return tell('Altare has no room to start the agency right now. It is waiting in line.',
      { ...state, attempts: 0, nextAt: now + BLOCKED_WAIT, blocked: 'queued' });
  }
  if (result.kind === 'retry') return { state: { ...state, nextAt: now + 5 * MINUTE }, message: null };
  const what = reason === 'memory' ? 'needs a restart (memory nearly full)' : 'is down';
  return tell(`The agency ${what} and Altare refused the watchdog: ${result.detail}. A person has to look at the Altare console.`,
    { ...state, nextAt: now + BLOCKED_WAIT, blocked: result.detail });
}

/** Send one power signal. Never throws and never returns the token. */
export async function sendPower(env, signal, fetcher = fetch) {
  if (!env.ALTARE_POWER_TOKEN) return { kind: 'refused', detail: 'ALTARE_POWER_TOKEN is not set on the Worker' };
  try {
    const r = await fetcher(`https://console.altare.gg/api/tenants/${env.ALTARE_TEAM_ID}/servers/${env.ALTARE_APP_ID}/power`, {
      method: 'POST',
      headers: { Authorization: `Bearer ${env.ALTARE_POWER_TOKEN}`, 'Content-Type': 'application/json' },
      body: JSON.stringify({ signal }),
      signal: AbortSignal.timeout(PROBE_TIMEOUT_MS),
    });
    const body = await r.json().catch(() => ({}));
    if (r.status === 202 || body.queued) return { kind: 'queued' };
    if (r.ok) return { kind: 'sent' };
    if (r.status === 429 || r.status === 409 || r.status >= 500) return { kind: 'retry' };
    const why = typeof body.error === 'string' ? ` ${body.error.slice(0, 160)}` : '';
    return { kind: 'refused', detail: `HTTP ${r.status}${why}` };
  } catch {
    return { kind: 'retry' };
  }
}

/** Telegram message, when TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are set on the Worker. */
async function notify(env, text, fetcher = fetch) {
  console.warn('watchdog:', text);
  if (!env.TELEGRAM_BOT_TOKEN || !env.TELEGRAM_CHAT_ID) return;
  try {
    await fetcher(`https://api.telegram.org/bot${env.TELEGRAM_BOT_TOKEN}/sendMessage`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ chat_id: env.TELEGRAM_CHAT_ID, text }),
      signal: AbortSignal.timeout(10_000),
    });
  } catch {
    console.warn('watchdog: the Telegram message was not sent');
  }
}

/** One check, start to finish. Returns the state to keep. */
export async function check(state, env, now, fetcher = fetch) {
  const seen = await probe(env.BACKEND_ORIGIN, fetcher);
  const plan = decide(state, seen, now);
  if (plan.message) await notify(env, plan.message, fetcher);
  if (!plan.signal) return plan.state;
  const result = await sendPower(env, plan.signal, fetcher);
  console.warn('watchdog:', plan.signal, plan.reason, seen.detail || '', result.kind, result.detail || '');
  const done = settle(plan.state, plan.signal, plan.reason, result, now);
  if (done.message) await notify(env, done.message, fetcher);
  return done.state;
}

/** Durable Object: keeps the state and runs one check at a time. */
export class Watchdog {
  constructor(ctx, env) {
    this.ctx = ctx;
    this.env = env;
    this.running = false;
  }

  async fetch() {
    if (this.running) return new Response('busy');
    this.running = true;
    try {
      const state = { ...freshState(), ...(await this.ctx.storage.get('state')) };
      await this.ctx.storage.put('state', await check(state, this.env, Date.now()));
      return new Response('ok');
    } finally {
      this.running = false;
    }
  }
}
