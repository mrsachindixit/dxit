"""dx mcp: the lookup commands as tools over the Model Context Protocol (stdio)."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from ..common import DxError

DESCRIPTION = """Serve dx commands as MCP tools on standard input and output, until standard
input closes. The default offer is brief, callers, implementers, dependents, affected and digest.
--tools all adds impact and the single-file/plumbing commands; --tools small offers only brief,
callers, implementers and digest. Start it with the repository as its working directory (or pass
--root). Each tool answers exactly what the command prints."""


def run(args: argparse.Namespace) -> str:
    if args.root is not None:
        try:
            os.chdir(args.root)
        except OSError as e:
            raise DxError(f"cannot use --root {args.root}: {e.strerror or e}") from None
    from ..mcpserver import serve  # imported late: only this command needs it

    if args.hooks:
        from ..hooks import start_in_background

        print(start_in_background(Path.cwd()), file=sys.stderr)
    serve(sys.stdin.buffer, sys.stdout.buffer, instructions=not args.no_instructions, tools=args.tools)
    return ""


def register(sub) -> None:
    p = sub.add_parser("mcp", help="offer the lookup commands as agent tools (MCP over stdio)", description=DESCRIPTION)
    p.add_argument("--root", metavar="FOLDER", help="change to this folder before serving (default: the current folder)")
    p.add_argument("--no-instructions", action="store_true", help="leave the usage text out of the initialize answer")
    p.add_argument("--tools", choices=("core", "all", "small"), default="core",
                   help="offer the core tools (default: brief, callers, implementers, dependents, affected, digest), "
                        "every lookup tool (all), or brief, callers, implementers, digest (small)")
    p.add_argument("--hooks", action="store_true",
                   help="also serve this project's hooks (see dx hooks install) while the server runs")
    p.set_defaults(func=run)
