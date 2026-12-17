"""Turn Java source into a flat outline of members with line ranges."""

from __future__ import annotations

import re
import threading
from functools import lru_cache
from typing import TYPE_CHECKING

from dxit.model import Member, Outline

if TYPE_CHECKING:  # tree-sitter is imported only when a file is actually parsed
    from tree_sitter import Node, Parser

_TYPE_KINDS = {
    "class_declaration": "class",
    "interface_declaration": "interface",
    "enum_declaration": "enum",
    "record_declaration": "record",
    "annotation_type_declaration": "annotation",
}
_ANNOTATIONS = {"annotation", "marker_annotation"}
_COMMENTS = {"line_comment", "block_comment"}
_PARAMETERS = {"formal_parameter", "spread_parameter", "receiver_parameter", "catch_formal_parameter"}
_BOM = b"\xef\xbb\xbf"


@lru_cache(maxsize=1)
def _language():
    import tree_sitter_java
    from tree_sitter import Language

    return Language(tree_sitter_java.language())


_per_thread = threading.local()


def _parser() -> Parser:
    """One parser per thread: a tree-sitter Parser refuses a second parse while one is running
    ("the parser is already in use"), and the hook service answers requests on several threads."""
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


def parse_java(source: bytes) -> Outline:
    if source.startswith(_BOM):
        source = source[len(_BOM):]
    tree = parse_tree(source)
    members: list[Member] = []
    too_deep = False
    try:
        for child in tree.root_node.children:
            _visit(child, source, 0, "", members)
    except RecursionError:  # nesting deeper than Python's stack: keep what was found, say partial
        too_deep = True
    return Outline(
        members=tuple(members),
        line_count=_count_lines(source),
        partial=too_deep or tree.root_node.has_error,
    )


def _count_lines(source: bytes) -> int:
    if not source:
        return 0
    return source.count(b"\n") + (0 if source.endswith(b"\n") else 1)


def _text(source: bytes, start: int, end: int) -> str:
    return source[start:end].decode("utf-8", errors="replace")


def _name(node: Node, source: bytes) -> str | None:
    name_node = node.child_by_field_name("name")
    if name_node is None:
        return None
    return _text(source, name_node.start_byte, name_node.end_byte)


def _visit(node: Node, source: bytes, depth: int, parent: str, out: list[Member]) -> None:
    kind = node.type
    if kind in _TYPE_KINDS:
        name = _name(node, source)
        body = node.child_by_field_name("body")
        if name is None or body is None:
            return
        out.append(_member(_TYPE_KINDS[kind], name, _signature(node, body.start_byte, source),
                           node, depth, parent))
        child_parent = f"{parent}.{name}" if parent else name
        for child in body.children:
            _visit(child, source, depth + 1, child_parent, out)
    elif kind in ("method_declaration", "annotation_type_element_declaration"):
        name = _name(node, source)
        if name is None:
            return
        body = node.child_by_field_name("body")
        end = body.start_byte if body is not None else _before_semicolon(node)
        out.append(_member("method", name, _signature(node, end, source), node, depth, parent))
    elif kind in ("constructor_declaration", "compact_constructor_declaration"):
        name = _name(node, source)
        body = node.child_by_field_name("body")
        if name is None or body is None:
            return
        out.append(_member("constructor", name, _signature(node, body.start_byte, source),
                           node, depth, parent))
    elif kind in ("field_declaration", "constant_declaration"):
        _visit_field(node, source, depth, parent, out)
    elif kind == "enum_constant":
        name = _name(node, source)
        if name is not None:
            out.append(_member("enum_constant", name, name, node, depth, parent))
    elif kind == "static_initializer":
        out.append(_member("initializer", "static", "static {}", node, depth, parent))
    elif kind == "block" and depth > 0:
        out.append(_member("initializer", "instance", "{}", node, depth, parent))
    elif kind in ("enum_body_declarations", "ERROR"):
        # Same level as the enclosing body: members after the enum constants,
        # or members the parser could still recognise inside a broken region.
        for child in node.children:
            _visit(child, source, depth, parent, out)


def _before_semicolon(node: Node) -> int:
    last = node.children[-1] if node.children else None
    if last is not None and last.type == ";":
        return last.start_byte
    return node.end_byte


def _visit_field(node: Node, source: bytes, depth: int, parent: str, out: list[Member]) -> None:
    declarators = node.children_by_field_name("declarator")
    if not declarators:
        return
    # Modifiers and type: everything before the first declarator.
    prefix = _signature(node, declarators[0].start_byte, source)
    for decl in declarators:
        name = _name(decl, source)
        if name is None:
            continue
        dims = "".join(
            _collapse(_text(source, d.start_byte, d.end_byte))
            for d in decl.children if d.type == "dimensions"
        )
        out.append(_member("field", name, f"{prefix} {name}{dims}", node, depth, parent))


def _member(kind: str, name: str, signature: str, node: Node, depth: int, parent: str) -> Member:
    doc_start = doc_end = None
    prev = node.prev_sibling
    if prev is not None and prev.type == "block_comment" and prev.text.startswith(b"/**") and prev.text != b"/**/":
        doc_start, doc_end = prev.start_point.row + 1, prev.end_point.row + 1
    return Member(
        kind=kind,
        name=name,
        signature=signature,
        start_line=node.start_point.row + 1,
        end_line=node.end_point.row + 1,
        depth=depth,
        parent=parent,
        doc_start=doc_start,
        doc_end=doc_end,
    )


def _collapse(text: str) -> str:
    # A line break just inside parentheses is layout, not a space: "(\n  int a\n)" -> "(int a)".
    text = re.sub(r"\(\s*\n\s*", "(", text)
    text = re.sub(r"\s*\n\s*\)", ")", text)
    return re.sub(r"\s+", " ", text).strip()


_DEPRECATED_NAMES = {"Deprecated", "java.lang.Deprecated"}


def _is_deprecated(annotation: Node, source: bytes) -> bool:
    """@Deprecated in any form: with arguments, or written as @java.lang.Deprecated."""
    name = annotation.child_by_field_name("name")
    if name is None:
        return False
    return re.sub(r"\s+", "", _text(source, name.start_byte, name.end_byte)) in _DEPRECATED_NAMES


def _signature(node: Node, end: int, source: bytes) -> str:
    """Source from the node start up to `end`, minus annotations, parameter
    `final` and comments. `@Deprecated` on the declaration becomes a prefix."""
    cuts: list[tuple[int, int]] = []
    deprecated = False

    def walk(n: Node) -> None:
        if n.start_byte >= end:
            return
        if n.type in _ANNOTATIONS or n.type in _COMMENTS:
            cuts.append((n.start_byte, n.end_byte))
        elif (n.type == "final" and n.parent is not None and n.parent.type == "modifiers"
              and n.parent.parent is not None and n.parent.parent.type in _PARAMETERS):
            cuts.append((n.start_byte, n.end_byte))
        else:
            for c in n.children:
                walk(c)

    for child in node.children:
        if child.start_byte >= end:
            break
        if child.type == "modifiers":
            for m in child.children:
                if m.type in _ANNOTATIONS and _is_deprecated(m, source):
                    deprecated = True
        walk(child)

    parts: list[str] = []
    pos = node.start_byte
    for start, stop in sorted(cuts):
        if start < pos:
            continue
        parts.append(_text(source, pos, start))
        pos = stop
        while pos < end and source[pos] in b" \t\r\n":
            pos += 1  # swallow the gap after a removed token
    parts.append(_text(source, pos, end))
    text = _collapse("".join(parts))
    return f"@Deprecated {text}" if deprecated else text
