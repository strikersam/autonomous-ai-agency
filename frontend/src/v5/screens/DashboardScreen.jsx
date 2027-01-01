import React from 'react';
import { useSafeData } from '../hooks/useSafeData';
import { usd } from '../utils/usd';
import { HOME_PAGES, NEWEST_TASKS, agencyDecides, agencyReviews, listState, tasksFrom, waitsForAgent } from '../taskPages';
import { ErrorBoundary } from '../components/ErrorBoundary';
import { Icon } from '../AppShell';
import {
  CostBreakdownWidget, CostWidget, ProviderHealthWidget, RateLimiterWidget, TaskDistributionWidget,
} from './home/DetailWidgets';
import {
  MarketPanel, NeedRow, ResultsPanel, SystemsPanel, Tile, WeekPanel, systemsFrom,
} from './home/HomePanels';

// Home, for the person who runs the company: what needs them (with the buttons to settle it),
// what got done, how the week goes, the market, and whether everything works. Each part loads
// on its own (useSafeData), so one failed request never blanks the page. The technical cards
// are below, closed, and read nothing until they are opened.

function fmtTokens(n) {
  if (!n) return '0';
  if (n >= 1e6) return `${(n / 1e6).toFixed(1)}M`;
  if (n >= 1e3) return `${(n / 1e3).toFixed(0)}k`;
  return String(n);
}

// Mirrors the terminal members of TaskStatus in tasks/models.py.
const TERMINAL_TASK_STATUSES = new Set(['done', 'failed', 'wont_do']);
const NEEDS_HUMAN = new Set(['in_review', 'review', 'needs_clarification', 'blocked', 'awaiting_approval']);
const NEEDS_SHOWN = 5;
const REFRESH = { refreshMs: 30000 };

function greeting() {
  const h = new Date().getHours();
  return h < 12 ? 'Good morning' : h < 18 ? 'Good afternoon' : 'Good evening';
}

const sumOf = counts => Object.values(counts || {}).reduce((n, v) => n + (Number(v) || 0), 0);
const idOf = t => t.task_id || t.id;
const reason = t => {
  const text = String(t.blocked_reason || t.escalation_reason || t.review_reason || '').split('\n')[0].trim();
  return text.length > 160 ? `${text.slice(0, 157)}…` : text;
};

/** in_progress without an agent. A server that does not count them: the loaded ones, as the board does. */
const queuedOf = (taskCounts, boardTasks) => Number(taskCounts?.queued ?? boardTasks.filter(waitsForAgent).length) || 0;

/** "3 more than the week before" */
function change(now = 0, before = 0) {
  if (now === before) return 'same as the week before';
  return `${Math.abs(now - before)} ${now > before ? 'more' : 'fewer'} than the week before`;
}

