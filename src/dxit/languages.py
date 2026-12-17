"""Which outline parser a file gets, by its extension. The one place that dispatches on language."""

from __future__ import annotations

import importlib
from pathlib import Path

from .model import Outline

# extension -> (language, module of dxit, its parse function, its tree function)
OUTLINERS = {
    ".java": ("java", "java_outline", "parse_java", "parse_tree"),
    ".py": ("python", "python_outline", "parse_python", "parse_tree"),
    ".ts": ("typescript", "typescript_outline", "parse_typescript", "tree_typescript"),
    ".tsx": ("typescript", "typescript_outline", "parse_tsx", "tree_tsx"),
    ".js": ("javascript", "javascript_outline", "parse_javascript", "tree_javascript"),
    ".jsx": ("javascript", "javascript_outline", "parse_jsx", "tree_jsx"),
    ".mjs": ("javascript", "javascript_outline", "parse_javascript", "tree_javascript"),
    ".cjs": ("javascript", "javascript_outline", "parse_javascript", "tree_javascript"),
    ".go": ("go", "go_outline", "parse_go", "parse_tree"),
    ".rs": ("rust", "rust_outline", "parse_rust", "parse_tree"),
    ".cs": ("csharp", "csharp_outline", "parse_csharp", "parse_tree"),
    ".kt": ("kotlin", "kotlin_outline", "parse_kotlin", "parse_tree"),
    ".kts": ("kotlin", "kotlin_outline", "parse_kotlin", "parse_tree"),
    ".md": ("markdown", "markdown_outline", "parse_markdown", None),
    ".markdown": ("markdown", "markdown_outline", "parse_markdown", None),
}


def language_of(path: str | Path) -> str | None:
    """The registered language name, or None for a file dx cannot outline."""
    entry = OUTLINERS.get(Path(path).suffix)
    return entry[0] if entry else None


def supported() -> str:
    """The extensions dx outlines, for error messages."""
    return " and ".join(OUTLINERS)


def outliner_module(path: str | Path):
    """The parser module for a file (Java for an unknown extension)."""
    _lang, module, _func, _tree_func = OUTLINERS.get(Path(path).suffix, OUTLINERS[".java"])
    return importlib.import_module(f"dxit.{module}")


def syntax_tree(path: str | Path, data: bytes):
    """The tree-sitter tree of `data`, dispatched through `OUTLINERS` (Java when unknown).

    None for a language with no syntax tree (Markdown), so callers skip the parse silently."""
    _lang, _module, _func, tree_func = OUTLINERS.get(Path(path).suffix, OUTLINERS[".java"])
    if tree_func is None:
        return None
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    return getattr(outliner_module(path), tree_func)(data)


def parse_source(path: str | Path, data: bytes) -> Outline:
    """The outline of `data`, parsed as the language of `path`'s extension (Java when unknown)."""
    _lang, _module, func, _tree_func = OUTLINERS.get(Path(path).suffix, OUTLINERS[".java"])
    return getattr(outliner_module(path), func)(data)
