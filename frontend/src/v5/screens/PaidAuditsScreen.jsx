import React from 'react';
import * as api from '../../api';

// PaidAuditsScreen: sell and deliver a website audit, in test mode
// (services/audit_orders.py). Admin-only; no real payment is possible here.

const LINE = '1px solid color-mix(in oklab, var(--ink) 14%, transparent)';
const POLL_MS = 3000;
const STATUS = {
  awaiting_payment: 'Waiting for payment',
  paid: 'Paid',
  auditing: 'Audit running…',
  delivered: 'Delivered',
  failed: 'Not delivered',
};
const EMPTY = { business_name: '', country: 'IT', website_url: '', repo_url: '' };
const FIELDS = [
  { key: 'business_name', label: 'Business name', required: true, minLength: 2, maxLength: 120 },
  { key: 'country', label: 'Country (2 letters)', required: true, pattern: '[A-Za-z]{2}', maxLength: 2 },
  { key: 'website_url', label: 'Website address', required: true, type: 'url', placeholder: 'https://' },
  { key: 'repo_url', label: 'Public GitHub repository (optional)', type: 'url', placeholder: 'https://github.com/owner/name' },
];

const price = (cents, currency) =>
  new Intl.NumberFormat('en-IE', { style: 'currency', currency }).format(cents / 100);

const errorText = (e, fallback) => api.fmtErr(e?.response?.data?.detail) || fallback;

function Button({ children, primary, ...props }) {
  return (
    <button
      type="button"
      {...props}
      style={{
        fontSize: 14, fontWeight: 600, padding: '9px 14px', borderRadius: 10, border: primary ? 'none' : LINE,
        background: primary ? 'var(--accent)' : 'transparent', color: primary ? 'var(--on-accent)' : 'var(--text)',
        opacity: props.disabled ? 0.55 : 1, cursor: props.disabled ? 'not-allowed' : 'pointer',
      }}
    >
      {children}
    </button>
  );
}

function OrderCard({ order, busy, payments, onAct }) {
  const waiting = order.status === 'awaiting_payment';
  return (
    <li style={{ border: LINE, borderRadius: 14, padding: '14px 16px', listStyle: 'none' }}>
      <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8, justifyContent: 'space-between' }}>
        <strong style={{ overflowWrap: 'anywhere' }}>{order.business_name}</strong>
        <span role="status">{STATUS[order.status]}</span>
      </div>
      <p style={{ margin: '4px 0', fontSize: 14, color: 'var(--text-muted)', overflowWrap: 'anywhere' }}>
        {order.website_url}{order.repo_url && ` + ${order.repo_url}`} · {price(order.price_cents, order.currency)}
      </p>
      {order.status === 'delivered' && (
        <p style={{ margin: '4px 0', fontSize: 14 }}>
          Score {Math.round(order.health_score)} of 100, {order.pages_crawled} pages read
          {order.code_findings != null && `, ${order.code_findings} places to change in the code`}
        </p>
      )}
      {order.note && <p style={{ margin: '4px 0', fontSize: 14 }}>{order.note}</p>}
      <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8, marginTop: 8 }}>
        {waiting && payments && order.approve_url && (
          <a href={order.approve_url} target="_blank" rel="noopener noreferrer" style={{ alignSelf: 'center', fontSize: 14 }}>
            1. Approve in the PayPal sandbox
          </a>
        )}
        {waiting && payments && (
          <Button primary disabled={busy} onClick={() => onAct(order.order_id, api.payAuditOrder)}>
            {order.approve_url ? '2. Confirm payment' : 'Simulate payment'}
          </Button>
        )}
        {['paid', 'failed'].includes(order.status) && (
          <Button primary disabled={busy} onClick={() => onAct(order.order_id, api.rerunAuditOrder)}>Run audit again</Button>
        )}
        {order.status === 'delivered' && (
          <Button disabled={busy} onClick={() => onAct(order.order_id, api.downloadAuditReport)}>Download report</Button>
        )}
      </div>
    </li>
  );
}

