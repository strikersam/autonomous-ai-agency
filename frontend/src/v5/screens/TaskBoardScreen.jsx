/* eslint-disable jsx-a11y/anchor-is-valid, no-unused-vars -- ported design prototype; hardened when wired to live data */
import React from 'react';
import Glyph from '../components/ui/Glyph';
import * as api from '../../api';
import { useSafeData } from '../hooks/useSafeData';
import { BOARD_PAGES, agencyDecides, agencyReviews, listState, tasksFrom, waitsForAgent } from '../taskPages';
import TaskDetailPanel from './TaskDetailPanel';

// taskboard.jsx — Task / Job Lifecycle Board

const LIFECYCLE_STAGES = [
  { id: 'todo',                 label: 'To Do',              color: 'var(--text-muted)', desc: 'Not started' },
  { id: 'queued',              label: 'Waiting',            color: 'var(--text-muted)', desc: 'In line for an agent' },
  { id: 'in_progress',         label: 'Running',            color: 'var(--accent)', desc: 'Agent executing' },
  { id: 'in_review',           label: 'Review',             color: 'var(--warning)', desc: 'Finished, being checked' },
  { id: 'blocked',             label: 'Blocked',            color: 'var(--warning)', desc: 'Waiting on input' },
  { id: 'needs_clarification', label: 'Needs Clarification', color: 'var(--violet)', desc: 'Awaiting context' },
  { id: 'done',                label: 'Done',               color: 'var(--success)', desc: 'Completed' },
  { id: 'failed',              label: 'Failed',             color: 'var(--danger)', desc: 'Error / retry' },
  { id: 'wont_do',             label: "Won't Do",           color: 'var(--text-muted)', desc: 'Human declined' },
];

const stageOf = (task) => (waitsForAgent(task) ? 'queued' : task.status);

const CLOSED = ['done', 'failed', 'wont_do'];

const HEALTH_COLORS = { on_track: 'var(--success)', at_risk: 'var(--warning)', off_track: 'var(--danger)', complete: 'var(--text-muted)' };
const HEALTH_DOTS   = { on_track: '●', at_risk: '●', off_track: '●', complete: '●' };

function relTime(epoch) {
  if (!epoch) return '—';
  // Epoch seconds from the task store; ISO strings from older records.
  const secs = typeof epoch === 'number' ? epoch : Date.parse(epoch) / 1000;
  if (!Number.isFinite(secs)) return '—';
  const diff = Math.max(0, Math.floor((Date.now() / 1000) - secs));
  if (diff < 60) return `${diff}s ago`;
  if (diff < 3600) return `${Math.floor(diff/60)}m ago`;
  if (diff < 86400) return `${Math.floor(diff/3600)}h ago`;
  return `${Math.floor(diff/86400)}d ago`;
}

const priorityColors = { urgent: 'var(--danger)', high: 'var(--warning)', medium: 'var(--accent)', low: 'var(--text-muted)' };
const typeColors     = { bug: 'var(--danger)', security: 'var(--warning)', task: 'var(--accent)', general: 'var(--accent)' };

function StageColumn({ stage, tasks, total, onApprove, onRetry, onCardClick }) {
  // The list is one page; the badge shows the real total from /counts.
  const count = Math.max(total ?? 0, tasks.length);
  return (
    <div style={{
      minWidth: 'clamp(160px, 80vw, 220px)', maxWidth: 260, flexShrink: 0,
      display: 'flex', flexDirection: 'column', gap: 8,
    }}>
      <div style={{
        padding: '8px 12px', borderRadius: 10,
        background: `color-mix(in oklab, ${stage.color} 6%, transparent)`,
        border: `1px solid color-mix(in oklab, ${stage.color} 13%, transparent)`,
      }}>
        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
            <span style={{ width: 8, height: 8, borderRadius: '50%', background: stage.color, display: 'inline-block', flexShrink: 0 }}/>
            <span style={{ fontSize:13, fontWeight: 700, color:'var(--text-primary)' }}>{stage.label}</span>
          </div>
          <span style={{ fontSize:13, fontVariantNumeric:'tabular-nums', color: 'var(--text-muted)', background: 'color-mix(in oklab, var(--ink) 6%, transparent)', padding: '1px 6px', borderRadius: 999 }}>{count}</span>
        </div>
        <div style={{ fontSize:13, color: 'var(--text-muted)', marginTop: 3, fontVariantNumeric:'tabular-nums' }}>{stage.desc}</div>
      </div>

      {tasks.map(task => (
        <TaskCard key={task.task_id} task={task} stageColor={stage.color} onApprove={onApprove} onRetry={onRetry} onCardClick={onCardClick}/>
      ))}

      {count > tasks.length && (
        <div style={{ fontSize:13, color: 'var(--text-muted)', textAlign: 'center', fontVariantNumeric:'tabular-nums' }}>
          Showing the newest {tasks.length} of {count}
        </div>
      )}

      {tasks.length === 0 && count === 0 && (
        <div style={{ padding: '16px 12px', borderRadius: 10, background: 'color-mix(in oklab, var(--ink) 1.5%, transparent)', border: '1px dashed color-mix(in oklab, var(--ink) 7%, transparent)', fontSize:13, color: 'var(--text-muted)', textAlign: 'center', fontVariantNumeric:'tabular-nums' }}>
          Empty
        </div>
      )}
    </div>
  );
}

