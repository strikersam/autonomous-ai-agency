import React from 'react';
import * as api from '../../../api';
import { Icon } from '../../AppShell';
import { useSafeData } from '../../hooks/useSafeData';
import { taskTitle } from '../../taskTitle';
import { COMPANY_ID_KEY } from '../CompanyScreen';
import { Widget } from './DetailWidgets';

// The panels of Home: what needs a person, what got done, how the week goes, the market and
// the systems. Each one shows stored facts and offers the next step.

export function ago(seconds) {
  const s = Math.max(0, Date.now() / 1000 - seconds);
  if (s < 3600) return `${Math.max(1, Math.floor(s / 60))} min ago`;
  if (s < 86400) return `${Math.floor(s / 3600)} h ago`;
  const days = Math.floor(s / 86400);
  return days === 1 ? 'yesterday' : `${days} days ago`;
}
const plural = (n, one, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;
const errorText = e => (e?.response?.data?.detail && api.fmtErr?.(e.response.data.detail)) || e?.message || 'unknown error';
const web = url => (/^https?:\/\//i.test(url || '') ? url : undefined);

// ── The numbers at the top ───────────────────────────────────────────────────

export function Tile({ label, value, note, tone, onClick }) {
  return (
    <button type="button" className={`dash-tile ${tone ? `is-${tone}` : ''}`} onClick={onClick}>
      <span className="dash-tile-label">{label}</span>
      <span className="dash-tile-value">{value ?? '–'}</span>
      <span className="dash-tile-note">{note}</span>
    </button>
  );
}

/** Finished tasks per day: one thin bar a day; hovering or focusing a day names its number. */
export function DayBars({ days = [] }) {
  const [at, setAt] = React.useState(null);
  const max = Math.max(1, ...days.map(d => d.finished));
  const name = d => new Date(`${d.date}T12:00:00Z`).toLocaleDateString(undefined, { weekday: 'short', month: 'short', day: 'numeric' });
  const shown = at == null ? null : days[at];
  if (!days.length) return null;
  return (
    <figure className="dash-days" aria-label="Tasks finished per day, last 14 days">
      <figcaption>{shown ? `${name(shown)}: ${shown.finished} finished` : 'Finished per day, last 14 days'}</figcaption>
      <div className="dash-days-plot" onMouseLeave={() => setAt(null)}>
        {days.map((d, i) => (
          <button key={d.date} type="button" className="dash-day" aria-label={`${name(d)}: ${d.finished} finished`}
            onMouseEnter={() => setAt(i)} onFocus={() => setAt(i)} onBlur={() => setAt(null)}>
            <span style={{ height: d.finished ? `${Math.max(6, (d.finished / max) * 100)}%` : 2 }} className={d.finished ? 'is-on' : ''}/>
          </button>
        ))}
      </div>
      <div className="dash-days-axis" aria-hidden="true"><span>{name(days[0])}</span><span>{name(days[days.length - 1])}</span></div>
    </figure>
  );
}

// ── Needs you ────────────────────────────────────────────────────────────────

const WHY = {
  awaiting_approval: 'Waits for your OK before it starts',
  in_review: 'Ready for review',
  review: 'Ready for review',
  needs_clarification: 'Has a question for you',
  blocked: 'Stuck',
};

export function NeedRow({ task, onOpen, onDone }) {
  const [state, setState] = React.useState('');
  const act = (run, done) => async () => {
    setState('busy');
    try { await run(); setState(done); onDone?.(); } catch (e) { setState(`Not done: ${errorText(e)}`); }
  };
  const decide = approve => () => api.approveTaskExecution(task.id, {
    approve, reason: approve ? 'Approved on Home' : 'Declined on Home' });
  const closed = ['Approved', 'Declined', 'Trying again'].includes(state);
  const busy = state === 'busy';
  return (
    <li className="dash-need">
      <span className="dash-row-mark is-warn" aria-hidden="true"/>
      <div className="dash-need-main">
        <button type="button" className="dash-need-title" onClick={onOpen}>{taskTitle(task.title)}</button>
        <span className="dash-mini-sub">{WHY[task.status] || WHY.awaiting_approval}</span>
        {task.why && <span className="dash-mini-sub">{task.why}</span>}
        {state && !busy && !closed && <span role="alert" className="dash-bad">{state}</span>}
      </div>
      <div className="dash-need-actions">
        {closed ? <span className="dash-mini-sub" role="status">{state}</span> : task.status === 'awaiting_approval' ? (
          <>
            <button type="button" className="dash-btn is-main" disabled={busy} onClick={act(decide(true), 'Approved')}>Approve</button>
            <button type="button" className="dash-btn" disabled={busy} onClick={act(decide(false), 'Declined')}>Decline</button>
          </>
        ) : task.status === 'blocked' ? (
          <button type="button" className="dash-btn is-main" disabled={busy} onClick={act(() => api.retryTask(task.id), 'Trying again')}>Try again</button>
        ) : (
          <button type="button" className="dash-btn is-main" onClick={onOpen}>{task.status === 'needs_clarification' ? 'Answer' : 'Review'}</button>
        )}
      </div>
    </li>
  );
}

// ── What got done, and the week ──────────────────────────────────────────────

export function ResultsPanel({ summary, loading, error, onRetry, onOpen, onAll }) {
  const results = summary?.results || [];
  return (
    <Widget title="What got done" loading={loading} error={error} onRetry={onRetry} action={onAll} actionLabel="All work">
      <DayBars days={summary?.days}/>
      {!results.length && !error && <p className="dash-quiet">Nothing was finished in the last two weeks.</p>}
      <ul className="dash-mini">
        {results.map(r => (
          <li key={r.task_id}>
            <span className="dash-mini-main">
              <button type="button" className="dash-mini-title dash-open" onClick={() => onOpen(r.task_id)}>{taskTitle(r.title)}</button>
              {r.outcome && <span className="dash-mini-sub">{r.outcome}</span>}
              <span className="dash-mini-sub">
                {ago(r.finished_at)}
                {web(r.pr_url) && <> · <a href={r.pr_url} target="_blank" rel="noopener noreferrer">See the change</a></>}
              </span>
            </span>
          </li>
        ))}
      </ul>
    </Widget>
  );
}

const PACE = { on_track: ['On track', 'good'], complete: ['All done', 'good'], at_risk: ['A little behind', 'warn'], off_track: ['Behind', 'bad'] };
const WORK = { in_progress: 'Working', queued: 'In line', todo: 'Next' };

export function WeekPanel({ sprints, tasks, sprintState, taskState, onRetry, onOpen, onAll }) {
  const sprint = (sprints || []).find(s => s.status === 'active');
  const pct = Math.round(sprint?.metrics?.completion_percentage || 0);
  const [pace, tone] = PACE[sprint?.metrics?.health] || [];
  return (
    <Widget title="This week" partial loading={sprintState.loading && taskState.loading}
      error={[sprintState.error && `The sprint could not be loaded (${sprintState.error}).`,
        taskState.error && `The open tasks could not be loaded (${taskState.error}).`].filter(Boolean).join(' ')} onRetry={onRetry} action={onAll} actionLabel="Open the board">
      {sprint ? (
        <div className="dash-sprint">
          <div className="dash-sprint-head">
            <span>{sprint.name}</span>
            <span>{pct}% done · {plural(Math.max(0, Math.round(sprint.metrics?.days_remaining || 0)), 'day')} left</span>
          </div>
          <div className="dash-meter" role="progressbar" aria-label="Sprint progress" aria-valuenow={pct} aria-valuemin={0} aria-valuemax={100}>
            <span style={{ width: `${pct}%` }}/>
          </div>
          {pace && <span className={`dash-tag is-${tone}`}>{pace}</span>}
          {(sprint.standup || []).slice(1, 3).map(note => <p key={note} className="dash-mini-sub">{note}</p>)}
        </div>
      ) : !sprintState.error && !sprintState.loading && (
        <p className="dash-quiet">No sprint is running. With full autonomy on, the Delivery Manager plans one every week.</p>
      )}
      {!tasks.length && !taskState.error && !taskState.loading && <p className="dash-quiet">No open tasks right now.</p>}
      <ul className="dash-mini">
        {tasks.map(t => (
          <li key={t.id}>
            <span className="dash-mini-main">
              <button type="button" className="dash-mini-title dash-open" onClick={() => onOpen(t.id)}>{taskTitle(t.title)}</button>
            </span>
            <span className="dash-mini-sub">{WORK[t.status] || 'Open'}</span>
          </li>
        ))}
      </ul>
    </Widget>
  );
}

// ── Your market ──────────────────────────────────────────────────────────────

function storedCompany() {
  try { return localStorage.getItem(COMPANY_ID_KEY); } catch { return null; }
}

export function MarketPanel({ onAll }) {
  // The remembered company, unless it is gone or belongs to someone else.
  const [own, ownStates, retryOwn] = useSafeData(null, { companies: '/api/company' });
  const list = own.companies?.companies;
  const stored = storedCompany();
  const id = list ? (list.find(c => c.id === stored) || list[0])?.id : ownStates.companies?.error ? stored : null;
  const [data, states, retryMarket] = useSafeData(null, id ? { market: `/api/company/${id}/market` } : {});
  const retry = () => { retryOwn(); retryMarket(); };
  const points = data.market?.points || [];
  const state = id ? states.market || { loading: true } : ownStates.companies || {};
  return (
    <Widget title="Your market" loading={state.loading} error={state.error} onRetry={retry} action={onAll} actionLabel="Open the briefing">
      {!points.length && !state.error && (
        <p className="dash-quiet">{!id ? 'Add your company first, under Company → Setup.' : data.market?.problem || 'Nothing that matters yet. The news about your market and competitors is read every day.'}</p>
      )}
      <ul className="dash-mini">
        {points.slice(0, 3).map(p => (
          <li key={p.url}>
            <span className="dash-mini-main">
              <span className="dash-mini-title">{p.text}</span>
              <a className="dash-mini-sub" href={web(p.url)} target="_blank" rel="noopener noreferrer">{p.title}</a>
            </span>
          </li>
        ))}
      </ul>
    </Widget>
  );
}

// ── Systems and self-repair ──────────────────────────────────────────────────

const SYSTEMS = {
  git_binary: 'Code tools', storage: 'Database', ollama: 'AI on your own PC', brain_providers: 'AI models', main_model: 'Your main AI model',
  runtimes: 'Agents', worker: 'The agents\' own server', langfuse: 'Activity records', disk: 'Disk space', sandbox: 'Safe work areas', workflow_mode: 'Quality steps',
};
const SYSTEM_NOTE = { ollama: 'Not reachable right now. The cloud models do the work.' };
const LEVEL = { pass: ['good', 'works'], warn: ['warn', 'needs attention'], fail: ['bad', 'does not work'] };
const REPAIR = { fixed: ['good', 'Fixed'], fixing: ['warn', 'Being fixed'], stuck: ['bad', 'Stuck'] };

/** The checks in plain words, problems first. */
export function systemsFrom(doctor) {
  const order = { fail: 0, warn: 1, pass: 2 };
  const brain = (doctor?.checks || []).find(c => c.id === 'brain_providers')?.status;
  return (doctor?.checks || []).map(c => ({
    id: c.id, name: SYSTEMS[c.id] || c.label, status: c.status,
    note: c.status === 'pass' ? '' : (brain !== 'fail' && SYSTEM_NOTE[c.id]) || c.explanation || c.detail || '',
  })).sort((a, b) => (order[a.status] ?? 1) - (order[b.status] ?? 1));
}

export function SystemsPanel({ systems, repair, loading, error, onRetry, onAll, onOpen }) {
  const troubled = systems.filter(s => s.status !== 'pass');
  const fine = systems.filter(s => s.status === 'pass');
  return (
    <Widget title="Systems and self-repair" partial={Boolean(repair)} loading={loading} error={error} onRetry={onRetry} action={onAll} actionLabel="Check in detail">
      <ul className="dash-mini">
        {troubled.map(s => (
          <li key={s.id}>
            <span className={`dash-dot is-${(LEVEL[s.status] || LEVEL.warn)[0]}`} aria-hidden="true"/>
            <span className="dash-mini-main">
              <span className="dash-mini-title">{s.name} {(LEVEL[s.status] || LEVEL.warn)[1]}</span>
              <span className="dash-mini-sub">{s.note}</span>
            </span>
          </li>
        ))}
      </ul>
      {fine.length > 0 && (
        <p className="dash-fine"><Icon name="Check" size={16} style={{ color: 'var(--success)', flexShrink: 0 }}/>
          <span>Working: {fine.map(s => s.name).join(', ')}</span></p>
      )}
      {repair && (
        <>
          <h4 className="dash-h4">Problems the agency found itself, last {repair.window_days} days</h4>
          {repair.fixed + repair.fixing + repair.stuck === 0
            ? <p className="dash-quiet">It found none.</p>
            : <p className="dash-mini-sub">{repair.fixed} fixed · {repair.fixing} being fixed · {repair.stuck} stuck</p>}
          <ul className="dash-mini">
            {repair.recent.map(r => (
              <li key={r.task_id}>
                <span className="dash-mini-main">
                  <button type="button" className="dash-mini-title dash-open" onClick={() => onOpen(r.task_id)}>{taskTitle(r.title)}</button>
                </span>
                <span className={`dash-tag is-${REPAIR[r.state][0]}`}>{REPAIR[r.state][1]}</span>
              </li>
            ))}
          </ul>
        </>
      )}
    </Widget>
  );
}
