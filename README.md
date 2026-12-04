# software-factory

Turn well-scoped GitHub issues into **minimal, reviewed, CI-passing pull requests** while you stay focused on product direction, architecture, and high-stakes decisions.

You write an issue and label it `factory`. The factory builds it in an isolated worktree, runs deterministic security & anti-slop checks, puts it through an independent minimalist code review, gets CI green, and opens a tight PR with a 10-second risk scorecard. Comment `LGTM`—or opt in with `factory:auto-merge`—and the factory merges, rebases stacked PRs, runs any post-merge hooks, and cleans up.

---

## Architecture

```
GitHub Issues & PRs
       │  (adaptive daemon: 5s active / 30s idle, batched GraphQL)
       ▼
┌─────────────────────────────────────────┐
│  Watcher + Dispatcher  (0 LLM tokens!)  │  Python stdlib CLI (`bin/factory`)
│  - GraphQL fingerprint change detection │  - Self-heals desyncs, conflicts & CI
│  - Fair-share round-robin + urgent lane │  - Merges on LGTM / opt-in auto-merge
│  - Slash commands (/rebase /escalate…)  │  - Runs post-merge hooks & archives
└────────────────────┬────────────────────┘
                     │  Pluggable ADE Driver
                     │  (T3 Code first-class | claude-cli | codex-cli | custom)
                     ▼
┌─────────────────────────────────────────┐
│  Isolated Worker (1 worktree / issue)   │
│  1. Build minimal diff + tests          │
│  2. `factory preflight` (0 tokens)      │  ← secrets, stubs, test skips, risk score
│  3. `factory review` (fresh/cross-model)│  ← minimalist critic, JSON verdict, <=2 loops
│  4. Open PR with Evidence Package + CI  │
└─────────────────────────────────────────┘
                     │
       ┌─────────────┴─────────────┐
       ▼                           ▼
┌──────────────────────┐   ┌───────────────────────────────┐
│ Live Mission Control │   │ Daily Self-Improving Retro    │
│ `factory dashboard`  │   │ (0 tokens on quiet days)      │
│ 15s live web UI      │   │ Cycle times, autonomy rate &  │
│ (localhost/tailscale)│   │ mechanical-first rule pruning │
└──────────────────────┘   └───────────────────────────────┘
```

---

## Why This Design?

- **Zero tokens wasted on plumbing:** Watching, dispatching, self-healing, merging, cleaning up, live Mission Control, and webhook alerts are pure Python stdlib (no `npm install`, no `pip install`).
- **Self-healing by default:** Automatically reconciles desynced labels, detects crashed workers early, rebases conflicting PRs, retries late CI failures (hard-capped at 2 auto-heals), and remembers sticky `LGTM`s across clean rebases.
- **Minimal PRs, hardened preflight:** Workers apply 15 engineering principles (`prompts/principles/`), pass a 0-token preflight gate (secret leak blocker, stub/AI-attribution blocker, test-skip & deleted-test guard, 10-second `LOW`/`MEDIUM`/`HIGH` risk scorecard, repo checks), and clear a fresh-context/cross-model reviewer.
- **Quota-smart model tiering:** Defaults to `worker` (e.g., Sonnet), upgrades to `worker_complex` (e.g., Opus) on `factory:complex`, `/escalate`, or automatic retry escalation, and offloads review/retro/drafting to a cheaper or second-provider model.
- **Live Mission Control UI:** Runs automatically alongside the factory (`systemd` / `launchd`), binding to `127.0.0.1` or `tailscale` (tailnet-only). On-demand caching means 0 GitHub API calls when no tab is open.
- **Safe across personal & work machines:** Private repo configs live in `~/.config/software-factory/`—never committed to this repo.
- **Stays current on its own:** Every 15 minutes `factory self-update` fetches `main`, runs the test suite on the new commit in a throwaway worktree, and fast-forwards the checkout only if it passes. It then re-applies the schedule and runs `doctor`, retrying those two each run until they succeed. Failing tests leave the checkout as it was and raise one desktop notification per broken commit; other failures notify on every run until fixed. Set `self_update.gh_user` when the factory repo is private under a different `gh` account than the one the factory works as.