function OrderForm({ busy, onCreate, label }) {
  const [form, setForm] = React.useState(EMPTY);
  const submit = async (e) => {
    e.preventDefault();
    if (await onCreate({ ...form, country: form.country.toUpperCase() })) setForm(EMPTY);
  };
  return (
    <form onSubmit={submit} style={{ border: LINE, borderRadius: 14, padding: '14px 16px', display: 'grid', gap: 12 }}>
      {FIELDS.map(({ key, label: text, ...input }) => (
        <label key={key} style={{ display: 'grid', gap: 4, fontSize: 14 }}>
          {text}
          <input
            {...input}
            value={form[key]}
            onChange={(e) => setForm((f) => ({ ...f, [key]: e.target.value }))}
            style={{ padding: '9px 11px', borderRadius: 10, border: LINE, background: 'transparent', color: 'var(--text)', fontSize: 16, minWidth: 0 }}
          />
        </label>
      ))}
      <p style={{ margin: 0, fontSize: 13, color: 'var(--text-muted)' }}>
        With a repository the audit also reads the source code, read-only, and lists the files and lines to change.
      </p>
      <div><Button type="submit" primary disabled={busy}>{label}</Button></div>
    </form>
  );
}

export default function PaidAuditsScreen({ onOpenSettings }) {
  const [shop, setShop] = React.useState(null);
  const [error, setError] = React.useState('');
  const [busy, setBusy] = React.useState(false);

  const load = React.useCallback(async () => {
    try {
      setShop((await api.getAuditCheckout()).data);
    } catch (e) {
      setError(errorText(e, 'The orders could not be loaded.'));
    }
  }, []);
  React.useEffect(() => { load(); }, [load]);

  const running = !!shop?.orders.some((o) => o.status === 'auditing');
  React.useEffect(() => {
    if (!running) return undefined;
    const timer = setInterval(load, POLL_MS);
    return () => clearInterval(timer);
  }, [running, load]);

  const act = async (call) => {
    setBusy(true); setError('');
    try {
      await call();
      await load();
      return true;
    } catch (e) {
      setError(errorText(e, 'That did not work. Try again.'));
      await load(); // a refusal can mean that the payment switch or the order changed
      return false;
    } finally {
      setBusy(false);
    }
  };

  return (
    <div style={{ display: 'grid', gap: 16, maxWidth: 760, margin: '0 auto', padding: '20px 16px 32px' }}>
      <div>
        <h2 style={{ fontSize: 18, fontWeight: 600, margin: 0 }}>Paid audits</h2>
        <p style={{ fontSize: 14, margin: '6px 0 0', padding: '10px 12px', border: '1px solid var(--accent)', borderRadius: 10 }}>
          <strong>Test mode.</strong> No real money moves and no invoice is issued.
          {shop && !shop.paypal_sandbox && ' The PayPal sandbox is not connected, so payments are simulated.'}
        </p>
      </div>
      {error && <p role="alert" style={{ margin: 0, color: 'var(--danger)', fontSize: 14 }}>{error}</p>}
      {shop && (
        <>
          {shop.payments_enabled ? (
            <OrderForm
              busy={busy}
              label={`Order audit for ${price(shop.price_cents, shop.currency)}`}
              onCreate={(order) => act(() => api.createAuditOrder(order))}
            />
          ) : (
            <div style={{ border: LINE, borderRadius: 14, padding: '14px 16px', display: 'grid', gap: 10 }}>
              <p style={{ margin: 0, fontSize: 14 }}>
                Payments are off, so no new orders are taken. To take them, search for “audit payments” in Platform controls and turn it on.
              </p>
              <div><Button primary onClick={onOpenSettings}>Open Platform controls</Button></div>
            </div>
          )}
          {shop.orders.length === 0
            ? <p style={{ margin: 0, fontSize: 14, color: 'var(--text-muted)' }}>No orders yet.</p>
            : (
              <ul style={{ display: 'grid', gap: 12, margin: 0, padding: 0 }}>
                {shop.orders.map((o) => <OrderCard key={o.order_id} order={o} busy={busy} payments={shop.payments_enabled} onAct={(id, call) => act(() => call(id))} />)}
              </ul>
            )}
        </>
      )}
    </div>
  );
}
