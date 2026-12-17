# src/

The `dx` tool: the package `dxit` (`src/dxit/`, one module per command in `commands/`).
For people who change the tool; to use it, read `docs/user-guide.md`.
Rules: git only through `dxit.common.run_git` (a read-only allow-list), no build tool is ever run, no new dependency without discussion.
The benchmark in `bench/` records a hash of this folder with each set of runs, so a change here is a change of what was measured.