function SystemDetails({ home, homeStates, boardTasks, gatedTasks }) {
  const [details, states, fetchAll] = useSafeData(null, {
    stats: '/api/stats',
    metrics: '/api/observability/metrics',
    // /metrics has no time series; the daily request buckets live on /savings.
    usageTrend: '/api/observability/savings?period=week&bucket=day',
    providers: '/api/providers',
    rateLimits: '/api/metrics/rate-limits',
    costByTag: '/api/metrics/cost-attribution',
  }, REFRESH);
  const data = { ...home, ...details };

  const providerData = React.useMemo(() => {
    const h = data.health || {};
    const stats = data.stats || {};
    const check = (id) => (data.doctor?.checks || []).find(c => c.id === id)?.status;
    const brainStatus = check('brain_providers');
    // An empty fallback says nothing about the model shown here.
    const modelStatus = check('main_model') || brainStatus;
    const raw = data.providers;
    const provList = Array.isArray(raw?.providers) ? raw.providers : (Array.isArray(raw) ? raw : []);
    const active = provList.find(p => p.is_default) || provList[0] || null;
    return {
      provider: {
        name: active?.name || stats.llm_provider || h.provider || 'No provider',
        model: active?.default_model || '—',
        status: brainStatus === 'fail' ? 'down' : modelStatus === 'warn' || h.status !== 'ok' ? 'degraded' : 'healthy',
      },
    };
  }, [data.health, data.stats, data.providers, data.doctor]);

  // Map /api/observability/metrics to CostWidget shape.
  // Backend exposes a 24h window only (total_requests/tokens/savings); there is
  // no monthly spend figure and no cloud/local split, so we don't fabricate them.
  const costData = React.useMemo(() => {
    const m = data.metrics || {};
    const s = m.summary_24h || m.summary || {};
    const saved = s.total_savings_usd || 0;
    const requests = s.total_requests || 0;
    const tokens = s.total_tokens || 0;
    // Real time-series for the request-volume sparkline (observability metrics
    // expose `time_series` / `buckets`; fall back gracefully if absent).
    const t = data.usageTrend || {};
    const series = t.time_series || t.buckets || m.time_series || m.buckets || [];
    const trend = Array.isArray(series) ? series.map((b) => Number(b.requests) || 0) : [];
    return {
      spend: usd(s.total_spend_usd),
      saved: `$${saved.toFixed(2)}`,
      requests,
      tokens: fmtTokens(tokens),
      avgTokens: requests ? fmtTokens(Math.round(tokens / requests)) : '—',
      trend,
    };
  }, [data.metrics, data.usageTrend]);

  // Stored calls of the last 24h; the in-memory counters are empty after a restart.
  const taskTypeCost = React.useMemo(() => {
    const s = data.metrics?.summary_24h || {};
    if (!Object.keys(s.by_tag || {}).length) return data.costByTag || {};
    return { by_tag: s.by_tag, totals: { calls: s.total_requests, estimated_cost_usd: s.total_spend_usd } };
  }, [data.metrics, data.costByTag]);

  // Task status breakdown for the distribution donut.
  const taskBreakdown = React.useMemo(() => {
    const counts = data.taskCounts?.counts;
    // Uncapped gate counts per status; /awaiting-approval lists at most 50.
    const gatedBy = data.taskCounts?.awaiting_approval || {};
    if (!data.taskCounts?.awaiting_approval) {
      gatedTasks.forEach((t) => { gatedBy[t.status] = (gatedBy[t.status] || 0) + 1; });
    }
    const gatedTotal = Object.values(gatedBy).reduce((n, v) => n + (Number(v) || 0), 0);
    const buckets = {
      awaiting_approval: { label: 'Awaiting approval', value: counts ? gatedTotal : gatedTasks.length, color: 'var(--warning)' },
      queued: { label: 'Waiting for an agent', value: 0, color: 'var(--text-muted)' },
      in_progress: { label: 'Running', value: 0, color: 'var(--accent)' },
      todo: { label: 'To do', value: 0, color: 'var(--text-muted)' },
      in_review: { label: 'In review', value: 0, color: 'var(--warning)' },
      done: { label: 'Done', value: 0, color: 'var(--success)' },
      blocked: { label: 'Blocked', value: 0, color: 'var(--danger)' },
      needs_clarification: { label: 'Needs input', value: 0, color: 'var(--violet)' },
      failed: { label: 'Failed', value: 0, color: 'var(--danger)' },
      wont_do: { label: "Won't do", value: 0, color: 'var(--text-muted)' },
    };
    if (counts) {
      // Gated tasks are todo/in_progress in the counts; move them to their slice.
      Object.entries(counts).forEach(([status, n]) => {
        const b = buckets[status] || buckets.todo;
        b.value += Math.max(0, (Number(n) || 0) - (gatedBy[status] || 0));
      });
      buckets.queued.value = Math.min(queuedOf(data.taskCounts, boardTasks), buckets.in_progress.value);
      buckets.in_progress.value -= buckets.queued.value;
    } else {
      boardTasks.forEach((t) => {
        const b = buckets[waitsForAgent(t) ? 'queued' : t.status] || buckets.todo;
        b.value += 1;
      });
    }
    const rows = Object.values(buckets).filter((b) => b.value > 0);
    return { rows, total: rows.reduce((n, b) => n + b.value, 0) };
  }, [data.taskCounts, boardTasks, gatedTasks]);

  const card = (...keys) => ({
    loading: keys.some(k => (states[k] || homeStates[k])?.loading),
    error: keys.map(k => (states[k] || homeStates[k])?.error).find(Boolean),
    onRetry: fetchAll,
  });
  return (
    <>
      {data.stats && (
        <p className="dash-summary-sub">
          {data.stats.chat_sessions || 0} conversations · {data.stats.wiki_pages || 0} knowledge pages · {data.stats.providers || 0} AI provider{data.stats.providers === 1 ? '' : 's'}
        </p>
      )}
      <div className="dash-grid">
        <ProviderHealthWidget data={providerData} {...card('providers')}/>
        <TaskDistributionWidget breakdown={taskBreakdown.rows} total={taskBreakdown.total} {...card('taskCounts')}/>
        <CostWidget data={costData} {...card('metrics')}/>
        <RateLimiterWidget providers={data.rateLimits?.providers} {...card('rateLimits')}/>
        <CostBreakdownWidget data={taskTypeCost} {...card('costByTag')}/>
      </div>
    </>
  );
}

