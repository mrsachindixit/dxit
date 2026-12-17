"""dx impact and dx brief: unified semantic and evolutionary change-impact analysis."""

from __future__ import annotations

import argparse
import json

from ..common import find_root

IMPACT_DESCRIPTION = """Compute deterministic change impact: changed public signatures, exact bytecode
callers and implementers (when compiled classes exist), local and cross-repo dependents, version skew,
strong git change coupling (>=60% co-change missing from the diff), and affected tests. Defaults to the
working tree since HEAD; pass --base <ref> for <base>..HEAD, or pass file paths or a symbol (Class.method)."""

BRIEF_DESCRIPTION = """Compact executive summary of change impact (same engine as dx impact, trimmed for
fast terminal review or on-demand agent context)."""


def _add_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("targets", nargs="*",
                        help="optional file paths or a symbol (Class.method / Type); default: working tree")
    parser.add_argument("--base", metavar="REF", help="compare <REF>..HEAD instead of the working tree")
    parser.add_argument("--depth", type=int, default=1, help="dependent hops to follow (1 to 5, default 1)")
    parser.add_argument("--no-repos", action="store_true", help="skip linked and imported cross-repo checks")
    parser.add_argument("--classes", action="append", metavar="PATH",
                        help="compiled class folder or jar (repeatable); default: build output folders")
    parser.add_argument("--scip", metavar="FILE",
                        help="SCIP index file (index.scip) for exact cross-language callers/implementers")
    parser.add_argument("--lsp", action="store_true",
                        help="opt in to querying an installed local LSP server (read-only over stdio)")
    parser.add_argument("--json", action="store_true", help="print structured JSON")
    parser.set_defaults(func=run)


def register(sub) -> None:
    p_impact = sub.add_parser("impact", help="semantic and evolutionary blast radius of a change or symbol",
                              description=IMPACT_DESCRIPTION)
    _add_options(p_impact)

    p_brief = sub.add_parser("brief", help="compact change-impact brief (callers, coupling, cross-repo, tests)",
                             description=BRIEF_DESCRIPTION)
    _add_options(p_brief)


def run(args: argparse.Namespace) -> str:
    from ..impact import analyze_impact, format_impact

    root = find_root(None)
    report = analyze_impact(
        root,
        targets=args.targets or None,
        base=args.base,
        depth=args.depth,
        include_repos=not args.no_repos,
        classes=args.classes,
        scip_file=args.scip,
        use_lsp=args.lsp,
    )
    if args.json:
        return json.dumps(report, indent=2, ensure_ascii=True) + "\n"
    return format_impact(report, command=args.command, brief=args.command == "brief")
