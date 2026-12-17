"""Fast tests for dx setup: zero-default MCP, opt-in --mcp, silent-when-clean hooks, skills, merging, refusals, dry run."""

import json
from pathlib import Path

import pytest

from dxit.cli import main
from dxit.common import DxError
from dxit.setup import CLAUDE_SERVER, MCP_OFF_NOTE, NOTE_BEGIN, NOTE_END, run_setup

REPO = Path(__file__).resolve().parents[1]

COPILOT_SERVER = {"type": "local", "command": "dx", "args": ["mcp", "--tools", "small"],
                  "tools": ["brief", "callers", "implementers", "digest"]}


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    (root / ".git" / "info").mkdir(parents=True)
    monkeypatch.chdir(root)
    return root.resolve()


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


# --------------------------------------------------------------------------- default setup (zero idle MCP tax)


def test_claude_setup_defaults_zero_mcp_silent_hooks_and_skills(project):
    out = run_setup("claude", project)
    assert out.splitlines()[0] == f"# {project.name}  setup claude  detected  written"
    assert not (project / ".mcp.json").exists()
    assert MCP_OFF_NOTE in out
    assert (project / ".claude" / "commands" / "dx-impact.md").is_file()
    assert (project / ".claude" / "commands" / "dx-brief.md").is_file()
    local = load(project / ".claude" / "settings.local.json")
    assert "enabledMcpjsonServers" not in local
    assert [e["matcher"] for e in local["hooks"]["PreToolUse"]] == ["Bash"]  # no Read guard by default
    cfg = load(project / ".dixit" / "hooks.json")
    assert (cfg["read_guard"], cfg["shell"], cfg["edit_impact"], cfg["digest_rewrite"]) == (False, False, True, True)
    text = (project / "CLAUDE.md").read_text(encoding="utf-8")
    assert text.count(NOTE_BEGIN) == 1 and text.count(NOTE_END) == 1
    assert "dx impact" in text and "dx insights review" in text
    assert ".claude/settings.local.json" in (project / ".git/info/exclude").read_text(encoding="utf-8")
    assert str(project) not in out
    assert out.count("wrote .claude/settings.local.json") == 1


def test_no_note_flag_skips_claude_and_agents_md(project):
    run_setup("claude", project, note=False)
    assert not (project / "CLAUDE.md").exists()
    assert (project / ".claude" / "commands" / "dx-impact.md").is_file()
    assert main(["setup", "--host", "opencode", "--no-note"]) == 0
    assert not (project / "AGENTS.md").exists()
    assert main(["setup", "--host", "copilot", "--no-note"]) == 0
    assert not (project / "AGENTS.md").exists()


def test_opencode_setup_defaults_zero_mcp_silent_hooks_and_skills(project):
    out = run_setup("opencode", project)
    assert not (project / "opencode.json").exists()
    assert MCP_OFF_NOTE in out
    assert (project / ".opencode" / "plugins" / "dx-hooks.js").is_file()
    assert (project / ".opencode" / "commands" / "dx-impact.md").is_file()
    assert (project / ".opencode" / "commands" / "dx-brief.md").is_file()
    text = (project / "AGENTS.md").read_text(encoding="utf-8")
    assert NOTE_BEGIN in text and "dx impact" in text and "dx insights review" in text
    assert not (project / ".mcp.json").exists() and not (project / ".claude").exists()


def test_copilot_setup_defaults_zero_mcp_prompts_and_note(project):
    out = run_setup("copilot", project)
    assert out.splitlines()[0] == f"# {project.name}  setup copilot  detected  written"
    assert not (project / ".mcp.json").exists()
    assert MCP_OFF_NOTE in out
    assert (project / ".github" / "prompts" / "dx-impact.prompt.md").is_file()
    assert (project / ".github" / "prompts" / "dx-brief.prompt.md").is_file()
    text = (project / "AGENTS.md").read_text(encoding="utf-8")
    assert text.count(NOTE_BEGIN) == 1 and text.count(NOTE_END) == 1
    assert "dx impact" in text and "dx insights review" in text
    assert not (project / ".dixit").exists()  # no hooks for copilot
    assert "hooks" not in out


