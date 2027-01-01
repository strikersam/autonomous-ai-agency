/* eslint-disable jsx-a11y/anchor-is-valid -- ported design prototype; hardened when wired to live data */
import React from 'react';
import Glyph from '../components/ui/Glyph';
import { useSafeData } from '../hooks/useSafeData';
import * as api from '../../api';
import { agencyReviews } from '../taskPages';

// agents.jsx — Agent Roster V5.0

function relTime(iso) {
  if (!iso) return '—';
  const ms = new Date(iso).getTime();
  // BUG-09: guard against epoch 0 / invalid dates that produce absurd diffs (> 50 years)
  if (!ms || ms <= 0 || ms < new Date('2024-01-01').getTime()) return '—';
  const diff = Math.floor((Date.now() - ms) / 1000);
  if (diff < 0) return '—';
  if (diff < 60) return `${diff}s ago`;
  if (diff < 3600) return `${Math.floor(diff/60)}m ago`;
  if (diff < 86400) return `${Math.floor(diff/3600)}h ago`;
  return `${Math.floor(diff/86400)}d ago`;
}

// ── Runtime catalogue (from README) ──────────────────────────────────────────
const RUNTIMES = [
  { id:'hermes',    label:'Hermes',      desc:'Default agentic runtime. Plan/Execute/Verify pipeline.',  status:'online', tier:'recommended' },
  { id:'opencode',  label:'OpenCode',    desc:'Code-first runtime. Deep repo editing + test running.',   status:'online', tier:'code' },
  { id:'aider',     label:'Aider',       desc:'AI pair programmer. Fast file edits, git-aware.',          status:'online', tier:'code' },
  { id:'goose',     label:'Goose',       desc:'Multi-step reasoning with tool use. Great for research.',  status:'online', tier:'reasoning' },
  { id:'openhands', label:'OpenHands',   desc:'Full sandboxed execution environment (Docker).',           status:'online', tier:'execution' },
  { id:'claude-code',label:'Claude Code',desc:'Anthropic\'s agentic coding assistant (external CLI).',    status:'external',tier:'external' },
];
const RUNTIME_TIER_COLOR = { recommended:'var(--success)', code:'var(--accent)', reasoning:'var(--violet)', execution:'var(--warning)', external:'var(--text-muted)' };

// ── Built-in agent definitions (static catalog — these are real system agents) ─
const BUILTIN_AGENT_DEFS = [
  { id:'ceo',      name:'CEO Agent',      role:'Orchestrator',  icon:'◎', color:'var(--violet)', runtime:'hermes',   model:'—', specializations:['orchestration','assessment','directives'],    costPolicy:'local_first', desc:'Orchestrates the agency cycle — reads improvement state and issues directives to specialist agents.' },
  { id:'dev',      name:'Dev Agent',      role:'Engineer',      icon:'⚙', color:'var(--accent)', runtime:'opencode', model:'—', specializations:['code_generation','repo_editing','test_fixing'], costPolicy:'local_first', desc:'Fixes tests, applies code patches, opens PRs.' },
  { id:'security', name:'Security Agent', role:'Security',      icon:'🔒',color:'var(--warning)', runtime:'hermes',   model:'—', specializations:['sast','cve_audit','secret_detection'],           costPolicy:'local_only',  desc:'Remediates bandit/CVE/secret findings. Runs on directive.' },
  { id:'reviewer', name:'Reviewer Agent', role:'Code Review',   icon:'◈', color:'var(--success)', runtime:'hermes',   model:'—', specializations:['code_review','reasoning','council_review'],       costPolicy:'local_first', desc:'Performs council review on significant changes.' },
  { id:'release',  name:'Release Agent',  role:'Release Mgmt',  icon:'◉', color:'var(--accent)', runtime:'hermes',   model:'—', specializations:['changelog','version_bump','readiness_check'],     costPolicy:'local_only',  desc:'Weekly readiness check, changelog, and version bumping.' },
];

// ── Pipeline modes ────────────────────────────────────────────────────────────
const PIPELINE_MODES = [
  { id:'direct',    label:'Direct',         desc:'Single agent responds. Fastest.',                    flow:['Agent'] },
  { id:'plan-exec', label:'Plan → Execute', desc:'Planner outlines steps, Executor runs them.',        flow:['Planner','Executor'] },
  { id:'full',      label:'Full Council',   desc:'Planner → Executor → Judge → Reviewer. Most reliable.', flow:['Planner','Executor','Judge','Reviewer'] },
  { id:'swarm',     label:'Swarm',          desc:'Multiple agents work in parallel, results merged.',   flow:['Agent A','Agent B','Agent C','Merger'] },
];

function statusCfg(s) {
  if (s==='running') return { color:'var(--accent)', bg:'color-mix(in oklab, var(--accent) 10%, transparent)', pulse:true,  label:'Running' };
  if (s==='active')  return { color:'var(--success)', bg:'color-mix(in oklab, var(--success) 10%, transparent)', pulse:true,  label:'Active' };
  if (s==='error')   return { color:'var(--danger)', bg:'color-mix(in oklab, var(--danger) 10%, transparent)',pulse:false, label:'Error' };
  return               { color:'var(--text-muted)', bg:'color-mix(in oklab, var(--ink) 5%, transparent)', pulse:false, label:'Idle' };
}

