"""Shared tree-sitter outline walker for TypeScript, TSX, JavaScript and JSX."""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from functools import lru_cache
from importlib import import_module
from typing import TYPE_CHECKING

from .model import Member, Outline

if TYPE_CHECKING:  # tree-sitter is imported only when a file is actually parsed
    from tree_sitter import Node, Parser

_BOM = b"\xef\xbb\xbf"
_TYPE_KINDS = {
    "class_declaration": "class",
    "abstract_class_declaration": "class",
    "interface_declaration": "interface",
    "enum_declaration": "enum",
    "type_alias_declaration": "type",
    "internal_module": "type",
    "module": "type",
}
_FUNCTIONS = {"function_declaration", "generator_function_declaration", "function_signature"}
_METHODS = {"method_definition", "method_signature", "abstract_method_signature"}
_FIELDS = {"public_field_definition", "field_definition"}
_VARIABLES = {"lexical_declaration", "variable_declaration"}
_DIALECTS = {
    "typescript": ("tree_sitter_typescript", "language_typescript"),
    "tsx": ("tree_sitter_typescript", "language_tsx"),
    "javascript": ("tree_sitter_javascript", "language"),
    "jsx": ("tree_sitter_javascript", "language"),
}


@lru_cache(maxsize=4)
def _language(dialect: str):
    module_name, function = _DIALECTS[dialect]
    from tree_sitter import Language

    return Language(getattr(import_module(module_name), function)())


_per_thread = threading.local()


def _parser(dialect: str) -> Parser:
    """One parser per dialect and thread; the hook service parses on several threads."""
    parsers = getattr(_per_thread, "parsers", None)
    if parsers is None:
        parsers = _per_thread.parsers = {}
    parser = parsers.get(dialect)
    if parser is None:
        from tree_sitter import Parser

        parser = parsers[dialect] = Parser(_language(dialect))
    return parser


def parse_tree(source: bytes, dialect: str):
    if source.startswith(_BOM):
        source = source[len(_BOM):]
    return _parser(dialect).parse(source)


@dataclass(frozen=True)
class _Context:
    depth: int = 0
    parent: str = ""
    type_node: Node | None = None

    def child(self, name: str) -> _Context:
        return _Context(self.depth + 1, f"{self.parent}.{name}" if self.parent else name, self.type_node)


def parse(source: bytes, dialect: str) -> Outline:
    if source.startswith(_BOM):
        source = source[len(_BOM):]
    tree = _parser(dialect).parse(source)
    members: list[Member] = []
    too_deep = False
    try:
        for child in tree.root_node.children:
            _visit(child, source, _Context(), members)
    except RecursionError:
        too_deep = True
    return Outline(members=tuple(members), line_count=_count_lines(source),
                   partial=too_deep or tree.root_node.has_error)


def _count_lines(source: bytes) -> int:
    if not source:
        return 0
    return source.count(b"\n") + (0 if source.endswith(b"\n") else 1)


def _text(source: bytes, start: int, end: int) -> str:
    return source[start:end].decode("utf-8", errors="replace")


def _name(node: Node, outer: Node | None, source: bytes) -> str | None:
    name = node.child_by_field_name("name") or node.child_by_field_name("property")
    if name is not None:
        return _text(source, name.start_byte, name.end_byte)
    if outer is not None and outer.type == "export_statement" and any(c.type == "default" for c in outer.children):
        return "default"
    return None


def _is_global_ambient(node: Node) -> bool:
    return any(c.type == "global" for c in node.children)


def _is_function_statement(node: Node) -> bool:
    """A declaration recovered as an expression at EOF by the JavaScript grammar."""
    parent = node.parent
    if parent is None or parent.type != "expression_statement" or parent.parent is None:
        return False
    container = parent.parent
    return container.type == "program" or (container.type == "statement_block" and container.parent is not None
                                           and container.parent.type in ("internal_module", "module"))


