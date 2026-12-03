/**
 * ScheduledTasksScreen — admin view of the scheduled loop fleet and in-flight
 * runs, with a stop action that needs a second, explicit confirmation.
 *
 * Inline styles like every other v5 screen (see ControlsScreen for why).
 * Backend: backend/scheduled_tasks_router.py. Stop reuses the run-tree
 * cancellation: a run with no worker settles at once, a running one is
 * flagged and its worker stops at the next check.
 */
import React, { useCallback, useEffect, useState } from 'react';
import { fmtErr, getScheduledTasks, stopScheduledRun } from '../../api';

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

function LoopsTable({ loops }) {
  if (!loops.length) return <p style={{ fontSize: 13 }}>No loops catalogued.</p>;
  return (
    <div style={{ overflowX: 'auto' }}>
      <table style={{ width: '100%', borderCollapse: 'collapse' }}>
        <thead><tr><th style={TH}>Loop</th><th style={TH}>Trigger</th><th style={TH}>Cadence</th><th style={TH}>Level</th><th style={TH}>Gate</th></tr></thead>
        <tbody>
          {loops.map((l) => (
            <tr key={l.id} data-testid={`loop-${l.id}`}>
              <td style={TD}><div>{l.name}</div><div style={{ fontSize: 12, color: 'var(--text-muted)' }}>{l.source}</div></td>
              <td style={TD}>{l.trigger}</td>
              <td style={TD}>{l.cadence}</td>
              <td style={TD}>{l.level}</td>
              <td style={TD}>{l.gate}</td>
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
    <span role="group" aria-label={`Confirm stop of ${run.run_id}`} style={{ display: 'inline-flex', gap: 6 }}>
      <button type="button" style={DANGER_BTN} onClick={onConfirm} disabled={busy}>Confirm stop</button>
      <button type="button" style={BTN} onClick={onCancel} disabled={busy}>Keep running</button>
    </span>
  );
}

function RunsTable({ runs, confirmId, busy, setConfirmId, onStop }) {
  if (!runs.length) return <p style={{ fontSize: 13 }}>Nothing in flight.</p>;
  return (
    <div style={{ overflowX: 'auto' }}>
      <table style={{ width: '100%', borderCollapse: 'collapse' }}>
        <thead><tr><th style={TH}>Task</th><th style={TH}>State</th><th style={TH}>Started by</th><th style={TH} /></tr></thead>
        <tbody>
          {runs.map((r) => (
            <tr key={r.run_id} data-testid={`run-${r.run_id}`}>
              <td style={TD}><div>{r.task_title || r.run_id}</div><div style={{ fontSize: 12, color: 'var(--text-muted)' }}>{r.run_id}</div></td>
              <td style={TD}>{r.state}</td>
              <td style={TD}>{r.initiated_by || r.owner_id || '—'}</td>
              <td style={TD}>
                <StopControl run={r} busy={busy} confirming={confirmId === r.run_id}
                  onAsk={() => setConfirmId(r.run_id)} onCancel={() => setConfirmId(null)}
                  onConfirm={() => onStop(r.run_id)} />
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

  const handleStop = async (runId) => {
    setBusy(true);
    setError('');
    setNotice('');
    try {
      const r = await stopScheduledRun(runId);
      setNotice(r.data.settled ? `Run ${runId} stopped.` : `Stop requested for ${runId}; its worker will stop at the next check.`);
      setConfirmId(null);
      await load();
    } catch (e) {
      setError(errText(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div>
      {error && <div role="alert" style={{ ...CARD, color: 'var(--danger)' }}>{error}</div>}
      {notice && <div role="status" style={{ ...CARD, color: 'var(--success)' }}>{notice}</div>}
      {!data && !error && <p style={{ fontSize: 13 }}>Loading…</p>}
      {data && (
        <>
          <section style={CARD} aria-label="In-flight runs">
            <h3 style={{ fontSize: 15, marginBottom: 8 }}>In flight ({data.in_flight.length})</h3>
            {!data.ledger_enabled && <p style={{ fontSize: 13, color: 'var(--warning)' }}>The run ledger is off, so runs are not recorded here.</p>}
            <RunsTable runs={data.in_flight} confirmId={confirmId} busy={busy} setConfirmId={setConfirmId} onStop={handleStop} />
          </section>
          <section style={CARD} aria-label="Scheduled loops">
            <h3 style={{ fontSize: 15, marginBottom: 8 }}>Scheduled loops ({data.loops.length})</h3>
            {data.loops_error && <p style={{ fontSize: 13, color: 'var(--warning)' }}>The loop registry could not be loaded.</p>}
            <LoopsTable loops={data.loops} />
          </section>
        </>
      )}
    </div>
  );
}
