"""dx setup: configure Claude Code, OpenCode or Copilot CLI for dx in this project."""

from __future__ import annotations

import argparse
from pathlib import Path

from ..common import DxError

DESCRIPTION = """Configure an agent host for dx in this project with zero default idle MCP schema tax.
By default: installs lightweight on-demand slash commands (/dx-impact, /dx-brief), a short 5-line note
in CLAUDE.md (claude) or AGENTS.md (opencode/copilot) so the agent knows dx is available, and for
Claude Code and OpenCode, silent-when-clean hooks (syntax errors, public signature blast radius, >=60%
git coupling, and silent Bash digest rewriting for mvn/gradle/pytest). Always-on MCP server
configuration (.mcp.json / opencode.json) is intentionally off by default; pass --mcp to opt in. Pass
--no-note to skip CLAUDE.md / AGENTS.md. Files are merged, never replaced; --dry-run shows the changes
only."""


def run(args: argparse.Namespace) -> str:
    from ..setup import run_setup

    root = Path(args.root) if args.root else Path.cwd()
    if not root.is_dir():
        raise DxError(f"not a folder: {root}")
    return run_setup(
        args.host,
        root,
        hooks=not args.no_hooks,
        note=args.note,
        grep=args.grep,
        dry_run=args.dry_run,
        mcp=args.mcp,
        skills=not args.no_skills,
    )


def register(sub) -> None:
    p = sub.add_parser("setup", help="configure Claude Code, OpenCode or Copilot CLI for dx in this project",
                       description=DESCRIPTION)
    p.add_argument("--host", choices=("claude", "opencode", "copilot"), required=True)
    p.add_argument("--mcp", action="store_true",
                   help="opt in to installing the always-on MCP server config (off by default to avoid idle schema tax)")
    p.add_argument("--no-hooks", action="store_true", help="leave the hooks out")
    p.add_argument("--no-skills", action="store_true", help="skip installing the /dx-impact and /dx-brief commands")
    p.add_argument("--note", action=argparse.BooleanOptionalAction, default=True,
                   help="add a short note to CLAUDE.md (claude) or AGENTS.md (opencode/copilot) so the agent knows "
                        "dx is installed (on by default; pass --no-note to skip)")
    p.add_argument("--grep", action="store_true", help="hooks: also annotate supported-source grep hits")
    p.add_argument("--dry-run", action="store_true", help="print what would change, write nothing")
    p.add_argument("--root", metavar="FOLDER", help="the project folder (default: the current folder)")
    p.set_defaults(func=run)
