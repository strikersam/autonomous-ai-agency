import React from 'react';
import * as api from '../../api';
import { COMPANY_ID_KEY } from './CompanyScreen';

// Your market: news that matters to the company, its competitors and the phrases followed in
// the news. The server fills the lists and writes the briefing (services/market_watch.py);
// what a person adds or changes here is theirs and stays (auto: false).

const POLL_MS = 5000;
const TABS = [['briefing', 'Briefing'], ['competitors', 'Competitors'], ['keywords', 'Trend keywords']];
const mix = (color, pct) => `color-mix(in oklab, var(--${color}) ${pct}%, transparent)`;
const box = { borderRadius: 14, border: `1px solid ${mix('ink', 9)}`, background: mix('ink', 3), padding: 14 };
const input = { padding: '9px 12px', borderRadius: 10, background: mix('ink', 5), border: `1px solid ${mix('ink', 12)}`,
  color: 'var(--text-primary)', fontSize: 14, minWidth: 0 };
const button = (color = 'accent') => ({ padding: '8px 14px', borderRadius: 10, fontSize: 13, fontWeight: 700, cursor: 'pointer',
  color: `var(--${color})`, background: mix(color, 12), border: `1px solid ${mix(color, 28)}`, whiteSpace: 'nowrap' });
const muted = { fontSize: 13, color: 'var(--text-muted)', lineHeight: 1.6 };

// Accept "competitor.com" as well as full URLs; only http(s) is ever linked.
const safeHref = url => {
  const u = String(url || '').trim();
  if (!u) return undefined;
  try {
    const p = new URL(/^https?:\/\//i.test(u) ? u : `https://${u}`);
    return /^https?:$/.test(p.protocol) ? p.href : undefined;
  } catch { return undefined; }
};
const errorText = e => (e?.response?.data?.detail && api.fmtErr(e.response.data.detail)) || e?.message || 'unknown error';
const isAuto = e => e.auto ?? String(e.id || '').startsWith('k-default-');
const isOn = e => (Array.isArray(e.tracked) ? e.tracked.length > 0 : !!e.tracked);

function Entry({ entry, title, href, note, onToggle, onRemove }) {
  const on = isOn(entry);
  return (
    <div style={{ ...box, display: 'flex', alignItems: 'flex-start', gap: 10, marginBottom: 8, opacity: on ? 1 : 0.65 }}>
      <div style={{ flex: 1, minWidth: 0 }}>
        <div style={{ fontSize: 14, fontWeight: 600, color: 'var(--text-primary)', overflowWrap: 'anywhere' }}>{title}</div>
        {href !== undefined && (
          <a href={safeHref(href)} target="_blank" rel="noopener noreferrer" style={{ fontSize: 13, color: 'var(--accent)' }}>{href}</a>
        )}
        {note && <div style={muted}>{note}</div>}
        <div style={muted}>{isAuto(entry) ? 'Suggested by the agency' : 'Set by you'}</div>
      </div>
      <button onClick={onToggle} aria-pressed={on} style={button(on ? 'success' : 'ink')}>{on ? 'Following' : 'Follow'}</button>
      <button onClick={onRemove} aria-label={`Remove ${title}`} style={button('danger')}>✕</button>
    </div>
  );
}

function Briefing({ market, companyId, onRefresh }) {
  const [tasks, setTasks] = React.useState({});
  const addTask = async (point, i) => {
    setTasks(t => ({ ...t, [i]: 'saving' }));
    try {
      await api.createTask({
        title: point.action.slice(0, 120), task_type: 'general', priority: 'medium', tags: [`company:${companyId}`],
        description: `${point.action}\n\nWhy: ${point.text}\nSource: ${point.title} ${point.url}`,
      });
      setTasks(t => ({ ...t, [i]: 'done' }));
    } catch (e) {
      setTasks(t => ({ ...t, [i]: `Could not create the task: ${errorText(e)}` }));
    }
  };
  const { points = [], news = [], updated_at: at, running, problem } = market || {};
  return (
    <div>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 10, marginBottom: 12 }}>
        <span style={muted}>
          {running ? 'Reading the news and checking competitors. This takes a few minutes.'
            : at ? `Updated ${new Date(at * 1000).toLocaleString()}. Renewed every day.` : 'Not written yet. It is renewed every day.'}
        </span>
        <button onClick={onRefresh} disabled={running} style={{ ...button(), opacity: running ? 0.5 : 1 }}>{running ? 'Working…' : 'Update now'}</button>
      </div>
      {problem && <div role="status" style={{ ...box, color: 'var(--warning)', fontSize: 13, marginBottom: 12 }}>{problem}</div>}
      {points.map((p, i) => (
        <div key={p.url} style={{ ...box, marginBottom: 10 }}>
          <div style={{ fontSize: 14, color: 'var(--text-primary)', lineHeight: 1.6 }}>{p.text}</div>
          <a href={safeHref(p.url)} target="_blank" rel="noopener noreferrer" style={{ fontSize: 13, color: 'var(--accent)' }}>{p.title}</a>
          {p.action && (
            <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap', marginTop: 10 }}>
              <span style={{ flex: '1 1 220px', fontSize: 13, color: 'var(--text-secondary)' }}><strong>You could:</strong> {p.action}</span>
              {tasks[i] === 'done' ? <span style={muted}>Task created</span>
                : <button onClick={() => addTask(p, i)} disabled={tasks[i] === 'saving'} style={button('success')}>Create task</button>}
            </div>
          )}
          {tasks[i] && !['saving', 'done'].includes(tasks[i]) && <div style={{ color: 'var(--danger)', fontSize: 13 }}>{tasks[i]}</div>}
        </div>
      ))}
      {!running && !problem && at && points.length === 0 && (
        <div style={{ ...box, ...muted }}>Nothing in the news of the last two weeks matters enough to act on.</div>
      )}
      {news.length > 0 && (
        <details style={{ marginTop: 14 }}>
          <summary style={{ ...muted, cursor: 'pointer' }}>All {news.length} articles read</summary>
          <ul style={{ paddingLeft: 18 }}>
            {news.map(n => (
              <li key={n.url} style={muted}><a href={safeHref(n.url)} target="_blank" rel="noopener noreferrer" style={{ color: 'var(--accent)' }}>{n.title}</a> ({n.about})</li>
            ))}
          </ul>
        </details>
      )}
    </div>
  );
}

