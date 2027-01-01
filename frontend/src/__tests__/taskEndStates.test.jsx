/** A task's title cannot be emptied, and "Run a task" ends when the next move is a person's. */
import React from 'react';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';

vi.mock('../api', () => {
  const quiet = () => Promise.resolve({ data: {} });
  return new Proxy({ __esModule: true, API: { get: vi.fn(quiet) }, fmtErr: (d) => String(d) }, {
    get: (target, name) => {
      if (name === 'then') return undefined;
      if (!(name in target)) target[name] = vi.fn(quiet);
      return target[name];
    },
    has: () => true,
  });
});

import * as api from '../api';
import { RunTaskModal } from '../v5/screens/AgentsScreen';
import TaskDetailPanel from '../v5/screens/TaskDetailPanel';

beforeEach(() => vi.clearAllMocks());

test('leaving the title empty restores it and saves nothing', async () => {
  api.getTask.mockResolvedValue({ data: { task: { task_id: 't', title: 'Keep me', status: 'todo', priority: 'medium' } } });
  render(<TaskDetailPanel taskId="t" onClose={() => {}} />);
  const box = await screen.findByDisplayValue('Keep me');
  fireEvent.change(box, { target: { value: '  ' } });
  fireEvent.blur(box);
  await waitFor(() => expect(screen.getByDisplayValue('Keep me')).toBeTruthy());
  expect(api.updateTask).not.toHaveBeenCalled();
});

test.each([
  [{ status: 'in_review', review_reason: 'Awaiting human approval' }, /waits for your review. Awaiting human approval/],
  [{ status: 'in_review', review_by: 'agency' }, /checked automatically; you have nothing to do/],
  [{ status: 'needs_clarification', blocked_reason: 'Which repo?' }, /question for you. Which repo\?/],
  [{ status: 'blocked', blocked_reason: 'No model' }, /stuck. No model/],
  [{ status: 'todo', requires_approval: true }, /needs your approval before it runs/],
])('a run that ended in %o says what is next', async (task, text) => {
  api.createTask.mockResolvedValue({ data: { task: { task_id: 't' } } });
  api.getTask.mockResolvedValue({ data: { task } });
  render(<RunTaskModal agent={{ id: 'a', name: 'Dev' }} onClose={() => {}} />);
  fireEvent.change(screen.getByPlaceholderText(/Describe the task/), { target: { value: 'go' } });
  fireEvent.click(screen.getByText('▶ Run task'));
  expect(await screen.findByText(text, {}, { timeout: 3000 })).toBeTruthy();
  expect(screen.queryByText(/timeout/)).toBeNull();
});
