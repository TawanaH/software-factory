---
name: factory-issues
description: Use when creating, drafting, or splitting GitHub issues for software-factory, the system that turns labeled GitHub issues into minimal, reviewed, CI-passing PRs.
---

# Writing Factory Issues

The factory checkout lives at `$(readlink -f ~/.claude/skills/factory-issues)/../..`, and private repo configs live in `${SOFTWARE_FACTORY_HOME:-$HOME/.config/software-factory}/repos/`. Before writing issues, read `prompts/rules.md` and the target repo's config file so you don't repeat conventions workers already follow.

## What a Worker (and Owner) Needs From an Issue
Write for a **10-second human scan** first. The owner approves the issue before labeling it; the worker reads the codebase itself to work out implementation details.

Follow `prompts/principles/plain-concise-writing.md`: describe what happens for the user or system in plain English instead of dumping internal symbol names, line numbers, or code snippets into the main sections.

Every leaf issue uses these headings (drop optional ones when empty):
- **Title:** plain imperative outcome (`"Notify on desktop when a worker asks a question"`).
- **`## Problem`:** what is broken, slow, or missing today from the user's point of view (1–3 short sentences, no code jargon).
- **`## Change`:** what should happen instead, described as observable behavior—not a function-by-function implementation script.
- **`## Done when`:** 2–5 short, checkable outcomes phrased as behavior (`- [ ] Replying on either the issue or PR resumes a blocked worker`), not just internal function names.
- **`## Notes for the worker`** *(optional, brief)*: only non-obvious pointers the worker wouldn't immediately find by reading the repo (a subtle constraint, external API quirk, or starting file). Omit if the codebase is straightforward.
- **`## Out of scope`** *(optional)*: nearby work to leave untouched.
- **`Base: <branch>`** *(optional, on its own line)*: target branch if not the repo's default base branch. In a chain, only the first issue needs it.

Example of the right altitude:
```markdown
## Problem
When a worker stops to ask a question on a PR, replying on the PR does nothing—you have to go back to the issue to unblock it.

## Change
Treat a reply from a trusted author on either the issue or its open PR as an answer that resumes the blocked worker.

## Done when
- [ ] Replying on the PR unblocks a `factory:blocked` issue and wakes the worker with a link to the reply
- [ ] Older comments posted before the worker's question never trigger an unblock
- [ ] Existing issue-comment unblocking still works
```

Size each leaf issue for **one focused, minimal PR** (one logical change, no arbitrary line cap). If an issue mixes independent deliverables, split it.

## Splitting Work & Stacked Chains
- **Parent issue:** holds the epic/goal. Never labeled `factory` and never gets a PR.
- **Leaf sub-issues:** one PR each. Independent sub-issues run in parallel as standalone PRs.
- **Chains:** link dependent sub-issues with GitHub's `blocked_by` relationship. The factory automatically stacks their PRs, retargets downstream PRs on merge, and rebases after squash-merges.

## Choosing Model Tier & Principles
- Default (`factory`): uses the standard `worker` model (fast, cost-effective).
- Add `factory:complex` alongside `factory` only for tricky architecture, subtle concurrency, or multi-file refactors that warrant the stronger `worker_complex` model.
- Workers automatically pick up applicable engineering principles from `prompts/rules.md` (and `prompts/principles/`). You do not need to name principles in issues, though you can optionally mention one in an issue or PR comment to steer a specific decision.

## Creating Issues (Owner Account Only)
The dispatcher only picks up issues authored by the authenticated `gh` user.

```sh
R=<owner/name>
gh issue create -R $R --title "..." --body-file body.md
id() { gh api repos/$R/issues/$1 --jq .id; }
gh api repos/$R/issues/<parent>/sub_issues -F sub_issue_id=$(id <child>)
gh api repos/$R/issues/<later>/dependencies/blocked_by -F issue_id=$(id <earlier>)
# Add the queue label LAST, after all sub-issue and blocked_by links are in place:
gh issue edit <N> -R $R --add-label factory
```

## Before Labeling
Always show drafted issues to the factory owner for approval first. Adding `factory` starts execution within seconds.