def test_no_skills_flag_skips_slash_commands(project):
    run_setup("claude", project, skills=False)
    assert not (project / ".claude" / "commands").exists()
    assert (project / ".dixit" / "hooks.json").is_file()


# --------------------------------------------------------------------------- opt-in --mcp behavior


def test_claude_setup_with_mcp_writes_server_hooks_and_approval(project):
    out = run_setup("claude", project, mcp=True)
    assert MCP_OFF_NOTE not in out
    server = load(project / ".mcp.json")["mcpServers"]["dx"]
    assert server == {"type": "stdio", "command": "dx",
                      "args": ["mcp", "--hooks", "--root", "${CLAUDE_PROJECT_DIR:-.}"], "alwaysLoad": True}
    local = load(project / ".claude" / "settings.local.json")
    assert local["enabledMcpjsonServers"] == ["dx"]
    assert [e["matcher"] for e in local["hooks"]["PreToolUse"]] == ["Bash"]
    assert (project / ".dixit" / "hooks.json").is_file()
    assert out.count("wrote .claude/settings.local.json") == 1


def test_claude_setup_merges_and_is_idempotent(project):
    (project / ".mcp.json").write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}, "extra": 1}),
                                       encoding="utf-8")
    (project / ".claude").mkdir()
    (project / ".claude/settings.local.json").write_text(
        json.dumps({"enabledMcpjsonServers": ["other"], "permissions": {"allow": ["Read"]}}), encoding="utf-8")
    (project / "CLAUDE.md").write_text("# Project\n\nOwn text.", encoding="utf-8")
    for _ in range(2):
        run_setup("claude", project, note=True, mcp=True)
    mcp = load(project / ".mcp.json")
    assert set(mcp["mcpServers"]) == {"other", "dx"} and mcp["extra"] == 1
    local = load(project / ".claude/settings.local.json")
    assert local["enabledMcpjsonServers"] == ["other", "dx"] and local["permissions"] == {"allow": ["Read"]}
    text = (project / "CLAUDE.md").read_text(encoding="utf-8")
    assert text.startswith("# Project\n\nOwn text.\n") and text.count(NOTE_BEGIN) == 1 and text.count(NOTE_END) == 1
    assert "dx impact" in text and "dx insights review" in text


@pytest.mark.parametrize("name,host,use_mcp", [
    (".mcp.json", "claude", True),
    ("opencode.json", "opencode", True),
    (".claude/settings.local.json", "claude", False),
    (".mcp.json", "copilot", True),
])
def test_a_file_that_is_not_json_is_refused_and_nothing_is_written(project, name, host, use_mcp):
    path = project / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{ broken", encoding="utf-8")
    with pytest.raises(DxError, match="not valid JSON"):
        run_setup(host, project, mcp=use_mcp)
    assert path.read_text(encoding="utf-8") == "{ broken"
    assert not (project / ".dixit").exists()


def test_opencode_setup_with_mcp_writes_config_and_plugin(project):
    run_setup("opencode", project, note=True, mcp=True)
    config = load(project / "opencode.json")
    assert config["mcp"]["dx"] == {"type": "local", "command": ["dx", "mcp", "--hooks"], "enabled": True}
    assert config["$schema"] == "https://opencode.ai/config.json"
    assert (project / ".opencode/plugins/dx-hooks.js").is_file()
    assert NOTE_BEGIN in (project / "AGENTS.md").read_text(encoding="utf-8")
    assert not (project / ".mcp.json").exists() and not (project / ".claude").exists()


def test_opencode_jsonc_is_left_to_the_user_when_mcp_requested(project):
    (project / "opencode.jsonc").write_text("// comments\n{}", encoding="utf-8")
    with pytest.raises(DxError, match="opencode.jsonc exists"):
        run_setup("opencode", project, mcp=True)
    assert not (project / ".dixit").exists()


def test_copilot_setup_with_mcp_writes_server_and_note(project):
    out = run_setup("copilot", project, mcp=True)
    assert out.splitlines()[0] == f"# {project.name}  setup copilot  detected  written"
    assert load(project / ".mcp.json")["mcpServers"]["dx"] == COPILOT_SERVER
    text = (project / "AGENTS.md").read_text(encoding="utf-8")
    assert text.count(NOTE_BEGIN) == 1 and text.count(NOTE_END) == 1
    assert not (project / ".dixit").exists()
    assert "then start copilot in this folder and trust it when asked" in out
    assert "hooks" not in out


def test_copilot_setup_is_idempotent(project):
    run_setup("copilot", project, mcp=True)
    first = ((project / ".mcp.json").read_bytes(), (project / "AGENTS.md").read_bytes())
    run_setup("copilot", project, mcp=True)
    assert ((project / ".mcp.json").read_bytes(), (project / "AGENTS.md").read_bytes()) == first


def test_copilot_setup_merges_and_keeps_existing_agents_md(project):
    (project / ".mcp.json").write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}, "extra": 1}),
                                       encoding="utf-8")
    (project / "AGENTS.md").write_text("# Project\n\nOwn text.", encoding="utf-8")
    run_setup("copilot", project, mcp=True)
    mcp = load(project / ".mcp.json")
    assert set(mcp["mcpServers"]) == {"other", "dx"} and mcp["extra"] == 1
    assert mcp["mcpServers"]["dx"] == COPILOT_SERVER
    text = (project / "AGENTS.md").read_text(encoding="utf-8")
    assert text.startswith("# Project\n\nOwn text.\n") and text.count(NOTE_BEGIN) == 1 and text.count(NOTE_END) == 1


