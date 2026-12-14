/**
 * Provider console — "Make default" and inline Edit.
 *
 * The operator could not change the default provider (no control called the
 * handler) and Edit rendered its form at the bottom of the page, so on a phone
 * it looked like nothing happened. This pins:
 *  - the default row sits directly under the serving one,
 *  - "Make default" appears on non-default stored rows and calls the handler,
 *  - the edit form renders inside the row being edited.
 */
import React from 'react';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

vi.mock('../api', () => ({
  getLlmStatus: vi.fn(),
  getLlmProviders: vi.fn(),
  getBrainFailoverStatus: vi.fn(),
  fmtErr: (d) => String(d || ''),
}));

import * as api from '../api';
import ProviderConsole, { mergeProviders } from '../v5/components/ProviderConsole';

const stored = [
  { provider_id: 'zai-glm', name: 'Glm-5.2', base_url: 'https://api.z.ai/v1', type: 'openai-compatible', is_default: true },
  { provider_id: 'nvidia-nim', name: 'Nvidia NIM (Free)', base_url: 'https://integrate.api.nvidia.com', type: 'openai-compatible', is_default: false },
];
const routed = [
  { id: 'nvidia', tier: 'free', health: { state: 'closed', success_rate: 1, total_requests: 9 } },
  { id: 'groq', tier: 'free', health: { state: 'closed', success_rate: 0.99, total_requests: 9 } },
];

beforeEach(() => {
  api.getLlmStatus.mockResolvedValue({ data: {} });
  api.getLlmProviders.mockResolvedValue({ data: { providers: routed } });
  api.getBrainFailoverStatus.mockResolvedValue({ data: {} });
});

// The operator's home PC is served before the router, which never lists it, so it
// showed "Idle" while answering every task call (2026-12-14).
const homePc = {
  provider_id: 'ollama-local', name: 'Home PC (Qwen3.6 via tunnel)', type: 'ollama',
  base_url: 'https://pc.example.test', is_default: true, default_model: 'qwen3.6:35b-a3b',
};

test('a serving home PC carries SERVING instead of the router pick', () => {
  const rows = mergeProviders({
    routed, stored: [...stored, homePc], catalogue: [],
    operator: { provider_id: 'ollama-local', serving: true },
  });
  expect(rows[0].id).toBe('ollama-local');
  expect(rows[0].state).toBe('serving');
  expect(rows[0].tier).toBe('local');
  expect(rows[0].models).toEqual(['qwen3.6:35b-a3b']);
  expect(rows.filter(r => r.state === 'serving')).toHaveLength(1);
  expect(rows.find(r => r.id === 'nvidia').state).toBe('healthy');
});

test('a home PC that is not answering stays idle and the router pick serves', () => {
  const rows = mergeProviders({
    routed, stored: [...stored, homePc], catalogue: [],
    operator: { provider_id: 'ollama-local', serving: false },
  });
  expect(rows.find(r => r.id === 'ollama-local').state).toBe('configured');
  expect(rows[0].id).toBe('nvidia');
  expect(rows[0].state).toBe('serving');
});

test('the serving bar names the home PC when it is answering', async () => {
  api.getBrainFailoverStatus.mockResolvedValue({
    data: { providers: [], operator_brain: { provider_id: 'ollama-local', serving: true } },
  });
  render(<ProviderConsole storedProviders={[...stored, homePc]} onSetDefault={() => {}} onEditProvider={() => {}} onDeleteProvider={() => {}} onTestProvider={vi.fn()} />);
  expect(await screen.findByText(/Your own brain, tried before any cloud provider/)).toBeTruthy();
  expect(screen.getAllByText('Home PC (Qwen3.6 via tunnel)').length).toBeGreaterThanOrEqual(2);
});

test('the default provider sits directly under the serving one', () => {
  const rows = mergeProviders({ routed, stored, catalogue: [] });
  expect(rows[0].id).toBe('nvidia');
  expect(rows[0].state).toBe('serving');
  expect(rows[1].id).toBe('zai-glm');
  expect(rows[1].isDefault).toBe(true);
});

test('Make default calls the handler for a non-default stored provider', async () => {
  const onSetDefault = vi.fn();
  render(<ProviderConsole storedProviders={stored} onSetDefault={onSetDefault} onEditProvider={() => {}} onDeleteProvider={() => {}} onTestProvider={vi.fn()} />);
  // Once the routed providers load, the serving provider's name shows in the
  // header as well as its row; wait for both, then open the row (the last match).
  await waitFor(() => expect(screen.getAllByText('Nvidia NIM (Free)')).toHaveLength(2));
  const matches = screen.getAllByText('Nvidia NIM (Free)');
  await userEvent.click(matches[matches.length - 1]);
  await userEvent.click(await screen.findByRole('button', { name: 'Make default' }));
  expect(onSetDefault).toHaveBeenCalledWith('nvidia-nim');
});

test('the edit form renders inside the row being edited', async () => {
  render(
    <ProviderConsole
      storedProviders={stored}
      editingId="zai-glm"
      renderEditor={(prov) => <div>Editing {prov.provider_id}</div>}
      onEditProvider={() => {}} onDeleteProvider={() => {}} onTestProvider={vi.fn()}
    />,
  );
  expect(await screen.findByText('Editing zai-glm')).toBeInTheDocument();
});
