---
repo: owner/name
base_branch: main
local_clone: ~/Dev/name
t3_project: ""
merge_method: squash
branch_protection: false
require_human_approval: false
auto_merge_on_lgtm: true
allow_auto_merge: true
allowed_authors: []
protected_paths:
  - infra/: @infra-team
protected_test_patterns: []
post_merge_hooks: []
preflight_commands:
  - npm run typecheck
  - npm run lint
  - npm test
cleanup_commands:
  - "# e.g. dropdb test_issue_$ISSUE || true"
---

# owner/name

Copy this template to `~/.config/software-factory/repos/<name>.md` and fill it in.
Workers and reviewers read this alongside `prompts/rules.md`. Keep it short—write only what is specific to this repo.

## Making Your Repo Factory-Ready (Setup Checklist)
Coding agents perform best when bad code fails fast and mechanically rather than relying on prose rules. Before scaling up factory issues on a repo, invest in:

1. **Strict typechecking:** Enable strict mode (`tsc --noEmit`, `mypy`/`pyright`, `cargo check`, `go vet`) and add it to `preflight_commands`.
2. **Fast linter & formatter:** Add a deterministic linter (`eslint`/`biome`, `ruff`, `golangci-lint`, `clippy`) with error messages that point to the right pattern. Add it to `preflight_commands`.
3. **Fast behavioral unit tests:** Keep a fast local test command that tests public behavior (not private internals) so workers can run it after every edit.
4. **End-to-end / smoke verification suite:** For APIs, CLIs, or web apps, add a single runnable smoke or E2E command (e.g., spin up the local server, hit real endpoints, or run Playwright against a headless browser) so workers prove the real artifact works.
5. **Parallel-safe test isolation:** Up to `max_workers` issues may run simultaneously in separate worktrees. Key temporary databases, ports, and caches by `$ISSUE` (or ephemeral ports/temp dirs) so workers never collide.
6. **CI parity:** Run the same lint, typecheck, and test commands in `preflight_commands` and GitHub Actions so green preflight predicts green CI.

*(Delete the checklist above once your repo config is filled in so worker context stays lean.)*

## Architecture & Conventions
- Language/runtime versions, frameworks, and key patterns to follow (or avoid).
- Commands or systems workers must never touch (production databases, cloud CLIs, billing scripts).

## Escalation Rules (Block & Ask)
- List repo-specific outward-facing, paid, or risky changes that require `factory:blocked` and owner approval (e.g., schema migrations, public API breaking changes, pricing copy).

## Setup & Parallel-Safe Tests
Commands to set up a fresh worktree and run affected suites without colliding with concurrent workers:

```sh
# setup
# run affected tests
# run E2E / smoke suite
```

## UI / Visual Verification (delete if backend-only)
- How to verify frontend changes locally (dev server command, Playwright/browser smoke test).

## Pull Requests
- Any extra PR body callouts (manual deploy steps, migration notes, screenshots).
