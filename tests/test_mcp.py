"""dx mcp: the lookup commands as tools over the Model Context Protocol (stdio).

The fast tests run the server in this process on in-memory streams. The slow tests start
`python -m dxit.cli mcp` in a small repository and speak the protocol to it.
"""

import io
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from dxit import mcpserver
from dxit.cli import build_parser, main

FIXTURES = Path(__file__).parent / "fixtures"
CORE_TOOLS = ["brief", "callers", "implementers", "dependents", "affected", "digest"]
ALL_TOOLS = ["brief", "impact", "callers", "implementers", "dependents", "affected", "digest",
             "deps", "repos", "outline", "slice", "where", "at", "def", "refs",
             "commands", "modules", "history", "hotspots", "map"]
SMALL_TOOLS = ["brief", "callers", "implementers", "digest"]
SHAPES = "src/org/demo/Shapes.java"


# --------------------------------------------------------------------------- helpers


def talk(*messages, instructions=True, tools="core") -> list[dict]:
    """Serve the messages (dicts, or raw str lines) in this process; return the parsed output lines."""
    lines = [m if isinstance(m, str) else json.dumps(m) for m in messages]
    stdin = io.BytesIO(("\n".join(lines) + "\n").encode("utf-8"))
    stdout = io.BytesIO()
    mcpserver.serve(stdin, stdout, instructions=instructions, tools=tools)
    raw = stdout.getvalue()
    assert b"\r" not in raw
    assert raw == b"" or raw.endswith(b"\n")
    return [json.loads(line) for line in raw.decode("utf-8").splitlines()]


def request(id, method, **params):
    return {"jsonrpc": "2.0", "id": id, "method": method, **({"params": params} if params else {})}


def call(name, arguments=None, id=1):
    return request(id, "tools/call", name=name, arguments=arguments if arguments is not None else {})


def result_of(message, tools="core") -> dict:
    out = talk(message, tools=tools)
    assert len(out) == 1
    assert "error" not in out[0], out[0]
    return out[0]["result"]


def cli_stdout(capsys, *argv) -> str:
    assert main(list(argv)) == 0
    return capsys.readouterr().out


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    shutil.copytree(FIXTURES / "symbols", root)
    (root / ".git").mkdir()
    monkeypatch.chdir(root)
    return root


def schemas() -> dict:
    return {t["name"]: t for t in result_of(request(1, "tools/list"))["tools"]}


# --------------------------------------------------------------------------- protocol


def test_mcp_is_registered_and_help_lists_it(capsys):
    _parser, sub, failures = build_parser()
    assert failures == [] and "mcp" in sub.choices
    with pytest.raises(SystemExit):
        main(["mcp", "--help"])
    help_text = capsys.readouterr().out
    assert "--root" in help_text
    assert "--tools" in help_text
    assert "{core,all,small}" in help_text


@pytest.mark.parametrize("asked", ["2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"])
def test_mcp_initialize_echoes_a_known_version(asked):
    r = result_of(request(1, "initialize", protocolVersion=asked, capabilities={}, clientInfo={"name": "t", "version": "1"}))
    assert r["protocolVersion"] == asked
    assert r["capabilities"] == {"tools": {}}
    assert r["serverInfo"]["name"] == "dx" and r["serverInfo"]["version"]
    assert r["instructions"].startswith("These tools answer questions about this repository")


@pytest.mark.parametrize("params", [{"protocolVersion": "1999-01-01"}, {}, {"protocolVersion": 7}])
def test_mcp_initialize_offers_its_latest_version_otherwise(params):
    r = result_of(request(1, "initialize", **params))
    assert r["protocolVersion"] == mcpserver.LATEST_VERSION == "2025-11-25"


def test_mcp_no_instructions_flag_leaves_them_out():
    [msg] = talk(request(1, "initialize", protocolVersion="2025-06-18"), instructions=False)
    assert "instructions" not in msg["result"]


def test_mcp_instructions_text_is_the_agreed_wording():
    text = mcpserver.instructions_text()
    assert text.splitlines()[0] == "These tools answer questions about this repository from local indexes, in one call each:"
    assert text.endswith("Each answer starts with a `#` header stating its precision (`exact`, `import-resolved`, `git`, etc.) "
                        "and notes what it could not see.")
    assert "- change impact (broken signatures, callers, coupling, cross-repo blast radius, tests): brief" in text.splitlines()
    assert "- who implements a type or calls a method (exact from bytecode, SCIP, or LSP): implementers, callers" in text.splitlines()
    assert "Prefer them to reading whole files" not in text
    assert "do not re-check" not in text.lower()
    assert "shell recipe" not in text


