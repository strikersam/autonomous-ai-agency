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
import { isWorking, plainAgo, plainGate, plainLoopName, plainStarter, plainState, plainTitle } from '../plainWords';

const CARD = {
  borderRadius: 12, padding: 14, marginBottom: 14,
  background: 'color-mix(in oklab, var(--ink) 3%, transparent)',
  border: '1px solid color-mix(in oklab, var(--ink) 10%, transparent)',
};
const TH = { textAlign: 'left', padding: '6px 8px', fontSize: 12, color: 'var(--text-muted)', fontWeight: 600 };
const TD = { padding: '6px 8px', fontSize: 13, verticalAlign: 'top' };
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
        <thead><tr><th style={TH}>What it does</th><th style={TH}>When</th><th style={TH}>Asks you first</th></tr></thead>
        <tbody>
          {loops.map((l) => (
            <tr key={l.id} data-testid={`loop-${l.id}`}>
              <td style={TD}>
                <div>{plainLoopName(l.name)}</div>
                {l.purpose && <div style={NOTE}>{l.purpose}</div>}
                <Details lines={[l.name !== plainLoopName(l.name) && l.name, l.source, `Level ${l.level}, ${l.trigger}`]} />
              </td>
              <td style={TD}>{l.cadence}</td>
              <td style={TD}>{plainGate(l.gate)}</td>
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
    <span role="group" aria-label={`Confirm stop of ${plainTitle(run.task_title)}`} style={{ display: 'inline-flex', gap: 6 }}>
      <button type="button" style={DANGER_BTN} onClick={onConfirm} disabled={busy}>Confirm stop</button>
      <button type="button" style={BTN} onClick={onCancel} disabled={busy}>Keep running</button>
    </span>
  );
}

function RunsTable({ runs, empty, confirmId, busy, setConfirmId, onStop }) {
  if (!runs.length) return <p style={{ fontSize: 13 }}>{empty}</p>;
  return (
    <div style={{ overflowX: 'auto' }}>
      <table style={{ width: '100%', borderCollapse: 'collapse' }}>
        <thead><tr><th style={TH}>Task</th><th style={TH}>Status</th><th style={TH}>Started by</th><th style={TH} /></tr></thead>
        <tbody>
          {runs.map((r) => (
            <tr key={r.run_id} data-testid={`run-${r.run_id}`}>
              <td style={TD}>
                <div>{plainTitle(r.task_title)}</div>
                <Details lines={[r.task_title !== plainTitle(r.task_title) && r.task_title, r.task_id, r.run_id]} />
              </td>
              <td style={TD}><div>{plainState(r.state)}</div><div style={NOTE}>{plainAgo(r.updated_at)}</div></td>
              <td style={TD}>{plainStarter(r.initiated_by || r.owner_id)}</td>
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

  const load = useCallback(async () => {
    setError('');
    try {
      const r = await getScheduledTasks();
      setData(r.data);
    } catch (e) {
      setError(errText(e));
    }
  }, []);

  useEffect(() => { load(); }, [load]);

  const handleStop = async (run) => {
    const title = plainTitle(run.task_title);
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
              <RunsTable runs={runs} empty={empty} confirmId={confirmId} busy={busy} setConfirmId={setConfirmId} onStop={handleStop} />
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
