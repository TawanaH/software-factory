# Structural Fixes First

When agents repeat the same mistake twice, change the environment so the next agent cannot make it—do not just pile on more prompt text.

Fix each recurring mistake class at the **highest level that works**:
1. **Architecture:** Give state one owner, hide internals so the wrong import fails, replace hand-synced lists with one source of truth, and delete obsolete code an agent might copy.
2. **Types, Lint, or Preflight:** Make bad state fail compilation, linting, or `factory preflight` with an error message naming the right alternative. Prove the check catches a real past mistake.
3. **Behavior Tests:** Add or fix a test that fails if the mistake recurs and survives internal refactors.
4. **Prompt Rules (last resort):** Use prose only for judgment calls that cannot be checked mechanically. Once a structural check prevents the mistake, delete the redundant prompt rule.

**Litmus test:** If a brand-new agent sees only one file and ignores prose rules, will the repo's types, linter, preflight, or tests stop it from repeating this mistake?
