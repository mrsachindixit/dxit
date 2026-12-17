"""dx command modules.

Contract for a module in this package:

- `register(sub)` adds one or more subparsers to the argparse subparsers object
  and calls `set_defaults(func=run)` on each.
- `run(args: argparse.Namespace) -> str` returns the text to print and raises
  `dxit.common.DxError` for user errors.
- Import nothing heavy at module level (no tree-sitter, no sqlite work, no
  subprocess): every `dx` start imports every command module. Import heavy
  things inside `run`.
- Command names are unique. `outline` and `slice` are taken (cli.py owns them).
- Module names starting with `_` are helpers and are not loaded.
- A module that fails to load (import error, no `register`, `register` raises,
  duplicate command name) is skipped and does not affect other commands. The
  failure is reported on stderr only when the command line names no registered
  command, or asks for `--help`.
"""

from __future__ import annotations

import importlib
import pkgutil


def _rollback(sub, before: set[str]) -> None:
    """Remove any subparsers a failed register() left behind."""
    for name in [n for n in sub.choices if n not in before]:
        del sub.choices[name]
        sub._choices_actions[:] = [a for a in sub._choices_actions if a.dest != name]


def register_all(sub) -> list[tuple[str, str]]:
    """Load every public module here and call its register(sub).

    Returns the failures as (module name, "ExceptionName: message").
    """
    failures: list[tuple[str, str]] = []
    for info in sorted(pkgutil.iter_modules(__path__), key=lambda i: i.name):
        if info.name.startswith("_"):
            continue
        before = set(sub.choices)
        try:
            importlib.import_module(f"{__name__}.{info.name}").register(sub)
        except Exception as e:
            message = f"{type(e).__name__}: {e}"
            try:
                _rollback(sub, before)
            except Exception as e2:
                message += f" (and removing its commands failed: {type(e2).__name__}: {e2})"
            failures.append((info.name, " ".join(message.split())))
    return failures
