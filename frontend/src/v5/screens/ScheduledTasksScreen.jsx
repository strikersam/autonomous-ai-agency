/**
 * ScheduledTasksScreen — what the agency is working on, what is waiting, and
 * what it does on a schedule, in plain words. Stop needs a second, explicit
 * confirmation. Ids and raw names are under "Details".
 *
 * Inline styles like every other v5 screen (see ControlsScreen for why).
 * Backend: backend/scheduled_tasks_router.py. Stop reuses the run-tree
 * cancellation: a run with no worker settles at once, a running one is
 * flagged and its worker stops at the next check.
 */
import React, { useCallback, useEffect, useState } from 'react';
import { fmtErr, getScheduledTasks, stopScheduledRun } from '../../api';
import { isWorking, plainAgo, plainState, plainTitle } from '../plainWords';

const CARD = {
  borderRadius: 12, padding: 14, marginBottom: 14,
  background: 'color-mix(in oklab, var(--ink) 3%, transparent)',
  border: '1px solid color-mix(in oklab, var(--ink) 10%, transparent)',
};
const TH = { textAlign: 'left', padding: '6px 8px', fontSize: 12, color: 'var(--text-muted)', fontWeight: 600 };
const TD = { padding: '6px 8px', fontSize: 13, verticalAlign: 'top' };
const TITLE_TD = { ...TD, overflowWrap: 'anywhere', minWidth: 120 };
const runTitle = (run) => plainTitle(run.task_title, run.task_missing);
const BTN = {
  borderRadius: 8, padding: '4px 10px', fontSize: 13, cursor: 'pointer',
  border: '1px solid color-mix(in oklab, var(--ink) 15%, transparent)',
  background: 'transparent', color: 'var(--text-primary)',
};
const DANGER_BTN = { ...BTN, border: '1px solid var(--danger)', color: 'var(--danger)' };

function errText(e) {
  return fmtErr(e?.response?.data?.detail) || e?.message || 'Request failed';
}

const NOTE = { fontSize: 12, color: 'var(--text-muted)' };

/** The raw values, for support: hidden until asked for. */
function Details({ lines }) {
  return (
    <details style={NOTE}>
      <summary style={{ cursor: 'pointer' }}>Details</summary>
      {lines.filter(Boolean).map((line) => <div key={line} style={{ overflowWrap: 'anywhere' }}>{line}</div>)}
    </details>
  );
}

