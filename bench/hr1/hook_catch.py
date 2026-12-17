"""Deterministic edit-hook catch-rate measure on real OSS repositories (zero API cost).

Tests the silent-when-clean ``PostToolUse Edit`` guardrail (``dxit.hooks.Hooks``) across 7 real-repo cases:
- Positive cases (4; must fire with the expected warning):
  1. Tree-sitter syntax error in real ``jsoup`` (``DocumentType.java``).
  2. Public signature change with exact bytecode callers in real ``jsoup`` (``DocumentType.setPubSysKey``).
  3. Hidden >=60% git co-change edits in real ``gson`` (``CollectionTypeAdapterFactory.java``) and
     ``commons-lang`` (``MutableFloat.java``).
- Negative controls (3; must stay completely silent ``{}``):
  1. Clean comment edits in ``jsoup`` (``DocumentType.java``) and ``commons-lang`` (``Strings.java``).
  2. Second edit to the same coupled file in the same session (``gson`` once-per-file-per-session dedup).

Usage:
    uv run python -m bench.hr1.hook_catch --cache ../dxit-bench-cache
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from dxit.hooks import Hooks


@dataclass(frozen=True)
class HookCaseResult:
    case_id: str
    kind: str  # "positive" | "negative" | "dedup"
    category: str
    expected_fire: bool
    fired: bool
    matched_expectation: bool
    latency_ms: float
    detail: str


def _msg_text(response: dict) -> str:
    if not response:
        return ""
    out = response.get("hookSpecificOutput") or {}
    return str(out.get("additionalContext") or response.get("systemMessage") or "")


def _copy_repo(src: Path, dst: Path) -> Path:
    shutil.copytree(src, dst, ignore=shutil.ignore_patterns(".dixit", "target"))
    return dst


def run_hook_catch_measure(cache_dir: Path, work_dir: Path | None = None) -> dict:
    own_tmp = work_dir is None
    base = Path(tempfile.mkdtemp(prefix="dx-hook-catch-")) if own_tmp else Path(work_dir)
    repos_src = cache_dir / "repos"
    jars_src = cache_dir / "jars"
    results: list[HookCaseResult] = []

    try:
        # --- 1. jsoup: syntax error, public signature break, and clean negative controls
        import zipfile

        jsoup = _copy_repo(repos_src / "jsoup", base / "jsoup")
        classes_dir = jsoup / "target" / "classes"
        classes_dir.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(jars_src / "jsoup-1.24.1.jar") as zf:
            for member in zf.namelist():
                if member.endswith(".class"):
                    zf.extract(member, classes_dir)
        h_jsoup = Hooks(jsoup, edit_impact=True, digest_rewrite=True, read_guard=False, shell=False)

        # Case P1: syntax error in DocumentType.java
        dt = jsoup / "src/main/java/org/jsoup/nodes/DocumentType.java"
        orig_dt = dt.read_text(encoding="utf-8")
        dt.write_text(orig_dt + "\npublic class Broken { void f( { }\n", encoding="utf-8", newline="\n")
        t0 = time.perf_counter()
        resp = h_jsoup.answer({"hook_event_name": "PostToolUse", "tool_name": "Edit", "session_id": "s1", "tool_input": {"file_path": str(dt)}})
        ms = round((time.perf_counter() - t0) * 1000, 1)
        msg = _msg_text(resp)
        results.append(HookCaseResult(
            "hook-syntax-jsoup-doctype", "positive", "syntax", True, bool(msg),
            "syntax" in msg.lower(), ms, msg[:160],
        ))
        dt.write_text(orig_dt, encoding="utf-8", newline="\n")

        # Case P2: public signature break on DocumentType.setPubSysKey (exact callers caught!)
        dt.write_text(
            orig_dt.replace("public void setPubSysKey(@Nullable String value) {", "public void setPubSysKey(@Nullable String value, boolean strict) {", 1),
            encoding="utf-8", newline="\n",
        )
        t0 = time.perf_counter()
        resp = h_jsoup.answer({"hook_event_name": "PostToolUse", "tool_name": "Edit", "session_id": "s2", "tool_input": {"file_path": str(dt)}})
        ms = round((time.perf_counter() - t0) * 1000, 1)
        msg = _msg_text(resp)
        results.append(HookCaseResult(
            "hook-sig-jsoup-doctype", "positive", "signature-impact", True, bool(msg),
            ("setPubSysKey" in msg and ("XmlTreeBuilder" in msg or "HtmlTreeBuilderState" in msg or "caller" in msg.lower() or "dependent" in msg.lower())),
            ms, msg[:200],
        ))
        dt.write_text(orig_dt, encoding="utf-8", newline="\n")

        # Case N1: clean comment edit on DocumentType.java (must stay silent!)
        dt.write_text(orig_dt.replace("public class DocumentType", "// clean comment\npublic class DocumentType", 1), encoding="utf-8", newline="\n")
        t0 = time.perf_counter()
        resp = h_jsoup.answer({"hook_event_name": "PostToolUse", "tool_name": "Edit", "session_id": "s3", "tool_input": {"file_path": str(dt)}})
        ms = round((time.perf_counter() - t0) * 1000, 1)
        msg = _msg_text(resp)
        results.append(HookCaseResult(
            "hook-clean-jsoup-doctype", "negative", "clean-edit", False, bool(msg),
            not bool(msg), ms, msg[:160],
        ))
        dt.write_text(orig_dt, encoding="utf-8", newline="\n")

        # --- 2. gson: hidden coupling on CollectionTypeAdapterFactory.java (+ once-per-file dedup + clean control)
        gson = _copy_repo(repos_src / "gson", base / "gson")
        h_gson = Hooks(gson, edit_impact=True, digest_rewrite=True, read_guard=False, shell=False)
        ctaf = gson / "gson/src/main/java/com/google/gson/internal/bind/CollectionTypeAdapterFactory.java"
        orig_ctaf = ctaf.read_text(encoding="utf-8")
        ctaf.write_text(orig_ctaf + "\n// touch 1\n", encoding="utf-8", newline="\n")
        t0 = time.perf_counter()
        resp = h_gson.answer({"hook_event_name": "PostToolUse", "tool_name": "Edit", "session_id": "g1", "tool_input": {"file_path": str(ctaf)}})
        ms = round((time.perf_counter() - t0) * 1000, 1)
        msg = _msg_text(resp)
        results.append(HookCaseResult(
            "hook-coupling-gson-ctaf", "positive", "hidden-coupling", True, bool(msg),
            ("MapTypeAdapterFactory.java" in msg and "ReflectiveTypeAdapterFactory.java" in msg),
            ms, msg[:200],
        ))

        # Dedup check: second edit to the same file in the same session stays silent!
        ctaf.write_text(orig_ctaf + "\n// touch 2\n", encoding="utf-8", newline="\n")
        t0 = time.perf_counter()
        resp2 = h_gson.answer({"hook_event_name": "PostToolUse", "tool_name": "Edit", "session_id": "g1", "tool_input": {"file_path": str(ctaf)}})
        ms2 = round((time.perf_counter() - t0) * 1000, 1)
        msg2 = _msg_text(resp2)
        results.append(HookCaseResult(
            "hook-dedup-gson-ctaf", "dedup", "once-per-file", False, bool(msg2),
            not bool(msg2), ms2, msg2[:160],
        ))

        # --- 3. commons-lang: hidden coupling on MutableFloat.java + syntax error + clean edit
        lang = _copy_repo(repos_src / "commons-lang", base / "commons-lang")
        h_lang = Hooks(lang, edit_impact=True, digest_rewrite=True, read_guard=False, shell=False)
        mf = lang / "src/main/java/org/apache/commons/lang3/mutable/MutableFloat.java"
        orig_mf = mf.read_text(encoding="utf-8")
        mf.write_text(orig_mf + "\n// touch\n", encoding="utf-8", newline="\n")
        t0 = time.perf_counter()
        resp = h_lang.answer({"hook_event_name": "PostToolUse", "tool_name": "Edit", "session_id": "l1", "tool_input": {"file_path": str(mf)}})
        ms = round((time.perf_counter() - t0) * 1000, 1)
        msg = _msg_text(resp)
        results.append(HookCaseResult(
            "hook-coupling-lang-mutablefloat", "positive", "hidden-coupling", True, bool(msg),
            "MutableDouble.java" in msg, ms, msg[:200],
        ))
        mf.write_text(orig_mf, encoding="utf-8", newline="\n")

        # Clean edit on an uncoupled commons-lang file
        clean_f = lang / "src/main/java/org/apache/commons/lang3/Strings.java"
        orig_clean = clean_f.read_text(encoding="utf-8")
        clean_f.write_text(orig_clean + "\n// clean comment\n", encoding="utf-8", newline="\n")
        t0 = time.perf_counter()
        resp = h_lang.answer({"hook_event_name": "PostToolUse", "tool_name": "Edit", "session_id": "l2", "tool_input": {"file_path": str(clean_f)}})
        ms = round((time.perf_counter() - t0) * 1000, 1)
        msg = _msg_text(resp)
        results.append(HookCaseResult(
            "hook-clean-lang-strings", "negative", "clean-edit", False, bool(msg),
            not bool(msg), ms, msg[:160],
        ))

        positives = [r for r in results if r.kind == "positive"]
        negatives = [r for r in results if r.kind in ("negative", "dedup")]
        latencies = sorted(r.latency_ms for r in results)
        return {
            "total": len(results),
            "positive_caught": sum(1 for r in positives if r.matched_expectation),
            "positive_total": len(positives),
            "catch_rate": round(sum(1 for r in positives if r.matched_expectation) / len(positives), 4),
            "false_positives": sum(1 for r in negatives if r.fired),
            "negative_total": len(negatives),
            "false_positive_rate": round(sum(1 for r in negatives if r.fired) / len(negatives), 4),
            "median_latency_ms": latencies[len(latencies) // 2],
            "cases": [r.__dict__ for r in results],
        }
    finally:
        if own_tmp:
            shutil.rmtree(base, ignore_errors=True)


def main() -> int:
    import tomllib

    project = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(description="Deterministic edit-hook catch-rate measure on real OSS repos")
    parser.add_argument("--cache", type=Path, default=project.parent / "dxit-bench-cache")
    parser.add_argument("--jdk-bin", type=Path, default=None)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    jdk_bin = args.jdk_bin
    if jdk_bin is None and (project / "bench" / "repos.toml").is_file():
        jb = (tomllib.loads((project / "bench" / "repos.toml").read_text(encoding="utf-8")).get("bench") or {}).get("jdk_bin")
        if jb and Path(jb).is_dir():
            jdk_bin = Path(jb)
    if jdk_bin and jdk_bin.is_dir():
        os.environ["PATH"] = str(jdk_bin) + os.pathsep + os.environ.get("PATH", "")
    summary = run_hook_catch_measure(args.cache)
    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        print(
            f"# Edit-hook catch-rate measure (real OSS repos, deterministic)\n"
            f"catch rate (positives):  {summary['positive_caught']}/{summary['positive_total']} ({summary['catch_rate']*100:.1f}%)\n"
            f"false positives (clean): {summary['false_positives']}/{summary['negative_total']} ({summary['false_positive_rate']*100:.1f}%)\n"
            f"median hook latency:     {summary['median_latency_ms']} ms\n"
        )
        for c in summary["cases"]:
            status = "PASS" if c["matched_expectation"] else "FAIL"
            print(f"  [{status}] {c['case_id']:34s} {c['category']:16s} fired={str(c['fired']):5s} {c['latency_ms']:6.1f} ms")
    return 0 if (summary["positive_caught"] == summary["positive_total"] and summary["false_positives"] == 0) else 1


if __name__ == "__main__":
    raise SystemExit(main())
