# Flat & Traceable Code

Minimize the work a reader must do to trace code across two axes: call depth and mutable state.

- Collapse pass-through layers: one-caller wrappers, adapters with no second implementation, and methods that only forward arguments. Inline them.
- Shrink state scope: prefer return values over mutations, locals over object fields, fields over module state, and module state over globals. Derive values instead of keeping copies in sync.
- Enforce an invariant once at the entry point, not redundantly in every consumer.

**Litmus test:** Can a new reader answer *"where does X come from?"* and *"what can change X?"* in under 30 seconds? If not, cut layers or cut state.
