# software-factory

Turns GitHub issues into pull requests with agents running in [T3 Code](https://t3.codes). You write an issue and label it `factory`. A worker agent builds it, tests it and opens a PR with green CI. You review, and comment `LGTM` to merge.

## How it works
- **Dispatcher** (`factory/dispatcher.md`): a T3 thread that claims labeled issues, launches one worker thread per issue, routes your replies and review comments back to the right worker, merges on `LGTM`, and cleans up after merges.
- **Workers** (`factory/worker.md`): one T3 thread per issue, in its own git worktree. Each follows `factory/rules.md` plus the repo's config in `factory/repos/`.
- **Watcher** (`scripts/watch.sh`): a systemd user timer that checks GitHub every minute without an LLM, and wakes the dispatcher only when something it can act on has changed. It does nothing while T3 Code is closed.
- **Issue skill** (`skills/factory-issues`): a Claude Code skill that teaches any agent how to write issues for the factory.
- **Config** (`factory/config.md`): the maximum number of workers and the models used by the dispatcher and the workers.

## Labels
| Label | Set by | Meaning |
|---|---|---|
| `factory` | you | Queue this issue |
| `factory:in-progress` | dispatcher | A worker is on it |
| `factory:pr-open` | worker | The PR is open with green CI, waiting for you |
| `factory:blocked` | worker or dispatcher | Waiting on your answer. Reply on the issue to resume |

## Working with it
- **Issues:** only issues authored by the `gh` user the factory runs as are picked up. A leaf issue gets one PR. A parent issue is never worked: its sub-issues are. Sub-issues linked by "blocked by" form a chain of stacked PRs.
- **`Base: <branch>`** on its own line in an issue body targets a branch other than the repo's base branch.
- **Replies:** answer a blocked issue on the issue, and the same worker resumes.
- **Review:** comment on the PR, and the worker applies each comment as its own commit and replies `🏭 Fixed in <hash>`.
- **Merging:** comment `LGTM` on the PR. It merges once CI is green, unless the repo config says a path needs another reviewer.
- **The `🏭` marker:** everything the factory posts starts with `🏭`. That's how it tells its own comments from yours, since it posts from your account.

## Requirements
Linux with systemd, the T3 Code desktop app, the Claude Code provider in T3, and `gh` (signed in), `git`, `jq` and `sha256sum`.

## Setup
1. Clone this repo and open it as a project in T3 Code.
2. For each repo the factory should work on:
   - copy `factory/repo-template.md` to `factory/repos/<name>.md` and fill it in
   - run `scripts/setup-labels.sh <owner/name>`
3. Run `scripts/install-skills.sh` to install the issue skill into `~/.claude/skills/`.
4. In T3, create a scheduled task in this project:
   - title: `Factory dispatcher` (the watcher finds the thread by this title)
   - prompt: `Follow <path to this checkout>/factory/dispatcher.md and do one pass.`
   - every 30 minutes, with each run in a fresh session on the same thread
5. Run `scripts/install-watch.sh` to start the watcher.

Keep this checkout on `main`. The dispatcher and the watcher read it live, so make changes in a separate worktree.

## Tests
`scripts/test-watch.sh` runs the watcher against fake `gh`, `t3` and `pgrep` binaries.
