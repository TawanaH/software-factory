# No Legacy Shims

When changing an internal API with no external consumers, migrate callers and delete the old API in the same PR.

- Do not leave behind backwards-compatibility wrappers, dual-format parsers, or deprecated aliases for internal code.
- Update tests to assert the new contract and delete tests that only pin pre-refactor internals.
- Preserve compatibility shims only when external users, persisted data, or a staged rollout explicitly require them.

**Litmus test:** Are there two ways to do the same internal thing after your PR? If yes, finish the migration and delete the old path.
