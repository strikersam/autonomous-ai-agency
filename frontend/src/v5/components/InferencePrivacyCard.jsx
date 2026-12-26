import React from 'react';
import * as api from '../../api';

const card = { border: '1px solid var(--border)', borderRadius: 12, background: 'var(--bg-surface)', padding: 16, display: 'grid', gap: 12 };
const muted = { fontSize: 13, color: 'var(--text-muted)' };
const btn = {
  padding: '5px 12px', borderRadius: 8, border: '1px solid var(--border-strong)',
  background: 'var(--bg-elevated)', color: 'var(--text-primary)', fontWeight: 600, cursor: 'pointer',
};

function warmFailure(model, status) {
  if (status === 403) return 'Only an admin can load a model.';
  if (status === 404) return `${model} was not loaded: that local provider was not found.`;
  if (status === 409) return `${model} was not loaded (not installed, too big for free memory, or the server refused); see the local model status.`;
  return `${model} was not loaded. The request failed; try again.`;
}

export const MODES = [
  { id: 'local_only', title: 'Local only', text: 'Only models on this machine or your private network. Prompts do not leave it.' },
  { id: 'local_first_free_cloud', title: 'Local first, then free cloud', text: 'Free cloud tiers when no local model can answer. Free tiers may log or train on prompts.' },
  { id: 'explicit_paid', title: 'Explicit paid', text: 'Every provider, including paid ones, which still also need "Paid allowed" in the paid access switch. Can cost money.' },
];

const CLASS_LABEL = {
  local_free: 'Local, free', cloud_free_tier: 'Free cloud tier', promotional_credit: 'Promotional credit',
  paid: 'Paid', unknown_billing: 'Billing unknown',
};

/**
 * Which providers may be called (PROVIDER_PRIVACY_MODE), what each costs, and local model status.
 * On the Providers screen it shows that screen's policy (``policy``), asks the screen to
 * re-read it (``reloadPolicy``) and saves the mode through it (``savePrivacyMode``), so the
 * screen alone orders reads and writes and the paid access switch and this card never show
 * different states; alone it loads its own. A ``privacy_mode`` of null means the screen
 * could not confirm the mode: the card says so and never treats a mode as current.
 */
