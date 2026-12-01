# owner/name

Copy this file to `factory/repos/<name>.md`, change the heading to the repo's `owner/name`, and fill in each section. Workers read it on top of `factory/rules.md`, so only write what's specific to this repo. Delete any section that doesn't apply.

- Base branch: `main`. PRs target `main` unless the issue sets a `Base:` branch.
- Local clone: `/path/to/clone`
- T3 project: `<T3 project id, from t3_project_list>`
- Merge method: `merge`. One of `merge`, `squash` or `rebase`, used when you comment LGTM.
- Needs another reviewer: changes under `infra/` are reviewed by <name>, so an LGTM doesn't merge them.

## Naming
- Product and service names to use, and any to avoid.

## Code
- Language and versions, frameworks, and patterns to follow or avoid.
- What belongs in the repo and what doesn't.
- Commands or systems workers must never run or touch, such as production databases or cloud CLIs.

## Setup and tests
Commands to set up the project and run its tests from a fresh clone. Workers may run in parallel, so give each one its own resources (databases, ports) named after its issue number `<N>`.

```sh
# setup
# run the tests
```

- Run only the suites your change touches. CI runs everything.
- How to clean up afterwards, such as dropping databases or stopping containers.

## Pull requests
- Description headings and length.
- Anything a PR must call out, such as changes that need another reviewer or a manual deploy.
