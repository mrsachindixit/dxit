"""Turn Kotlin source into a flat outline of members with line ranges.

Listed: every `class` (also `data`, `sealed`, `annotation`, `value` and `inner` classes),
`interface`, `enum class` and `object` (including `companion object`), every `typealias`
(`type`), every `fun` (`function` at top level, `method` in a type), every `val`/`var`
(`property`), every secondary `constructor` and every enum entry (`enum_constant`). The primary
constructor's `val`/`var` parameters are part of the class header and are not listed
separately. A member ends at its closing brace or at its body expression. KDoc (`/** ... */`)
directly above is recorded. Kinds: class | interface | enum | object | type | function |
method | constructor | property | enum_constant.

own-parser check pending: no kotlinc on the build laptop.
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


@lru_cache(maxsize=1)
def _language():
    import tree_sitter_kotlin
    from tree_sitter import Language

    return Language(tree_sitter_kotlin.language())


_per_thread = threading.local()


def _parser() -> Parser:
    parser = getattr(_per_thread, "parser", None)
    if parser is None:
        from tree_sitter import Parser

        parser = _per_thread.parser = Parser(_language())
    return parser


def parse_tree(source: bytes):
    """The tree-sitter tree of `source` (a leading BOM removed by this function)."""
    if source.startswith(_BOM):
        source = source[len(_BOM):]
    return _parser().parse(source)


def parse_kotlin(source: bytes) -> Outline:
    if source.startswith(_BOM):
        source = source[len(_BOM):]
    tree = parse_tree(source)
    members: list[Member] = []
    too_deep = False
    try:
        for child in tree.root_node.children:
            _visit(child, source, 0, "", members, False)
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


def _child_of_type(node: Node, kind: str) -> Node | None:
    for c in node.children:
        if c.type == kind:
            return c
    return None


def _name(node: Node, source: bytes) -> str | None:
    name_node = node.child_by_field_name("name")
    if name_node is None:
        return None
    return _text(source, name_node.start_byte, name_node.end_byte)


def _first_identifier(node: Node, source: bytes) -> str | None:
    for c in node.children:
        if c.type == "identifier":
            return _text(source, c.start_byte, c.end_byte)
    return None


def _child_parent(parent: str, name: str) -> str:
    return f"{parent}.{name}" if parent else name


def _visit(node: Node, source: bytes, depth: int, parent: str, out: list[Member], in_type: bool) -> None:
    kind = node.type
    if kind == "class_declaration":
        _class(node, source, depth, parent, out)
    elif kind == "object_declaration":
        _object(node, source, depth, parent, out)
    elif kind == "function_declaration":
        _function(node, source, depth, parent, out, in_type)
    elif kind == "property_declaration":
        _property(node, source, depth, parent, out)
    elif kind == "secondary_constructor":
        _constructor(node, source, depth, parent, out)
    elif kind == "type_alias":
        _type_alias(node, source, depth, parent, out)
    elif kind == "enum_entry":
        _enum_entry(node, source, depth, parent, out)
    else:
        for c in node.children:
            _visit(c, source, depth, parent, out, in_type)


def _class(node: Node, source: bytes, depth: int, parent: str, out: list[Member]) -> None:
    name = _name(node, source)
    if name is None:
        return
    body = _type_body(node)
    end = body.start_byte if body is not None else node.end_byte
    out.append(_member(_class_kind(node), name, _signature(node, end, source), node, depth, parent))
    if body is not None:
        child_parent = _child_parent(parent, name)
        for c in body.children:
            _visit(c, source, depth + 1, child_parent, out, True)


def _object(node: Node, source: bytes, depth: int, parent: str, out: list[Member]) -> None:
    name = _name(node, source)
    if name is None:
        return
    body = _type_body(node)
    end = body.start_byte if body is not None else node.end_byte
    out.append(_member("object", name, _signature(node, end, source), node, depth, parent))
    if body is not None:
        child_parent = _child_parent(parent, name)
        for c in body.children:
            _visit(c, source, depth + 1, child_parent, out, True)


def _function(node: Node, source: bytes, depth: int, parent: str, out: list[Member], in_type: bool) -> None:
    name = _name(node, source)
    if name is None:
        return
    body = _child_of_type(node, "function_body")
    end = body.start_byte if body is not None else node.end_byte
    out.append(_member("method" if in_type else "function", name, _signature(node, end, source),
                       node, depth, parent))


def _property(node: Node, source: bytes, depth: int, parent: str, out: list[Member]) -> None:
    var = _child_of_type(node, "variable_declaration")
    name = _first_identifier(var, source) if var is not None else None
    if name is None:
        return
    out.append(_member("property", name, _signature(node, _property_end(node), source), node, depth, parent))


def _constructor(node: Node, source: bytes, depth: int, parent: str, out: list[Member]) -> None:
    name = parent.rsplit(".", 1)[-1] if parent else None
    if not name:
        return
    body = _child_of_type(node, "block")
    end = body.start_byte if body is not None else node.end_byte
    out.append(_member("constructor", name, _signature(node, end, source), node, depth, parent))


def _type_alias(node: Node, source: bytes, depth: int, parent: str, out: list[Member]) -> None:
    name = _first_identifier(node, source)
    if name is None:
        return
    out.append(_member("type", name, _signature(node, node.end_byte, source), node, depth, parent))


def _enum_entry(node: Node, source: bytes, depth: int, parent: str, out: list[Member]) -> None:
    name = _first_identifier(node, source)
    if name is None:
        return
    out.append(_member("enum_constant", name, _signature(node, node.end_byte, source), node, depth, parent))


def _type_body(node: Node) -> Node | None:
    for c in node.children:
        if c.type in ("class_body", "enum_class_body"):
            return c
    return None


def _class_kind(node: Node) -> str:
    for c in node.children:
        if c.type == "interface":
            return "interface"
    for c in node.children:
        if c.type == "modifiers":
            for m in c.children:
                if m.type == "class_modifier" and m.text == b"enum":
                    return "enum"
    return "class"


def _property_end(node: Node) -> int:
    for c in node.children:
        if c.type in ("getter", "setter"):
            return c.start_byte
    for c in node.children:
        if c.type == "=":
            return c.start_byte
    return node.end_byte


def _member(kind: str, name: str, signature: str, node: Node, depth: int, parent: str) -> Member:
    doc_start, doc_end = _doc_range(node)
    return Member(kind=kind, name=name, signature=signature,
                  start_line=node.start_point.row + 1, end_line=node.end_point.row + 1,
                  depth=depth, parent=parent, doc_start=doc_start, doc_end=doc_end)


def _is_doc(node: Node) -> bool:
    return node.type == "block_comment" and node.text.startswith(b"/**")


def _doc_range(node: Node) -> tuple[int | None, int | None]:
    """The (start, end) lines of the KDoc (`/** ... */`) run directly above `node`."""
    prev = node.prev_sibling
    if prev is None or not _is_doc(prev):
        return None, None
    run = [prev]
    while run[-1].prev_sibling is not None and _is_doc(run[-1].prev_sibling):
        run.append(run[-1].prev_sibling)
    return run[-1].start_point.row + 1, prev.end_point.row + 1


def _collapse(text: str) -> str:
    text = re.sub(r"([(\[])\s*\n\s*", r"\1", text)
    text = re.sub(r",?\s*\n\s*([)\]])", r"\1", text)
    return re.sub(r"\s+", " ", text).strip()


def _signature(node: Node, end: int, source: bytes) -> str:
    """Source from the node start up to `end`, annotations and comments removed, whitespace collapsed."""
    cuts: list[tuple[int, int]] = []

    def walk(n: Node) -> None:
        if n.start_byte >= end:
            return
        if n.type in ("annotation", "line_comment", "block_comment"):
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
        while pos < end and source[pos] in b" \t\r\n":
            pos += 1
    parts.append(_text(source, pos, end))
    return _collapse("".join(parts))
