"""Aggregate paired HR1 live runs into a Markdown report.

Computes per-model and per-feature-row paired metrics (F1, summed cost, median wall time, and
dx adoption rate) with a 95% paired bootstrap confidence interval (10,000 resamples, fixed seed
20261216) for paired mean F1 delta. Tasks where either arm timed out are excluded from the paired
table and counted in ``quota_failures``.

Usage:
    uv run python -m bench.hr1.report bench/runs-hr1/<set1> [bench/runs-hr1/<set2> ...] \\
        --out bench/reports/2026-12-16-hr1-live.md
"""

from __future__ import annotations

import argparse
import json
import random
from collections import defaultdict
from pathlib import Path
from statistics import median

from .real_tasks import HR1_REAL_TASKS

SEED = 20261216
RESAMPLES = 10_000


def _bootstrap_ci(deltas: list[float], seed: int = SEED, n: int = RESAMPLES) -> tuple[float, float]:
    if not deltas:
        return (0.0, 0.0)
    rng = random.Random(seed)
    k = len(deltas)
    means = sorted(sum(deltas[rng.randrange(k)] for _ in range(k)) / k for _ in range(n))
    return (round(means[int(0.025 * n)], 4), round(means[int(0.975 * n)], 4))


def load_set(set_dir: Path) -> tuple[dict, list[dict]]:
    manifest = json.loads((set_dir / "manifest.json").read_text(encoding="utf-8"))
    records: list[dict] = []
    runs_file = set_dir / "runs.jsonl"
    if runs_file.is_file():
        for ln in runs_file.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                records.append(json.loads(ln))
    return manifest, records


def _total_tokens(rec: dict) -> int:
    t = rec.get("tokens") or {}
    return int(t.get("input", 0)) + int(t.get("output", 0)) + int(t.get("reasoning", 0)) + int(t.get("cache_read", 0)) + int(t.get("cache_write", 0))


def _provider_of(model: str) -> str:
    m = model.lower()
    if "claude" in m:
        return "Anthropic"
    if "gpt-" in m or "o1" in m or "o3" in m:
        return "OpenAI"
    if "gemini" in m:
        return "Google"
    if "grok" in m:
        return "xAI"
    if "deepseek" in m:
        return "DeepSeek"
    if "kimi" in m:
        return "Moonshot AI"
    if "glm" in m:
        return "Zhipu AI"
    if "qwen" in m:
        return "Alibaba Qwen"
    if "minimax" in m:
        return "MiniMax"
    return "Other"


