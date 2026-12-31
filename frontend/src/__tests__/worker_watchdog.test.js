/**
 * @vitest-environment node
 *
 * 2026-12-31: Altare stopped the backend at 09:03 UTC and nothing started it again.
 */
import worker from '../../../worker/index.js';
import { check, freshState, sendPower } from '../../../worker/watchdog.js';

const MIN = 60_000;
const ENV = { BACKEND_ORIGIN: 'https://app.example', ALTARE_TEAM_ID: 'team', ALTARE_APP_ID: 'app', ALTARE_POWER_TOKEN: 'fake' };
const reply = (status, body = {}) => ({ status, ok: status >= 200 && status < 300, json: async () => body });
const UP = reply(200, { status: 'ok', pong: true, watchdog: true, restart_wanted: false });

/** Runs one check a minute and records [minute, signal]. */
async function run(minutes, pingAt, { power = () => reply(200, { ok: true }), env = ENV, state = freshState() } = {}) {
  const signals = [];
  const told = [];
  for (let m = 0; m < minutes; m += 1) {
    const fetcher = async (url, init) => {
      if (url.endsWith('/api/ping')) {
        const r = pingAt(m);
        if (r instanceof Error) throw r;
        return r;
      }
      if (url.includes('telegram')) { told.push(JSON.parse(init.body).text); return reply(200); }
      expect(url).toBe('https://console.altare.gg/api/tenants/team/servers/app/power');
      signals.push([m, JSON.parse(init.body).signal]);
      return power(signals.length);
    };
    state = await check(state, env, Date.UTC(2026, 11, 31, 9) + m * MIN, fetcher);
  }
  return { signals, told, state };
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

  test('memory that stays full gets one clean restart per 30 minutes', async () => {
    const full = reply(200, { pong: true, watchdog: true, restart_wanted: true });
    expect((await run(35, () => full)).signals).toEqual([[0, 'restart'], [30, 'restart']]);
  });

  test('an app that does not return from a memory restart is recovered without delay', async () => {
    const full = reply(200, { pong: true, watchdog: true, restart_wanted: true });
    expect((await run(5, (m) => (m === 0 ? full : reply(502)))).signals).toEqual([[0, 'restart'], [3, 'start']]);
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
    const env = { ...ENV, TELEGRAM_BOT_TOKEN: 'fake', TELEGRAM_CHAT_ID: '1' };
    const { signals, told } = await run(100, () => reply(502), { env, power: () => reply(403, { error: 'Link Matador first' }) });
    expect(signals.map(([m]) => m)).toEqual([2, 32, 62, 92]);
    expect(told).toHaveLength(1);
    expect(told[0]).toContain('Link Matador first');
  });

  test('an outage is reported at the start and the end', async () => {
    const env = { ...ENV, TELEGRAM_BOT_TOKEN: 'fake', TELEGRAM_CHAT_ID: '1' };
    const { told } = await run(10, (m) => (m < 6 ? reply(502) : UP), { env });
    expect(told).toEqual([
      'The agency stopped answering. The watchdog asked Altare to start it.',
      'The agency is back after 6 minutes.',
    ]);
  });

  test('without a token it never calls Altare', async () => {
    const fetcher = vi.fn();
    const result = await sendPower({ ...ENV, ALTARE_POWER_TOKEN: '' }, 'start', fetcher);
    expect(result.kind).toBe('refused');
    expect(fetcher).not.toHaveBeenCalled();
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
