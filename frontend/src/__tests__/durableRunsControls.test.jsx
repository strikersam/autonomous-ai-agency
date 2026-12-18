/**
 * Durable runs controls: the Workers panel (admin pause / resume / drain), the
 * approvals panel on a parked run, the composition's steps, and the inference
 * privacy card (paid mode needs a second, explicit confirmation). api is mocked.
 */
import React from 'react';
import { render, screen, waitFor, fireEvent } from '@testing-library/react';

vi.mock('../api', () => ({
  __esModule: true,
  listRuns: vi.fn(), getRun: vi.fn(), getRunEvents: vi.fn(), getRunArtifacts: vi.fn(),
  getRunCapabilities: vi.fn(), cancelRun: vi.fn(), retryRun: vi.fn(),
  getRunWorkers: vi.fn(), sendWorkerCommand: vi.fn(), getRunApprovals: vi.fn(),
  decideRunApproval: vi.fn(), getProviderPolicy: vi.fn(), getLocalInferenceStatus: vi.fn(),
  setPlatformControls: vi.fn(), warmLocalModel: vi.fn(),
}));

import * as api from '../api';
import WorkersPanel from '../v5/screens/WorkersPanel';
import RunDetail from '../v5/screens/RunDetail';
import InferencePrivacyCard from '../v5/components/InferencePrivacyCard';

const NOW = Date.now() / 1000;

beforeEach(() => { vi.clearAllMocks(); });

describe('WorkersPanel', () => {
  it('lists workers and sends fleet and per-worker commands', async () => {
    api.getRunWorkers.mockResolvedValue({ data: { paused: false, draining: false, workers: [
      { worker_id: 'w-host-1', host: 'host', pid: 42, state: 'active', alive: true, last_seen: NOW, current_run: 'run_abcdefabcdef99' }] } });
    api.sendWorkerCommand.mockResolvedValue({ data: { ok: true } });
    render(<WorkersPanel />);
    expect(await screen.findByText('w-host-1')).toBeInTheDocument();
    expect(screen.getByText(/on run_abcdefab/)).toBeInTheDocument();
    fireEvent.click(screen.getByText('Pause all'));
    await waitFor(() => expect(api.sendWorkerCommand).toHaveBeenCalledWith('pause', null));
    fireEvent.click(screen.getByText('Drain'));
    await waitFor(() => expect(api.sendWorkerCommand).toHaveBeenCalledWith('drain', 'w-host-1'));
  });

  it('renders nothing for a non admin', async () => {
    api.getRunWorkers.mockRejectedValue({ response: { status: 403 } });
    const { container } = render(<WorkersPanel />);
    await waitFor(() => expect(api.getRunWorkers).toHaveBeenCalled());
    expect(container.textContent).toBe('');
  });
});

describe('RunDetail approvals and steps', () => {
  const parked = { run_id: 'run_parked0000001', state: 'waiting_for_approval', attempt: 1,
    created_at: NOW - 60, waiting_reason: 'approval:approve', artifact_refs: [] };

  beforeEach(() => {
    api.getRun.mockResolvedValue({ data: parked });
    api.getRunEvents.mockResolvedValue({ data: { events: [] } });
    api.getRunArtifacts.mockResolvedValue({ data: { artifacts: [] } });
    api.getRunCapabilities.mockResolvedValue({ data: null });
    api.listRuns.mockResolvedValue({ data: { runs: [
      { run_id: 'run_child1', phase: 'step:root_cause', state: 'succeeded', attempt: 2,
        resolved_model: 'qwen3.6:35b-a3b', created_at: NOW - 50 }] } });
    api.getRunApprovals.mockResolvedValue({ data: { approvals: [
      { approval_id: 'apr_1', action_hash: 'abcdef0123456789', target: { step: 'approve' },
        reason: 'approve step approve of this composition', expires_at: NOW + 3600 }] } });
  });

  it('shows the steps with their model and approves the bound action', async () => {
    api.decideRunApproval.mockResolvedValue({ data: { state: 'approved' } });
    render(<RunDetail runId="run_parked0000001" onBack={() => {}} />);
    expect(await screen.findByText('root_cause')).toBeInTheDocument();
    expect(screen.getByText('qwen3.6:35b-a3b')).toBeInTheDocument();
    expect(await screen.findByText('abcdef012345')).toBeInTheDocument();
    fireEvent.click(screen.getByText('Approve'));
    await waitFor(() => expect(api.decideRunApproval).toHaveBeenCalledWith('run_parked0000001', 'apr_1', true));
  });

  it('shows an approval request written after the run entered the wait', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      api.getRunApprovals.mockResolvedValueOnce({ data: { approvals: [] } });
      render(<RunDetail runId="run_parked0000001" onBack={() => {}} />);
      expect(await screen.findByText(/approval request to appear/)).toBeInTheDocument();
      await vi.advanceTimersByTimeAsync(5100);
      expect(await screen.findByText('abcdef012345')).toBeInTheDocument();
    } finally { vi.useRealTimers(); }
  });

  it('explains a refused decision', async () => {
    api.decideRunApproval.mockRejectedValue({ response: { status: 409 } });
    render(<RunDetail runId="run_parked0000001" onBack={() => {}} />);
    fireEvent.click(await screen.findByText('Deny'));
    expect(await screen.findByText(/no longer open/)).toBeInTheDocument();
  });
});