// ── CEO cycle panel ───────────────────────────────────────────────────────────
function CEOCyclePanel({ directives, loading }) {
  return (
    <div style={{ borderRadius:14, padding:'16px 18px', background:'linear-gradient(135deg,color-mix(in oklab, var(--violet) 8%, transparent),color-mix(in oklab, var(--bg-surface) 95%, transparent) 60%)', border:'1px solid color-mix(in oklab, var(--violet) 18%, transparent)', marginBottom:18 }}>
      <div style={{ display:'flex', alignItems:'flex-start', justifyContent:'space-between', gap:12, flexWrap:'wrap', marginBottom:12 }}>
        <div style={{ display:'flex', alignItems:'center', gap:8 }}>
          <div style={{ width:30, height:30, borderRadius:9, background:'color-mix(in oklab, var(--violet) 15%, transparent)', border:'1px solid color-mix(in oklab, var(--violet) 25%, transparent)', display:'flex', alignItems:'center', justifyContent:'center', fontSize:14 }}><Glyph g="◎"/></div>
          <div>
            <div style={{ fontSize:14, fontWeight:700, color:'var(--text-primary)', letterSpacing:'-0.02em' }}>CEO Agent</div>
            <div style={{ fontSize:13, fontVariantNumeric:'tabular-nums', color:'var(--violet)' }}>Orchestrator · recent activity from backend</div>
          </div>
        </div>
      </div>
      {loading && <div style={{ fontSize:13, fontVariantNumeric:'tabular-nums', color:'var(--text-muted)' }}>Loading activity…</div>}
      {!loading && directives.length === 0 && (
        <div style={{ fontSize:13, color:'var(--text-muted)', padding:'8px 0' }}>No recent agent activity logged. Activity will appear here once agents run tasks.</div>
      )}
      <div style={{ display:'flex', flexDirection:'column', gap:5 }}>
        {directives.map((d,i) => {
          const sc = statusCfg('active');
          return (
            <div key={i} style={{ display:'flex', alignItems:'center', gap:9, padding:'7px 10px', borderRadius:9, background:'color-mix(in oklab, var(--ink) 3%, transparent)', border:'1px solid color-mix(in oklab, var(--ink) 7%, transparent)' }}>
              <span style={{ width:5, height:5, borderRadius:'50%', background:sc.color, flexShrink:0 }}/>
              <span style={{ fontSize:13, color:'var(--text-secondary)', flex:1 }}>{d.action}</span>
              <span style={{ fontSize:13, fontVariantNumeric:'tabular-nums', color:'color-mix(in oklab, var(--violet) 70%, transparent)', flexShrink:0 }}>→ {d.to}</span>
              <span style={{ fontSize:13, color:'var(--text-muted)', padding:'1px 6px', borderRadius:5, background:'color-mix(in oklab, var(--ink) 5%, transparent)', flexShrink:0 }}>{d.ago}</span>
            </div>
          );
        })}
      </div>
    </div>
  );
}

// ── Pipeline config panel ─────────────────────────────────────────────────────
function PipelinePanel() {
  const [mode, setMode] = React.useState('plan-exec');
  const [enabled, setEnabled] = React.useState(true);
  const current = PIPELINE_MODES.find(p => p.id === mode);

  return (
    <div style={{ borderRadius:14, border:'1px solid color-mix(in oklab, var(--ink) 9%, transparent)', background:'color-mix(in oklab, var(--ink) 3%, transparent)', padding:'14px 16px', marginBottom:20 }}>
      <div style={{ display:'flex', alignItems:'center', justifyContent:'space-between', marginBottom:12 }}>
        <div>
          <div style={{ fontSize:14, fontWeight:700, color:'var(--text-primary)', marginBottom:2 }}>Agent Pipeline</div>
          <div style={{ fontSize:13, color:'var(--text-muted)' }}>How agents collaborate on each task. Can be overridden per-task.</div>
        </div>
        <button onClick={() => setEnabled(o=>!o)} style={{ width:40, height:22, borderRadius:999, padding:3, cursor:'pointer', background:enabled?'var(--accent)':'color-mix(in oklab, var(--ink) 10%, transparent)', border:`1px solid ${enabled?'color-mix(in oklab, var(--accent) 50%, transparent)':'color-mix(in oklab, var(--ink) 15%, transparent)'}`, transition:'all 0.2s', display:'flex', alignItems:'center', justifyContent:enabled?'flex-end':'flex-start' }}>
          <div style={{ width:16, height:16, borderRadius:'50%', background:'#fff', boxShadow:'0 1px 3px color-mix(in oklab, var(--shade) 30%, transparent)' }}/>
        </button>
      </div>
      {enabled && (
        <>
          <div style={{ display:'flex', gap:6, flexWrap:'wrap', marginBottom:12 }}>
            {PIPELINE_MODES.map(pm => (
              <button key={pm.id} onClick={() => setMode(pm.id)} style={{
                padding:'6px 14px', borderRadius:999, fontSize:13, fontWeight:600, cursor:'pointer',
                background:mode===pm.id?'color-mix(in oklab, var(--accent) 15%, transparent)':'color-mix(in oklab, var(--ink) 4%, transparent)',
                border:`1px solid ${mode===pm.id?'color-mix(in oklab, var(--accent) 35%, transparent)':'color-mix(in oklab, var(--ink) 9%, transparent)'}`,
                color:mode===pm.id?'var(--text-primary)':'var(--text-muted)', transition:'all 0.15s',
              }}>{pm.label}</button>
            ))}
          </div>
          {current && (
            <div style={{ display:'flex', alignItems:'center', gap:8, padding:'10px 12px', borderRadius:11, background:'color-mix(in oklab, var(--accent) 5%, transparent)', border:'1px solid color-mix(in oklab, var(--accent) 14%, transparent)' }}>
              <div style={{ display:'flex', alignItems:'center', gap:5, flexWrap:'wrap', flex:1 }}>
                {current.flow.map((step, i) => (
                  <React.Fragment key={step}>
                    <span style={{ fontSize:13, fontWeight:700, color:'var(--accent)', padding:'3px 10px', borderRadius:7, background:'color-mix(in oklab, var(--accent) 12%, transparent)', border:'1px solid color-mix(in oklab, var(--accent) 22%, transparent)' }}>{step}</span>
                    {i < current.flow.length-1 && <span style={{ color:'color-mix(in oklab, var(--ink) 25%, transparent)', fontSize:13 }}>→</span>}
                  </React.Fragment>
                ))}
              </div>
              <div style={{ fontSize:13, color:'var(--text-muted)', maxWidth:200, flexShrink:0 }}>{current.desc}</div>
            </div>
          )}
        </>
      )}
    </div>
  );
}

