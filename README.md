# software-factory

Turn well-scoped GitHub issues into **minimal, reviewed, CI-passing pull requests** while you stay focused on product direction, architecture, and high-stakes decisions.

You write an issue and label it `factory`. The factory builds it in an isolated worktree, runs deterministic anti-slop checks, puts it through an independent minimalist code review, gets CI green, and opens a tight PR with an evidence receipt. You review once and comment `LGTM`—the factory merges, rebases stacked PRs, and cleans up.

---

## Architecture

```
GitHub Issues & PRs
       │  (1-min OS timer: systemd on Linux / launchd on macOS)
       ▼
┌─────────────────────────────────────────┐
│  Watcher + Dispatcher  (0 LLM tokens!)  │  Python stdlib CLI (`bin/factory`)
│  - GraphQL fingerprint change detection │  - Merges on LGTM & cleans worktrees
│  - Enforces max_workers & dependencies  │  - Retargets & rebases stacked PRs
│  - Routes replies & PR review comments  │  - Logs JSONL telemetry for retro
└────────────────────┬────────────────────┘
                     │  Pluggable ADE Driver
                     │  (T3 Code first-class | claude-cli | codex-cli | custom)
                     ▼
┌─────────────────────────────────────────┐
│  Isolated Worker (1 worktree / issue)   │
│  1. Build minimal diff + tests          │
│  2. `factory preflight` (0 tokens)      │  ← lint/tests, diff budget, anti-stub
│  3. `factory review` (fresh/cross-model)│  ← minimalist critic, JSON verdict, <=2 loops
│  4. Open PR with Evidence Package + CI  │
└─────────────────────────────────────────┘
                     │
                     ▼  (Daily timer; 0 tokens on quiet days)
┌─────────────────────────────────────────┐
│  Daily Self-Improving Retro             │  Reads JSONL telemetry + human PR comments
│  - Repo-local suggestions (private)     │  Enforces mechanical-first & anti-bloat rules
│  - Sanitized factory proposals (gated)  │  Never auto-merges changes to itself
└─────────────────────────────────────────┘
```

---

## Why This Design?

- **Zero tokens wasted on plumbing:** Watching, dispatching, merging, cleaning up, and retargeting chains are deterministic Python (stdlib only—no `npm install`, no `pip install`).
- **Minimal PRs, no AI slop:** Workers automatically apply 15 built-in engineering principles (`prompts/principles/`) via progressive disclosure, pass a mechanical preflight gate (diff budget, stub & AI-attribution blocker, lint/type suppression detector, repo checks), and clear a fresh-context/cross-model minimalist reviewer that audits code bloat, comments, tests, and plain prose before you see the PR.
- **Quota-smart model tiering:** Default to a mid-tier worker (`Sonnet`), opt in to a stronger model (`Opus`) only on `factory:complex` issues, and optionally offload independent review to a second provider (e.g., Gemini on Google AI Pro) to break model monoculture and stretch a single Claude plan.
- **Safe across personal & work machines:** Private repo configs and machine-specific model profiles live in `~/.config/software-factory/`—never committed to this repo. Pull updates cleanly at work or home with zero conflicts or leaks. The repo template (`templates/repo.example.md`) also includes a checklist for making any repo factory-ready (strict typechecking, fast linters, behavioral tests, and E2E/smoke suites).
- **Cross-platform & ADE-agnostic:** Runs on **macOS** (`launchd`) and **Linux** (`systemd --user`), with **[T3 Code](docs/T3_CODE.md)** as a first-class runtime plus built-in drivers for **Claude Code CLI**, **Codex CLI**, and **any custom ADE** ([docs/OTHER_ADES.md](docs/OTHER_ADES.md)).
- **Self-improving without rule bloat:** A daily retro inspects only days with activity, fixes recurring mistake classes at the highest structural level (Architecture → Types/Lint/Preflight → Tests → Prompt Rules last), prunes obsolete rules, and keeps private repo notes strictly separate from sanitized factory proposals.

