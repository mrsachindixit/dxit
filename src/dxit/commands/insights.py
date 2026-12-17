"""The developer-facing ``dx insights`` command group (never offered through MCP)."""

from __future__ import annotations

import argparse
from pathlib import Path

from ..common import DxError, find_root, replace_file


def _since(parser) -> None:
    parser.add_argument("--since", metavar="YYYY-MM-DD", help="only use commits from this date on")


def register(sub) -> None:
    parser = sub.add_parser("insights", help="local repository analytics for developers")
    views = parser.add_subparsers(dest="view", required=True)

    report = views.add_parser("report", help="write one self-contained interactive HTML report")
    report.add_argument("path", nargs="?", help="repository folder (default: the current repository)")
    report.add_argument("--out", metavar="FILE", help="output file (default: .dixit/insights.html)")
    report.add_argument("--top", type=int, default=50, help="rows per view (default: 50)")
    _since(report)
    report.add_argument("--no-names", action="store_true", help="replace authors with stable dev N labels")
    report.add_argument("--repo", metavar="all|.|NAME[,NAME...]",
                        help="portfolio scope: all live links (default when linked), . for one, or selected names")
    report.add_argument("--no-graph", action="store_true",
                        help="skip the code graph and do not open or build either writable symbol index")
    report.add_argument("--full", action="store_true",
                        help="bundle all file-level drill-down data into one self-contained offline/emailable HTML file")
    report.add_argument("--inactive-days", type=int, default=180, metavar="DAYS",
                        help="main authors inactive this long mean knowledge loss (default: 180)")
    report.add_argument("--link-base", metavar="URL", help="optional http(s), vscode or idea editor link base")
    report.add_argument("--remote-links", action="store_true",
                        help="link files and commits to sanitized git-host URLs (off by default)")
    report.set_defaults(func=run_report)

    history = views.add_parser("history", help="how often a file changed, who changed it, what changes with it")
    history.add_argument("file")
    history.add_argument("--top", type=int, default=5)
    history.set_defaults(func=run_history)

    hotspots = views.add_parser("hotspots", help="the files that change most")
    hotspots.add_argument("prefix", nargs="?")
    hotspots.add_argument("--top", type=int, default=20)
    _since(hotspots)
    hotspots.set_defaults(func=run_hotspots)

    coupling = views.add_parser("coupling", help="files that change together")
    coupling.add_argument("file", nargs="?", help="only pairs containing this file")
    coupling.add_argument("--top", type=int, default=50)
    _since(coupling)
    coupling.set_defaults(func=run_coupling)

    knowledge = views.add_parser("knowledge", help="main authors and knowledge loss")
    knowledge.add_argument("path", nargs="?", help="file or folder (default: the whole repository)")
    knowledge.add_argument("--top", type=int, default=50)
    _since(knowledge)
    knowledge.add_argument("--no-names", action="store_true")
    knowledge.add_argument("--inactive-days", type=int, default=180, metavar="DAYS")
    knowledge.set_defaults(func=run_knowledge)

    review = views.add_parser("review", help="daily risk review for working tree or <base>..HEAD branch/PR")
    review.add_argument("path", nargs="?", help="repository folder (default: the current repository)")
    review.add_argument("--base", metavar="REF", help="review <REF>..HEAD instead of the working tree")
    review.add_argument("--depth", type=int, default=1, help="dependent hops to follow (1 to 5, default 1)")
    _since(review)
    review.add_argument("--inactive-days", type=int, default=180, metavar="DAYS",
                        help="main authors inactive this long mean knowledge loss (default: 180)")
    review.add_argument("--no-names", action="store_true", help="replace authors with stable dev N labels")
    review.add_argument("--no-repos", action="store_true", help="skip cross-repo blast radius checks")
    review.add_argument("--classes", action="append", metavar="PATH",
                        help="compiled class folder or jar (repeatable); default: build output folders")
    review.add_argument("--scip", metavar="FILE",
                        help="SCIP index file (index.scip) for exact cross-language callers/implementers")
    review.add_argument("--lsp", action="store_true",
                        help="opt in to querying an installed local LSP server (read-only over stdio)")
    review.add_argument("--html", metavar="FILE", help="also write a self-contained offline HTML review")
    review.add_argument("--json", action="store_true", help="print structured JSON")
    review.set_defaults(func=run_review)