function Competitors({ list, onChange }) {
  const [name, setName] = React.useState('');
  const [url, setUrl] = React.useState('');
  const add = () => {
    if (!name.trim() || !safeHref(url)) return;
    const entry = { id: `c-${Date.now()}`, name: name.trim(), url: url.trim(), tracked: ['features', 'pricing'], auto: false };
    onChange(now => [...now, entry]);
    setName(''); setUrl('');
  };
  return (
    <div>
      <p style={muted}>The agency finds these from your company profile and priorities, and checks that each website exists. News about the ones you follow goes into the briefing. Add your own or remove any; yours are never replaced.</p>
      <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', marginBottom: 14 }}>
        <input value={name} onChange={e => setName(e.target.value)} placeholder="Company name" aria-label="Company name" style={{ ...input, flex: '1 1 160px' }} />
        <input value={url} onChange={e => setUrl(e.target.value)} placeholder="Website, e.g. competitor.com" aria-label="Website" style={{ ...input, flex: '1 1 200px' }} />
        <button onClick={add} style={button()}>Add competitor</button>
      </div>
      {list.length === 0 && <div style={{ ...box, ...muted }}>No competitors yet. The agency adds them with its next update.</div>}
      {list.map(c => (
        <Entry key={c.id} entry={c} title={c.name} href={c.url || ''} note={c.description || c.industry}
          onToggle={() => onChange(now => now.map(x => (x.id === c.id ? { ...x, auto: false, tracked: isOn(x) ? [] : ['features', 'pricing'] } : x)))}
          onRemove={() => onChange(now => now.filter(x => x.id !== c.id))} />
      ))}
    </div>
  );
}

