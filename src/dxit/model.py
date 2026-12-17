"""Data model for source outlines."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class Member:
    # class | interface | struct | enum | trait | impl | record | object | type | annotation |
    # function | method | constructor | field | property | enum_constant | initializer | constant
    kind: str
    name: str
    signature: str
    start_line: int  # 1-based, decorators/attributes/annotations included, doc comment excluded
    end_line: int  # 1-based, inclusive
    depth: int  # 0 for a top-level type
    parent: str  # dotted names of enclosing types, "" at top level
    doc_start: int | None = None
    doc_end: int | None = None


@dataclass(frozen=True)
class Outline:
    members: tuple[Member, ...]
    line_count: int
    partial: bool

    def to_json(self) -> str:
        return json.dumps(
            {
                "members": [asdict(m) for m in self.members],
                "line_count": self.line_count,
                "partial": self.partial,
            }
        )

    @staticmethod
    def from_json(text: str) -> "Outline":
        data = json.loads(text)
        return Outline(
            members=tuple(Member(**m) for m in data["members"]),
            line_count=data["line_count"],
            partial=data["partial"],
        )
