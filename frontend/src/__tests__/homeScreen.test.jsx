/**
 * Home for the person who runs the company (2027-01-01): self-healing was always 0, "System
 * health" knew two systems, "Priority 0 / Queue 0 / 0 jobs" were fixed texts, sign-ins were the
 * "activity", and nothing could be settled from the page.
 */
import React from 'react';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';

vi.mock('../api', () => ({
  API: { get: vi.fn() },
  fmtErr: d => String(d),
  approveTaskExecution: vi.fn(),
  retryTask: vi.fn(),
}));

import * as api from '../api';
import { clearSafeDataCache } from '../v5/hooks/useSafeData';
import { DashboardScreen } from '../v5/screens/DashboardScreen';
import { taskTitle } from '../v5/taskTitle';

const check = (id, status, more = {}) => ({ id, label: id, status, detail: `${id} detail`, ...more });
const now = Date.now() / 1000;
const SUMMARY = {
  days: [{ date: '2026-12-31', finished: 2 }, { date: '2027-01-01', finished: 1 }],
  finished_this_week: 5, finished_week_before: 2,
  results: [{ task_id: 'r1', title: 'agency: Repair the login', finished_at: now - 7200, outcome: 'The login works again.', pr_url: 'https://github.com/a/b/pull/3' }],
  self_repair: { window_days: 30, fixed: 4, fixing: 2, stuck: 1, recent: [{ task_id: 's1', title: 'Timeout in search', state: 'stuck' }] },
};
let answers;

beforeEach(() => {
  vi.clearAllMocks(); clearSafeDataCache(); localStorage.clear();
  answers = {
    '/api/health': { status: 'ok' },
    '/api/doctor/public': { checks: [check('storage', 'pass'), check('disk', 'pass'), check('ollama', 'warn'), check('brain_providers', 'pass')] },
    '/api/home/summary': SUMMARY,
    '/api/tasks/counts': { queued: 1, counts: { in_progress: 3, todo: 9, blocked: 1 }, awaiting_approval: { todo: 1 } },
    '/api/tasks/awaiting-approval': { tasks: [{ task_id: 'g1', title: 'agency: Buy a domain', status: 'todo' }] },
    '/api/tasks/?status=blocked&limit=200': { tasks: [{ task_id: 'b1', title: 'Deploy', status: 'blocked', blocked_reason: 'The key was refused' }] },
    '/api/agile/sprints': { data: [{ sprint_id: 'w', name: 'Week of 1 January', status: 'active', standup: ['1 of 4', 'Stuck: Deploy'],
      metrics: { completion_percentage: 25, days_remaining: 5, health: 'at_risk' } }] },
    '/api/company': { companies: [{ id: 'co-1' }] },
    '/api/company/co-1/market': { points: [{ text: 'Rival cut prices.', title: 'Rival is cheaper', url: 'https://news.example/1' }] },
  };
  api.API.get.mockImplementation(url => (answers[url] instanceof Error ? Promise.reject(answers[url]) : Promise.resolve({ data: answers[url] || {} })));
});

const region = name => screen.findByRole('region', { name });

test('the numbers, results, week and market are real and lead somewhere', async () => {
  const go = vi.fn();
  render(<DashboardScreen onNavigate={go} />);
  expect(await screen.findByText('3 more than the week before')).toBeInTheDocument();
  expect(screen.getByText('9 waiting in line').closest('button')).toHaveTextContent('Being worked on2');
  const done = await region('What got done');
  fireEvent.click(within(done).getByText('Repair the login'));
  expect(go).toHaveBeenCalledWith('tasks', '?task=r1');
  expect(within(done).getByText('See the change')).toHaveAttribute('href', 'https://github.com/a/b/pull/3');
  const week = await region('This week');
  expect(within(week).getByText('25% done · 5 days left')).toBeInTheDocument();
  expect(within(week).getByText('A little behind')).toBeInTheDocument();
  expect(await screen.findByText('Rival cut prices.')).toBeInTheDocument();
});

test('every system check counts, the one with a problem is explained', async () => {
  render(<DashboardScreen />);
  const panel = await region('Systems and self-repair');
  expect(await within(panel).findByText('AI on your own PC needs attention')).toBeInTheDocument();
  expect(within(panel).getByText(/The cloud models do the work/)).toBeInTheDocument();
  expect(within(panel).getByText(/Working: Database, Disk space, AI models/)).toBeInTheDocument();
  expect(screen.getByText('3 of 4')).toBeInTheDocument();
  expect(within(panel).getByText('4 fixed · 2 being fixed · 1 stuck')).toBeInTheDocument();
});

test('a waiting task is approved or declined on the page', async () => {
  api.approveTaskExecution.mockResolvedValue({});
  render(<DashboardScreen />);
  fireEvent.click(await screen.findByText('Approve'));
  expect(await screen.findByText('Approved')).toBeInTheDocument();
  expect(api.approveTaskExecution).toHaveBeenCalledWith('g1', { approve: true, reason: 'Approved on Home' });
});

test('a stuck task says why, and a refused retry is shown', async () => {
  api.retryTask.mockRejectedValue({ response: { data: { detail: 'Too many tries' } } });
  render(<DashboardScreen />);
  expect(await screen.findByText('The key was refused')).toBeInTheDocument();
  fireEvent.click(screen.getByText('Try again'));
  expect(await screen.findByText('Not done: Too many tries')).toBeInTheDocument();
  expect(screen.getByText('Try again')).toBeEnabled();
});

