/**
 * ScheduledTasksScreen — the admin view of scheduled loops and in-flight runs.
 *
 * Pinned: both lists render from the API, and Stop never fires on the first
 * click — only the explicit "Confirm stop" sends the request.
 */
import React from 'react';
import { act, render, screen, waitFor, fireEvent } from '@testing-library/react';
import ScheduledTasksScreen from '../v5/screens/ScheduledTasksScreen';
import { plainTitle } from '../v5/plainWords';

vi.mock('../api', () => ({
  fmtErr: (d) => (typeof d === 'string' ? d : null),
  getScheduledTasks: vi.fn(),
  stopScheduledRun: vi.fn(),
}));

import { getScheduledTasks, stopScheduledRun } from '../api';

const view = (overrides = {}) => ({
  loops: [{
    id: 'autonomous-cycle', name: 'Autonomous Agency Cycle', pattern: 'autonomy-tick', level: 'L3',
    trigger: 'schedule', cadence: 'every 2 min', runs_per_day: 720, cost: 'high',
    source: '.github/workflows/autonomous-cycle.yml', self_heal: true, gate: 'telegram', purpose: '',
  }],
  loops_error: false,
  ledger_enabled: true,
  in_flight: [{
    run_id: 'run_abc', task_id: 't1', task_title: 'Write the report', state: 'running',
    owner_id: 'alice', initiated_by: 'user:alice', agent_id: null, cancel_requested: false,
    created_at: 1, updated_at: 2,
  }],
  ...overrides,
});

beforeEach(() => {
  vi.clearAllMocks();
});

test('lists scheduled loops and in-flight runs', async () => {
  getScheduledTasks.mockResolvedValue({ data: view() });
  render(<ScheduledTasksScreen />);
  expect(await screen.findByText('Autonomous Agency Cycle')).toBeInTheDocument();
  expect(screen.getByText('Write the report')).toBeInTheDocument();
  expect(screen.getByText('every 2 min')).toBeInTheDocument();
});

test('a schedule is described in plain words', async () => {
  const loop = { ...view().loops[0], summary: 'Plans the next piece of work.', purpose: 'Drive one tick' };
  getScheduledTasks.mockResolvedValue({ data: view({ loops: [loop] }) });
  render(<ScheduledTasksScreen />);
  expect(await screen.findByText('Plans the next piece of work.')).toBeInTheDocument();
  expect(screen.getByText('Drive one tick').closest('details')).not.toHaveAttribute('open');
});

test('ages keep counting while the page is open', async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    const now = Date.now() / 1000;
    getScheduledTasks.mockResolvedValue({ data: view({ in_flight: [{ ...view().in_flight[0], updated_at: now }] }) });
    render(<ScheduledTasksScreen />);
    expect(await screen.findByText('just now')).toBeInTheDocument();
    await act(async () => { await vi.advanceTimersByTimeAsync(3 * 60 * 1000); });
    expect(screen.getByText(/^[23] minutes ago$/)).toBeInTheDocument();
  } finally {
    vi.useRealTimers();
  }
});

test('stop needs a confirm step before the request is sent', async () => {
  getScheduledTasks.mockResolvedValue({ data: view() });
  stopScheduledRun.mockResolvedValue({ data: { run_id: 'run_abc', state: 'running', settled: false, cancel_requested: true, flagged: ['run_abc'] } });
  render(<ScheduledTasksScreen />);
  fireEvent.click(await screen.findByRole('button', { name: 'Stop' }));
  expect(stopScheduledRun).not.toHaveBeenCalled();

  fireEvent.click(screen.getByRole('button', { name: 'Keep running' }));
  expect(screen.queryByRole('button', { name: 'Confirm stop' })).not.toBeInTheDocument();
  expect(stopScheduledRun).not.toHaveBeenCalled();

  fireEvent.click(screen.getByRole('button', { name: 'Stop' }));
  fireEvent.click(screen.getByRole('button', { name: 'Confirm stop' }));
  await waitFor(() => expect(stopScheduledRun).toHaveBeenCalledWith('run_abc'));
  expect(await screen.findByRole('status')).toHaveTextContent('Stopping: Write the report');
  expect(getScheduledTasks).toHaveBeenCalledTimes(2);
});

test('shows the server error when stop is refused', async () => {
  getScheduledTasks.mockResolvedValue({ data: view() });
  stopScheduledRun.mockRejectedValue({ response: { data: { detail: 'Run already finished' } } });
  render(<ScheduledTasksScreen />);
  fireEvent.click(await screen.findByRole('button', { name: 'Stop' }));
  fireEvent.click(screen.getByRole('button', { name: 'Confirm stop' }));
  expect(await screen.findByRole('alert')).toHaveTextContent('Run already finished');
});

test('empty fleet and ledger-off states are explained', async () => {
  getScheduledTasks.mockResolvedValue({ data: view({ loops: [], loops_error: true, in_flight: [], ledger_enabled: false }) });
  render(<ScheduledTasksScreen />);
  expect(await screen.findByText('Nothing is running right now.')).toBeInTheDocument();
  expect(screen.getByText(/list of schedules could not be loaded/)).toBeInTheDocument();
  expect(screen.getByText(/Recording of runs is off/)).toBeInTheDocument();
});

test('shows plain words, with ids only under Details', async () => {
  const raw = 'Fix alert: hermes_server: task task_a1dfd4aca2b35f50 failed: RuntimeExecutionError: Runtime';
  const run = { ...view().in_flight[0], initiated_by: 'system:dispatcher', updated_at: Date.now() / 1000 - 300 };
  getScheduledTasks.mockResolvedValue({ data: view({ in_flight: [
    { ...run, run_id: 'run_1', task_title: raw },
    { ...run, run_id: 'run_2', task_title: null, task_missing: true, state: 'retrying' },
    { ...run, run_id: 'run_3', task_id: null, task_title: null },
  ] }) });
  render(<ScheduledTasksScreen />);

  const working = await screen.findByRole('region', { name: 'Working now' });
  expect(working).toHaveTextContent('Look into an agency task that failed');
  expect(working).toHaveTextContent('Working on it');
  expect(working).toHaveTextContent('5 minutes ago');
  expect(screen.getByText('run_1').closest('details')).not.toHaveAttribute('open');
  expect(working).toHaveTextContent('Agency work without a name');
  expect(working).not.toHaveTextContent('no longer exists');
  const waiting = screen.getByRole('region', { name: 'Waiting' });
  expect(waiting).toHaveTextContent('A task that no longer exists');
  expect(waiting).toHaveTextContent('Waiting to try again');
});

test.each([
  ['agency: Fix llm-wiki backend config error', 'Fix llm-wiki backend config error'],
  ['company:local-llm-server:website-health-scan', 'Website health scan for local-llm-server'],
  ['[portfolio] Evaluate: Ollama v0.40.22 released', 'Evaluate: Ollama v0.40.22 released'],
  ['fix: Code marker in ./log_watcher.py:487 [todo_fixme]', 'Resolve a code note in log_watcher.py:487'],
  ['Fix alert: Task task_b193e24653109583 Execution timed out', 'Look into an agency task that failed'],
  ['Fix alert: Agency tick error: cycle exceeded 300s and was cancelled', 'Look into an agency cycle that took too long'],
  ['Fix alert: Agency tick error: KeyError: x', 'Look into an agency cycle that failed'],
  ['Write the report', 'Write the report'],
])('plain title of %s', (raw, plain) => {
  expect(plainTitle(raw)).toBe(plain);
});
