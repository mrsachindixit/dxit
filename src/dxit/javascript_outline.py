"""JavaScript and JSX outlines, parsed with tree-sitter-javascript."""

from __future__ import annotations

from . import _ecmascript_outline
from .model import Outline

PARSER_MODULES = (_ecmascript_outline,)


def parse_javascript(source: bytes) -> Outline:
    return _ecmascript_outline.parse(source, "javascript")


def parse_jsx(source: bytes) -> Outline:
    return _ecmascript_outline.parse(source, "jsx")


def tree_javascript(source: bytes):
    return _ecmascript_outline.parse_tree(source, "javascript")


def tree_jsx(source: bytes):
    return _ecmascript_outline.parse_tree(source, "jsx")
