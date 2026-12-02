# Self-Explaining Code (Comment Audit)

Comments exist to capture constraints that code cannot express—never to narrate code or excuse messy workarounds.

**Strict keep-list** (everything else should be deleted):
1. Legal or license headers.
2. Public API doc comments defining an external contract.
3. Non-obvious behavior forced by an external dependency, OS, vendor, or protocol you cannot reshape.
4. Issue, bug, or RFC links explaining a constraint code cannot express.
5. Style-only formatter/linter ignores (e.g., `prettier-ignore`).

**Action rules:**
- Delete narrating comments, section banners, and commented-out code.
- If a comment explains a surprise or workaround in *your own code* (`IMPORTANT`, `do not remove`, `hack`), do not polish the comment—reshape, rename, type, or test the code so the comment is unnecessary.
- Never silence correctness or safety warnings with `@ts-ignore`, `@ts-expect-error`, `eslint-disable`, `# type: ignore`, `# noqa`, or `#[allow(...)]`; fix the underlying issue instead.

**Litmus test:** For every comment or suppression in the diff, which of the 5 keep-list items justifies it? If none, delete the comment or reshape the code.
