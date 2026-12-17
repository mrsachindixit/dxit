"""Exact text formats printed by dx."""

from __future__ import annotations

from .model import Member, Outline


def _range(start: int, end: int) -> str:
    return f"L{start}" if start == end else f"L{start}-L{end}"


def render_outline(path: str, outline: Outline, origin: str) -> str:
    header = f"# {path}  {outline.line_count} lines  syntax  {origin}"
    if outline.partial:
        header += "  partial"
    rows = [header]
    for m in outline.members:
        rows.append(f"{'  ' * m.depth}{m.signature}  {_range(m.start_line, m.end_line)}")
    return "\n".join(rows) + "\n"


def render_slice(
    path: str, selector: str, member: Member, file_lines: list[str], origin: str, with_doc: bool
) -> str:
    header = f"# {path}  {selector}  {_range(member.start_line, member.end_line)}  syntax  {origin}"
    has_doc = member.doc_start is not None and member.doc_end is not None
    if has_doc:
        header += "  doc:" + _range(member.doc_start, member.doc_end)
    first = member.doc_start if (with_doc and has_doc) else member.start_line
    rows = [header]
    for n in range(first, member.end_line + 1):
        rows.append(f"{n}\t{file_lines[n - 1]}")
    return "\n".join(rows) + "\n"


def render_candidates(path: str, selector: str, candidates: list[Member], origin: str) -> str:
    rows = [f"# {path}  {selector}  {len(candidates)} candidates  syntax  {origin}"]
    for m in candidates:
        rows.append(f"{m.name}:{m.start_line}  {m.signature}  {_range(m.start_line, m.end_line)}")
    return "\n".join(rows) + "\n"


def render_outline_line(m: Member) -> str:
    """One member in the outline's line format, indented by depth."""
    return f"{'  ' * m.depth}{m.signature}  {_range(m.start_line, m.end_line)}"


def render_candidate_line(m: Member, with_doc: bool = False) -> str:
    """One member in the candidate format, with its documentation-comment range when asked."""
    row = f"{m.name}:{m.start_line}  {m.signature}  {_range(m.start_line, m.end_line)}"
    if with_doc and m.doc_start is not None and m.doc_end is not None:
        row += "  doc:" + _range(m.doc_start, m.doc_end)
    return row
