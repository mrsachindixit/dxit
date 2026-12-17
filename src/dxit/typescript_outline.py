"""TypeScript and TSX outlines, parsed with tree-sitter-typescript."""

from __future__ import annotations

from . import _ecmascript_outline
from .model import Outline

PARSER_MODULES = (_ecmascript_outline,)


def parse_typescript(source: bytes) -> Outline:
    return _ecmascript_outline.parse(source, "typescript")


def parse_tsx(source: bytes) -> Outline:
    return _ecmascript_outline.parse(source, "tsx")


def tree_typescript(source: bytes):
    return _ecmascript_outline.parse_tree(source, "typescript")


def tree_tsx(source: bytes):
    return _ecmascript_outline.parse_tree(source, "tsx")
