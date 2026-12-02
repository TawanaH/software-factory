# Validate at Boundaries

Concentrate parsing, type narrowing, and error handling where untrusted data enters the system (CLI args, config files, HTTP/webhooks, external APIs, database rows).

- Parse raw external payloads into typed domain values once at the boundary.
- Inside the boundary, trust internal types: no redundant null checks, re-validation, or defensive fallbacks for impossible states.
- Keep transport and framework objects at the outer shell; put business logic in pure functions the shell calls.

**Litmus test:** Ask two questions: *Is this data crossing a system boundary right now?* If not, the validation is redundant. *Can this logic be a pure function the shell simply calls?* If yes, extract it.
