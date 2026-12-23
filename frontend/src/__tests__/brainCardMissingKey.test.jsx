/**
 * The brain card built the missing key's name from the provider id, so for
 * Altare it told operators to set ALTARE_API_KEY, a name Altare refuses to save.
 */
import React from 'react';
import { render, screen } from '@testing-library/react';
import { expect, test, vi } from 'vitest';

vi.mock('../api', async (original) => {
  const actual = await original();
  const get = vi.fn(async () => ({
    data: {
      config: { primary_provider: 'altare', planner_model: '', executor_model: '', verifier_model: '', judge_model: '' },
      providers: [{
        provider_id: 'altare', display_name: 'Altare', tier: 'paid', key_present: false,
        key_env_var: 'AGENCY_ALTARE_API_KEY', presets: {}, candidates: [],
      }],
    },
  }));
  return { ...actual, default: { ...actual.default, get }, API: { get }, getBrainConfig: get };
});

import BrainCard from '../v5/components/BrainCard';

test('names the variable the server says to set', async () => {
  render(<BrainCard />);
  expect(await screen.findByText(/AGENCY_ALTARE_API_KEY is not set on the server/)).toBeInTheDocument();
});
