---
name: dx
description: Use where plain text search is blind: change blast radius (`dx impact` / `dx brief`), exact Java bytecode callers and implementers (`dx callers`, `dx implementers`), local and cross-repo dependents (`dx dependents`), affected tests (`dx affected`), compact build/test failure digests (`dx digest`), and branch risk review against git history (`dx insights review`).
---

# Using `dx` where plain text is blind

`dx` answers structural and historical questions from local indexes, compiled bytecode, and git history—giving deterministic blast radius instead of guessing with plain-text grep:

| You want | Command | What it sees that grep misses |
|---|---|---|
| full blast radius of working tree, `<base>..HEAD`, file(s), or symbol | `dx impact` / `dx brief` | changed public signatures, exact callers/implementers, cross-repo dependents, version skew, >=60% hidden git coupling, affected tests |
| daily PR/branch/working-tree risk review | `dx insights review` | touched hotspots, inactive-owner knowledge loss, missing coupled files, semantic blast radius |
| exact callers of a method or implementers of a type (compiled Java, or `--scip` / `--lsp`) | `dx callers`, `dx implementers` | bytecode dispatch, overrides, bridges, and type hierarchies |
| local or linked/imported cross-repo dependents | `dx dependents` | import-resolved and cross-repo downstream consumers |
| tests likely affected by a change | `dx affected` | naming convention + import-resolved test dependents |
| failing tests and repository stack frames from a build log | `dx digest` | exact failures, counts, and enclosing repo members |

Every answer starts with a `#` header stating its precision (`exact`, `import-resolved`, `syntax`, `name-match`, `git`, `detected`, `convention`).

Silent-when-clean hooks (installed by `dx setup --host claude|opencode`): normal reads and clean edits stay silent (`{}`). Hooks intervene only on tree-sitter syntax errors, public signature changes with impacted callers/dependents, strong `>=60%` git change coupling (once per file per session), and allow-listed `mvn`/`gradle`/`pytest` commands (silently rewritten through `dx digest` while preserving raw logs under `.dixit/out/` and exact exit codes); a very large plain `git diff` is saved there and summarized once. Hooks act only while `dx hooks serve` (or `dx mcp --hooks`) is running.