// A card in the "To be approved" lane: leave a comment (guidance carried into
// the run) or approve for the task to be picked up. Replaces the old approval
// banner table, which was slow to scan and act on.
function GateCard({ task, busy, onApprove, onReject, onComment, onCardClick }) {
  const [note, setNote] = React.useState('');
  const [sending, setSending] = React.useState(false);
  const [deciding, setDeciding] = React.useState(!agencyDecides(task));
  React.useEffect(() => { if (!agencyDecides(task)) setDeciding(true); }, [task]);
  const send = async () => {
    const body = note.trim();
    if (!body || sending) return;
    setSending(true);
    await onComment(task.task_id, body);
    setSending(false);
    setNote('');
  };
  const GATE = 'var(--warning)';
  return (
    <div style={{
      borderRadius: 14, border: `1px solid color-mix(in oklab, ${GATE} 20%, transparent)`, background: `color-mix(in oklab, ${GATE} 4%, transparent)`,
      padding: '12px 14px', animation: 'fadeSlideUp 0.3s ease-out',
    }}>
      <div onClick={() => onCardClick && onCardClick(task.task_id)}
        style={{ fontSize:13, fontWeight: 600, color: 'var(--text-primary)', lineHeight: 1.5, cursor: 'pointer', marginBottom: 4 }}>
        {task.title}
      </div>
      <div style={{ fontSize:13, fontFamily: 'var(--font-mono)', color: 'var(--text-muted)', marginBottom: 10, wordBreak: 'break-all' }}>
        {task.task_id} · {task.owner_id}
      </div>
      {!deciding && (
        <div style={{ fontSize:13, color: 'var(--text-secondary)', lineHeight: 1.5 }}>
          Your team’s reviewer decides about this. You don’t have to do anything.{' '}
          <button type="button" onClick={() => setDeciding(true)} style={{ padding: 0, border: 'none', background: 'none', color: 'var(--accent)', fontSize:13, cursor: 'pointer', textDecoration: 'underline' }}>
            Decide yourself
          </button>
        </div>
      )}
      {deciding && <>
      <textarea
        value={note}
        onChange={e => setNote(e.target.value)}
        placeholder="Leave a comment / guidance (optional)…"
        rows={2}
        onClick={e => e.stopPropagation()}
        style={{ width: '100%', boxSizing: 'border-box', padding: '7px 9px', borderRadius: 9, fontSize:13,
          background: 'color-mix(in oklab, var(--ink) 5%, transparent)', border: '1px solid color-mix(in oklab, var(--ink) 12%, transparent)', color: 'var(--text-primary)',
          outline: 'none', resize: 'vertical', fontFamily: 'var(--font-main)', marginBottom: 8 }}
      />
      <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
        <button disabled={busy} onClick={() => onApprove(task.task_id, note.trim())} style={{
          flex: 1, minWidth: 90, padding: '6px 10px', borderRadius: 999, fontSize:13, fontWeight: 700,
          cursor: busy ? 'default' : 'pointer', opacity: busy ? 0.6 : 1,
          background: 'color-mix(in oklab, var(--success) 14%, transparent)', border: '1px solid color-mix(in oklab, var(--success) 30%, transparent)', color: 'var(--success)',
        }}>{busy ? '…' : '✓ Approve'}</button>
        {note.trim() && (
          <button disabled={sending} onClick={send} style={{
            padding: '6px 10px', borderRadius: 999, fontSize:13, fontWeight: 700,
            cursor: sending ? 'default' : 'pointer', opacity: sending ? 0.6 : 1,
            background: 'color-mix(in oklab, var(--accent) 12%, transparent)', border: '1px solid color-mix(in oklab, var(--accent) 30%, transparent)', color: 'var(--accent)',
          }}>{sending ? '…' : '💬 Comment'}</button>
        )}
        <button disabled={busy} onClick={() => onReject(task.task_id, note.trim())} style={{
          padding: '6px 10px', borderRadius: 999, fontSize:13, fontWeight: 700, cursor: busy ? 'default' : 'pointer',
          background: 'color-mix(in oklab, var(--danger) 8%, transparent)', border: '1px solid color-mix(in oklab, var(--danger) 22%, transparent)', color: 'var(--danger)',
        }}>✕</button>
      </div>
      </>}
    </div>
  );
}

function GateColumn({ tasks, pendingGate, onApprove, onReject, onComment, onCardClick }) {
  const GATE = 'var(--warning)';
  const shown = [...tasks.filter(t => !agencyDecides(t)), ...tasks.filter(agencyDecides)];
  const yours = tasks.some(t => !agencyDecides(t));
  return (
    <div style={{
      minWidth: 'clamp(180px, 82vw, 240px)', maxWidth: 280, flexShrink: 0,
      display: 'flex', flexDirection: 'column', gap: 8,
    }}>
      <div style={{ padding: '8px 12px', borderRadius: 10, background: `color-mix(in oklab, ${GATE} 7%, transparent)`, border: `1px solid color-mix(in oklab, ${GATE} 19%, transparent)` }}>
        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
            <span style={{ width: 8, height: 8, borderRadius: '50%', background: GATE, display: 'inline-block', flexShrink: 0 }}/>
            <span style={{ fontSize:13, fontWeight: 700, color:'var(--text-primary)' }}>To be approved</span>
          </div>
          <span style={{ fontSize:13, fontVariantNumeric:'tabular-nums', color: 'var(--text-muted)', background: 'color-mix(in oklab, var(--ink) 6%, transparent)', padding: '1px 6px', borderRadius: 999 }}>{tasks.length}</span>
        </div>
        <div style={{ fontSize:13, color: 'var(--text-muted)', marginTop: 3, fontVariantNumeric:'tabular-nums' }}>{yours ? 'Approve to run; your note goes with it' : 'Your team decides about these'}</div>
      </div>
      {shown.map(task => (
        <GateCard key={task.task_id} task={task} busy={pendingGate === task.task_id}
          onApprove={onApprove} onReject={onReject} onComment={onComment} onCardClick={onCardClick}/>
      ))}
      {tasks.length === 0 && (
        <div style={{ padding: '16px 12px', borderRadius: 10, background: 'color-mix(in oklab, var(--ink) 1.5%, transparent)', border: '1px dashed color-mix(in oklab, var(--ink) 7%, transparent)', fontSize:13, color: 'var(--text-muted)', textAlign: 'center', fontVariantNumeric:'tabular-nums' }}>
          Nothing to approve
        </div>
      )}
    </div>
  );
}