function NeedsYou({ items, total, lists, onOpen, onBoard, onDone }) {
  const more = total - Math.min(items.length, NEEDS_SHOWN);
  return (
    <section className="dash-section" aria-labelledby="needs-you">
      <h2 id="needs-you" className="dash-h2">Needs you</h2>
      {total > 0 ? (
        <ul className="dash-list">
          {items.slice(0, NEEDS_SHOWN).map(t => <NeedRow key={`${t.id}:${t.status}:${t.updated}`} task={t} onOpen={() => onOpen(t.id)} onDone={onDone}/>)}
          {more > 0 && (
            <li>
              <button type="button" className="dash-row" onClick={onBoard}>
                <span className="dash-row-text">{more} more on the board</span>
                <Icon name="ChevronRight" size={18} style={{ color: 'var(--text-muted)', flexShrink: 0 }}/>
              </button>
            </li>
          )}
        </ul>
      ) : lists.error ? (
        <p className="dash-empty">
          <Icon name="AlertTriangle" size={18} style={{ color: 'var(--warning)', flexShrink: 0 }}/>
          Could not load what needs you ({lists.error}). It is tried again every 30 seconds.
        </p>
      ) : lists.loading ? (
        <p className="dash-empty">Checking what needs you…</p>
      ) : (
        <p className="dash-empty">
          <Icon name="Check" size={18} style={{ color: 'var(--success)', flexShrink: 0 }}/>
          You are all caught up. Approvals and questions from your team will appear here.
        </p>
      )}
    </section>
  );
}

/** One sentence on how things stand, and whether it is good news. */
function statusOf({ data, states, lists, waiting, systems }) {
  const brain = (data.doctor?.checks || []).find(c => c.id === 'brain_providers');
  if (states.health?.loading) return ['Checking on your team…', ''];
  if (brain?.status === 'fail') {
    return [`Your team cannot work: no AI provider can take a request. ${brain.explanation || brain.detail || ''}`.trim(), 'is-warn'];
  }
  if (data.health?.status !== 'ok') return ['Some systems are not responding. Your team may be slower than usual.', 'is-warn'];
  const broken = systems.filter(s => s.status === 'fail');
  const start = broken.length ? `Your team is working, but this does not work: ${broken.map(s => s.name).join(', ')}.` : 'Your team is working.';
  const tone = broken.length ? 'is-warn' : 'is-ok';
  if (waiting) return [`${start} ${waiting === 1 ? 'One thing needs' : `${waiting} things need`} your decision.`, tone];
  if (lists.error) return [`${start} Your tasks could not be loaded.`, 'is-warn'];
  return [`${start} ${lists.loading ? 'Checking what needs you…' : 'Nothing needs you right now.'}`, tone];
}

