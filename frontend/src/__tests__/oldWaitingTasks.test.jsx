/**
 * An old task that waits for a person must be visible (production, 2026-12-24).
 *
 * The board and Home read only the 200 newest tasks. A task from October in "Review" was
 * counted ("Review 1, showing the newest 0 of 1") but had no card to approve, and Home
 * said nothing needed the operator.
 */
import React from 'react';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';

vi.mock('../api', () => ({
  __esModule: true,
  API: { get: vi.fn() },
  approveTaskCheckpoint: vi.fn(),
  approveTaskExecution: vi.fn(),
  retryBlockedTasks: vi.fn(),
  updateTask: vi.fn(),
  getTask: vi.fn(() => new Promise(() => {})),
  fetchSprints: vi.fn(() => Promise.resolve({ data: { data: [] } })),
  fetchVelocity: vi.fn(() => Promise.resolve({ data: {} })),
  fmtErr: (d) => String(d),
}));

import * as api from '../api';
import { clearSafeDataCache } from '../v5/hooks/useSafeData';
import { DashboardScreen } from '../v5/screens/DashboardScreen';
import TaskBoardScreen from '../v5/screens/TaskBoardScreen';
import TaskDetailPanel from '../v5/screens/TaskDetailPanel';
import { mergeTaskPages } from '../v5/taskPages';

const task = (id, status, created_at, more = {}) => (
  { task_id: id, title: `Task ${id}`, status, priority: 'medium', created_at, updated_at: created_at, ...more });

/** A backend with more tasks than one page: the newest page holds only closed ones. */
function serve(all, newest, { gated = [], fail = [], counts: extra = {}, automatic } = {}) {
  const counts = {};
  all.forEach((t) => { counts[t.status] = (counts[t.status] || 0) + 1; });
  Object.assign(counts, extra);
  api.API.get.mockImplementation((url) => {
    if (fail.some((part) => url.includes(part))) return Promise.reject(new Error('boom'));
    const { pathname, searchParams } = new URL(url, 'http://x');
    if (pathname === '/api/tasks/counts') return Promise.resolve({ data: { counts, awaiting_approval: {}, agency_reviews: automatic } });
    if (pathname === '/api/tasks/awaiting-approval') return Promise.resolve({ data: { tasks: gated } });
    if (pathname === '/api/health') return Promise.resolve({ data: { status: 'ok' } });
    if (pathname !== '/api/tasks/') return Promise.resolve({ data: {} });
    const status = searchParams.get('status');
    return Promise.resolve({ data: { tasks: status ? all.filter((t) => t.status === status) : newest } });
  });
}

const closed = [task('closed', 'wont_do', 900)];

beforeEach(() => { vi.clearAllMocks(); clearSafeDataCache(); });

test('the board shows an old task in review and approves it', async () => {
  api.updateTask.mockResolvedValue({ data: {} });
  serve([...closed, task('old', 'in_review', 1)], closed);
  render(<TaskBoardScreen />);
  fireEvent.click(await screen.findByText(/Approve & release/));
  await waitFor(() => expect(api.updateTask).toHaveBeenCalledWith('old', { status: 'done' }));
});

test('work the agency checks itself asks nothing of a person', async () => {
  serve([task('mine', 'in_review', 2, { review_by: 'person' }), task('auto', 'in_review', 1, { review_by: 'agency' })], closed);
  render(<TaskBoardScreen />);
  expect(await screen.findByText(/Being checked automatically/)).toBeTruthy();
  expect(screen.getAllByText(/Approve & release/)).toHaveLength(1);
  cleanup();
  render(<DashboardScreen />);
  expect(await screen.findByText('Task mine')).toBeTruthy();
  expect(screen.queryByText('Task auto')).toBeNull();
  expect(screen.getByRole('status')).toHaveTextContent(/1 thing|One thing/);
});

test('Home asks for nothing when the agency checks more tasks than one page holds', async () => {
  const auto = Array.from({ length: 200 }, (_, i) => task(`a${i}`, 'in_review', i, { review_by: 'agency' }));
  serve(auto, closed, { counts: { in_review: 300 }, automatic: 300 });
  render(<DashboardScreen />);
  expect(await screen.findByText(/Nothing needs you right now/)).toBeTruthy();
});

test.each(['needs_clarification', 'blocked', 'todo', 'in_progress', 'done', 'failed'])('the board shows an old %s task', async (status) => {
  serve([...closed, task('old', status, 1)], closed);
  render(<TaskBoardScreen />);
  expect(await screen.findByText('Task old')).toBeTruthy();
  await waitFor(() => expect(screen.queryByText(/Showing the newest 0 of/)).toBeNull());
});