def test_mcp_instructions_text_custom_subset_only_mentions_offered_tools():
    mixed = mcpserver.instructions_text(("brief", "callers", "hotspots"))
    assert "- additional lookup tools: hotspots" in mixed.splitlines()
    listed = set().union(*(mcpserver._named_tools(line) for line in mixed.splitlines()))
    assert listed == {"brief", "hotspots"}
    core_subset = mcpserver.instructions_text(("brief", "digest"))
    assert "additional lookup tools" not in core_subset


def test_mcp_notifications_get_no_answer_and_ping_gets_an_empty_result():
    out = talk({"jsonrpc": "2.0", "method": "notifications/initialized"},
               {"jsonrpc": "2.0", "method": "whatever/else", "params": {}},
               request(5, "ping"),
               "",  # a blank line is ignored
               )
    assert out == [{"jsonrpc": "2.0", "id": 5, "result": {}}]


def test_mcp_protocol_errors():
    out = talk(request(1, "resources/list"),
               "this is not json",
               "[1, 2]",
               "42",
               {"jsonrpc": "2.0", "id": 9},
               request(2, "ping"))
    errors = [(m.get("id"), m["error"]["code"]) for m in out if "error" in m]
    assert errors == [(1, -32601), (None, -32700), (None, -32600), (None, -32600), (9, -32600)]
    assert out[-1] == {"jsonrpc": "2.0", "id": 2, "result": {}}  # the server went on


def test_mcp_a_line_that_is_not_utf8_is_a_parse_error():
    stdin = io.BytesIO(b'\xff\xfe{"a"\n' + json.dumps(request(3, "ping")).encode() + b"\n")
    stdout = io.BytesIO()
    mcpserver.serve(stdin, stdout)
    first, second = [json.loads(x) for x in stdout.getvalue().splitlines()]
    assert first["error"]["code"] == -32700 and first["id"] is None
    assert second["result"] == {}


def test_mcp_skips_a_utf8_bom_before_the_first_message():
    line = b"\xef\xbb\xbf" + json.dumps(request(3, "ping")).encode("utf-8") + b"\n"
    stdin = io.BytesIO(line)
    stdout = io.BytesIO()
    mcpserver.serve(stdin, stdout)
    assert json.loads(stdout.getvalue())["result"] == {}


# --------------------------------------------------------------------------- schemas


def test_mcp_lists_the_core_tools_by_default():
    tools = schemas()
    assert list(tools) == CORE_TOOLS
    for name in ("index", "export", "import", "mcp", "outline", "at", "where", "slice", "def", "refs"):
        assert name not in tools  # the core offer keeps to its own tools; the others are CLI or --tools all
    for t in tools.values():
        assert t["description"] and t["inputSchema"]["type"] == "object"
    assert tools["brief"]["description"].startswith("Compact change-impact summary:")
    assert tools["dependents"]["description"].startswith("The files that depend on one Java or Python file")


def test_mcp_all_offer_lists_every_lookup_tool():
    out = talk(request(1, "tools/list"), tools="all")
    tools = {t["name"]: t for t in out[0]["result"]["tools"]}
    assert list(tools) == ALL_TOOLS
    assert "mcp" not in tools
    assert tools["at"]["inputSchema"]["required"] == ["file"]
    assert tools["slice"]["description"].startswith("Source of one member of a supported source file")


def test_mcp_small_offer_lists_only_its_four_tools():
    [listed] = talk(request(1, "tools/list"), tools="small")
    assert [t["name"] for t in listed["result"]["tools"]] == SMALL_TOOLS
    [called] = talk(call("dependents", {"file": SHAPES}), tools="small")
    assert called["error"]["code"] == -32602 and "Unknown tool: dependents" in called["error"]["message"]