// ── New agent form ────────────────────────────────────────────────────────────
function NewAgentForm({ onCreate, onClose }) {
  const [name, setName]           = React.useState('');
  const [role, setRole]           = React.useState('');
  const [runtime, setRuntime]     = React.useState('hermes');
  const [costPolicy]                = React.useState('local_first');
  const [specs, setSpecs]         = React.useState([]);
  const [prompt, setPrompt]       = React.useState('');
  const [busy, setBusy]           = React.useState(false);
  const [error, setError]         = React.useState(null);
  const ALL_SPECS = ['code_generation','repo_editing','code_review','sast','reasoning','scheduled','shopify','contentful','seo','ga4','support'];

  const submit = async () => {
    if (!name.trim() || busy) return;
    setBusy(true); setError(null);
    try {
      // Persist to the backend agent store (POST /api/agents/). Field names match
      // AgentCreateRequest (agents/store.py): name, role, description, model,
      // system_prompt, preferred_runtime, task_specializations, cost_policy, tags.
      await onCreate({
        name: name.trim(),
        role: role || 'General',
        description: prompt || `Custom agent: ${name.trim()}`,
        model: '',
        system_prompt: prompt || '',
        preferred_runtime: runtime,
        task_specializations: specs,
        cost_policy: costPolicy,
        tags: ['custom'],
      });
      onClose();
    } catch (e) {
      const detail = e?.response?.data?.detail;
      setError(detail ? api.fmtErr(detail) : (e?.message || 'Failed to create agent.'));
      setBusy(false);
    }
  };

  return (
    <div style={{ borderRadius:14, border:'1px solid color-mix(in oklab, var(--accent) 20%, transparent)', background:'color-mix(in oklab, var(--accent) 4%, transparent)', padding:'18px', marginBottom:18, animation:'fadeSlideUp 0.25s ease-out' }}>
      <div style={{ fontSize:14, fontWeight:700, color:'var(--text-primary)', marginBottom:14 }}>New Agent Profile</div>
      <div style={{ display:'grid', gridTemplateColumns:'1fr 1fr', gap:10, marginBottom:12 }}>
        <div>
          <div style={{ fontSize:13, color:'var(--text-muted)', marginBottom:5 }}>Name *</div>
          <input value={name} onChange={e=>setName(e.target.value)} placeholder="e.g. SEO Agent"
            style={{ width:'100%', padding:'9px 12px', borderRadius:10, background:'color-mix(in oklab, var(--ink) 5%, transparent)', border:'1px solid color-mix(in oklab, var(--ink) 10%, transparent)', color:'var(--text-primary)', fontSize:14, outline:'none', fontFamily:'var(--font-main)' }}
            onFocus={e=>e.target.style.borderColor='color-mix(in oklab, var(--accent) 45%, transparent)'} onBlur={e=>e.target.style.borderColor='color-mix(in oklab, var(--ink) 10%, transparent)'}/>
        </div>
        <div>
          <div style={{ fontSize:13, color:'var(--text-muted)', marginBottom:5 }}>Role</div>
          <input value={role} onChange={e=>setRole(e.target.value)} placeholder="e.g. SEO Specialist"
            style={{ width:'100%', padding:'9px 12px', borderRadius:10, background:'color-mix(in oklab, var(--ink) 5%, transparent)', border:'1px solid color-mix(in oklab, var(--ink) 10%, transparent)', color:'var(--text-primary)', fontSize:14, outline:'none', fontFamily:'var(--font-main)' }}
            onFocus={e=>e.target.style.borderColor='color-mix(in oklab, var(--accent) 45%, transparent)'} onBlur={e=>e.target.style.borderColor='color-mix(in oklab, var(--ink) 10%, transparent)'}/>
        </div>
      </div>

      <div style={{ marginBottom:12 }}>
        <div style={{ fontSize:13, color:'var(--text-muted)', marginBottom:5 }}>Runtime</div>
        <div style={{ display:'flex', gap:6, flexWrap:'wrap' }}>
          {RUNTIMES.map(rt => (
            <button key={rt.id} onClick={() => setRuntime(rt.id)} style={{
              padding:'5px 12px', borderRadius:999, fontSize:13, fontWeight:600, cursor:'pointer',
              background:runtime===rt.id?`color-mix(in oklab, ${RUNTIME_TIER_COLOR[rt.tier]} 8%, transparent)`:'color-mix(in oklab, var(--ink) 4%, transparent)',
              border:`1px solid ${runtime===rt.id?`color-mix(in oklab, ${RUNTIME_TIER_COLOR[rt.tier]} 25%, transparent)`:'color-mix(in oklab, var(--ink) 9%, transparent)'}`,
              color:runtime===rt.id?RUNTIME_TIER_COLOR[rt.tier]:'var(--text-muted)', transition:'all 0.15s',
            }}>{rt.label}</button>
          ))}
        </div>
        {RUNTIMES.find(r=>r.id===runtime) && <div style={{ fontSize:13, color:'var(--text-muted)', marginTop:5 }}>{RUNTIMES.find(r=>r.id===runtime).desc}</div>}
      </div>

      <div style={{ marginBottom:12 }}>
        <div style={{ fontSize:13, color:'var(--text-muted)', marginBottom:5 }}>Specializations</div>
        <div style={{ display:'flex', gap:5, flexWrap:'wrap' }}>
          {ALL_SPECS.map(s => {
            const on = specs.includes(s);
            return <button key={s} onClick={()=>setSpecs(p=>on?p.filter(x=>x!==s):[...p,s])} style={{ padding:'4px 10px', borderRadius:999, fontSize:13, cursor:'pointer', background:on?'color-mix(in oklab, var(--accent) 15%, transparent)':'color-mix(in oklab, var(--ink) 4%, transparent)', border:`1px solid ${on?'color-mix(in oklab, var(--accent) 35%, transparent)':'color-mix(in oklab, var(--ink) 9%, transparent)'}`, color:on?'var(--text-primary)':'var(--text-muted)', transition:'all 0.15s' }}>{s}</button>;
          })}
        </div>
      </div>

      <div style={{ marginBottom:12 }}>
        <div style={{ fontSize:13, color:'var(--text-muted)', marginBottom:5 }}>System prompt (optional)</div>
        <textarea value={prompt} onChange={e=>setPrompt(e.target.value)} placeholder="You are an expert SEO agent…" rows={3}
          style={{ width:'100%', padding:'9px 12px', borderRadius:10, resize:'none', background:'color-mix(in oklab, var(--ink) 4%, transparent)', border:'1px solid color-mix(in oklab, var(--ink) 10%, transparent)', color:'var(--text-primary)', fontSize:13, fontFamily:'var(--font-mono)', outline:'none' }}
          onFocus={e=>e.target.style.borderColor='color-mix(in oklab, var(--accent) 45%, transparent)'} onBlur={e=>e.target.style.borderColor='color-mix(in oklab, var(--ink) 10%, transparent)'}/>
      </div>

      {error && <div style={{ marginBottom:10, padding:'8px 12px', borderRadius:10, background:'color-mix(in oklab, var(--danger) 10%, transparent)', border:'1px solid color-mix(in oklab, var(--danger) 25%, transparent)', color:'var(--danger)', fontSize:13 }}>{error}</div>}
      <div style={{ display:'flex', gap:8 }}>
        <button onClick={submit} disabled={busy} style={{ flex:1, padding:'10px', borderRadius:12, background:'linear-gradient(135deg,var(--accent),var(--accent))', color:'var(--on-accent)', fontSize:14, fontWeight:700, border:'none', cursor:busy?'wait':'pointer', opacity:busy?0.7:1 }}>{busy ? 'Creating…' : '+ Create Agent'}</button>
        <button onClick={onClose} disabled={busy} style={{ padding:'10px 18px', borderRadius:12, background:'color-mix(in oklab, var(--ink) 5%, transparent)', border:'1px solid color-mix(in oklab, var(--ink) 10%, transparent)', color:'var(--text-muted)', fontSize:14, cursor:'pointer' }}>Cancel</button>
      </div>
    </div>
  );
}

