/**
 * @vitest-environment node
 *
 * 2026-12-31: Altare stopped the backend at 09:03 UTC and nothing started it again.
 */
import worker from '../../../worker/index.js';
import { check, freshState, keyProblem, sendPower } from '../../../worker/watchdog.js';

const MIN = 60_000;
const ENV = { BACKEND_ORIGIN: 'https://app.example', ALTARE_TEAM_ID: 'team', ALTARE_APP_ID: 'app', ALTARE_POWER_TOKEN: 'fake' };
const TELEGRAM = { ...ENV, TELEGRAM_BOT_TOKEN: 'fake', TELEGRAM_CHAT_ID: '1' };
const reply = (status, body = {}) => ({ status, ok: status >= 200 && status < 300, json: async () => body });
const KEY = { scopes: ['servers:power'], team: { id: 'team' }, serverIds: ['app'], expiresAt: '2027-12-31T00:00:00.000Z' };
const UP = reply(200, { status: 'ok', pong: true, watchdog: true, restart_wanted: false });

/** Runs one check a minute and records [minute, signal]. */
async function run(minutes, pingAt, { power = () => reply(200, { ok: true }), env = ENV, state = freshState(), onSignal = () => {}, key = () => reply(200, KEY) } = {}) {
  const signals = [];
  const keyChecks = [];
  const told = [];
  for (let m = 0; m < minutes; m += 1) {
    const fetcher = async (url, init) => {
      if (url.endsWith('/api/ping')) {
        const r = pingAt(m);
        if (r instanceof Error) throw r;
        return r;
      }
      if (url.includes('telegram')) { told.push(JSON.parse(init.body).text); return reply(200); }
      if (url === 'https://console.altare.gg/api/api-tokens/self') { keyChecks.push(m); return key(); }
      expect(url).toBe('https://console.altare.gg/api/tenants/team/servers/app/power');
      signals.push([m, JSON.parse(init.body).signal]);
      onSignal(m, signals.at(-1)[1]);
      return power(signals.length);
    };
    state = await check(state, env, Date.UTC(2026, 11, 31, 9) + m * MIN, fetcher);
  }
  return { signals, told, state, keyChecks };
}