function Keywords({ list, onChange }) {
  const [word, setWord] = React.useState('');
  const add = () => {
    const keyword = word.trim();
    if (!keyword || list.some(k => k.keyword.toLowerCase() === keyword.toLowerCase())) return;
    const entry = { id: `k-${Date.now()}`, keyword, category: 'Yours', tracked: true, auto: false };
    onChange(now => [...now, entry]);
    setWord('');
  };
  return (
    <div>
      <p style={muted}>The agency searches the news for these phrases every day, and renews its own suggestions every week from your company profile and priorities. The ones you add or change stay.</p>
      <div style={{ display: 'flex', gap: 8, marginBottom: 14 }}>
        <input value={word} onChange={e => setWord(e.target.value)} onKeyDown={e => e.key === 'Enter' && add()}
          placeholder="Phrase to follow in the news" aria-label="Phrase to follow in the news" style={{ ...input, flex: 1 }} />
        <button onClick={add} style={button()}>Add keyword</button>
      </div>
      {list.length === 0 && <div style={{ ...box, ...muted }}>No keywords yet. The agency adds them with its next update.</div>}
      {list.map(k => (
        <Entry key={k.id} entry={k} title={k.keyword} note={k.why}
          onToggle={() => onChange(now => now.map(x => (x.id === k.id ? { ...x, auto: false, tracked: !isOn(x) } : x)))}
          onRemove={() => onChange(now => now.filter(x => x.id !== k.id))} />
      ))}
    </div>
  );
}

function IntelligenceScreen() {
  const [companyId, setCompanyId] = React.useState(() => { try { return localStorage.getItem(COMPANY_ID_KEY); } catch { return null; } });
  const [company, setCompany] = React.useState(null);
  const [market, setMarket] = React.useState(null);
  const [tab, setTab] = React.useState('briefing');
  const [error, setError] = React.useState('');
  const [noCompany, setNoCompany] = React.useState(false);

  const load = React.useCallback(async id => {
    try {
      const [co, mk] = await Promise.all([api.getCompany(id), api.getMarket(id)]);
      setCompany(co.data.company || co.data);
      setMarket(mk.data);
      setError('');
    } catch (e) { setError(`Could not load your market: ${errorText(e)}`); }
  }, []);

  React.useEffect(() => {
    if (companyId) { load(companyId); return; }
    api.listCompanies().then(({ data }) => {
      const first = (data.companies || [])[0];
      if (first) setCompanyId(first.id); else setNoCompany(true);
    }).catch(e => setError(`Could not load your market: ${errorText(e)}`));
  }, [companyId, load]);

  const running = !!market?.running;
  React.useEffect(() => {
    if (!running) return undefined;
    const timer = setInterval(() => load(companyId), POLL_MS);
    return () => clearInterval(timer);
  }, [running, companyId, load]);

  const refresh = async () => {
    try { setMarket((await api.refreshMarket(companyId)).data); setError(''); } catch (e) { setError(errorText(e)); }
  };
  // The list is saved as a whole, so each change is made to the newest one: the agency may have
  // renewed it since the page was opened. Changes wait for each other.
  const queue = React.useRef(Promise.resolve());
  const save = field => change => {
    queue.current = queue.current.then(async () => {
      try {
        const { data } = await api.getCompany(companyId);
        const fresh = data.company || data;
        const list = change(fresh[field] || []);
        await api.updateCompany(companyId, { [field]: list });
        setCompany({ ...fresh, [field]: list });
        setError('');
      } catch (e) { setError(`Not saved: ${errorText(e)}`); }
    });
  };

  return (
    <div style={{ padding: '20px 16px 48px', maxWidth: 900, margin: '0 auto' }}>
      <h1 style={{ fontSize: 26, fontWeight: 700, color: 'var(--text-primary)', letterSpacing: '-0.04em', marginBottom: 6 }}>Your market</h1>
      <p style={{ ...muted, fontSize: 14, marginBottom: 16 }}>News that matters to {company?.name || 'your company'}, with its sources.</p>
      <div style={{ display: 'flex', gap: 4, flexWrap: 'wrap', marginBottom: 16 }}>
        {TABS.map(([id, label]) => (
          <button key={id} onClick={() => setTab(id)} aria-pressed={tab === id} style={{ ...button(tab === id ? 'accent' : 'ink'), borderRadius: 999 }}>{label}</button>
        ))}
      </div>
      {error && <div role="alert" style={{ ...box, color: 'var(--danger)', fontSize: 13, marginBottom: 12 }}>{error}</div>}
      {noCompany && <div style={{ ...box, ...muted }}>Add your company first, under Company → Setup.</div>}
      {company && tab === 'briefing' && <Briefing market={market} companyId={companyId} onRefresh={refresh} />}
      {company && tab === 'competitors' && <Competitors list={company.intelligence_competitors || []} onChange={save('intelligence_competitors')} />}
      {company && tab === 'keywords' && <Keywords list={company.intelligence_keywords || []} onChange={save('intelligence_keywords')} />}
    </div>
  );
}

export { IntelligenceScreen };
export default IntelligenceScreen;