def test_mcp_small_instructions_name_only_the_offered_tools():
    text = mcpserver.instructions_text(mcpserver.SMALL_TOOL_NAMES)
    assert text.splitlines()[0] == mcpserver.instructions_text().splitlines()[0]
    assert "brief" in text and "implementers, callers" in text and "digest" in text
    for word in ("affected", "dependents", "outline", "def", "refs", "deps", "map", "slice",
                 "additional lookup tools"):
        assert word not in text  # the bullets that name them are dropped
    [init] = talk(request(1, "initialize"), tools="small")
    assert init["result"]["instructions"] == text


def test_mcp_tool_list_character_sizes():
    small = mcpserver.tool_list_characters(mcpserver.SMALL_TOOL_NAMES)
    core = mcpserver.tool_list_characters(mcpserver.CORE_TOOL_NAMES)
    all_tools = mcpserver.tool_list_characters(mcpserver.ALL_TOOL_NAMES)
    assert small < core < all_tools


def test_mcp_every_schema_agrees_with_its_parser():
    _parser, sub, _failures = build_parser()
    tools = schemas()
    for name in CORE_TOOLS:
        schema = tools[name]["inputSchema"]
        assert set(schema) >= {"type", "properties", "required"}, name
        props, required = schema["properties"], set(schema["required"])
        expected, expected_required = {}, set()
        for action in sub.choices[name]._actions:
            if action.option_strings == ["-h", "--help"]:
                continue
            if action.option_strings:
                key = max(action.option_strings, key=len).lstrip("-")
            else:
                key = action.dest
                if action.nargs in (None, "+"):
                    expected_required.add(key)
            expected[key] = action
        assert set(props) == set(expected), name
        assert required == expected_required, name
        assert "help" not in props
        for key, action in expected.items():
            p = props[key]
            if action.choices and action.option_strings:
                assert p["enum"] == list(action.choices), (name, key)
            if action.option_strings and action.nargs == 0:
                assert p["type"] == "boolean"
            elif getattr(action, "type", None) is int:
                assert p["type"] == "integer"
            elif action.nargs in ("*", "+") or type(action).__name__ == "_AppendAction":
                assert p["type"] == "array" and p["items"] == {"type": "string"}
            else:
                assert p["type"] == "string"
            if action.help:
                assert p["description"] == action.help


def test_mcp_schema_shapes_of_a_few_commands():
    tools = schemas()
    assert tools["callers"]["inputSchema"]["required"] == ["target"]
    assert tools["callers"]["inputSchema"]["properties"]["classes"]["type"] == "array"
    every = {t["name"]: t for t in result_of(request(1, "tools/list"), tools="all")["tools"]}
    dependents = every["dependents"]["inputSchema"]
    assert dependents["required"] == ["file"]
    assert dependents["properties"]["depth"]["type"] == "integer"
    assert dependents["properties"]["json"]["type"] == "boolean"
    assert every["def"]["inputSchema"]["properties"]["kind"]["enum"]
    assert "in" in every["def"]["inputSchema"]["properties"]


# --------------------------------------------------------------------------- calls


def test_mcp_call_equals_the_cli_for_core_and_all_tools(repo, capsys):
    for name, arguments, argv, offer in [
        ("dependents", {"file": SHAPES}, ["dependents", SHAPES], "core"),
        ("outline", {"file": SHAPES}, ["outline", SHAPES], "all"),
        ("def", {"name": "Shapes"}, ["def", "Shapes"], "all"),
        ("def", {"name": "Shapes", "fqn": True}, ["def", "Shapes", "--fqn"], "all"),
        ("slice", {"file": SHAPES, "member": "Shapes", "doc": True}, ["slice", SHAPES, "Shapes", "--doc"], "all"),
        ("refs", {"name": "Shapes", "limit": 1, "in": "src"}, ["refs", "Shapes", "--limit", "1", "--in", "src"], "all"),
    ]:
        cli_stdout(capsys, *argv)  # the first run may build the cache; headers say fresh/cached
        expected = cli_stdout(capsys, *argv)
        result = result_of(call(name, arguments), tools=offer)
        assert result == {"content": [{"type": "text", "text": expected}], "isError": False}, name


def test_mcp_writes_per_call_timing_when_enabled(repo, monkeypatch, capsys):
    monkeypatch.setenv("DXIT_TIMING", "1")
    out = talk(call("dependents", {"file": SHAPES}), tools="core")
    assert out[0]["result"]["isError"] is False
    line = capsys.readouterr().err.strip()
    assert line.startswith("dx mcp dependents ") and line.endswith(" s")