describe('uptime watchdog', () => {
  test('a stopped app is started after three failed checks', async () => {
    const { signals } = await run(5, () => reply(502));
    expect(signals).toEqual([[2, 'start']]);
  });

  test('a short deploy restart triggers nothing', async () => {
    const { signals } = await run(20, (m) => (m === 3 || m === 4 ? reply(502) : UP));
    expect(signals).toEqual([]);
  });

  test('an app that stays down gets restart, kill, start, then slower rounds', async () => {
    const { signals } = await run(60, () => new Error('boom'));
    expect(signals).toEqual([[2, 'start'], [12, 'restart'], [22, 'kill'], [24, 'start'], [54, 'restart']]);
  });

  test('refusals of the edge are not an outage', async () => {
    expect((await run(30, () => reply(403))).signals).toEqual([]);
    expect((await run(30, () => reply(429))).signals).toEqual([]);
  });

  test('a page that is not the app counts as down', async () => {
    const html = { status: 200, ok: true, json: async () => { throw new SyntaxError('html'); } };
    expect((await run(3, () => html)).signals).toEqual([[2, 'start']]);
  });

  test('memory restarts keep 30 minutes apart, whatever the restart itself looks like', async () => {
    const full = reply(200, { pong: true, watchdog: true, restart_wanted: true });
    for (const outage of [0, 1, 2, 3, 5]) {
      let restartedAt = -100;
      const { signals } = await run(120, (m) => (m - restartedAt >= 1 && m - restartedAt <= outage ? reply(502) : full), {
        onSignal: (m, signal) => { if (signal === 'restart') restartedAt = m; },
      });
      expect(signals.filter(([, s]) => s === 'restart').map(([m]) => m)).toEqual([0, 30, 60, 90]);
    }
  });

  test('an app that does not return from a memory restart is recovered without delay', async () => {
    const full = reply(200, { pong: true, watchdog: true, restart_wanted: true });
    expect((await run(5, (m) => (m === 0 ? full : reply(502)))).signals).toEqual([[0, 'restart'], [3, 'start']]);
  });

  test('a refused memory restart is told once', async () => {
    const full = reply(200, { pong: true, watchdog: true, restart_wanted: true });
    const { told } = await run(180, () => full, { env: TELEGRAM, power: () => reply(403, { error: 'no' }) });
    expect(told).toHaveLength(1);
  });

  test('Altare failing for a day is told, and repeated every six hours', async () => {
    const { told } = await run(24 * 60, () => reply(502), { env: TELEGRAM, power: () => reply(500) });
    expect(told).toHaveLength(4);
    expect(told[0]).toContain('does not accept commands (HTTP 500)');
  });

  test('"already running" moves on to a restart', async () => {
    const { signals } = await run(15, () => new Error('hung'), { power: (n) => (n === 1 ? reply(409) : reply(200)) });
    expect(signals).toEqual([[2, 'start'], [7, 'restart']]);
  });

  test('a crash loop is told again as still down', async () => {
    const { told } = await run(8 * 60, () => reply(502), { env: TELEGRAM });
    expect(told).toHaveLength(3);
    expect(told[1]).toContain('still down');
  });

  test('an app that keeps falling over climbs the steps and does not flood', async () => {
    const { signals, told } = await run(60, (m) => (m % 5 < 3 ? reply(502) : UP), { env: TELEGRAM });
    expect(signals.slice(0, 3).map(([, s]) => s)).toEqual(['start', 'restart', 'kill']);
    expect(told.length).toBeLessThanOrEqual(3);
    const slower = await run(480, (m) => (m % 6 < 3 ? reply(502) : UP), { env: TELEGRAM });
    expect(slower.told.length).toBeLessThanOrEqual(6);
  });

  test('a relapse after the good news is told and handled at once', async () => {
    const { signals, told } = await run(75, (m) => (m >= 60 && m < 65 ? UP : reply(502)), { env: TELEGRAM });
    expect(told.at(-2)).toContain('is back');
    expect(told.at(-1)).toContain('still down');
    expect(signals.map(([m]) => m)).toContain(67);
    const refused = await run(25, (m) => (m >= 10 && m < 15 ? UP : reply(502)), { env: TELEGRAM, power: () => reply(403) });
    expect(refused.told).toHaveLength(3);
    expect(refused.signals.map(([m]) => m)).toEqual([2, 17]);
  });

  test('a refused restart goes back to start, without a message each time', async () => {
    const seen = [];
    const { signals, told } = await run(12 * 60, () => reply(502), {
      env: TELEGRAM, onSignal: (_m, s) => seen.push(s),
      power: () => (seen.at(-1) === 'start' ? reply(200, { ok: true }) : reply(422, { error: 'app is stopped' })),
    });
    expect(signals.slice(0, 4)).toEqual([[2, 'start'], [12, 'restart'], [42, 'start'], [52, 'restart']]);
    expect(told.length).toBeLessThanOrEqual(3);
  });

  test('a planned stop does not count as an outage afterwards', async () => {
    const off = reply(200, { pong: true, watchdog: false });
    const { told } = await run(70, (m) => (m < 2 ? off : m < 60 ? reply(502) : m < 64 ? UP : reply(502)), { env: TELEGRAM });
    expect(told).toEqual(['The agency stopped answering. The watchdog is starting it again.']);
  });

  test('a memory restart that Altare keeps failing is told', async () => {
    const full = reply(200, { pong: true, watchdog: true, restart_wanted: true });
    expect((await run(120, () => full, { env: TELEGRAM, power: () => reply(500) })).told).toHaveLength(1);
  });

  test('seeing the agency again after a blind period claims no outage', async () => {
    const { told } = await run(50, (m) => (m < 35 ? reply(403) : UP), { env: TELEGRAM });
    expect(told).toHaveLength(1);
  });

  test('a host that hides the agency from the watchdog is reported', async () => {
    const { signals, told } = await run(60, () => reply(403), { env: TELEGRAM });
    expect(signals).toEqual([]);
    expect(told).toHaveLength(1);
  });

  test('switched off before a planned stop, it leaves the app alone', async () => {
    const off = reply(200, { pong: true, watchdog: false, restart_wanted: true });
    expect((await run(60, (m) => (m < 2 ? off : reply(502)))).signals).toEqual([]);
  });

  test('a place in the Altare queue is not lost to a restart', async () => {
    const { signals } = await run(40, () => reply(502), { power: () => reply(202, { ok: true, queued: true }) });
    expect(signals).toEqual([[2, 'start'], [32, 'start']]);
  });

  test('a refusal is reported once with its reason and not hammered', async () => {
    const { signals, told } = await run(100, () => reply(502), { env: TELEGRAM, power: () => reply(403, { error: 'Link Matador first' }) });
    expect(signals.map(([m]) => m)).toEqual([2, 32, 62, 92]);
    expect(told).toHaveLength(1);
    expect(told[0]).toContain('Link Matador first');
  });

  test('an outage is reported at the start and the end', async () => {
    const { told } = await run(10, (m) => (m < 6 ? reply(502) : UP), { env: TELEGRAM });
    expect(told).toEqual([
      'The agency stopped answering. The watchdog is starting it again.',
      'The agency is back. It was unstable or down for 6 minutes.',
    ]);
  });

  test('without a token it never calls Altare', async () => {
    const fetcher = vi.fn();
    const result = await sendPower({ ...ENV, ALTARE_POWER_TOKEN: '' }, 'start', fetcher);
    expect(result.kind).toBe('refused');
    expect(fetcher).not.toHaveBeenCalled();
  });

  test.each([
    [reply(401), /does not know the key/],
    [reply(403), /blocking the watchdog itself/],
    [reply(200, { ...KEY, scopes: ['servers:view'] }), /permission servers:power/],
    [reply(200, { ...KEY, scopes: ['domains:*', { toString: 1 }] }), /permission servers:power/],
    [reply(200, { ...KEY, team: { id: 'other' } }), /another Altare team/],
    [reply(200, { ...KEY, serverIds: ['other'] }), /limited to another app/],
    [reply(200, { ...KEY, expiresAt: '2027-01-08T00:00:00.000Z' }), /expires on 2027-01-08/],
  ])('a bad key is told before it is needed, once a day', async (answer, text) => {
    const { told, keyChecks, signals } = await run(1500, () => UP, { env: TELEGRAM, key: () => answer });
    expect(keyChecks).toEqual([0, 1440]);
    expect(told).toHaveLength(2);
    expect(told[0]).toMatch(text);
    expect(signals).toEqual([]);
  });

  test('a good key, also one for every app without an end date, is not mentioned', async () => {
    for (const good of [KEY, { ...KEY, serverIds: null, expiresAt: null }]) {
      expect((await run(30, () => UP, { env: TELEGRAM, key: () => reply(200, good) })).told).toEqual([]);
    }
  });

  test('no usable answer about the key says nothing and is asked again in an hour', async () => {
    for (const none of [reply(500), reply(429), reply(200, {}), reply(200, null),
      reply(200, { ...KEY, expiresAt: { toString: 1 } }), reply(200, { ...KEY, scopes: 'servers:power' })]) {
      const { told, keyChecks } = await run(70, () => UP, { env: TELEGRAM, key: () => none });
      expect([told, keyChecks]).toEqual([[], [0, 60]]);
    }
  });

  test('a refusal says what is wrong with the key', async () => {
    const refuse = (key) => run(4, () => reply(502), { env: TELEGRAM, power: () => reply(403), key: () => key });
    expect((await refuse(reply(200, { ...KEY, scopes: [] }))).told[0]).toMatch(/HTTP 403; the key does not have the permission servers:power\./);
    expect((await refuse(reply(200, KEY))).told[0]).toMatch(/HTTP 403; the key itself is fine\./);
    expect((await refuse(reply(500))).told[0]).toMatch(/HTTP 403\. A person/);
  });

  test('a key answer that keeps changing or breaks does not repeat the message or the signal', async () => {
    let n = 0;
    const answers = [reply(401), reply(500), reply(403), reply(200, { ...KEY, expiresAt: { toString: 1 } })];
    const { told, signals } = await run(300, () => reply(502), {
      env: TELEGRAM, power: () => reply(403), key: () => answers[(n += 1) % answers.length],
    });
    expect(told).toHaveLength(1);
    expect(signals.map(([m]) => m)).toEqual([2, 32, 62, 92, 122, 152, 182, 212, 242, 272]);
  });

  test('the key never appears in what it says', async () => {
    const env = { ...TELEGRAM, ALTARE_POWER_TOKEN: 'alt_secret' };
    expect(await keyProblem(env, 0, async () => { throw new Error('alt_secret'); })).toBeNull();
    const { told } = await run(4, () => reply(502), { env, power: () => reply(403), key: () => reply(401) });
    expect(told.join()).not.toContain('alt_secret');
  });

  test('the cron runs it in quiet hours too', async () => {
    const ask = vi.fn(async () => ({}));
    const env = { WATCHDOG: { idFromName: (n) => n, get: () => ({ fetch: ask }) } };
    const waits = [];
    await worker.scheduled({ scheduledTime: Date.UTC(2026, 11, 31, 2) }, env, { waitUntil: (p) => waits.push(p) });
    await Promise.all(waits);
    expect(ask).toHaveBeenCalledTimes(1);
  });
});