def run_history(args: argparse.Namespace) -> str:
    from .history import run_history as legacy

    return legacy(args)


def run_hotspots(args: argparse.Namespace) -> str:
    from .history import run_hotspots as legacy

    return legacy(args)


def run_coupling(args: argparse.Namespace) -> str:
    from ..insights.text import coupling_text

    return coupling_text(args.file, top=args.top, since=args.since)


def run_knowledge(args: argparse.Namespace) -> str:
    from ..insights.text import knowledge_text

    return knowledge_text(args.path, top=args.top, since=args.since,
                          no_names=args.no_names, inactive_days=args.inactive_days)


def run_review(args: argparse.Namespace) -> str:
    import json

    if args.inactive_days < 1:
        raise DxError("--inactive-days must be 1 or more")
    from ..insights.review import build_review, format_review_text, render_review_html

    root = find_root(args.path, explicit=True)
    review = build_review(
        root,
        base=args.base,
        since=args.since,
        depth=args.depth,
        inactive_days=args.inactive_days,
        no_names=args.no_names,
        include_repos=not args.no_repos,
        classes=args.classes,
        scip_file=args.scip,
        use_lsp=args.lsp,
    )
    if args.html:
        target = Path(args.html)
        target.parent.mkdir(parents=True, exist_ok=True)
        replace_file(target, render_review_html(review).encode("utf-8"))
    if args.json:
        return json.dumps(review, indent=2, ensure_ascii=True) + "\n"
    text = format_review_text(review)
    if args.html:
        text = text.rstrip("\n") + f"\nwrote html: {args.html}\n"
    return text


def run_report(args: argparse.Namespace) -> str:
    if args.inactive_days < 1:
        raise DxError("--inactive-days must be 1 or more")
    from ..insights.render import render_report, validate_link_base

    root = find_root(args.path, explicit=True)
    link_base = validate_link_base(args.link_base)
    from ..insights.multi import build_multi_facts

    facts = build_multi_facts(root, selection="auto" if args.repo is None else args.repo,
                              since=args.since, top=args.top,
                              no_names=args.no_names, inactive_days=args.inactive_days,
                              graph=not args.no_graph, remote_links=args.remote_links)
    html = render_report(facts, link_base=link_base, remote_links=args.remote_links,
                         full=args.full, compress=True)
    if args.out:
        target = Path(args.out)
        target.parent.mkdir(parents=True, exist_ok=True)
    else:
        from ..common import dixit_folder

        target = dixit_folder(root) / "insights.html"
    replace_file(target, html.encode("utf-8"))
    shown = args.out if args.out else str(target)
    if facts.get("mode") == "multi":
        repositories = facts["repositories"]
        network = facts["network"]
        origin = "cached" if repositories and all(row["history"]["origin"] == "cached"
                                                  for row in repositories) else "fresh"
        out = [f"# {root.name}  insights report  {shown}  git  {origin}"]
        out.append(f"repositories  {len(repositories)} live local  "
                   f"{sum(row['totals']['files'] for row in repositories)} files  "
                   f"{sum(row['totals']['lines'] for row in repositories)} lines  "
                   f"{len(network['skipped'])} skipped")
        out.append(f"history  {sum(row['repository']['commit_count'] for row in repositories)} retained commits  "
                   f"{len(network['people'])} people active in multiple repositories")
        out.append(f"insights  {len(network['edges'])} uses edges  "
                   f"{sum(edge['version_skew'] for edge in network['edges'])} version-skew edges  "
                   f"{len(network['cross_repository_coupling'])} inferred cross-repository pairs")
        return "\n".join(out) + "\n"
    totals = facts["totals"]
    repository = facts["repository"]
    origin = facts["history"]["origin"]
    out = [f"# {root.name}  insights report  {shown}  git  {origin}"]
    out.append(f"repository  {totals['files']} files  {totals['lines']} lines  "
               f"{totals['types']} types  {totals['methods']} methods/functions")
    out.append(f"history  {repository['commit_count']} commits  first {repository['first_commit'] or '-'}  "
               f"last {repository['last_commit'] or '-'}  active devs 30/90 "
               f"{totals['active_developers_30']}/{totals['active_developers_90']}")
    out.append(f"insights  {len(facts['hotspots'])} hotspots  {len(facts['coupling'])} coupled pairs  "
               f"{facts['knowledge']['loss_files']} knowledge-loss files")
    return "\n".join(out) + "\n"
