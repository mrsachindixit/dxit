"""Turn Go source into a flat outline of members with line ranges.

Listed: every `type` declaration (`struct` for a struct, `interface` for an interface, `type`
for any other type spec or an alias), every top-level `func` (`function`), every method
(`method`), the fields and embedded fields of a struct (`field`), the methods of an interface
(`method`), and the top-level `const` and `var` declarations (`field`). Go has no nested
types or functions, so members are at depth 0 (top level) or depth 1 (inside a type). A doc
comment — a run of `//` line comments directly above the declaration — is recorded as
`doc_start`/`doc_end`. A member ends at its closing brace (or the declaration, for a
one-line spec). Kinds: struct | interface | type | function | method | field.

own-parser check pending: no go tool on the build laptop.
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
    import tree_sitter_go
    from tree_sitter import Language

    return Language(tree_sitter_go.language())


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


def parse_go(source: bytes) -> Outline:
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


def _child(node: Node, kind: str) -> Node | None:
    for c in node.children:
        if c.type == kind:
            return c
    return None


def _visit(node: Node, source: bytes, depth: int, parent: str, out: list[Member]) -> None:
    kind = node.type
    if kind == "type_declaration":
        for child in node.children:
            if child.type == "type_spec":
                _type_spec(node, child, source, depth, parent, out)
            elif child.type == "type_alias":
                _type_alias(node, child, source, depth, parent, out)
    elif kind in ("function_declaration", "method_declaration"):
        _function(node, source, depth, parent, out, "function" if kind == "function_declaration" else "method")
    elif kind in ("const_declaration", "var_declaration"):
        _var_decl(node, source, depth, parent, out)
    elif kind == "field_declaration":
        _field(node, source, depth, parent, out)
    elif kind == "method_elem":
        _interface_method(node, source, depth, parent, out)


def _child_parent(parent: str, name: str) -> str:
    return f"{parent}.{name}" if parent else name


def _type_spec(decl: Node, node: Node, source: bytes, depth: int, parent: str, out: list[Member]) -> None:
    name_node = node.child_by_field_name("name")
    type_node = node.child_by_field_name("type")
    if name_node is None or type_node is None:
        return
    name = _text(source, name_node.start_byte, name_node.end_byte)
    child_parent = _child_parent(parent, name)
    if type_node.type == "struct_type":
        body = _child(type_node, "field_declaration_list")
        end = body.start_byte if body is not None else type_node.end_byte
        out.append(_member("struct", name, _signature(decl, end, source), decl, depth, parent))
        if body is not None:
            for c in body.children:
                _visit(c, source, depth + 1, child_parent, out)
    elif type_node.type == "interface_type":
        end = _brace(type_node)
        out.append(_member("interface", name, _signature(decl, end, source), decl, depth, parent))
        for c in type_node.children:
            _visit(c, source, depth + 1, child_parent, out)
    else:
        out.append(_member("type", name, _signature(decl, decl.end_byte, source), decl, depth, parent))


def _type_alias(decl: Node, node: Node, source: bytes, depth: int, parent: str, out: list[Member]) -> None:
    name_node = node.child_by_field_name("name")
    if name_node is None:
        return
    name = _text(source, name_node.start_byte, name_node.end_byte)
    out.append(_member("type", name, _signature(decl, decl.end_byte, source), decl, depth, parent))


def _function(node: Node, source: bytes, depth: int, parent: str, out: list[Member], kind: str) -> None:
    name_node = node.child_by_field_name("name")
    if name_node is None:
        return
    name = _text(source, name_node.start_byte, name_node.end_byte)
    body = node.child_by_field_name("body")
    end = body.start_byte if body is not None else node.end_byte
    if kind == "method":  # a method lives in its receiver's type, though declared at top level
        receiver = _receiver_name(node, source)
        if receiver:
            depth += 1
            parent = _child_parent(parent, receiver)
    out.append(_member(kind, name, _signature(node, end, source), node, depth, parent))


def _receiver_name(node: Node, source: bytes) -> str:
    receiver = node.child_by_field_name("receiver")
    if receiver is None:
        return ""
    found = ""
    for n in _walk(receiver):
        if n.type in ("type_identifier", "field_identifier"):
            found = _text(source, n.start_byte, n.end_byte)
    return found


def _var_decl(node: Node, source: bytes, depth: int, parent: str, out: list[Member]) -> None:
    specs = [c for c in node.children if c.type in ("var_spec", "const_spec")]
    specs += [c for c in node.children if c.type == "var_spec_list"
              for c in c.children if c.type in ("var_spec", "const_spec")]
    for spec in specs:
        names = [c for c in spec.children if c.type == "identifier"]
        sig = _signature(spec, spec.end_byte, source)
        doc_start, doc_end = _doc_range(spec)
        if doc_start is None:
            doc_start, doc_end = _doc_range(node)  # `const X` / `var X`: the comment sits above the keyword
        for n in names:
            kind = "constant" if spec.type == "const_spec" else "variable"
            out.append(Member(kind=kind, name=_text(source, n.start_byte, n.end_byte), signature=sig,
                              start_line=spec.start_point.row + 1, end_line=spec.end_point.row + 1,
                              depth=depth, parent=parent, doc_start=doc_start, doc_end=doc_end))


def _field(node: Node, source: bytes, depth: int, parent: str, out: list[Member]) -> None:
    names = [c for c in node.children if c.type == "field_identifier"]
    if names:
        type_node = node.child_by_field_name("type")
        type_text = _collapse(_text(source, type_node.start_byte, type_node.end_byte)) if type_node else ""
        for n in names:
            name = _text(source, n.start_byte, n.end_byte)
            sig = f"{name} {type_text}" if type_text else name
            out.append(_member("field", name, sig, node, depth, parent))
    else:  # embedded field: `*Base` — the field's name is the type's base name
        sig = _collapse(_text(source, node.start_byte, node.end_byte))
        out.append(_member("field", _base_name(node, source), sig, node, depth, parent))


def _base_name(node: Node, source: bytes) -> str:
    found = ""
    for n in _walk(node):
        if n.type in ("type_identifier", "field_identifier"):
            found = _text(source, n.start_byte, n.end_byte)
    return found


def _interface_method(node: Node, source: bytes, depth: int, parent: str, out: list[Member]) -> None:
    name_node = node.child_by_field_name("name")
    if name_node is None:
        return
    name = _text(source, name_node.start_byte, name_node.end_byte)
    out.append(_member("method", name, _signature(node, node.end_byte, source), node, depth, parent))


def _walk(node: Node):
    yield node
    for c in node.children:
        yield from _walk(c)


def _member(kind: str, name: str, signature: str, node: Node, depth: int, parent: str) -> Member:
    doc_start, doc_end = _doc_range(node)
    return Member(kind=kind, name=name, signature=signature,
                  start_line=node.start_point.row + 1, end_line=node.end_point.row + 1,
                  depth=depth, parent=parent, doc_start=doc_start, doc_end=doc_end)


def _doc_range(node: Node) -> tuple[int | None, int | None]:
    """The (start, end) lines of the run of `//` comments directly above `node`, else (None, None)."""
    prev = node.prev_sibling
    if prev is None or prev.type != "comment" or not prev.text.startswith(b"//"):
        return None, None
    run = [prev]
    while run[-1].prev_sibling is not None and run[-1].prev_sibling.type == "comment" \
            and run[-1].prev_sibling.text.startswith(b"//"):
        run.append(run[-1].prev_sibling)
    return run[-1].start_point.row + 1, prev.end_point.row + 1


def _brace(node: Node) -> int:
    for child in node.children:
        if child.type == "{":
            return child.start_byte
    return node.end_byte


def _collapse(text: str) -> str:
    text = re.sub(r"([(\[])\s*\n\s*", r"\1", text)
    text = re.sub(r",?\s*\n\s*([)\]])", r"\1", text)
    return re.sub(r"\s+", " ", text).strip()


def _signature(node: Node, end: int, source: bytes) -> str:
    """Source from the node start up to `end` (just before the body), comments removed,
    whitespace collapsed."""
    cuts: list[tuple[int, int]] = []

    def walk(n: Node) -> None:
        if n.start_byte >= end:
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
    parts.append(_text(source, pos, end))
    return _collapse("".join(parts))
