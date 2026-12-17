"""The dx command line."""

from __future__ import annotations

import argparse
import errno
import os
import sys
import time

from .commands import register_all
from .common import DxError, open_source, split_lines
from .render import render_candidates, render_outline, render_slice
from .selector import find_members


LIMIT_OPTIONS = ("limit", "top", "depth")  # every command's count options: 1 or more


class _UsageError(Exception):
    def __init__(self, message: str, prog: str) -> None:
        super().__init__(message)
        self.message, self.prog = message, prog


class _Parser(argparse.ArgumentParser):
    """Argument errors become one line, `dx: <message> (see: <prog> --help)`, exit code 1."""

    def error(self, message: str):
        raise _UsageError(" ".join(message.split()), self.prog)


def _version() -> str:
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("dxit")
    except PackageNotFoundError:
        return "unknown"


def _run(args: argparse.Namespace) -> str:
    _file, shown, data, outline, origin = open_source(args.file)
    if args.command == "outline":
        return render_outline(shown, outline, origin)
    try:
        found = find_members(outline, args.member)
    except ValueError as e:
        raise DxError(str(e)) from None
    if not found:
        raise DxError(f"no member '{args.member}' in {shown} (try: dx outline {shown})")
    if len(found) > 1:
        return render_candidates(shown, args.member, found, origin)
    return render_slice(shown, args.member, found[0], split_lines(data), origin, args.doc)


def build_parser() -> tuple[argparse.ArgumentParser, argparse._SubParsersAction, list[tuple[str, str]]]:
    """The dx parser with every command registered: (parser, subparsers, module load failures)."""
    parser = _Parser(prog="dx", description="Local semantic and evolutionary codebase intelligence.")
    parser.add_argument("--version", action="version", version=f"dx {_version()}")
    sub = parser.add_subparsers(dest="command", required=True)
    p_outline = sub.add_parser("outline", help="list the members of a file")
    p_outline.add_argument("file")
    p_slice = sub.add_parser("slice", help="print one member's lines")
    p_slice.add_argument("file")
    p_slice.add_argument("member", help="NAME, Dotted.NAME, or either followed by :LINE")
    p_slice.add_argument("--doc", action="store_true", help="include the documentation-comment lines")
    return parser, sub, register_all(sub)


def usage_line(e: _UsageError) -> str:
    """The one line printed for an argument error."""
    return f"dx: {e.message} (see: {e.prog} --help)"


def limit_error(args: argparse.Namespace) -> str | None:
    """`dx: --<option> must be 1 or more` when a count option is below 1, else None."""
    for option in LIMIT_OPTIONS:
        value = getattr(args, option, None)
        if value is not None and value < 1:
            return f"dx: --{option} must be 1 or more"
    return None


def run_parsed(args: argparse.Namespace) -> str:
    """The text a parsed command line prints."""
    func = getattr(args, "func", None)
    return func(args) if func else _run(args)


def main(argv: list[str] | None = None) -> int:
    started = time.perf_counter()
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", newline="\n")
        except (AttributeError, ValueError):
            pass
    parser, _sub, failures = build_parser()
    if failures:
        first = (argv if argv is not None else sys.argv[1:])[:1]
        if not first or first[0] in ("-h", "--help") or first[0] not in _sub.choices:
            for name, message in failures:
                sys.stderr.write(f"dx: command module {name} did not load: {message}\n")
    try:
        args = parser.parse_args(argv)
    except _UsageError as e:
        sys.stderr.write(usage_line(e) + "\n")
        return 1
    problem = limit_error(args)
    if problem:
        sys.stderr.write(problem + "\n")
        return 1
    func = getattr(args, "func", None)
    try:
        text = run_parsed(args)
    except DxError as e:
        sys.stderr.write(f"dx: {e}\n")
        return 1
    except OSError as e:
        sys.stderr.write(f"dx: {e.strerror or e}\n")
        return 1
    except Exception as e:
        if func is None:
            raise
        sys.stderr.write(f"dx: {args.command} failed: {type(e).__name__}: {e}\n")
        return 1
    if text and not text.endswith("\n"):
        text += "\n"  # every answer ends its last line, whatever the command returned
    try:
        sys.stdout.write(text)
        sys.stdout.flush()
    except OSError as e:
        # Point stdout at devnull so the exit-time flush cannot fail again.
        try:
            null_fd = os.open(os.devnull, os.O_WRONLY)
            try:
                os.dup2(null_fd, sys.stdout.fileno())
            finally:
                os.close(null_fd)
        except (OSError, ValueError, AttributeError):
            pass
        if isinstance(e, BrokenPipeError) or e.errno in (errno.EPIPE, errno.EINVAL):
            return 0  # reader closed the pipe early (EINVAL is what Windows may raise)
        sys.stderr.write(f"dx: cannot write output: {e.strerror or e}\n")
        return 1
    from .stats import record_args  # after the answer is out: the meter never changes or delays it

    record_args("cli", args, text, started)
    return 0


if __name__ == "__main__":
    sys.exit(main())