function TaskCard({ task, stageColor, onApprove, onRetry, onCardClick }) {
  const isApproved    = task.status === 'done';
  const isClarify     = task.status === 'needs_clarification';
  const typeColor     = typeColors[task.task_type] || typeColors.general;
  const priorityColor = priorityColors[task.priority] || 'var(--text-muted)';

  return (
    <div
      onClick={() => onCardClick && onCardClick(task.task_id)}
      style={{
        borderRadius: 14,
        border: `1px solid ${isApproved ? 'color-mix(in oklab, var(--success) 20%, transparent)' : isClarify ? 'color-mix(in oklab, var(--violet) 22%, transparent)' : 'color-mix(in oklab, var(--ink) 9%, transparent)'}`,
        background: isApproved ? 'color-mix(in oklab, var(--success) 4%, transparent)' : isClarify ? 'color-mix(in oklab, var(--violet) 4%, transparent)' : 'color-mix(in oklab, var(--ink) 3%, transparent)',
        padding: '12px 14px', cursor: 'pointer',
        transition: 'all 0.18s ease',
        animation: 'fadeSlideUp 0.3s ease-out',
      }}
      onMouseEnter={e => { e.currentTarget.style.background = isApproved ? 'color-mix(in oklab, var(--success) 7%, transparent)' : 'color-mix(in oklab, var(--ink) 5.5%, transparent)'; e.currentTarget.style.transform = 'translateY(-1px)'; }}
      onMouseLeave={e => { e.currentTarget.style.background = isApproved ? 'color-mix(in oklab, var(--success) 4%, transparent)' : isClarify ? 'color-mix(in oklab, var(--violet) 4%, transparent)' : 'color-mix(in oklab, var(--ink) 3%, transparent)'; e.currentTarget.style.transform = 'none'; }}>

      <div style={{ display: 'flex', alignItems: 'flex-start', gap: 6, marginBottom: 6 }}>
        <span style={{ width: 6, height: 6, borderRadius: '50%', background: priorityColor, flexShrink: 0, marginTop: 4 }}/>
        <span style={{ fontSize:13, fontWeight: 600, color: 'var(--text-primary)', lineHeight: 1.5, flex: 1 }}>{task.title}</span>
        {task.story_points != null && (
          <span style={{ fontSize:13, fontVariantNumeric:'tabular-nums', padding: '1px 6px', borderRadius: 6, background: 'color-mix(in oklab, var(--accent) 12%, transparent)', border: '1px solid color-mix(in oklab, var(--accent) 25%, transparent)', color: 'var(--accent)', flexShrink: 0 }}>{task.story_points}pt</span>
        )}
      </div>

      <div style={{ display: 'flex', gap: 5, flexWrap: 'wrap', marginBottom: 8 }}>
        <span style={{ fontSize:13, padding: '2px 7px', borderRadius: 999, color: typeColor, background: `color-mix(in oklab, ${typeColor} 8%, transparent)`, border: `1px solid color-mix(in oklab, ${typeColor} 19%, transparent)` }}>{task.task_type}</span>
        <span style={{ fontSize:13, padding: '2px 7px', borderRadius: 999, color: priorityColor, background: `color-mix(in oklab, ${priorityColor} 7%, transparent)`, border: `1px solid color-mix(in oklab, ${priorityColor} 16%, transparent)` }}>{task.priority}</span>
        {isClarify && (
          <span style={{ fontSize:13, padding: '2px 7px', borderRadius: 999, color: 'var(--violet)', background: 'color-mix(in oklab, var(--violet) 12%, transparent)', border: '1px solid color-mix(in oklab, var(--violet) 28%, transparent)' }}><Glyph g="❓"/> Clarify</span>
        )}
        {isApproved && (
          <span style={{ fontSize:13, padding: '2px 7px', borderRadius: 999, color: 'var(--success)', background: 'color-mix(in oklab, var(--success) 12%, transparent)', border: '1px solid color-mix(in oklab, var(--success) 25%, transparent)' }}>done ✓</span>
        )}
      </div>

      {task.tags && task.tags.length > 0 && (
        <div style={{ display: 'flex', gap: 4, flexWrap: 'wrap', marginBottom: 8 }}>
          {task.tags.slice(0,3).map(t => (
            <span key={t} style={{ fontSize:13, fontVariantNumeric:'tabular-nums', padding: '1px 6px', borderRadius: 5, color: 'var(--text-muted)', background: 'color-mix(in oklab, var(--ink) 5%, transparent)', border: '1px solid color-mix(in oklab, var(--ink) 9%, transparent)' }}>{t}</span>
          ))}
        </div>
      )}

      {task.blocked_reason && (
        <div style={{ marginBottom: 8, padding: '6px 10px', borderRadius: 8, background: 'color-mix(in oklab, var(--warning) 6%, transparent)', border: '1px solid color-mix(in oklab, var(--warning) 18%, transparent)', fontSize:13, color: 'var(--warning)', lineHeight: 1.4 }}>
          <Glyph g="⚠"/> {task.blocked_reason}
        </div>
      )}

      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8, marginTop: 4 }}>
        <span title={task.agent_id || undefined} style={{ fontSize:13, fontFamily: 'var(--font-mono)', color: 'var(--text-muted)', minWidth: 0, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
          {task.agent_id ? `@${task.agent_id}` : 'Unassigned'}
        </span>
        <span style={{ fontSize:13, fontVariantNumeric:'tabular-nums', color: 'var(--text-muted)', flexShrink: 0, whiteSpace: 'nowrap' }}>{relTime(task.updated_at)}</span>
      </div>

      {agencyReviews(task) && (
        <div style={{ marginTop: 10, fontSize: 13, color: 'var(--text-muted)' }}>Being checked automatically. You have nothing to do.</div>
      )}
      {task.status === 'in_review' && !agencyReviews(task) && (
        <button onClick={e => { e.stopPropagation(); onApprove(task.task_id); }} style={{
          marginTop: 10, width: '100%', padding: '7px', borderRadius: 8,
          background: 'color-mix(in oklab, var(--success) 12%, transparent)', border: '1px solid color-mix(in oklab, var(--success) 28%, transparent)',
          color: 'var(--success)', fontSize:13, fontWeight: 700, cursor: 'pointer',
          transition: 'all 0.15s ease',
        }}
        onMouseEnter={e => { e.currentTarget.style.background = 'color-mix(in oklab, var(--success) 20%, transparent)'; }}
        onMouseLeave={e => { e.currentTarget.style.background = 'color-mix(in oklab, var(--success) 12%, transparent)'; }}>
          → Approve & release
        </button>
      )}
      {task.status === 'failed' && (
        <button onClick={e => { e.stopPropagation(); onRetry(task.task_id); }} style={{
          marginTop: 10, width: '100%', padding: '7px', borderRadius: 8,
          background: 'color-mix(in oklab, var(--danger) 10%, transparent)', border: '1px solid color-mix(in oklab, var(--danger) 25%, transparent)',
          color: 'var(--danger)', fontSize:13, fontWeight: 700, cursor: 'pointer',
          transition: 'all 0.15s ease',
        }}
        onMouseEnter={e => { e.currentTarget.style.background = 'color-mix(in oklab, var(--danger) 18%, transparent)'; }}
        onMouseLeave={e => { e.currentTarget.style.background = 'color-mix(in oklab, var(--danger) 10%, transparent)'; }}>
          ↺ Retry
        </button>
      )}
    </div>
  );
}

// Sprint-grouped view