def test_copilot_refuses_a_claude_dx_entry_and_writes_nothing(project):
    (project / ".mcp.json").write_text(json.dumps({"mcpServers": {"dx": CLAUDE_SERVER}}), encoding="utf-8")
    before = (project / ".mcp.json").read_bytes()
    with pytest.raises(DxError, match=r"already has a dx server for another host.*nothing was changed"):
        run_setup("copilot", project, mcp=True)
    assert (project / ".mcp.json").read_bytes() == before
    assert not (project / "AGENTS.md").exists() and not (project / ".dixit").exists()


def test_claude_refuses_a_copilot_dx_entry_and_writes_nothing(project):
    run_setup("copilot", project, mcp=True)
    before = (project / ".mcp.json").read_bytes()
    with pytest.raises(DxError, match=r"dx server for Copilot CLI.*nothing was changed"):
        run_setup("claude", project, mcp=True)
    assert (project / ".mcp.json").read_bytes() == before
    assert not (project / ".claude").exists()


def test_copilot_dry_run_writes_nothing_and_mentions_no_hooks(project):
    out = run_setup("copilot", project, dry_run=True)
    assert "would write AGENTS.md:" in out
    assert "would write .github/prompts/dx-impact.prompt.md:" in out
    assert MCP_OFF_NOTE in out
    assert "hooks" not in out
    assert not (project / ".mcp.json").exists() and not (project / "AGENTS.md").exists()
    assert not (project / ".dixit").exists()


def test_cli_copilot_setup(project, capsys):
    assert main(["setup", "--host", "copilot", "--dry-run"]) == 0
    assert "dry run" in capsys.readouterr().out.splitlines()[0]
    assert main(["setup", "--host", "copilot"]) == 0
    out = capsys.readouterr().out
    assert "wrote AGENTS.md" in out and MCP_OFF_NOTE in out and "hooks" not in out
    assert main(["setup", "--host", "copilot", "--mcp"]) == 0
    out_mcp = capsys.readouterr().out
    assert "wrote .mcp.json" in out_mcp


def test_an_unknown_host_is_refused(project):
    with pytest.raises(DxError, match="host must be claude, opencode or copilot"):
        run_setup("zed", project)
    assert not (project / ".mcp.json").exists() and not (project / "AGENTS.md").exists()


def test_no_hooks_and_dry_run(project):
    run_setup("opencode", project, hooks=False)
    assert not (project / ".opencode" / "plugins").exists() and not (project / ".dixit").exists()
    assert (project / ".opencode" / "commands" / "dx-impact.md").is_file()
    out = run_setup("claude", project, dry_run=True)
    assert "would write .claude/commands/dx-impact.md:" in out and "would install silent-when-clean hooks" in out
    assert MCP_OFF_NOTE in out
    assert not (project / ".mcp.json").exists() and not (project / ".claude").exists()


