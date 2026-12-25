# Evaluating a SKILL.md linter against this repo's directive schema

## What the linter is for

Skills in this repository are `SKILL.md` files with a small frontmatter block:
`name`, `description`, and an optional `role` / `priority` / `title` pair of keys that
the harness uses to rank and place a skill. A SKILL.md linter is a static check over
that block: it parses the frontmatter, checks that the required keys exist, that their
values have the expected shape, and that the body is present and non-empty. Its value is
that it fails before a run does — a malformed directive file otherwise only shows up as a
skill that silently never gets selected.

## Scope of the evaluation

This document evaluates the **general class** of such linters, not one specific upstream
implementation. **No particular external repository, package, or tool was verified for
this evaluation.** Nothing here names one, deliberately: the check we care about is
against this repo's own directive schema, and the schema is the source of truth. If a
specific implementation is ever adopted, it should be recorded here only after it has been
tried against the rules below and its behaviour confirmed by running it.

## Checks the linter must enforce

1. **Required keys.** `name` and `description` must be present and non-empty. A missing
   `name` makes the skill unaddressable; a missing `description` removes the only signal
   the router uses to pick it.
2. **`name` shape.** Lowercase, hyphen-separated, and equal to the directory name that
   holds the file. A mismatch is the single most common way a skill fails to load.
3. **`role` and `title`.** When present, both are short single-line strings. They are
   presentation metadata; a linter should flag a multi-line value rather than try to
   understand it.
4. **`priority`.** An integer within the range the harness actually reads. A string,
   a negative value, or an empty value should fail loudly, because the fallback is
   "never selected", which is indistinguishable from success to the caller.
5. **Body.** The instruction text must be non-empty and must not be a stub. A skill whose
   body is a placeholder is worse than no skill: it gets selected and does nothing.
6. **Encoding and line endings.** Files must be valid UTF-8 with the line endings the
   repo's attributes ask for, so a diff between two otherwise identical skills is real.
7. **No secret-shaped values.** The frontmatter is read by everything that indexes
   skills; the linter should reject anything that looks like a credential.

## What extending one would require

- **The schema in one place.** The rules above exist as prose today. Extending a linter
  properly means turning them into one machine-readable list of checks that both the
  linter and any editor wiring read, so the two cannot drift.
- **A fixture set.** A handful of deliberately broken `SKILL.md` files — one per check —
  so that each rule has a test that fails for the right reason. Without fixtures, a rule
  is an opinion.
- **A CI gate.** The check is only worth having if it runs on every change to a skill
  directory. A check nobody runs is drift with extra steps.
- **A parity check against the harness loader.** The linter must agree with what the
  loader actually accepts. Where they disagree, the loader wins and the linter is fixed.

## Is it worth it?

Yes, but only at small scale. The parsing and shape checks are mechanical, cheap to
write, and catch the failure mode that is hardest to diagnose from a run log: a skill
that is silently absent. The parts that are *not* worth building are anything that tries
to judge the quality of a skill's instruction text — that is a review question, not a
lint question, and encoding a guess about tone in CI produces false confidence.

Recommendation: implement checks 1-6 as fixtures plus a CI gate; leave semantic quality
to review.