function SprintSection({ sprint, tasks, onCardClick, onApprove, onRetry }) {
  const health = sprint?.metrics?.health || 'on_track';
  const healthColor = HEALTH_COLORS[health] || 'var(--text-muted)';
  const pct = sprint?.metrics?.completion_percentage ?? 0;
  const daysLeft = sprint?.metrics?.days_remaining ?? 0;
  const review = sprint?.review || {};
  const notes = [...(sprint?.standup || []), ...(review.went_well || []), ...(review.went_poorly || []), ...(review.action_items || [])];

  return (
    <div style={{ marginBottom: 24 }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginBottom: 10 }}>
        <span style={{ fontSize: 14, fontWeight: 700, color:'var(--text-primary)' }}>{sprint?.name || 'No Sprint'}</span>
        {sprint?.status === 'completed' && (
          <span style={{ fontSize:13, color: 'var(--text-muted)', fontVariantNumeric:'tabular-nums' }}>Closed · {Math.round(pct)}% finished</span>
        )}
        {sprint && sprint.status !== 'completed' && (
          <>
            <span style={{ fontSize:13, color: healthColor, fontVariantNumeric:'tabular-nums' }}>
              {HEALTH_DOTS[health]} {health.replace(/_/g, ' ')}
            </span>
            <span style={{ fontSize:13, color: 'var(--text-muted)', fontVariantNumeric:'tabular-nums' }}>
              {Math.round(pct)}% · {Math.round(daysLeft)}d left
            </span>
          </>
        )}
        <span style={{ fontSize:13, color: 'var(--text-muted)', fontVariantNumeric:'tabular-nums', background: 'color-mix(in oklab, var(--ink) 5%, transparent)', padding: '1px 7px', borderRadius: 999 }}>{tasks.length}</span>
      </div>
      {sprint?.goal && <div style={{ fontSize:13, color:'var(--text-secondary)', marginBottom: 6 }}>{sprint.goal}</div>}
      {notes.length > 0 && (
        <ul style={{ margin: '0 0 10px', paddingLeft: 18, fontSize:13, color:'var(--text-muted)' }}>
          {notes.map(note => <li key={note}>{note}</li>)}
        </ul>
      )}
      <div style={{ display: 'flex', flexWrap: 'wrap', gap: 10 }}>
        {tasks.map(task => (
          <div key={task.task_id} style={{ width: 240 }}>
            <TaskCard task={task} stageColor={HEALTH_COLORS[health] || 'var(--text-muted)'} onApprove={onApprove} onRetry={onRetry} onCardClick={onCardClick} />
          </div>
        ))}
        {tasks.length === 0 && (
          <div style={{ padding: '12px 16px', borderRadius: 10, background: 'color-mix(in oklab, var(--ink) 1.5%, transparent)', border: '1px dashed color-mix(in oklab, var(--ink) 7%, transparent)', fontSize:13, color: 'var(--text-muted)', fontVariantNumeric:'tabular-nums' }}>
            No tasks in this sprint
          </div>
        )}
      </div>
    </div>
  );
}

