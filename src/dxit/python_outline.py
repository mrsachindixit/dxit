"""Turn Python source into a flat outline of members with line ranges.

Listed: every `class` and `def` (also `async def`, and those nested in classes, functions and
compound statements such as `if`, `try` and `with`), and module-level assignments to UPPER_CASE
names (`NAME = ...`, `NAME: type = ...`, each name of `A = B = ...` and of `A, B = ...`). A
decorated definition starts at its first decorator. A member ends at its last statement: comments
after it are not part of it. Kinds: class | method (a def directly in a class body) | function
(any other def) | constant.
"""

from __future__ import annotations

import re
import threading
from functools import lru_cache
from typing import TYPE_CHECKING

from dxit.model import Member, Outline

if TYPE_CHECKING:  # tree-sitter is imported only when a file is actually parsed
    from tree_sitter import Node, Parser

_BOM = b"\xef\xbb\xbf"
CONSTANT = re.compile(r"_*[A-Z][A-Z0-9_]*")
# Statements whose blocks can hold a class or def (not expressions: no def lives in one).
_COMPOUND = frozenset({
    "block", "if_statement", "elif_clause", "else_clause", "try_statement", "except_clause",
    "except_group_clause", "finally_clause", "with_statement", "for_statement", "while_statement",
    "match_statement", "case_clause", "ERROR",
})


@lru_cache(maxsize=1)
def _language():
    import tree_sitter_python
    from tree_sitter import Language

    return Language(tree_sitter_python.language())


_per_thread = threading.local()


def _parser() -> Parser:
    """One parser per thread (a tree-sitter Parser refuses a second parse while one runs)."""
    parser = getattr(_per_thread, "parser", None)
    if parser is None:
        from tree_sitter import Parser

        parser = _per_thread.parser = Parser(_language())
    return parser


def parse_tree(source: bytes):
    """The tree-sitter tree of `source` (a leading BOM removed by the caller)."""
    return _parser().parse(source)


def parse_python(source: bytes) -> Outline:
    if source.startswith(_BOM):
        source = source[len(_BOM):]
    tree = parse_tree(source)
    members: list[Member] = []
    too_deep = False
    try:
        for child in tree.root_node.children:
            _visit(child, source, 0, "", False, members, top=True)
    except RecursionError:  # nesting deeper than Python's stack: keep what was found, say partial
        too_deep = True
    return Outline(members=tuple(members), line_count=_count_lines(source),
                   partial=too_deep or tree.root_node.has_error)


def _count_lines(source: bytes) -> int:
    if not source:
        return 0
    return source.count(b"\n") + (0 if source.endswith(b"\n") else 1)


def _text(source: bytes, start: int, end: int) -> str:
    return source[start:end].decode("utf-8", errors="replace")


def _visit(node: Node, source: bytes, depth: int, parent: str, in_class: bool, out: list[Member],
           top: bool = False) -> None:
    kind = node.type
    if kind == "decorated_definition":
        definition = node.child_by_field_name("definition")
        if definition is not None:
            _definition(definition, node, source, depth, parent, in_class, out)
    elif kind in ("function_definition", "class_definition"):
        _definition(node, node, source, depth, parent, in_class, out)
    elif kind == "expression_statement" and top:
        for child in node.children:
            if child.type == "assignment":
                _constants(child, node, source, out)
    elif kind in _COMPOUND:
        for child in node.children:
            _visit(child, source, depth, parent, in_class, out, top=top and kind == "ERROR")


def _definition(node: Node, outer: Node, source: bytes, depth: int, parent: str, in_class: bool,
                out: list[Member]) -> None:
    name_node = node.child_by_field_name("name")
    body = node.child_by_field_name("body")
    if name_node is None:
        return
    name = _text(source, name_node.start_byte, name_node.end_byte)
    is_class = node.type == "class_definition"
    kind = "class" if is_class else ("method" if in_class else "function")
    end = body.start_byte if body is not None else node.end_byte
    out.append(Member(kind=kind, name=name, signature=_signature(node, end, source),
                      start_line=outer.start_point.row + 1, end_line=_last_row(node) + 1,
                      depth=depth, parent=parent))
    if body is not None:
        child_parent = f"{parent}.{name}" if parent else name
        for child in body.children:
            _visit(child, source, depth + 1, child_parent, is_class, out)


def _last_row(node: Node) -> int:
    """The row of the last token of `node` that is not a comment."""
    while True:
        children = [c for c in node.children if c.type != "comment"]
        if not children:
            return node.end_point.row
        node = children[-1]


def _constants(assignment: Node, statement: Node, source: bytes, out: list[Member]) -> None:
    """The UPPER_CASE names a module-level assignment binds, with a value."""
    while assignment is not None and assignment.type == "assignment":
        left = assignment.child_by_field_name("left")
        right = assignment.child_by_field_name("right")
        if left is None or right is None:
            return
        annotation = assignment.child_by_field_name("type")
        if left.type == "identifier":
            names = [left]
        elif left.type in ("pattern_list", "tuple_pattern", "list_pattern"):
            names = [c for c in left.children if c.type == "identifier"]
        else:
            names = []
        for n in names:
            name = _text(source, n.start_byte, n.end_byte)
            if CONSTANT.fullmatch(name):
                signature = name
                if annotation is not None:
                    signature += ": " + _collapse(_text(source, annotation.start_byte, annotation.end_byte))
                out.append(Member(kind="constant", name=name, signature=signature,
                                  start_line=statement.start_point.row + 1,
                                  end_line=_last_row(statement) + 1, depth=0, parent=""))
        assignment = right  # A = B = value: B is bound too


def _collapse(text: str) -> str:
    # A line break just inside brackets is layout, not a space: "(\n  a,\n)" -> "(a)".
    text = re.sub(r"([(\[])\s*\n\s*", r"\1", text)
    text = re.sub(r",?\s*\n\s*([)\]])", r"\1", text)
    return re.sub(r"\s+", " ", text).strip()


def _signature(node: Node, end: int, source: bytes) -> str:
    """Source from `def`/`class` (or `async`) up to the `:` before the body, without comments."""
    stop = end
    for child in node.children:
        if child.start_byte >= end:
            break
        if child.type == ":":
            stop = child.start_byte
    cuts: list[tuple[int, int]] = []

    def walk(n: Node) -> None:
        if n.start_byte >= stop:
            return
        if n.type == "comment":
            cuts.append((n.start_byte, n.end_byte))
            return
        for c in n.children:
            walk(c)

    walk(node)
    parts: list[str] = []
    pos = node.start_byte
    for start, finish in sorted(cuts):
        if start < pos:
            continue
        parts.append(_text(source, pos, start))
        pos = finish
    parts.append(_text(source, pos, stop))
    return _collapse("".join(parts))