describe('InferencePrivacyCard', () => {
  beforeEach(() => {
    api.getProviderPolicy.mockResolvedValue({ data: { privacy_mode: 'local_only', allow_paid_effective: false,
      billing: [{ id: 'ollama', billing: 'local_free' }, { id: 'groq', billing: 'cloud_free_tier' },
                { id: 'anthropic', billing: 'paid' }] } });
    api.getLocalInferenceStatus.mockResolvedValue({ data: {
      endpoints: [{ provider_id: 'ollama', kind: 'ollama', reachable: true, failure: null,
        models: [{ name: 'small:7b', capabilities: ['completion'], loaded: false }] }],
      recommendations: [{ role: 'embedding', model: null, suggest_pull: 'ollama pull nomic-embed-text' }] } });
    api.setPlatformControls.mockResolvedValue({ data: {} });
  });

  it('switches to free cloud in one click and shows billing classes and local models', async () => {
    render(<InferencePrivacyCard />);
    expect(await screen.findByText(/Local only \(current\)/)).toBeInTheDocument();
    expect(screen.getByText('Free cloud tier')).toBeInTheDocument();
    expect(await screen.findByText('small:7b')).toBeInTheDocument();
    expect(screen.getByText('ollama pull nomic-embed-text')).toBeInTheDocument();
    fireEvent.click(screen.getByText('Local first, then free cloud'));
    await waitFor(() => expect(api.setPlatformControls).toHaveBeenCalledWith({ PROVIDER_PRIVACY_MODE: 'local_first_free_cloud' }));
  });

  it('needs an explicit confirmation before allowing paid providers', async () => {
    render(<InferencePrivacyCard />);
    fireEvent.click(await screen.findByText('Explicit paid'));
    expect(api.setPlatformControls).not.toHaveBeenCalled();
    fireEvent.click(screen.getByText('Cancel'));
    expect(api.setPlatformControls).not.toHaveBeenCalled();
    fireEvent.click(screen.getByText('Explicit paid'));
    fireEvent.click(screen.getByText('Yes, allow paid providers'));
    await waitFor(() => expect(api.setPlatformControls).toHaveBeenCalledWith({ PROVIDER_PRIVACY_MODE: 'explicit_paid' }));
  });

  it.each([
    [403, 'Only an admin can load a model.'],
    [404, 'small:7b was not loaded: that local provider was not found.'],
    [undefined, 'small:7b was not loaded. The request failed; try again.'],
  ])('names the cause of a failed model load only when it is known (%s)', async (status, text) => {
    api.warmLocalModel.mockRejectedValue(status ? { response: { status } } : new Error('network'));
    render(<InferencePrivacyCard />);
    fireEvent.click(await screen.findByText('Load'));
    expect(await screen.findByText(text)).toBeInTheDocument();
    expect(screen.queryByText(/too big for free memory/)).not.toBeInTheDocument();
  });
});

describe('InferencePrivacyCard on the Providers screen', () => {
  it('re-reads through the screen and ignores a read that a newer write overtook', async () => {
    const shared = { privacy_mode: 'local_first_free_cloud', allow_paid: false, billing: [] };
    api.getLocalInferenceStatus.mockResolvedValue({ data: { endpoints: [], recommendations: [] } });
    const reloadPolicy = vi.fn().mockResolvedValue(shared);
    render(<InferencePrivacyCard policy={shared} reloadPolicy={reloadPolicy} />);
    expect(await screen.findByText(/Local first, then free cloud \(current\)/)).toBeInTheDocument();
    expect(reloadPolicy).toHaveBeenCalled();
    expect(api.getProviderPolicy).not.toHaveBeenCalled();  // the screen orders policy reads
  });
});