def _is_direct_type_member(node: Node, context: _Context) -> bool:
    parent = node.parent
    owner = context.type_node
    if parent is None or owner is None:
        return False
    if parent.type in ("class_body", "interface_body", "enum_body"):
        return parent.parent == owner
    return parent.type == "object_type" and parent.parent == owner and owner.type == "type_alias_declaration"


def _is_top_level_variable(node: Node) -> bool:
    parent = node.parent
    while parent is not None and parent.type in ("export_statement", "ambient_declaration"):
        parent = parent.parent
    if parent is None:
        return False
    if parent.type == "program":
        return True
    if parent.type == "statement_block" and parent.parent is not None:
        owner = parent.parent
        return owner.type in ("internal_module", "module") or _is_global_ambient(owner)
    return False


def _visit(node: Node, source: bytes, context: _Context, out: list[Member], outer: Node | None = None) -> None:
    kind = node.type
    if kind in ("export_statement", "ambient_declaration"):
        if kind == "ambient_declaration" and _is_global_ambient(node):
            body = node.child_by_field_name("body")
            if body is None:
                body = next((c for c in node.named_children if c.type == "statement_block"), None)
            if body is not None:
                _emit("type", "global", node, node, source, context, out, body=body)
                next_context = context.child("global")
                next_context = _Context(next_context.depth, next_context.parent, node)
                for child in body.children:
                    _visit(child, source, next_context, out)
                return
        for child in node.named_children:
            if child.type != "decorator":
                _visit(child, source, context, out, outer=outer or node)
        return

    next_context = context
    if kind in _TYPE_KINDS or (kind == "class" and outer is not None):
        name = _name(node, outer, source)
        if name is not None:
            _emit(_TYPE_KINDS.get(kind, "class"), name, node, outer, source, context, out)
            next_context = context.child(name)
            next_context = _Context(next_context.depth, next_context.parent, node)
    elif kind in _FUNCTIONS or (kind == "function_expression" and (outer is not None or _is_function_statement(node))):
        statement = node.parent if outer is None and _is_function_statement(node) else outer
        name = _name(node, statement, source)
        if name is not None:
            _emit("function", name, node, statement, source, context, out)
            next_context = context.child(name)
    elif kind in _METHODS and _is_direct_type_member(node, context):
        name = _name(node, outer, source)
        if name is not None:
            member_kind = "method"
            if (kind in ("method_definition", "method_signature") and name == "constructor"
                    and context.type_node.type in ("class_declaration", "abstract_class_declaration", "class")):
                member_kind = "constructor"
                name = context.parent.rsplit(".", 1)[-1]
            elif _has_accessor_keyword(node):
                member_kind = "property"
            _emit(member_kind, name, node, outer, source, context, out)
            next_context = context.child(name)
    elif kind in _FIELDS and _is_direct_type_member(node, context):
        name = _name(node, outer, source)
        if name is not None:
            _emit("field", name, node, outer, source, context, out)
    elif kind == "property_signature" and _is_direct_type_member(node, context):
        name = _name(node, outer, source)
        if name is not None:
            _emit("property", name, node, outer, source, context, out)
    elif kind == "enum_assignment" and _is_direct_type_member(node, context):
        name = _name(node, outer, source)
        if name is not None:
            _emit("enum_constant", name, node, outer, source, context, out, signature=name)
    elif (kind in ("property_identifier", "string") and node.parent is not None
          and node.parent.type == "enum_body" and _is_direct_type_member(node, context)):
        name = _text(source, node.start_byte, node.end_byte)
        _emit("enum_constant", name, node, outer, source, context, out, signature=name)
    elif kind in _VARIABLES and _is_top_level_variable(node):
        _variables(node, outer, source, context, out)

    for child in node.children:
        _visit(child, source, next_context, out)


def _variables(node: Node, outer: Node | None, source: bytes, context: _Context, out: list[Member]) -> None:
    for declaration in node.children:
        if declaration.type != "variable_declarator":
            continue
        name = declaration.child_by_field_name("name")
        if name is None:
            continue
        _emit("field", _text(source, name.start_byte, name.end_byte), declaration, outer or node,
              source, context, out, declaration_prefix=node)