function Numbers({ data, systems, waitingInLine, queued, go }) {
  const { summary, taskCounts } = data;
  const repair = summary?.self_repair;
  const fine = systems.filter(s => s.status === 'pass').length;
  const running = Math.max(0, (Number(taskCounts?.counts?.in_progress) || 0) - queued);
  return (
    <div className="dash-tiles">
      <Tile label="Finished in 7 days" value={summary?.capped ? `${summary.finished_this_week}+` : summary?.finished_this_week} onClick={() => go('tasks')}
        note={summary?.capped ? 'more than can be counted here' : summary ? change(summary.finished_this_week, summary.finished_week_before) : 'not loaded yet'}/>
      <Tile label="Being worked on" value={taskCounts?.counts ? running : undefined} onClick={() => go('tasks')}
        note={taskCounts?.counts ? `${waitingInLine + queued} waiting in line` : 'not loaded yet'}/>
      <Tile label="Fixed by itself" value={repair?.fixed} onClick={() => go('tasks')} tone={repair?.stuck ? 'warn' : ''}
        note={repair ? `${repair.fixing} being fixed, ${repair.stuck} stuck` : 'not loaded yet'}/>
      <Tile label="Systems working" value={systems.length ? `${fine} of ${systems.length}` : undefined} onClick={() => go('doctor')}
        tone={systems.some(s => s.status === 'fail') ? 'bad' : fine < systems.length ? 'warn' : ''}
        note={!systems.length ? 'not loaded yet' : fine === systems.length ? 'everything works' : `check: ${systems[0].name}`}/>
    </div>
  );
}

function useDetailsOpen() {
  const [open, setOpen] = React.useState(() => {
    try { return localStorage.getItem('home_details_open') === '1'; } catch { return false; }
  });
  const onToggle = (e) => {
    setOpen(e.currentTarget.open);
    try { localStorage.setItem('home_details_open', e.currentTarget.open ? '1' : '0'); } catch { /* storage blocked */ }
  };
  return [open, onToggle];
}

