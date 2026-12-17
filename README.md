<h1><img src="docs/images/dxit-wordmark.svg" alt="dx(it)" height="56"></h1>

**Local codebase intelligence for AI coding tools—and the developers who use them.**

AI coding tools (Claude Code, OpenCode, Copilot CLI) need a lot of information about your code before they can change it safely: what calls this method, what implements this interface, which other repositories depend on this file, which files usually change together, which tests to run, and why the build failed. Today they gather it with `grep`, file reads, and raw build logs, which cannot tell overloads apart, do not follow inheritance or other repositories, and do not see git history.

`dx` answers those questions directly, from a local index of your code, compiled classes, build files, and git history. Every answer starts with a `#` header that says how far to trust it (`exact`, `import-resolved`, `syntax`, `name-match`, `git`, `detected`, `convention`). It also builds a self-contained, shareable offline HTML report ([`dx insights report`](#dx-insights-report-visual-interactive-codebase-map-one-offline-html-file)) that lets you visually inspect hotspots, code age, complexity trends, dependency graphs, hidden git coupling, ownership and bus factor, and multi-repo version skew across your repositories. Everything runs on your laptop: no remote server, no cloud, no account.

In [live benchmarks across 15 models from 8 makers](#benchmarks-ai-coding-tools-with-and-without-dx) (identical prompts, never mentioning `dx`), `dx` lowered cost or tokens on **13/15 models** (median **14% lower**, up to **68% cheaper** / **42% fewer tokens**), raised accuracy on **11/15** (reaching **90%–99%**), and ran faster on **9/15** (up to **47% faster**).

```bash
uv tool install git+https://github.com/mrsachindixit/dxit     # Python 3.12+ (or: pipx / pip install git+...)
dx impact --base main                                          # what this branch breaks, and which tests to run
dx insights report                                             # self-contained visual HTML report of your repo(s)
dx setup --host claude                                         # give Claude Code (or opencode | copilot) access to dx
```

The package installs two identical commands, `dx` and `dxit`; use `dxit` if another tool named `dx` is already on your `PATH`.

| What the agent needs to know | Commands |
|---|---|
| [What does this edit break?](#1-change-impact-what-does-this-edit-break) | `dx impact`, `dx brief`, `dx changed`, `dx affected` |
| [Who exactly calls or implements this?](#2-exact-callers-and-implementers-where-grep-guesses) | `dx callers`, `dx implementers`, `dx deps`, `dx dependents` |
| [Which other repositories depend on it?](#3-other-repositories-that-depend-on-this-code) | `dx link`, `dx repos`, `dx dependents --repo all`, `dx export` / `dx import` |
| [Why did the build fail?](#4-why-the-build-failed-in-five-lines) | `dx digest` |
| [What does the history of this code say?](#built-in-codebase-insights-from-git-history) | `dx insights report`, `dx insights review`, `dx hotspots`, `dx insights coupling`, `dx insights knowledge` |

---

## What `dx` tells an AI coding tool

### 1. Change impact: what does this edit break?

Every change a developer makes starts with the same question—*what else does this touch?*—and ends with another—*what do I need to re-test?* Text search answers neither well: a search for the changed name misses callers reached through an interface, files in other repositories, and files that have nothing in common with the edit except that they always change with it. `dx` answers the whole question in one call, deterministically, from data that is already on your disk: parsed source, existing compiled classes, build files, and git history. It never runs a build.

#### `dx impact` — the full blast radius of a change, in one call

- **What it does:** for the working tree (default), a branch (`--base main`), given files, or a symbol (`Type` / `Type.member`), it reports changed non-private signatures, exact callers and implementers, local dependents (`--depth 1..5`), cross-repo dependents and version skew, files that changed together with these in git (≥60% of the time, ≥3 shared commits) but are missing from this change, and the tests to run.
- **Instead of:** a grep for the changed name, a read of every hit, and a guess at the tests. Text search finds the name, not the overload; it does not automatically discover linked repositories or trace cross-repo dependents, and it has no idea that `tests/test_impact.py` or `docs/user-guide.md` usually changes in the same commit.
- **Switches:** `--base REF` · `--depth N` · `--classes PATH` / `--scip FILE` / `--lsp` (exact sources) · `--no-repos` · `--json`.

<img src="docs/images/out-impact.svg" alt="dx impact output: one changed signature, six local dependents, six files that usually change with it but are missing, and the test to run." width="880">

#### `dx brief` — the same answer, trimmed for an agent's context

- **What it does:** runs the same engine as `dx impact` and trims long lists, so the answer fits in a prompt. The `/dx-impact` and `/dx-brief` slash commands that `dx setup` installs call these two.
- **Instead of:** pasting long diffs or file lists into the conversation.

#### `dx changed` — the members you actually touched

- **What it does:** lists the methods, functions, and types whose lines changed since `HEAD`, with their line ranges, in every supported language. It compares file contents itself (no `git diff`).
- **Instead of:** reading a full diff to work out which functions changed.

<img src="docs/images/out-changed.svg" alt="dx changed output: one changed function with its new signature and line range." width="880">

#### `dx affected` — the tests to run first

- **What it does:** picks test files named after a changed class or module and test files that import it (Java and Python). With `--coverage jacoco.xml` it also says which changed lines no test covers. It says plainly that this is not proof no other test is needed.
- **Instead of:** running the whole suite, or guessing.

<img src="docs/images/out-affected.svg" alt="dx affected output: the one test file to run for this change." width="580">

---

### 2. Exact callers and implementers, where grep guesses

Before an agent changes a method's signature or behavior it must find every caller; before it changes an interface it must find every implementer. `grep` finds the *name*, so it returns the wrong overload, unrelated classes that happen to have a method of the same name, and comments—and it misses calls through a supertype, implementers two levels down, and code that only uses a type through `var`. `dx` answers from the strongest source available, best first: compiled Java bytecode (`javap` from an installed JDK, no daemon), an installed language server (`--lsp`, opt-in, read-only), a local SCIP index (`index.scip` / `--scip`), and finally tree-sitter plus imports, which works on any supported source tree. The `#` header tells the agent which one answered.

#### `dx callers` — every call site of one method, and how it is reached

- **What it does:** lists each calling method with its file and line, and says how the call reaches the target: `names-target` (calls it directly), `resolves-to-target via …` (calls it through a subclass), or `may-dispatch` (calls a supertype method that may land here).
- **Instead of:** `grep "selectFirst("`, which also matches the other overloads, every same-named method, and comments.
- **Switches:** `--desc "(Ljava/lang/String;)…"` picks one overload · `--classes DIR|JAR` · `--scip FILE` · `--lsp`.

<img src="docs/images/out-callers.svg" alt="dx callers output: two exact call sites of one overload, one direct and one through a subclass." width="880">

#### `dx implementers` — every class behind an interface or base class

- **What it does:** lists direct and indirect subclasses and implementations, with the chain (`via …`) for indirect ones. `--direct` limits it to direct ones.
- **Instead of:** `grep "implements NodeVisitor"`, which misses classes that extend an implementing class.

<img src="docs/images/out-implementers.svg" alt="dx implementers output: the classes that implement NodeVisitor." width="780">

#### `dx deps` and `dx dependents` — what a file uses, and who uses it

- **What they do:** `dx deps FILE` lists the repository files that FILE uses, with the names it uses from each, plus external packages. `dx dependents FILE` lists the files that use FILE, hop by hop (`--depth`). Both follow Java and Python import rules; `dx dependents --classes` answers from compiled classes instead, which also catches `var`, fully qualified names, and inherited nested types.
- **Instead of:** grepping for a class name and reading imports by hand, one hop at a time.

<img src="docs/images/out-dependents.svg" alt="dx dependents output: files that use impact.py directly, and the files reached through them at depth 2." width="880">

---

### 3. Other repositories that depend on this code

Real systems are several repositories: a library, the services that use it, the apps that use those. A change that is safe inside one repository can break a sibling that declares an older version or calls a method you just renamed—and an AI coding tool working in one checkout cannot see any of that. `dx` reads the build files of the checkouts next to yours as plain data (never runs them), links the ones that depend on each other, and from then on its answers include the downstream files and any version that disagrees.

#### `dx link --discover ..` — find the related checkouts

- **What it does:** looks at the folders inside the given folder (usually `..`, the folders next to this one) and links every repository that this one declares as a dependency (upstream) or that declares this one (downstream), from `pom.xml`, Gradle, `package.json`, `pyproject.toml`, `Cargo.toml`, and `go.mod`. When a checked-out version is not the declared one, it says so.
- **Instead of:** knowing, or asking, which repositories use this one.

<img src="docs/images/out-link.svg" alt="dx link --discover output: two downstream repositories linked, one of them declaring an older version." width="580">

#### `dx repos` — the network and its version skew

- **What it does:** shows each linked or imported repository, how fresh its index is, which repository uses which (with file counts), and every declared version that disagrees with the checked-out one.

<img src="docs/images/out-repos.svg" alt="dx repos output: three linked repositories, their edges, and one version skew." width="740">

#### `dx dependents --repo all` and `dx impact` — downstream files in other repositories

- **What they do:** answer across the linked repositories; rows from another repository are written `<repo>:<path>`. `dx impact` includes cross-repo dependents and skew automatically. Cross-repo symbol tracing covers Java; discovery and skew cover all six build ecosystems.

<img src="docs/images/out-xrepo-dependents.svg" alt="dx dependents --repo all output: downstream files in two other repositories, including one reached through a second hop." width="880">

#### `dx export` and `dx import` — the same answers without a checkout

- **What they do:** `dx export` writes one repository's definitions and imports to a JSON file (for example in CI); `dx import FILE --as NAME` makes another repository answer from it, with a note when the file is old. Links are signed with a per-user key; repositories reached through a link of a link are read only. Walk-through: [`docs/multiple-repositories.md`](docs/multiple-repositories.md).

---

### 4. Why the build failed, in five lines

A single failing assertion usually arrives wrapped in hundreds of lines of build output. `dx` reduces it to the failing tests, their messages and the frames in your code, and keeps the full log on disk.

#### `dx digest` — the failing test, the message, the frame in your code

- **What it does:** reads Maven Surefire, Gradle, JUnit (console, or XML with `--reports`), or pytest output and prints the failing tests, the first message of each, the stack frames that point into this repository with the method they are in, and the counts. Input from a pipe, `--file LOG`, or `--reports DIR`. Never runs a build or a test.
- **Instead of:** a full `mvn test` log in the agent's context.

<img src="docs/images/out-digest.svg" alt="dx digest output: one failing test, its assertion message, the repository frame, and the counts." width="780">

### Language support

| Language | Change impact & dependents | Exact callers & implementers | Cross-repo tracing | Build log `digest` |
|---|---|---|---|---|
| **Java** | ✅ imports + bytecode | ✅ bytecode (no setup), `--scip`, `--lsp` | ✅ | ✅ Maven, Gradle, JUnit |
| **Python** | ✅ imports | ✅ `--scip`, `--lsp` | — | ✅ pytest |
| **TypeScript / JavaScript, Go, Rust, C#, Kotlin** | ✅ changed signatures (no import-based dependents) | ✅ `--scip`, `--lsp` | — | — |

Git-based features (co-change coupling, hotspots, ownership) work for every file in the repository; syntax checks work for every language above.

---

## Built-in codebase insights from git history

Code has a history that source files alone do not show: which files churn most and grow complex, which files always change together even though neither imports the other, how old each area is, and who knows each module—and whether they are still active. That history comes built into `dx` itself: `dx insights` computes it locally from git for any language, both as an interactive visual report and as terminal commands.

#### `dx insights report`: visual, interactive codebase map (one offline HTML file)

- **What it does:** generates `.dixit/insights.html` (100% offline, zero network requests, light/dark theme, live folder/language/activity filters) with an interactive sidebar covering every angle of your repository:

<img src="docs/images/insights-jsoup.png" alt="The dx insights report for jsoup: sidebar menu (Summary, Languages, Activity, Hotspots, Code graph, Coupling, Code age, Knowledge, Recent changes, Dependencies, dx savings, Scope and limits), top findings, folder/language/activity filters, repository totals, and languages breakdown." width="880">

- **What each view in the sidebar shows you:**
  - **Summary & What stands out:** top automatically flagged findings (central hotspot, knowledge-loss count, strongest co-change pair), repository totals, commit sparkline, and active developer counts (30d / 90d), all filterable by folder prefix, language, or activity window.
  - **Languages & Activity:** file, line, type, method, and test counts per language, plus weekly commit trends by language or contributor and top contributors.
  - **Hotspots & Code age:** interactive hotspot treemap and ranked table of high-churn, high-complexity files (with complexity trends), plus code-age distribution showing stable vs. frequently rewritten areas.
  - **Code graph & Dependencies:** interactive import/dependency graph highlighting central files, clusters, and dependency cycles, external package lists, and—when repositories are linked—a multi-repo portfolio map with version-skew badges.
  - **Coupling:** file pairs that repeatedly change in the same commits, explicitly marking **hidden coupling** where no import connects them.
  - **Knowledge:** main author and ownership share per folder and file, bus-factor-1 areas, and inactive-owner knowledge-loss risks.
  - **Recent changes, dx savings & Scope and limits:** latest commit activity; `dx`'s local usage meter (calls per command and a rough estimate of file text that `dx` answers stood in for, labelled in the report as an estimate, not a measured saving); and an explicit audit of what was measured and how fresh the index is.
- **Switches:** `--full` (bundle every file-level drill-down into one emailable HTML file; add `--no-names` to anonymize contributor names before sharing) · `--since YYYY-MM-DD` · `--no-names` (anonymize authors) · `--repo all|.|NAME[,NAME…]` (one repo, several, or the whole linked portfolio) · `--inactive-days DAYS` (default `180`) · `--remote-links` / `--link-base URL` (clickable editor/git-host links) · `--no-graph` · `--out FILE`.

#### `dx insights review` — judge a branch or PR against git history

- **What it does:** for the working tree or a branch (`--base main`), flags touched hotspots, files whose main author has been inactive (`--inactive-days 180`), files that usually change with these but are missing, changed signatures with their dependents, and tests to run—in one report, with a risk level.
- **Instead of:** reviewing a diff with no idea which files are fragile or what usually changes with them.
- **Switches:** `--base REF` · `--html FILE` (offline page) · `--json` · `--inactive-days N` · `--no-names`.

<img src="docs/images/out-review.svg" alt="dx insights review output: risk high, one hotspot touched, six usually co-changed files missing, one changed signature, and the test to run." width="880">

#### `dx hotspots`, `dx insights coupling`, `dx insights knowledge` — the same history in the terminal

- **`dx hotspots`:** files ranked by how often they change, with their size.
- **`dx insights coupling`:** pairs of files that change together (≥50% of the time, ≥5 shared commits; `dx impact`, `dx insights review` and the edit hook use the stricter ≥60% and ≥3), marked `inferred from history` when no import connects them.
- **`dx insights knowledge`:** main author and share per folder and file, bus factor, and files whose owner has gone inactive (`--no-names` anonymizes).

<img src="docs/images/out-hotspots.svg" alt="dx hotspots on jsoup: the most frequently changed files." width="580">

<img src="docs/images/out-coupling.svg" alt="dx insights coupling on jsoup: file pairs that change together." width="880">

<img src="docs/images/out-knowledge.svg" alt="dx insights knowledge on jsoup: bus factor 1 folders and files whose owner is inactive." width="680">

Keep these fast with opt-in git hooks: `dx hooks git-install` refreshes the caches in the background after commit, checkout, and merge, with no resident process.

---

## Setup for AI coding tools

```bash
dx setup --host claude --dry-run      # preview; files are merged atomically with rollback
dx setup --host claude                # or: --host opencode | --host copilot
dx hooks serve                        # local hook service (127.0.0.1); keep it running while you work
```

**Hooks act only while `dx hooks serve` is running** (in a spare terminal, or `dx mcp --hooks` if you use MCP). When it is not running, every tool call passes through unchanged; the project note and slash commands still work.

- **5-line project note by default (`--no-note` to skip):** merges a short `<!-- dx:begin -->` note into `CLAUDE.md` (Claude Code) or `AGENTS.md` (OpenCode / Copilot CLI) so the agent discovers `dx` on its own with zero MCP tool-schema overhead.
- **Slash commands on demand (`--no-skills` to skip):** `/dx-impact` and `/dx-brief` run `dx impact` and `dx brief` when the agent or you call them; they add no MCP tool definitions.
- **MCP off by default:** always-on MCP tool definitions are sent on every turn whether used or not; `dx setup --mcp` turns the `dx mcp` server on if you want it.
- **Hooks that stay quiet** (Claude Code and OpenCode; skip with `--no-hooks`): on a clean edit the hook returns `{}`. It speaks only on a syntax error, a changed signature that has callers or dependents, or a file that usually changes with this one and has not been edited yet:

<img src="docs/images/out-hook-edit.svg" alt="The PostToolUse hook's message to the agent after it changed a public signature: six dependents and five usually co-changed files not yet edited." width="880">

- **Build output through `dx digest`:** `mvn`, `gradle`, and `pytest` commands are rewritten to save the full log under `.dixit/out/` and print the digest, with the original exit code (a very large plain `git diff` is likewise saved there and summarized once):

<img src="docs/images/out-hook-bash.svg" alt="The PreToolUse hook rewriting mvn test to save the log and print dx digest, keeping the exit code." width="800">

---

## Benchmarks: AI coding tools with and without `dx`

We tested **15 models from 8 makers** (514 agent runs including timeout retries across 12 tasks on pinned open-source Java repositories — `jsoup`, Apache Commons Lang / Text / Configuration, `gson` — plus a small TypeScript workspace). Both runs get the **exact same prompt** (never mentioning `dx`); the model discovers and runs `dx` on its own.

**Verdict:** `dx` lowered cost or tokens on **13/15 models** (median **14% lower**, up to **68% cheaper** / **42% fewer tokens**), improved accuracy on **11/15** (every Anthropic, Google, OpenAI, and Alibaba Qwen model improved, reaching **90%–99%**), and ran faster on **9/15** (median **16% faster**, up to **47% faster**) — because the agent calls one `dx` command instead of spending turns writing `javap`/grep scripts.

### Results by model

| Maker | Model | Runs per task | Accuracy | Cost / Tokens | Speed | `dx` used |
|---|---|---:|---:|---:|---:|---:|
| Anthropic | `claude-haiku-5-5` | 3 | **+11 pts** (97%) | **14% cheaper** | **19% faster** | 28/36 |
| Anthropic | `claude-sonnet-5-5` | 1 | **+4 pts** (90%) | **14% cheaper** | **24% faster** | 6/12 |
| Anthropic | `claude-opus-5-5` | 1 | **+13 pts** (99%) | **9% cheaper** | 9% slower | 6/9 |
| Anthropic | `claude-fable-5-2` | 1 | **+10 pts** (97%) | **19% cheaper** | 32% slower | 10/10 |
| Google | `gemini-4-neon-medium` | 1 | **+11 pts** (99%) | **42% fewer tok** | **16% faster** | 12/12 |
| Google | `gemini-4-hydrogen-medium` | 1 | **+10 pts** (98%) | **38% fewer tok** | **20% faster** | 12/12 |
| Google | `gemini-4-argon` | 1 | **+3 pts** (99%) | **68% cheaper** | **26% faster** | 8/8 |
| OpenAI | `gpt-6-luna` | 3 | **+12 pts** (96%) | **42% cheaper** | **47% faster** | 27/35 |
| OpenAI | `gpt-5.6-luna` | 1 | **+16 pts** (99%) | **3% cheaper** | 17% slower | 6/7 |
| DeepSeek | `deepseek-v4.1-flash-free` | 3 | **+9 pts** (97%) | **1% cheaper** | **18% faster** | 12/27 |
| DeepSeek | `deepseek-v4-pro` | 1 | −2 pts (94%) | 2% higher | 12% slower | 2/8 |
| Alibaba Qwen | `qwen4-max` | 1 | **+14 pts** (97%) | **23% cheaper** | **21% faster** | 7/9 |
| Zhipu AI | `glm-5.4` | 1 | 0 pts (98%) | 20% cheaper‡ | 15% faster‡ | 1/5 |
| Moonshot AI | `kimi-k3.1-pro` | 1 | −2 pts (96%) | 1% cheaper | 8% slower | 4/5 |
| xAI | `grok-4.7` | 1 | 0 pts (97%) | 16% higher | 41% slower | 4/5 |

### Results by command

| Command | Accuracy | Cost / Tokens | Speed | `dx` used |
|---|---:|---:|---:|---:|
| `dx impact` *(method signature blast radius)* | **+14 pts** (93%) | **32% cheaper** | **38% faster** | 14/17 |
| `dx callers` *(exact overload callers)* | **+7 pts** (99%†) | **45% cheaper** | **56% faster** | 31/31 |
| `dx implementers` *(subclasses & interfaces)* | 0 pts (100%) | **17% cheaper** | **16% faster** | 22/35 |
| `dx insights coupling` / `review` *(hidden git coupling)* | −2.5 pts (97.5%) | **17% cheaper** | **2% faster** | 24/34 |
| `dx dependents --classes` *(bytecode dependents)* | **+1 pt** (98%) | 4% higher | 6% slower | 11/28 |
| `dx repos` / cross-repo `dx impact` | 0 pts (95%) | 6% higher | 14% slower | 29/40 |
| `dx callers --scip` *(synthetic TypeScript workspace)* | output format§ | **21% cheaper** | **12% faster** | 14/15 |
| Edit hooks *(deterministic, no model)* | **4/4 caught**, **0/3 false alarms** | $0 (local) | **<3 s** warm | n/a (deterministic) |

*Accuracy = exact-match F1 change in percentage points (`dx` score in parentheses). `dx` used = paired runs where the model chose to call `dx` on its own (`†` baseline also timed out on 10 more `dx callers` cells where `dx` scored 100%; `‡` `dx` was used in only 1/5 runs; `§` measures SCIP path format vs. short file names). Full methodology, statistical caveats, timeouts, 95% CIs, item-by-item matrix, and raw run records: [**`bench/reports/2026-12-16-hr1-live.md`**](bench/reports/2026-12-16-hr1-live.md).*

**Offline checks & local speed:** `uv run python -m bench.hr1.eval_offline` runs `dx` itself on 12 fixture questions and compares with the gold answers (**12/12 exact** with a JDK on `PATH`); `uv run python -m bench.hr1.hook_catch` feeds 7 real edits to the edit hook (**4/4** problems caught, **0/3** false alarms on clean edits). On one Windows 11 laptop, `dx insights report` on `dxit` (≈2,000 files, 400 commits) takes 19.5 s cold and 4.6 s warm; `dx insights review` and `dx impact` take ~2 s warm.

**Tests:** `uv run pytest -q` (fast suite) and `uv run pytest -q -m "slow or not slow"` (adds real git, `javac`/`javap`, SCIP, LSP, and end-to-end runs).

---

## How `dx` works

- **Parsing and indexes:** tree-sitter parses every supported language; Java and Python symbol/import indexes, compiled-bytecode facts, SCIP data, and insights history live in SQLite files under `.dixit/` (git-ignored, safe to delete).
- **Always fresh:** every query checks file size, modification time, and content hash before trusting a cached row; git history extends incrementally; opt-in git hooks (`dx hooks git-install`) refresh caches in the background after commit, checkout, and merge, without a resident process.
- **Exact sources:** `javap` on existing build output or a jar; a local `index.scip` (pure-Python reader); or, with `--lsp`, one of an allow-listed set of installed language servers over read-only stdio, shut down when idle.
- **Offline HTML:** the insights report embeds gzip-compressed data that the browser decodes itself; no external requests.

<img src="docs/images/dxit-folder.svg" alt="The .dixit folder at the repository root holding per-version SQLite stores, hooks.json, out/, links.json, export/, imports/, and .gitignore." width="880">

### Security

- **Local only:** no network calls, no telemetry, no accounts.
- **Never runs your build or repository code (core `dx`):** core `dx` never runs a build or test suite and never executes anything inside a repository. Programs it does run (`git`, `javap`, opt-in allow-listed language servers, and `<tool> --version` for the opt-in `dx commands --versions`) are found only on absolute `PATH` entries (and `JAVA_HOME` / `java.home` for `javap`), never in the repository or current folder. Nothing read from a repository or `.dixit/` decides what `dx` executes. *(Opt-in `--lsp` caveat: passing `--lsp` starts an external language server such as `rust-analyzer` or `jdtls`, and those external servers may execute project build or workspace-import scripts on their own; leave `--lsp` off on untrusted repositories.)*
- **Read-only git:** every git call goes through one runner that allows only `rev-parse`, `ls-files`, `ls-tree`, `log`, `cat-file`, `config`, and a checked in-repository `diff` (used by the hooks), with hooks disabled, transports refused, and lazy fetch off (enforced at run time and by `tests/test_git_guard.py`).
- **Hook service:** binds to `127.0.0.1` only, requires a per-project 48-hex token, checks the `Host` header and content type, and reads only inside the project.
- **Linked repositories:** `.dixit/links.json` is signed (HMAC-SHA256, per-user key); imported metadata is validated on every load.

### Precision words

| Word | Comes from |
|---|---|
| `exact` | compiled Java bytecode, a local SCIP index, or a local language server |
| `import-resolved` | package and import resolution across files (no full type check) |
| `syntax` | tree-sitter parse |
| `name-match` | identifier spelling outside comments and strings |
| `git` | read-only git history |
| `detected` | build or configuration files |
| `convention` | project layout or test-naming convention |

---

## All commands

| Area | Commands |
|---|---|
| Change impact | `dx impact`, `dx brief`, `dx changed`, `dx affected`, `dx digest` |
| Exact semantics | `dx callers`, `dx implementers`, `dx deps`, `dx dependents` |
| Multiple repositories | `dx link`, `dx repos`, `dx export`, `dx import` |
| Insights | `dx insights review`, `dx insights report`, `dx insights history \| hotspots \| coupling \| knowledge` (aliases `dx history`, `dx hotspots`) |
| Setup | `dx setup`, `dx hooks` (`serve`, `install`, `print`, `show`, `git-install`, `git-uninstall`, `git-status`, `refresh`), `dx index`, `dx mcp` |
| Single file and plumbing | `dx outline`, `dx slice`, `dx at`, `dx where`, `dx def`, `dx refs`, `dx map`, `dx commands`, `dx modules`, `dx stats` |

Full guide and every command's limits: [`docs/user-guide.md`](docs/user-guide.md). Multiple repositories: [`docs/multiple-repositories.md`](docs/multiple-repositories.md).

<details>
<summary>Develop dxit</summary>

```bash
uv sync
uv run pytest -q                        # fast suite
uv run pytest -q -m "slow or not slow"  # full suite (starts git, javac, javap)
```

| Folder | Contents |
|---|---|
| `src/dxit/` | the `dx` CLI and its engines |
| `tests/` | fast and slow tests |
| `integrations/claude-code/` | optional Claude Code plugin: the `dx` skill, and it turns on the `dx mcp` server (unlike `dx setup`, which leaves MCP off) |
| `bench/` | benchmark tasks, gold answers, harness, records, reports |
| `docs/` | user guide and multi-repository guide |

</details>

## License

[Apache-2.0](LICENSE). Keep the [NOTICE](NOTICE) file when redistributing. Contributions are welcome.