def test_cli_setup(project, capsys):
    assert main(["setup", "--host", "claude", "--dry-run"]) == 0
    assert "dry run" in capsys.readouterr().out.splitlines()[0]
    assert main(["setup", "--host", "claude"]) == 0
    out = capsys.readouterr().out
    assert "wrote .claude/commands/dx-impact.md" in out and "wrote CLAUDE.md" in out and MCP_OFF_NOTE in out
    assert not (project / ".mcp.json").exists()
    assert main(["setup", "--host", "claude", "--mcp"]) == 0
    assert "wrote .mcp.json" in capsys.readouterr().out


def test_plugin_and_marketplace_files_agree():
    plugin = REPO / "integrations" / "claude-code"
    assert load(plugin / ".claude-plugin" / "plugin.json")["name"] == "dx"
    server = load(plugin / ".mcp.json")["mcpServers"]["dx"]
    assert server["command"] == "dx" and server["args"][:2] == ["mcp", "--hooks"] and not server.get("alwaysLoad")
    skill = (plugin / "skills" / "dx" / "SKILL.md").read_text(encoding="utf-8")
    assert skill.startswith("---\nname: dx\ndescription: ")
    market = load(REPO / ".claude-plugin" / "marketplace.json")
    assert market["plugins"][0]["name"] == "dx" and market["plugins"][0]["source"] == "./integrations/claude-code"
    for cmd in ("dx impact", "dx brief", "dx insights review", "dx callers", "dx implementers",
                "dx dependents", "dx affected", "dx digest"):
        assert f"`{cmd}`" in skill


def test_note_markers_out_of_order_are_refused_and_nothing_is_written(project):
    (project / "CLAUDE.md").write_text(f"x\n{NOTE_END}\ny\n{NOTE_BEGIN}\n", encoding="utf-8")
    with pytest.raises(DxError, match="note markers"):
        run_setup("claude", project, note=True)
    assert not (project / ".mcp.json").exists() and not (project / ".dixit").exists()


def test_a_bad_hooks_shape_is_refused_before_mcp_json_is_written(project):
    (project / ".claude").mkdir()
    (project / ".claude/settings.local.json").write_text(json.dumps({"hooks": {"PreToolUse": "x"}}), encoding="utf-8")
    with pytest.raises(DxError, match="nothing was changed"):
        run_setup("claude", project, mcp=True)
    assert not (project / ".mcp.json").exists() and not (project / ".dixit").exists()


def test_a_write_that_fails_midway_puts_every_file_back(project, monkeypatch):
    """Setup is all or nothing: a failure on a later file restores the files written before it."""
    (project / ".mcp.json").write_text('{"mcpServers": {"other": {"command": "x"}}, "future": 1}\n', encoding="utf-8")
    before = (project / ".mcp.json").read_bytes()
    import dxit.setup as setup_module

    def refuse(_root):
        raise DxError(".claude/settings.local.json: cannot be written (locked)")

    monkeypatch.setattr(setup_module, "_approve_claude_server", refuse)
    with pytest.raises(DxError, match="put back"):
        run_setup("claude", project, mcp=True)
    assert (project / ".mcp.json").read_bytes() == before
    assert not (project / ".dixit" / "hooks.json").exists()
    assert not (project / ".claude" / "settings.local.json").exists()
    assert not (project / ".claude" / "commands" / "dx-impact.md").exists()


def test_hooks_install_leaves_the_token_alone_when_settings_are_read_only(project):
    import os
    import stat

    from dxit import hooks

    hooks.install("claude", project)
    config = (project / ".dixit" / "hooks.json").read_bytes()
    settings = project / ".claude" / "settings.local.json"
    settings.chmod(stat.S_IREAD)
    try:
        if os.access(settings, os.W_OK):
            pytest.skip("this OS lets the owner write a read-only file")
        (project / ".dixit" / "hooks.json").unlink()
        with pytest.raises(DxError, match="nothing was changed"):
            hooks.install("claude", project)
        assert not (project / ".dixit" / "hooks.json").exists()
    finally:
        settings.chmod(stat.S_IREAD | stat.S_IWRITE)
    assert config
