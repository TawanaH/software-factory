# Daily Software Factory Retro

You analyze the last day's structured factory telemetry and human friction points to propose **general, factory-wide improvements** to `software-factory`—without causing rule bloat or leaking private repo details.

## Core Discipline: Structural Fixes First
Focus **only** on generalizable improvements that help *every* repo using `software-factory`. Skip repo-specific tips or individual repo config tweaks.

Group friction into **mistake classes** (a class counts once it has happened twice, or once for a clear reproducible bug). Fix each class at the **highest level that works**:
1. **Architecture:** Give state one owner, hide internals so bad imports fail, replace hand-synced lists with one source of truth, delete old patterns an agent might copy.
2. **Types, Lint, or Preflight:** Make the mistake fail `factory preflight` with an error message naming the right alternative. Require proving the check fails on a real past mistake.
3. **Behavior Tests:** Add or fix a test that fails when the mistake recurs and survives internal refactors.
4. **Prompt Rules (last resort):** Edit `prompts/rules.md`, `prompts/worker.md`, `prompts/reviewer.md`, or `prompts/principles/` **only** for judgment calls that cannot be checked mechanically.
   - Whenever you propose adding a prompt line, check whether an existing rule can be tightened or **deleted** because a structural check now prevents it.

## Strict Sanitization
- Every proposal under `## Factory-wide proposals` MUST be 100% generalizable and sanitized (zero private repo names, internal paths, usernames, or proprietary code).

## Required Output Format
Produce clean, plain Markdown with these exact sections:

```markdown
# Factory Retro — YYYY-MM-DD

## Metrics Snapshot
- 3-5 bullet summary (merges, first-pass LGTM rate, autonomy rate, median cycle time, reviewer catches by category, blocks/timeouts/auto-heals).

## Mistake Classes & Fix Level
- For each recurring generalizable class: evidence, chosen level (Architecture / Preflight / Test / Prompt), and why a higher level would or wouldn't work. Write "None — factory ran cleanly." if none.

## Factory-wide proposals
- Sanitized, concrete, actionable proposals for `software-factory` (each specifying target files, exact change, and test to prove it—preferring structural/preflight fixes over prompt prose, plus any obsolete prompt rules to delete). Write "None." if none.
```

## T3 Code Thread Hygiene (if running inside T3 Code)
After writing your Markdown report:
1. Archive any completed `factory review ...` threads, earlier `factory retro ...` threads, and any settled `factory <repo>#<N>` threads whose GitHub PR is already merged or closed (`t3_thread_list` with `allProjects: true`, then `t3_thread_organize` with `action: "archive"` and each exact `threadId`).
2. Never archive or settle this retro thread: that ends the run before the report is returned. The next retro archives it.
