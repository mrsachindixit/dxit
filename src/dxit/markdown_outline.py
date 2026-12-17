"""Turn Markdown into a flat outline of headings with line ranges.

Listed: one member per heading, ATX (`#` to `######`) and setext (`===`/`---` under a text line).
`kind` is `section`, `name` the heading text, `signature` the heading line, `start_line` the
heading line, `end_line` the line before the next heading of the same or a higher level (or the
last line), `depth` the level minus one, `parent` the dotted chain of enclosing heading names.

Lines inside fenced code blocks (``` and ~~~) are never headings; front matter (a `---` block that
starts on line 1) is skipped. No tree-sitter: `partial` is always False.
"""

from __future__ import annotations

import re
from dataclasses import replace

from dxit.model import Member, Outline

_ATX = re.compile(r"^(#{1,6})(?:[ \t]+(.*))?$")
_SETEXT = re.compile(r"^[ \t]*(=+|-+)[ \t]*$")
_FENCE = re.compile(r"^ {0,3}(```+|~~~+)")


def _lines(data: bytes) -> list[str]:
    text = data.decode("utf-8", errors="replace")
    if text.startswith("\ufeff"):
        text = text[1:]
    lines = [line.removesuffix("\r") for line in text.split("\n")]
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def _front_matter_end(lines: list[str]) -> int:
    """The index where content begins after a `---` block on line 1; 0 when there is none."""
    if not lines or lines[0].strip() != "---":
        return 0
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            return i + 1
    return 0


def _strip_trailing_hashes(name: str) -> str:
    return re.sub(r"[ \t]+#+$", "", name)


def _heading(lines: list[str], i: int) -> tuple[int, str, str, int] | None:
    """(level, name, signature, lines consumed) of the heading at `i`, or None."""
    line = lines[i]
    m = _ATX.match(line)
    if m:
        raw = m.group(2)
        name = _strip_trailing_hashes(raw.strip()) if raw is not None else ""
        return len(m.group(1)), name, line, 1
    stripped = line.strip()
    if not stripped or i + 1 >= len(lines):
        return None
    under = lines[i + 1]
    mu = _SETEXT.match(under)
    if mu:
        level = 1 if mu.group(1)[0] == "=" else 2
        return level, stripped, line, 2
    return None


def parse_markdown(data: bytes) -> Outline:
    lines = _lines(data)
    if not lines:
        return Outline((), 0, False)
    total = len(lines)
    members: list[Member] = []
    stack: list[tuple[int, int]] = []  # (level, index into members) of open headings
    in_fence = ""
    i = _front_matter_end(lines)
    while i < len(lines):
        line = lines[i]
        if in_fence:
            m = _FENCE.match(line)
            if m and m.group(1)[0] == in_fence:
                in_fence = ""
            i += 1
            continue
        m = _FENCE.match(line)
        if m:
            in_fence = m.group(1)[0]
            i += 1
            continue
        heading = _heading(lines, i)
        if heading is None:
            i += 1
            continue
        level, name, signature, consumed = heading
        line_number = i + 1
        while stack and stack[-1][0] >= level:
            _level, idx = stack.pop()
            members[idx] = replace(members[idx], end_line=line_number - 1)
        parent = ".".join(members[idx].name for _level, idx in stack)
        members.append(Member(kind="section", name=name, signature=signature,
                              start_line=line_number, end_line=line_number,
                              depth=level - 1, parent=parent))
        stack.append((level, len(members) - 1))
        i += consumed
    for _level, idx in stack:
        members[idx] = replace(members[idx], end_line=total)
    return Outline(members=tuple(members), line_count=total, partial=False)
