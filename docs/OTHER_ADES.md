# Using Other ADEs & Orchestrators

Because the watcher, dispatcher, preflight gate, and scheduler are completely ADE-agnostic, you can run `software-factory` without T3 Code by changing `"driver"` in `~/.config/software-factory/config.json`.

---

## Option 1: Claude Code CLI (`claude-cli`)
Ideal for headless Linux servers or users who only use `claude` in the terminal.

```json
{
  "driver": "claude-cli",
  "models": {
    "worker": { "model": "claude-sonnet-5-5" },
    "worker_complex": { "model": "claude-opus-5-5" },
    "reviewer": { "model": "claude-sonnet-5-5" },
    "retro": { "model": "claude-haiku-5-5" }
  }
}
```
- `factory` creates and cleans up isolated git worktrees under `~/.local/state/software-factory/worktrees/`.
- Worker logs are written to `~/.local/state/software-factory/logs/`.
- Each repo config must set `local_clone`.

---

## Option 2: OpenAI Codex CLI (`codex-cli`)
```json
{
  "driver": "codex-cli",
  "models": {
    "worker": { "model": "gpt-5.4" },
    "worker_complex": { "model": "gpt-5.4" },
    "reviewer": { "model": "gpt-5.4" },
    "retro": { "model": "gpt-5.4-mini" }
  }
}
```

---

## Option 3: Bring Your Own ADE (`command`)
Plug in **any** coding agent or ADE (OpenCode, Cursor CLI, Gemini CLI, custom wrapper) by setting `"driver": "command"` and configuring shell hooks in `driver_options`:

```json
{
  "driver": "command",
  "driver_options": {
    "check_cmd": "command -v opencode >/dev/null",
    "launch_cmd": "nohup opencode run --model \"$FACTORY_MODEL\" \"$(cat \"$FACTORY_PROMPT_FILE\")\" > \"$FACTORY_WORKTREE/.factory.log\" 2>&1 &",
    "send_cmd": "nohup opencode run --model \"$FACTORY_MODEL\" \"$(cat \"$FACTORY_PROMPT_FILE\")\" >> \"$FACTORY_WORKTREE/.factory.log\" 2>&1 &",
    "one_shot_cmd": "opencode run --model \"$FACTORY_MODEL\" \"$(cat \"$FACTORY_PROMPT_FILE\")\""
  }
}
```

### Environment Variables Passed to Custom Hooks
| Variable | Meaning |
|---|---|
| `FACTORY_TITLE` | Worker title (`factory owner/repo#N`) |
| `FACTORY_WORKTREE` | Path to the isolated git worktree |
| `FACTORY_PROMPT_FILE` | Path to a file containing the full prompt |
| `FACTORY_PROVIDER` | Configured provider slug |
| `FACTORY_MODEL` | Configured model slug |
| `FACTORY_REPO` | `owner/name` |
| `FACTORY_ISSUE` | Issue number |
| `FACTORY_START` | Base branch |
| `FACTORY_BRANCH` | Worker branch (`factory/issue-<N>`) |
| `FACTORY_SCHEMA_FILE` | Path to JSON schema (when running `one_shot_cmd` for review) |