def summarize_set(manifest: dict, records: list[dict]) -> dict:
    # Keep latest non-quota attempt per (task_id, arm, rep)
    by_key: dict[tuple[str, str, int], dict] = {}
    reps_seen: set[int] = set()
    quota_failures = 0
    for r in records:
        reps_seen.add(int(r.get("rep", 0)))
        if r.get("status") == "quota_or_timeout":
            quota_failures += 1
            continue
        by_key[(r["task_id"], r["arm"], int(r["rep"]))] = r

    per_task: dict[str, dict[str, list[dict]]] = defaultdict(lambda: {"baseline": [], "dx": []})
    for r in by_key.values():
        per_task[r["task_id"]][r["arm"]].append(r)

    task_rows = []
    all_task_status = {}
    f1_deltas = []
    cost_deltas = []
    b_ok_tasks = 0
    d_ok_tasks = 0
    for t in HR1_REAL_TASKS:
        b_runs = per_task[t.id]["baseline"]
        d_runs = per_task[t.id]["dx"]
        if b_runs:
            b_ok_tasks += 1
        if d_runs:
            d_ok_tasks += 1
        all_task_status[t.id] = {
            "b_ok": bool(b_runs),
            "d_ok": bool(d_runs),
            "b_f1": round(median(r["f1"] for r in b_runs), 4) if b_runs else None,
            "d_f1": round(median(r["f1"] for r in d_runs), 4) if d_runs else None,
            "b_cost": round(median(r["cost_usd"] for r in b_runs), 5) if b_runs else None,
            "d_cost": round(median(r["cost_usd"] for r in d_runs), 5) if d_runs else None,
            "b_wall": round(median(r["wall_s"] for r in b_runs), 1) if b_runs else None,
            "d_wall": round(median(r["wall_s"] for r in d_runs), 1) if d_runs else None,
            "dx_used_runs": sum(1 for r in d_runs if r.get("dx_used")),
            "dx_total_runs": len(d_runs),
        }
        if not b_runs or not d_runs:
            continue
        b_f1 = median(r["f1"] for r in b_runs)
        d_f1 = median(r["f1"] for r in d_runs)
        b_cost = median(r["cost_usd"] for r in b_runs)
        d_cost = median(r["cost_usd"] for r in d_runs)
        b_tok = int(median(_total_tokens(r) for r in b_runs))
        d_tok = int(median(_total_tokens(r) for r in d_runs))
        b_wall = median(r["wall_s"] for r in b_runs)
        d_wall = median(r["wall_s"] for r in d_runs)
        dx_used = sum(1 for r in d_runs if r.get("dx_used"))
        f1_deltas.append(d_f1 - b_f1)
        if b_cost > 0:
            cost_deltas.append((d_cost - b_cost) / b_cost)
        task_rows.append({
            "task_id": t.id,
            "readme_row": t.readme_row,
            "category": t.category,
            "b_f1": round(b_f1, 4),
            "d_f1": round(d_f1, 4),
            "f1_delta": round(d_f1 - b_f1, 4),
            "b_cost": round(b_cost, 5),
            "d_cost": round(d_cost, 5),
            "b_tok": b_tok,
            "d_tok": d_tok,
            "b_wall": round(b_wall, 1),
            "d_wall": round(d_wall, 1),
            "dx_used_runs": dx_used,
            "dx_total_runs": len(d_runs),
        })

    n = len(task_rows)
    mean_b_f1 = round(sum(r["b_f1"] for r in task_rows) / n, 4) if n else 0.0
    mean_d_f1 = round(sum(r["d_f1"] for r in task_rows) / n, 4) if n else 0.0
    delta_f1 = round(mean_d_f1 - mean_b_f1, 4)
    ci_lo, ci_hi = _bootstrap_ci(f1_deltas)
    cost_ci = _bootstrap_ci(cost_deltas)
    sum_b_cost = round(sum(r["b_cost"] for r in task_rows), 5)
    sum_d_cost = round(sum(r["d_cost"] for r in task_rows), 5)
    cost_change_pct = round(((sum_d_cost - sum_b_cost) / sum_b_cost) * 100, 1) if sum_b_cost > 0 else 0.0
    sum_b_tok = sum(r["b_tok"] for r in task_rows)
    sum_d_tok = sum(r["d_tok"] for r in task_rows)
    tok_change_pct = round(((sum_d_tok - sum_b_tok) / sum_b_tok) * 100, 1) if sum_b_tok > 0 else 0.0
    med_b_wall = round(median(r["b_wall"] for r in task_rows), 1) if n else 0.0
    med_d_wall = round(median(r["d_wall"] for r in task_rows), 1) if n else 0.0
    wall_ratio = round(med_d_wall / med_b_wall, 2) if med_b_wall > 0 else 0.0
    tot_dx_used = sum(r["dx_used_runs"] for r in task_rows)
    tot_dx_runs = sum(r["dx_total_runs"] for r in task_rows)

    # Pre-registered verdict rule (HR1):
    # Supported if mean F1 delta >= +0.15 (+15pp) AND 95% CI lower bound > 0
    if delta_f1 >= 0.15 and ci_lo > 0:
        verdict = "supported"
    elif ci_hi <= 0:
        verdict = "not supported"
    else:
        verdict = "inconclusive"

    return {
        "set": manifest["set"],
        "provider": _provider_of(manifest["model"]),
        "host": manifest["host"],
        "model": manifest["model"],
        "reps": max(len(reps_seen), int(manifest.get("reps") or 1)),
        "b_ok_tasks": b_ok_tasks,
        "d_ok_tasks": d_ok_tasks,
        "tasks_paired": n,
        "quota_failures": quota_failures,
        "mean_b_f1": mean_b_f1,
        "mean_d_f1": mean_d_f1,
        "delta_f1": delta_f1,
        "ci_95": [ci_lo, ci_hi],
        "cost_ci_95_pct": [round(cost_ci[0] * 100, 1), round(cost_ci[1] * 100, 1)],
        "sum_b_cost": sum_b_cost,
        "sum_d_cost": sum_d_cost,
        "cost_change_pct": cost_change_pct,
        "sum_b_tok": sum_b_tok,
        "sum_d_tok": sum_d_tok,
        "tok_change_pct": tok_change_pct,
        "med_b_wall": med_b_wall,
        "med_d_wall": med_d_wall,
        "wall_ratio": wall_ratio,
        "dx_used": tot_dx_used,
        "dx_total": tot_dx_runs,
        "verdict": verdict,
        "task_rows": task_rows,
        "all_task_status": all_task_status,
    }


