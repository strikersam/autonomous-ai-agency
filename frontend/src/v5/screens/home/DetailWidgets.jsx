import React from 'react';
import { Sparkline, Donut, BarChart } from '../../components/Charts';
import { Icon } from '../../AppShell';

// The technical cards behind "System details" on Home.

// Widget wrapper with per-widget loading/error states. What failed to load shows its error and
// nothing else, unless the card has a part that loaded (`partial`).
export function Widget({ partial = false, title, action, actionLabel, loading, error, errorSeverity = 'warning', onRetry, children, span = 1 }) {
  return (
    <section className="dash-widget" style={{ gridColumn: `span ${span}` }} aria-label={title}>
      <div className="dash-widget-head">
        <h3 className="dash-widget-title">{title}</h3>
        <div style={{ display: 'flex', gap: 6, alignItems: 'center' }}>
          {onRetry && error && (
            <button type="button" className="dash-link" onClick={onRetry}>Retry</button>
          )}
          {action && (
            <button type="button" className="dash-link" onClick={action}>{actionLabel || 'View all'}</button>
          )}
        </div>
      </div>
      <div className="dash-widget-body">
        {error && (
          <div role="alert" className={`dash-note ${errorSeverity === 'warning' ? 'is-warn' : 'is-bad'}`}>
            <Icon name="AlertCircle" size={16} style={{ flexShrink: 0, marginTop: 2 }}/><span>{error}</span>
          </div>
        )}
        {loading ? <SkeletonBlock/> : error && !partial ? null : children}
      </div>
    </section>
  );
}

export function SkeletonBlock() {
  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }} aria-hidden="true">
      <div className="skeleton" style={{ height: 16, width: '65%' }}/>
      <div className="skeleton" style={{ height: 12, width: '85%' }}/>
      <div className="skeleton" style={{ height: 12, width: '50%' }}/>
    </div>
  );
}

function StatusDot({ ok, pulse }) {
  return (
    <span style={{
      display: 'inline-block', width: 7, height: 7, borderRadius: '50%',
      background: ok ? 'var(--success)' : ok === false ? 'var(--danger)' : 'var(--warning)',
      flexShrink: 0,
      animation: pulse && ok ? 'pulse 2s ease-in-out infinite' : 'none',
    }}/>
  );
}

export function Pill({ label, color = 'var(--text-muted)', bg = 'color-mix(in oklab, var(--ink) 6%, transparent)', border = 'color-mix(in oklab, var(--ink) 10%, transparent)' }) {
  return (
    <span style={{
      display: 'inline-flex', alignItems: 'center', justifyContent: 'center',
      padding: '2px 7px', borderRadius: 6, fontSize:13, fontWeight: 500,
      fontVariantNumeric:'tabular-nums', textTransform: 'capitalize',
      color, background: bg, border: `1px solid ${border}`, whiteSpace: 'nowrap',
    }}>{label}</span>
  );
}

// The provider card's pill and dot, from the doctor's brain check: "Healthy" only
// when a provider can actually take a call.
const PROVIDER_STATUS = {
  healthy:  { ok: true,      pill: { label: 'Healthy',  color: 'var(--success)', bg: 'color-mix(in oklab, var(--success) 8%, transparent)', border: 'color-mix(in oklab, var(--success) 18%, transparent)' } },
  degraded: { ok: undefined, pill: { label: 'Degraded', color: 'var(--warning)' } },
  down:     { ok: false,     pill: { label: 'Not serving', color: 'var(--danger)' } },
};