---

## Labels & Slash Commands

| Label | Set by | Meaning |
|---|---|---|
| `factory` | you | Queue this issue |
| `factory:urgent` | you (optional) | Jump ahead of normal queue across all repos |
| `factory:complex` | you (optional) | Use `worker_complex` model for this issue |
| `factory:auto-merge` | you (optional) | Auto-merge once preflight, clean review, CI, and safety gates pass |
| `factory:in-progress` | dispatcher | A worker is actively building, healing, or handling feedback |
| `factory:pr-open` | dispatcher | PR passed preflight, minimalist review, and CI—ready for you |
| `factory:blocked` | worker / dispatcher | Needs your decision. Reply on the issue to resume |

**GitHub comment slash commands** (from trusted authors on any issue or PR):
- `/rebase` — rebase PR onto latest base branch and re-run preflight + CI
- `/escalate` (or `/opus`) — upgrade worker to `worker_complex` and resume
- `/retry` — wake a stalled/blocked worker or retry failed work
- `/pause` — pause work into `factory:blocked`
- `/cancel` — remove factory labels, clean worktree, and archive threads
- `/split` — break an oversized issue into `blocked_by`-linked sub-issues

---

## Quickstart

**Requirements:** Python 3.10+, `git`, `gh` (signed in), and your ADE ([T3 Code](docs/T3_CODE.md) recommended, or [Claude CLI / Codex CLI / custom](docs/OTHER_ADES.md)).

```sh
git clone <this-repo> software-factory
cd software-factory

# 1. Initialize private config in ~/.config/software-factory/
./bin/factory init --preset claude-gemini   # or: --preset claude-only

# 2. Onboard a repo (auto-detects branch, test/lint commands, protected dirs & creates labels)
./bin/factory onboard owner/my-repo --path ~/Dev/my-repo

# 3. Verify setup and enable watcher + daily retro + live Mission Control UI
./bin/factory doctor
./bin/factory install-schedule
```

---

## CLI Reference

| Command | What it does |
|---|---|
| `factory init [--preset claude-only\|claude-gemini]` | Scaffold `~/.config/software-factory/` |
| `factory onboard <owner/repo> [--path <dir>]` | Auto-detect toolchain, write repo config, and create labels |
| `factory queue "<request>" --repo <repo>` | Draft a codebase-grounded GitHub issue via `retro_model` |
| `factory setup-labels <owner/repo>` | Create/update all 7 factory labels on a repo |
| `factory doctor [--fix]` | Verify environment (and `--fix` missing labels, orphan worktrees, stale threads) |
| `factory install-schedule` / `uninstall-schedule` | Install/remove watcher timer, daily retro timer, self-update timer, and live dashboard service |
| `factory self-update` | Fast-forward this checkout to the latest `main` if its tests pass, then re-apply the schedule and run `doctor` |
| `factory watch [--daemon] [--force]` | Run zero-token change-detection + dispatch (one-shot or adaptive daemon) |
| `factory dispatch` | Run the deterministic orchestrator directly |
| `factory status [--watch] [--offline]` | Live multi-repo terminal board and telemetry |
| `factory dashboard [--serve --bind tailscale] [--html]` | Serve live auto-refreshing UI or export static HTML snapshot |
| `factory preflight --repo <name> --base <branch>` | Run 0-token security, anti-slop, test-integrity & risk gate |
| `factory review --repo <name> --issue <N> --base <branch>` | Run independent fresh-context / cross-model review |
| `factory retro [--days 1] [--dry-run] [--open-issue]` | Run daily self-improving retro (0 tokens on quiet days) |
| `factory principles [slug]` | List built-in engineering principles or print one in full |

---

## Tests

```sh
PYTHONPATH=src python3 -m unittest discover -s tests -v
```