// ── Agent card ────────────────────────────────────────────────────────────────
function AgentCard({ agent, onChat, onRun }) {
  const sc = statusCfg(agent.status);
  const originConfig    = {
    builtin:    { color:'var(--accent)',  label:'Built-in',    desc:'Core agency agent' },
    onboarding: { color:'var(--success)',  label:'Provisioned', desc:'Created from onboarding discovery' },
    custom:     { color:'var(--violet)',  label:'Custom',      desc:'Manually created' },
  }[agent.origin] || { color:'var(--text-muted)', label:'Custom', desc:'' };
  const rt = RUNTIMES.find(r => r.id === agent.runtime);

  return (
    <div style={{
      borderRadius:14, border:`1px solid ${agent.status!=='idle'?`color-mix(in oklab, ${sc.color} 13%, transparent)`:'color-mix(in oklab, var(--ink) 9%, transparent)'}`,
      background:agent.status!=='idle'?`color-mix(in oklab, ${sc.color} 2%, transparent)`:'color-mix(in oklab, var(--ink) 3%, transparent)',
      padding:'15px', transition:'all 0.2s ease',
    }}
    onMouseEnter={e=>{ e.currentTarget.style.transform='translateY(-2px)'; e.currentTarget.style.boxShadow=`0 8px 24px color-mix(in oklab, ${sc.color} 6%, transparent)`; }}
    onMouseLeave={e=>{ e.currentTarget.style.transform='none'; e.currentTarget.style.boxShadow='none'; }}>

      {/* Origin badge + status */}
      <div style={{ display:'flex', alignItems:'center', justifyContent:'space-between', marginBottom:8 }}>
        <span style={{ fontSize:13, padding:'2px 8px', borderRadius:999, color:originConfig.color, background:`color-mix(in oklab, ${originConfig.color} 7%, transparent)`, border:`1px solid color-mix(in oklab, ${originConfig.color} 15%, transparent)` }}>
          {originConfig.label}
          {agent.origin==='onboarding' && ' · from discovery'}
        </span>
        <div style={{ display:'flex', alignItems:'center', gap:5 }}>
          <span style={{ width:6, height:6, borderRadius:'50%', background:sc.color, animation:sc.pulse?'pulse 2s infinite':'none' }}/>
          <span style={{ fontSize:13, color:sc.color }}>{sc.label}</span>
        </div>
      </div>

      {/* Name + icon */}
      <div style={{ display:'flex', alignItems:'flex-start', gap:10, marginBottom:8 }}>
        <div style={{ width:36, height:36, borderRadius:12, flexShrink:0, background:`color-mix(in oklab, ${agent.color} 8%, transparent)`, border:`1px solid color-mix(in oklab, ${agent.color} 16%, transparent)`, display:'flex', alignItems:'center', justifyContent:'center', fontSize:16 }}><Glyph g={agent.icon}/></div>
        <div style={{ flex:1 }}>
          <div style={{ fontSize:14, fontWeight:700, color:'var(--text-primary)', letterSpacing:'-0.02em' }}>{agent.name}</div>
          <div style={{ fontSize:13, color:'var(--text-muted)', fontVariantNumeric:'tabular-nums' }}>{agent.role}</div>
        </div>
      </div>

      {/* Current task */}
      {agent.currentTask && (
        <div style={{ marginBottom:8, padding:'7px 10px', borderRadius:9, background:`color-mix(in oklab, ${sc.color} 3%, transparent)`, border:`1px solid color-mix(in oklab, ${sc.color} 9%, transparent)`, fontSize:13, color:'var(--text-secondary)', lineHeight:1.5, display:'flex', alignItems:'flex-start', gap:5 }}>
          <span style={{ color:sc.color, flexShrink:0, animation:'blink 1.4s infinite' }}>▸</span>
          {agent.currentTask}
        </div>
      )}

      <div style={{ fontSize:13, color:'var(--text-muted)', lineHeight:1.5, marginBottom:8 }}>{agent.desc}</div>

      {/* Specializations */}
      <div style={{ display:'flex', gap:4, flexWrap:'wrap', marginBottom:10 }}>
        {agent.specializations.slice(0,4).map(s => (
          <span key={s} style={{ fontSize:13, padding:'2px 6px', borderRadius:999, color:agent.color, background:`color-mix(in oklab, ${agent.color} 6%, transparent)`, border:`1px solid color-mix(in oklab, ${agent.color} 13%, transparent)` }}>{s.replace(/_/g,' ')}</span>
        ))}
      </div>

      {/* Stats */}
      <div style={{ display:'flex', gap:10, padding:'8px 0', borderTop:'1px solid color-mix(in oklab, var(--ink) 6%, transparent)', borderBottom:'1px solid color-mix(in oklab, var(--ink) 6%, transparent)', marginBottom:10 }}>
        {[
          { label:'Week', value:agent.tasksWeek||0 },
          { label:'Avg', value:agent.displayAvg || '—' },
          { label:'Last', value:agent.lastRun },
        ].map(m => (
          <div key={m.label} style={{ flex:1 }}>
            <div style={{ fontSize:13, color:'var(--text-muted)', marginBottom:2 }}>{m.label}</div>
            <div style={{ fontSize:13, fontWeight:700, color:'var(--text-primary)' }}>{m.value}</div>
          </div>
        ))}
      </div>

      {/* Runtime + model */}
      <div style={{ display:'flex', gap:5, flexWrap:'wrap', marginBottom:10 }}>
        <span style={{ fontSize:13, padding:'2px 7px', borderRadius:999, color:rt?RUNTIME_TIER_COLOR[rt.tier]:'var(--text-muted)', background:'color-mix(in oklab, var(--ink) 5%, transparent)', border:'1px solid color-mix(in oklab, var(--ink) 9%, transparent)' }}><Glyph g="⚙"/> {agent.runtime}</span>
        {agent.model && agent.model !== '—' && (
          <span style={{ fontSize:13, padding:'2px 7px', borderRadius:999, color:'var(--text-muted)', background:'color-mix(in oklab, var(--ink) 5%, transparent)', border:'1px solid color-mix(in oklab, var(--ink) 9%, transparent)', maxWidth:180, overflow:'hidden', textOverflow:'ellipsis', whiteSpace:'nowrap' }}><Glyph g="◈"/> {agent.model}</span>
        )}
      </div>

      <div style={{ display:'flex', gap:8 }}>
        <button onClick={() => onRun && onRun(agent)} style={{ flex:1, padding:'8px', borderRadius:10, fontSize:13, fontWeight:700, cursor:'pointer', background:'linear-gradient(135deg,var(--accent),var(--accent))', color:'var(--on-accent)', border:'none', transition:'all 0.15s ease' }}>
          <Glyph g="▶"/> Run task
        </button>
        <button onClick={() => onChat && onChat(agent)} style={{ flex:1, padding:'8px', borderRadius:10, fontSize:13, fontWeight:700, cursor:'pointer', background:`color-mix(in oklab, ${agent.color} 6%, transparent)`, border:`1px solid color-mix(in oklab, ${agent.color} 13%, transparent)`, color:agent.color, transition:'all 0.15s ease' }}
          onMouseEnter={e=>e.currentTarget.style.background=`color-mix(in oklab, ${agent.color} 13%, transparent)`}
          onMouseLeave={e=>e.currentTarget.style.background=`color-mix(in oklab, ${agent.color} 6%, transparent)`}>
          → Chat
        </button>
      </div>
    </div>
  );
}

