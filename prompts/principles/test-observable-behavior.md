# Test Observable Behavior

A test claims what users of the code can observe through its public interface: return values, error types callers branch on, persisted state, and calls to external systems. Private helpers and internal call order are implementation details.

- Drive code through its public interface with concrete inputs and expected values derived from the requirement, not computed by the code under test.
- Pair "this should not happen" cases with a test where it does happen.
- Never weaken, skip, or delete an existing test to make CI pass.

**Litmus test:** Judge every test against two imagined edits:
1. *Break the intended behavior* — if the test still passes, fix or delete it.
2. *Refactor internals while preserving behavior* — if the test fails, it is pinned to implementation details.