export default function InferencePrivacyCard({
  policy: shared = null, reloadPolicy = null, savePrivacyMode = null,
}) {
  const [own, setOwn] = React.useState(null);
  const policy = reloadPolicy ? shared : own;
  const radios = React.useRef([]);
  const [local, setLocal] = React.useState(null);
  const [pending, setPending] = React.useState(null);  // mode awaiting paid confirmation
  const [message, setMessage] = React.useState('');
  const [busy, setBusy] = React.useState(false);

  const load = React.useCallback(async () => {
    try {
      if (reloadPolicy) await reloadPolicy();
      else setOwn((await api.getProviderPolicy()).data);
    } catch { setOwn({ error: true }); }
    try { setLocal((await api.getLocalInferenceStatus()).data); } catch { setLocal(null); }
  }, [reloadPolicy]);

  // Radio group keyboard: arrows, Home and End move focus; Space or Enter chooses (choosing
  // saves, and paid needs a confirmation, so focus alone never changes the mode).
  const onRadioKey = (event, index) => {
    const last = MODES.length - 1;
    const next = { ArrowRight: index + 1, ArrowDown: index + 1, ArrowLeft: index - 1,
      ArrowUp: index - 1, Home: 0, End: last }[event.key];
    if (next === undefined) return;
    event.preventDefault();
    radios.current[(next + MODES.length) % MODES.length]?.focus();
  };

  React.useEffect(() => { load(); }, [load]);

  const save = async (mode) => {
    setBusy(true); setMessage(''); setPending(null);
    try {
      if (savePrivacyMode) await savePrivacyMode(mode);
      else await api.setPlatformControls({ PROVIDER_PRIVACY_MODE: mode });
      setMessage(`Privacy mode set to ${MODES.find((m) => m.id === mode)?.title}.`);
      await load();
    } catch (err) {
      setMessage(err?.response?.status === 403 ? 'Only an admin can change this.' : 'Could not save the mode.');
    } finally { setBusy(false); }
  };

  const choose = (mode) => {
    if (busy || !policy || mode === policy.privacy_mode) return;
    if (mode === 'explicit_paid') { setPending(mode); return; }  // paid needs a second, explicit click
    save(mode);
  };

  const warm = async (providerId, model) => {
    setBusy(true); setMessage('');
    try {
      const { data } = await api.warmLocalModel(providerId, model);
      setMessage(data.already ? `${model} is already loaded.` : `${model} loaded.`);
      await load();
    } catch (err) { setMessage(warmFailure(model, err?.response?.status)); }
    finally { setBusy(false); }
  };

  if (!policy) return null;
  if (policy.error) return <div role="alert" style={card}>Could not load the inference policy.</div>;
  const byClass = {};
  (policy.billing || []).forEach((row) => { (byClass[row.billing] = byClass[row.billing] || []).push(row.id); });
  return (
    <section aria-label="Inference privacy" style={card}>
      <div>
        <strong>Where model calls may go</strong>
        <div style={muted}>Applies to every model call: chat, agents, scheduled work and recovery.</div>
      </div>
      <div role="radiogroup" aria-label="Privacy mode" style={{ display: 'grid', gap: 8, gridTemplateColumns: 'repeat(auto-fit, minmax(220px, 1fr))' }}>
        {MODES.map((m, i) => {
          const on = policy.privacy_mode === m.id;
          const anyOn = MODES.some((x) => x.id === policy.privacy_mode);
          return (
            <button key={m.id} role="radio" aria-checked={on} disabled={busy} onClick={() => choose(m.id)}
              ref={(el) => { radios.current[i] = el; }} tabIndex={on || (!anyOn && i === 0) ? 0 : -1}
              onKeyDown={(e) => onRadioKey(e, i)}
              style={{ ...btn, textAlign: 'left', padding: 12, border: `1px solid ${on ? 'var(--accent)' : 'var(--border-strong)'}` }}>
              <div style={{ fontWeight: 700 }}>{m.title}{on ? ' (current)' : ''}</div>
              <div style={{ ...muted, fontWeight: 400 }}>{m.text}</div>
            </button>
          );
        })}
      </div>
      {pending && (
        <div role="alertdialog" aria-label="Confirm paid providers" style={{ border: '1px solid var(--danger)', borderRadius: 10, padding: 12, display: 'grid', gap: 8 }}>
          <div>Allowing paid providers can spend money on every model call that reaches one. Continue?</div>
          <div style={{ display: 'flex', gap: 8 }}>
            <button style={{ ...btn, borderColor: 'var(--danger)' }} onClick={() => save(pending)}>Yes, allow paid providers</button>
            <button style={btn} onClick={() => setPending(null)}>Cancel</button>
          </div>
        </div>
      )}
      {message && <div role="status" style={{ fontSize: 13 }}>{message}</div>}
      {policy.privacy_mode == null && (
        <div role="alert" style={{ fontSize: 13, display: 'flex', gap: 10, alignItems: 'center' }}>
          The current privacy mode is <strong>unknown</strong> (it could not be re-read).
          <button style={btn} onClick={load}>Retry</button>
        </div>
      )}
      {policy.allow_paid_effective == null ? (
        <div role="status" style={{ fontSize: 13, display: 'flex', gap: 10, alignItems: 'center' }}>
          Whether paid calls are allowed is <strong>unknown</strong> (the policy could not be read).
          <button style={btn} onClick={load}>Retry</button>
        </div>
      ) : (
        <div style={{ fontSize: 13 }}>
          Paid calls are currently <strong>{policy.allow_paid_effective ? 'allowed' : 'blocked'}</strong>.
        </div>
      )}
      <details>
        <summary style={{ cursor: 'pointer', fontSize: 13 }}>Billing class of each provider</summary>
        <dl style={{ margin: '8px 0 0', display: 'grid', gap: 6, fontSize: 13 }}>
          {Object.entries(byClass).map(([klass, ids]) => (
            <div key={klass}><dt style={{ fontWeight: 700 }}>{CLASS_LABEL[klass] || klass}</dt><dd style={{ margin: 0, color: 'var(--text-secondary)' }}>{ids.join(', ')}</dd></div>
          ))}
        </dl>
      </details>
      {local && (
        <div style={{ display: 'grid', gap: 8 }}>
          <strong style={{ fontSize: 14 }}>Local models</strong>
          {local.endpoints.map((e) => (
            <div key={e.provider_id} style={{ fontSize: 13 }}>
              <span style={{ fontWeight: 700 }}>{e.provider_id}</span>{' '}
              <span style={{ color: e.reachable ? 'var(--success)' : 'var(--text-muted)' }}>
                {e.reachable ? `reachable, ${e.models.length} model(s)` : `not reachable (${e.failure})`}
              </span>
              {e.models.map((m) => (
                <div key={m.name} style={{ display: 'flex', gap: 8, alignItems: 'center', paddingLeft: 12, flexWrap: 'wrap' }}>
                  <code>{m.name}</code>
                  <span style={muted}>{(m.capabilities || []).join(', ')}{m.loaded ? ' · loaded' : ''}</span>
                  {!m.loaded && e.kind === 'ollama' && (
                    <button style={btn} disabled={busy} onClick={() => warm(e.provider_id, m.name)}>Load</button>
                  )}
                </div>
              ))}
            </div>
          ))}
          <div style={{ fontSize: 13 }}>
            {local.recommendations.map((r) => (
              <div key={r.role}>
                <strong>{r.role}</strong>: {r.model || 'none installed'}
                {r.suggest_pull && <span style={muted}> (you can run <code>{r.suggest_pull}</code>; nothing is downloaded for you)</span>}
              </div>
            ))}
          </div>
        </div>
      )}
    </section>
  );
}
