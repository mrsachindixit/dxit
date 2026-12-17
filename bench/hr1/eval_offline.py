"""Offline deterministic capability & regression check for HR1 fixtures (not an LLM benchmark).

Runs 12 synthetic capability checks locally with zero API calls to verify dx's bytecode,
cross-repo, hidden-coupling, and SCIP plumbing end to end. Real agent benchmarking compares
paired live LLM arms on pinned OSS checkouts (see bench/README.md and bench/HYPOTHESES.md).

Usage:
    uv run python -m bench.hr1.eval_offline
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import time
from pathlib import Path

from dxit import scip
from dxit.cli import main as dx_main
from dxit.impact import analyze_impact
from dxit.insights.review import build_review

from .fixtures import (
    build_evolution_scip_workspace,
    build_java_semantic_workspace,
    build_xrepo_workspace,
)
from .tasks import HR1_TASK_CATALOG, Hr1Score, score_set


def _grep_files(root: Path, pattern: str, suffix: str = ".java") -> set[str]:
    rx = re.compile(pattern)
    hits: set[str] = set()
    for p in root.rglob(f"*{suffix}"):
        if any(part in (".git", ".dixit", "target") for part in p.parts):
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        if rx.search(text):
            hits.add(p.relative_to(root).as_posix())
    return hits


def _grep_java_methods_matching(root: Path, call_regex: str) -> set[str]:
    """Naive plain-text grep caller estimate: every method whose body matches ``call_regex``."""
    from dxit.languages import parse_source

    rx = re.compile(call_regex)
    out: set[str] = set()
    for p in root.rglob("*.java"):
        if any(part in (".git", ".dixit", "target") for part in p.parts):
            continue
        data = p.read_bytes()
        text = data.decode("utf-8", "replace")
        pkg_m = re.search(r"^\s*package\s+([\w.]+)\s*;", text, re.M)
        pkg = pkg_m.group(1) if pkg_m else ""
        outline = parse_source(p.name, data)
        lines = text.splitlines()
        cls_name = ""
        for m in outline.members:
            if m.kind in ("class", "interface", "enum", "record"):
                cls_name = f"{pkg}.{m.name}" if pkg else m.name
            elif m.kind == "method":
                body = "\n".join(lines[m.start_line - 1:m.end_line])
                if rx.search(body):
                    # Approximate signature from source text
                    params = re.search(r"\(([^)]*)\)", m.signature or "")
                    ptypes = ", ".join(tok.strip().split()[0] for tok in (params.group(1).split(",") if params and params.group(1).strip() else []))
                    out.add(f"{cls_name}.{m.name}({ptypes})")
    return out


def _run_dx(cwd: Path, *argv: str) -> str:
    import io
    from contextlib import redirect_stdout

    buf = io.StringIO()
    old = Path.cwd()
    try:
        os.chdir(cwd)
        with redirect_stdout(buf):
            code = dx_main(list(argv))
        assert code == 0, f"dx {argv} failed with exit {code}"
        return buf.getvalue()
    finally:
        os.chdir(old)


def evaluate_all(work_dir: Path | None = None) -> dict:
    """Run all 12 HR1 tasks offline for both plain-text grep baseline and dx."""
    own_tmp = work_dir is None
    base = Path(tempfile.mkdtemp(prefix="dx-hr1-")) if own_tmp else Path(work_dir)
    try:
        has_javac = shutil.which("javac") is not None
        java_root = build_java_semantic_workspace(base)
        xrepo = build_xrepo_workspace(base)
        evo_root = build_evolution_scip_workspace(base)

        by_id = {t["id"]: t for t in HR1_TASK_CATALOG}
        baseline_scores: list[Hr1Score] = []
        dx_scores: list[Hr1Score] = []

        t0 = time.perf_counter()

        # --- Task 1: overload callers
        t = by_id["hr1-sem-01-overload-callers"]
        grep_pred = _grep_java_methods_matching(java_root, r"\bprice\s*\(")
        if has_javac:
            out = _run_dx(java_root, "callers", "Pricer.price", "--desc", "(Ljava/lang/String;)J")
            dx_pred = {
                ln.split("  ")[0].strip()
                for ln in out.splitlines()
                if " call(s)  " in ln
            }
        else:
            dx_pred = set()
        baseline_scores.append(score_set(t["id"], t["category"], t["gold"], grep_pred))
        dx_scores.append(score_set(t["id"], t["category"], t["gold"], dx_pred))

        # --- Task 2: transitive implementers
        t = by_id["hr1-sem-02-transitive-implementers"]
        # Plain text grep for `implements Pricer` misses transitive subclass RetailPricer!
        grep_impl: set[str] = set()
        for rel in _grep_files(java_root, r"\bimplements\s+Pricer\b"):
            txt = (java_root / rel).read_text(encoding="utf-8")
            pkg = re.search(r"package\s+([\w.]+);", txt).group(1)
            cls = re.search(r"class\s+(\w+)", txt).group(1)
            grep_impl.add(f"{pkg}.{cls}")
        if has_javac:
            out = _run_dx(java_root, "implementers", "Pricer")
            dx_impl = {
                ln.split("  ")[0].strip()
                for ln in out.splitlines()
                if ln and not ln.startswith(("#", "note:"))
            }
        else:
            dx_impl = set()
        baseline_scores.append(score_set(t["id"], t["category"], t["gold"], grep_impl))
        dx_scores.append(score_set(t["id"], t["category"], t["gold"], dx_impl))

        # --- Task 3: var/bytecode dependents
        t = by_id["hr1-sem-03-var-bytecode-dependents"]
        # Plain text grep for `Pricer` misses VarUser.java (which only uses `var`)!
        grep_deps = _grep_files(java_root, r"\bPricer\b") - {"src/main/java/com/bench/model/Pricer.java"}
        if has_javac:
            out = _run_dx(java_root, "dependents", "src/main/java/com/bench/model/Pricer.java", "--classes")
            dx_deps = {
                ln.split("  ")[0].strip()
                for ln in out.splitlines()
                if ln.startswith("src/")
            }
        else:
            dx_deps = set()
        baseline_scores.append(score_set(t["id"], t["category"], t["gold"], grep_deps))
        dx_scores.append(score_set(t["id"], t["category"], t["gold"], dx_deps))

        # --- Task 4: working-tree impact on Pricer.java (transitive depth=3 catches CheckoutTest via RetailPricer)
        t = by_id["hr1-sem-04-impact-signature-break"]
        grep_t4 = set()  # grep has no AST signature diff or transitive test resolution
        imp_java = analyze_impact(java_root, depth=3)
        dx_t4 = (
            {f"sig:{c['container']}.{c['name']}" for c in imp_java["signature_changes"]}
            | {f"test:{r['path']}" for r in imp_java["affected_tests"]}
        )
        baseline_scores.append(score_set(t["id"], t["category"], t["gold"], grep_t4))
        dx_scores.append(score_set(t["id"], t["category"], t["gold"], dx_t4))

        # --- Task 5: cross-repo downstream files
        t = by_id["hr1-xrepo-01-downstream-files"]
        # Single-repo grep inside core-lib sees 0 files in sibling repositories!
        grep_x1 = _grep_files(xrepo["core"], r"\bToken\b") - {"src/main/java/com/bench/core/Token.java"}
        imp_core = analyze_impact(xrepo["core"], include_repos=True)
        dx_x1 = {d["path"] for d in imp_core["cross_repo_dependents"]}
        baseline_scores.append(score_set(t["id"], t["category"], t["gold"], grep_x1))
        dx_scores.append(score_set(t["id"], t["category"], t["gold"], dx_x1))

        # --- Task 6: cross-repo version skew
        t = by_id["hr1-xrepo-02-version-skew"]
        dx_x2 = {f"{s['source']}->{s['target']}:{s['declared']}!={s['actual']}" for s in imp_core["version_skew"]}
        baseline_scores.append(score_set(t["id"], t["category"], t["gold"], set()))
        dx_scores.append(score_set(t["id"], t["category"], t["gold"], dx_x2))

        # --- Task 7: imported metadata without live link
        t = by_id["hr1-xrepo-03-imported-metadata"]
        iso = base / "core_import_only"
        shutil.copytree(xrepo["core"], iso, ignore=shutil.ignore_patterns(".dixit", ".git"))
        _run_dx(iso, "import", str(xrepo["svc_export"]), "--as", "svc-import")
        imp_iso = analyze_impact(iso, targets=["src/main/java/com/bench/core/Token.java"], include_repos=True)
        dx_x3 = {d["path"] for d in imp_iso["cross_repo_dependents"]}
        baseline_scores.append(score_set(t["id"], t["category"], t["gold"], set()))
        dx_scores.append(score_set(t["id"], t["category"], t["gold"], dx_x3))

        # --- Task 8: combined dx impact across linked repos
        t = by_id["hr1-xrepo-04-impact-xrepo-combined"]
        dx_x4 = (
            {f"sig:{c['container']}.{c['name']}" for c in imp_core["signature_changes"]}
            | {f"dep:{d['path']}" for d in imp_core["cross_repo_dependents"]}
            | {f"skew:{s['source']}->{s['target']}" for s in imp_core["version_skew"]}
        )
        baseline_scores.append(score_set(t["id"], t["category"], t["gold"], set()))
        dx_scores.append(score_set(t["id"], t["category"], t["gold"], dx_x4))

        # --- Task 9: working-tree hidden coupling
        t = by_id["hr1-evo-01-working-tree-hidden-coupling"]
        # Plain text grep for `billing` in yaml finds nothing (no textual or import link!).
        grep_e1 = _grep_files(evo_root, r"billing", suffix=".yaml")
        imp_evo = analyze_impact(evo_root)
        dx_e1 = {c["partner"] for c in imp_evo["missing_coupling"]}
        baseline_scores.append(score_set(t["id"], t["category"], t["gold"], grep_e1))
        dx_scores.append(score_set(t["id"], t["category"], t["gold"], dx_e1))

        # --- Task 10: branch review coupling + signature
        t = by_id["hr1-evo-02-branch-review-coupling"]
        rev_branch = build_review(evo_root, base="HEAD~1", now="2026-12-09T00:00:00+00:00")
        dx_e2 = (
            {f"coupling:{c['partner']}" for c in rev_branch["missing_coupling"]}
            | {f"sig:{s['name']}" for s in rev_branch["signature_changes"]}
        )
        baseline_scores.append(score_set(t["id"], t["category"], t["gold"], set()))
        dx_scores.append(score_set(t["id"], t["category"], t["gold"], dx_e2))

        # --- Task 11: hotspot + inactive-owner knowledge loss
        t = by_id["hr1-evo-03-hotspot-knowledge-loss"]
        rev_wt = build_review(evo_root, now="2026-12-09T00:00:00+00:00", inactive_days=180)
        dx_e3 = {f"risk:{rev_wt['risk']}"} | {f"knowledge_loss:{r['path']}" for r in rev_wt["knowledge_loss_touched"]}
        baseline_scores.append(score_set(t["id"], t["category"], t["gold"], set()))
        dx_scores.append(score_set(t["id"], t["category"], t["gold"], dx_e3))

        # --- Task 12: TypeScript SCIP exact callers + implementers
        t = by_id["hr1-evo-04-scip-ts-exact"]
        sidx = scip.load_scip(evo_root, evo_root / "index.scip")
        sc_callers, _ = scip.find_callers(sidx, "Codec.encode")
        sc_impls, _ = scip.find_implementers(sidx, "Codec")
        dx_e4 = {f"caller:{r['caller']}" for r in sc_callers} | {f"impl:{r['implementer']}" for r in sc_impls}
        baseline_scores.append(score_set(t["id"], t["category"], t["gold"], set()))
        dx_scores.append(score_set(t["id"], t["category"], t["gold"], dx_e4))

        elapsed = round(time.perf_counter() - t0, 2)
        mean_base_f1 = round(sum(s.f1 for s in baseline_scores) / len(baseline_scores), 4)
        mean_dx_f1 = round(sum(s.f1 for s in dx_scores) / len(dx_scores), 4)
        return {
            "has_javac": has_javac,
            "elapsed_seconds": elapsed,
            "tasks": len(HR1_TASK_CATALOG),
            "baseline_mean_f1": mean_base_f1,
            "dx_mean_f1": mean_dx_f1,
            "baseline_exact_matches": sum(s.exact_match for s in baseline_scores),
            "dx_exact_matches": sum(s.exact_match for s in dx_scores),
            "rows": [
                {
                    "id": b.task_id,
                    "category": b.category,
                    "baseline_f1": b.f1,
                    "dx_f1": d.f1,
                    "baseline_exact": b.exact_match,
                    "dx_exact": d.exact_match,
                }
                for b, d in zip(baseline_scores, dx_scores)
            ],
        }
    finally:
        if own_tmp:
            shutil.rmtree(base, ignore_errors=True)


def main() -> int:
    result = evaluate_all()
    print(f"# HR1 offline deterministic fixture check ({result['tasks']} tasks, {result['elapsed_seconds']}s, javac={result['has_javac']})")
    if not result["has_javac"]:
        print("note: javac not found on PATH; Java bytecode tasks (1-3) were not evaluated")
    print(f"grep-baseline mean F1: {result['baseline_mean_f1']:.3f} ({result['baseline_exact_matches']}/{result['tasks']} exact; 7/12 non-text baselines intentionally empty)")
    print(f"dx            mean F1: {result['dx_mean_f1']:.3f} ({result['dx_exact_matches']}/{result['tasks']} exact)")
    print()
    for r in result["rows"]:
        print(f"  {r['id']:42s}  {r['category']:18s}  grep={r['baseline_f1']:.2f}  dx={r['dx_f1']:.2f}")
    expected = result["tasks"] if result["has_javac"] else result["tasks"] - 3
    return 0 if result["dx_exact_matches"] >= expected else 1


if __name__ == "__main__":
    raise SystemExit(main())
