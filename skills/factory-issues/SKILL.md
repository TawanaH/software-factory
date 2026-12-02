---
name: factory-issues
description: Use when creating, drafting, or splitting GitHub issues for software-factory, the system that turns labeled GitHub issues into minimal, reviewed, CI-passing PRs.
---

# Writing Factory Issues

The factory checkout lives at `$(readlink -f ~/.claude/skills/factory-issues)/../..`, and private repo configs live in `${SOFTWARE_FACTORY_HOME:-$HOME/.config/software-factory}/repos/`. Before writing issues, read `prompts/rules.md` and the target repo's config file so you don't repeat conventions workers already follow.

## What a Worker Needs From an Issue
The worker treats the issue as the full spec and agreed plan. Every leaf issue needs:
- **Title:** imperative outcome (e.g., `"Add retry backoff to webhook delivery"`).
- **Problem:** what is wrong or missing today, with concrete evidence (file path, error output, failing command).
- **Change:** minimal target design—name the files, endpoints, or functions to touch. Keep scope tight.
- **Done when:** concrete, checkable outcomes (command that passes, test that pins behavior, observable output).
- **Out of scope** (optional): nearby work the worker must leave untouched.
- **`Base: <branch>`** (optional, on its own line): target branch if not the repo's default base branch. In a chain, only the first issue needs it.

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
Always show drafted issues to the factory owner for approval first. Adding `factory` starts execution within 1 minute.