export function ProviderHealthWidget({ data, loading, error, onRetry }) {
  return (
    <Widget title="Main AI provider" loading={loading} error={error} errorSeverity="warning" onRetry={onRetry}>
      <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
        {/* Provider */}
        <div style={{ padding: '12px 14px', borderRadius: 12, background: 'color-mix(in oklab, var(--accent) 5%, transparent)', border: '1px solid color-mix(in oklab, var(--accent) 12%, transparent)' }}>
          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 6 }}>
            <div style={{ display: 'flex', alignItems: 'center', gap: 7 }}>
              <StatusDot ok={PROVIDER_STATUS[data.provider.status]?.ok} pulse/>
              <span style={{ fontSize:14, fontWeight: 700, color:'var(--text-primary)' }}>{data.provider.name}</span>
            </div>
          </div>
          <div style={{ fontSize:13, fontVariantNumeric:'tabular-nums', color: 'var(--text-muted)' }}>{data.provider.model || '—'}</div>
          <div style={{ display: 'flex', gap: 6, marginTop: 8 }}>
            <Pill {...(PROVIDER_STATUS[data.provider.status] || PROVIDER_STATUS.degraded).pill}/>
          </div>
        </div>
      </div>
    </Widget>
  );
}

export function CostWidget({ data, loading, error, onRetry }) {
  const trend = data.trend || [];
  const hasTrend = trend.length >= 2;
  return (
    <Widget title="Cost and usage" loading={loading} error={error} onRetry={onRetry}>
      {/* Request-volume trend sparkline — real time-series from observability metrics */}
      {hasTrend && (
        <div style={{ marginBottom: 12 }}>
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'baseline', marginBottom: 4 }}>
            <span style={{ fontSize:13, color: 'var(--text-muted)' }}>Request volume</span>
            <span style={{ fontSize:13, fontVariantNumeric:'tabular-nums', color: 'var(--text-tertiary)' }}>{trend.length} buckets</span>
          </div>
          <Sparkline values={trend} height={48} />
        </div>
      )}
      {!data.requests ? <p className="dash-quiet">No request was recorded in the last 24 hours.</p> : (
      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(130px, 1fr))', gap: 8 }}>
        {[
          { label: 'Est. spend (24h)', value: data.spend, color: 'var(--text-primary)' },
          { label: 'Cost saved (24h)', value: data.saved, color: 'var(--success)' },
          { label: 'Requests (24h)', value: (data.requests || 0).toLocaleString(), color: 'var(--accent)' },
          { label: 'Tokens (24h)', value: data.tokens, color: 'var(--violet)' },
          { label: 'Avg tokens/req', value: data.avgTokens, color: 'var(--text-primary)' },
        ].map(m => (
          <div key={m.label} style={{ padding: '10px 12px', borderRadius: 10, background: 'color-mix(in oklab, var(--ink) 3%, transparent)', border: '1px solid color-mix(in oklab, var(--ink) 7%, transparent)' }}>
            <div style={{ fontSize:13, color: 'var(--text-muted)', marginBottom: 4 }}>{m.label}</div>
            <div style={{ fontSize: 18, fontWeight:700, color: m.color, letterSpacing: '-0.03em' }}>{m.value}</div>
          </div>
        ))}
      </div>
      )}
    </Widget>
  );
}

export function TaskDistributionWidget({ breakdown, total, loading, error, onRetry }) {
  return (
    <Widget title="Tasks by status" loading={loading} error={error} onRetry={onRetry}>
      {total === 0 && !loading && !error ? (
        <div style={{ fontSize:13, color: 'var(--text-muted)', fontVariantNumeric:'tabular-nums', lineHeight: 1.6 }}>
          No tasks tracked yet — create one from the Tasks screen to see the breakdown.
        </div>
      ) : (
        <Donut data={breakdown} centerLabel="tasks" />
      )}
    </Widget>
  );
}

