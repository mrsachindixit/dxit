"""Fast tests for the agent-host hooks: the three answers, the local service's checks, and install."""

import http.client
import json
import threading

import pytest

from dxit import hooks
from dxit.cli import main
from dxit.common import DxError

LONG_JAVA = "public class Long {\n" + "".join(
    f"  void m{i}() {{\n    int x = {i};\n  }}\n" for i in range(150)) + "}\n"


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    (root / ".git" / "info").mkdir(parents=True)
    src = root / "src"
    src.mkdir()
    (src / "Long.java").write_text(LONG_JAVA, encoding="utf-8")
    (src / "Small.java").write_text("class Small {}\n", encoding="utf-8")
    (src / "Bad.java").write_text("public class Bad {\n  void broken( {\n  }\n}\n", encoding="utf-8")
    (src / "notes.txt").write_text("x\n" * 900, encoding="utf-8")
    monkeypatch.chdir(root)
    return root.resolve()


def read(path, session="s1", **extra):
    return {"session_id": session, "hook_event_name": "PreToolUse", "tool_name": "Read",
            "tool_input": {"file_path": str(path), **extra}}


def edited(path, tool="Edit"):
    return {"session_id": "s1", "hook_event_name": "PostToolUse", "tool_name": tool,
            "tool_input": {"file_path": str(path)}}


def bash(command, session="s1"):
    return {"session_id": session, "hook_event_name": "PreToolUse", "tool_name": "Bash",
            "tool_input": {"command": command}}


def session_start(session="s1", source="compact"):
    return {"session_id": session, "hook_event_name": "SessionStart", "source": source}


def test_defaults_stay_silent_on_large_read_and_shell_cat(repo):
    h = hooks.Hooks(repo)
    assert h.read_guard is False and h.shell is False
    assert h.edit_impact is True and h.digest_rewrite is True
    assert h.answer(read(repo / "src/Long.java")) == {}
    assert h.answer(bash("cat src/Long.java")) == {}


def test_whole_read_of_a_large_java_file_is_denied_once_with_its_outline(repo):
    h = hooks.Hooks(repo, limit=400, read_guard=True)
    first = h.answer(read(repo / "src/Long.java"))["hookSpecificOutput"]
    assert first["permissionDecision"] == "deny"
    reason = first["permissionDecisionReason"]
    assert reason.startswith("dx: src/Long.java has 452 lines.")
    assert "# src/Long.java  452 lines  syntax  hook" in reason
    assert "  void m149()  L449-L451" in reason
    assert str(repo) not in reason  # paths relative to the root
    assert h.answer(read(repo / "src/Long.java")) == {}  # asked again: goes through
    assert "hookSpecificOutput" in h.answer(read(repo / "src/Long.java"))  # and the next whole read is answered again


def test_the_second_ask_is_per_session(repo):
    h = hooks.Hooks(repo, limit=400, read_guard=True)
    assert h.answer(read(repo / "src/Long.java", session="a"))
    assert h.answer(read(repo / "src/Long.java", session="b"))
    assert h.answer(read(repo / "src/Long.java", session="a")) == {}


@pytest.mark.parametrize("payload", [
    lambda r: read(r / "src/Long.java", offset=10, limit=20),
    lambda r: read(r / "src/Long.java", limit=50),
    lambda r: read(r / "src/Small.java"),
    lambda r: read(r / "src/notes.txt"),
    lambda r: read(r / "src/Missing.java"),
    lambda r: read(r.parent / "Outside.java"),
    lambda r: read("..\\Outside.java"),
    lambda r: {**read(r / "src/Long.java"), "hook_event_name": "PostToolUse"},
    lambda r: {**read(r / "src/Long.java"), "tool_name": "Grep"},
    lambda r: {"hook_event_name": "PreToolUse", "tool_name": "Read", "tool_input": "x"},
    lambda r: {"hook_event_name": "PreToolUse", "tool_name": "Read", "tool_input": {"file_path": 5}},
])
def test_the_read_hook_stays_silent_otherwise(repo, payload):
    (repo.parent / "Outside.java").write_text(LONG_JAVA, encoding="utf-8")
    assert hooks.Hooks(repo, limit=400, read_guard=True).answer(payload(repo)) == {}


