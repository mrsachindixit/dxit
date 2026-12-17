"""Tests for the opt-in, read-only local LSP adapter (protocol, pool, security, and CLI)."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

from dxit import lsp
from dxit.cli import main
from dxit.common import DxError

# Tiny mock LSP server speaking real Content-Length JSON-RPC 2.0 over stdio.
MOCK_LSP_SERVER = """\
import json, sys
from pathlib import Path

def read_msg():
    length = None
    while True:
        line = sys.stdin.buffer.readline()
        if not line:
            return None
        s = line.strip()
        if not s:
            break
        if s.lower().startswith(b"content-length:"):
            length = int(s.split(b":", 1)[1].strip())
    if not length:
        return None
    return json.loads(sys.stdin.buffer.read(length).decode("utf-8"))

def send_msg(obj):
    body = json.dumps(obj).encode("utf-8")
    sys.stdout.buffer.write(f"Content-Length: {len(body)}\\r\\n\\r\\n".encode("ascii") + body)
    sys.stdout.buffer.flush()

root_uri = ""
while True:
    msg = read_msg()
    if msg is None:
        break
    method = msg.get("method")
    req_id = msg.get("id")
    if method == "initialize":
        root_uri = msg["params"]["rootUri"]
        send_msg({"jsonrpc": "2.0", "id": req_id, "result": {"capabilities": {}}})
    elif method == "textDocument/references":
        app_uri = root_uri.rstrip("/") + "/pkg/app.py"
        send_msg({
            "jsonrpc": "2.0", "id": req_id,
            "result": [{"uri": app_uri, "range": {"start": {"line": 2, "character": 11}, "end": {"line": 2, "character": 18}}}],
        })
    elif method == "textDocument/implementation":
        impl_uri = root_uri.rstrip("/") + "/pkg/impl.py"
        send_msg({
            "jsonrpc": "2.0", "id": req_id,
            "result": [{"uri": impl_uri, "range": {"start": {"line": 2, "character": 6}, "end": {"line": 2, "character": 12}}}],
        })
    elif method == "shutdown":
        send_msg({"jsonrpc": "2.0", "id": req_id, "result": None})
    elif method == "exit":
        break
"""


@pytest.fixture
def py_repo(tmp_path, monkeypatch) -> tuple[Path, list[str]]:
    root = tmp_path / "pyapp"
    (root / ".git").mkdir(parents=True)
    (root / "pkg").mkdir()
    (root / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (root / "pkg" / "core.py").write_text(
        "class Shape:\n    def area(self) -> float:\n        return 0.0\n",
        encoding="utf-8",
    )
    (root / "pkg" / "impl.py").write_text(
        "from pkg.core import Shape\n\nclass Circle(Shape):\n    def area(self) -> float:\n        return 1.0\n",
        encoding="utf-8",
    )
    (root / "pkg" / "app.py").write_text(
        "from pkg.core import Shape\n\ndef render(s: Shape) -> float:\n    return s.area()\n",
        encoding="utf-8",
    )
    server_script = tmp_path / "mock_lsp.py"
    server_script.write_text(MOCK_LSP_SERVER, encoding="utf-8")
    monkeypatch.chdir(root)
    return root, [sys.executable, str(server_script)]


def test_lsp_security_refuses_executable_inside_repo(tmp_path, monkeypatch):
    root = tmp_path / "untrusted"
    root.mkdir()
    fake = root / ("pylsp.exe" if sys.platform == "win32" else "pylsp")
    fake.write_bytes(b"#!/bin/sh\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(root))
    assert lsp.find_server("python", root) is None


def test_lsp_missing_server_raises_clean_dx_error(tmp_path, monkeypatch):
    root = tmp_path / "empty"
    (root / ".git").mkdir(parents=True)
    (root / "a.py").write_text("def run():\n    return 1\n", encoding="utf-8")
    monkeypatch.setenv("PATH", "")
    with pytest.raises(DxError, match="no allow-listed local LSP server found"):
        lsp.query_callers(root, "a.py", "run", pool=lsp.LspSessionPool())


def test_lsp_real_stdio_references_implementations_and_idle_reap(py_repo):
    root, cmd = py_repo
    pool = lsp.LspSessionPool(idle_timeout=0.05)
    try:
        rows, srv = lsp.query_callers(root, "pkg/core.py", "area", container="Shape", pool=pool, command=cmd)
        assert srv == Path(sys.executable).stem
        assert len(rows) == 1
        assert rows[0]["caller"] == "pkg/app.py::render"
        assert rows[0]["relation"] == "lsp-ref"
        assert rows[0]["source"] == "pkg/app.py:3"

        impls, _srv = lsp.query_implementers(root, "pkg/core.py", "Shape", pool=pool, command=cmd)
        assert len(impls) == 1
        assert impls[0]["implementer"] == "pkg/impl.py::Circle"
        assert impls[0]["source"] == "pkg/impl.py:3"

        # Idle timeout reaps the lazy server cleanly.
        time.sleep(0.08)
        assert pool.reap_idle() == 1
    finally:
        pool.close_all()


def test_lsp_cli_callers_implementers_and_impact(py_repo, monkeypatch, capsys):
    root, cmd = py_repo
    pool = lsp.LspSessionPool(idle_timeout=30.0)
    monkeypatch.setattr(lsp, "_POOL", pool)
    monkeypatch.setattr(lsp, "find_server", lambda lang, r: (cmd[0], tuple(cmd[1:])))
    try:
        code = main(["callers", "Shape.area", "--lsp"])
        cap = capsys.readouterr()
        assert (code, cap.err) == (0, "")
        assert cap.out.startswith("# callers Shape.area  1 call site(s) in 1 caller(s)  exact  fresh\n")
        assert "pkg/app.py::render  1 call(s)  lsp-ref  pkg/app.py:3" in cap.out

        code = main(["implementers", "Shape", "--lsp"])
        cap = capsys.readouterr()
        assert (code, cap.err) == (0, "")
        assert "pkg/impl.py::Circle  pkg/impl.py:3" in cap.out

        from dxit import githistory
        monkeypatch.setattr(githistory, "git", lambda r, *a: (1, ""))
        code = main(["impact", "Shape.area", "--lsp"])
        cap = capsys.readouterr()
        assert (code, cap.err) == (0, "")
        assert "exact  fresh" in cap.out.splitlines()[0]
        assert "pkg/app.py::render -> Shape.area" in cap.out
        assert "pkg/impl.py::Circle implements Shape" in cap.out
    finally:
        pool.close_all()


def test_scip_and_lsp_cannot_be_combined(py_repo, capsys):
    code = main(["callers", "Shape.area", "--scip", "index.scip", "--lsp"])
    cap = capsys.readouterr()
    assert code == 1 and cap.out == ""
    assert "--scip and --lsp cannot be combined" in cap.err
