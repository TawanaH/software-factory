# Illegal States Unrepresentable

Use the type system so invalid combinations, mismatched primitives, and unhandled cases fail at compile or parse time rather than at runtime.

- Use discriminated unions, enums, or explicit state types instead of bags of optional booleans that can contradict each other.
- Give distinct domain meanings distinct types when two primitives could be swapped by mistake (e.g., `issue_id` vs. `pr_number`, raw string vs. parsed URL).
- Handle all variants exhaustively instead of falling through to silent defaults.
- When an authoritative schema exists, derive or validate types directly from it rather than duplicating shapes by hand.

**Litmus test:** Can a caller construct a nonsense state (like `status="merged"` with `merged_at=None`) and have it type-check? If yes, tighten the type.
