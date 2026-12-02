# Verify the Real Artifact

Verify every claim by inspecting the real artifact directly: run the command, execute the test, read the actual output, inspect the diff.

- Proxies ("it compiles", file timestamps, dry assumptions, self-reports) do not count as verification.
- Prefer a repeatable command or script whose output the reviewer can see and rerun.
- If a check fails unexpectedly, verify the observation method before blaming the system.

**Litmus test:** Did you directly observe the real behavior/output you are reporting in the PR, or are you inferring it from a proxy?
