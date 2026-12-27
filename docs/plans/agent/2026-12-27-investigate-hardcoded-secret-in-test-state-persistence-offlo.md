# Plan: Investigate hardcoded secret in test_state_persistence_offload.py and determine if it's a real credential or test fixture placeholder

Written by the agent on 2026-12-27; the PR is reviewed against it.

## Files that change
- `tests/test_state_persistence_offload.py`

## Order of work
1. Read tests/test_state_persistence_offload.py to find the hardcoded secret and its exact location Done when: Identify the hardcoded secret value and its line number in the file
2. Determine if the secret is a real credential or test fixture placeholder, then take appropriate action Done when: If real credential: rotate it and replace with environment variable reference. If placeholder: add a comment explaining it is safe and add a lint rule to prevent future hardcoded secrets

## Risks
- (none recorded)
