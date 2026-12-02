# Fix Root Causes

Fix the fault where it begins, not where its symptom surfaces.

- Reproduce first and trace back to the first wrong decision in the code.
- Ask whether the failing state is legitimate. If it is legitimate, handle it cleanly. If it should never exist, a defensive guard, swallowed error, clamp, or blind retry hides the bug—fix what produced that state instead.
- Fix the pattern across the touched scope, not just one lucky instance.

**Litmus test:** Is the state that triggered the symptom legitimate? If not, your guard is hiding a bug—trace upstream.
