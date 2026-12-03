/**
 * ScheduledTasksScreen — the admin view of scheduled loops and in-flight runs.
 *
 * Pinned: both lists render from the API, and Stop never fires on the first
 * click — only the explicit "Confirm stop" sends the request.
 */
import React from 'react';
import { render, screen, waitFor, fireEvent } from '@testing-library/react';
import ScheduledTasksScreen from '../v5/screens/ScheduledTasksScreen';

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
  expect(await screen.findByRole('status')).toHaveTextContent('Stop requested for run_abc');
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
  expect(await screen.findByText('Nothing in flight.')).toBeInTheDocument();
  expect(screen.getByText(/loop registry could not be loaded/)).toBeInTheDocument();
  expect(screen.getByText(/run ledger is off/)).toBeInTheDocument();
});