function LoopsTable({ loops }) {
  if (!loops.length) return <p style={{ fontSize: 13 }}>Nothing is scheduled.</p>;
  return (
    <div style={{ overflowX: 'auto' }}>
      <table style={{ width: '100%', borderCollapse: 'collapse' }}>
        <thead><tr><th style={TH}>What it does</th><th style={TH}>When</th></tr></thead>
        <tbody>
          {loops.map((l) => (
            <tr key={l.id} data-testid={`loop-${l.id}`}>
              <td style={TITLE_TD}>
                <div>{l.summary || l.name}</div>
                <Details lines={[l.summary && l.name, l.purpose, l.source, `Level ${l.level}, ${l.trigger}, gate: ${l.gate}`]} />
              </td>
              <td style={TD}>{l.cadence}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function StopControl({ run, confirming, busy, onAsk, onCancel, onConfirm }) {
  if (run.cancel_requested) return <span style={{ fontSize: 12, color: 'var(--text-muted)' }}>Stop requested</span>;
  if (!confirming) return <button type="button" style={BTN} onClick={onAsk} disabled={busy}>Stop</button>;
  return (
    <span role="group" aria-label={`Confirm stop of ${runTitle(run)}`} style={{ display: 'inline-flex', flexWrap: 'wrap', gap: 6 }}>
      <button type="button" style={DANGER_BTN} onClick={onConfirm} disabled={busy}>Confirm stop</button>
      <button type="button" style={BTN} onClick={onCancel} disabled={busy}>Keep running</button>
    </span>
  );
}

function RunsTable({ runs, now, empty, confirmId, busy, setConfirmId, onStop }) {
  if (!runs.length) return <p style={{ fontSize: 13 }}>{empty}</p>;
  return (
    <div style={{ overflowX: 'auto' }}>
      <table style={{ width: '100%', borderCollapse: 'collapse' }}>
        <thead><tr><th style={TH}>Task</th><th style={TH}>Status</th><th style={TH} /></tr></thead>
        <tbody>
          {runs.map((r) => (
            <tr key={r.run_id} data-testid={`run-${r.run_id}`}>
              <td style={TITLE_TD}>
                <div>{runTitle(r)}</div>
                <Details lines={[r.task_title !== runTitle(r) && r.task_title, r.task_id, r.run_id, r.initiated_by && `Started by ${r.initiated_by}`]} />
              </td>
              <td style={TD}><div>{plainState(r.state)}</div><div style={NOTE}>{plainAgo(r.updated_at, now)}</div></td>
              <td style={TD}>
                <StopControl run={r} busy={busy} confirming={confirmId === r.run_id}
                  onAsk={() => setConfirmId(r.run_id)} onCancel={() => setConfirmId(null)}
                  onConfirm={() => onStop(r)} />
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export default function ScheduledTasksScreen() {
  const [data, setData] = useState(null);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [confirmId, setConfirmId] = useState(null);
  const [busy, setBusy] = useState(false);
  const [now, setNow] = useState(() => Date.now());

  const load = useCallback(async () => {
    setError('');
    try {
      const r = await getScheduledTasks();
      setData(r.data);
      setNow(Date.now());
    } catch (e) {
      setError(errText(e));
    }
  }, []);

  useEffect(() => { load(); }, [load]);
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 30000);
    return () => clearInterval(timer);
  }, []);

  const handleStop = async (run) => {
    const title = runTitle(run);
    setBusy(true);
    setError('');
    setNotice('');
    try {
      const r = await stopScheduledRun(run.run_id);
      setNotice(r.data.settled ? `Stopped: ${title}` : `Stopping: ${title}. The agent finishes its current step first.`);
      setConfirmId(null);
      await load();
    } catch (e) {
      setError(errText(e));
    } finally {
      setBusy(false);
    }
  };

  const working = (data?.in_flight || []).filter((r) => isWorking(r.state));
  const waiting = (data?.in_flight || []).filter((r) => !isWorking(r.state));

  return (
    <div>
      {error && <div role="alert" style={{ ...CARD, color: 'var(--danger)' }}>{error}</div>}
      {notice && <div role="status" style={{ ...CARD, color: 'var(--success)' }}>{notice}</div>}
      {!data && !error && <p style={{ fontSize: 13 }}>Loading…</p>}
      {data && (
        <>
          {!data.ledger_enabled && <p style={{ fontSize: 13, color: 'var(--warning)' }}>Recording of runs is off, so current work cannot be shown here.</p>}
          {[['Working now', working, 'Nothing is running right now.'], ['Waiting', waiting, 'Nothing is waiting.']].map(([label, runs, empty]) => (
            <section key={label} style={CARD} aria-label={label}>
              <h3 style={{ fontSize: 15, marginBottom: 8 }}>{label} ({runs.length})</h3>
              <RunsTable runs={runs} now={now} empty={empty} confirmId={confirmId} busy={busy} setConfirmId={setConfirmId} onStop={handleStop} />
            </section>
          ))}
          <section style={CARD} aria-label="On a schedule">
            <h3 style={{ fontSize: 15, marginBottom: 8 }}>On a schedule ({data.loops.length})</h3>
            {data.loops_error && <p style={{ fontSize: 13, color: 'var(--warning)' }}>The list of schedules could not be loaded.</p>}
            <LoopsTable loops={data.loops} />
          </section>
        </>
      )}
    </div>
  );
}