def test_mcp_call_passes_values_that_look_like_options(repo, capsys):
    out = result_of(call("refs", {"name": "-x"}), tools="all")
    assert out["isError"] is False  # taken as a name, not as an option
    assert "-x" in out["content"][0]["text"].splitlines()[0]


def test_mcp_call_errors_are_one_line_results(repo, capsys):
    cases = [
        ("dependents", {"file": "src/Nope.java"}, "dx: file not found: src/Nope.java", "core"),
        ("dependents", {}, "dx: the following arguments are required: file (see: dx dependents --help)", "core"),
        ("dependents", {"file": SHAPES, "bogus": 1}, "dx: unrecognized arguments: bogus (see: dx dependents --help)", "core"),
        ("refs", {"name": "Circle", "limit": "ten"}, "dx: argument limit must be an integer (see: dx refs --help)", "all"),
        ("refs", {"name": "Circle", "limit": 0}, "dx: --limit must be 1 or more", "all"),
        ("refs", {"name": "Circle", "limit": True}, "dx: argument limit must be an integer (see: dx refs --help)", "all"),
        ("dependents", {"file": 5}, "dx: argument file must be a string (see: dx dependents --help)", "core"),
        ("def", {"name": "Circle", "kind": "nonsense"}, None, "all"),
    ]
    for name, arguments, line, offer in cases:
        r = result_of(call(name, arguments), tools=offer)
        assert r["isError"] is True, (name, arguments)
        [block] = r["content"]
        text = block["text"]
        assert "\n" not in text.rstrip("\n") and text.startswith("dx: "), text
        if line:
            assert text.rstrip("\n") == line


def test_mcp_unknown_tool_and_malformed_calls_are_protocol_errors():
    out = talk(call("index"), call("nope"), request(3, "tools/call"), request(4, "tools/call", name="outline", arguments=[1]))
    assert [m["error"]["code"] for m in out] == [-32602] * 4
    assert "Unknown tool" in out[1]["error"]["message"]


def test_mcp_a_call_never_ends_the_server(monkeypatch):
    import dxit.commands.share as repos

    def boom(args):
        raise ZeroDivisionError("oops")

    def quits(args):
        raise SystemExit(2)

    def broken_pipe(args):
        raise OSError(2, "No such file")

    out = []
    for fn in (boom, quits, broken_pipe):
        monkeypatch.setattr(repos, "run", fn)
        out.append(talk(call("repos"), request(9, "ping"), tools="all"))
    for pair in out:
        assert pair[0]["result"]["isError"] is True and pair[1]["result"] == {}
    assert out[0][0]["result"]["content"][0]["text"] == "dx: internal error: ZeroDivisionError: oops"
    assert out[1][0]["result"]["content"][0]["text"].startswith("dx: ")
    assert out[2][0]["result"]["content"][0]["text"] == "dx: No such file"


def test_mcp_stdout_written_by_a_command_does_not_reach_the_protocol(monkeypatch, capsys):
    import dxit.commands.share as repos

    def noisy(args):
        print("STRAY text")
        sys.stdout.write("more\r\n")
        return "the answer\n"

    monkeypatch.setattr(repos, "run", noisy)
    before = sys.stdout
    out = talk(call("repos"), tools="all")
    assert sys.stdout is before
    assert out[0]["result"]["content"][0]["text"] == "the answer\n"
    assert "STRAY" not in capsys.readouterr().out


def test_mcp_long_answers_are_cut_at_a_line_boundary(monkeypatch):
    import dxit.commands.share as repos

    text = "".join(f"line {i:05d} " + "x" * 90 + "\n" for i in range(1000))
    monkeypatch.setattr(repos, "run", lambda args: text)
    r = talk(call("repos"), tools="all")[0]["result"]
    shown = r["content"][0]["text"]
    kept = shown.splitlines()
    assert kept[-1].startswith("note: answer cut at ") and " of 1000 lines; narrow the question (pass a specific file" in kept[-1]
    n = int(kept[-1].split(" at ")[1].split(" of ")[0])
    assert 0 < n < 1000 and kept[:-1] == text.splitlines()[:n]
    assert len("".join(x + "\n" for x in kept[:-1])) <= mcpserver.MAX_ANSWER == 16000
    assert r["isError"] is False
    short = mcpserver.cut_answer("a\nb\n")
    assert short == "a\nb\n"


