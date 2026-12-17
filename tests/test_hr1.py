"""Tests for the HR1 semantic, cross-repo, and hidden-coupling benchmark suite & graders."""

from __future__ import annotations

import shutil

import pytest

from bench.hr1.eval_offline import evaluate_all
from bench.hr1.tasks import HR1_TASK_CATALOG, score_set


def test_hr1_catalog_has_12_unique_tasks_across_3_categories():
    assert len(HR1_TASK_CATALOG) == 12
    ids = [t["id"] for t in HR1_TASK_CATALOG]
    assert len(set(ids)) == 12
    cats = {}
    for t in HR1_TASK_CATALOG:
        cats[t["category"]] = cats.get(t["category"], 0) + 1
    assert cats == {"exact-semantics": 4, "cross-repo": 4, "evolution-and-scip": 4}


def test_hr1_f1_grader_precision_recall_and_exact_match():
    perfect = score_set("t1", "cat", {"a", "b"}, {"a", "b"})
    assert (perfect.precision, perfect.recall, perfect.f1, perfect.exact_match) == (1.0, 1.0, 1.0, True)

    # Extra false positive (e.g. grep catching decoy overload) lowers precision & F1
    noisy = score_set("t2", "cat", {"a", "b"}, {"a", "b", "decoy1", "decoy2"})
    assert noisy.precision == 0.5 and noisy.recall == 1.0 and noisy.exact_match is False
    assert noisy.f1 == round(2 * 0.5 * 1.0 / 1.5, 4)

    # Missed item (e.g. grep missing transitive subtype or hidden coupling) lowers recall
    missed = score_set("t3", "cat", {"a", "b"}, {"a"})
    assert missed.precision == 1.0 and missed.recall == 0.5 and missed.exact_match is False


@pytest.mark.slow
def test_hr1_offline_deterministic_evaluation_all_12_tasks(tmp_path):
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    result = evaluate_all(work_dir=tmp_path)
    assert result["tasks"] == 12
    if result["has_javac"]:
        assert result["dx_mean_f1"] == 1.0, result["rows"]
        assert result["dx_exact_matches"] == 12, result["rows"]
        # Plain-text grep baseline fails decisively on overloads, transitive subtypes, var refs, cross-repo, & hidden coupling.
        assert result["baseline_mean_f1"] < 0.30, result["rows"]
    else:
        # Without javac, the 9 non-bytecode tasks (impact + cross-repo + evolution + SCIP) still score 1.0 F1.
        non_bc = [r for r in result["rows"] if r["id"] not in (
            "hr1-sem-01-overload-callers",
            "hr1-sem-02-transitive-implementers",
            "hr1-sem-03-var-bytecode-dependents",
        )]
        assert all(r["dx_f1"] == 1.0 for r in non_bc), non_bc


def test_real_hr1_catalog_covers_all_7_readme_rows_and_canonicalizer_is_fair():
    from bench.hr1.live_run import detect_dx_usage, parse_items
    from bench.hr1.real_tasks import HR1_REAL_TASKS, canonicalize_item, score_real_task
    from bench.hr1.report import render_markdown, summarize_set

    assert len(HR1_REAL_TASKS) == 12
    assert len({t.id for t in HR1_REAL_TASKS}) == 12
    assert len({t.readme_row for t in HR1_REAL_TASKS}) == 7

    # Inner class `$` vs `.` and FQN vs simple param names normalize identically for both arms
    assert canonicalize_item("org.jsoup.nodes.Attributes$Dataset.put(java.lang.String, java.lang.String)", "method") == (
        "org.jsoup.nodes.Attributes.Dataset.put(String, String)"
    )
    assert canonicalize_item("org.apache.commons.lang3.builder.ToStringStyle$JsonToStringStyle", "class") == (
        "org.apache.commons.lang3.builder.ToStringStyle.JsonToStringStyle"
    )
    assert canonicalize_item("org.apache.commons.lang3.AnnotationUtils$1", "class") == (
        "org.apache.commons.lang3.AnnotationUtils$1"
    )

    t_impl = next(t for t in HR1_REAL_TASKS if t.id == "hr1r-impl-02-lang-tostringstyle")
    dollar_gold = [g.replace("ToStringStyle.", "ToStringStyle$") for g in t_impl.gold]
    assert score_real_task(t_impl, dollar_gold).f1 == 1.0

    assert parse_items('done\n```json\n{"items": ["a", "b"]}\n```') == ["a", "b"]
    assert parse_items("no json here") is None

    used, cmds, fired = detect_dx_usage([{"tool": "bash", "command": "dx callers Element.attr && dx impact"}])
    assert used and cmds == ["callers", "impact"] and not fired

    # Report aggregation smoke test
    manifest = {"set": "demo", "host": "opencode", "model": "demo/m"}
    recs = []
    for t in HR1_REAL_TASKS:
        recs.append({"task_id": t.id, "readme_row": t.readme_row, "category": t.category, "arm": "baseline",
                     "rep": 0, "status": "ok", "f1": 0.4, "cost_usd": 0.02, "wall_s": 10.0, "dx_used": False})
        recs.append({"task_id": t.id, "readme_row": t.readme_row, "category": t.category, "arm": "dx",
                     "rep": 0, "status": "ok", "f1": 1.0, "cost_usd": 0.015, "wall_s": 8.0, "dx_used": True})
    s = summarize_set(manifest, recs)
    assert s["verdict"] == "supported" and s["dx_used"] == 12
    md = render_markdown([s])
    assert "## Summary by model" in md and "supported" in md


@pytest.mark.slow
def test_real_hr1_ts_scip_workspace_dx_matches_gold(tmp_path):
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    from bench.hr1.eval_offline import _run_dx
    from bench.hr1.real_tasks import HR1_REAL_TASKS, build_realistic_ts_scip_workspace, score_real_task

    ws = build_realistic_ts_scip_workspace(tmp_path / "ts_scip")
    assert len(list(ws.rglob("*.ts"))) == 30
    out_c = _run_dx(ws, "callers", "Codec.encode", "--scip", "index.scip")
    out_i = _run_dx(ws, "implementers", "Codec", "--scip", "index.scip")
    pred = (
        {f"caller:{ln.split('  ')[0].strip()}" for ln in out_c.splitlines() if " call(s)  " in ln}
        | {f"impl:{ln.split('  ')[0].strip()}" for ln in out_i.splitlines() if ln and not ln.startswith(("#", "note:"))}
    )
    t = next(x for x in HR1_REAL_TASKS if x.id == "hr1r-scip-01-ts-codec")
    sc = score_real_task(t, pred)
    assert sc.exact_match and sc.f1 == 1.0, (sc.gold, sc.predicted)