// ── Runtimes status bar ───────────────────────────────────────────────────────
function RuntimesBar() {
  return (
    <div style={{ borderRadius:16, border:'1px solid color-mix(in oklab, var(--ink) 9%, transparent)', background:'color-mix(in oklab, var(--ink) 2.5%, transparent)', padding:'12px 16px', marginBottom:20 }}>
      <div style={{ fontSize:13, color:'var(--text-muted)', marginBottom:10 }}>Agent Runtimes</div>
      <div style={{ display:'flex', gap:8, flexWrap:'wrap' }}>
        {RUNTIMES.map(rt => {
          const tc = RUNTIME_TIER_COLOR[rt.tier];
          return (
            <div key={rt.id} style={{ display:'flex', alignItems:'center', gap:7, padding:'6px 12px', borderRadius:10, background:`color-mix(in oklab, ${tc} 4%, transparent)`, border:`1px solid color-mix(in oklab, ${tc} 13%, transparent)` }}>
              <span style={{ width:6, height:6, borderRadius:'50%', background:rt.status==='online'?'var(--success)':rt.status==='external'?'var(--warning)':'var(--danger)', animation:rt.status==='online'?'pulse 2s infinite':'none' }}/>
              <span style={{ fontSize:13, fontWeight:600, color:'var(--text-primary)' }}>{rt.label}</span>
              {rt.tier==='recommended' && <span style={{ fontSize:13, fontVariantNumeric:'tabular-nums', color:'var(--success)', padding:'1px 5px', borderRadius:4, background:'color-mix(in oklab, var(--success) 10%, transparent)' }}>default</span>}
              {rt.status==='external' && <span style={{ fontSize:13, fontVariantNumeric:'tabular-nums', color:'var(--warning)' }}>external</span>}
            </div>
          );
        })}
      </div>
    </div>
  );
}

// ── Run-task modal ────────────────────────────────────────────────────────────
// Dispatches a task to the autonomous agent pipeline via the real chat API
// (agent_mode=true → HTTP 202 { job_id }) and streams the job to completion.
// ── Run-task modal ─────────────────────────────────────────────────────────────────────
// Creates a tracked task in the Tasks board, then dispatches it through the
// task pipeline (POST /api/tasks → POST /api/tasks/{id}/run). The task appears
// in both the Agents screen (live execution) and the Tasks board (persistent).
// Statuses in which the run has ended and the next move is a person's.
const WAITING_FOR_YOU = {
  in_review: 'The agent has finished. The task waits for your review.',
  needs_clarification: 'The agent has a question for you.',
  blocked: 'The task is stuck.',
};

