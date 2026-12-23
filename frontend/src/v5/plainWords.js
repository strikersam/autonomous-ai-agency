/**
 * plainWords — turns the platform's internal names into words a person can read.
 *
 * Task titles, run states and loop names are written by agents and workflows, so
 * they carry ids, prefixes and variable names. The raw value stays available under
 * "Details" wherever these are used.
 */
const capital = (s) => (s ? s[0].toUpperCase() + s.slice(1) : s);

/** A task title without internal ids and prefixes; *missing* when the task was deleted. */
export function plainTitle(title, missing = false) {
  const raw = (title || '').trim();
  if (!raw) return missing ? 'A task that no longer exists' : 'Agency work without a name';
  if (/^fix alert: (hermes_server: task |error executing task |task task_)/i.test(raw)) return 'Look into an agency task that failed';
  if (/^fix alert: brain_failover:.*exhausted/i.test(raw)) return 'Look into an outage of the AI models';
  if (/^fix alert: agency tick error: cycle exceeded/i.test(raw)) return 'Look into an agency cycle that took too long';
  if (/^fix alert: agency tick error/i.test(raw)) return 'Look into an agency cycle that failed';
  const routine = raw.match(/^company:([^:]+):([a-z0-9-]+)$/i);
  if (routine) return `${capital(routine[2].replace(/-/g, ' '))} for ${routine[1]}`;
  const marker = raw.match(/^fix: code marker in (?:\.\/)?(\S+)/i);
  if (marker) return `Resolve a code note in ${marker[1]}`;
  return capital(raw
    .replace(/^(agency|fix):\s*/i, '')
    .replace(/^\[portfolio\]\s*/i, '')
    .replace(/\s*\[[a-z]+(_[a-z]+)+\]$/, '')
    .replace(/\btask task_[0-9a-f]{8,}/gi, 'a task')
    .replace(/\btask_[0-9a-f]{8,}/gi, 'a task'));
}

const STATES = {
  created: 'Getting ready',
  queued: 'Waiting for its turn',
  starting: 'Starting',
  running: 'Working on it',
  verifying: 'Checking the result',
  retrying: 'Waiting to try again',
  recovering: 'Picking up after an interruption',
  waiting_for_agent: 'Waiting for another agent',
  waiting_for_approval: 'Waiting for your approval',
};

export const plainState = (state) => STATES[state] || capital(String(state || 'unknown').replace(/_/g, ' '));

/** True while an agent is doing something, as opposed to waiting. */
export const isWorking = (state) => ['starting', 'running', 'verifying'].includes(state);

/** "5 minutes ago" from epoch seconds. */
export function plainAgo(epochSeconds, now = Date.now()) {
  if (!epochSeconds) return '';
  const minutes = Math.max(0, Math.floor((now / 1000 - epochSeconds) / 60));
  const say = (n, unit) => `${n} ${unit}${n === 1 ? '' : 's'} ago`;
  if (minutes < 1) return 'just now';
  if (minutes < 60) return say(minutes, 'minute');
  if (minutes < 24 * 60) return say(Math.floor(minutes / 60), 'hour');
  return say(Math.floor(minutes / (24 * 60)), 'day');
}
