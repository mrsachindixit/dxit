"""dx at / dx where: single-answer lookups on a supported source file."""

from __future__ import annotations

import argparse

from ..common import DxError, open_source
from ..render import render_candidate_line, render_outline_line
from ..selector import find_members


def _split_target(file_arg: str, line_arg: str | None) -> tuple[str, str]:
    """Split `FILE:LINE` on the last colon, only when what follows is all digits."""
    if line_arg is not None:
        return file_arg, line_arg
    head, sep, tail = file_arg.rpartition(":")
    if sep and head and tail.isascii() and tail.isdigit():
        return head, tail
    raise DxError("missing line number (use: dx at FILE:LINE or dx at FILE LINE)")


def _run_at(args: argparse.Namespace) -> str:
    file_arg, line_text = _split_target(args.file, args.line)
    _file, shown, _data, outline, origin = open_source(file_arg)
    try:
        line = int(line_text.strip())
    except ValueError:
        raise DxError(f"'{line_text}' is not a line number") from None
    if not 1 <= line <= outline.line_count:
        raise DxError(f"line {line} is outside {shown} ({outline.line_count} lines)")
    rows = [f"# {shown}  line {line}  syntax  {origin}"]
    containing = [m for m in outline.members if m.start_line <= line <= m.end_line]
    if containing:
        rows.extend(render_outline_line(m) for m in containing)
    else:
        rows.append(f"no member contains line {line}")
    documented = [
        m for m in outline.members
        if m.doc_start is not None and m.doc_end is not None and m.doc_start <= line <= m.doc_end
    ]
    if documented:
        rows.append("doc of: " + render_outline_line(documented[0]).strip())
    if not containing:
        # a line no member contains sits between top-level types
        top = [m for m in outline.members if m.depth == 0]
        above = [m for m in top if m.end_line < line]
        below = [m for m in top if m.start_line > line]
        if above:
            rows.append("before: " + render_outline_line(max(above, key=lambda m: m.end_line)).strip())
        if below:
            rows.append("after: " + render_outline_line(min(below, key=lambda m: m.start_line)).strip())
    return "\n".join(rows) + "\n"


def _run_where(args: argparse.Namespace) -> str:
    _file, shown, _data, outline, origin = open_source(args.file)
    try:
        found = find_members(outline, args.member)
    except ValueError as e:
        raise DxError(str(e)) from None
    if not found:
        raise DxError(f"no member '{args.member}' in {shown} (try: dx outline {shown})")
    noun = "match" if len(found) == 1 else "matches"
    rows = [f"# {shown}  {args.member}  {len(found)} {noun}  syntax  {origin}"]
    rows.extend(render_candidate_line(m, with_doc=True) for m in found)
    return "\n".join(rows) + "\n"


def run(args: argparse.Namespace) -> str:
    return _run_at(args) if args.command == "at" else _run_where(args)


def register(sub) -> None:
    p_at = sub.add_parser("at", help="which members contain a line")
    p_at.add_argument("file", help="FILE:LINE, or FILE followed by LINE")
    p_at.add_argument("line", nargs="?", help="line number (when not given as FILE:LINE)")
    p_at.set_defaults(func=run)
    p_where = sub.add_parser("where", help="where a member starts and ends, without its body")
    p_where.add_argument("file")
    p_where.add_argument("member", help="NAME, Dotted.NAME, or either followed by :LINE")
    p_where.set_defaults(func=run)