function RunTaskModal({ agent, onClose, onViewInTasks }) {
  const [task, setTask]     = React.useState('');
  const [status, setStatus] = React.useState('idle'); // idle | starting | running | waiting | done | error
  const [phase, setPhase]   = React.useState(null);
  const [result, setResult] = React.useState(null);
  const [error, setError]   = React.useState(null);
  const [taskId, setTaskId] = React.useState(null);
  const mounted = React.useRef(true);
  React.useEffect(() => () => { mounted.current = false; }, []);

  const poll = async (tid) => {
    setPhase('queued');
    for (let i = 0; i < 240; i++) {
      await new Promise(r => setTimeout(r, 1500));
      if (!mounted.current) return;
      let snap;
      try { const { data } = await api.getTask(tid); snap = data.task || data; }
      catch { if (mounted.current) { setStatus('error'); setError('Lost connection — the task may still be running on the server.'); } return; }
      if (!mounted.current) return;
      const st = snap?.status;
      setPhase(st || 'in_progress');
      if (st === 'done') {
        setStatus('done');
        setResult(snap?.result || snap?.error_message || 'Task completed.');
        return;
      }
      if (WAITING_FOR_YOU[st] || (st === 'wont_do')) {
        setStatus('waiting');
        if (agencyReviews(snap)) {
          setResult('The agent has finished. The result is being checked automatically; you have nothing to do.');
          return;
        }
        setResult([WAITING_FOR_YOU[st] || 'The task was declined.', snap?.review_reason || snap?.blocked_reason]
          .filter(Boolean).join(' '));
        return;
      }
      if (st === 'todo' && snap?.requires_approval && !snap?.execution_approved) {
        setStatus('waiting');
        setResult('This task needs your approval before it runs.');
        return;
      }
      if (st === 'failed') {
        setStatus('error');
        setError(snap?.error_message || 'Task execution failed.');
        return;
      }
    }
    if (mounted.current) { setStatus('error'); setError('Task exceeded 6 min timeout — check the Tasks board for its status.'); }
  };

  const run = async () => {
    if (!task.trim() || status === 'starting' || status === 'running') return;
    setStatus('starting'); setError(null); setResult(null); setPhase(null);
    try {
      // 1. Create a persistent task in the Tasks board
      const taskPayload = {
        title: task.trim().substring(0, 80),
        description: task.trim(),
        prompt: task.trim(),
        agent_id: agent.id,
        runtime_id: agent.runtime || 'hermes',
        priority: 'medium',
        task_type: agent.specializations?.[0]?.replace(/_/g, ' ') || 'general',
        tags: [agent.id, agent.origin || 'builtin'],
      };
      const { data: taskData } = await api.createTask(taskPayload);
      if (!mounted.current) return;
      const tid = taskData?.task?.task_id;
      if (!tid) throw new Error('Task created but no ID returned');
      setTaskId(tid);

      // 2. Trigger execution via the task pipeline
      await api.runTask(tid);
      if (!mounted.current) return;
      setStatus('running');

      // 3. Poll for completion
      await poll(tid);
    } catch (e) {
      if (!mounted.current) return;
      const detail = e?.response?.data?.detail;
      setStatus('error');
      setError(detail ? api.fmtErr(detail) : (e?.message || 'Failed to start the task.'));
    }
  };

  const busy = status === 'starting' || status === 'running';

  return (
    <div onClick={onClose} style={{ position:'fixed', inset:0, zIndex:2000, background:'color-mix(in oklab, var(--bg-surface) 70%, transparent)', display:'flex', alignItems:'center', justifyContent:'center', padding:16 }}>
      <div onClick={e=>e.stopPropagation()} style={{ width:'100%', maxWidth:560, maxHeight:'88vh', overflowY:'auto', borderRadius:14, border:'1px solid color-mix(in oklab, var(--accent) 20%, transparent)', background:'var(--bg-surface)', padding:'20px' }}>
        <div style={{ display:'flex', alignItems:'center', justifyContent:'space-between', marginBottom:6 }}>
          <div style={{ fontSize:15, fontWeight:700, color:'var(--text-primary)' }}>Run a task · {agent.name}</div>
          <button type="button" className="close-btn" aria-label="Close" onClick={onClose} style={{ background:'none', border:'none', color:'var(--text-muted)', fontSize:20, cursor:'pointer' }}>×</button>
        </div>
        <div style={{ fontSize:13, color:'var(--text-muted)', marginBottom:12, lineHeight:1.5 }}>Creates a tracked task in the <strong style={{ color:'var(--text-tertiary)' }}>Tasks board</strong>, then dispatches it through the <strong style={{ color:'var(--text-tertiary)' }}>{agent.name}</strong> pipeline. Monitor progress here or find the full lifecycle in Tasks.</div>
        <textarea value={task} onChange={e=>setTask(e.target.value)} disabled={busy} placeholder="Describe the task…  e.g. 'Audit the checkout flow for SEO regressions and open a PR'" rows={4}
          style={{ width:'100%', padding:'10px 12px', borderRadius:10, resize:'vertical', background:'color-mix(in oklab, var(--ink) 4%, transparent)', border:'1px solid color-mix(in oklab, var(--ink) 10%, transparent)', color:'var(--text-primary)', fontSize:14, fontFamily:'var(--font-main)', outline:'none', marginBottom:12 }}/>
        {busy && (
          <div style={{ marginBottom:12, padding:'10px 12px', borderRadius:10, background:'color-mix(in oklab, var(--accent) 6%, transparent)', border:'1px solid color-mix(in oklab, var(--accent) 16%, transparent)', fontSize:13, color:'var(--text-secondary)', display:'flex', alignItems:'center', gap:8 }}>
            <span style={{ width:7, height:7, borderRadius:'50%', background:'var(--accent)', animation:'pulse 1.4s infinite' }}/>
            {status === 'starting' ? 'Creating task…' : `Running · ${phase || 'in_progress'}…`}
          </div>
        )}
        {taskId && status === 'running' && (
          <div style={{ marginBottom:12, padding:'8px 12px', borderRadius:10, background:'color-mix(in oklab, var(--accent) 6%, transparent)', border:'1px solid color-mix(in oklab, var(--accent) 14%, transparent)', display:'flex', alignItems:'center', justifyContent:'space-between', gap:8 }}>
            <span style={{ fontSize:13, fontFamily:'var(--font-mono)', color:'var(--accent)' }}>
              Task #{taskId} · <span style={{ color:'var(--text-muted)' }}>running in Tasks board</span>
            </span>
            {onViewInTasks && (
              <button onClick={onViewInTasks} style={{
                fontSize:13, fontVariantNumeric:'tabular-nums', fontWeight:700,
                padding:'4px 10px', borderRadius:7, cursor:'pointer',
                background:'color-mix(in oklab, var(--accent) 12%, transparent)', border:'1px solid color-mix(in oklab, var(--accent) 28%, transparent)',
                color:'var(--accent)',
              }}>View in Tasks →</button>
            )}
          </div>
        )}
        {status === 'done' && result && (
          <div style={{ marginBottom:12, padding:'12px', borderRadius:10, background:'color-mix(in oklab, var(--success) 7%, transparent)', border:'1px solid color-mix(in oklab, var(--success) 20%, transparent)', fontSize:14, color:'var(--text-secondary)', whiteSpace:'pre-wrap', lineHeight:1.55 }}>
            <div style={{ marginBottom:8, display:'flex', alignItems:'center', justifyContent:'space-between', flexWrap:'wrap', gap:6 }}>
              <span style={{ fontSize:13, color:'var(--success)' }}>✓ Completed</span>
              <div style={{ display:'flex', gap:5 }}>
                <span style={{ fontSize:13, padding:'2px 7px', borderRadius:999, color:'var(--accent)', background:'color-mix(in oklab, var(--accent) 10%, transparent)', border:'1px solid color-mix(in oklab, var(--accent) 20%, transparent)' }}>{agent.name}</span>
                {taskId && <span style={{ fontSize:13, padding:'2px 7px', borderRadius:999, color:'var(--text-muted)', background:'color-mix(in oklab, var(--ink) 5%, transparent)', border:'1px solid color-mix(in oklab, var(--ink) 9%, transparent)' }}>Task #{taskId}</span>}
              </div>
            </div>
            {result}
          </div>
        )}
        {status === 'waiting' && (
          <div role="status" style={{ marginBottom:12, padding:'10px 12px', borderRadius:10, background:'color-mix(in oklab, var(--warning) 10%, transparent)', border:'1px solid color-mix(in oklab, var(--warning) 25%, transparent)', display:'flex', alignItems:'center', justifyContent:'space-between', gap:8 }}>
            <span style={{ fontSize:13, color:'var(--text-primary)' }}>{result}</span>
            {onViewInTasks && (
              <button onClick={onViewInTasks} style={{ fontSize:13, fontWeight:700, padding:'4px 10px', borderRadius:7, cursor:'pointer', background:'color-mix(in oklab, var(--warning) 10%, transparent)', border:'1px solid color-mix(in oklab, var(--warning) 25%, transparent)', color:'var(--warning)' }}>View in Tasks →</button>
            )}
          </div>
        )}
        {(error || (status === 'error')) && (
          <div style={{ marginBottom:12, padding:'10px 12px', borderRadius:10, background:'color-mix(in oklab, var(--danger) 10%, transparent)', border:'1px solid color-mix(in oklab, var(--danger) 25%, transparent)', display:'flex', alignItems:'center', justifyContent:'space-between', gap:8 }}>
            <span style={{ fontSize:13, color:'var(--danger)' }}>{error || 'Task execution failed.'}</span>
            {taskId && onViewInTasks && (
              <button onClick={onViewInTasks} style={{
                fontSize:13, fontVariantNumeric:'tabular-nums', fontWeight:700,
                padding:'4px 10px', borderRadius:7, cursor:'pointer',
                background:'color-mix(in oklab, var(--danger) 10%, transparent)', border:'1px solid color-mix(in oklab, var(--danger) 25%, transparent)',
                color:'var(--danger)',
              }}>View in Tasks →</button>
            )}
          </div>
        )}
        <div style={{ display:'flex', gap:8 }}>
          <button onClick={run} disabled={busy || !task.trim()} style={{ flex:1, padding:'10px', borderRadius:12, background:'linear-gradient(135deg,var(--accent),var(--accent))', color:'var(--on-accent)', fontSize:14, fontWeight:700, border:'none', cursor:busy?'wait':'pointer', opacity:(busy||!task.trim())?0.6:1 }}>{busy ? 'Running…' : '▶ Run task'}</button>
          <button onClick={onClose} style={{ padding:'10px 18px', borderRadius:12, background:'color-mix(in oklab, var(--ink) 5%, transparent)', border:'1px solid color-mix(in oklab, var(--ink) 10%, transparent)', color:'var(--text-muted)', fontSize:14, cursor:'pointer' }}>Close</button>
        </div>
      </div>
    </div>
  );
}

// Map a backend agent record (AgentDefinition) to the card view-model.
function mapBackendAgent(a, agentTaskStats = {}) {
  const id = a.agent_id || a.id;
  const builtin = BUILTIN_AGENT_DEFS.find(b => b.id === id || b.name.toLowerCase() === (a.name || '').toLowerCase());
  const tags = a.tags || [];
  const origin = (tags.includes('onboarding') || tags.includes('specialist')) ? 'onboarding'
               : builtin ? 'builtin' : 'custom';
  return {
    id,
    name: a.name || 'Agent',
    role: a.role || 'Agent',
    icon: builtin?.icon || '◎',
    color: builtin?.color || 'var(--accent)',
    status: a.status || 'idle',
    currentTask: null,
    runtime: a.preferred_runtime || a.runtime_id || 'hermes',
    model: a.model || '—',
    specializations: a.task_specializations || [],
    origin,
    tasksWeek: agentTaskStats.weekTotal || a.use_count || 0,
    // BUG-10: show '—' when avgMs is 0 (backend doesn't yet track per-agent duration)
    avgMs: agentTaskStats.avgMs || 0,
    displayAvg: agentTaskStats.avgMs > 0
      ? (agentTaskStats.avgMs >= 1000 ? `${(agentTaskStats.avgMs / 1000).toFixed(1)}s` : `${agentTaskStats.avgMs}ms`)
      : '—',
    lastRun: a.last_used_at ? relTime(a.last_used_at) : '—',
    costPolicy: a.cost_policy || 'local_first',
    desc: a.description || builtin?.desc || '',
  };
}

// ── Main screen ───────────────────────────────────────────────────────────────
function AgentsScreen({ onNavigateToChat, onNavigateToTasks }) {
  const [showForm, setShowForm]         = React.useState(false);
  const [filter, setFilter]             = React.useState('all');
  const [runAgent, setRunAgent]         = React.useState(null);

  const [data, states, refetch] = useSafeData(null, {
    activity:  '/api/activity?limit=30',
    providers: '/api/providers',
    agents:    '/api/agents/',
    taskCounts: '/api/tasks/counts',
  }, { refreshMs: 30000 });

  // Derive last-run hints from activity feed per built-in agent name keyword
  const agentLastRun = React.useMemo(() => {
    const logs = data.activity?.logs || data.activity?.events || data.activity?.activity || [];
    const map = {};
    logs.forEach(log => {
      const text = ((log.message || '') + ' ' + (log.event_type || '')).toLowerCase();
      BUILTIN_AGENT_DEFS.forEach(a => {
        if (!map[a.id] && (text.includes(a.id) || text.includes(a.name.split(' ')[0].toLowerCase()))) {
          map[a.id] = relTime(log.created_at || log.timestamp);
        }
      });
    });
    return map;
  }, [data.activity]);

  // Wire real task counts per agent from /api/tasks/counts
  const agentTaskStats = React.useMemo(() => {
    const counts = data.taskCounts?.counts || {};
    return {
      weekDone:   counts.done_this_week   || 0,
      weekTodo:   counts.todo_this_week   || 0,
      weekTotal:  (counts.done_this_week  || 0) + (counts.in_progress_this_week || 0),
      avgMs:      counts.avg_task_ms      || 0,
      total:      counts.total            || 0,
    };
  }, [data.taskCounts]);

  // Derive CEO directive list from recent activity
  const ceoCycleData = React.useMemo(() => {
    const logs = data.activity?.logs || data.activity?.events || data.activity?.activity || [];
    return logs
      .filter(l => {
        const t = ((l.event_type || '') + ' ' + (l.message || '')).toLowerCase();
        return t.includes('agent') || t.includes('task') || t.includes('job');
      })
      .slice(0, 5)
      .map(l => ({
        to: (l.event_type || 'System').replace(/_/g, ' '),
        action: l.message || l.event_type || 'Activity',
        ago: relTime(l.created_at || l.timestamp),
      }));
  }, [data.activity]);

  // Real roster from the backend agent store (GET /api/agents/) merged with the
  // built-in catalog. Built-ins are shown only when the backend doesn't already
  // return an equivalent agent (matched by id or name).
  const backendAgents = React.useMemo(() => {
    const list = data.agents?.agents || (Array.isArray(data.agents) ? data.agents : []);
    return list.map(a => mapBackendAgent(a, agentTaskStats));
  }, [data.agents, agentTaskStats]);

  const agents = React.useMemo(() => {
    const seenIds   = new Set(backendAgents.map(a => a.id));
    const seenNames = new Set(backendAgents.map(a => (a.name || '').toLowerCase()));
    const builtins = BUILTIN_AGENT_DEFS
      .filter(b => !seenIds.has(b.id) && !seenNames.has(b.name.toLowerCase()))
      .map(a => ({ ...a, status:'idle', currentTask:null, tasksWeek: agentTaskStats.weekTotal || 0, avgMs: agentTaskStats.avgMs || 0, displayAvg: agentTaskStats.avgMs > 0 ? (agentTaskStats.avgMs >= 1000 ? `${(agentTaskStats.avgMs / 1000).toFixed(1)}s` : `${agentTaskStats.avgMs}ms`) : '—', lastRun: agentLastRun[a.id] || '—', origin:'builtin' }));
    return [...builtins, ...backendAgents];
  }, [backendAgents, agentLastRun, agentTaskStats]);

  // Navigate to Tasks board
  const handleViewTasks = () => onNavigateToTasks && onNavigateToTasks();

  const handleCreate = async (payload) => {
    await api.createAgent(payload);
    refetch();
  };

  const builtIn  = agents.filter(a => a.origin === 'builtin' && a.id !== 'ceo');
  const custom   = agents.filter(a => a.origin === 'custom' || a.origin === 'onboarding');

  const filtered = filter === 'all'     ? agents.filter(a => a.id !== 'ceo')
                 : filter === 'builtin' ? builtIn
                 : custom;

  return (
    <div style={{ padding:'20px 16px 48px', maxWidth:1200, margin:'0 auto' }}>
      <div style={{ display:'flex', alignItems:'flex-end', justifyContent:'space-between', flexWrap:'wrap', gap:10, marginBottom:18 }}>
        <div>
          <h1 style={{ fontSize:26, fontWeight:700, color:'var(--text-primary)', letterSpacing:'-0.04em', lineHeight:1.1, marginBottom:4 }}>Agent roster</h1>
          <p style={{ fontSize:14, color:'var(--text-tertiary)', lineHeight:1.5, maxWidth:480 }}>Built-in specialist agents + any custom agents you create. Complete onboarding to provision company-specific specialists.</p>
        </div>
        <button onClick={() => setShowForm(true)} style={{ display:'inline-flex', alignItems:'center', gap:7, padding:'10px 20px', borderRadius:999, fontSize:14, fontWeight:700, cursor:'pointer', background:'linear-gradient(135deg,var(--accent),var(--accent))', color:'var(--on-accent)', border:'none', boxShadow:'0 6px 20px color-mix(in oklab, var(--accent) 22%, transparent)' }}>+ New agent</button>
      </div>

      <CEOCyclePanel directives={ceoCycleData} loading={states.activity?.loading}/>
      <PipelinePanel/>
      <RuntimesBar/>

      {showForm && <NewAgentForm onCreate={handleCreate} onClose={() => setShowForm(false)}/>}
      {runAgent && <RunTaskModal agent={runAgent} onClose={() => setRunAgent(null)} onViewInTasks={handleViewTasks}/>}

      {states.agents?.error && (
        <div style={{ padding:'10px 14px', borderRadius:12, background:'color-mix(in oklab, var(--danger) 8%, transparent)', border:'1px solid color-mix(in oklab, var(--danger) 20%, transparent)', marginBottom:12, fontSize:13, color:'var(--danger)' }}>
          Couldn't load the live agent roster ({states.agents.error}). Showing the built-in catalog only.
        </div>
      )}

      {/* Filter tabs */}
      <div style={{ display:'flex', gap:6, marginBottom:14, flexWrap:'wrap' }}>
        {[
          { id:'all',     label:`All (${agents.filter(a=>a.id!=='ceo').length})` },
          { id:'builtin', label:`Built-in (${builtIn.length})` },
          { id:'custom',  label:`Custom (${custom.length})` },
        ].map(f => (
          <button key={f.id} onClick={() => setFilter(f.id)} style={{ padding:'5px 14px', borderRadius:999, fontSize:13, fontWeight:600, cursor:'pointer', background:filter===f.id?'color-mix(in oklab, var(--accent) 15%, transparent)':'color-mix(in oklab, var(--ink) 4%, transparent)', border:`1px solid ${filter===f.id?'color-mix(in oklab, var(--accent) 35%, transparent)':'color-mix(in oklab, var(--ink) 9%, transparent)'}`, color:filter===f.id?'var(--text-primary)':'var(--text-muted)', transition:'all 0.15s' }}>{f.label}</button>
        ))}
      </div>

      {/* Honest callout: provisioned specialists need onboarding */}
      {(filter === 'all' || filter === 'builtin') && (
        <div style={{ padding:'10px 14px', borderRadius:12, background:'color-mix(in oklab, var(--accent) 5%, transparent)', border:'1px solid color-mix(in oklab, var(--accent) 12%, transparent)', marginBottom:12, fontSize:13, color:'var(--text-muted)', lineHeight:1.5 }}>
          Company-specific specialists (Commerce, Content, Analytics…) appear here after you complete the Onboarding flow for your site.
        </div>
      )}

      <div style={{ display:'grid', gridTemplateColumns:'repeat(auto-fill,minmax(280px,1fr))', gap:14 }}>
        {filtered.map(agent => (
          <AgentCard key={agent.id} agent={agent} onChat={() => onNavigateToChat && onNavigateToChat(agent)} onRun={() => setRunAgent(agent)}/>
        ))}
        {filtered.length === 0 && (
          <div style={{ gridColumn:'1/-1', padding:'32px 0', textAlign:'center', fontSize:14, color:'var(--text-muted)' }}>
            No agents yet. Create one using the button above.
          </div>
        )}
      </div>
    </div>
  );
}

export { AgentsScreen, RunTaskModal };
export default AgentsScreen;
