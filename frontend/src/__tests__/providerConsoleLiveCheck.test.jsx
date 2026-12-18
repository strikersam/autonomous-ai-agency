/**
 * Provider console — "Live check" and the "Not routing" label.
 *
 * Saved providers the router never sends traffic to were labelled "Idle",
 * which reads as "ready, waiting" (operator report 2026-12-18). They now say
 * "Not routing", and "Live check" (POST /api/doctor/live) puts each provider's
 * real result on its row.
 */
import React from 'react';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

vi.mock('../api', () => ({
  getLlmStatus: vi.fn(),
  getLlmProviders: vi.fn(),
  getBrainFailoverStatus: vi.fn(),
  runLiveDoctor: vi.fn(),
  fmtErr: (d) => String(d || ''),
}));

import * as api from '../api';
import ProviderConsole, { STATE, liveByProvider } from '../v5/components/ProviderConsole';

const stored = [
  { provider_id: 'together', name: 'Together AI', base_url: 'https://api.together.xyz/v1', type: 'openai-compatible' },
];
const routed = [
  { id: 'nvidia', tier: 'free', health: { state: 'closed', success_rate: 1, total_requests: 9 } },
];

beforeEach(() => {
  api.getLlmStatus.mockResolvedValue({ data: {} });
  api.getLlmProviders.mockResolvedValue({ data: { providers: routed } });
  api.getBrainFailoverStatus.mockResolvedValue({ data: {} });
  api.runLiveDoctor.mockResolvedValue({
    data: {
      ready: true, ok: 1, probed: 2, in_chain: 1, run_at: '2026-12-18T00:00:00Z',
      providers: [
        { provider_id: 'nvidia', name: 'NVIDIA NIM', tier: 'free', model: 'm', key_present: true,
          in_chain: true, verdict: 'ok', status_code: 200, latency_ms: 40, detail: '' },
        { provider_id: 'altare', name: 'Altare AI', tier: 'paid', model: 'q', key_present: true,
          in_chain: false, verdict: 'key_rejected', status_code: 401, latency_ms: 30, detail: '' },
      ],
    },
  });
});

test('a saved provider the router ignores reads "Not routing", not "Idle"', () => {
  expect(STATE.configured.label).toBe('Not routing');
});

test('liveByProvider indexes probes by canonical id', () => {
  const map = liveByProvider({ providers: [{ provider_id: 'NVIDIA', verdict: 'ok' }] });
  expect(map.get('nvidia').verdict).toBe('ok');
  expect(liveByProvider(null).size).toBe(0);
});

test('Live check runs the doctor and puts verdicts on the rows', async () => {
  render(<ProviderConsole storedProviders={stored} onSetDefault={() => {}} onEditProvider={() => {}} onDeleteProvider={() => {}} onTestProvider={vi.fn()} />);
  expect(await screen.findByText('Together AI')).toBeTruthy();
  expect(screen.getAllByText('Not routing').length).toBeGreaterThanOrEqual(1);

  await userEvent.click(screen.getByRole('button', { name: 'Live check' }));
  await waitFor(() => expect(api.runLiveDoctor).toHaveBeenCalledTimes(1));
  expect(await screen.findByText('Works')).toBeTruthy();
  expect(screen.getByText('Key rejected')).toBeTruthy();
  expect(screen.getByText(/Live check: 1\/2 providers answered\./)).toBeTruthy();
});
