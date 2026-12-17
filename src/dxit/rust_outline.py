"""Turn Rust source into a flat outline of members with line ranges.

Listed: every `struct`, `enum`, `trait`, `impl` block, `type` alias and associated type, every
free function (`function`) and every method in an `impl` or `trait` (`method`), struct fields
(`field`), enum variants (`enum_constant`) and top-level `const`/`static` (`field`). A `mod`
block is not listed (it is a container, not a type); its members are visited at the same
depth. An `impl` is named after the type it implements. A member starts at its first
attribute (`#[...]`, which tree-sitter parses as a sibling) and ends at its closing brace or
its `;`. Doc comments (`///` and `/** ... */`) directly above are recorded; `//!` and `/*!`
document the enclosing item and are not attached. Kinds: struct | enum | trait | impl | type
| function | method | field | enum_constant.

own-parser check pending: no rustc on the build laptop.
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
    "struct_item": "struct",
    "enum_item": "enum",
    "trait_item": "trait",
    "impl_item": "impl",
    "union_item": "struct",
}


@lru_cache(maxsize=1)
def _language():
    import tree_sitter_rust
    from tree_sitter import Language

    return Language(tree_sitter_rust.language())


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


def parse_rust(source: bytes) -> Outline:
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


def _name(node: Node, source: bytes) -> str | None:
    name_node = node.child_by_field_name("name")
    if name_node is None:
        return None
    return _text(source, name_node.start_byte, name_node.end_byte)


def _child_parent(parent: str, name: str) -> str:
    return f"{parent}.{name}" if parent else name


def _visit(node: Node, source: bytes, depth: int, parent: str, out: list[Member], in_impl_trait: bool) -> None:
    kind = node.type
    if kind in _TYPE_KINDS:
        _type_like(node, source, depth, parent, out)
    elif kind == "type_item":
        _item(node, source, depth, parent, out, "type", semicolon=True)
    elif kind == "associated_type":
        _item(node, source, depth, parent, out, "type", semicolon=True)
    elif kind == "function_item":
        _function(node, source, depth, parent, out, in_impl_trait)
    elif kind == "function_signature_item":  # a trait method with no body
        _item(node, source, depth, parent, out, "method", semicolon=True)
    elif kind == "field_declaration":
        _item(node, source, depth, parent, out, "field")
    elif kind == "enum_variant":
        _item(node, source, depth, parent, out, "enum_constant")
    elif kind in ("const_item", "static_item"):
        _item(node, source, depth, parent, out, "constant", semicolon=True)
    elif kind == "mod_item":  # a container, not a member: visit its body at the same depth
        body = node.child_by_field_name("body")
        if body is not None:
            for c in body.children:
                _visit(c, source, depth, parent, out, False)
    else:  # attributes, uses, macros, error recovery: descend without listing
        for c in node.children:
            _visit(c, source, depth, parent, out, in_impl_trait)


def _type_like(node: Node, source: bytes, depth: int, parent: str, out: list[Member]) -> None:
    if node.type == "impl_item":
        name = _impl_name(node, source)
    else:
        name = _name(node, source)
    if name is None:
        return
    body = node.child_by_field_name("body")
    end = body.start_byte if body is not None else node.end_byte
    out.append(_member(_TYPE_KINDS[node.type], name, _signature(node, end, source), node, depth, parent))
    if body is not None:
        child_parent = _child_parent(parent, name)
        in_impl_trait = node.type in ("trait_item", "impl_item")
        for c in body.children:
            _visit(c, source, depth + 1, child_parent, out, in_impl_trait)


def _impl_name(node: Node, source: bytes) -> str | None:
    type_node = node.child_by_field_name("type")
    if type_node is None:
        return None
    for n in _walk(type_node):
        if n.type in ("type_identifier", "identifier"):
            return _text(source, n.start_byte, n.end_byte)
    return _collapse(_text(source, type_node.start_byte, type_node.end_byte))


def _function(node: Node, source: bytes, depth: int, parent: str, out: list[Member], in_impl_trait: bool) -> None:
    name = _name(node, source)
    if name is None:
        return
    body = node.child_by_field_name("body")
    end = body.start_byte if body is not None else node.end_byte
    kind = "method" if in_impl_trait else "function"
    out.append(_member(kind, name, _signature(node, end, source), node, depth, parent))


def _item(node: Node, source: bytes, depth: int, parent: str, out: list[Member], kind: str,
          semicolon: bool = False) -> None:
    name = _name(node, source)
    if name is None:
        return
    end = _semicolon(node) if semicolon else node.end_byte
    out.append(_member(kind, name, _signature(node, end, source), node, depth, parent))


def _walk(node: Node):
    yield node
    for c in node.children:
        yield from _walk(c)


def _leading_attributes(node: Node) -> list[Node]:
    attrs: list[Node] = []
    prev = node.prev_sibling
    while prev is not None and prev.type == "attribute_item":
        attrs.append(prev)
        prev = prev.prev_sibling
    attrs.reverse()
    return attrs


def _member(kind: str, name: str, signature: str, node: Node, depth: int, parent: str) -> Member:
    attrs = _leading_attributes(node)
    doc_start, doc_end = _doc_range(node)
    return Member(kind=kind, name=name, signature=signature,
                  start_line=attrs[0].start_point.row + 1 if attrs else node.start_point.row + 1,
                  end_line=node.end_point.row + 1, depth=depth, parent=parent,
                  doc_start=doc_start, doc_end=doc_end)


def _is_doc(node: Node) -> bool:
    if node.type == "line_comment":
        return node.text.startswith(b"///")
    if node.type == "block_comment":
        return node.text.startswith(b"/**")
    return False


def _doc_range(node: Node) -> tuple[int | None, int | None]:
    """The (start, end) lines of the `///` / `/**` doc run above `node`, skipping attributes."""
    prev = node.prev_sibling
    while prev is not None and prev.type == "attribute_item":
        prev = prev.prev_sibling
    if prev is None or not _is_doc(prev):
        return None, None
    run = [prev]
    while run[-1].prev_sibling is not None and _is_doc(run[-1].prev_sibling):
        run.append(run[-1].prev_sibling)
    return run[-1].start_point.row + 1, _comment_end_line(prev)


def _comment_end_line(node: Node) -> int:
    # Rust's line_comment includes its trailing newline, so end_point is on the next line.
    return node.end_point.row if node.text.endswith(b"\n") else node.end_point.row + 1


def _semicolon(node: Node) -> int:
    for child in node.children:
        if child.type == ";":
            return child.start_byte
    return node.end_byte


def _collapse(text: str) -> str:
    text = re.sub(r"([(\[])\s*\n\s*", r"\1", text)
    text = re.sub(r",?\s*\n\s*([)\]])", r"\1", text)
    return re.sub(r"\s+", " ", text).strip()


def _signature(node: Node, end: int, source: bytes) -> str:
    """Source from the node start up to `end` (just before the body or `;`), comments removed,
    whitespace collapsed."""
    cuts: list[tuple[int, int]] = []

    def walk(n: Node) -> None:
        if n.start_byte >= end:
            return
        if n.type == "line_comment" or n.type == "block_comment":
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
    parts.append(_text(source, pos, end))
    return _collapse("".join(parts))