def _has_accessor_keyword(node: Node) -> bool:
    name = node.child_by_field_name("name")
    if name is None:
        return False
    return any(c.type in ("get", "set") and c.end_byte <= name.start_byte for c in node.children)


def _decorated_start(node: Node) -> int:
    while node.prev_sibling is not None and node.prev_sibling.type == "decorator":
        node = node.prev_sibling
    return node.start_byte


def _doc_anchor(node: Node) -> Node:
    while node.prev_sibling is not None and node.prev_sibling.type == "decorator":
        node = node.prev_sibling
    return node


def _before_semicolon(node: Node) -> int:
    last = node.children[-1] if node.children else None
    return last.start_byte if last is not None and last.type == ";" else node.end_byte


def _emit(kind: str, name: str, node: Node, outer: Node | None, source: bytes, context: _Context,
          out: list[Member], body: Node | None = None, signature: str | None = None,
          declaration_prefix: Node | None = None) -> None:
    span = outer or node
    start_byte = span.start_byte if outer is not None else _decorated_start(node)
    end_node = span if declaration_prefix is not None else node
    doc_start = doc_end = None
    anchor = span if outer is not None else _doc_anchor(node)
    previous = anchor.prev_sibling
    if previous is not None and previous.type == "comment" and previous.text.startswith(b"/**") and previous.text != b"/**/":
        doc_start, doc_end = previous.start_point.row + 1, previous.end_point.row + 1

    if signature is None:
        if declaration_prefix is not None:
            signature = _variable_signature(node, declaration_prefix, start_byte, source)
        else:
            body = body or node.child_by_field_name("body")
            value = node.child_by_field_name("value") if kind == "field" else None
            if body is not None:
                stop = body.start_byte
            elif value is not None:
                stop = value.start_byte
            elif node.type == "type_alias_declaration" and (value := node.child_by_field_name("value")) is not None \
                    and value.type == "object_type":
                stop = value.start_byte
            else:
                stop = _before_semicolon(node)
            signature = _signature(start_byte, node, stop, source)
            if body is None:
                signature = re.sub(r"\s*=\s*$", "", signature).rstrip()
    out.append(Member(kind=kind, name=name, signature=signature,
                      start_line=_row_at(source, start_byte), end_line=end_node.end_point.row + 1,
                      depth=context.depth, parent=context.parent, doc_start=doc_start, doc_end=doc_end))


def _row_at(source: bytes, position: int) -> int:
    return source.count(b"\n", 0, position) + 1


def _variable_signature(declaration: Node, statement: Node, start: int, source: bytes) -> str:
    first = next(child for child in statement.children if child.type == "variable_declarator")
    value = declaration.child_by_field_name("value")
    stop = value.start_byte if value is not None else declaration.end_byte
    text = _text(source, start, first.start_byte) + _text(source, declaration.start_byte, stop)
    return re.sub(r"\s*=\s*$", "", _collapse(text)).rstrip()


def _signature(start: int, node: Node, stop: int, source: bytes) -> str:
    cuts: list[tuple[int, int]] = []

    def walk(current: Node) -> None:
        if current.start_byte >= stop:
            return
        if current.type == "comment":
            cuts.append((current.start_byte, current.end_byte))
            return
        for child in current.children:
            walk(child)

    walk(node)
    parts: list[str] = []
    position = start
    for cut_start, cut_end in sorted(cuts):
        if cut_start < position:
            continue
        parts.append(_text(source, position, cut_start))
        position = cut_end
    parts.append(_text(source, position, stop))
    return _collapse("".join(parts))


def _collapse(text: str) -> str:
    text = re.sub(r"([(\[{])\s*\n\s*", r"\1", text)
    text = re.sub(r",?\s*\n\s*([)\]}])", r"\1", text)
    return re.sub(r"\s+", " ", text).strip()
