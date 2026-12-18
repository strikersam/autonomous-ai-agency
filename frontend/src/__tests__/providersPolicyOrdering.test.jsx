/**
 * The Providers screen owns the provider policy; the paid switch and the inference
 * privacy card both read it. A policy read that started before a paid-access write
 * finished must not restore the old value (a later surface save would write it back).
 */
import React from 'react';
import { render, screen, waitFor, act, fireEvent } from '@testing-library/react';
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
  expect((await screen.findAllByText('unknown')).length).toBeGreaterThan(0);
  expect(screen.queryByText('blocked')).not.toBeInTheDocument();
  expect(screen.getAllByText('Retry').length).toBeGreaterThan(0);
  expect(screen.getAllByText(/could not be re-read/).length).toBeGreaterThan(0);
});


// A fake server: reads answer its current state unless a test holds the next read back.
function fakeServer(initial) {
  const state = { ...initial };
  const held = [];
  api.getProviderPolicy.mockReset();
  api.getProviderPolicy.mockImplementation(() => {
    const snapshot = { data: { ...state } };
    if (held.length) return held.shift()(snapshot);
    return Promise.resolve(snapshot);
  });
  api.setPlatformControls.mockReset();
  api.setPlatformControls.mockImplementation(async (body) => { state.privacy_mode = body.PROVIDER_PRIVACY_MODE; return { data: {} }; });
  api.updateProviderPolicy.mockReset();
  api.updateProviderPolicy.mockImplementation(async (body) => { Object.assign(state, body); return { data: { allow_paid: state.allow_paid, surfaces: state.surfaces } }; });
  // Hold the next read: it answers the state as it was when it was sent, once released.
  const holdNext = () => new Promise((ready) => {
    held.push((snapshot) => new Promise((resolve) => ready(() => resolve(snapshot))));
  });
  return { state, holdNext };
}

const localOnly = { allow_paid: false, allow_paid_effective: false, privacy_mode: 'local_only', billing: [], surfaces: { chat: 'auto' } };

async function openCard() {
  window.location.hash = '';
  render(<MemoryRouter><ProvidersScreen /></MemoryRouter>);
  await userEvent.click(await screen.findByRole('tab', { name: 'Brain & Routing' }));
  expect(await screen.findByText(/Local only \(current\)/)).toBeInTheDocument();
}

test('a mode re-read overtaken by a surface save is read again, not dropped', async () => {
  const server = fakeServer(localOnly);
  await openCard();
  const released = server.holdNext();                 // the re-read after the mode write
  await userEvent.click(screen.getByRole('radio', { name: /Local first, then free cloud/ }));
  const release = await released;
  fireEvent.change(screen.getByRole('combobox'), { target: { value: 'auto' } });  // a newer write
  await act(async () => { release(); });              // the old re-read lands, overtaken
  expect(await screen.findByText(/Local first, then free cloud \(current\)/)).toBeInTheDocument();
  expect(screen.queryByText(/Local only \(current\)/)).not.toBeInTheDocument();
});

test('a failed mode re-read leaves the mode unknown, so choosing the old mode still writes', async () => {
  fakeServer(localOnly);
  await openCard();
  api.getProviderPolicy.mockRejectedValue(new Error('offline'));
  await userEvent.click(screen.getByRole('radio', { name: /Local first, then free cloud/ }));
  expect(await screen.findByText(/privacy mode is/)).toBeInTheDocument();
  expect(screen.queryByText(/\(current\)/)).not.toBeInTheDocument();
  await userEvent.click(screen.getByRole('radio', { name: /Local only/ }));
  await waitFor(() => expect(api.setPlatformControls).toHaveBeenLastCalledWith({ PROVIDER_PRIVACY_MODE: 'local_only' }));
});

test('a read sent before a mode write cannot replace the saved mode', async () => {
  const server = fakeServer(localOnly);
  await openCard();
  const released = server.holdNext();                 // a slow read, sent while local_only
  await userEvent.click(screen.getByRole('tab', { name: 'Providers' }));
  await userEvent.click(screen.getByRole('tab', { name: 'Brain & Routing' }));  // the card re-reads
  const release = await released;
  await userEvent.click(await screen.findByRole('radio', { name: /Local first, then free cloud/ }));
  expect(await screen.findByText(/Local first, then free cloud \(current\)/)).toBeInTheDocument();
  await act(async () => { release(); });              // the old local_only answer lands last
  expect(screen.getByText(/Local first, then free cloud \(current\)/)).toBeInTheDocument();
});

test('the per-surface controls load from an accepted re-read when the first read was overtaken', async () => {
  const server = fakeServer(localOnly);
  const mount = server.holdNext();                    // the screen's own first read is slow
  window.location.hash = '';
  render(<MemoryRouter><ProvidersScreen /></MemoryRouter>);
  const releaseMount = await mount;
  await userEvent.click(await screen.findByRole('tab', { name: 'Brain & Routing' }));
  await userEvent.click(await screen.findByRole('radio', { name: /Local first, then free cloud/ }));
  expect(await screen.findByText(/Local first, then free cloud \(current\)/)).toBeInTheDocument();
  await act(async () => { releaseMount(); });         // dropped: a write overtook it
  expect(await screen.findByRole('combobox')).toBeInTheDocument();
});
