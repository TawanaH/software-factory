# Delete Before Adding

When evolving code, remove dead weight first, then build on the simpler base.

- Delete obsolete paths, unused flags, redundant validators, and dead references before adding new behavior.
- Cut down to the minimum before polishing.
- Design for observed usage, not hypothetical future callers.
- When a file, doc, or helper adds no novel value, delete it instead of leaving a stub.

**Litmus test:** Is the surface area of the module smaller or no larger than before you started, relative to the capability added?