test('Home names an old task that waits for the operator', async () => {
  serve([...closed, task('old', 'in_review', 1)], closed);
  render(<DashboardScreen />);
  expect(await screen.findByText('Task old')).toBeTruthy();
  expect(screen.queryByText(/You are all caught up/)).toBeNull();
});

test('Home counts everything that waits, also past the five it lists', async () => {
  const waiting = [1, 2, 3, 4, 5, 6, 7].map((n) => task(`w${n}`, 'in_review', n));
  serve([...closed, ...waiting], closed);
  render(<DashboardScreen />);
  expect(await screen.findByText('2 more on the board')).toBeTruthy();
  expect(screen.getAllByText('Ready for review')).toHaveLength(5);
});

test('a task that moved between two reads appears once, in its latest status', () => {
  const before = task('t', 'in_progress', 5, { updated_at: 10 });
  const after = task('t', 'in_review', 5, { updated_at: 20 });
  for (const pages of [[before, after], [after, before]]) {
    const merged = mergeTaskPages(...pages.map((t) => ({ tasks: [t] })), null, {});
    expect(merged.map((t) => t.status)).toEqual(['in_review']);
  }
});

test('Home counts past the page limit, from the totals', async () => {
  serve([...closed, task('w', 'in_review', 1)], closed, { counts: { in_review: 300 } });
  render(<DashboardScreen />);
  expect(await screen.findByText(/300 things need your decision/)).toBeTruthy();
  expect(screen.getByText('299 more on the board')).toBeTruthy();
});

test.each(['status=in_review', 'awaiting-approval'])('Home does not say "all caught up" when %s cannot be read', async (part) => {
  serve(closed, closed, { fail: [part] });
  render(<DashboardScreen />);
  expect(await screen.findByText(/Could not load what needs you/)).toBeTruthy();
  expect(screen.queryByText(/all caught up|Nothing needs you/)).toBeNull();
});

test.each(['status=in_review', 'awaiting-approval'])('the board says so when %s cannot be read', async (part) => {
  serve(closed, closed, { fail: [part] });
  render(<TaskBoardScreen />);
  expect(await screen.findByText(/Could not load tasks/)).toBeTruthy();
});

test('"Retry all blocked" counts every blocked task and reports a partial retry', async () => {
  api.retryBlockedTasks.mockResolvedValue({ data: { retried: 5, scanned: 8 } });
  serve([...closed, task('b', 'blocked', 1)], closed, { counts: { blocked: 8 } });
  render(<TaskBoardScreen />);
  fireEvent.click(await screen.findByText(/Retry all blocked \(8\)/));
  expect(await screen.findByText(/Retried 5 of 8 blocked tasks/)).toBeTruthy();
});

test.each([
  ['✓ Approve', { approve: true, reason: 'Approved via dashboard', guidance: 'only staging' }],
  ['✕', { approve: false, reason: 'only staging' }],
])('the note on an approval card goes with %s', async (button, body) => {
  api.approveTaskExecution.mockResolvedValue({ data: {} });
  serve(closed, closed, { gated: [task('g', 'todo', 1)] });
  render(<TaskBoardScreen />);
  fireEvent.change(await screen.findByPlaceholderText(/guidance/), { target: { value: ' only staging ' } });
  fireEvent.click(screen.getByText(button));
  await waitFor(() => expect(api.approveTaskExecution).toHaveBeenCalledWith('g', body));
});

test('an approval the server refuses as unknown is not silent', async () => {
  api.updateTask.mockRejectedValue({ response: { status: 404 } });
  serve([...closed, task('old', 'in_review', 1)], closed);
  render(<TaskBoardScreen />);
  fireEvent.click(await screen.findByText(/Approve & release/));
  expect(await screen.findByText(/Not approved/)).toBeTruthy();
});

