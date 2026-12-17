"""Turn C# source into a flat outline of members with line ranges.

Listed: every `class`, `interface`, `struct`, `enum`, `record` and `delegate` (a `type`), every
`method`, `constructor`, `property` and `field`, and the `enum` constants (`enum_constant`).
A `namespace` is a container, not a member: its members are visited at the same depth. A member
starts at its `[attribute]` and ends at its closing brace or its `;`. Doc comments (`///` and
`/** ... */`) directly above are recorded. Kinds: class | interface | struct | enum | record |
type | method | constructor | property | field | enum_constant.

own-parser check pending: no csc on the build laptop.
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

_TYPE_KINDS = {
    "class_declaration": "class",
    "interface_declaration": "interface",
    "struct_declaration": "struct",
    "enum_declaration": "enum",
    "record_declaration": "record",
}

_BODY_KINDS = ("block", "accessor_list", "arrow_expression_clause")


@lru_cache(maxsize=1)
def _language():
    import tree_sitter_c_sharp
    from tree_sitter import Language

    return Language(tree_sitter_c_sharp.language())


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


def parse_csharp(source: bytes) -> Outline:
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
    return Outline(members=tuple(members), line_count=_count_lines(source),
                   partial=too_deep or tree.root_node.has_error)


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


def _child_parent(parent: str, name: str) -> str:
    return f"{parent}.{name}" if parent else name


def _visit(node: Node, source: bytes, depth: int, parent: str, out: list[Member]) -> None:
    kind = node.type
    if kind in _TYPE_KINDS:
        _type_like(node, source, depth, parent, out)
    elif kind == "delegate_declaration":
        _item(node, source, depth, parent, out, "type", semicolon=True)
    elif kind == "method_declaration":
        _body_item(node, source, depth, parent, out, "method")
    elif kind == "constructor_declaration":
        _body_item(node, source, depth, parent, out, "constructor")
    elif kind in ("operator_declaration", "conversion_operator_declaration", "destructor_declaration"):
        _body_item(node, source, depth, parent, out, "method")
    elif kind in ("property_declaration", "indexer_declaration"):
        _body_item(node, source, depth, parent, out, "property")
    elif kind == "field_declaration":
        _field(node, source, depth, parent, out)
    elif kind == "enum_member_declaration":
        _item(node, source, depth, parent, out, "enum_constant")
    elif kind in ("namespace_declaration", "declaration_list", "compilation_unit", "ERROR"):
        for c in node.children:
            _visit(c, source, depth, parent, out)


def _type_like(node: Node, source: bytes, depth: int, parent: str, out: list[Member]) -> None:
    name = _name(node, source)
    if name is None:
        return
    body = node.child_by_field_name("body")
    end = body.start_byte if body is not None else _semicolon(node)
    out.append(_member(_TYPE_KINDS[node.type], name, _signature(node, end, source), node, depth, parent))
    if body is not None:
        child_parent = _child_parent(parent, name)
        for c in body.children:
            _visit(c, source, depth + 1, child_parent, out)


def _body_item(node: Node, source: bytes, depth: int, parent: str, out: list[Member], kind: str) -> None:
    name = _name(node, source)
    if name is None:
        return
    end = _body_start(node)
    if end is None:
        end = _semicolon(node)
    out.append(_member(kind, name, _signature(node, end, source), node, depth, parent))


def _field(node: Node, source: bytes, depth: int, parent: str, out: list[Member]) -> None:
    var_decl = next((c for c in node.children if c.type == "variable_declaration"), None)
    if var_decl is None:
        return
    decls = [c for c in var_decl.children if c.type == "variable_declarator"]
    if not decls:
        return
    prefix = _signature(node, decls[0].start_byte, source).strip()
    for decl in decls:
        name_node = decl.child_by_field_name("name")
        if name_node is None:
            continue
        name = _text(source, name_node.start_byte, name_node.end_byte)
        sig = f"{prefix} {name}" if prefix else name
        out.append(_member("field", name, sig, node, depth, parent))


def _item(node: Node, source: bytes, depth: int, parent: str, out: list[Member], kind: str,
          semicolon: bool = False) -> None:
    name = _name(node, source)
    if name is None:
        return
    end = _semicolon(node) if semicolon else node.end_byte
    out.append(_member(kind, name, _signature(node, end, source), node, depth, parent))


def _body_start(node: Node) -> int | None:
    for child in node.children:
        if child.type in _BODY_KINDS:
            return child.start_byte
    return None


def _semicolon(node: Node) -> int:
    for child in node.children:
        if child.type == ";":
            return child.start_byte
    return node.end_byte


def _member(kind: str, name: str, signature: str, node: Node, depth: int, parent: str) -> Member:
    doc_start, doc_end = _doc_range(node)
    return Member(kind=kind, name=name, signature=signature,
                  start_line=node.start_point.row + 1, end_line=node.end_point.row + 1,
                  depth=depth, parent=parent, doc_start=doc_start, doc_end=doc_end)


def _is_doc(node: Node) -> bool:
    return node.type == "comment" and (node.text.startswith(b"///") or node.text.startswith(b"/**"))


def _doc_range(node: Node) -> tuple[int | None, int | None]:
    """The (start, end) lines of the `///` / `/**` doc run directly above `node`."""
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
    """Source from the node start up to `end`, attributes and comments removed, whitespace collapsed."""
    cuts: list[tuple[int, int]] = []

    def walk(n: Node) -> None:
        if n.start_byte >= end:
            return
        if n.type in ("attribute_list", "comment"):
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