def test_mcp_cut_answer_when_one_line_is_longer_than_the_limit():
    shown = mcpserver.cut_answer("y" * 20000 + "\nnext\n")
    first, note = shown.splitlines()
    assert len(first) == 16000 and note.startswith("note: answer cut at 0 of 2 lines; narrow the question")


def test_mcp_sees_a_file_changed_between_calls(repo):
    first = result_of(call("outline", {"file": SHAPES}), tools="all")["content"][0]["text"]
    path = repo / SHAPES
    path.write_text(path.read_text(encoding="utf-8") + "\nclass Added { void fresh() {} }\n", encoding="utf-8", newline="\n")
    stdin = io.BytesIO((json.dumps(call("outline", {"file": SHAPES}, 1)) + "\n").encode())
    out = io.BytesIO()
    mcpserver.serve(stdin, out, tools="all")
    second = json.loads(out.getvalue())["result"]["content"][0]["text"]
    assert "Added" not in first and "Added" in second and "fresh" in second


def test_mcp_one_server_sees_edits_between_its_own_calls(repo):
    """Both calls in one serve() run: the index and the outline cache are refreshed per call."""
    path = repo / SHAPES
    msgs = [call("def", {"name": "Shapes"}, 1), call("def", {"name": "Added"}, 2)]
    reads = [(json.dumps(m) + "\n").encode() for m in msgs]

    class Stdin:
        def __init__(self):
            self.n = 0

        def readline(self):
            if self.n == 1:
                path.write_text(path.read_text(encoding="utf-8") + "\nclass Added {}\n", encoding="utf-8", newline="\n")
            if self.n >= len(reads):
                return b""
            self.n += 1
            return reads[self.n - 1]

    out = io.BytesIO()
    mcpserver.serve(Stdin(), out, tools="all")
    first, second = [json.loads(x)["result"]["content"][0]["text"] for x in out.getvalue().splitlines()]
    assert "Shapes" in first and "Added" not in first
    assert "Added" in second


def test_mcp_forgets_a_remembered_javap_between_calls(monkeypatch):
    from dxit import bytecode, symindex

    bytecode._probed_in_process["x"] = None
    symindex._PREFETCHED["x"] = ["stale.java"]
    talk(request(1, "ping"), call("repos"), tools="all")
    assert bytecode._probed_in_process == {}
    assert symindex._PREFETCHED == {}


