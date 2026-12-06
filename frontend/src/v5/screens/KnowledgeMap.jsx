// KnowledgeMap.jsx — the platform-wide knowledge map (Graph tab default view).
//
// The Graph tab used to show only a company's graph, so repo docs, finished
// tasks without a company and ingested sources — most of the knowledge base —
// never appeared there. GET /api/knowledge/graph (services/knowledge_graph.py)
// returns every wiki page linked to the agents and topics it shares; this
// draws it with the same concentric-ring layout as the company graph.
import React from 'react';
import * as api from '../../api';

// The SVG canvas is GRAPH_SIZE square; nodes must stay inside it or they are clipped.
export const GRAPH_SIZE = 600;
const GRAPH_MAX_RADIUS = GRAPH_SIZE / 2 - 24;   // leave room for the node circle + label
const GRAPH_NODE_SPACING = 18;                    // min arc length between neighbours on a ring

// Ring radius per category, inner to outer, for only the categories with
// nodes. Each ring is wide enough for its nodes not to overlap, then the whole
// set is scaled down to fit the canvas.
export function layoutRings(byType, order) {
  const used = order.filter(t => (byType[t] || []).length > 0);
  const raw = {};
  let prev = 40;
  used.forEach(t => {
    const needed = (byType[t].length * GRAPH_NODE_SPACING) / (2 * Math.PI);
    raw[t] = Math.max(prev + 45, needed);
    prev = raw[t];
  });
  const scale = Math.min(1, GRAPH_MAX_RADIUS / Math.max(prev, 1));
  return { used, radius: Object.fromEntries(used.map(t => [t, raw[t] * scale])) };
}

export const MAP_NODE_COLORS = {
  root: '#ffffff',
  agent: 'var(--success)',
  tag: 'var(--violet)',
  doc: 'var(--accent)',
  task: 'var(--warning)',
  source: '#66e0d0',
};
const MAP_ORDER = ['agent', 'tag', 'doc', 'task', 'source'];
const MAP_LABELS = { agent: 'agents', tag: 'topics', doc: 'docs', task: 'finished tasks', source: 'sources' };

// Pure function: /api/knowledge/graph JSON -> { nodes, edges } with ring positions.
export function buildKnowledgeMapElements(data) {
  const raw = data?.nodes || [];
  const root = raw.find(n => n.type === 'root');
  if (!root || raw.length <= 1) return { nodes: [], edges: [] };
  const byType = {};
  raw.filter(n => n.type !== 'root').forEach(n => { (byType[n.type] = byType[n.type] || []).push(n); });
  const { used, radius } = layoutRings(byType, MAP_ORDER);
  const nodes = [{ ...root }];
  used.forEach(type => {
    byType[type].forEach((n, i) => {
      nodes.push({ ...n, radius: radius[type], angle: (2 * Math.PI * i) / byType[type].length - Math.PI / 2 });
    });
  });
  const ids = new Set(nodes.map(n => n.id));
  const edges = (data.edges || []).filter(e => ids.has(e.source) && ids.has(e.target))
    .map(e => ({ from: e.source, to: e.target }));
  return { nodes, edges };
}

