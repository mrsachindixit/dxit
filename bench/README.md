# The benchmark: AI coding tools with and without `dx`

The summary is in the [README benchmarks section](../README.md#benchmarks-ai-coding-tools-with-and-without-dx). The full report, with methodology, caveats and the item-by-item matrix, is [`reports/2026-12-16-hr1-live.md`](reports/2026-12-16-hr1-live.md). The hypothesis was registered before the runs in [`HYPOTHESES.md`](HYPOTHESES.md).

## What is measured

Twelve questions an AI coding tool has to answer before changing code: change impact, exact callers of one overload, implementers of a type, bytecode-only dependents, cross-repository dependents and version skew, hidden git coupling, and callers through a SCIP index. Eleven run on pinned open-source repositories (`jsoup` 1.24.1, `commons-lang` 3.22.0, `commons-text` 1.15.0, `commons-configuration` 2.13.1-SNAPSHOT, `gson` 2.15.0) and one on a small generated TypeScript workspace. Every gold answer was derived without `dx` (raw `javap`, import and POM scans, raw `git log`, the SCIP graph).

Each question runs twice on the same model with the same prompt, which never mentions `dx`: once with stock tools plus `javap` (`baseline`), once after a default `dx setup` (`dx`). The model decides on its own whether to call `dx`.

## Files

| Path | What |
|---|---|
| `hr1/real_tasks.py` | the 12 tasks, their gold answers, and how each workspace is prepared |
| `hr1/tasks.py`, `hr1/fixtures.py`, `hr1/eval_offline.py` | the F1 grader, and an offline check that runs `dx` itself on small fixtures |
| `hr1/live_run.py`, `hr1/opencode_stream.py` | the runner for Claude Code, OpenCode and Google Antigravity CLI |
| `hr1/report.py` | builds the report from the raw records |
| `hr1/hook_catch.py` | feeds real edits to the edit hook (no model) |
| `runs-hr1/<set>/` | raw records: one JSON line per run, plus the set's manifest |
| `reports/2026-12-16-hr1-live.md` | the report |

## Run it

Checks without a model (free):

```
uv run python -m bench.hr1.eval_offline   # dx on 12 fixture questions vs gold; needs a JDK on PATH
uv run python -m bench.hr1.hook_catch     # 7 real edits through the edit hook; needs the cache below
```

Live runs bill your own account for the chosen tool. They expect a cache folder (default `../dxit-bench-cache`, or `--cache`) holding `repos/<name>/` git checkouts of the five repositories at the versions above, and `jars/jsoup-1.24.1.jar` and `jars/commons-lang3-3.22.0.jar` (the release jars, used as compiled classes):

```
uv run python -m bench.hr1.live_run --host claude --model <model> --set <name> [--reps 3] [--cap-usd 5]
uv run python -m bench.hr1.report bench/runs-hr1/<set> [more sets ...] --out report.md
```

`--host` is `claude`, `opencode` or `agy`. Each run gets a fresh clone of the workspace, a 300 s limit, and stops the set when `--cap-usd` is reached.
