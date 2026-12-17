"""Fast daily PR/branch/working-tree risk review: ``dx insights review``.

Combines evolutionary risk (touched hotspots, inactive-owner knowledge loss, strongly coupled files
missing from the diff) with semantic blast radius (changed public signatures, exact bytecode callers,
cross-repo dependents, version skew, and affected tests).
"""

from __future__ import annotations

import html
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ..common import DxError, split_lines
from ..impact import analyze_impact
from .data import (
    DEFAULT_HISTORY_CAP,
    _author,
    _history_by_file,
    _labels,
    _now,
    indentation_complexity,
    load_history_snapshot,
    validate_since,
)


def build_review(
    root: Path,
    *,
    base: str | None = None,
    since: str | None = None,
    depth: int = 1,
    inactive_days: int = 180,
    no_names: bool = False,
    include_repos: bool = True,
    classes: list[str] | None = None,
    scip_file: str | None = None,
    use_lsp: bool = False,
    now: datetime | str | None = None,
) -> dict:
    """Build deterministic JSON-able risk-review facts for working tree or ``<base>..HEAD``."""
    root = Path(root).resolve()
    now_dt = _now(now)
    since = validate_since(since)
    if inactive_days < 1:
        raise DxError("--inactive-days must be 1 or more")

    # Single git history pass reused by both hotspot/ownership risk and strong-coupling detection.
    commits, history_origin, _shallow, _capped = load_history_snapshot(
        root, since=since, cap=DEFAULT_HISTORY_CAP, writable=True,
    )
    plain_history = [
        (c["author"], c["date"], [f["path"] for f in c.get("files", ())])
        for c in commits
    ]

    impact = analyze_impact(
        root,
        base=base,
        depth=depth,
        include_repos=include_repos,
        classes=classes,
        scip_file=scip_file,
        use_lsp=use_lsp,
        history=plain_history,
    )
    touched = impact["files"]

    changes, _added, _deleted, last_changed, author_added, author_commits = _history_by_file(commits)
    labels = _labels(commits, no_names)
    cutoff = (now_dt - timedelta(days=inactive_days)).date().isoformat()
    active_authors = {c["author"] for c in commits if c["date"][:10] >= cutoff}

    # Rank all files with history by change frequency to identify touched hotspots quickly without reading the whole repo.
    ranked_paths = sorted(changes, key=lambda p: (-changes[p], p))
    rank_of = {path: idx + 1 for idx, path in enumerate(ranked_paths)}
    total_tracked = len(ranked_paths)
    top_cutoff = max(1, total_tracked // 10) if total_tracked < 100 else max(10, total_tracked // 10)

    file_risks: list[dict] = []
    for rel in touched:
        p = root / rel
        complexity = 0
        lines_count = 0
        if p.is_file():
            try:
                data = p.read_bytes()
                if len(data) <= 256 * 1024 and b"\x00" not in data[:8192]:
                    lines = split_lines(data)
                    lines_count = len(lines)
                    complexity = indentation_complexity(lines)
            except OSError:
                pass
        change_count = changes[rel]
        hotspot_score = change_count * complexity
        rank = rank_of.get(rel)
        is_hotspot = bool(rank is not None and rank <= top_cutoff and change_count >= 3)

        added_counts = author_added[rel]
        commit_counts = author_commits[rel]
        candidates = set(added_counts) | set(commit_counts)
        main_author = None
        share = 0.0
        knowledge_loss = False
        if candidates:
            raw_main = sorted(candidates, key=lambda name: (-added_counts[name], -commit_counts[name], name))[0]
            total_added = sum(added_counts.values())
            share = round((added_counts[raw_main] / total_added) if total_added else
                          (commit_counts[raw_main] / max(1, change_count)), 4)
            main_author = _author(raw_main, labels)
            knowledge_loss = raw_main not in active_authors

        file_risks.append({
            "path": rel,
            "lines": lines_count,
            "changes": change_count,
            "complexity": complexity,
            "hotspot": hotspot_score,
            "change_rank": rank,
            "is_hotspot": is_hotspot,
            "main_author": main_author,
            "share": share,
            "knowledge_loss": knowledge_loss,
            "last_changed": last_changed.get(rel),
        })

    file_risks.sort(key=lambda r: (not r["is_hotspot"], not r["knowledge_loss"], -r["hotspot"], r["path"]))
    hotspots_touched = [r for r in file_risks if r["is_hotspot"]]
    knowledge_loss_touched = [r for r in file_risks if r["knowledge_loss"]]

    high_reasons: list[str] = []
    medium_reasons: list[str] = []
    if impact["signature_changes"] and (impact["callers"] or impact["cross_repo_dependents"]):
        high_reasons.append(
            f"{len(impact['signature_changes'])} public signature change(s) with "
            f"{len(impact['callers'])} exact caller(s) and {len(impact['cross_repo_dependents'])} cross-repo dependent(s)"
        )
    if impact["missing_coupling"]:
        high_reasons.append(f"{len(impact['missing_coupling'])} strongly coupled file(s) (>=60%) missing from diff")
    if any(r["is_hotspot"] and r["knowledge_loss"] for r in file_risks):
        high_reasons.append("touched hotspot with inactive main author (knowledge loss)")
    if hotspots_touched and not any(r["is_hotspot"] and r["knowledge_loss"] for r in file_risks):
        medium_reasons.append(f"{len(hotspots_touched)} hotspot file(s) touched")
    if knowledge_loss_touched:
        medium_reasons.append(f"{len(knowledge_loss_touched)} knowledge-loss file(s) touched")
    if impact["version_skew"]:
        medium_reasons.append(f"{len(impact['version_skew'])} cross-repo version-skew edge(s)")
    if impact["signature_changes"] and impact["dependents"]:
        medium_reasons.append(f"{len(impact['signature_changes'])} public signature change(s) with local dependents")

    if not touched:
        risk = "clean"
    elif high_reasons:
        risk = "high"
    elif medium_reasons:
        risk = "medium"
    else:
        risk = "low"

    precision = impact["precision"] if touched else "git"
    origin = history_origin if not touched else impact["origin"]
    return {
        "repository": root.name,
        "generated_at": now_dt.isoformat(),
        "scope": impact["scope"],
        "risk": risk,
        "risk_reasons": [*high_reasons, *medium_reasons],
        "precision": precision,
        "origin": origin,
        "inactive_days": inactive_days,
        "no_names": no_names,
        "files": file_risks,
        "hotspots_touched": hotspots_touched,
        "knowledge_loss_touched": knowledge_loss_touched,
        "signature_changes": impact["signature_changes"],
        "callers": impact["callers"],
        "implementers": impact["implementers"],
        "dependents": impact["dependents"],
        "cross_repo_dependents": impact["cross_repo_dependents"],
        "version_skew": impact["version_skew"],
        "missing_coupling": impact["missing_coupling"],
        "affected_tests": impact["affected_tests"],
        "notes": impact["notes"],
    }


def format_review_text(review: dict) -> str:
    """Format a risk review for fast daily terminal reading."""
    from ..commands.affected import CAVEAT

    header = (f"# {review['repository']}  insights review  {review['scope']}  "
              f"{len(review['files'])} file(s)  risk {review['risk']}  "
              f"{review['precision']}  {review['origin']}")
    lines = [header]
    if not review["files"]:
        lines.append("working tree / range has no changed files to review")
        return "\n".join(lines) + "\n"

    if review["risk_reasons"]:
        lines.append("risk summary: " + "; ".join(review["risk_reasons"]))
    else:
        lines.append("risk summary: no elevated hotspot, coupling, or signature-impact risks detected")

    # 1. Touched hotspots & inactive-owner risk
    lines.append(f"touched files ({len(review['files'])}):")
    for row in review["files"][:25]:
        flags = []
        if row["is_hotspot"]:
            flags.append(f"hotspot #{row['change_rank']} (score {row['hotspot']}, {row['changes']} changes)")
        if row["knowledge_loss"]:
            flags.append(f"knowledge loss (main: {row['main_author']}, inactive >={review['inactive_days']}d)")
        elif row["main_author"]:
            flags.append(f"main: {row['main_author']} ({round(row['share'] * 100)}%)")
        suffix = "  " + " | ".join(flags) if flags else ""
        lines.append(f"  {row['path']}{suffix}")
    if len(review["files"]) > 25:
        lines.append(f"  +{len(review['files']) - 25} more file(s)")

    # 2. Missing strongly coupled files
    if review["missing_coupling"]:
        lines.append(f"missing strongly coupled files (>=60%, {len(review['missing_coupling'])}):")
        for row in review["missing_coupling"][:20]:
            pct = round(row["degree"] * 100)
            tag = "hidden" if row["hidden"] else "coupled"
            lines.append(f"  {row['partner']}  ({pct}%, {row['shared']}/{row['source_commits']} commits with "
                         f"{row['source']}, {tag})")

    # 3. Semantic blast radius
    if review["signature_changes"]:
        lines.append(f"changed public signatures ({len(review['signature_changes'])}):")
        for c in review["signature_changes"][:20]:
            owner = f"{c['container']}." if c["container"] else ""
            detail = f"{c['old_signature']} -> {c['new_signature']}" if c["change"] == "modified" else c["old_signature"]
            lines.append(f"  {c['file']}  [{c['change']}]  {owner}{c['name']}: {detail}")
    if review["callers"]:
        lines.append(f"exact semantic callers ({len(review['callers'])}):")
        for row in review["callers"][:20]:
            via = f" via {row['via']}" if row["via"] else ""
            lines.append(f"  {row['caller']} -> {row['target']}  ({row['calls']}x, {row['relation']}{via})")
    if review["implementers"]:
        lines.append(f"exact implementers ({len(review['implementers'])}):")
        for row in review["implementers"][:20]:
            lines.append(f"  {row['implementer']} implements {row['type']}")
    if review["cross_repo_dependents"]:
        lines.append(f"cross-repo downstream blast radius ({len(review['cross_repo_dependents'])}):")
        for row in review["cross_repo_dependents"][:20]:
            lines.append(f"  {row['path']}  (depth {row['depth']}, via {row['via']})")
    if review["version_skew"]:
        lines.append(f"cross-repo version skew ({len(review['version_skew'])}):")
        for row in review["version_skew"][:10]:
            lines.append(f"  {row['source']} -> {row['target']}  {row['artifact']}: "
                         f"declared {row['declared']} vs {row['actual']}")
    if review["dependents"]:
        lines.append(f"local dependents ({len(review['dependents'])}):")
        for row in review["dependents"][:20]:
            lines.append(f"  {row['path']}  (depth {row['depth']}, via {row['via']})")

    # 4. Affected tests
    if review["affected_tests"]:
        lines.append(f"affected tests to run ({len(review['affected_tests'])}):")
        for row in review["affected_tests"][:25]:
            lines.append(f"  {row['path']}  {row['how']}")
        lines.append(f"note: {CAVEAT}")

    for note in review["notes"]:
        lines.append(f"note: {note}")
    return "\n".join(lines) + "\n"


def render_review_html(review: dict) -> str:
    """Render one self-contained, local-only HTML risk review (no network resources, no raw HTML injection)."""
    esc = html.escape
    badge_color = {"high": "#c73535", "medium": "#d28e05", "low": "#257de0", "clean": "#008a17"}.get(review["risk"], "#666")

    def section(title: str, rows: list[str], empty_msg: str) -> str:
        body = ("<ul>" + "".join(f"<li><code>{esc(r)}</code></li>" for r in rows) + "</ul>"
                if rows else f'<p class="muted">{esc(empty_msg)}</p>')
        return f'<section class="card"><h2>{esc(title)}</h2>{body}</section>'

    file_items = [
        f"{r['path']} — {r['changes']} changes, complexity {r['complexity']}, hotspot {r['hotspot']}"
        + (" [HOTSPOT]" if r["is_hotspot"] else "")
        + (f" [KNOWLEDGE LOSS: {r['main_author']}]" if r["knowledge_loss"] else
           (f" (main: {r['main_author']})" if r["main_author"] else ""))
        for r in review["files"]
    ]
    coupling_items = [
        f"{r['partner']} ({round(r['degree']*100)}%, {r['shared']}/{r['source_commits']} with {r['source']}"
        + (", hidden" if r["hidden"] else "") + ")"
        for r in review["missing_coupling"]
    ]
    sig_items = [
        f"{c['file']} [{c['change']}] {c['old_signature']}"
        + (f" -> {c['new_signature']}" if c["new_signature"] else "")
        for c in review["signature_changes"]
    ]
    caller_items = [
        f"{r['caller']} -> {r['target']} ({r['calls']}x, {r['relation']})"
        for r in review["callers"]
    ]
    impl_items = [
        f"{r['implementer']} implements {r['type']}" + (f" via {r['via']}" if r.get("via") else "")
        for r in review.get("implementers", ())
    ]
    skew_items = [
        f"{r['source']} -> {r['target']} {r['artifact']}: declared {r['declared']} vs {r['actual']}"
        for r in review.get("version_skew", ())
    ]
    blast_items = [f"{r['path']} (depth {r['depth']}, via {r['via']})" for r in review["cross_repo_dependents"]]
    blast_items += [f"{r['path']} (local depth {r['depth']}, via {r['via']})" for r in review["dependents"]]
    test_items = [f"{r['path']} ({r['how']})" for r in review["affected_tests"]]
    note_items = list(review.get("notes", ()))

    reasons_html = (
        "<ul>" + "".join(f"<li>{esc(r)}</li>" for r in review["risk_reasons"]) + "</ul>"
        if review["risk_reasons"] else '<p class="muted">No elevated risks detected.</p>'
    )
    extra_cards = []
    if impl_items:
        extra_cards.append(section("Exact implementers", impl_items, "No implementers reported."))
    if skew_items:
        extra_cards.append(section("Cross-repo version skew", skew_items, "No version skew detected."))
    if note_items:
        extra_cards.append(section("Notes", note_items, ""))
    return "\n".join([
        "<!doctype html>",
        '<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">',
        f"<title>{esc(review['repository'])} · dx insights review</title>",
        "<style>",
        ":root{color-scheme:light dark;--bg:#f4f6f8;--card:#fff;--text:#191919;--muted:#666;--border:#dfe4ea}",
        "@media(prefers-color-scheme:dark){:root{--bg:#111;--card:#191919;--text:#efefef;--muted:#9c9c9c;--border:#353535}}",
        "body{margin:0;background:var(--bg);color:var(--text);font:14px/1.55 system-ui,-apple-system,sans-serif}",
        "main{max-width:980px;margin:24px auto;padding:0 18px}",
        ".card{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:18px;margin-bottom:16px}",
        ".badge{display:inline-block;padding:3px 10px;border-radius:999px;color:#fff;font-weight:700;font-size:12px}",
        ".muted{color:var(--muted)} code{font-family:ui-monospace,Consolas,monospace;font-size:12px}",
        "</style></head><body><main>",
        '<section class="card">',
        f'<h1>{esc(review["repository"])} · review ({esc(review["scope"])}) '
        f'<span class="badge" style="background:{badge_color}">RISK: {esc(review["risk"].upper())}</span></h1>',
        f'<p class="muted">Generated {esc(review["generated_at"])} · {len(review["files"])} file(s) · '
        f'precision: {esc(review["precision"])}</p>',
        reasons_html,
        "</section>",
        section("Touched files, hotspots & ownership", file_items, "No changed files."),
        section("Strongly coupled files (>=60%) missing from diff", coupling_items, "No missing strongly coupled files."),
        section("Changed public signatures", sig_items, "No public signature changes detected."),
        section("Exact semantic callers", caller_items, "No exact callers reported."),
        section("Downstream dependents (cross-repo & local)", blast_items, "No downstream dependents detected."),
        section("Affected tests to run", test_items, "No affected tests identified."),
        *extra_cards,
        "</main></body></html>\n",
    ])
