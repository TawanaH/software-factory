# One Source of Truth

Encode repeated domain rules, state transitions, and mappings in one structure instead of scattering conditionals across files.

- Replace duplicated `if/elif` chains and parallel lists with a single table, registry, enum, or state machine.
- Derive secondary views (labels, CLI options, docs, validation lists) from the primary definition rather than hand-syncing them.

**Litmus test:** If a new state, label, or channel is added tomorrow, how many files need parallel edits? Aim for one.
