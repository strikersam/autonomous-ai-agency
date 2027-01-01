/** The running sprint with its notes on the board, and what company specialists really did. */
import React from 'react';
import { render, screen, fireEvent } from '@testing-library/react';

vi.mock('../api', () => ({
  __esModule: true,
  API: { get: vi.fn() },
  fetchSprints: vi.fn(),
  fetchVelocity: vi.fn(() => Promise.resolve({ data: {} })),
  listCompanies: vi.fn(),
  getCompany: vi.fn(),
  listSpecialists: vi.fn(),
  fmtErr: String,
}));

import * as api from '../api';
import TaskBoardScreen from '../v5/screens/TaskBoardScreen';
import CompanyScreen from '../v5/screens/CompanyScreen';

test('a running sprint is shown with its goal and the Scrum Master notes, even without open tasks', async () => {
  api.API.get.mockResolvedValue({ data: { tasks: [] } });
  api.fetchSprints.mockResolvedValue({ data: { data: [{
    sprint_id: 'week-1', name: 'Week of 31 December 2026', goal: 'Finish 10 tasks', status: 'active',
    standup: ['2 of 10 tasks finished or closed, 1 running', 'Stuck: Deploy'], metrics: { health: 'on_track' },
  }] } });
  render(<TaskBoardScreen />);
  fireEvent.click(await screen.findByText('sprint'));
  expect(await screen.findByText('Week of 31 December 2026')).toBeInTheDocument();
  expect(screen.getByText('Finish 10 tasks')).toBeInTheDocument();
  expect(screen.getByText('Stuck: Deploy')).toBeInTheDocument();
});

test('a specialist shows its real last work and finished tasks, never an invented time', async () => {
  api.listCompanies.mockResolvedValue({ data: { companies: [{ id: 'c1', name: 'Acme' }] } });
  api.getCompany.mockResolvedValue({ data: { company: { id: 'c1', name: 'Acme' } } });
  api.listSpecialists.mockResolvedValue({ data: { specialists: [
    { id: 's1', name: 'SEO', status: 'available', last_activity: '2026-12-30T10:00:00Z', success_count: 3 },
    { id: 's2', name: 'QA', status: 'available', last_activity: null, success_count: 0 },
  ] } });
  render(<CompanyScreen />);
  fireEvent.click(await screen.findByText('specialists'));
  expect(await screen.findByText('3 tasks finished')).toBeInTheDocument();
  expect(screen.getByText(/^Last worked .*2026/)).toBeInTheDocument();
  expect(screen.getByText('Has not worked yet')).toBeInTheDocument();
  expect(screen.queryByText(/Chat with agent|1m ago/)).toBeNull();
});
