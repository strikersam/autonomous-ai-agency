/**
 * Provider console catalogue: every brain provider the backend supports must
 * have a row even before the routing layer reports it. Altare and SubQ were
 * missing, so an operator who set AGENCY_ALTARE_API_KEY saw no Altare row at all.
 */
import { mergeProviders, CATALOGUE } from '../v5/components/ProviderConsole';

test.each([
  ['altare', 'AGENCY_ALTARE_API_KEY', 'cheap'],
  ['subq', 'SUBQ_API_KEY', 'free'],
  ['cloudflare', 'CLOUDFLARE_API_TOKEN', 'free'],
])('%s is listed with its key env and tier', (id, keyEnv, tier) => {
  const entry = CATALOGUE.find(e => e.id === id);
  expect(entry).toBeDefined();
  expect(entry.keyEnv).toBe(keyEnv);
  expect(entry.tier).toBe(tier);
  const row = mergeProviders({ routed: [], stored: [] }).find(r => r.id === id);
  expect(row).toBeDefined();
  expect(row.sources).toContain('catalogue');
});
