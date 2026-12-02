# Question the Assumption

When two or more fix attempts sharing one assumption fail the same check, stop assuming and test the premise directly.

- Write down the single sentence every failed attempt assumed to be true.
- Run a direct observation (command, log inspection, minimal probe) that would behave differently if that assumption were false.
- Do not write attempt #3 until the assumption has been verified or disproved.

**Litmus test:** Before trying a third fix on a failing test or CI check, have you explicitly written down and tested the assumption that the first two attempts relied on?
