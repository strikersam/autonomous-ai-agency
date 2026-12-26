# Release notes — v2.1.0

This file summarises what changed in v2.1.0 in prose for operators and reviewers.
The authoritative, machine-checked record is the `## [Unreleased]` block in
`CHANGELOG.md` and `docs/changelog.md` (kept byte-identical by
`scripts/check_changelog_parity.py`); the text below is the same evidence,
regrouped. No commit hashes are quoted here and no release date is given, because
neither has been verified against a tag for this cut — tagging and deploy are left
to a human.

## Fixed

- **Telegram inbound handling is covered by tests and non-admin senders stay
  refused.** New `tests/test_telegram_inbound_handlers.py` covers plain-text
  routing, empty messages, big-paste handling (including the branch where saving
  the paste fails and the handler still replies), paste read errors, the
  `/redirect` usage hint, reply-to-decision lookup, and the refusal of senders who
  are not admins. No shipped behaviour change; the webhook path is now pinned by
  tests instead of by manual checks.
- **Outside ideas are read before they become tasks, and unproven reports go
  back.** Evaluation tasks for releases, papers and news often failed or guessed,
  because the agent could not read the link: a GitHub page fills the reader's limit
  with menus before the notes start. The link is now read first (release notes,
  README and arXiv abstract from their plain-text addresses) and its text is quoted
  in the task; an idea whose link cannot be read — also when that is temporary —
  gets no task and is retried after six hours. Every redirect is checked against
  internal addresses, and size and time are limited.
- **Ollama evaluation no longer treats test builds as releases.** Ollama test
  versions (`-rc`, `-beta`) are skipped, and a single trend no longer becomes up to
  three tasks (portfolio, company trend, CEO directive) for the platform's own
  company.
- **A task that waits for its next run keeps its place in the queue.** A task sent
  back for another run still carried the start time of its previous run, so
  self-heal mistook it for stuck and moved it to To Do behind every newer task of
  the same priority.
- **Scheduled scans and the health check can now finish.** They ask only for
  actions an agent can actually perform, and a scan report counts as Done once the
  reviewer approves it.
- **A dropped merge is asked for from the server itself.** GitHub's request to
  deploy again was refused with `403`; the running build now compares itself with
  the default branch every two minutes and calls the deploy hook when a merge is
  not live after ten minutes, retrying up to three times. A rollback made in the
  console is left alone.

## Changed

- **The portfolio gets ideas the background trend watcher found first** (previously
  lost), keeps them for seven days, and no longer lets ideas that cannot start
  consume its capacity.
- **A report or documents-only change that passed "with notes" although the
  reviewer found claims unproven, or its main question unanswered, is now sent
  back for rework** instead of being marked Done or merged. Code changes are judged
  by their checks as before.
- **A company's code changes reach a pull request in its connected repository.**
  Scheduled company tasks such as the SEO audit had no access to the repository, so
  their edits were thrown away. They now work in a fresh copy of the connected
  repository and open a pull request there; they never merge. If the copy fails,
  the run stops instead of falling back to the agency's own code. Only companies
  owned by the platform or an admin get this, because all companies share one
  GitHub token; report-only scans get no write access. An agent's own push and
  commit tools now refuse the default branch whatever its name, and a push must
  name its branch.
- **The homepage JSON-LD now names the page it describes.** A `WebPage` node was
  added to the existing `@graph` in `frontend/public/home.html`, keyed to the
  `#website` and `#org` nodes already there. Markup only; no behaviour change.
- **Done means delivered.** Changed files now need a pull request; approved code
  that was in no pull request no longer counts as Done. A person can still accept a
  result by hand, and high-risk changes still wait for one.

## Security

- Non-admin Telegram senders are refused by `/redirect` and `/paste`; the
  behaviour is now enforced by tests rather than assumed.
- An agent can clone only public repositories by itself, and its own push and
  commit tools refuse the default branch whatever its name, so no agent-driven
  change can bypass review on the protected branch.
- Pushes from a sandbox now happen on the server, from the agent's commits alone,
  so no login is in reach of what the agent runs; CI and deploy files and branches
  belonging to others are refused.
- A company's code runs only in the sandbox, never on the server, and its Python
  changes open no pull request when their tests cannot run there.
- Redirect handling for read-before-task fetches is checked against internal
  addresses, with size and time limits.

## Upgrade notes

- Set `AGENCY_DEPLOY_HOOK_SECRET_URL` in the app environment for the dropped-deploy
  retry to work (the platform refuses configuration names beginning with `ALTARE`).
  The switch is **Repeat dropped deploys** in Platform controls. Without it the new
  retry loop simply does not fire; nothing else changes.
- Company pull-request behaviour is limited to companies owned by the platform or an
  admin, because all companies share one GitHub token. Expect fewer writes from
  company tasks in third-party repositories, not more.
- Run `python scripts/check_changelog_parity.py` before tagging: it exits 0 only
  when the `## [Unreleased]` and version bodies of `CHANGELOG.md` and
  `docs/changelog.md` match byte-for-byte.