function DashboardScreen({ onNavigate } = {}) {
  const [loaded, states, fetchAll] = useSafeData(null, {
    health:    '/api/health',
    doctor:    '/api/doctor/public',
    summary:   '/api/home/summary',
    tasks:     NEWEST_TASKS,
    ...HOME_PAGES,
    // Totals per status: the lists are pages, the counts are not.
    taskCounts: '/api/tasks/counts',
    // Same source the Tasks board uses for its "To be approved" lane.
    gated:     '/api/tasks/awaiting-approval',
    sprints:   '/api/agile/sprints',
  }, REFRESH);
  // A server without this address may answer with the web page instead.
  const noSummary = Boolean(loaded.summary) && !Array.isArray(loaded.summary.days);
  const data = noSummary ? { ...loaded, summary: null } : loaded;
  const [detailsOpen, onToggleDetails] = useDetailsOpen();
  const go = (id, search) => onNavigate && onNavigate(id, search);
  const open = id => go('tasks', `?task=${encodeURIComponent(id)}`);

  // A task is "awaiting approval" only while /awaiting-approval returns it, exactly as on the
  // board: approved, running and finished tasks keep their requires_approval flag.
  const gatedTasks = React.useMemo(() => data.gated?.tasks || [], [data.gated]);
  const boardTasks = React.useMemo(() => {
    const gatedIds = new Set(gatedTasks.map(idOf));
    return tasksFrom(data, HOME_PAGES).filter(t => !gatedIds.has(idOf(t)));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [data.tasks, ...Object.keys(HOME_PAGES).map(key => data[key]), gatedTasks]);

  const openTasks = boardTasks
    .filter(t => !TERMINAL_TASK_STATUSES.has(t.status) && !NEEDS_HUMAN.has(t.status))
    .sort((a, b) => (b.status === 'in_progress') - (a.status === 'in_progress'))
    .slice(0, 5)
    .map(t => ({ id: idOf(t), title: t.title, status: waitsForAgent(t) ? 'queued' : t.status }));
  const needsYou = [
    ...gatedTasks.filter(t => !agencyDecides(t)).map(t => ({ id: idOf(t), title: t.title, status: 'awaiting_approval', why: reason(t), updated: t.updated_at })),
    ...boardTasks.filter(t => NEEDS_HUMAN.has(t.status) && !agencyReviews(t)).map(t => ({ id: idOf(t), title: t.title, status: t.status, why: reason(t), updated: t.updated_at })),
  ];

  const lists = listState(states, ['tasks', 'gated', ...Object.keys(HOME_PAGES)]);
  const { counts, awaiting_approval: gatedBy, agency_reviews: automatic } = data.taskCounts || {};
  // Work the agency checks itself asks nothing of a person.
  const waiting = Math.max(needsYou.length, sumOf(gatedBy)
    + ['in_review', 'needs_clarification', 'blocked'].reduce((n, s) => n + (Number(counts?.[s]) || 0), 0)
    - (automatic ?? boardTasks.filter(agencyReviews).length) - gatedTasks.filter(agencyDecides).length);
  const systems = systemsFrom(data.doctor);
  const [line, tone] = statusOf({ data, states, lists, waiting, systems });
  const today = new Date().toLocaleDateString(undefined, { weekday: 'long', month: 'long', day: 'numeric' });
  const guard = (key, child) => <ErrorBoundary onRetry={fetchAll} resetKey={String(states[key]?.error || '')}>{child}</ErrorBoundary>;
  const slot = key => ({ loading: states[key]?.loading, onRetry: fetchAll,
    error: states[key]?.error || (key === 'summary' && noSummary ? 'The server does not offer this yet.' : null) });

  return (
    <div className="dash">
      <header className="dash-hero">
        <p className="dash-date">{today}</p>
        <h1 className="dash-title">{greeting()}</h1>
        <p className="dash-status" role="status"><span className={`dash-status-dot ${tone}`} aria-hidden="true"/>{line}</p>
      </header>
      {guard('summary', <Numbers data={data} systems={systems} go={go} queued={queuedOf(data.taskCounts, boardTasks)}
        waitingInLine={Math.max(0, (Number(counts?.todo) || 0) - (Number(gatedBy?.todo) || 0))}/>)}
      <NeedsYou items={needsYou} total={waiting} lists={lists} onOpen={open} onBoard={() => go('tasks')} onDone={fetchAll}/>
      <div className="dash-pair">
        {guard('summary', <ResultsPanel summary={data.summary} {...slot('summary')} onOpen={open} onAll={() => go('tasks')}/>)}
        {guard('sprints', <WeekPanel sprints={data.sprints?.data} tasks={openTasks} onRetry={fetchAll}
          sprintState={states.sprints || {}} taskState={listState(states, ['tasks', 'inProgress'])} onOpen={open} onAll={() => go('tasks')}/>)}
        {guard('market', <MarketPanel onAll={() => go('intelligence')}/>)}
        {guard('doctor', <SystemsPanel systems={systems} repair={data.summary?.self_repair} {...slot('doctor')}
          onOpen={open} onAll={() => go('doctor')}/>)}
      </div>
      <details className="dash-details" open={detailsOpen} onToggle={onToggleDetails}>
        <summary>
          <span>
            <span className="dash-h2">System details</span>
            <span className="dash-summary-sub">AI provider, usage, cost and all tasks by status</span>
          </span>
          <Icon name="ChevronRight" size={18} style={{ color: 'var(--text-muted)' }}/>
        </summary>
        {detailsOpen && guard('details', <SystemDetails home={data} homeStates={states} boardTasks={boardTasks} gatedTasks={gatedTasks}/>)}
      </details>
    </div>
  );
}

export { DashboardScreen };
export default DashboardScreen;