function KnowledgeMapPanel({ onOpenDoc }) {
  const [data, setData] = React.useState(null);
  const [error, setError] = React.useState(null);
  const [hoveredId, setHoveredId] = React.useState(null);

  React.useEffect(() => {
    let cancelled = false;
    api.getKnowledgeGraph()
      .then(({ data: d }) => { if (!cancelled) setData(d); })
      .catch(e => { if (!cancelled) setError(api.fmtErr(e?.response?.data?.detail) || e?.message || 'Could not load the knowledge map.'); });
    return () => { cancelled = true; };
  }, []);

  const { nodes, edges } = React.useMemo(() => buildKnowledgeMapElements(data), [data]);

  if (error) return <div style={{ padding:'18px 0', fontSize:14, color:'var(--danger)' }}>Couldn't load the knowledge map: {error}</div>;
  if (!data) return <div style={{ padding:'18px 0', fontSize:14, color:'var(--text-muted)' }}>Loading knowledge map…</div>;
  if (nodes.length === 0) return <div style={{ padding:'18px 0', fontSize:14, color:'var(--text-muted)' }}>The knowledge base is empty so far. Docs, finished tasks and sources appear here as they are recorded.</div>;

  const center = GRAPH_SIZE / 2;
  const byId = Object.fromEntries(nodes.map(n => [n.id, n]));
  const pos = id => {
    const n = byId[id];
    if (!n || n.type === 'root') return { x: center, y: center };
    return { x: center + n.radius * Math.cos(n.angle), y: center + n.radius * Math.sin(n.angle) };
  };
  const counts = MAP_ORDER.map(type => ({ type, count: data.counts?.[type] || 0 })).filter(c => c.count > 0);

  return (
    <div style={{ animation:'fadeSlideUp 0.3s ease-out' }}>
      <div style={{ display:'flex', gap:6, flexWrap:'wrap', marginBottom:12 }}>
        {counts.map(c => (
          <span key={c.type} style={{ fontSize:13, fontVariantNumeric:'tabular-nums', color:MAP_NODE_COLORS[c.type], padding:'3px 9px', borderRadius:999, background:`color-mix(in oklab, ${MAP_NODE_COLORS[c.type]} 8%, transparent)`, border:`1px solid color-mix(in oklab, ${MAP_NODE_COLORS[c.type]} 19%, transparent)` }}>
            {MAP_LABELS[c.type]} · {c.count}
          </span>
        ))}
      </div>
      <div style={{ background:'color-mix(in oklab, var(--ink) 2%, transparent)', border:'1px solid color-mix(in oklab, var(--ink) 8%, transparent)', borderRadius:16, padding:16, display:'flex', justifyContent:'center' }}>
        <svg viewBox={`0 0 ${GRAPH_SIZE} ${GRAPH_SIZE}`} style={{ width:'100%', maxWidth:560, height:'auto' }}>
          {edges.map((e, i) => {
            const a = pos(e.from), b = pos(e.to);
            const active = hoveredId && (e.from === hoveredId || e.to === hoveredId);
            return <line key={i} x1={a.x} y1={a.y} x2={b.x} y2={b.y}
              stroke={active ? 'color-mix(in oklab, var(--accent) 55%, transparent)' : 'color-mix(in oklab, var(--ink) 10%, transparent)'}
              strokeWidth={active ? 1.5 : 1}/>;
          })}
          {nodes.map(n => {
            const p = pos(n.id);
            const r = n.type === 'root' ? 14 : (n.type === 'agent' || n.type === 'tag') ? 9 : 6;
            const color = MAP_NODE_COLORS[n.type] || 'var(--text-muted)';
            const opens = Boolean(n.slug && onOpenDoc);
            return (
              <g key={n.id} onMouseEnter={() => setHoveredId(n.id)} onMouseLeave={() => setHoveredId(null)}
                onClick={() => opens && onOpenDoc({ slug: n.slug, title: n.label })} style={{ cursor: opens ? 'pointer' : 'default' }}>
                <circle cx={p.x} cy={p.y} r={r} fill={n.type === 'root' ? color : `color-mix(in oklab, ${color} 20%, transparent)`} stroke={color} strokeWidth={1.5}/>
                <title>{n.label}</title>
                {(n.type === 'root' || hoveredId === n.id) && (
                  <text x={p.x} y={p.y + r + 12} textAnchor="middle" fontSize={10} fontFamily="var(--font-mono)" fill="#fff">
                    {n.label.length > 22 ? `${n.label.slice(0, 20)}…` : n.label}
                  </text>
                )}
              </g>
            );
          })}
        </svg>
      </div>
      <div style={{ fontSize:13, color:'var(--text-muted)', marginTop:8 }}>Click a doc, task or source to read it.</div>
    </div>
  );
}

export default KnowledgeMapPanel;
