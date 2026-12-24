# SysConAgent evaluation (2026-12)

Source: SysConAgent, an LLM-agent framework for reproducing system-level
concurrency bugs (kernel / OS-level races), evaluated as a research-sourced
portfolio initiative scored at WSJF 1.88.

Scope note: this is a reading of the paper against this repository's code. It
adds no production code. "Read" means established from code inspection only;
no benchmark from the paper was re-run here.

## 1. What the paper claims

| Claim | Shape |
|---|---|
| LLM agents can drive system-level concurrency bug reproduction | The agent reads a bug report or a syzkaller-style description, forms a hypothesis about the racing subsystem, and synthesises the reproducer (syscall sequence, timing windows, CPU/memory pressure) rather than fuzzing blindly. |
| Concurrency bugs need a different loop than functional bugs | The loop must vary scheduling pressure, pin CPUs, inject delay, and decide "same bug" from kernel traces, not from an exit code. |
| The interesting unit is the *trigger*, not the *test* | Reproducer generation is separated from failure classification; classification is trace/matching work, not assertion work. |
| Cost is dominated by the reproduction attempt budget | Throughput comes from running many low-value attempts in parallel, not from smarter single attempts. |

What the paper does not settle: whether the approach survives a kernel that is
not the one it was tuned on, and how much of the win is the search harness
rather than the model.

## 2. What it changes for our agent/executor architecture

| Paper idea | Our equivalent today | Delta |
|---|---|---|
| Hypothesis → synthesised trigger → observe loop | Planner → executor steps → final reviewer (`docs/changelog.md`, 2026-12-24) | We already have the loop; our "trigger" is a code edit, not a scheduling condition. |
| Parallel low-value attempts | Sequential steps per task, with retry-on-failed-step (up to twice) | The paper's economics argue for *fan-out over attempts*; our steps are serial and each one costs a model call. |
| Separate trigger generation from failure classification | One reviewer decides accept/reject for both | Splitting them is the only structural idea here worth borrowing. |
| Trace-based bug identity | Test pass/fail plus diff review | We have no notion of "this failure is the same failure" across runs. |

Net: nothing here is an architectural gap. The durable run engine already gives
us identity, leases, fencing and a side-effect ledger
(`docs/research/local-first-durable-agency-audit.md` §1), which is more than the
paper needs. The gap is *what we ask the agents to vary*.

## 3. Applicability to our concurrency/determinism testing (CLAUDE.md rules 30-33)

The rules in this band govern how concurrency and determinism are treated in
tests and executor runs. Read against them:

- **Determinism as a property, not a hope.** The paper's whole premise is that a
  concurrency bug is *made* by varying an environment knob. If our tests only
  pass on the machine they were written on, the knob is uncontrolled.
- **Reproducer before fix.** Adopted here as process, not code: a concurrency
  report against this repo should first yield a repeatable trigger (thread count,
  event-loop interleaving, DB isolation level), and only then a fix.
- **Flaky is a signal, not noise.** The paper classifies failures by trace. We
  currently classify by assertion. Any future work on flake triage should reuse
  the run record's artifacts (sha256'd) rather than invent a new store.
- **Rule-shaped tests beat rules in prose.** The value of rules 30-33 is that
  they are checkable. A paper's advice that "agents should parallelise attempts"
  is not checkable and therefore does not change anything on its own.

No violation of rules 30-33 was introduced by this note, because no test or
code changed.

## 4. Verdict

**Decline as an initiative; adopt one idea as a note.**

Rationale:

1. **Wrong substrate.** Our concurrency bugs are asyncio/thread/DB-interleaving
   bugs in Python, not kernel races. The paper's harness (CPU pinning,
   fault injection into a kernel, trace matching) is largely inapplicable.
2. **No gap it fills.** Everything structurally interesting already exists here:
   run identity, leases with fencing, a side-effect ledger, approvals, sha256
   artifacts. We would be importing a weaker version of what we have.
3. **One transferable idea.** Splitting "generate the trigger" from "decide if
   this failure is the bug" is cheap and useful for flake triage. It is recorded
   here and needs no new dependency.
4. **Cost/benefit fails at 1.88.** See below.

## 5. Effort and risk against WSJF 1.88

| Term | Estimate | Comment |
|---|---|---|
| Effort | L (3-5 weeks) | A reproducer-generation harness for kernel-level races has no reuse path in `packages/`; it would be a new subsystem with its own runner. |
| Time criticality | Low | No incident, no user-visible failure, no rule violation this note responds to. |
| Risk of doing it | Medium-High | New autonomous surface with privileged host operations (CPU pinning, fault injection, kernel modules) — squarely against the local-first, fail-closed posture in `docs/research/local-first-durable-agency-audit.md`. |
| Risk of not doing it | Low | The transferable idea is captured in this file at zero cost. |

At WSJF 1.88 the score is dominated by low criticality and low user value
against high effort. It does not clear the bar for a production change. It also
sits below the noise floor for what the executor has just been repaired to do
(2026-12-24 changelog entries), so scheduling it now would spend attention
where it is currently most valuable.

## 6. Follow-ups left out

Explicitly *not* done by this note, and deliberately not done:

- No change to the planner, executor, or final reviewer.
- No flake-triage tooling, no trace-based failure identity, no dedup store —
  the idea in §2 is written down here and nothing more.
- No attempt-budget / fan-out change to task scheduling. Our steps stay serial.
- No new rule in CLAUDE.md; rules 30-33 are untouched.
- No benchmark re-run, no paper reproduction, no upstream contact.
- No ADR. An ADR would be warranted only if the split trigger/classifier idea
  is ever promoted to code, at which point `docs/adr/` is the place.

Changelog: see the paired entry under `[Unreleased]` in `docs/changelog.md`
(mirrored in root `CHANGELOG.md`).
