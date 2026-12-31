/** Token and cost figures come from the stored calls (/api/observability/*). */
import React from 'react';
import { fireEvent, render, screen } from '@testing-library/react';

vi.mock('../v5/hooks/useSafeData', () => ({ default: vi.fn(), useSafeData: vi.fn() }));
import * as hook from '../v5/hooks/useSafeData';
import * as logs from '../v5/screens/LogsScreen';
import { usd } from '../v5/utils/usd';
import { costText } from '../v5/screens/runsModel';

const LogsScreen = logs.default || logs.LogsScreen;
const idle = { loading: false, error: null };

test('Logs shows the 24h totals and one row per model call', () => {
  const value = [{
    metrics: { summary_24h: { total_tokens: 1500, total_spend_usd: 0, total_savings_usd: 9 }, recent_traces: [] },
    traces: { traces: [{ _id: '1', model: 'nemotron', provider: 'nvidia', prompt_tokens: 1000, completion_tokens: 234, latency_ms: 900, spend_usd: 0, task_name: 'agent-task', timestamp: new Date().toISOString() }] },
  }, new Proxy({}, { get: () => idle }), vi.fn()];
  hook.default.mockReturnValue(value);
  hook.useSafeData.mockReturnValue(value);
  render(<LogsScreen />);
  expect(screen.getByText('1,500')).toBeInTheDocument();
  expect(screen.getByText('$0.00')).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'Model calls' }));
  expect(screen.getByText('nemotron')).toBeInTheDocument();
  expect(screen.getByText('1,234 tok')).toBeInTheDocument();
});

test('a cost under a cent is not shown as zero', () => {
  expect([usd(0), usd(0.0006), usd(1.254)]).toEqual(['$0.00', '$0.0006', '$1.25']);
});

test('a run shows its tokens next to its cost', () => {
  expect(costText({ usage: { cost_usd: 0.042, tokens: 12300 } })).toBe('$0.0420 · 12.3k tok');
  expect(costText({ usage: { cost_usd: 0.042 } })).toBe('$0.0420');
  expect(costText({})).toBe('—');
});