export function RateLimiterWidget({ providers, loading, error, onRetry }) {
  const entries = Object.entries(providers || {});
  return (
    <Widget title="Rate-limit pacing" loading={loading} error={error} errorSeverity="warning" onRetry={onRetry}>
      {entries.length === 0 && !loading && !error && (
        <div style={{ fontSize:13, color: 'var(--text-muted)', fontVariantNumeric:'tabular-nums', lineHeight: 1.6 }}>
          No provider has reported rate-limit headers yet. Proactive pacing engages automatically the moment one does.
        </div>
      )}
      <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
        {entries.map(([id, q]) => {
          const pct = q.limit_requests ? Math.round(((q.remaining_requests ?? q.limit_requests) / q.limit_requests) * 100) : null;
          const low = pct != null && pct <= 15;
          return (
            <div key={id} style={{ padding: '9px 12px', borderRadius: 11, background: 'color-mix(in oklab, var(--ink) 2.5%, transparent)', border: '1px solid color-mix(in oklab, var(--ink) 7%, transparent)' }}>
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: pct != null ? 5 : 0 }}>
                <span style={{ fontSize:13, fontWeight: 700, color: 'var(--text-primary)', textTransform: 'capitalize' }}>{id}</span>
                {pct != null
                  ? <Pill label={`${pct}% left`} color={low ? 'var(--danger)' : 'var(--success)'} bg={low ? 'color-mix(in oklab, var(--danger) 8%, transparent)' : 'color-mix(in oklab, var(--success) 8%, transparent)'} border={low ? 'color-mix(in oklab, var(--danger) 20%, transparent)' : 'color-mix(in oklab, var(--success) 18%, transparent)'} />
                  : <Pill label="tracking" />}
              </div>
              {pct != null && (
                <div style={{ height: 5, borderRadius: 999, background: 'color-mix(in oklab, var(--ink) 8%, transparent)' }}>
                  <div style={{ height: '100%', borderRadius: 999, width: `${pct}%`, background: low ? 'var(--danger)' : 'linear-gradient(90deg,var(--success),var(--accent))', transition: 'width 0.8s ease' }} />
                </div>
              )}
              <div style={{ display: 'flex', gap: 10, marginTop: 5, fontSize:13, fontVariantNumeric:'tabular-nums', color: 'var(--text-muted)' }}>
                {q.reset_requests_in_s != null && <span>reset in {q.reset_requests_in_s}s</span>}
                <span>updated {q.updated_s_ago}s ago</span>
              </div>
            </div>
          );
        })}
      </div>
    </Widget>
  );
}

export function CostBreakdownWidget({ data, loading, error, onRetry }) {
  const tagged = Object.entries(data.by_tag || {}).filter(([, v]) => (v.calls || 0) > 0);
  // Free-tier models cost $0, which would flatten every bar to the chart's
  // minimum height and make the widget look empty. Chart call volume instead.
  const hasSpend = tagged.some(([, v]) => (v.estimated_cost_usd || 0) > 0);
  const metric = hasSpend ? 'estimated_cost_usd' : 'calls';
  const rows = tagged
    .sort((a, b) => (b[1][metric] || 0) - (a[1][metric] || 0))
    .slice(0, 6)
    .map(([tag, v]) => ({
      label: tag.replace(/_/g, ' '),
      value: hasSpend ? Number((v.estimated_cost_usd || 0).toFixed(4)) : (v.calls || 0),
    }));
  const total = data.totals || {};
  return (
    <Widget title={hasSpend || rows.length === 0 ? 'Spend by task type' : 'Calls by task type'} loading={loading} error={error} onRetry={onRetry}>
      {rows.length === 0 && !loading && !error && (
        <div style={{ fontSize:13, color: 'var(--text-muted)', fontVariantNumeric:'tabular-nums', lineHeight: 1.6 }}>
          No model calls recorded in the last 24 hours.
        </div>
      )}
      {rows.length > 0 && <BarChart data={rows} height={100} />}
      {rows.length > 0 && (
        <div style={{ display: 'flex', justifyContent: 'space-between', marginTop: 10, fontSize:13, fontVariantNumeric:'tabular-nums', color: 'var(--text-muted)' }}>
          <span>{total.calls ?? 0} calls tracked</span>
          <span>{hasSpend ? `$${(total.estimated_cost_usd ?? 0).toFixed(4)} est. spend` : 'free tier · $0.00 spend'}</span>
        </div>
      )}
    </Widget>
  );
}