def test_mcp_root_option_changes_the_folder_and_bad_root_is_a_dx_error(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert main(["mcp", "--root", str(tmp_path / "missing")]) == 1
    err = capsys.readouterr().err
    assert err.startswith("dx: ") and err.count("\n") == 1


def test_mcp_run_serves_the_real_streams_until_stdin_closes(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)

    class Std:
        def __init__(self, buffer):
            self.buffer = buffer

        def write(self, text):
            assert text == ""  # the command itself returns nothing; serve() writes the protocol

        def flush(self):
            pass

    stdin = io.BytesIO((json.dumps(request(1, "ping")) + "\n").encode())
    stdout = io.BytesIO()
    monkeypatch.setattr(sys, "stdin", Std(stdin))
    monkeypatch.setattr(sys, "stdout", Std(stdout))
    assert main(["mcp", "--root", str(tmp_path), "--no-instructions"]) == 0
    assert json.loads(stdout.getvalue()) == {"jsonrpc": "2.0", "id": 1, "result": {}}


# --------------------------------------------------------------------------- a real process (slow)

POM = "<project><modelVersion>4.0.0</modelVersion><groupId>g</groupId><artifactId>demo</artifactId><version>1</version></project>\n"
JAVA = "package p;\n\npublic class Greeter {\n    String hello() {\n        return \"hi\";\n    }\n}\n"


@pytest.fixture
def small_repo(tmp_path):
    (tmp_path / "pom.xml").write_text(POM, encoding="utf-8", newline="\n")
    src = tmp_path / "src" / "p"
    src.mkdir(parents=True)
    (src / "Greeter.java").write_text(JAVA, encoding="utf-8", newline="\n")
    return tmp_path


class Server:
    def __init__(self, cwd, *extra):
        self.proc = subprocess.Popen([sys.executable, "-m", "dxit.cli", "mcp", *extra], cwd=cwd, stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.lines: list[bytes] = []
        self.next_id = 0

    def send_raw(self, data: bytes):
        self.proc.stdin.write(data)
        self.proc.stdin.flush()

    def ask(self, method, **params) -> dict:
        self.next_id += 1
        self.send_raw((json.dumps(request(self.next_id, method, **params)) + "\n").encode())
        return self.read()

    def read(self) -> dict:
        line = self.proc.stdout.readline()  # the harness timeout below ends a hang
        self.lines.append(line)
        return json.loads(line)

    def close(self) -> int:
        self.proc.stdin.close()
        try:
            return self.proc.wait(timeout=10)
        finally:
            self.proc.stdout.close()
            self.proc.stderr.close()


def _watchdog(server: Server, seconds=30):
    import threading

    timer = threading.Timer(seconds, server.proc.kill)
    timer.daemon = True
    timer.start()
    return timer


@pytest.fixture
def start(small_repo):
    servers = []

    def make(*extra):
        s = Server(small_repo, *extra)
        servers.append((s, _watchdog(s, 120)))
        return s

    yield make
    for s, timer in servers:
        timer.cancel()
        if s.proc.poll() is None:
            s.proc.kill()
            s.proc.wait()


@pytest.mark.slow
def test_mcp_process_speaks_the_protocol(start, small_repo, capsys, monkeypatch):
    s = start()
    greeter = small_repo / "src" / "p" / "Greeter.java"
    init = s.ask("initialize", protocolVersion="2025-06-18", capabilities={}, clientInfo={"name": "t", "version": "1"})
    assert init["result"]["protocolVersion"] == "2025-06-18" and "instructions" in init["result"]
    s.send_raw(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
    assert s.ask("ping")["result"] == {}
    assert [t["name"] for t in s.ask("tools/list")["result"]["tools"]] == CORE_TOOLS

    subprocess.run([sys.executable, "-m", "dxit.cli", "dependents", "src/p/Greeter.java"], cwd=small_repo,
                   capture_output=True, timeout=60)  # warm the symbol index once so both runs report fresh
    expected = subprocess.run([sys.executable, "-m", "dxit.cli", "dependents", "src/p/Greeter.java"], cwd=small_repo,
                              capture_output=True, timeout=60).stdout.decode("utf-8")
    got = s.ask("tools/call", name="dependents", arguments={"file": "src/p/Greeter.java"})["result"]
    shown = got["content"][0]["text"]
    assert got["isError"] is False
    assert shown == expected

    bad = s.ask("tools/call", name="dependents", arguments={"file": "src/p/Nope.java"})["result"]
    assert bad["isError"] is True and bad["content"][0]["text"].startswith("dx: file not found")
    assert s.ask("nothing/here")["error"]["code"] == -32601

    s.send_raw(b"not json at all\n")
    parse_error = s.read()
    assert parse_error["error"]["code"] == -32700 and parse_error["id"] is None

    greeter.write_text(JAVA.replace("hello", "goodbye"), encoding="utf-8", newline="\n")
    fresh = s.ask("tools/call", name="brief", arguments={"targets": ["src/p/Greeter.java"]})["result"]
    assert fresh["isError"] is False
    assert "  brief  " in fresh["content"][0]["text"].splitlines()[0]
    assert "src/p/Greeter.java" in fresh["content"][0]["text"]

    assert s.close() == 0
    for line in s.lines:
        assert line.endswith(b"\n") and b"\r" not in line
        assert isinstance(json.loads(line), dict)
    assert len(s.lines) == 8


@pytest.mark.slow
def test_mcp_process_unknown_version_and_no_instructions(start):
    s = start("--no-instructions")
    init = s.ask("initialize", protocolVersion="2031-01-01")
    assert init["result"]["protocolVersion"] == "2025-11-25"
    assert "instructions" not in init["result"]
    assert s.close() == 0


@pytest.mark.slow
def test_mcp_process_ends_with_code_0_when_stdin_closes(start):
    s = start()
    t0 = time.time()
    assert s.close() == 0
    assert time.time() - t0 < 10
    assert s.lines == []
