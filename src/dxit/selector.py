"""Pick members out of an outline by name."""

from __future__ import annotations

from .model import Member, Outline


def _parse(selector: str) -> tuple[str, int | None]:
    name, sep, line_text = selector.rpartition(":")
    if not sep:
        name, line_text = selector, ""
    line: int | None = None
    if sep:
        try:
            line = int(line_text)
        except ValueError:
            raise ValueError(f"malformed selector {selector!r}: line after ':' must be an integer") from None
    if not name.strip():
        raise ValueError(f"malformed selector {selector!r}: empty name")
    return name.strip(), line


def find_members(outline: Outline, selector: str) -> list[Member]:
    name, line = _parse(selector)
    found = []
    for m in outline.members:
        full = f"{m.parent}.{m.name}" if m.parent else m.name
        if full == name or full.endswith("." + name):
            found.append(m)
    if line is not None:
        found = [m for m in found if m.start_line <= line <= m.end_line]
        if len(found) > 1:
            found = [min(found, key=lambda m: m.end_line - m.start_line)]
    return found
