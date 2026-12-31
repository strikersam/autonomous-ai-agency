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
const CONFIRM = 3;                 // checks in a row; a normal deploy restart is shorter
const STABLE = 10 * MINUTE;        // up this long: the incident is over
const RETRY_WAIT = 5 * MINUTE;
const LONG_WAIT = 30 * MINUTE;
const REMIND_EVERY = 6 * 60 * MINUTE;
const HOUR = 60 * MINUTE;
const DAY = 24 * HOUR;
const API = 'https://console.altare.gg/api';
// Tried in this order while the app stays down. `start` first: it is harmless when the
// app is only slow. `kill` is for a process that ignores a clean stop.
const STEPS = [
  { signal: 'start', wait: 10 * MINUTE },
  { signal: 'restart', wait: 10 * MINUTE },
  { signal: 'kill', wait: 2 * MINUTE },
];

// One incident lasts from the first failed check until the app was up for STABLE, so an
// app that keeps falling over climbs the steps instead of starting at the first one again.
const NO_INCIDENT = { failures: 0, good: 0, upSince: 0, downSince: 0, attempts: 0, retries: 0, nextAt: 0, told: '', toldAt: 0, saidBack: false, relapsed: false };
export const freshState = () => ({ ...NO_INCIDENT, paused: false, unknown: 0, memoryAt: 0, memoryRetries: 0, memoryTold: '', memoryToldAt: 0, keyAt: 0, keyTold: '', keyToldAt: 0 });

/** What the backend's answer means: up, down, or unknown (its edge refused this request). */
export async function probe(origin, fetcher = fetch) {
  try {
    const r = await fetcher(origin + '/api/ping', { signal: AbortSignal.timeout(PROBE_TIMEOUT_MS) });
    if (r.status === 403 || r.status === 429) return { status: 'unknown', detail: `HTTP ${r.status}` };
    if (r.status !== 200) return { status: 'down', detail: `HTTP ${r.status}` };
    const body = await r.json();
    if (body.pong !== true) return { status: 'down', detail: 'unexpected answer' };
    return { status: 'up', paused: body.watchdog === false, restart: body.restart_wanted === true };
  } catch (e) {
    return { status: 'down', detail: e?.name === 'TimeoutError' ? 'no answer in 25 s' : 'no usable answer' };
  }
}

/** Adds a message, unless the same one was sent in the last six hours. */
function tell(state, key, message, now, slot = 'told') {
  if (state[slot] === key && now - state[`${slot}At`] < REMIND_EVERY) return { state, message: null };
  return { state: { ...state, [slot]: key, [`${slot}At`]: now }, message };
}

function whenUp(state, seen, now) {
  let next = { ...state, failures: 0, unknown: 0, good: state.good + 1, upSince: state.upSince || now, paused: seen.paused };
  let message = null;
  // After a relapse the good news waits until it lasts, or a flapping app floods the chat.
  const proven = state.relapsed ? now - next.upSince >= STABLE : next.good >= CONFIRM;
  if (next.downSince && next.told && !next.saidBack && proven) {
    next.saidBack = true;
    message = `The agency is back. It was unstable or down for ${Math.max(1, Math.round((next.upSince - next.downSince) / MINUTE))} minutes.`;
  }
  if (seen.paused || now - next.upSince >= STABLE) next = { ...next, ...NO_INCIDENT, good: next.good, upSince: next.upSince };
  const restart = seen.restart && !seen.paused && now >= next.memoryAt;
  return { state: next, signal: restart ? 'restart' : null, reason: 'memory', message };
}

/** Pure decision: the next state, the power signal to send (or null) and what to tell. */
export function decide(state, seen, now) {
  if (seen.status === 'up') return whenUp(state, seen, now);
  if (seen.status === 'unknown') {
    const next = { ...state, unknown: state.unknown + 1 };
    if (next.unknown < 30) return { state: next, signal: null, message: null };
    return { signal: null, ...tell(next, 'blind', `The watchdog cannot see the agency: its host refuses the check (${seen.detail}).`, now) };
  }
  // A planned stop is not an outage, so it does not count as one afterwards.
  if (state.paused) return { state: { ...state, ...NO_INCIDENT, unknown: 0 }, signal: null, message: null };
  const next = { ...state, unknown: 0, good: 0, upSince: 0, failures: state.failures + 1, downSince: state.downSince || now };
  if (state.good >= CONFIRM) next.nextAt = 0; // it had recovered: act without the old pause
  if (state.saidBack) Object.assign(next, { saidBack: false, relapsed: true, told: '', toldAt: 0 });
  if (next.failures < CONFIRM || now < next.nextAt) return { state: next, signal: null, message: null };
  return { state: next, signal: STEPS[next.attempts % STEPS.length].signal, reason: 'down', message: null };
}

