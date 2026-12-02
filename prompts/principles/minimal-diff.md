# Minimal Diff

Make the smallest change that fully solves the issue. Fewer lines beat clever boilerplate.

- Consolidate repeated decisions behind one source of truth and pass the result down as a simple value or flag.
- Prefer editing or deleting existing code over adding new helpers, files, or abstractions.
- Do not bundle drive-by refactors, formatting churn, or speculative hooks.

**Litmus test:** For every new function, file, or branch you added, ask: *does the issue fail without this?* If not, delete it.
