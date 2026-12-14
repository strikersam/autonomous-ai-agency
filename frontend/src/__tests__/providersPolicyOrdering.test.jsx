/**
 * The Providers screen owns the provider policy; the paid switch and the inference
 * privacy card both read it. A policy read that started before a paid-access write
 * finished must not restore the old value (a later surface save would write it back).
 */
import React from 'react';
import { render, screen, waitFor, act } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';

vi.mock('../v5/hooks/useSafeData', () => ({
  useSafeData: () => [{ providers: [] }, { providers: 'ready' }, vi.fn()],
}));
vi.mock('../v5/components/BrainCard', () => ({ default: () => <div>brain card</div> }));
vi.mock('../v5/components/LocalBrainToggleCard', () => ({ default: () => <div>local brain</div> }));
vi.mock('../v5/components/ProviderHealthToggleCard', () => ({ default: () => <div>provider health</div> }));
vi.mock('../v5/components/McpCard', () => ({ default: () => <div>mcp card</div> }));
vi.mock('../v5/components/ProviderConsole', () => ({
  default: ({ policy, onTogglePaid }) => (
    <div>
      <span>paid:{String(policy?.allow_paid)}</span>
      <button onClick={() => onTogglePaid(true)}>allow paid</button>
    </div>
  ),
}));
vi.mock('../api', () => ({
  fmtErr: (d) => (typeof d === 'string' ? d : ''),
  getProviderPolicy: vi.fn(),
  updateProviderPolicy: vi.fn(),
  getLocalInferenceStatus: vi.fn(() => Promise.resolve({ data: { endpoints: [], recommendations: [] } })),
  setPlatformControls: vi.fn(),
  listModels: vi.fn(() => Promise.resolve({ data: {} })),
  listMcpServers: vi.fn(() => Promise.resolve({ data: {} })),
  createProvider: vi.fn(), updateProvider: vi.fn(), deleteProvider: vi.fn(),
  testProvider: vi.fn(), syncProviderToRender: vi.fn(),
}));

import ProvidersScreen from '../v5/screens/ProvidersScreen';
import * as api from '../api';

const before = { allow_paid: false, privacy_mode: 'explicit_paid', billing: [], surfaces: {} };
const after = { ...before, allow_paid: true };

test('a policy read overtaken by a paid-access write does not restore the old value', async () => {
  let releaseStale;
  api.getProviderPolicy
    .mockResolvedValueOnce({ data: before })                                   // screen load
    .mockReturnValueOnce(new Promise((r) => { releaseStale = () => r({ data: before }); })) // card, slow
    .mockResolvedValue({ data: after });                                       // after the write
  api.updateProviderPolicy.mockResolvedValue({ data: { allow_paid: true, surfaces: {} } });

  window.location.hash = '';
  render(<MemoryRouter><ProvidersScreen /></MemoryRouter>);
  expect(await screen.findByText('paid:false')).toBeInTheDocument();
  await userEvent.click(screen.getByRole('tab', { name: 'Brain & Routing' }));  // card starts its read
  await waitFor(() => expect(api.getProviderPolicy).toHaveBeenCalledTimes(2));
  await userEvent.click(screen.getByRole('tab', { name: 'Providers' }));
  await userEvent.click(screen.getByText('allow paid'));
  expect(await screen.findByText('paid:true')).toBeInTheDocument();
  await act(async () => { releaseStale(); });                                  // the old read lands last
  expect(screen.getByText('paid:true')).toBeInTheDocument();
});

test('the first read on load, overtaken by a paid-access write, does not restore the old value', async () => {
  let releaseInitial;
  api.getProviderPolicy.mockReset();
  api.getProviderPolicy
    .mockReturnValueOnce(new Promise((r) => { releaseInitial = () => r({ data: before }); })) // load, slow
    .mockResolvedValueOnce({ data: before })                                    // the card's read
    .mockResolvedValue({ data: after });                                        // after the write
  api.updateProviderPolicy.mockResolvedValue({ data: { allow_paid: true, surfaces: {} } });

  window.location.hash = '';
  render(<MemoryRouter><ProvidersScreen /></MemoryRouter>);
  await userEvent.click(screen.getByRole('tab', { name: 'Brain & Routing' }));  // the card's read lands first
  await userEvent.click(screen.getByRole('tab', { name: 'Providers' }));
  expect(await screen.findByText('paid:false')).toBeInTheDocument();
  await userEvent.click(screen.getByText('allow paid'));
  expect(await screen.findByText('paid:true')).toBeInTheDocument();
  await act(async () => { releaseInitial(); });                                 // the load's read lands last
  expect(screen.getByText('paid:true')).toBeInTheDocument();
});

test('a saved change whose re-read fails shows the effective state as unknown, with a retry', async () => {
  api.getProviderPolicy.mockReset();
  api.getProviderPolicy
    .mockResolvedValueOnce({ data: { ...before, allow_paid_effective: false } })
    .mockRejectedValue(new Error('offline'));
  api.updateProviderPolicy.mockResolvedValue({ data: { allow_paid: true, surfaces: {} } });

  window.location.hash = '';
  render(<MemoryRouter><ProvidersScreen /></MemoryRouter>);
  expect(await screen.findByText('paid:false')).toBeInTheDocument();
  await userEvent.click(screen.getByText('allow paid'));
  expect(await screen.findByText('paid:true')).toBeInTheDocument();
  await userEvent.click(screen.getByRole('tab', { name: 'Brain & Routing' }));
  expect(await screen.findByText('unknown')).toBeInTheDocument();
  expect(screen.queryByText('blocked')).not.toBeInTheDocument();
  expect(screen.getByText('Retry')).toBeInTheDocument();
  expect(screen.getByText(/could not be re-read/)).toBeInTheDocument();
});