function settleMemory(state, result, now) {
  const failed = result.kind === 'retry';
  const next = { ...state, memoryAt: now + (failed ? RETRY_WAIT : LONG_WAIT), memoryRetries: failed ? state.memoryRetries + 1 : 0 };
  if (result.kind === 'sent') return tell(next, 'sent', 'Memory stayed nearly full after a cleanup, so the agency was restarted.', now, 'memoryTold');
  if (result.kind === 'queued' || (failed && next.memoryRetries < CONFIRM)) return { state: next, message: null };
  return tell(next, failed ? 'unreachable' : result.detail, `Memory is nearly full and Altare refused the restart: ${result.detail}${result.hint || ''}.`, now, 'memoryTold');
}

/** State after Altare answered a signal, and what to tell. */
export function settle(state, signal, reason, result, now) {
  if (reason === 'memory') return settleMemory(state, result, now);
  const minutes = Math.round((now - state.downSince) / MINUTE);
  if (result.kind === 'queued') {
    // Another signal could lose the place in Altare's line, so only `start` is repeated.
    return tell({ ...state, attempts: 0, retries: 0, nextAt: now + LONG_WAIT }, 'queued',
      'The agency is down. Altare has no room to start it right now, so it is waiting in line.', now);
  }
  // Altare may refuse `restart` or `kill` just because the app is stopped, so go back to `start`.
  const notNow = result.kind === 'refused' && signal !== 'start';
  if (result.kind === 'refused' && !notNow) {
    return tell({ ...state, retries: 0, nextAt: now + LONG_WAIT }, result.detail,
      `The agency is down and Altare refused the watchdog: ${result.detail}${result.hint || ''}. A person has to look at the Altare console.`, now);
  }
  if (result.kind === 'retry') {
    const next = { ...state, retries: state.retries + 1, nextAt: now + RETRY_WAIT };
    if (next.retries < CONFIRM) return { state: next, message: null };
    return tell(next, 'unreachable', `The agency is down for ${minutes} minutes and Altare does not accept commands (${result.detail}). The watchdog keeps trying.`, now);
  }
  // Sent, or not possible in the app's current state (conflict): go on to the next step.
  const blocked = notNow || result.kind === 'conflict';
  const slow = state.attempts >= STEPS.length && signal !== 'kill' ? 3 : 1;
  const wait = notNow ? LONG_WAIT : blocked ? RETRY_WAIT : STEPS[state.attempts % STEPS.length].wait * slow;
  const next = { ...state, retries: 0, attempts: notNow ? 0 : state.attempts + 1, nextAt: now + wait };
  const why = blocked ? ` Altare answered: ${result.detail}${result.hint || ''}.` : '';
  return minutes < 30
    ? tell(next, 'down', `The agency stopped answering. The watchdog is starting it again.${why}`, now)
    : tell(next, 'still down', `The agency is still down or unstable, ${minutes} minutes after it first failed, although the watchdog keeps restarting it. A person has to look at it.${why}`, now);
}

/** Send one power signal. Never throws and never returns the token. */
export async function sendPower(env, signal, fetcher = fetch) {
  if (!env.ALTARE_POWER_TOKEN) return { kind: 'refused', detail: 'ALTARE_POWER_TOKEN is not set on the Worker' };
  try {
    const r = await fetcher(`${API}/tenants/${env.ALTARE_TEAM_ID}/servers/${env.ALTARE_APP_ID}/power`, {
      method: 'POST',
      headers: { Authorization: `Bearer ${env.ALTARE_POWER_TOKEN}`, 'Content-Type': 'application/json' },
      body: JSON.stringify({ signal }),
      signal: AbortSignal.timeout(PROBE_TIMEOUT_MS),
    });
    const body = await r.json().catch(() => ({}));
    if (r.status === 202 || body.queued) return { kind: 'queued' };
    if (r.ok) return { kind: 'sent' };
    const why = typeof body.error === 'string' ? ` ${body.error.slice(0, 160)}` : '';
    const detail = `HTTP ${r.status}${why}`;
    if (r.status === 429 || r.status >= 500) return { kind: 'retry', detail };
    if (r.status === 400 || r.status === 409) return { kind: 'conflict', detail };
    return { kind: 'refused', detail };
  } catch {
    return { kind: 'retry', detail: 'no answer' };
  }
}