describe('tasks in line for an agent are not shown as running', () => {
  const lane = (label) => screen.getByText(label, { selector: 'span' }).closest('div[style*="min-width"]');
  const reworked = task('reworked', 'in_progress', 2, { pending_agent_run: true });
  const running = task('running', 'in_progress', 1, { pending_agent_run: false });

  test.each([['with', 29, '29', '3'], ['without', undefined, '1', '31']])('%s the total from the server', async (_, queued, waiting, active) => {
    serve([reworked, running], closed, { counts: { in_progress: 32 } });
    const real = api.API.get.getMockImplementation();
    api.API.get.mockImplementation((url) => real(url).then((r) => (
      url === '/api/tasks/counts' ? { data: { ...r.data, queued } } : r)));
    render(<TaskBoardScreen />);
    await screen.findByText('Task reworked');
    await waitFor(() => expect(within(lane('Waiting')).getByText(waiting)).toBeTruthy());
    expect(within(lane('Waiting')).getByText('Task reworked')).toBeTruthy();
    expect(within(lane('Waiting')).queryByText('Task running')).toBeNull();
    expect(within(lane('Running')).getByText('Task running')).toBeTruthy();
    expect(within(lane('Running')).getByText(active)).toBeTruthy();
  });

  test('a running task that runs again after stays under Running; a gated one waits', async () => {
    serve([{ ...running, pending_agent_run: true, rerun_requested: true },
      task('parked', 'in_progress', 3, { requires_approval: true })], closed);
    render(<TaskBoardScreen />);
    await screen.findByText('Task running');
    expect(within(lane('Running')).getByText('Task running')).toBeTruthy();
    expect(within(lane('Waiting')).getByText('Task parked')).toBeTruthy();
  });

  test('the task details say it too', async () => {
    api.getTask.mockResolvedValueOnce({ data: { task: reworked } });
    render(<TaskDetailPanel taskId="reworked" onClose={() => {}} />);
    expect(await screen.findByText('waiting for an agent')).toBeTruthy();
  });

  test.each([['with', 29, 29, 3], ['without', undefined, 1, 31]])('the chart on Home says it %s the total from the server', async (_, queued, waiting, active) => {
    serve([reworked, running], closed, { counts: { in_progress: 32 } });
    const real = api.API.get.getMockImplementation();
    api.API.get.mockImplementation((url) => real(url).then((r) => (
      url === '/api/tasks/counts' ? { data: { ...r.data, queued } } : r)));
    localStorage.setItem('home_details_open', '1');
    render(<DashboardScreen />);
    const count = (label) => Number(screen.getByText(label).parentElement.textContent.match(/\d+/)[0]);
    await waitFor(() => expect(count(/Waiting for an agent/)).toBe(waiting));
    expect(count(/^Running/)).toBe(active);
  });

  test('a filter keeps them apart too', async () => {
    serve([{ ...reworked, priority: 'urgent' }, running], closed);
    render(<TaskBoardScreen />);
    await screen.findByText('Task reworked');
    fireEvent.click(screen.getByText('urgent', { selector: 'button' }));
    expect(within(lane('Waiting')).getByText('Task reworked')).toBeTruthy();
    expect(within(lane('Running')).getByText('Empty')).toBeTruthy();
  });
});

test('the board never asks for the big page of mixed tasks', async () => {
  serve(closed, closed);
  render(<TaskBoardScreen />);
  await screen.findByText('Task closed');
  const lists = api.API.get.mock.calls.map(([url]) => url).filter((url) => url.startsWith('/api/tasks/?'));
  expect(lists.length).toBeGreaterThan(0);
  expect(lists.filter((url) => !url.includes('status='))).toEqual([]);
});

test.each(['Urgent', 'Sprint'])('%s says how many closed tasks it covers', async (view) => {
  serve(closed, closed, { counts: { wont_do: 568, done: 25 } });
  render(<TaskBoardScreen />);
  await screen.findByText('Task closed');
  expect(screen.queryByText(/closed tasks/)).toBeNull(); // the plain board says it per column
  fireEvent.click(screen.getByText(new RegExp(`^${view}$`, 'i')));
  expect(await screen.findByText('Covers the newest 1 of 593 closed tasks.')).toBeTruthy();
});

test('a list that keeps failing does not leave "Loading tasks…" next to the error', async () => {
  serve(closed, closed, { fail: ['status=failed'] });
  api.API.get.mockImplementation(((real) => (url) => (
    url.includes('status=done') ? new Promise(() => {}) : real(url)))(api.API.get.getMockImplementation()));
  render(<TaskBoardScreen />);
  expect(await screen.findByText(/Could not load tasks/)).toBeTruthy();
  expect(screen.queryByText('Loading tasks…')).toBeNull();
});

test('a link with a task id opens that task', async () => {
  serve(closed, closed);
  window.history.pushState({}, '', '/v6/work?task=task_linked');
  try {
    render(<TaskBoardScreen />);
    await waitFor(() => expect(api.getTask).toHaveBeenCalledWith('task_linked'));
    fireEvent.keyDown(document, { key: 'Escape' });
    expect(window.location.search).toBe(''); // closed stays closed
  } finally {
    window.history.pushState({}, '', '/');
  }
});
