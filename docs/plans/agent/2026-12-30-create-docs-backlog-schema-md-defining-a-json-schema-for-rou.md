# Plan: Create docs/backlog_schema.md defining a JSON schema for routine backlog items, add a paired changelog entry under Documentation, and commit.

Written by the agent on 2026-12-30; the PR is reviewed against it.

## Files that change
- `CHANGELOG.md`
- `docs/backlog_schema.md`
- `docs/changelog.md`

## Order of work
1. Create docs/backlog_schema.md with JSON schema definition for routine backlog items including fields: id, title, description, owner, priority, status, created_at, due_date, plus examples of valid JSON objects Done when: File exists with proper JSON schema definition and valid JSON examples
2. Add byte-identical changelog entry under ## [Unreleased] in both CHANGELOG.md and docs/changelog.md under ### Documentation Done when: Both changelog files have identical entry under ## [Unreleased] > ### Documentation
3. Commit with message 'docs: add JSON schema for routine backlog' and run git diff --staged to confirm only intended files changed Done when: Commit created with correct message and git diff shows only docs/backlog_schema.md and changelog files changed

## Risks
- (none recorded)
