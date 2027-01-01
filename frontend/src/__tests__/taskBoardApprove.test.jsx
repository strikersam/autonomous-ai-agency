/**
 * TaskBoardScreen — the board-level "Approve & release" button.
 *
 * Regression for the bug where clicking "→ Approve & release" on an in_review
 * card POSTed `{ approved: true, reason }` to /api/tasks/{id}/approve. That
 * endpoint validates against ApprovalRequest, which requires `checkpoint_id`
 * and `approve`, so every click 422'd with
 * "checkpoint_id: Field required; approve: Field required".
 *
 * The fix routes the click by what the task actually carries:
 *   - a task with pending approval checkpoints → approve each one with the
 *     canonical { checkpoint_id, approve, reason } body;
 *   - a reviewed task with no checkpoints → PATCH it straight to `done`.
 */
import React from 'react';
import { render, screen, waitFor, fireEvent } from '@testing-library/react';

vi.mock('../api', () => {
  const API = { get: vi.fn() };
  return {
    __esModule: true,
    API,
    approveTaskCheckpoint: vi.fn(),
    updateTask: vi.fn(),
    retryFailedTasks: vi.fn(),
    fetchSprints: vi.fn(),
    fmtErr: (d) => (typeof d === 'string' ? d : JSON.stringify(d)),
  };
});

import * as api from '../api';
import TaskBoardScreen from '../v5/screens/TaskBoardScreen';

function mockBoard(tasks, gated = []) {
  api.API.get.mockImplementation((url) => {
    if (url.split('?')[0] === '/api/tasks/') return Promise.resolve({ data: { tasks } });
    // awaiting-approval (pre-execution gate) list.
    return Promise.resolve({ data: { tasks: gated } });
  });
}

beforeEach(() => vi.clearAllMocks());

test('approving a reviewed task with a pending checkpoint sends the canonical body', async () => {
  api.approveTaskCheckpoint.mockResolvedValue({ data: {} });
  mockBoard([{
    task_id: 'task_abc',
    title: 'Ship the thing',
    status: 'in_review',
    priority: 'medium',
    approval_checkpoints: [
      { checkpoint_id: 'chk_1', required: true, approved: null },
    ],
  }]);

  render(<TaskBoardScreen />);
  const btn = await screen.findByText(/Approve & release/i);
  fireEvent.click(btn);

  await waitFor(() =>
    expect(api.approveTaskCheckpoint).toHaveBeenCalledWith('task_abc', {
      checkpoint_id: 'chk_1',
      approve: true,
      reason: 'Approved via board',
    })
  );
  // The old malformed { approved: true } body must never be sent again.
  expect(api.approveTaskCheckpoint).not.toHaveBeenCalledWith(
    'task_abc', expect.objectContaining({ approved: true })
  );
  expect(api.updateTask).not.toHaveBeenCalled();
});

test('a gated task renders once — in the gate lane, not also in its lifecycle column', async () => {
  // Regression: awaiting-approval tasks are runnable (status todo/in_progress),
  // so before the fix they showed in BOTH the "To be approved" GateColumn and
  // the "To Do" lifecycle column — the duplicate-task complaint on the board.
  const gatedTask = {
    task_id: 'task_gated',
    title: 'Gated portfolio fix',
    status: 'todo',
    priority: 'high',
    requires_approval: true,
    approval_checkpoints: [],
  };
  mockBoard([gatedTask], [gatedTask]);

  render(<TaskBoardScreen />);
  await waitFor(() =>
    expect(screen.getAllByText('Gated portfolio fix')).toHaveLength(1)
  );
});

test('approving a reviewed task with no checkpoints releases it to done', async () => {
  api.updateTask.mockResolvedValue({ data: {} });
  mockBoard([{
    task_id: 'task_xyz',
    title: 'No-checkpoint review',
    status: 'in_review',
    priority: 'high',
    approval_checkpoints: [],
  }]);

  render(<TaskBoardScreen />);
  const btn = await screen.findByText(/Approve & release/i);
  fireEvent.click(btn);

  await waitFor(() =>
    expect(api.updateTask).toHaveBeenCalledWith('task_xyz', { status: 'done' })
  );
  expect(api.approveTaskCheckpoint).not.toHaveBeenCalled();
});

test('the board offers a bulk retry for failed tasks and calls the endpoint once', async () => {
  api.retryFailedTasks.mockResolvedValue({ data: { retried: 2, scanned: 2 } });
  mockBoard([
    { task_id: 'f1', title: 'one', status: 'failed', priority: 'medium' },
    { task_id: 'f2', title: 'two', status: 'failed', priority: 'medium' },
  ]);

  render(<TaskBoardScreen />);
  fireEvent.click(await screen.findByText(/Retry all failed \(2\)/));

  await waitFor(() => expect(api.retryFailedTasks).toHaveBeenCalledTimes(1));
});

test('no bulk retry button when nothing has failed', async () => {
  mockBoard([{ task_id: 'd1', title: 'ok', status: 'done', priority: 'medium' }]);
  render(<TaskBoardScreen />);
  await screen.findByText('ok');
  expect(screen.queryByText(/Retry all failed/)).toBeNull();
});

test('the failed count comes from the uncapped /counts, not just the loaded page', async () => {
  api.API.get.mockImplementation((url) => {
    if (url.split('?')[0] === '/api/tasks/') return Promise.resolve({ data: { tasks: [
      { task_id: 'd1', title: 'ok', status: 'done', priority: 'medium' },
    ] } });
    if (url.startsWith('/api/tasks/counts')) return Promise.resolve({ data: { counts: { failed: 7 }, awaiting_approval: {} } });
    return Promise.resolve({ data: { tasks: [] } });
  });
  render(<TaskBoardScreen />);
  expect(await screen.findByText(/Retry all failed \(7\)/)).toBeTruthy();
});

test('an incomplete bulk retry is reported, not silent', async () => {
  api.retryFailedTasks.mockResolvedValue({ data: { retried: 1, scanned: 2 } });
  mockBoard([
    { task_id: 'f1', title: 'one', status: 'failed', priority: 'medium' },
    { task_id: 'f2', title: 'two', status: 'failed', priority: 'medium' },
  ]);
  render(<TaskBoardScreen />);
  fireEvent.click(await screen.findByText(/Retry all failed \(2\)/));
  expect(await screen.findByText(/Retried 1 of 2 failed tasks/)).toBeTruthy();
});

test('a card the reviewer decides about asks nothing of a person', async () => {
  const gate = { status: 'todo', priority: 'medium', owner_id: 'system', requires_approval: true };
  mockBoard([], [
    { ...gate, task_id: 'task_a', title: 'Rotate the keys', approval_by: 'agency' },
    { ...gate, task_id: 'task_b', title: 'Buy more credits', approval_by: 'person' },
  ]);
  render(<TaskBoardScreen />);
  await screen.findByText('Rotate the keys');
  expect(screen.getAllByText('✓ Approve')).toHaveLength(1);
  expect(screen.getByText(/reviewer decides about this/)).toBeInTheDocument();
  fireEvent.click(screen.getByText('Decide yourself'));
  expect(screen.getAllByText('✓ Approve')).toHaveLength(2);
});
