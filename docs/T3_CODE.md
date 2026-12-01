# Setting Up T3 Code for software-factory

[T3 Code](https://t3.codes) is the first-class ADE runtime for `software-factory`. It gives you a clean UI to inspect live worker threads, isolated git worktrees, and cross-provider models (Claude, Gemini, Codex) from one place—on both **macOS** and **Linux** (desktop or headless server).

---

## 1. Install T3 Code & CLI
1. Install T3 Code from [t3.codes](https://t3.codes) and ensure the `t3` CLI is in your `PATH`:
   ```sh
   which t3 && t3 --version
   ```
   (If you installed the desktop app, run `t3 install` or add `~/.local/bin` to your `PATH`.)

2. Start T3 Code in one of two modes:
   - **Desktop (macOS / Linux):** Open the T3 Code desktop app. The watcher automatically stays quiet while T3 Code is closed.
   - **Headless server (Linux home server / always-on Mac):** Run T3 as a background service:
     ```sh
     t3 up
     # or foreground in a supervisor:
     t3 serve
     ```

## 2. Connect Your Model Providers
In T3 Code settings, sign in to the provider(s) you plan to use:
- **Single Claude subscription (Pro or Team):** enable the Claude Code provider (`claudeAgent`).
- **Dual subscription (Claude + Google AI Pro):** enable both `claudeAgent` and Google/Antigravity (`antigravity`) so Claude builds and Gemini independently reviews.

Check exact provider instance IDs, model slugs, and options available on your machine, then update `~/.config/software-factory/config.json`:
```json
"models": {
  "worker": {
    "provider": "claudeAgent",
    "model": "claude-sonnet-5-5",
    "options": { "effort": "medium" }
  },
  "worker_complex": {
    "provider": "claudeAgent",
    "model": "claude-opus-5-5",
    "options": { "effort": "medium" }
  },
  "reviewer": {
    "provider": "antigravity",
    "model": "gemini-4-neon",
    "options": { "thought_level": "high" }
  },
  "retro": {
    "provider": "claudeAgent",
    "model": "claude-haiku-5-5",
    "options": { "effort": "high" }
  }
}
```

## 3. Register Your Projects in T3 Code
Register each target repository (and `software-factory` itself) in T3 Code:
```sh
t3 project add /path/to/software-factory
t3 project add /path/to/your-repo
```
Then set `local_clone` (and optionally `t3_project` if you prefer passing the project ID instead of the folder path) in `~/.config/software-factory/repos/<name>.md`.

## 4. Verify & Enable the Watcher
```sh
./bin/factory doctor
./bin/factory install-schedule
```
- The **watcher** and **dispatcher** run deterministically in Python (**0 LLM tokens**) and call `t3 thread start` / `t3 thread send` only when there is actual work for a worker or reviewer.
- You do **not** need a T3 scheduled task for the dispatcher anymore—your OS scheduler (`launchd` on macOS, `systemd --user` on Linux) handles both the 1-minute watcher and the daily retro.
