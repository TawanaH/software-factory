# Idempotent Operations

Design automation, syncs, migrations, and retried commands so running them twice converges on the same clean end state.

- Check current state or use atomic upserts (`--force`, create-if-missing, compare-and-swap like `--match-head-commit`) instead of assuming a clean slate.
- Avoid partial side effects on failure: roll back or leave state retryable.
- Never let a retry duplicate comments, PRs, branches, records, or charges.

**Litmus test:** If this operation crashes halfway through and runs again 60 seconds later, does it recover cleanly without duplicating work or corrupting state?
