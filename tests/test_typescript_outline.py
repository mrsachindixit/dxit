"""TypeScript/JavaScript outlines against hand gold and the independent TypeScript compiler API."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from dxit import hooks, worktree
from dxit.cache import load_outline
from dxit.cli import main
from dxit.languages import language_of, parse_source, syntax_tree
import os

ROOT = Path(__file__).parent.parent
FIXTURES = ROOT / "tests" / "fixtures"
GOLD_SCRIPT = ROOT / "tests" / "gold" / "ts_outline.mjs"
TYPESCRIPT_PACKAGE = ROOT / "tests" / "gold" / "node_modules" / "typescript" / "package.json"
BENCH_WORK = Path(os.environ.get("DXIT_BENCH_WORK") or os.environ.get("DIXIT_BENCH_WORK")
                  or Path(__file__).resolve().parents[1].parent / "dixit-bench-work")
VSCODE = BENCH_WORK / "checkouts" / "vscode"  # optional local checkout; tests using it skip when absent
VSCODE_COMMIT = "14b517830d7f7b814634fb3b104680c2a1f9f102"  # shallow clone, 2026-12-03
SUFFIXES = [".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"]
FIXTURE_FILES = [
    FIXTURES / "typescript" / "sample.ts",
    FIXTURES / "typescript" / "component.tsx",
    FIXTURES / "typescript" / "declarations.ts",
    FIXTURES / "typescript" / "broken.ts",
    FIXTURES / "javascript" / "sample.js",
    FIXTURES / "javascript" / "component.jsx",
    FIXTURES / "javascript" / "module.mjs",
    FIXTURES / "javascript" / "common.cjs",
    FIXTURES / "javascript" / "broken.js",
]


def rows(path: Path) -> list[list[object]]:
    outline = parse_source(path, path.read_bytes())
    return [[m.kind, m.name, m.start_line, m.end_line, m.depth, m.parent] for m in outline.members]


@pytest.mark.parametrize("path", FIXTURE_FILES, ids=lambda path: f"{path.parent.name}/{path.name}")
def test_hand_written_gold(path):
    gold = json.loads(path.with_suffix(path.suffix + ".outline.json").read_text(encoding="utf-8"))
    assert rows(path) == gold
    assert parse_source(path, path.read_bytes()).partial is (path.stem == "broken")


def test_signatures_and_jsdoc_ranges():
    path = FIXTURES / "typescript" / "sample.ts"
    outline = parse_source(path, path.read_bytes())
    by_name_line = {(m.name, m.start_line): m for m in outline.members}
    assert by_name_line["Box", 5].signature == "export interface Box<T extends object = object>"
    assert by_name_line["Container", 13].signature == "@sealed export class Container<T>"
    assert by_name_line["update", 32].signature == "update(value: T): void"
    assert by_name_line["update", 34].signature == "update(value: T, notify = false): void"
    assert by_name_line["fetchBox", 67].signature.startswith("export async function fetchBox<T extends object>")
    assert by_name_line["LIMIT", 2].signature == "export const LIMIT"
    assert by_name_line["LABEL", 2].signature == "export const LABEL"
    assert (by_name_line["Container", 13].doc_start, by_name_line["Container", 13].doc_end) == (12, 12)
    assert (by_name_line["Container", 19].doc_start, by_name_line["Container", 19].doc_end) == (18, 18)
    assert (by_name_line["update", 32].doc_start, by_name_line["update", 32].doc_end) == (31, 31)
    assert by_name_line["update", 33].doc_start is None


def test_member_decorator_starts_the_declaration_but_not_its_doc():
    outline = parse_source("x.ts", b"class C {\n  /** doc */\n  @dec\n  method(): void {}\n}\n")
    method = next(m for m in outline.members if m.name == "method")
    assert (method.start_line, method.end_line) == (3, 4)
    assert (method.doc_start, method.doc_end) == (2, 2)
    assert method.signature == "@dec method(): void"


def test_default_anonymous_class_and_enum():
    path = FIXTURES / "typescript" / "declarations.ts"
    outline = parse_source(path, path.read_bytes())
    default = next(m for m in outline.members if m.kind == "class" and m.name == "default")
    assert default.signature == "export default class"
    assert [(m.name, m.kind) for m in outline.members if m.parent == "Colour"] == [
        ("Red", "enum_constant"), ("Green", "enum_constant")]


@pytest.mark.parametrize("suffix", SUFFIXES)
def test_every_extension_dispatches_and_handles_bom_crlf(suffix):
    assert language_of("x" + suffix) == ("typescript" if suffix in (".ts", ".tsx") else "javascript")
    data = b"\xef\xbb\xbfexport function f(): void {\r\n  return;\r\n}\r\n"
    if suffix in (".js", ".jsx", ".mjs", ".cjs"):
        data = data.replace(b": void", b"")
    outline = parse_source("x" + suffix, data)
    assert [(m.kind, m.name, m.start_line, m.end_line) for m in outline.members] == [("function", "f", 1, 3)]
    assert not syntax_tree("x" + suffix, data).root_node.has_error
    assert parse_source("x" + suffix, b"").line_count == 0


def test_ts_and_tsx_have_separate_cache_entries(tmp_path):
    (tmp_path / ".git").mkdir()
    data = b"const el = <div>Hello</div>;\n"
    ts = tmp_path / "same.ts"
    tsx = tmp_path / "same.tsx"
    ts.write_bytes(data)
    tsx.write_bytes(data)
    ts_outline, ts_origin = load_outline(ts)
    tsx_outline, tsx_origin = load_outline(tsx)
    assert ts_origin == tsx_origin == "fresh"
    assert ts_outline.partial is True and tsx_outline.partial is False
    assert load_outline(ts)[1] == "cached" and load_outline(tsx)[1] == "cached"


# --- outline, slice, where, at, changed and hooks on real command paths ----------------------------


@pytest.fixture
def repo(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    shutil.copy(FIXTURES / "typescript" / "sample.ts", tmp_path / "sample.ts")
    shutil.copy(FIXTURES / "javascript" / "sample.js", tmp_path / "sample.js")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def dx(capsys, *argv):
    code = main(list(argv))
    out, err = capsys.readouterr()
    return code, out, err


def test_outline_slice_where_and_at_commands(repo, capsys):
    code, out, _ = dx(capsys, "outline", "sample.ts")
    assert code == 0 and out.splitlines()[0] == "# sample.ts  69 lines  syntax  fresh"
    assert "@sealed export class Container<T>  L13-L37" in out
    code, out, _ = dx(capsys, "slice", "sample.ts", "Container.Inner.describe")
    assert code == 0 and out.splitlines()[0].endswith("L48-L50  syntax  cached")
    assert out.splitlines()[1:] == [
        "48\t    describe(): string {",
        '49\t      return this.options.verbose ? "verbose" : "quiet";',
        "50\t    }",
    ]
    code, out, _ = dx(capsys, "where", "sample.ts", "parse")
    assert "# sample.ts  parse  3 matches  syntax  cached" in out
    assert "parse:61" in out and "doc:L60" in out and "parse:63" in out
    code, out, _ = dx(capsys, "at", "sample.js:28")
    assert code == 0
    assert "class Container  L6-L33" in out
    assert "update(value, notify = false)  L24-L32" in out
    assert "class Audit  L26-L30" in out
    assert "record()  L27-L29" in out


def test_slice_can_include_the_jsdoc(repo, capsys):
    code, out, _ = dx(capsys, "slice", "sample.ts", "update:32", "--doc")
    assert code == 0 and "doc:L31" in out.splitlines()[0]
    assert out.splitlines()[1] == "31\t  /** Replace the value. */"
    assert out.splitlines()[2] == "32\t  update(value: T): void;"


def test_changed_maps_typescript_lines_to_members(repo, capsys, monkeypatch):
    monkeypatch.setattr(worktree, "changed_files", lambda root: [("sample.ts", "0" * 40), ("notes.txt", None)])
    monkeypatch.setattr(worktree, "changed_ranges", lambda root, rel, blob: [(35, 1)])
    code, out, _ = dx(capsys, "changed")
    assert code == 0
    lines = out.splitlines()
    assert lines[0] == "# changed  1 file(s)  syntax  fresh"
    assert any(line.endswith("L13-L37") for line in lines)
    assert any(line.endswith("L34-L36") for line in lines)


LONG_TS = "export class Long {\n" + "".join(
    f"  m{i}(): void {{\n" + "    void 0;\n" * 7 + "  }\n" for i in range(60)
) + "}\n"


@pytest.mark.parametrize("suffix", [".ts", ".js"])
def test_read_edit_and_grep_hooks(repo, suffix):
    long = repo / ("long" + suffix)
    long.write_text(LONG_TS.replace("(): void", "()") if suffix == ".js" else LONG_TS, encoding="utf-8")
    payload = {"session_id": "s", "hook_event_name": "PreToolUse", "tool_name": "Read",
               "tool_input": {"file_path": str(long)}}
    answer = hooks.Hooks(repo, limit=400, read_guard=True).answer(payload)["hookSpecificOutput"]
    assert answer["permissionDecision"] == "deny" and "m59" in answer["permissionDecisionReason"]

    bad = repo / ("bad" + suffix)
    bad.write_text("export function broken( {\n", encoding="utf-8")
    payload = {"hook_event_name": "PostToolUse", "tool_name": "Edit",
               "tool_input": {"file_path": str(bad)}}
    text = hooks.Hooks(repo).answer(payload)["hookSpecificOutput"]["additionalContext"]
    assert text.startswith("dx: this edit left a syntax error") and ("bad" + suffix) in text

    payload = {"hook_event_name": "PostToolUse", "tool_name": "Grep", "cwd": str(repo),
               "tool_response": {"content": "sample.ts:49:      return this.options.verbose;\n"}}
    text = hooks.Hooks(repo, grep=True).answer(payload)["hookSpecificOutput"]["additionalContext"]
    assert "sample.ts:49  in describe(): string" in text


# --- independent compiler check -------------------------------------------------------------------


def compiler_gold(files: list[str], cwd: Path):
    node = shutil.which("node")
    done = subprocess.run([node, str(GOLD_SCRIPT), *files], cwd=cwd, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    result = json.loads(done.stdout)
    return result if len(files) > 1 else {files[0]: result}


@pytest.mark.slow
def test_typescript_compiler_gold_on_fixtures_and_200_real_vscode_files():
    if shutil.which("node") is None or not TYPESCRIPT_PACKAGE.is_file():
        pytest.skip("node or tests/gold/node_modules/typescript is not installed")
    if not VSCODE.is_dir():
        pytest.skip(f"pinned VS Code checkout not found at {VSCODE}")

    fixture_names = [path.relative_to(ROOT).as_posix() for path in FIXTURE_FILES]
    expected = compiler_gold(fixture_names, ROOT)
    differences = {name: (rows(ROOT / name), expected[name]) for name in fixture_names
                   if rows(ROOT / name) != expected[name]}

    real_paths = sorted({*VSCODE.glob("src/vs/base/**/*.ts"), *VSCODE.glob("src/vs/base/**/*.js")})
    assert len(real_paths) >= 200
    selected = real_paths[:200]
    real_names = [path.relative_to(VSCODE).as_posix() for path in selected]
    expected = compiler_gold(real_names, VSCODE)
    differences.update({name: (rows(VSCODE / name), expected[name]) for name in real_names
                        if rows(VSCODE / name) != expected[name]})
    details = "".join(f"\n{name}:\n  dx:   {actual[:8]}\n  gold: {gold[:8]}"
                      for name, (actual, gold) in list(differences.items())[:5])
    assert not differences, f"{len(differences)} of {len(FIXTURE_FILES) + len(selected)} files differ{details}"