---

## Labels & Workflow

| Label | Set by | Meaning |
|---|---|---|
| `factory` | you | Queue this issue |
| `factory:complex` | you (optional) | Use the stronger `worker_complex` model for this issue |
| `factory:in-progress` | dispatcher | A worker is actively building, fixing feedback, or rebasing |
| `factory:pr-open` | worker | PR passed preflight, minimalist review, and CI—ready for you |
| `factory:blocked` | worker / dispatcher | Needs your decision (money, outward-facing, ambiguity). Reply on the issue to resume |

- **Author-only trust boundary:** Only issues authored by your authenticated `gh` user are worked.
- **`🏭` marker:** Every comment posted by the factory starts with `🏭` so it distinguishes its own comments from yours on the same account.
- **Stacked PR chains:** Parent issues aren't worked—label their sub-issues. Linking sub-issues with GitHub's `blocked_by` stacks their PRs automatically. When a parent PR squash-merges, the dispatcher retargets the child PR and wakes its worker to rebase cleanly.
- **`Base: <branch>`:** Put `Base: <branch>` on its own line in an issue body to target a non-default branch.
- **Review & Merge:** Comment on the PR to get one surgical commit per comment (`🏭 Fixed in <hash>`), or comment `LGTM` to merge once CI is green.

---

## Quickstart

### Option A: Let Your Coding Agent Set It Up
Clone this repo and tell your agent:
> "Read `skills/factory-setup/SKILL.md` and set up `software-factory` for `<owner/repo>`."

### Option B: Manual Setup (2 minutes)
**Requirements:** Python 3.10+, `git`, `gh` (signed in), and your ADE ([T3 Code](docs/T3_CODE.md) recommended, or [Claude CLI / Codex CLI / custom](docs/OTHER_ADES.md)).

```sh
git clone <this-repo> software-factory
cd software-factory

# 1. Scaffold private config in ~/.config/software-factory/
./bin/factory init --preset claude-only    # or: --preset claude-gemini

# 2. Configure your first repo (outside git!)
cp ~/.config/software-factory/repos/example.example.md \
   ~/.config/software-factory/repos/my-repo.md
# Edit my-repo.md (repo, local_clone, preflight_commands, protected_paths, etc.)

# 3. Create GitHub labels on the target repo
./bin/factory setup-labels owner/my-repo

# 4. Install issue-writing & setup skills (optional)
./bin/factory install-skills

# 5. Verify everything and enable the background schedule (macOS launchd / Linux systemd)
./bin/factory doctor
./bin/factory install-schedule
```

---

## CLI Reference

| Command | What it does |
|---|---|
| `factory init [--preset claude-only\|claude-gemini]` | Scaffold `~/.config/software-factory/` |
| `factory setup-labels <owner/repo>` | Create/update the 5 factory labels on a repo |
| `factory doctor` | Verify tools, `gh` auth, config, repos, ADE driver, and scheduler |
| `factory install-schedule` / `uninstall-schedule` | Install/remove 1-min watcher + daily retro (`launchd` / `systemd`) |
| `factory watch [--force]` | Run one zero-token change-detection + dispatch pass |
| `factory dispatch` | Run the deterministic 6-step orchestrator directly |
| `factory preflight --repo <name> --base <branch>` | Run deterministic anti-slop diff audit & repo checks |
| `factory review --repo <name> --issue <N> --base <branch>` | Run independent fresh-context / cross-model review |
| `factory retro [--days 1] [--dry-run] [--open-issue]` | Run the daily self-improving retro (0 tokens on quiet days) |
| `factory status [--days 7]` | Show active config and recent first-pass LGTM telemetry |
| `factory principles [slug]` | List built-in engineering principles or print one in full |

---

## Tests

```sh
python3 -m unittest discover -s tests -v
```
