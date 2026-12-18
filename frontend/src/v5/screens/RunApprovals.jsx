import React from 'react';
import * as api from '../../api';

const POLL_MS = 5000;
const card = { border: '1px solid var(--warning)', borderRadius: 10, background: 'var(--bg-surface)', padding: 16 };
const btn = {
  padding: '6px 14px', borderRadius: 8, border: '1px solid var(--border-strong)',
  background: 'var(--bg-elevated)', color: 'var(--text-primary)', fontWeight: 600, cursor: 'pointer',
};

/** Pending step approvals of one run. Each is bound to the action hash it was opened for. */
export default function RunApprovals({ runId, onDecided }) {
  const [items, setItems] = React.useState(null);
  const [message, setMessage] = React.useState('');
  const [busy, setBusy] = React.useState(false);
  const [loadError, setLoadError] = React.useState(false);

  const load = React.useCallback(async () => {
    try {
      const { data } = await api.getRunApprovals(runId);
      setItems(data.approvals || []);
      setLoadError(false);
    } catch {
      setLoadError(true);  // keep what was shown; an empty list would read as "nothing to approve"
    }
  }, [runId]);

  // Mounted only while the run waits for approval. Keep re-reading: the run can enter the
  // wait before its approval request is written, and a sequence can reach a second gate.
  React.useEffect(() => {
    let stopped = false;
    let timer;
    const tick = async () => {
      await load();
      if (!stopped) timer = setTimeout(tick, POLL_MS);
    };
    tick();
    return () => { stopped = true; clearTimeout(timer); };
  }, [load]);

  const decide = async (approvalId, approve) => {
    setBusy(true); setMessage('');
    try {
      await api.decideRunApproval(runId, approvalId, approve);
      setMessage(approve ? 'Approved. A worker resumes the run on its next scan.' : 'Denied.');
      if (onDecided) onDecided();
    } catch (err) {
      const code = err?.response?.status;
      setMessage(code === 403 ? 'Only an admin can decide approvals.'
        : code === 409 ? 'This approval is no longer open (decided or expired).' : 'The decision failed.');
    } finally {
      setBusy(false);
      await load();
    }
  };

  if (loadError && !items?.length) {
    return (
      <div role="alert" style={{ ...card, display: 'flex', gap: 10, alignItems: 'center' }}>
        Could not load this run's approvals.
        <button style={btn} onClick={load}>Retry</button>
      </div>
    );
  }
  if (!items || items.length === 0) {
    return message ? <div role="status">{message}</div>
      : <div role="status" style={{ fontSize: 13, color: 'var(--text-muted)' }}>Waiting for the approval request to appear…</div>;
  }
  return (
    <section aria-label="Approvals" style={{ ...card, display: 'grid', gap: 10 }}>
      <strong>Waiting for your approval</strong>
      {items.map((a) => (
        <div key={a.approval_id} style={{ display: 'grid', gap: 6, fontSize: 13 }}>
          <div>{a.reason}</div>
          <div style={{ color: 'var(--text-muted)' }}>
            Step <strong>{a.target?.step}</strong> · action <code>{a.action_hash.slice(0, 12)}</code>
            {' '}· expires {new Date(a.expires_at * 1000).toLocaleString()}
          </div>
          <div style={{ display: 'flex', gap: 8 }}>
            <button style={btn} disabled={busy} onClick={() => decide(a.approval_id, true)}>Approve</button>
            <button style={btn} disabled={busy} onClick={() => decide(a.approval_id, false)}>Deny</button>
          </div>
        </div>
      ))}
      {message && <div role="status">{message}</div>}
    </section>
  );
}
