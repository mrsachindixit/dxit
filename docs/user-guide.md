# dx user guide

This guide walks through installing and using `dx` (from the `dxit` project) locally on your own repositories—covering change impact (`dx impact` / `dx brief`), exact bytecode/SCIP/LSP queries, multi-repository linking, build-failure digests, built-in codebase insights (`dx insights` reports and reviews), AI coding tool setup (`dx setup` hooks and slash commands), and the exact technical limits of every command.

`dx` makes no network requests. Everything runs locally on your machine and caches inside `.dixit/` (auto-ignored by git and safe to delete).

---

## 1. Install

### Prerequisites

| Requirement | Used for | Check |
|---|---|---|
| Python 3.12+ & [`uv`](https://docs.astral.sh/uv/) | Installing and running `dx` | `uv --version` |
| `git` | History-based analytics (`insights`, `history`, `hotspots`), change coupling, `--base` diffs, repo root detection | `git --version` |
| JDK (`javap`) *(optional)* | Exact bytecode queries (`dx callers`, `dx implementers`, `dx dependents --classes`, and exact callers inside `dx impact` / `dx insights review`) | `javap -version` |

Without a JDK, every non-bytecode feature works normally and bytecode features print a single clear note.

### Install globally as a CLI tool

```bash
uv tool install git+https://github.com/mrsachindixit/dxit
# or with pipx / pip:
# pipx install git+https://github.com/mrsachindixit/dxit
# pip install git+https://github.com/mrsachindixit/dxit
dx --version
```

The package installs two identical commands, `dx` and `dxit`. Use `dxit` wherever this guide says `dx` if another tool named `dx` is already on your `PATH`.

Or from a local checkout (editable mode picks up local changes automatically):

```bash
uv tool install --editable /path/to/dxit
uv tool update-shell   # only if uv reports its bin folder is not on PATH
```

Inside a checkout you can also run `uv run dx <command>` without installing globally.

---

## 2. Change impact & verification

### `dx impact` and `dx brief`

```bash
dx impact                             # working tree since HEAD
dx impact --base main                 # main..HEAD
dx impact path/to/File.java           # specific file(s)
dx impact Shape.area                  # symbol query (Type or Type.member)
dx brief                              # compact executive summary (trimmed lists)
dx impact --depth 2 --json            # dependents 2 hops deep (max 5), as JSON
dx impact --no-repos                  # skip linked/imported cross-repo checks
dx impact --classes target/classes    # explicit compiled classes or jar (repeatable)
```

`dx impact` combines changed public signatures, exact bytecode callers and implementers (when compiled classes exist), local Java/Python dependents, cross-repo dependents and version skew, missing `>=60%` git coupling, and affected tests—without ever running a build tool.

### `dx changed`, `dx affected`, and `dx digest`

```bash
dx changed                                         # members modified in working tree (all supported languages)
dx affected                                        # tests to run first (convention + import-resolved)
dx affected --coverage target/site/jacoco/jacoco.xml
mvn -q test 2>&1 | dx digest                       # failing tests, messages, repo frames, counts
pytest 2>&1 | dx digest
dx digest --file .dixit/out/build-123.log          # saved log (also prunes old build logs)
dx digest --reports target/surefire-reports        # Surefire or pytest --junitxml reports
```

---

## 3. Exact semantics & dependency queries

```bash
dx callers Class.method                            # exact bytecode call sites (or auto-detected index.scip)
dx callers Class.method --desc "(Ljava/lang/String;)V" --classes app.jar
dx callers Shape.area --scip index.scip            # cross-language exact callers from SCIP
dx callers Shape.area --lsp                        # opt-in read-only local LSP query
dx implementers InterfaceName                      # exact subclasses & implementations (add --direct for direct only)
dx implementers Shape --scip index.scip            # or: --lsp
dx deps path/to/File.java                          # repository files imported + external packages
dx dependents path/to/File.java --depth 2          # files that import this file
dx dependents path/to/File.java --classes          # exact depth-1 bytecode references
```

`dx` resolves exact callers and implementers through a tiered local fallback chain: compiled Java classes (`target/classes`, `build/classes`, `out/production/*`, or `--classes`), opt-in local LSP (`--lsp`, strictly allow-listed servers resolved via absolute `PATH`), local SCIP indexes (`--scip FILE` or auto-detected `index.scip` / `.dixit/index.scip`), and always-on tree-sitter + imports + git. It never invokes `javac`, Maven, or Gradle.

---

## 4. Multiple repositories

When related repositories live side by side on your machine:

```bash
dx link --discover ..                 # discover upstream/downstream siblings from build files
dx link ../other-repo                 # link manually when a repo has no build coordinates
dx link --list                        # show verified links
dx repos                              # list linked/imported repos, freshness, and version skew
dx dependents Core.java --repo all --depth 2
dx def SharedType --repo all
dx refs SharedType.method --repo all
```

Without a local checkout of another repository:

```bash
# In the other repository:
dx export                             # writes .dixit/export/dixit-metadata.json (add --public-only if needed)

# In this repository:
dx import path/to/dixit-metadata.json --as upstream-lib
dx repos
```

See [`docs/multiple-repositories.md`](multiple-repositories.md) for the complete multi-repo walkthrough.

---

## 5. History insights & daily review (`dx insights`)

### Generate the HTML report

```bash
dx insights report                    # writes .dixit/insights.html (lean progressive bundle)
dx insights report --full             # bundles all file-level drill-down data for offline/email sharing
dx insights report --out report.html  # custom output path
dx insights report --repo .           # current checkout only (when dx link checkouts exist)
dx insights report --no-names         # anonymize contributors as stable dev N labels
dx insights report --since 2025-01-01 # limit git history window
dx insights report --no-graph         # skip opening/building writable symbol indexes
```

By default, `dx insights report` writes a fast, progressive HTML report:
- The embedded JSON payload is deterministically gzip-compressed and decoded offline in the browser via native `DecompressionStream("gzip")`.
- Sections render lazily as you scroll, and the opening code graph starts module/package-aggregated.
- Pass `--full` when you want every file-level drill-down detail bundled into one self-contained offline/emailable HTML file.
- Optional `--remote-links` (off by default) attaches sanitized HTTPS file/commit links for recognized git hosts (credentials and tokens stripped; visible badge shown). `--link-base` accepts validated `http`, `https`, `vscode`, or `idea` URLs for editor links.

### Keep caches warm with opt-in git hooks

Instead of an always-on idle daemon, `dx` supports opt-in git hooks (`post-commit`, `post-checkout`, `post-merge`) that spawn a detached, lockfile-guarded background cache refresh:

```bash
dx hooks git-install                  # install opt-in refresh hooks (preserves any existing user hooks)
dx hooks git-status                   # show installed state, lock status, and last refresh duration
dx hooks refresh                      # run an incremental refresh in the foreground (or --background)
dx hooks git-uninstall                # cleanly remove dx-managed blocks/hooks
```

Query-time freshness checks remain authoritative even if git hooks are never installed.

### Daily PR / branch / working-tree risk review

Run `dx insights review` before committing or when reviewing an AI-generated branch:

```bash
dx insights review                                    # working tree since HEAD
dx insights review --base main                        # main..HEAD
dx insights review --base main --html review.html     # also write self-contained offline HTML
dx insights review --json                             # structured JSON
dx insights review --inactive-days 90 --no-names
```

What it checks in one pass:
1. **Touched hotspots & knowledge loss:** ranks touched files against repository change frequency × indentation complexity (indentation depth as a cheap complexity measure) and flags files whose main author has been inactive for `--inactive-days` (default 180).
2. **Missing strongly coupled files (`>=60%` co-change, `>=3` shared commits):** historical co-change partners absent from the diff (marked `hidden` when no import edge connects them).
3. **Semantic blast radius:** changed public signatures, exact bytecode callers/implementers (when compiled classes exist), local & cross-repo downstream dependents, and version skew.
4. **Affected tests:** tests matched by naming convention and import graph.

### Terminal evolutionary views

```bash
dx insights history src/main/java/com/acme/Order.java   # alias: dx history
dx insights hotspots --top 20 --since 2025-01-01        # alias: dx hotspots
dx insights coupling [FILE]                             # >=5 shared commits, >=50% degree
dx insights knowledge [PATH] --inactive-days 180        # main authors & knowledge loss
```

Two coupling thresholds, on purpose: `dx impact`, `dx insights review` and the edit hook warn about a missing partner only at ≥60% co-change with ≥3 shared commits; the `dx insights coupling` list is broader (≥50%, ≥5 shared commits).

---

## 6. Agent host setup, quiet hooks & opt-in MCP

### One-command project setup (`dx setup`)

```bash
dx setup --host claude --dry-run      # preview all changes without writing
dx setup --host claude                # or: opencode | copilot
```

What `dx setup` installs by default:
- **No MCP server** (`dx mcp` is off by default, so idle turns carry no tool definitions; pass `--mcp` to opt in).
- **On-demand slash commands / prompt files** (skip with `--no-skills`):
  - Claude Code: `.claude/commands/dx-impact.md` (`/dx-impact`) and `.claude/commands/dx-brief.md` (`/dx-brief`)
  - OpenCode: `.opencode/commands/dx-impact.md` and `.opencode/commands/dx-brief.md`
  - Copilot CLI: `.github/prompts/dx-impact.prompt.md` and `.github/prompts/dx-brief.prompt.md`
- **Short agent note (`<!-- dx:begin -->`)** merged into `CLAUDE.md` (Claude Code) or `AGENTS.md` (OpenCode and Copilot CLI) so the agent knows `dx` is available without loading MCP schemas (skip with `--no-note`).
- **Silent-when-clean local hooks** for Claude Code (`.claude/settings.local.json`, excluded via `.git/info/exclude`) and OpenCode (`.opencode/plugins/dx-hooks.js`) plus `.dixit/hooks.json` (skip with `--no-hooks`).

**Hooks act only while `dx hooks serve` is running** (keep it open in a spare terminal, or use `dx mcp --hooks`). When it is not running, every tool call passes through unchanged; the note and slash commands still work. Google Antigravity CLI and other tools without a `dx setup` host can still use `dx` through the same `AGENTS.md` note (copy it in by hand).

### Running & inspecting hooks

```bash
dx hooks serve                        # loopback HTTP hook service (127.0.0.1, per-project port & token)
dx hooks show                         # show active settings (never prints the token)
dx hooks install --host claude        # install hooks directly (add --grep to opt in)
dx hooks print --host claude          # preview hook settings without writing
```

Default hook behavior (configured in `.dixit/hooks.json`):
- **Reads and searches pass through:** normal `Read`, shell readers (`cat`/`Get-Content`), and `Grep` are untouched (with `--grep`, grep hits in supported source files also show their enclosing member).
- **`edit_impact: true` (`PostToolUse` `Edit`/`Write`/`MultiEdit`):** silent (`{}`) when clean. Fires only on:
  1. tree-sitter syntax errors (file, line, enclosing member);
  2. changed public signatures that have exact bytecode callers or local/cross-repo dependents;
  3. strong git change coupling (`>=60%` co-change, `>=3` shared commits) for partner files not yet edited (at most once per file per session; resets on compaction).
- **`digest_rewrite: true` (`PreToolUse` `Bash`):** silently rewrites allow-listed `mvn`, `gradle`, and `pytest` commands via `updatedInput` (no deny, no extra turn), saving full output to `.dixit/out/build-*.log` (pruned to 20) and emitting `dx digest --file ...` while preserving the exact exit code. Large plain `git diff` commands are summarized once with the full diff saved under `.dixit/out/`.

### Opt-in MCP server

If you want always-on MCP tools:

```bash
dx setup --host claude --mcp          # or: opencode | copilot
dx mcp --hooks                        # stdio JSON-RPC 2.0 server + loopback hook service in one process
```

`dx mcp` supports three tool profiles:
- `--tools core` (default): `brief`, `callers`, `implementers`, `dependents`, `affected`, `digest`
- `--tools small`: `brief`, `callers`, `implementers`, `digest`
- `--tools all`: adds `impact`, `deps`, `repos`, and the single-file/plumbing commands (`outline`, `slice`, `where`, `at`, `def`, `refs`, `commands`, `modules`, `history`, `hotspots`, `map`)

---

## 7. Single-file & plumbing commands

Still available in the CLI (and opt-in `dx mcp --tools all`) whenever you want direct structural lookups:

```bash
dx outline path/to/File.java          # members with line ranges
dx slice path/to/File.java method     # one member's lines (--doc adds doc comment)
dx at path/to/File.java:120           # enclosing member(s) at line 120
dx where path/to/File.java method     # signature and line range without body
dx def SymbolName                     # cross-file declarations (syntax)
dx refs SymbolName                    # non-comment uses (name-match)
dx map --budget 800                   # most-referenced files first, within a token budget (default 1000)
dx commands                           # detected build/test/lint commands
dx modules                            # workspace modules and edges
dx index [--rebuild]                  # build/refresh symbol indexes up front
dx stats [--since DAYS]               # local call/latency meter (.dixit/stats.jsonl; DXIT_STATS=0 disables)
```

---

## What each command reads, and its limits

This reference records exact precision guarantees, data sources, security boundaries, and known limits.

### Shared behavior & security boundaries

Every answer is plain text with one fact per line and a `#` header. The precision word describes its source: `syntax` (parsed source), `name-match` (identifier spelling), `import-resolved` (package and import declarations without full type checking), `exact` (compiled bytecode, local SCIP index, or opt-in local LSP), `detected` (build/config files), `convention` (project layout convention), or `git` (git history). The origin says `fresh`, `cached`, `refreshed N` (`N` files re-read), or `built` with elapsed time. An incomplete parse returns the parsed facts and marks the answer `partial`.

Paths in answers are repository-relative with `/`; cross-repo rows start with `<repo>:`. Local absolute paths appear only in `dx commands` (`tools:`), `dx export` with an external `--out`, `dx insights report` default output path, `dx link --list`, and error messages. Argument errors are one line (`dx: <message>`) with exit code 1.

`dx` trusts `.dixit/` caches for answers, never for what it executes. Executables are resolved strictly from absolute `PATH` directories (and `JAVA_HOME` / `java.home` for `javap`); executables inside the repository or current directory are never used.

Git runs only through `dxit.common.run_git` with a runtime-enforced read-only subcommand allow-list (`rev-parse`, `ls-files`, `ls-tree`, `log`, `cat-file`, `config`, plus validated in-root `diff` with `--no-ext-diff --no-textconv --no-color` inside hooks). Empty `core.hooksPath`, `protocol.allow=never`, `GIT_NO_LAZY_FETCH=1`, and disabled fsmonitor/bare-repo/optional-locks are enforced on every call. Lookalike `.git` folders and `.git` files pointing inside the repository are rejected. No project build or test tool is ever executed (the only build-tool probe is opt-in `dx commands --versions`, which invokes `<tool> --version` from absolute `PATH`).

### `dx impact`, `dx brief`, and `dx insights review`

- Diffs working tree against `HEAD` (via Python blob-hash comparison, never `git diff`) or `<base>..HEAD` (via allow-listed `git ls-tree` + batched `git cat-file --batch`), or inspects explicit file paths / symbol queries (`Type` or `Type.member`).
- Public/non-private signature change detection compares tree-sitter AST signatures of modified or removed non-private members (skipping `private` in Java/C#/Kotlin—note package-private/internal/protected members are included—`_`-prefixed in Python except `__init__`, unexported lowercase in Go, non-`pub` in Rust; purely added overloads are not flagged as breaking).
- Exact callers and implementers are included automatically when compiled Java classes already exist; otherwise a single note explains how to compile once for exact bytecode callers.
- Strong git coupling flags missing files with `>=60%` co-change and `>=3` shared commits (ignoring commits touching >30 files), deduplicated per missing partner and marked `hidden` when no known import edge connects them.
- `dx insights review` computes touched-file hotspots and inactive-owner knowledge loss from cached `numstat` history without scanning unrelated repository files; `--html` writes a self-contained offline HTML report with zero external requests and full HTML escaping.

### `dx insights` & opt-in git-hook refresh

- Reads cached non-merge `git log --numstat` (up to 20,000 commits or `--since`, incrementally extended along linear `HEAD` ancestors), current source metrics (cached in `insights.<key8>.sqlite` by path, size, nanosecond mtime, and code hash; files >256 KB get estimated line counts only), batched `git cat-file --batch` complexity trends (top 10 hotspots, up to 20 revisions each, cached by blob id), and cached Java/Python graph edges.
- Default `dx insights report` outputs progressive lean HTML (aggregated graph levels, lazy JS section rendering, deterministic gzip+base64 decoded offline via `DecompressionStream`); `--full` bundles all file-level graph edges/nodes into one self-contained offline/emailable file.
- `dx hooks git-install` writes opt-in `post-commit`, `post-checkout`, and `post-merge` hooks (preserving existing user hook scripts via marked blocks) that spawn a detached `dx hooks refresh` process guarded by an exclusive `.dixit/refresh.lock` lockfile. Never modifies `core.hooksPath` (prints a clear note if a custom `core.hooksPath` is configured).

### Java & Python symbol/import indexes

- Java index: `.dixit/index.<key8>.sqlite`; Python index: `.dixit/pyindex.<key8>.sqlite` (built only when `.py` files exist). Files are skipped on refresh when size and mtime are unchanged and mtime is >2 s older than the last refresh; otherwise SHA-256 content hashes decide.
- `deps` and `dependents` are `import-resolved`: Java source rules can miss inherited nested types, `var`-only uses, reflection, and Javadoc; use `dx dependents FILE --classes` for exact depth-1 bytecode references.
- Python `deps`/`dependents` resolve relative imports and absolute imports under package root, repo root, `src/`, or unique repo paths (including `TYPE_CHECKING` blocks), without following `sys.path`, `.pth`, or dynamic imports; `--repo` is Java-only.

### Compiled-class queries (`callers`, `implementers`, `dependents --classes`)

- Uses `javap` on standard build output directories or `--classes` and caches parsed bytecode facts in `.dixit/bytecode.<key8>.sqlite` (or per-user cache when run outside a repository).
- Call sites are classified as `names-target`, `resolves-to-target`, or `may-dispatch` (including compiler-generated bridge methods). Up to 8 overloads are answered automatically; more require `--desc`.
- Not visible in bytecode: reflection, method handles, external callbacks, lambdas/method references implementing an interface (noted on interface targets), inlined compile-time constants, and source modified since the last build.

### Local SCIP indexes & opt-in local LSP (`--scip`, `--lsp`)

- **SCIP (`src/dxit/scip.py`):** pure-Python protobuf wire decoder (no external dependencies, 256 MB cap, strict relative-path sanitization) with SQLite cache `.dixit/scip.<key8>.sqlite`. Auto-detected at `index.scip` or `.dixit/index.scip` when no compiled Java classes exist, or selected explicitly via `--scip FILE`. Compares up to the first 5,000 indexed source file mtimes against `index.scip` (with a >1 s tolerance) and prints a clear staleness note when newer files are found.
- **Opt-in local LSP (`src/dxit/lsp.py`):** runs only when `--lsp` is passed explicitly. Never reads server commands from a repository or `.dixit/`; only a hardcoded allow-list (`basedpyright-langserver`, `pyright-langserver`, `pylsp`, `typescript-language-server`, `gopls`, `rust-analyzer`, `csharp-ls`, `kotlin-language-server`, `jdtls`) resolved through `dxit.common.find_program` (refusing relative `PATH` entries and executables inside the repo or current folder). Speaks read-only JSON-RPC 2.0 over stdio (`initialize`, `didOpen`, `references`, `implementation`, `shutdown`, `exit`) with lazy session reuse and automatic idle-timeout shutdown. Note that external language servers themselves may execute project build scripts or workspace importers (e.g., `rust-analyzer` proc-macros/build scripts or Gradle/Maven import in JVM servers); do not pass `--lsp` on untrusted repositories.

### Exported metadata & linked repositories

- `.dixit/links.json` is HMAC-SHA256 signed with a per-user key; invalid stamps, UNC/`\\?\` paths, home/drive roots, and duplicate names are refused. Indirect links (up to 3 hops) are strictly read-only.
- `dx export` writes format 2 metadata (`.dixit/export/dixit-metadata.json`) with commit, tag, dirty flag, Maven coordinates, definitions, and per-file hashes/imports; `dx import` validates all untrusted metadata on import and every load.

### Hooks, `digest`, `affected`, `changed`, and `mcp`

- Loopback hook service binds to `127.0.0.1` only, requires the project's 48-hex token, loopback `Host` header, and `application/json`. Requests fail open if the service is stopped.
- `digest` heuristically parses Maven Surefire, Gradle, JUnit console, and pytest logs or JUnit XML (`--reports`), falling back to the last 40 lines for unrecognized output; logs read from `.dixit/out/` append a `full log:` pointer and prune older `build-*.log` files beyond 20.
- `affected` combines naming convention and import-resolved test dependents (plus optional JaCoCo XML); it explicitly notes that it is not proof no other test is needed.
- `dx mcp` serves JSON-RPC 2.0 over stdio using the CLI parsers directly; answers over 16,000 characters truncate cleanly at a line boundary.