/** What is wrong with the Altare key: a sentence, '' when it is fine, null when Altare gave no usable answer. */
export async function keyProblem(env, now, fetcher = fetch) {
  try {
    const r = await fetcher(`${API}/api-tokens/self`, {
      headers: { Authorization: `Bearer ${env.ALTARE_POWER_TOKEN}` }, signal: AbortSignal.timeout(PROBE_TIMEOUT_MS),
    });
    if (r.status === 401) return 'Altare does not know the key (mistyped, deleted or expired)';
    if (r.status === 403) return 'Altare refuses even the check of the key (HTTP 403), so it may be blocking the watchdog itself';
    if (!r.ok) return null;
    return keyFault(await r.json(), env, now);
  } catch {
    return null; // also for an answer of an unexpected shape
  }
}

function keyFault(key, env, now) {
  if (!Array.isArray(key?.scopes)) return null;
  if (!key.scopes.some((s) => ['servers:power', 'servers:*', '*'].includes(s))) return 'the key does not have the permission servers:power';
  if (key.team?.id && key.team.id !== env.ALTARE_TEAM_ID) return 'the key belongs to another Altare team';
  if (Array.isArray(key.serverIds) && !key.serverIds.includes(env.ALTARE_APP_ID)) return 'the key is limited to another app';
  const left = Date.parse(key.expiresAt) - now;
  if (left < 14 * DAY) return `the key expires on ${String(key.expiresAt).slice(0, 10)}`;
  return '';
}

/** Once a day while the app runs, so a bad key is known before it is needed. */
async function checkKey(state, env, now, fetcher) {
  if (!env.ALTARE_POWER_TOKEN || now < state.keyAt) return state;
  const problem = await keyProblem(env, now, fetcher);
  const next = { ...state, keyAt: now + (problem === null ? HOUR : DAY) };
  if (!problem) return next;
  const done = tell(next, problem, `The agency is fine, but its watchdog may not be able to restart it after an outage: ${problem}. Make a new key as described in docs/runbooks/uptime-watchdog.md.`, now, 'keyTold');
  if (done.message) await notify(env, done.message, fetcher);
  return done.state;
}

/** Telegram message, when TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are set on the Worker. */
async function notify(env, text, fetcher = fetch) {
  console.warn('watchdog:', text);
  if (!env.TELEGRAM_BOT_TOKEN || !env.TELEGRAM_CHAT_ID) return;
  try {
    const r = await fetcher(`https://api.telegram.org/bot${env.TELEGRAM_BOT_TOKEN}/sendMessage`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ chat_id: env.TELEGRAM_CHAT_ID, text }),
      signal: AbortSignal.timeout(10_000),
    });
    if (!r.ok) console.warn('watchdog: Telegram refused the message, HTTP', r.status);
  } catch {
    console.warn('watchdog: the Telegram message was not sent');
  }
}

/** One check, start to finish. Returns the state to keep. */
export async function check(state, env, now, fetcher = fetch) {
  const seen = await probe(env.BACKEND_ORIGIN, fetcher);
  const plan = decide(state, seen, now);
  if (plan.message) await notify(env, plan.message, fetcher);
  if (!plan.signal) return seen.status === 'up' ? checkKey(plan.state, env, now, fetcher) : plan.state;
  const result = await sendPower(env, plan.signal, fetcher);
  if (result.kind === 'refused' && env.ALTARE_POWER_TOKEN) {
    const problem = await keyProblem(env, now, fetcher);
    if (problem !== null) result.hint = `; ${problem || 'the key itself is fine'}`;
  }
  console.warn('watchdog:', plan.signal, plan.reason, seen.detail || '', result.kind, (result.detail || '') + (result.hint || ''));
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
