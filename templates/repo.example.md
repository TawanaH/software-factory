---
repo: owner/name
base_branch: main
local_clone: ~/Dev/name
t3_project: ""
merge_method: squash
branch_protection: false
require_human_approval: false
auto_merge_on_lgtm: true
max_diff_lines: 400
protected_paths:
  - infra/: @infra-team
preflight_commands:
  - npm run lint
  - npm test
cleanup_commands:
  - "# e.g. dropdb test_issue_$ISSUE || true"
---

# owner/name

Copy this template to `~/.config/software-factory/repos/<name>.md` and fill it in.
Workers and reviewers read this alongside `prompts/rules.md`. Keep it concise—only write what is specific to this repo.

## Architecture & Conventions
- Language/runtime versions, frameworks, and patterns to follow (or avoid).
- Things workers must never touch (production databases, cloud CLIs, billing scripts).

## Escalation Rules (Block & Ask)
- List repo-specific outward-facing, paid, or risky changes that always require `factory:blocked` before merging (e.g., schema migrations, public API changes, pricing copy).

## Setup & Parallel-Safe Tests
Workers may run concurrently in separate worktrees. Give each worker isolated resources (DB name, ports) keyed by `$ISSUE`.

```sh
# setup
# run affected test suite
```

## UI / Visual Verification (delete if backend-only)
- How to verify visual/frontend changes locally (e.g., dev server port, Playwright/screenshot command).

## Pull Requests
- Any extra PR body callouts (manual deploy steps, migration notes, screenshots).
