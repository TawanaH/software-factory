---
name: factory-issues
description: Use when creating, drafting or splitting GitHub issues for the software factory, the system that turns issues labeled `factory` into PRs.
---

# Writing factory issues

The factory lives in the checkout this skill is installed from: `$(readlink -f ~/.claude/skills/factory-issues)/../..`. It only works on repos that have a config file in its `factory/repos/` folder. Before writing issues, read `factory/rules.md` and that repo's config file. Workers already follow both, so an issue only needs what they don't say.

## What a worker needs from an issue
A worker treats the issue as the whole spec and the agreed plan. It can't ask follow-up questions without stopping. Every issue needs:
- **Title:** an imperative sentence naming the outcome, such as "Add a retry to the label sync job".
- **Problem:** what's wrong or missing today and why it matters. Give evidence: a file path, a command and its output, or an error message.
- **Change:** what to build, naming the files, endpoints or tables you expect it to touch. Leave out anything the repo config already covers.
- **Done when:** checkable outcomes, such as a command that passes, a behaviour a test pins, or an output that appears.
- **Out of scope** (optional): nearby work the worker must leave alone.
- **`Base: <branch>`** (optional, on its own line): the branch to build on and target, when it isn't the repo's base branch. In a chain, only the first issue needs it, because later links stack on the one before. The factory closes the issue when the PR merges into that branch.

Size each issue for one reviewable PR, roughly 400 changed lines at most. If you're unsure how big it is, split it.

## Splitting work
- A parent issue holds the overall goal. It's never labeled `factory` and never gets a PR.
- Each piece is a sub-issue of the parent, and each sub-issue is one PR.
- If a sub-issue needs another to land first, mark it "blocked by" that issue. That turns them into a chain, and the factory stacks their PRs in order.
- Sub-issues with no dependency between them run in parallel as standalone PRs.

## Creating issues
Issues must be created from the factory owner's GitHub account. The dispatcher ignores issues from anyone else.

```sh
R=<owner/name>
gh issue create -R $R --title "..." --body-file body.md          # prints the issue URL
id() { gh api repos/$R/issues/$1 --jq .id; }                      # number -> internal id
gh api repos/$R/issues/<parent>/sub_issues -F sub_issue_id=$(id <child>)
gh api repos/$R/issues/<later>/dependencies/blocked_by -F issue_id=$(id <earlier>)
gh issue edit <N> -R $R --add-label factory
```

**Add the `factory` label last,** only after the issue's sub-issue and "blocked by" links are in place. The dispatcher may pick up a labeled issue within 5 minutes. If it sees the issue before its dependencies are linked, the worker starts from the wrong branch.

## Before labeling
Show the issues to the factory owner and get approval. Labeling is what starts the work.