function VelocityWidget() {
  const [velocity, setVelocity] = React.useState(null);
  React.useEffect(() => {
    api.fetchVelocity().then(r => setVelocity(r.data?.data)).catch(() => {});
  }, []);
  if (!velocity) return null;
  const history = (velocity.history || []).slice(-5);
  const maxVel = Math.max(...history.map(h => h.velocity), 1);
  return (
    <details style={{ marginTop: 16, padding: '14px 16px', borderRadius: 14, background: 'color-mix(in oklab, var(--ink) 2%, transparent)', border: '1px solid color-mix(in oklab, var(--ink) 8%, transparent)' }}>
      <summary style={{ fontSize:13, fontWeight: 600, color: 'var(--text-secondary)', cursor: 'pointer', listStyle: 'none', userSelect: 'none' }}>
        Velocity — {velocity.predicted_velocity}pt predicted ({velocity.sprint_count} sprints) ›
      </summary>
      {history.length > 0 && (
        <div style={{ marginTop: 12, display: 'flex', alignItems: 'flex-end', gap: 8, height: 60 }}>
          {history.map(h => (
            <div key={h.sprint_id} style={{ display: 'flex', flexDirection: 'column', alignItems: 'center', gap: 4, flex: 1 }}>
              <div style={{ width: '100%', background: 'color-mix(in oklab, var(--accent) 30%, transparent)', borderRadius: 4, height: `${(h.velocity / maxVel) * 48}px`, minHeight: 4 }} />
              <span style={{ fontSize:13, color: 'var(--text-muted)', fontVariantNumeric:'tabular-nums', textAlign: 'center', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap', maxWidth: 56 }}>{h.name}</span>
              <span style={{ fontSize:13, color: 'var(--accent)', fontVariantNumeric:'tabular-nums' }}>{h.velocity}</span>
            </div>
          ))}
        </div>
      )}
      {history.length === 0 && (
        <div style={{ marginTop: 8, fontSize:13, color: 'var(--text-muted)' }}>No completed sprints yet.</div>
      )}
    </details>
  );
}

function TaskBoardScreen() {
  const [filter, setFilter] = React.useState('all');
  const [viewMode, setViewMode] = React.useState('board'); // 'board' | 'sprint'
  const [pendingApprove, setPendingApprove] = React.useState(null);
  const [pendingRetry, setPendingRetry]     = React.useState(null);
  const [showNewTask, setShowNewTask] = React.useState(false);
  const [newTaskTitle, setNewTaskTitle] = React.useState('');
  const [newTaskDesc, setNewTaskDesc] = React.useState('');
  const [newTaskPriority, setNewTaskPriority] = React.useState('medium');
  const [newTaskType, setNewTaskType] = React.useState('task');
  const [newTaskPoints, setNewTaskPoints] = React.useState(null);
  const [newTaskSprint, setNewTaskSprint] = React.useState('');
  const [creatingTask, setCreatingTask] = React.useState(false);
  const [createError, setCreateError] = React.useState('');
  const [actionError, setActionError] = React.useState('');

  // Detail panel
  // ?task=<id> opens that task: the links in Telegram messages.
  const [selectedTaskId, setSelectedTaskId] = React.useState(
    () => new URLSearchParams(window.location.search).get('task'));

  // Sprint management
  const [sprints, setSprints] = React.useState([]);
  const [showNewSprint, setShowNewSprint] = React.useState(false);
  const [newSprintName, setNewSprintName] = React.useState('');
  const [newSprintGoal, setNewSprintGoal] = React.useState('');
  const [creatingSprint, setCreatingSprint] = React.useState(false);

  const [data, states, fetchAll] = useSafeData(null, {
    ...BOARD_PAGES,
    gated: '/api/tasks/awaiting-approval',
    counts: '/api/tasks/counts',
  }, { refreshMs: 15000 });

  const rawTasks = tasksFrom(data, BOARD_PAGES);
  // Tasks parked at the pre-execution approval gate. Fetched separately from
  // the board list: the paginated board misses older/system-owned tasks, and
  // these need a decision before their agent can run at all.
  const gatedTasks = data.gated?.tasks || [];
  const [pendingGate, setPendingGate] = React.useState(null);
  // Gated tasks are runnable (status todo/in_progress), so they also match a
  // lifecycle column. Without this set they render twice: once in the "To be
  // approved" GateColumn and again in the To Do / Running column — the
  // "duplicate task" the board was showing. Board view subtracts these ids
  // from the lifecycle columns; sprint view has no gate lane and is untouched.
  const gatedIds = new Set(gatedTasks.map(t => t.task_id));

  const fetchSprints = React.useCallback(() => {
    api.fetchSprints().then(r => setSprints(r.data?.data || [])).catch(() => {});
  }, []);

  React.useEffect(() => {
    if (viewMode === 'sprint') fetchSprints();
  }, [viewMode, fetchSprints]);

  const handleApprove = async (taskId) => {
    setActionError(''); setPendingApprove(taskId);
    try {
      const task = rawTasks.find(t => t.task_id === taskId);
      const pending = (task?.approval_checkpoints || []).filter(
        c => c.approved === null || c.approved === undefined,
      );
      if (pending.length) {
        // Sign off each outstanding review checkpoint. The /approve endpoint
        // requires a concrete { checkpoint_id, approve } body — the earlier
        // { approved: true } shape 422'd ("checkpoint_id: Field required;
        // approve: Field required"). The backend releases the task to DONE
        // once the last required checkpoint is approved.
        for (const cp of pending) {
          await api.approveTaskCheckpoint(taskId, {
            checkpoint_id: cp.checkpoint_id,
            approve: true,
            reason: 'Approved via board',
          });
        }
      } else {
        // A reviewed task with no explicit checkpoints is released by moving it
        // straight to DONE (IN_REVIEW → DONE is an allowed transition).
        await api.updateTask(taskId, { status: 'done' });
      }
    } catch (e) {
      setActionError(e?.response?.status === 404
        ? 'Not approved: this task no longer exists, or it is not yours to approve.'
        : api.fmtErr?.(e?.response?.data?.detail) || e?.message || 'Could not approve task.');
    }
    setPendingApprove(null);
    fetchAll();
  };

  const handleGateDecision = async (taskId, approve, note = '') => {
    setActionError(''); setPendingGate(taskId);
    try {
      await api.approveTaskExecution(taskId, {
        approve,
        reason: approve ? 'Approved via dashboard' : note.slice(0, 2000) || 'Rejected via dashboard',
        ...(approve && note ? { guidance: note } : {}),
      });
    } catch (e) {
      setActionError(api.fmtErr?.(e?.response?.data?.detail) || e?.message || 'Could not record the approval decision.');
    }
    setPendingGate(null);
    fetchAll();
  };

  const handleGateComment = async (taskId, body) => {
    setActionError('');
    try {
      await api.addTaskComment(taskId, { body });
    } catch (e) {
      setActionError(api.fmtErr?.(e?.response?.data?.detail) || e?.message || 'Could not post the comment.');
    }
    fetchAll();
  };

  const handleRetry = async (taskId) => {
    setActionError(''); setPendingRetry(taskId);
    try {
      await api.retryTask(taskId);
    } catch (e) {
      setActionError(api.fmtErr?.(e?.response?.data?.detail) || e?.message || 'Could not retry task.');
    }
    setPendingRetry(null);
    fetchAll();
  };

  const [retryingBlocked, setRetryingBlocked] = React.useState(false);
  const blockedCount = data.counts?.counts?.blocked ?? rawTasks.filter(t => t.status === 'blocked').length;
  const handleRetryBlocked = async () => {
    setActionError(''); setRetryingBlocked(true);
    try {
      const { retried, scanned, truncated } = (await api.retryBlockedTasks())?.data || {};
      if (truncated || (typeof retried === 'number' && typeof scanned === 'number' && retried < scanned)) {
        setActionError(`Retried ${retried ?? 0} of ${scanned ?? 0} blocked tasks${truncated ? ' (more remain, click again)' : ''}.`);
      }
    } catch (e) {
      setActionError(api.fmtErr?.(e?.response?.data?.detail) || e?.message || 'Could not retry blocked tasks.');
    }
    setRetryingBlocked(false);
    fetchAll();
  };

  const [retryingFailed, setRetryingFailed] = React.useState(false);
  // /counts is uncapped; the loaded page is not, so an old failure can sit past it.
  const failedCount = data.counts?.counts?.failed ?? rawTasks.filter(t => t.status === 'failed').length;
  const handleRetryFailed = async () => {
    setActionError(''); setRetryingFailed(true);
    try {
      const res = await api.retryFailedTasks();
      const { retried, scanned, truncated } = res?.data || {};
      if (truncated || (typeof retried === 'number' && typeof scanned === 'number' && retried < scanned)) {
        setActionError(`Retried ${retried ?? 0} of ${scanned ?? 0} failed tasks${truncated ? ' (more remain, click again)' : ''}.`);
      }
    } catch (e) {
      setActionError(api.fmtErr?.(e?.response?.data?.detail) || e?.message || 'Could not retry failed tasks.');
    }
    setRetryingFailed(false);
    fetchAll();
  };

  const handleCreateSprint = async () => {
    if (!newSprintName.trim()) return;
    setCreatingSprint(true);
    try {
      await api.createSprint({ name: newSprintName.trim(), goal: newSprintGoal.trim() });
      setShowNewSprint(false); setNewSprintName(''); setNewSprintGoal('');
      fetchSprints();
    } catch (e) {
      setActionError(api.fmtErr(e?.response?.data?.detail) || e?.message || 'Could not create sprint.');
    }
    setCreatingSprint(false);
  };

  const filtered = filter === 'all' ? rawTasks
    : rawTasks.filter(t => t.priority === filter || t.task_type === filter);

  // A backend without `queued` in /counts: count the loaded ones.
  const queuedCount = data.counts?.queued
    ?? rawTasks.filter(t => stageOf(t) === 'queued' && !gatedIds.has(t.task_id)).length;

  // A list that failed must say so: its tasks would otherwise just be missing.
  const { loading, error } = listState(states, ['gated', ...Object.keys(BOARD_PAGES)]);

  // Closed tasks come in short pages. The plain board says so per column; filters and sprints here.
  const closedShown = rawTasks.filter(t => CLOSED.includes(t.status)).length;
  const closedTotal = CLOSED.reduce((n, s) => n + (data.counts?.counts?.[s] || 0), 0);
  const hidesClosed = (filter !== 'all' || viewMode === 'sprint') && closedShown > 0 && closedTotal > closedShown;

  // Sprint view: group tasks by sprint_id
  const sprintMap = {};
  filtered.forEach(t => {
    const key = t.sprint_id || '__none__';
    sprintMap[key] = sprintMap[key] || [];
    sprintMap[key].push(t);
  });
  const sprintById = Object.fromEntries(sprints.map(s => [s.sprint_id, s]));
  // Ordered: known sprints first, then "No Sprint"
  const sprintGroups = [
    ...sprints.filter(s => s.status === 'active' || sprintMap[s.sprint_id]?.length > 0).map(s => ({ sprint: s, tasks: sprintMap[s.sprint_id] || [] })),
    ...(sprintMap['__none__']?.length > 0 ? [{ sprint: null, tasks: sprintMap['__none__'] }] : []),
  ];

  const FIBONACCI = [1, 2, 3, 5, 8, 13];

  return (
    <div style={{ display: 'flex', flexDirection: 'column', height: '100%', overflow: 'hidden' }}>
      {/* Header */}
      <div style={{ padding: '20px 20px 0', flexShrink: 0 }}>
        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: 10, marginBottom: 14 }}>
          <div>
            <h1 style={{ fontSize: 22, fontWeight:700, color:'var(--text-primary)', letterSpacing: '-0.04em', lineHeight: 1.1 }}>Job board</h1>
          </div>
          <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', alignItems: 'center' }}>
            {/* View toggle */}
            <div style={{ display: 'flex', borderRadius: 999, overflow: 'hidden', border: '1px solid color-mix(in oklab, var(--ink) 10%, transparent)' }}>
              {['board', 'sprint'].map(mode => (
                <button key={mode} onClick={() => setViewMode(mode)} style={{
                  padding: '5px 14px', fontSize:13, fontWeight: 600, cursor: 'pointer',
                  background: viewMode === mode ? 'color-mix(in oklab, var(--accent) 18%, transparent)' : 'color-mix(in oklab, var(--ink) 4%, transparent)',
                  border: 'none',
                  color: viewMode === mode ? 'var(--text-primary)' : 'var(--text-muted)',
                  textTransform: 'capitalize',
                }}>{mode}</button>
              ))}
            </div>
            {/* Filter chips */}
            {['all', 'urgent', 'bug', 'security'].map(f => (
              <button key={f} onClick={() => setFilter(f)} style={{
                padding: '5px 14px', borderRadius: 999, fontSize:13, fontWeight: 600, cursor: 'pointer',
                background: filter === f ? 'color-mix(in oklab, var(--accent) 15%, transparent)' : 'color-mix(in oklab, var(--ink) 5%, transparent)',
                border: `1px solid ${filter === f ? 'color-mix(in oklab, var(--accent) 35%, transparent)' : 'color-mix(in oklab, var(--ink) 10%, transparent)'}`,
                color: filter === f ? 'var(--text-primary)' : 'var(--text-muted)',
                textTransform: 'capitalize', transition: 'all 0.15s ease',
              }}>{f}</button>
            ))}
            {viewMode === 'sprint' && (
              <button onClick={() => setShowNewSprint(true)} style={{
                padding: '5px 14px', borderRadius: 999, fontSize:13, fontWeight: 700, cursor: 'pointer',
                background: 'color-mix(in oklab, var(--violet) 12%, transparent)', border: '1px solid color-mix(in oklab, var(--violet) 28%, transparent)',
                color: 'var(--violet)', transition: 'all 0.15s ease',
              }}>New Sprint +</button>
            )}
            {blockedCount > 0 && (
              <button onClick={handleRetryBlocked} disabled={retryingBlocked} style={{
                padding: '5px 14px', borderRadius: 999, fontSize:13, fontWeight: 700,
                cursor: retryingBlocked ? 'default' : 'pointer', opacity: retryingBlocked ? 0.6 : 1,
                background: 'color-mix(in oklab, var(--warning) 12%, transparent)', border: '1px solid color-mix(in oklab, var(--warning) 30%, transparent)',
                color: 'var(--warning)', transition: 'all 0.15s ease',
              }}>{retryingBlocked ? 'Retrying…' : `↻ Retry all blocked (${blockedCount})`}</button>
            )}
            {failedCount > 0 && (
              <button onClick={handleRetryFailed} disabled={retryingFailed} style={{
                padding: '5px 14px', borderRadius: 999, fontSize:13, fontWeight: 700,
                cursor: retryingFailed ? 'default' : 'pointer', opacity: retryingFailed ? 0.6 : 1,
                background: 'color-mix(in oklab, var(--danger) 12%, transparent)', border: '1px solid color-mix(in oklab, var(--danger) 30%, transparent)',
                color: 'var(--danger)', transition: 'all 0.15s ease',
              }}>{retryingFailed ? 'Retrying…' : `↻ Retry all failed (${failedCount})`}</button>
            )}
            <button onClick={() => { setShowNewTask(true); setCreateError(''); }} style={{
              padding: '5px 14px', borderRadius: 999, fontSize:13, fontWeight: 700, cursor: 'pointer',
              background: 'color-mix(in oklab, var(--success) 12%, transparent)', border: '1px solid color-mix(in oklab, var(--success) 28%, transparent)',
              color: 'var(--success)', transition: 'all 0.15s ease',
            }}>+ New task</button>
          </div>
        </div>

        {error && (
          <div style={{ marginBottom: 10, padding: '8px 12px', borderRadius: 10, background: 'color-mix(in oklab, var(--danger) 7%, transparent)', border: '1px solid color-mix(in oklab, var(--danger) 18%, transparent)', fontSize:13, color: 'var(--danger)' }}>
            Could not load tasks: {error}
          </div>
        )}
        {actionError && (
          <div style={{ marginBottom: 10, padding: '8px 12px', borderRadius: 10, background: 'color-mix(in oklab, var(--warning) 7%, transparent)', border: '1px solid color-mix(in oklab, var(--warning) 18%, transparent)', fontSize:13, color: 'var(--warning)', cursor: 'pointer' }} onClick={() => setActionError('')}>
            {actionError} <span style={{ fontSize:13, opacity: 0.6 }}>(click to dismiss)</span>
          </div>
        )}
        {hidesClosed && (
          <div style={{ marginBottom: 10, fontSize:13, color: 'var(--text-muted)', fontVariantNumeric:'tabular-nums' }}>
            Covers the newest {closedShown} of {closedTotal} closed tasks.
          </div>
        )}
        {loading && !error && (
          <div style={{ marginBottom: 10, fontSize:13, color: 'var(--text-muted)', fontVariantNumeric:'tabular-nums' }}>Loading tasks…</div>
        )}
      </div>

      {/* New Task Modal */}
      {showNewTask && (
        <div style={{ position:'fixed', inset:0, zIndex:200, background:'color-mix(in oklab, var(--shade) 70%, transparent)', display:'flex', alignItems:'center', justifyContent:'center', padding:16 }}>
          <div style={{ background:'color-mix(in oklab, var(--bg-surface) 98%, transparent)', border:'1px solid color-mix(in oklab, var(--ink) 12%, transparent)', borderRadius:14, padding:'28px 24px', width:'100%', maxWidth:480 }}>
            <div style={{ fontSize:15, fontWeight:700, color:'var(--text-primary)', marginBottom:16 }}>Create new task</div>
            <div style={{ display:'flex', flexDirection:'column', gap:10 }}>
              <input value={newTaskTitle} onChange={e => setNewTaskTitle(e.target.value)} placeholder="Task title"
                style={{ padding:'10px 14px', borderRadius:10, fontSize:14, background:'color-mix(in oklab, var(--ink) 5%, transparent)', border:'1px solid color-mix(in oklab, var(--ink) 12%, transparent)', color:'var(--text-primary)', outline:'none' }} autoFocus />
              <textarea value={newTaskDesc} onChange={e => setNewTaskDesc(e.target.value)} placeholder="Description (optional)" rows={3}
                style={{ padding:'10px 14px', borderRadius:10, fontSize:14, background:'color-mix(in oklab, var(--ink) 5%, transparent)', border:'1px solid color-mix(in oklab, var(--ink) 12%, transparent)', color:'var(--text-primary)', outline:'none', resize:'vertical', fontFamily:'var(--font-main)' }} />
              <div style={{ display:'flex', gap:8 }}>
                <select value={newTaskPriority} onChange={e => setNewTaskPriority(e.target.value)}
                  style={{ flex:1, padding:'9px 12px', borderRadius:10, fontSize:14, background:'color-mix(in oklab, var(--ink) 5%, transparent)', border:'1px solid color-mix(in oklab, var(--ink) 12%, transparent)', color:'var(--text-primary)', outline:'none' }}>
                  {['urgent','high','medium','low'].map(p => <option key={p} value={p}>{p}</option>)}
                </select>
                <select value={newTaskType} onChange={e => setNewTaskType(e.target.value)}
                  style={{ flex:1, padding:'9px 12px', borderRadius:10, fontSize:14, background:'color-mix(in oklab, var(--ink) 5%, transparent)', border:'1px solid color-mix(in oklab, var(--ink) 12%, transparent)', color:'var(--text-primary)', outline:'none' }}>
                  {['task','bug','security','general'].map(t => <option key={t} value={t}>{t}</option>)}
                </select>
              </div>
              {/* Story points */}
              <div style={{ display:'flex', alignItems:'center', gap:6 }}>
                <span style={{ fontSize:13, color:'var(--text-muted)', fontVariantNumeric:'tabular-nums', minWidth:72 }}>Story points</span>
                {[null, ...FIBONACCI].map(pts => (
                  <button key={pts ?? '?'} onClick={() => setNewTaskPoints(pts)} type="button" style={{
                    padding:'3px 9px', borderRadius:6, fontSize:13, fontWeight:700, cursor:'pointer',
                    background: newTaskPoints === pts ? 'color-mix(in oklab, var(--accent) 20%, transparent)' : 'color-mix(in oklab, var(--ink) 4%, transparent)',
                    border:`1px solid ${newTaskPoints === pts ? 'color-mix(in oklab, var(--accent) 40%, transparent)' : 'color-mix(in oklab, var(--ink) 9%, transparent)'}`,
                    color: newTaskPoints === pts ? 'var(--accent)' : 'var(--text-muted)',
                  }}>{pts ?? '?'}</button>
                ))}
              </div>
              {/* Sprint */}
              <select value={newTaskSprint} onChange={e => setNewTaskSprint(e.target.value)}
                style={{ padding:'9px 12px', borderRadius:10, fontSize:14, background:'color-mix(in oklab, var(--ink) 5%, transparent)', border:'1px solid color-mix(in oklab, var(--ink) 12%, transparent)', color:'var(--text-primary)', outline:'none' }}>
                <option value="">No sprint</option>
                {sprints.map(s => <option key={s.sprint_id} value={s.sprint_id}>{s.name}</option>)}
              </select>
            </div>
            {createError && (
              <div style={{ marginTop:14, padding:'9px 12px', borderRadius:10, background:'color-mix(in oklab, var(--danger) 7%, transparent)', border:'1px solid color-mix(in oklab, var(--danger) 18%, transparent)', fontSize:13, color:'var(--danger)', lineHeight:1.5 }}>
                {createError}
              </div>
            )}
            <div style={{ display:'flex', gap:10, justifyContent:'flex-end', marginTop:16 }}>
              <button onClick={() => { setShowNewTask(false); setNewTaskTitle(''); setNewTaskDesc(''); setCreateError(''); setNewTaskPoints(null); setNewTaskSprint(''); }}
                style={{ padding:'9px 18px', borderRadius:10, fontSize:14, fontWeight:700, background:'color-mix(in oklab, var(--ink) 6%, transparent)', border:'1px solid color-mix(in oklab, var(--ink) 10%, transparent)', color:'var(--text-secondary)', cursor:'pointer' }}>Cancel</button>
              <button disabled={!newTaskTitle.trim() || creatingTask} onClick={async () => {
                setCreateError(''); setCreatingTask(true);
                try {
                  await api.createTask({
                    title: newTaskTitle.trim(), description: newTaskDesc.trim(),
                    priority: newTaskPriority, task_type: newTaskType,
                    story_points: newTaskPoints ?? undefined,
                    sprint_id: newTaskSprint || undefined,
                  });
                  setShowNewTask(false); setNewTaskTitle(''); setNewTaskDesc(''); setNewTaskPoints(null); setNewTaskSprint('');
                  fetchAll();
                } catch (e) { setCreateError(api.fmtErr?.(e?.response?.data?.detail) || e?.message || 'Could not create task. Check your connection and try again.'); }
                finally { setCreatingTask(false); }
              }}
                style={{ padding:'9px 18px', borderRadius:10, fontSize:14, fontWeight:700, background:newTaskTitle.trim() && !creatingTask ? 'linear-gradient(135deg,var(--accent),var(--accent))' : 'color-mix(in oklab, var(--accent) 20%, transparent)', border:'none', color:'var(--text-primary)', cursor: newTaskTitle.trim() && !creatingTask ? 'pointer' : 'not-allowed' }}>
                {creatingTask ? 'Creating…' : 'Create task'}
              </button>
            </div>
          </div>
        </div>
      )}

      {/* New Sprint Modal */}
      {showNewSprint && (
        <div style={{ position:'fixed', inset:0, zIndex:200, background:'color-mix(in oklab, var(--shade) 70%, transparent)', display:'flex', alignItems:'center', justifyContent:'center', padding:16 }}>
          <div style={{ background:'color-mix(in oklab, var(--bg-surface) 98%, transparent)', border:'1px solid color-mix(in oklab, var(--ink) 12%, transparent)', borderRadius:14, padding:'28px 24px', width:'100%', maxWidth:440 }}>
            <div style={{ fontSize:15, fontWeight:700, color:'var(--text-primary)', marginBottom:16 }}>New Sprint</div>
            <div style={{ padding:'8px 12px', borderRadius:8, background:'color-mix(in oklab, var(--violet) 6%, transparent)', border:'1px solid color-mix(in oklab, var(--violet) 15%, transparent)', fontSize:13, color:'var(--violet)', marginBottom:14 }}>
              While your sprint runs, the agency does not start one of its own.
            </div>
            <div style={{ display:'flex', flexDirection:'column', gap:10 }}>
              <input value={newSprintName} onChange={e => setNewSprintName(e.target.value)} placeholder="Sprint name (e.g. Sprint 12)" autoFocus
                style={{ padding:'10px 14px', borderRadius:10, fontSize:14, background:'color-mix(in oklab, var(--ink) 5%, transparent)', border:'1px solid color-mix(in oklab, var(--ink) 12%, transparent)', color:'var(--text-primary)', outline:'none' }} />
              <textarea value={newSprintGoal} onChange={e => setNewSprintGoal(e.target.value)} placeholder="Sprint goal (optional)" rows={2}
                style={{ padding:'10px 14px', borderRadius:10, fontSize:14, background:'color-mix(in oklab, var(--ink) 5%, transparent)', border:'1px solid color-mix(in oklab, var(--ink) 12%, transparent)', color:'var(--text-primary)', outline:'none', resize:'vertical', fontFamily:'var(--font-main)' }} />
            </div>
            <div style={{ display:'flex', gap:10, justifyContent:'flex-end', marginTop:16 }}>
              <button onClick={() => { setShowNewSprint(false); setNewSprintName(''); setNewSprintGoal(''); }}
                style={{ padding:'9px 18px', borderRadius:10, fontSize:14, fontWeight:700, background:'color-mix(in oklab, var(--ink) 6%, transparent)', border:'1px solid color-mix(in oklab, var(--ink) 10%, transparent)', color:'var(--text-secondary)', cursor:'pointer' }}>Cancel</button>
              <button disabled={!newSprintName.trim() || creatingSprint} onClick={handleCreateSprint}
                style={{ padding:'9px 18px', borderRadius:10, fontSize:14, fontWeight:700, background:newSprintName.trim() && !creatingSprint ? 'color-mix(in oklab, var(--violet) 20%, transparent)' : 'color-mix(in oklab, var(--ink) 4%, transparent)', border:`1px solid ${newSprintName.trim() ? 'color-mix(in oklab, var(--violet) 40%, transparent)' : 'color-mix(in oklab, var(--ink) 8%, transparent)'}`, color: newSprintName.trim() ? 'var(--violet)' : 'var(--text-muted)', cursor: newSprintName.trim() && !creatingSprint ? 'pointer' : 'not-allowed' }}>
                {creatingSprint ? 'Creating…' : 'Create sprint'}
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Board / Sprint view */}
      {viewMode === 'board' ? (
        <div style={{ flex: 1, overflowX: 'auto', overflowY: 'auto', padding: '14px 20px 32px', display: 'flex', gap: 14 }} className="scrollbar-hide task-board-columns">
          {gatedTasks.length > 0 && (
            <GateColumn
              tasks={gatedTasks}
              pendingGate={pendingGate}
              onApprove={(id, note) => handleGateDecision(id, true, note)}
              onReject={(id, note) => handleGateDecision(id, false, note)}
              onComment={handleGateComment}
              onCardClick={setSelectedTaskId}
            />
          )}
          {!loading && !error && rawTasks.length === 0 && gatedTasks.length === 0 ? (
            <div style={{ margin: 'auto', padding: '48px 32px', textAlign: 'center', color: 'var(--text-muted)', fontSize:14, lineHeight: 1.8 }}>
              <div style={{ fontSize: 32, marginBottom: 12 }}><Glyph g="📋"/></div>
              <div style={{ fontWeight: 700, color: 'var(--text-secondary)', marginBottom: 6 }}>No tasks yet</div>
              <div>Create tasks via the backend API or the Chat screen by asking an agent to create a task for you.</div>
            </div>
          ) : (
            LIFECYCLE_STAGES.map(stage => {
              const stageTasks = filtered.filter(
                t => stageOf(t) === stage.id && !gatedIds.has(t.task_id),
              );
              // Counts are unfiltered, so they only apply to the "all" view.
              // awaiting_approval is uncapped; the gated list stops at 50.
              const gatedInStage = data.counts?.awaiting_approval
                ? (data.counts.awaiting_approval[stage.id] || 0)
                : gatedTasks.filter(t => t.status === stage.id).length;
              const queuedInStage = stage.id === 'in_progress' ? queuedCount : 0;
              const stageCount = stage.id === 'queued' ? queuedCount : data.counts?.counts?.[stage.id] || 0;
              const stageTotal = filter === 'all' && data.counts?.counts
                ? Math.max(0, stageCount - gatedInStage - queuedInStage)
                : undefined;
              return (
                <StageColumn
                  key={stage.id}
                  stage={stage}
                  tasks={stageTasks}
                  total={stageTotal}
                  onApprove={handleApprove}
                  onRetry={handleRetry}
                  onCardClick={setSelectedTaskId}
                />
              );
            })
          )}
        </div>
      ) : (
        <div style={{ flex: 1, overflowY: 'auto', padding: '14px 20px 32px' }}>
          {sprintGroups.length === 0 && !loading && (
            <div style={{ padding: '48px 32px', textAlign: 'center', color: 'var(--text-muted)', fontSize:14 }}>
              <div style={{ fontSize: 32, marginBottom: 12 }}><Glyph g="🏃"/></div>
              <div style={{ fontWeight: 700, color: 'var(--text-secondary)', marginBottom: 6 }}>No sprints yet</div>
              <div>Click "New Sprint +" to create your first sprint.</div>
            </div>
          )}
          {sprintGroups.map(({ sprint, tasks }) => (
            <SprintSection
              key={sprint?.sprint_id || '__none__'}
              sprint={sprint}
              tasks={tasks}
              onCardClick={setSelectedTaskId}
              onApprove={handleApprove}
              onRetry={handleRetry}
            />
          ))}
          {sprintGroups.length > 0 && <VelocityWidget />}
        </div>
      )}

      {/* Detail Panel */}
      {selectedTaskId && (
        <TaskDetailPanel
          taskId={selectedTaskId}
          onClose={() => {
            setSelectedTaskId(null);
            if (window.location.search) window.history.replaceState(window.history.state, '', window.location.pathname);
          }}
          onTaskUpdated={fetchAll}
        />
      )}
    </div>
  );
}

export { TaskBoardScreen };
export default TaskBoardScreen;