test('one failed request leaves the rest, and no number is made up', async () => {
  answers['/api/home/summary'] = new Error('boom');
  render(<DashboardScreen />);
  const done = await region('What got done');
  expect(await within(done).findByText('boom')).toBeInTheDocument();
  expect(within(done).queryByText(/Nothing was finished/)).toBeNull();
  expect(screen.getAllByText('not loaded yet').length).toBe(2);
  expect(await screen.findByText('Rival cut prices.')).toBeInTheDocument();
});

test('what could not be loaded is not called empty', async () => {
  localStorage.setItem('home_details_open', '1');
  ['/api/agile/sprints', '/api/tasks/?status=in_progress&limit=200', '/api/observability/metrics', '/api/tasks/counts']
    .forEach(url => { answers[url] = new Error('boom'); });
  render(<DashboardScreen />);
  const week = await region('This week');
  expect(await within(week).findByText(/The sprint could not be loaded \(boom\)\. The open tasks could not be loaded/)).toBeInTheDocument();
  expect(within(await region('Cost and usage')).getByRole('alert')).toHaveTextContent('boom');
  expect(within(await region('Tasks by status')).getByRole('alert')).toHaveTextContent('boom');
  expect(screen.queryByText(/No sprint is running|No open tasks|No request was recorded|^TASKS$/i)).toBeNull();
});

test('a task that is stuck again can be tried again', async () => {
  const list = '/api/tasks/?status=blocked&limit=200';
  const stuck = at => ({ tasks: [{ task_id: 'b1', title: 'Deploy', status: 'blocked', updated_at: at }] });
  answers[list] = stuck(1);
  let finish;
  api.retryTask.mockReturnValue(new Promise(r => { finish = r; }));
  render(<DashboardScreen />);
  fireEvent.click(await screen.findByText('Try again'));
  fireEvent.click(screen.getByText('Try again'));
  expect(api.retryTask).toHaveBeenCalledTimes(1);
  answers[list] = stuck(2);
  finish({});
  await waitFor(() => expect(screen.getByText('Try again')).toBeEnabled());
});

test('a remembered company that is gone gives way to the own one', async () => {
  localStorage.setItem('v5_company_id', 'gone');
  render(<DashboardScreen />);
  expect(await screen.findByText('Rival cut prices.')).toBeInTheDocument();
  expect(api.API.get.mock.calls.some(([url]) => url.includes('gone'))).toBe(false);
});

test('an older server that answers with its web page shows no made-up numbers', async () => {
  answers['/api/home/summary'] = '<!doctype html>';
  render(<DashboardScreen />);
  expect(await screen.findByText('The server does not offer this yet.')).toBeInTheDocument();
  expect(screen.queryByText(/same as the week before|Nothing was finished/)).toBeNull();
});

test('the technical cards ask for nothing until they are opened', async () => {
  render(<DashboardScreen />);
  await screen.findByText('Rival cut prices.');
  expect(api.API.get.mock.calls.some(([url]) => url === '/api/providers')).toBe(false);
  const details = screen.getByText('System details').closest('details');
  details.open = true;
  fireEvent(details, new Event('toggle'));
  await waitFor(() => expect(api.API.get.mock.calls.some(([url]) => url === '/api/providers')).toBe(true));
  expect(screen.queryByText(/Priority 0|Queue 0|0 jobs/)).toBeNull();
});

test('task titles lose the prefixes the agency files them under', () => {
  expect(taskTitle('company:local-llm-server:website-health-scan')).toBe('Website health scan (local-llm-server)');
  expect(taskTitle('[portfolio] Evaluate: X')).toBe('Evaluate: X');
  expect(taskTitle('agency: fix it')).toBe('Fix it');
  expect(taskTitle('')).toBe('Untitled task');
});

test('the cost cards show the stored calls of the last day', async () => {
  localStorage.setItem('home_details_open', '1');
  answers['/api/observability/metrics'] = { summary_24h: {
    total_requests: 7, total_spend_usd: 0.0042, total_savings_usd: 1.5, by_tag: { 'agent-task': { calls: 7, estimated_cost_usd: 0.0042 } } } };
  answers['/api/metrics/cost-attribution'] = { by_tag: {}, totals: {} };
  render(<DashboardScreen onNavigate={vi.fn()} />);
  expect((await screen.findByText('Est. spend (24h)')).parentElement).toHaveTextContent('$0.0042');
  expect(screen.getByRole('region', { name: 'Spend by task type' })).not.toHaveTextContent('No model calls recorded');
});

test('a parked task the reviewer decides about is not for a person', async () => {
  answers['/api/tasks/awaiting-approval'] = { tasks: [
    { task_id: 'g1', title: 'agency: Buy a domain', status: 'todo', approval_by: 'person' },
    { task_id: 'g2', title: 'agency: Tidy the docs', status: 'todo', approval_by: 'agency' }] };
  answers['/api/tasks/counts'] = { queued: 1, counts: { in_progress: 3, todo: 9, blocked: 1 }, awaiting_approval: { todo: 2 } };
  render(<DashboardScreen onNavigate={vi.fn()} />);
  const needs = await region('Needs you');
  expect(await within(needs).findByText('Buy a domain')).toBeInTheDocument();
  expect(within(needs).queryByText('Tidy the docs')).not.toBeInTheDocument();
  expect(screen.getByText(/2 things need your decision/)).toBeInTheDocument();
});
