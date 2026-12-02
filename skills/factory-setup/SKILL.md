---
name: factory-setup
description: Use when setting up software-factory on a new machine (macOS or Linux) or onboarding a new GitHub repository into the factory.
---

# Setting Up software-factory

Follow these steps to configure `software-factory` for a user on macOS or Linux without committing private repo details into the `software-factory` git repository.

## 1. Check Prerequisites
Verify:
- `python3 --version` (>= 3.10)
- `git --version`
- `gh auth status` (must be signed in as the GitHub user who will author factory issues)
- Target ADE runtime (`t3` CLI for T3 Code, `claude` for Claude Code CLI, `codex` for Codex CLI, or custom command).

## 2. Initialize Private Config (Outside Git)
Ask the user:
1. Which ADE driver they want: `t3` (recommended), `claude-cli`, `codex-cli`, or `command`.
2. Which subscription preset: `claude-only` (single Claude Pro/Team plan) or `claude-gemini` (Claude worker + Gemini reviewer).

Then run from the `software-factory` checkout:
```sh
./bin/factory init --preset <claude-only|claude-gemini>
```
If using `t3`, verify exact provider/model slugs available on this machine (e.g., via `orchestrator_capabilities` or `t3 thread start --help`) and update `~/.config/software-factory/config.json` accordingly.

## 3. Configure Each Target Repository
For each repo the user wants the factory to work on:
1. Copy `templates/repo.example.md` to `~/.config/software-factory/repos/<repo-name>.md`.
2. Inspect the target repo's local clone to accurately fill in:
   - `repo`, `base_branch`, `local_clone`, `t3_project` (if using T3), `merge_method`
   - `branch_protection`, `require_human_approval`, `auto_merge_on_lgtm`
   - `protected_paths` (e.g., `infra/`, `auth/`, migrations)
   - `preflight_commands` (fast typecheck, lint, unit-test, and E2E/smoke commands; if the repo lacks a linter, typechecker, or smoke suite, flag that to the user using the checklist in `templates/repo.example.md`)
   - `cleanup_commands` (if parallel test DBs/containers need cleanup)
   - Repo-specific conventions & escalation rules (delete the onboarding checklist section from the copied repo config once done so worker context stays lean)
3. Create the GitHub labels:
   ```sh
   ./bin/factory setup-labels <owner/name>
   ```

## 4. Install Skills & Background Schedule
```sh
./bin/factory install-skills
./bin/factory doctor
./bin/factory install-schedule
```
- On **Linux**, this installs `systemd --user` timers (`software-factory-watch.timer` every minute, `software-factory-retro.timer` daily).
- On **macOS**, this installs `launchd` LaunchAgents under `~/Library/LaunchAgents/`.

## 5. Smoke Test
Run `./bin/factory watch --force` and `./bin/factory doctor` and confirm every check is `[OK]`.
