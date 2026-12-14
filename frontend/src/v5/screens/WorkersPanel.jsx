import React from 'react';
import * as api from '../../api';
import { age, stateLabel } from './runsModel';

const card = { border: '1px solid var(--border)', borderRadius: 10, background: 'var(--bg-surface)', padding: 14 };
const btn = {
  padding: '4px 12px', borderRadius: 8, border: '1px solid var(--border-strong)',
  background: 'var(--bg-elevated)', color: 'var(--text-primary)', fontWeight: 600, cursor: 'pointer',
};

/** Composition workers: who is alive, what they hold, and pause / resume / drain (admin). */
export default function WorkersPanel() {
  const [fleet, setFleet] = React.useState(null);
  const [note, setNote] = React.useState('');
  const [busy, setBusy] = React.useState(false);

  const load = React.useCallback(async () => {
    try {
      const { data } = await api.getRunWorkers();
      setFleet(data);
    } catch (err) {
      setFleet({ error: err?.response?.status === 403 ? 'admin' : 'load' });
    }
  }, []);

  React.useEffect(() => {
    load();
    const timer = setInterval(load, 15000);  // presence is refreshed by workers every 15 s
    return () => clearInterval(timer);
  }, [load]);

  const send = async (command, workerId = null) => {
    setBusy(true); setNote('');
    try {
      await api.sendWorkerCommand(command, workerId);
      setNote(`${command} sent to ${workerId || 'all workers'}.`);
    } catch {
      setNote('The command failed.');
    } finally {
      setBusy(false);
      await load();
    }
  };

  if (!fleet) return null;
  if (fleet.error === 'admin') return null;  // worker control is admin only
  if (fleet.error) {
    return (
      <div role="alert" style={{ ...card, display: 'flex', gap: 10, alignItems: 'center' }}>
        Could not load workers. <button style={btn} onClick={load}>Retry</button>
      </div>
    );
  }
  const switchText = fleet.draining ? 'Draining' : fleet.paused ? 'Paused' : 'Running';
  return (
    <section aria-label="Workers" style={{ ...card, display: 'grid', gap: 10 }}>
      <div style={{ display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap' }}>
        <strong>Workers</strong>
        <span style={{ fontSize: 13, color: 'var(--text-muted)' }}>All workers: {switchText}</span>
        <span style={{ flex: 1 }} />
        <button style={btn} disabled={busy} onClick={() => send('pause')}>Pause all</button>
        <button style={btn} disabled={busy} onClick={() => send('resume')}>Resume all</button>
        <button style={btn} disabled={busy} onClick={() => send('drain')}>Drain all</button>
      </div>
      {note && <div role="status" style={{ fontSize: 13 }}>{note}</div>}
      {fleet.workers.length === 0 ? (
        <div style={{ color: 'var(--text-muted)', fontSize: 13 }}>
          No worker has reported today. Turn on &ldquo;Run multi-step compositions in this
          process&rdquo; in Platform controls, or start one with scripts/demo_durable_qa.py.
        </div>
      ) : (
        <ul style={{ listStyle: 'none', margin: 0, padding: 0, display: 'grid', gap: 6 }}>
          {fleet.workers.map((w) => (
            <li key={w.worker_id} style={{ display: 'flex', gap: 10, alignItems: 'center', flexWrap: 'wrap', fontSize: 13 }}>
              <span style={{ fontFamily: 'var(--font-mono)' }}>{w.worker_id}</span>
              <span style={{ color: w.alive ? 'var(--success)' : 'var(--text-muted)' }}>
                {w.alive ? stateLabel(w.state) : `not seen for ${age(w.last_seen)}`}
              </span>
              <span style={{ color: 'var(--text-muted)' }}>{w.host} · pid {w.pid ?? '—'}</span>
              {w.current_run && <span style={{ fontFamily: 'var(--font-mono)' }}>on {w.current_run.slice(0, 12)}</span>}
              <span style={{ flex: 1 }} />
              <button style={btn} disabled={busy} onClick={() => send(w.command ? 'resume' : 'pause', w.worker_id)}>
                {w.command ? 'Resume' : 'Pause'}
              </button>
              <button style={btn} disabled={busy} onClick={() => send('drain', w.worker_id)}>Drain</button>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