def render_markdown(summaries: list[dict], hook_summary: dict | None = None) -> str:
    lines = [
        "# `dx` live benchmark: methodology and item-by-item matrix",
        "",
        "## Methodology",
        "",
        "- **Task suite (12 tasks):** 11 tasks on pinned open-source Java repositories (`jsoup` 1.24.1, `commons-lang` 3.22.0, "
        "`commons-text` 1.15.0, `commons-configuration` 2.13.1-SNAPSHOT, `gson` 2.15.0) plus 1 synthetic 30-file multi-package "
        "TypeScript workspace with `index.scip`.",
        "- **Independent ground truth:** every gold answer is verified without `dx` using raw `javap -p -c -v`, Java import/POM scans, "
        "raw `git log --no-merges --name-only`, and the TypeScript SCIP graph.",
        "- **Fair A/B arms (identical user prompts):**",
        "  - **`baseline`:** stock native tools (`Read`, `Grep`, `Glob`, `Bash`/`Shell`), `javap` on `PATH`, no `dx` binary, no hooks, no MCP, no notes.",
        "  - **`dx`:** default `dx setup --host <host>` (5-line `CLAUDE.md`/`AGENTS.md` note, `/dx-impact` and `/dx-brief` slash commands, "
        "silent-when-clean hooks, **zero** always-on MCP tool schemas) with a warm `.dixit/` index (mirroring a returning developer's checkout; "
        "OpenCode's one-time `.opencode/node_modules` plugin install is pre-warmed once during setup).",
        "  - The prompt never mentions `dx`; every `dx` invocation is the model choosing to call it on its own.",
        "- **Scoring & guardrails:** exact set F1 after symmetric canonicalization (`$` vs `.` inner classes, simple vs FQN parameter types). "
        "Per-run timeout is 300 s; tasks where either arm timed out are reported in **Completed (base → `dx`)** and excluded from paired F1/cost/wall averages. "
        "Pre-registered HR1 verdict: `supported` if paired mean F1 gain is `>= +0.15` (+15 pp) with 95% paired bootstrap CI (10,000 resamples, seed `20261216`) > 0; "
        "`not supported` if CI upper bound <= 0; otherwise `inconclusive`.",
        "",
        "## Summary by model",
        "",
        "| Provider | Host / Model | Reps | Completed (base → `dx`) | Paired F1 (base → `dx`) | F1 Delta [95% CI] | Summed cost (base → `dx`) | Median wall (base → `dx`) | `dx` used | HR1 `+15 pp` verdict |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for s in summaries:
        ci = f"{s['delta_f1']:+.3f} [{s['ci_95'][0]:+.3f}, {s['ci_95'][1]:+.3f}]"
        if s["host"] == "copilot":
            cost_str = "n/a (AI credits)"
        elif s["sum_b_cost"] > 0:
            cost_str = f"${s['sum_b_cost']:.4f} → ${s['sum_d_cost']:.4f} ({s['cost_change_pct']:+.1f}%)"
        elif s["sum_b_tok"] > 0:
            cost_str = f"{s['sum_b_tok']//1000}k → {s['sum_d_tok']//1000}k tok ({s['tok_change_pct']:+.1f}%)"
        else:
            cost_str = "n/a"
        wall_str = f"{s['med_b_wall']:.1f}s → {s['med_d_wall']:.1f}s ({s['wall_ratio']:.2f}×)"
        used_str = f"{s['dx_used']}/{s['dx_total']}"
        comp_str = f"{s['b_ok_tasks']}/12 → {s['d_ok_tasks']}/12 ({s['tasks_paired']} paired)"
        lines.append(
            f"| {s['provider']} | {s['host']} / `{s['model']}` | {s['reps']} | {comp_str} | "
            f"{s['mean_b_f1']:.3f} → {s['mean_d_f1']:.3f} | {ci} | {cost_str} | {wall_str} | {used_str} | **{s['verdict']}** |"
        )

    # Cross-model item-by-item matrix
    lines += [
        "",
        "## Item-by-item matrix (F1: baseline → `dx`; `TO` = 300 s timeout)",
        "",
    ]
    short_names = [s["model"].split("/")[-1] for s in summaries]
    lines.append("| Task | Feature | " + " | ".join(f"`{n}`" for n in short_names) + " |")
    lines.append("|---|---|" + "|".join("---:" for _ in short_names) + "|")
    for t in HR1_REAL_TASKS:
        cells = []
        for s in summaries:
            st = s["all_task_status"][t.id]
            bf = f"{st['b_f1']:.2f}" if st["b_f1"] is not None else "TO"
            df = f"{st['d_f1']:.2f}" if st["d_f1"] is not None else "TO"
            cells.append(f"{bf} → {df}")
        lines.append(f"| `{t.id}` | {t.readme_row} | " + " | ".join(cells) + " |")

    # Breakdown by 7 README rows across all sets
    lines += ["", "## Per-model feature and task breakdown", ""]
    row_order = list(dict.fromkeys(t.readme_row for t in HR1_REAL_TASKS))
    for s in summaries:
        lines += [
            f"### {s['provider']} — {s['host']} / `{s['model']}` (`{s['set']}`, reps={s['reps']})",
            "",
            "| Feature row | Baseline F1 | With `dx` F1 | Cost (base → `dx`) | Wall (base → `dx`) | `dx` used |",
            "|---|---:|---:|---:|---:|---:|",
        ]
        by_row = defaultdict(list)
        for tr in s["task_rows"]:
            by_row[tr["readme_row"]].append(tr)
        for row_label in row_order:
            rs = by_row.get(row_label) or []
            if not rs:
                continue
            bf1 = sum(r["b_f1"] for r in rs) / len(rs)
            df1 = sum(r["d_f1"] for r in rs) / len(rs)
            bc = sum(r["b_cost"] for r in rs) / len(rs)
            dc = sum(r["d_cost"] for r in rs) / len(rs)
            bw = sum(r["b_wall"] for r in rs) / len(rs)
            dw = sum(r["d_wall"] for r in rs) / len(rs)
            u = sum(r["dx_used_runs"] for r in rs)
            tot = sum(r["dx_total_runs"] for r in rs)
            cost_cell = "n/a" if s["host"] == "copilot" else f"${bc:.4f} → ${dc:.4f}"
            lines.append(
                f"| {row_label} | {bf1:.3f} | {df1:.3f} | {cost_cell} | {bw:.1f}s → {dw:.1f}s | {u}/{tot} |"
            )
        lines.append("")

        lines += [
            "| Task | Baseline F1 | With `dx` F1 | Delta | Cost (base → `dx`) | Wall (base → `dx`) | `dx` used |",
            "|---|---:|---:|---:|---:|---:|---:|",
        ]
        for r in s["task_rows"]:
            cost_cell = "n/a" if s["host"] == "copilot" else f"${r['b_cost']:.4f} → ${r['d_cost']:.4f}"
            lines.append(
                f"| `{r['task_id']}` | {r['b_f1']:.3f} | {r['d_f1']:.3f} | {r['f1_delta']:+.3f} | "
                f"{cost_cell} | {r['b_wall']:.1f}s → {r['d_wall']:.1f}s | "
                f"{r['dx_used_runs']}/{r['dx_total_runs']} |"
            )
        lines.append("")

    if hook_summary:
        lines += [
            "## Deterministic edit-hook catch-rate measure (real OSS repos)",
            "",
            f"- **Catch rate (positives):** {hook_summary['positive_caught']}/{hook_summary['positive_total']} "
            f"({hook_summary['catch_rate']*100:.1f}%)",
            f"- **False positives (clean edits & dedup):** {hook_summary['false_positives']}/{hook_summary['negative_total']} "
            f"({hook_summary['false_positive_rate']*100:.1f}%)",
            f"- **Median hook latency:** {hook_summary['median_latency_ms']} ms",
            "",
            "| Case | Category | Expected fire | Fired | Matched | Latency |",
            "|---|---|---:|---:|---:|---:|",
        ]
        for c in hook_summary["cases"]:
            lines.append(
                f"| `{c['case_id']}` | {c['category']} | {c['expected_fire']} | {c['fired']} | "
                f"{'yes' if c['matched_expectation'] else 'NO'} | {c['latency_ms']:.1f} ms |"
            )
        lines.append("")

    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate HR1 live benchmark Markdown report")
    parser.add_argument("sets", nargs="+", type=Path)
    parser.add_argument("--hook-json", type=Path, default=None)
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()

    summaries = [summarize_set(*load_set(s)) for s in args.sets]
    hook_summary = json.loads(args.hook_json.read_text(encoding="utf-8")) if args.hook_json else None
    md = render_markdown(summaries, hook_summary)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(md, encoding="utf-8", newline="\n")
        print(f"Wrote {args.out}")
    else:
        print(md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
