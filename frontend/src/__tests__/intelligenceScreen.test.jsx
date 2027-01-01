/** Your market: sourced briefing, lists the agency fills, and a person's edits that stay. */
import React from 'react';
import { render, screen, waitFor, fireEvent } from '@testing-library/react';
import IntelligenceScreen from '../v5/screens/IntelligenceScreen';

vi.mock('../api', () => ({
  fmtErr: d => (typeof d === 'string' ? d : ''),
  getCompany: vi.fn(), listCompanies: vi.fn(), updateCompany: vi.fn(), createTask: vi.fn(),
  getMarket: vi.fn(), refreshMarket: vi.fn(),
}));
vi.mock('../v5/screens/CompanyScreen', () => ({ COMPANY_ID_KEY: 'company_id_test' }));

import * as api from '../api';

const RIVAL = { id: 'c-auto-rival.com', name: 'Rival', url: 'https://rival.com', auto: true, tracked: ['features'] };
const WORD = { id: 'k-auto-0', keyword: 'agent platforms', auto: true, tracked: true };
const VIEW = { points: [{ text: 'Rival cut its prices.', action: 'Compare prices', title: 'Rival gets cheaper', url: 'https://news.example/1' }],
  news: [{ title: 'Rival gets cheaper', url: 'https://news.example/1', about: 'Rival' }], updated_at: 1767000000, problem: '', running: false };

beforeEach(() => {
  vi.resetAllMocks();
  localStorage.clear();
  localStorage.setItem('company_id_test', 'co-1');
  api.getCompany.mockResolvedValue({ data: { company: { id: 'co-1', name: 'Acme', intelligence_competitors: [RIVAL], intelligence_keywords: [WORD] } } });
  api.getMarket.mockResolvedValue({ data: VIEW });
  api.updateCompany.mockResolvedValue({});
});

test('a point links its source and becomes a task of the company', async () => {
  api.createTask.mockResolvedValue({});
  render(<IntelligenceScreen />);
  expect((await screen.findAllByRole('link', { name: 'Rival gets cheaper' }))[0]).toHaveAttribute('href', 'https://news.example/1');
  fireEvent.click(screen.getByText('Create task'));
  expect(await screen.findByText('Task created')).toBeInTheDocument();
  expect(api.createTask.mock.calls[0][0]).toMatchObject({ title: 'Compare prices', tags: ['company:co-1'] });
});

test('update now shows that it works, and a refusal is shown', async () => {
  api.refreshMarket.mockRejectedValueOnce({ response: { data: { detail: 'Try again in five minutes' } } });
  api.refreshMarket.mockResolvedValueOnce({ data: { ...VIEW, running: true } });
  render(<IntelligenceScreen />);
  fireEvent.click(await screen.findByText('Update now'));
  expect(await screen.findByText('Try again in five minutes')).toBeInTheDocument();
  fireEvent.click(screen.getByText('Update now'));
  expect(await screen.findByText('Working…')).toBeDisabled();
});

test('without a stored choice the first company is used, and none is explained', async () => {
  localStorage.clear();
  api.listCompanies.mockResolvedValueOnce({ data: { companies: [{ id: 'co-9' }] } });
  const { unmount } = render(<IntelligenceScreen />);
  await waitFor(() => expect(api.getMarket).toHaveBeenCalledWith('co-9'));
  unmount();
  api.listCompanies.mockResolvedValueOnce({ data: { companies: [] } });
  render(<IntelligenceScreen />);
  expect(await screen.findByText(/Add your company first/)).toBeInTheDocument();
});

test('adding a competitor saves only that list', async () => {
  render(<IntelligenceScreen />);
  await screen.findByText('Update now');
  fireEvent.click(screen.getByText('Competitors'));
  expect(screen.getByText('Suggested by the agency')).toBeInTheDocument();
  fireEvent.change(screen.getByLabelText('Company name'), { target: { value: 'Other' } });
  fireEvent.change(screen.getByLabelText('Website'), { target: { value: 'other.com' } });
  fireEvent.click(screen.getByText('Add competitor'));
  await waitFor(() => expect(api.updateCompany).toHaveBeenCalled());
  const [id, body] = api.updateCompany.mock.calls[0];
  expect(id).toBe('co-1');
  expect(Object.keys(body)).toEqual(['intelligence_competitors']);
  expect(body.intelligence_competitors[1]).toMatchObject({ name: 'Other', url: 'other.com', auto: false });
  expect(await screen.findByRole('link', { name: 'other.com' })).toHaveAttribute('href', 'https://other.com/');
});

test('changing a suggested keyword makes it the person\'s own', async () => {
  render(<IntelligenceScreen />);
  await screen.findByText('Update now');
  fireEvent.click(screen.getByText('Trend keywords'));
  fireEvent.click(screen.getByText('Following'));
  await waitFor(() => expect(api.updateCompany).toHaveBeenCalledWith('co-1', {
    intelligence_keywords: [{ ...WORD, auto: false, tracked: false }] }));
  expect(await screen.findByText('Set by you')).toBeInTheDocument();
});

test('a change on an old page keeps what the agency added since', async () => {
  render(<IntelligenceScreen />);
  await screen.findByText('Update now');
  fireEvent.click(screen.getByText('Trend keywords'));
  const added = { ...WORD, id: 'k-auto-1', keyword: 'new topic' };
  api.getCompany.mockResolvedValue({ data: { company: { id: 'co-1', name: 'Acme', intelligence_keywords: [WORD, added] } } });
  fireEvent.click(screen.getByLabelText('Remove agent platforms'));
  await waitFor(() => expect(api.updateCompany).toHaveBeenCalledWith('co-1', { intelligence_keywords: [added] }));
  expect(await screen.findByText('new topic')).toBeInTheDocument();
});

test('a failed save is shown and undone', async () => {
  api.updateCompany.mockRejectedValue(new Error('boom'));
  render(<IntelligenceScreen />);
  await screen.findByText('Update now');
  fireEvent.click(screen.getByText('Trend keywords'));
  fireEvent.click(screen.getByLabelText('Remove agent platforms'));
  expect(await screen.findByText('Not saved: boom')).toBeInTheDocument();
  expect(screen.getByText('agent platforms')).toBeInTheDocument();
});