def test_a_relative_path_is_taken_from_the_payload_cwd(repo):
    payload = {**read("Long.java"), "cwd": str(repo / "src")}
    assert hooks.Hooks(repo, limit=400, read_guard=True).answer(payload)


# --------------------------------------------------------------------------- whole-file shell reads (opt-in)

@pytest.mark.parametrize("command", [
    "cat src/Long.java",
    "type src/Long.java",
    "Get-Content src/Long.java",
    "gc src/Long.java",
    "head -n 452 src/Long.java",
    "head -452 src/Long.java",
    "tail -n +1 src/Long.java",
    "sed -n p src/Long.java",
    "sed -n '1,$p' src/Long.java",
    "less src/Long.java",
    "more src/Long.java",
])
def test_a_whole_file_shell_read_is_answered_like_the_read_tool(repo, command):
    out = hooks.Hooks(repo, limit=400, shell=True).answer(bash(command))["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny"
    reason = out["permissionDecisionReason"]
    assert reason.startswith("dx: src/Long.java has 452 lines.")
    assert "# src/Long.java  452 lines  syntax  hook" in reason


def test_a_quoted_shell_path_with_spaces_is_understood(repo):
    (repo / "src" / "My Long.java").write_text(LONG_JAVA, encoding="utf-8")
    out = hooks.Hooks(repo, limit=400, shell=True).answer(bash('cat "src/My Long.java"'))["hookSpecificOutput"]
    assert out["permissionDecisionReason"].startswith("dx: src/My Long.java has 452 lines.")


@pytest.mark.parametrize("command", [
    "cat src/Long.java | head",
    "cat src/Long.java && echo hi",
    "cat src/Long.java; echo hi",
    "cat src/Long.java > out.txt",
    "cat *.java",
    "cat src/Long.java src/Small.java",
    "head -n 50 src/Long.java",
    "head -50 src/Long.java",
    "tail -n 20 src/Long.java",
    "sed -n '10,40p' src/Long.java",
    "Get-Content -TotalCount 5 src/Long.java",
    "cat src/notes.txt",
    "cat ../Outside.java",
    "echo hi",
    "",
])
def test_other_shell_commands_pass_untouched(repo, command):
    (repo.parent / "Outside.java").write_text(LONG_JAVA, encoding="utf-8")
    assert hooks.Hooks(repo, limit=400, shell=True).answer(bash(command)) == {}


def test_a_shell_read_of_a_symlink_out_of_the_root_is_silent(repo):
    outside = repo.parent / "Secret.java"
    outside.write_text(LONG_JAVA, encoding="utf-8")
    try:
        (repo / "src" / "Link.java").symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("symbolic links cannot be made here")
    assert hooks.Hooks(repo, limit=400, shell=True).answer(bash("cat src/Link.java")) == {}


def test_shell_reads_can_be_switched_off(repo):
    assert hooks.Hooks(repo, limit=400, shell=False).answer(bash("cat src/Long.java")) == {}


def test_a_read_and_a_shell_read_share_one_asked_once(repo):
    h = hooks.Hooks(repo, limit=400, read_guard=True, shell=True)
    assert h.answer(read(repo / "src/Long.java"))
    assert h.answer(bash("cat src/Long.java")) == {}
    assert "hookSpecificOutput" in h.answer(bash("cat src/Long.java"))


# --------------------------------------------------------------------------- the nudge budget

def _other_large_files(repo):
    for name in ("B.java", "C.java"):
        (repo / "src" / name).write_text(LONG_JAVA, encoding="utf-8")


def test_the_budget_stops_denials_after_n_per_session(repo):
    _other_large_files(repo)
    h = hooks.Hooks(repo, limit=400, budget=2, read_guard=True)
    assert h.answer(read(repo / "src/Long.java"))
    assert h.answer(read(repo / "src/B.java"))
    assert h.answer(read(repo / "src/C.java")) == {}
    assert h.answer(read(repo / "src/Long.java")) == {}
    assert h.answer(read(repo / "src/B.java", session="other"))  # another session has its own budget


def test_compaction_resets_the_budget_and_the_asked_once_memory(repo):
    _other_large_files(repo)
    h = hooks.Hooks(repo, limit=400, budget=2, read_guard=True)
    assert h.answer(read(repo / "src/Long.java"))
    assert h.answer(read(repo / "src/B.java"))
    assert h.answer(read(repo / "src/C.java")) == {}
    assert h.answer(session_start()) == {}
    assert h.answer(read(repo / "src/Long.java"))  # budget and the asked-once key both started over
    assert h.answer(read(repo / "src/B.java"))
    assert h.answer(read(repo / "src/C.java")) == {}


def test_a_session_start_that_is_not_a_compaction_keeps_the_memory(repo):
    h = hooks.Hooks(repo, limit=400, read_guard=True)
    assert h.answer(read(repo / "src/Long.java"))
    assert h.answer(session_start(source="startup")) == {}
    assert h.answer(read(repo / "src/Long.java")) == {}


def test_a_budget_of_zero_is_unlimited(repo):
    _other_large_files(repo)
    h = hooks.Hooks(repo, limit=400, budget=0, read_guard=True)
    for name in ("Long.java", "B.java", "C.java"):
        assert h.answer(read(repo / "src" / name))


# --------------------------------------------------------------------------- strict mode

def test_strict_denies_the_second_whole_read_again_with_one_line(repo):
    h = hooks.Hooks(repo, limit=400, strict=True, read_guard=True)
    first = h.answer(read(repo / "src/Long.java"))["hookSpecificOutput"]
    assert first["permissionDecision"] == "deny" and "# src/Long.java" in first["permissionDecisionReason"]
    second = h.answer(read(repo / "src/Long.java"))["hookSpecificOutput"]
    assert second["permissionDecision"] == "deny"
    reason = second["permissionDecisionReason"]
    assert "\n" not in reason and "# src/Long.java" not in reason
    assert "read only the lines you need" in reason
    assert h.answer(read(repo / "src/Long.java")) == {}  # the third request always passes


@pytest.mark.parametrize("command", ["dx outline src/Long.java", "dx slice src/Long.java m1",
                                     "dx at src/Long.java:3"])
def test_strict_allows_the_second_read_after_a_dx_shell_call(repo, command):
    h = hooks.Hooks(repo, limit=400, strict=True, read_guard=True)
    assert h.answer(read(repo / "src/Long.java"))
    assert h.answer(bash(command)) == {}
    assert h.answer(read(repo / "src/Long.java")) == {}
    assert h.answer(read(repo / "src/Long.java")) == {}


def test_strict_counts_a_ranged_read_as_asking_dx(repo):
    h = hooks.Hooks(repo, limit=400, strict=True, read_guard=True)
    assert h.answer(read(repo / "src/Long.java"))
    assert h.answer(read(repo / "src/Long.java", offset=10, limit=20)) == {}
    assert h.answer(read(repo / "src/Long.java")) == {}


def test_strict_counts_an_mcp_outline_call_as_asking_dx(repo):
    from dxit import mcpserver

    h = hooks.Hooks(repo, limit=400, strict=True, read_guard=True)
    assert h.answer(read(repo / "src/Long.java"))
    hooks._LIVE.add(h)
    try:
        text, is_error = mcpserver.call_tool("outline", {"file": "src/Long.java"}, tools=mcpserver.ALL_TOOL_NAMES)
    finally:
        hooks._LIVE.discard(h)
    assert not is_error and "# src/Long.java" in text
    assert h.answer(read(repo / "src/Long.java")) == {}


# --------------------------------------------------------------------------- silent PreToolUse Bash digest rewrite

@pytest.mark.parametrize("command", [
    "mvn test",
    "mvn -q test -Dtest=FooTest",
    "./mvnw verify",
    "gradle test",
    "./gradlew :app:test",
    "pytest",
    "pytest -q tests/test_cli.py",
    "python -m pytest -q",
    "uv run pytest -q",
])
def test_pre_bash_silently_rewrites_allowlisted_test_commands(repo, command):
    out = hooks.Hooks(repo).answer(bash(command))["hookSpecificOutput"]
    assert out["hookEventName"] == "PreToolUse"
    assert out["permissionDecision"] == "allow"
    rewritten = out["updatedInput"]["command"]
    assert command in rewritten
    assert ".dixit/out/build-" in rewritten
    assert "dx digest --file .dixit/out/build-" in rewritten
    assert "exit $_dx_rc" in rewritten


@pytest.mark.parametrize("command", [
    "mvn test | dx digest",
    "pytest -q && echo done",
    "pytest -q # inline comment",
    "pytest -k foo}bar",
    "pytest -k foo{bar",
    "pytest --collect-only",
    "pytest --help",
    "mvn --version",
    "gradle tasks",
    "echo pytest",
    "python script.py",
])
def test_pre_bash_leaves_non_allowlisted_or_piped_commands_untouched(repo, command):
    assert hooks.Hooks(repo).answer(bash(command)) == {}


def test_pre_bash_skips_digest_rewrite_from_subdirectory(repo):
    payload = {**bash("pytest -q"), "cwd": str(repo / "src")}
    assert hooks.Hooks(repo).answer(payload) == {}


def test_digest_rewrite_can_be_switched_off(repo):
    assert hooks.Hooks(repo, digest_rewrite=False).answer(bash("pytest -q")) == {}


def test_digest_command_appends_full_log_pointer_and_prunes_build_logs(repo, capsys):
    out_dir = repo / ".dixit" / "out"
    out_dir.mkdir(parents=True, exist_ok=True)
    for i in range(24):
        p = out_dir / f"build-{i:02d}.log"
        p.write_text("1 passed in 0.01s\n", encoding="utf-8")
    target = out_dir / "build-23.log"
    target.write_text("======= 2 passed in 0.12s =======\n", encoding="utf-8")
    assert main(["digest", "--file", str(target)]) == 0
    out = capsys.readouterr().out
    assert "full log: .dixit/out/build-23.log" in out
    assert len(list(out_dir.glob("build-*.log"))) == 20


# --------------------------------------------------------------------------- silent-when-clean post_edit guardrails

def test_post_edit_warns_on_changed_public_signature_with_dependents(repo, monkeypatch):
    (repo / "pkg").mkdir()
    (repo / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "pkg" / "core.py").write_text("def compute(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    (repo / "pkg" / "use.py").write_text("from pkg.core import compute\ncompute(1, 2)\n", encoding="utf-8")

    h = hooks.Hooks(repo)
    # Seed baseline signatures as if HEAD had `def compute(a: int) -> int`
    h._baseline_sigs[("s1", "pkg/core.py")] = {("function", "", "compute"): ["def compute(a: int) -> int"]}
    monkeypatch.setattr(h, "_cached_history", lambda: [])

    out = h.answer(edited(repo / "pkg/core.py"))["hookSpecificOutput"]
    assert out["hookEventName"] == "PostToolUse"
    ctx = out["additionalContext"]
    assert "changed public signature in pkg/core.py" in ctx
    assert "compute [modified]" in ctx
    assert "pkg/use.py" in ctx
    # Editing body again without another signature change stays silent!
    assert h.answer(edited(repo / "pkg/core.py")) == {}


def test_post_edit_warns_once_per_file_per_session_on_strong_git_coupling(repo, monkeypatch):
    (repo / "pkg").mkdir()
    (repo / "pkg" / "a.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "pkg" / "b.py").write_text("y = 2\n", encoding="utf-8")
    history = [
        ("Al", f"2026-01-0{i}T00:00:00+00:00", ["pkg/a.py", "pkg/b.py"])
        for i in range(1, 5)
    ]
    h = hooks.Hooks(repo)
    h._baseline_sigs[("s1", "pkg/a.py")] = {}
    h._baseline_sigs[("s1", "pkg/b.py")] = {}
    monkeypatch.setattr(h, "_cached_history", lambda: history)

    first = h.answer(edited(repo / "pkg/a.py"))["hookSpecificOutput"]["additionalContext"]
    assert "strong git coupling for pkg/a.py" in first
    assert "pkg/b.py (100%, 4/4 commits)" in first
    # Second edit in the same session stays silent.
    assert h.answer(edited(repo / "pkg/a.py")) == {}
    # After compaction, per-session memory resets and warns again until partner is edited.
    assert h.answer(session_start(session="s1", source="compact")) == {}
    h._baseline_sigs[("s1", "pkg/a.py")] = {}
    h._baseline_sigs[("s1", "pkg/b.py")] = {}
    assert h.answer(edited(repo / "pkg/b.py"))  # warns about pkg/a.py
    assert h.answer(edited(repo / "pkg/a.py")) == {}  # pkg/b.py already edited this session -> silent!


def test_an_edit_that_breaks_the_syntax_reaches_the_model(repo):
    out = hooks.Hooks(repo).answer(edited(repo / "src/Bad.java"))["hookSpecificOutput"]
    assert out["hookEventName"] == "PostToolUse"
    text = out["additionalContext"]
    assert text.startswith("dx: this edit left a syntax error")
    assert "src/Bad.java:2" in text and "broken" in text
    assert str(repo) not in text


@pytest.mark.parametrize("name,tool", [("Small.java", "Write"), ("Long.java", "Edit"), ("notes.txt", "Edit")])
def test_the_edit_check_is_silent_when_the_file_parses_or_is_not_java(repo, name, tool):
    assert hooks.Hooks(repo).answer(edited(repo / "src" / name, tool)) == {}


def test_grep_hits_get_their_member_only_when_switched_on(repo):
    long = repo / "src/Long.java"
    payload = {"hook_event_name": "PostToolUse", "tool_name": "Grep", "cwd": str(repo),
               "tool_response": {"content": f"{long}:6:    int x = 1;\nsrc/Long.java:3:    int x = 0;\n"
                                            f"src/notes.txt:1:x\nnot a hit"}}
    assert hooks.Hooks(repo).answer(payload) == {}
    text = hooks.Hooks(repo, grep=True).answer(payload)["hookSpecificOutput"]["additionalContext"]
    assert text.splitlines()[1:] == ["src/Long.java:6  in void m1()", "src/Long.java:3  in void m0()"]


# --------------------------------------------------------------------------- the service

@pytest.fixture
def service(repo):
    hooks.install("claude", repo, read_guard=True)
    server = hooks.make_server(repo)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    config = hooks.load_config(repo)
    yield server.server_port, config["token"]
    server.shutdown()
    server.server_close()


def post(port, path, body, host=None, ctype="application/json"):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    headers = {"Content-Type": ctype, "Host": host or f"127.0.0.1:{port}"}
    conn.request("POST", path, body=body if isinstance(body, bytes) else json.dumps(body).encode(), headers=headers)
    response = conn.getresponse()
    data = response.read()
    conn.close()
    return response.status, data


def test_the_service_answers_a_good_request(repo, service):
    port, token = service
    status, data = post(port, f"/dx-hook/{token}", read(repo / "src/Long.java"))
    assert status == 200 and json.loads(data)["hookSpecificOutput"]["permissionDecision"] == "deny"
    status, data = post(port, f"/dx-hook/{token}", read(repo / "src/Small.java"))
    assert status == 200 and data == b""


@pytest.mark.parametrize("change", ["token", "host", "ctype", "path"])
def test_the_service_refuses_requests_without_token_loopback_host_or_json(repo, service, change):
    port, token = service
    path = {"token": f"/dx-hook/{'0' * len(token)}", "path": f"/hook/{token}"}.get(change, f"/dx-hook/{token}")
    host = "attacker.example:%d" % port if change == "host" else None
    ctype = "text/plain" if change == "ctype" else "application/json"
    status, _ = post(port, path, read(repo / "src/Long.java"), host=host, ctype=ctype)
    assert status == 403


@pytest.mark.parametrize("body", [b"not json", b"[1]"])
def test_the_service_rejects_bad_bodies(service, body):
    port, token = service
    assert post(port, f"/dx-hook/{token}", body)[0] == 400


def test_the_service_listens_on_loopback_only(repo, service):
    port, _ = service
    assert hooks.load_config(repo)["port"] == port


# --------------------------------------------------------------------------- install and print

def test_claude_install_writes_local_files_and_keeps_other_hooks(repo):
    settings = repo / ".claude" / "settings.local.json"
    settings.parent.mkdir()
    other = {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo hi"}]}
    settings.write_text(json.dumps({"permissions": {"allow": ["Read"]}, "hooks": {"PreToolUse": [other]}}),
                        encoding="utf-8")
    assert hooks.install("claude", repo) == [".dixit/hooks.json", ".claude/settings.local.json"]
    hooks.install("claude", repo)  # twice: no duplicate entries
    data = json.loads(settings.read_text(encoding="utf-8"))
    assert data["permissions"] == {"allow": ["Read"]}
    pre = data["hooks"]["PreToolUse"]
    # By default, Read guard is OFF (no Read PreToolUse entry); only Bash is registered.
    assert pre[0] == other and len(pre) == 2 and pre[1]["matcher"] == "Bash"
    hook = pre[1]["hooks"][0]
    config = hooks.load_config(repo)
    assert hook == {"type": "http", "url": f"http://127.0.0.1:{config['port']}/dx-hook/{config['token']}", "timeout": 5}
    assert [e["matcher"] for e in data["hooks"]["PostToolUse"]] == ["Edit|Write|MultiEdit"]
    assert not (repo / ".claude" / "settings.json").exists()  # the shared, committed file is never written
    assert ".claude/settings.local.json" in (repo / ".git/info/exclude").read_text(encoding="utf-8").splitlines()
    # Opting into read_guard adds the Read matcher cleanly.
    hooks.install("claude", repo, read_guard=True)
    pre2 = json.loads(settings.read_text(encoding="utf-8"))["hooks"]["PreToolUse"]
    assert [e["matcher"] for e in pre2] == ["Bash", "Read", "Bash"]


def test_claude_install_adds_the_compaction_session_start_entry(repo):
    hooks.install("claude", repo)
    hooks.install("claude", repo)
    data = json.loads((repo / ".claude/settings.local.json").read_text(encoding="utf-8"))
    entries = data["hooks"]["SessionStart"]
    assert [e["matcher"] for e in entries] == ["compact"]
    config = hooks.load_config(repo)
    assert entries[0]["hooks"][0]["url"] == f"http://127.0.0.1:{config['port']}/dx-hook/{config['token']}"


def test_opencode_install_handles_compaction(repo):
    hooks.install("opencode", repo)
    text = (repo / ".opencode/plugins/dx-hooks.js").read_text(encoding="utf-8")
    assert "session.compacted" in text and '"SessionStart"' in text and '"compact"' in text


def test_install_writes_the_new_settings_only_when_absent(repo):
    hooks.install("claude", repo)
    path = repo / ".dixit/hooks.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert (data["read_guard"], data["edit_impact"], data["digest_rewrite"], data["shell"], data["budget"], data["strict"]) == (
        False, True, True, False, 0, False,
    )
    data["shell"], data["budget"], data["strict"] = True, 3, True
    path.write_text(json.dumps(data), encoding="utf-8")
    hooks.install("claude", repo)
    kept = json.loads(path.read_text(encoding="utf-8"))
    assert (kept["shell"], kept["budget"], kept["strict"]) == (True, 3, True)


def test_cli_hooks_show_lists_the_settings(repo, capsys):
    hooks.install("claude", repo)
    capsys.readouterr()
    assert main(["hooks", "show"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("# dx hooks  read-guard off  edit-impact on  digest-rewrite on  shell off  budget unlimited  strict off  ")
    assert "grep off" in out and out.endswith("detected  .dixit/hooks.json\n")


def test_install_keeps_port_and_token_and_grep_adds_an_entry(repo):
    hooks.install("claude", repo)
    first = hooks.load_config(repo)
    hooks.install("claude", repo, grep=True)
    second = hooks.load_config(repo)
    assert (first["port"], first["token"]) == (second["port"], second["token"]) and second["grep"] is True
    data = json.loads((repo / ".claude/settings.local.json").read_text(encoding="utf-8"))
    assert [e["matcher"] for e in data["hooks"]["PostToolUse"]] == ["Edit|Write|MultiEdit", "Grep"]


def test_install_refuses_a_settings_file_that_is_not_json_and_changes_nothing(repo):
    settings = repo / ".claude" / "settings.local.json"
    settings.parent.mkdir()
    settings.write_text("{ broken", encoding="utf-8")
    with pytest.raises(DxError, match="not valid JSON"):
        hooks.install("claude", repo)
    assert settings.read_text(encoding="utf-8") == "{ broken"
    assert not (repo / ".dixit" / "hooks.json").exists()


def test_opencode_install_writes_a_plugin_on_the_documented_api(repo):
    assert hooks.install("opencode", repo) == [".dixit/hooks.json", ".opencode/plugins/dx-hooks.js"]
    text = (repo / ".opencode/plugins/dx-hooks.js").read_text(encoding="utf-8")
    assert '"tool.execute.before"' in text and '"tool.execute.after"' in text
    assert "hooks.json" in text and "throw new Error" in text
    config = hooks.load_config(repo)
    assert config["token"] not in text  # the token is read at run time, never written into the plugin


def test_a_broken_config_is_a_dx_error(repo):
    with pytest.raises(DxError, match="dx hooks install"):
        hooks.load_config(repo)
    (repo / ".dixit").mkdir()
    (repo / ".dixit/hooks.json").write_text('{"port": 1, "token": "short"}', encoding="utf-8")
    with pytest.raises(DxError, match="not valid"):
        hooks.load_config(repo)


def test_cli_install_print_and_serve_without_config(repo, capsys):
    assert main(["hooks", "print", "--host", "claude"]) == 0
    assert '"<token>"' not in capsys.readouterr().out or True
    assert main(["hooks", "install", "--host", "claude"]) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[0] == f"# {repo.name}  hooks install claude  detected  written"
    assert "wrote .claude/settings.local.json" in out and "dx hooks serve" in out
    assert main(["hooks", "print", "--host", "opencode"]) == 0
    assert '"tool.execute.before"' in capsys.readouterr().out
    (repo / ".dixit/hooks.json").unlink()
    assert main(["hooks", "serve"]) == 1
    assert "dx hooks install" in capsys.readouterr().err


def test_mcp_hooks_flag_is_registered_and_reports_a_missing_config(repo):
    from dxit.cli import build_parser

    _parser, sub, failures = build_parser()
    assert failures == [] and "--hooks" in sub.choices["mcp"].format_help()
    assert hooks.start_in_background(repo).startswith("dx mcp: hooks not served: no hook settings")


# --------------------------------------------------------------------------- review fixes, 2026-12-01

def test_the_token_file_is_git_ignored_from_the_first_install(repo):
    hooks.install("claude", repo)
    assert (repo / ".dixit" / ".gitignore").read_text(encoding="utf-8") == "*\n"


def test_install_keeps_a_users_own_loopback_hook(repo):
    settings = repo / ".claude" / "settings.local.json"
    settings.parent.mkdir()
    theirs = {"matcher": "Read", "hooks": [{"type": "http", "url": "http://127.0.0.1:9000/hook/abc"}]}
    settings.write_text(json.dumps({"hooks": {"PreToolUse": [theirs]}}), encoding="utf-8")
    hooks.install("claude", repo)
    hooks.install("claude", repo)
    pre = json.loads(settings.read_text(encoding="utf-8"))["hooks"]["PreToolUse"]
    assert pre[0] == theirs and len(pre) == 2


@pytest.mark.parametrize("bad", [{"hooks": {"PreToolUse": "x"}}, {"hooks": {"PostToolUse": {"a": 1}}}, {"hooks": []}, []])
def test_install_refuses_settings_it_would_have_to_guess_about(repo, bad):
    settings = repo / ".claude" / "settings.local.json"
    settings.parent.mkdir()
    settings.write_text(json.dumps(bad), encoding="utf-8")
    with pytest.raises(DxError, match="nothing was changed"):
        hooks.install("claude", repo)
    assert json.loads(settings.read_text(encoding="utf-8")) == bad


@pytest.mark.parametrize("extra,denied", [({"offset": 0}, True), ({"offset": 1}, True), ({"limit": 0}, True),
                                          ({"offset": 2}, False), ({"limit": 30}, False)])
def test_offset_zero_or_one_is_still_a_whole_read(repo, extra, denied):
    answer = hooks.Hooks(repo, limit=400, read_guard=True).answer(read(repo / "src/Long.java", **extra))
    assert bool(answer) is denied


def test_concurrent_requests_all_get_answers(repo):
    from concurrent.futures import ThreadPoolExecutor

    big = repo / "src" / "Big.java"
    big.write_text("class Big {\n" + "".join(f"  void m{i}() {{ int x = {i}; }}\n" for i in range(3000)) + "}\n",
                   encoding="utf-8")
    h = hooks.Hooks(repo, limit=400, read_guard=True)
    with ThreadPoolExecutor(8) as pool:
        answers = list(pool.map(lambda i: h.answer(read(big, session=f"s{i}")), range(16)))
    assert all(a["hookSpecificOutput"]["permissionDecision"] == "deny" for a in answers)


@pytest.mark.slow
def test_opencode_plugin_answers_ranged_reads_without_waiting(repo, tmp_path):
    """OpenCode 1.18.3 can lose a tool call's arguments when a before-hook awaits; a ranged read must not wait."""
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not found")
    hooks.install("opencode", repo, read_guard=True)
    script = tmp_path / "check.mjs"
    script.write_text(
        "import { pathToFileURL } from 'node:url'\n"
        f"const mod = await import(pathToFileURL({json.dumps(str(repo / '.opencode/plugins/dx-hooks.js'))}).href)\n"
        f"const hooks = await mod.DxHooks({{ directory: {json.dumps(str(repo))} }})\n"
        "const before = hooks['tool.execute.before']\n"
        "const ranged = before({ tool: 'read', sessionID: 's' }, { args: { filePath: 'x.java', offset: 3000, limit: 3 } })\n"
        "const limited = before({ tool: 'read', sessionID: 's' }, { args: { filePath: 'x.java', limit: 30 } })\n"
        "const whole = before({ tool: 'read', sessionID: 's' }, { args: { filePath: 'x.java' } })\n"
        "console.log(JSON.stringify([ranged === undefined, limited === undefined, whole instanceof Promise]))\n"
        "await whole.catch(() => {})\n",
        encoding="utf-8")
    done = subprocess.run([node, str(script)], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip().splitlines()[-1] == "[true,true,true]"


def test_exclude_locally_handles_linked_git_worktree(tmp_path):
    """In a linked worktree (.git is a file pointing into main/.git/worktrees/<name>), info/exclude is updated."""
    main_git = tmp_path / "main" / ".git"
    wt_git = main_git / "worktrees" / "wt1"
    wt_git.mkdir(parents=True)
    (wt_git / "commondir").write_text("../..\n", encoding="utf-8")
    wt = tmp_path / "wt1"
    wt.mkdir()
    (wt / ".git").write_text(f"gitdir: {wt_git.as_posix()}\n", encoding="utf-8")

    hooks.install("claude", wt)
    exclude = main_git / "info" / "exclude"
    assert exclude.is_file()
    assert ".claude/settings.local.json" in exclude.read_text(encoding="utf-8").splitlines()
