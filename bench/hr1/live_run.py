"""Paired live-agent benchmark runner for HR1 (real OSS repositories + TypeScript SCIP).

Compares two arms on every task:
- ``baseline``: stock agent with native tools (Read, Grep, Glob, Bash/Shell), ``javap`` on PATH,
  zero ``dx`` binary on PATH, zero hooks, zero MCP, zero dx notes.
- ``dx``: ``dx`` installed via ``dx setup --host <host> --note`` (zero idle MCP schema tax,
  silent-when-clean hooks + /dx-impact & /dx-brief skills + 4-line note in AGENTS.md / CLAUDE.md,
  plus warm local ``.dixit/`` index and ``dx link --discover ..`` for multi-repo workspaces).

Hosts:
- ``opencode``: OpenCode CLI (``opencode run --format json``, OpenAI, Google, xAI, DeepSeek, Moonshot AI, Zhipu AI, Alibaba Qwen)
- ``claude``:   Claude Code CLI (``claude -p --output-format stream-json --verbose``, Anthropic models)
- ``copilot``:  GitHub Copilot CLI (``copilot -p --output-format json``, OpenAI / Copilot models)

Records go to ``bench/runs-hr1/<set>/runs.jsonl`` (one compact JSON line per run);
raw transcripts go to ``<work>/logs/<set>/`` (outside git).

Usage:
    uv run python -m bench.hr1.live_run --host opencode --model opencode/deepseek-v4.1-flash-free \\
        --set hr1-pilot-deepseek --reps 1 --cap-usd 2.0
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import tomllib
from datetime import datetime, timezone
from pathlib import Path

from . import opencode_stream as oc_events
from .opencode_stream import npm_program
from dxit.setup import run_setup

from .real_tasks import HR1_REAL_TASKS, RealHr1Task, prepare_workspace, score_real_task

PROJECT = Path(__file__).resolve().parents[2]
RUNS_ROOT = PROJECT / "bench" / "runs-hr1"
DEFAULT_CACHE = PROJECT.parent / "dxit-bench-cache"


def _default_jdk_bin() -> Path | None:
    p = PROJECT / "bench" / "repos.toml"
    if p.is_file():
        cfg = tomllib.loads(p.read_text(encoding="utf-8"))
        jb = (cfg.get("bench") or {}).get("jdk_bin")
        if jb and Path(jb).is_dir():
            return Path(jb)
    jh = os.environ.get("JAVA_HOME")
    if jh and (Path(jh) / "bin").is_dir():
        return Path(jh) / "bin"
    return None
TIMEOUT_S = 300
ARMS = ("baseline", "dx")

_DX_CMD_RE = re.compile(r"(?:^|[;&|\n`]\s*|['\"])(?:[\w./\\:-]*[/\\])?dx(?:\.exe)?\s+([a-z][a-z0-9_-]*)", re.I)


def load_list_prices() -> dict[str, dict[str, float]]:
    """Combine list prices from bench/hr1/prices.toml (and older bench price tables if present; USD per 1M tokens)."""
    prices: dict[str, dict[str, float]] = {}
    for rel in ("bench/hy/prices.toml", "bench/prices.toml", "bench/hr1/prices.toml"):
        p = PROJECT / rel
        if not p.is_file():
            continue
        data = tomllib.loads(p.read_text(encoding="utf-8"))
        for model, table in (data.get("models") or {}).items():
            prices[model] = {k: float(v) for k, v in table.items()}
    # Add OpenCode Go list prices for newer models if absent
    prices.setdefault("opencode-go/deepseek-v4-pro", {"input": 0.30, "output": 1.20, "cache_read": 0.03, "cache_write": 0.30})
    prices.setdefault("opencode-go/glm-5.3-flash", {"input": 0.10, "output": 0.40, "cache_read": 0.02, "cache_write": 0.10})
    prices.setdefault("opencode-go/glm-5.4", {"input": 1.40, "output": 4.40, "cache_read": 0.26, "cache_write": 1.40})
    prices.setdefault("opencode-go/kimi-k3", {"input": 0.60, "output": 2.50, "cache_read": 0.15, "cache_write": 0.60})
    prices.setdefault("opencode-go/gpt-5.6-luna", {"input": 1.25, "output": 5.00, "cache_read": 0.125, "cache_write": 1.25})
    prices.setdefault("opencode-go/qwen4-max", {"input": 1.60, "output": 6.40, "cache_read": 0.16, "cache_write": 1.60})
    prices.setdefault("opencode-go/claude-haiku-5-5", {"input": 0.10, "output": 0.50, "cache_read": 0.01, "cache_write": 0.125})
    return prices


def compute_list_cost(model: str, tokens: dict[str, int], prices: dict[str, dict[str, float]]) -> float | None:
    p = prices.get(model)
    if not p:
        # Try matching suffix (e.g., claude-sonnet-5-5)
        for k, v in prices.items():
            if model.endswith(k) or k.endswith(model):
                p = v
                break
    if not p:
        return None
    cw_rate = p.get("cache_write", p.get("cache_write_5m", p.get("input", 0.0)))
    cost = (
        (tokens.get("input", 0) * p.get("input", 0.0))
        + ((tokens.get("output", 0) + tokens.get("reasoning", 0)) * p.get("output", 0.0))
        + (tokens.get("cache_read", 0) * p.get("cache_read", 0.0))
        + (tokens.get("cache_write", 0) * cw_rate)
    ) / 1_000_000.0
    return round(cost, 6)


def prompt_for(task: RealHr1Task) -> str:
    nonce = secrets.token_hex(6)
    return (
        f"[request {nonce}]\n\n"
        f"{task.question}\n\n"
        "Answer from the repository on disk. Do not modify any files.\n"
        "End your reply with a single JSON object in a ```json fenced block of the exact shape:\n"
        "```json\n"
        '{"items": ["..."]}\n'
        "```\n"
        "Put every answer entry as a string inside `items` (no duplicates, no prose inside the array)."
    )


def parse_items(text: str) -> list[str] | None:
    """Extract the `items` list from the last ```json block (or raw JSON object/array)."""
    for block in reversed(re.findall(r"```(?:json)?\s*([\s\S]*?)\s*```", text)):
        try:
            obj = json.loads(block)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("items"), list):
            return [str(x) for x in obj["items"]]
        if isinstance(obj, list) and all(isinstance(x, (str, int, float)) for x in obj):
            return [str(x) for x in obj]
    # Fallback: last {...} containing "items"
    for m in reversed(list(re.finditer(r"\{[^{}]*\"items\"\s*:\s*\[[\s\S]*?\][^{}]*\}", text))):
        try:
            obj = json.loads(m.group(0))
            if isinstance(obj, dict) and isinstance(obj.get("items"), list):
                return [str(x) for x in obj["items"]]
        except json.JSONDecodeError:
            continue
    return None


def build_env(arm: str, jdk_bin: Path | None) -> dict[str, str]:
    env = dict(os.environ)
    for k in list(env):
        if k.startswith(("DIXIT_", "DXIT_")) or k in ("VIRTUAL_ENV", "VIRTUAL_ENV_PROMPT", "PYTHONPATH", "PYTHONHOME"):
            env.pop(k, None)
    path_parts = [p for p in env.get("PATH", "").split(os.pathsep) if p]
    if arm == "baseline":
        # Strip any directory holding dx executable so baseline genuinely has no dx
        clean_parts = []
        for p in path_parts:
            dp = Path(p)
            if any((dp / name).is_file() for name in ("dx", "dx.exe", "dx.cmd", "dx.bat", "dx.ps1")):
                continue
            clean_parts.append(p)
        path_parts = clean_parts
    else:
        venv_scripts = str(Path(sys.executable).parent)
        path_parts = [venv_scripts, *[p for p in path_parts if p != venv_scripts]]
    if jdk_bin and jdk_bin.is_dir():
        jb = str(jdk_bin)
        if jb not in path_parts:
            path_parts.append(jb)
    env["PATH"] = os.pathsep.join(path_parts)
    env["DXIT_STATS"] = "0"
    return env


def _warm_opencode_plugin_deps(cwd: Path, cache: Path) -> None:
    """Populate .opencode/node_modules from a one-time cache so fresh-clone benchmarks do not charge
    OpenCode's one-time ~60s plugin npm install inside every measured task wall_s."""
    oc_dir = cwd / ".opencode"
    if not (oc_dir / "plugins" / "dx-hooks.js").is_file():
        return
    p_cache = cache / "opencode-plugin-cache"
    if not (p_cache / "node_modules").is_dir():
        p_cache.mkdir(parents=True, exist_ok=True)
        (p_cache / "plugins").mkdir(exist_ok=True)
        shutil.copy2(oc_dir / "plugins" / "dx-hooks.js", p_cache / "plugins" / "dx-hooks.js")
        # Trigger OpenCode's one-time plugin install once into p_cache using a free model
        tmp_parent = p_cache.parent / "_oc_warm_tmp"
        shutil.rmtree(tmp_parent, ignore_errors=True)
        (tmp_parent / ".opencode" / "plugins").mkdir(parents=True, exist_ok=True)
        shutil.copy2(oc_dir / "plugins" / "dx-hooks.js", tmp_parent / ".opencode" / "plugins" / "dx-hooks.js")
        try:
            subprocess.run(
                [*npm_program("opencode", "opencode-ai/bin/opencode.exe"),
                 "run", "--format", "json", "-m", "opencode/deepseek-v4.1-flash-free",
                 "--dir", str(tmp_parent), "Reply with just: ok"],
                cwd=tmp_parent, stdin=subprocess.DEVNULL, capture_output=True, timeout=180,
            )
            for item in ("node_modules", "package.json", "package-lock.json", ".gitignore"):
                src = tmp_parent / ".opencode" / item
                dst = p_cache / item
                if src.is_dir():
                    shutil.rmtree(dst, ignore_errors=True)
                    shutil.copytree(src, dst)
                elif src.is_file():
                    shutil.copy2(src, dst)
        finally:
            shutil.rmtree(tmp_parent, ignore_errors=True)
    for item in ("node_modules", "package.json", "package-lock.json"):
        src = p_cache / item
        dst = oc_dir / item
        if src.is_dir() and not dst.exists():
            shutil.copytree(src, dst)
        elif src.is_file() and not dst.exists():
            shutil.copy2(src, dst)


def setup_dx_arm(task: RealHr1Task, cwd: Path, host: str, env: dict[str, str], cache: Path | None = None) -> tuple[float, subprocess.Popen | None]:
    """Configure dx setup + warm local index + optional dx link and background hook server."""
    t0 = time.perf_counter()
    dx_exe = str(Path(sys.executable).parent / ("dx.exe" if os.name == "nt" else "dx"))
    # Run default dx setup --host <host> (5-line note + skills + silent hooks, zero idle MCP schema tax)
    if host == "agy":
        run_setup("opencode", cwd, hooks=False, note=True, mcp=False, skills=False)
    else:
        run_setup(host, cwd, hooks=(host in ("opencode", "claude")), note=True, mcp=False, skills=True)
    if host == "opencode" and cache is not None:
        _warm_opencode_plugin_deps(cwd, cache)

    # Pre-warm symbol/bytecode indexes (recorded separately as setup_s, matching returning developer)
    if task.workspace_kind == "xrepo-commons":
        ws_parent = cwd.parent
        for name in ("commons-lang", "commons-text", "commons-configuration"):
            subprocess.run([dx_exe, "index"], cwd=ws_parent / name, env=env, capture_output=True, timeout=180)
        subprocess.run([dx_exe, "link", "--discover", ".."], cwd=cwd, env=env, capture_output=True, timeout=120)
    elif task.workspace_kind in ("jsoup", "commons-lang", "gson"):
        subprocess.run([dx_exe, "index"], cwd=cwd, env=env, capture_output=True, timeout=180)
        if task.workspace_kind in ("jsoup", "commons-lang") and (cwd / "target" / "classes").is_dir():
            # Warm bytecode cache once (mirrors a developer's returning session)
            probe = "org.jsoup.nodes.Node" if task.workspace_kind == "jsoup" else "org.apache.commons.lang3.builder.ToStringStyle"
            subprocess.run([dx_exe, "implementers", probe], cwd=cwd, env=env, capture_output=True, timeout=180)

    # Start hook server for hosts that support hooks and wait until its loopback port is listening
    hook_proc: subprocess.Popen | None = None
    cfg_path = cwd / ".dixit" / "hooks.json"
    if host in ("opencode", "claude") and cfg_path.is_file():
        port = int(json.loads(cfg_path.read_text(encoding="utf-8")).get("port") or 0)
        hook_proc = subprocess.Popen(
            [dx_exe, "hooks", "serve"],
            cwd=cwd, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        if port:
            for _ in range(100):
                if hook_proc.poll() is not None:
                    break
                with socket.socket() as sock:
                    sock.settimeout(0.1)
                    if sock.connect_ex(("127.0.0.1", port)) == 0:
                        break
                time.sleep(0.1)
    return round(time.perf_counter() - t0, 2), hook_proc


def detect_dx_usage(calls: list[dict]) -> tuple[bool, list[str], bool]:
    cmds: list[str] = []
    hook_fired = False
    for c in calls:
        tool = str(c.get("tool") or "").lower()
        if c.get("dx") or tool.startswith(("dx_", "dx-")) or tool == "dx":
            cmds.append(tool)
        cmd_str = str(c.get("command") or "")
        for m in _DX_CMD_RE.finditer(cmd_str):
            cmds.append(m.group(1).lower())
        if "dx: post-edit" in str(c.get("output") or "") or "dx:" in str(c.get("error") or ""):
            hook_fired = True
    return bool(cmds or hook_fired), cmds, hook_fired


# --------------------------------------------------------------------------- host runners


def run_opencode(model: str, prompt: str, cwd: Path, env: dict[str, str], log: Path, allow_external: bool, timeout_s: int = TIMEOUT_S) -> dict:
    cfg = {
        "$schema": "https://opencode.ai/config.json",
        "permission": {
            "edit": "deny",
            "webfetch": "deny",
            "websearch": "deny",
            "external_directory": "allow" if allow_external else "deny",
        },
    }
    cfg_path = cwd / "opencode.json"
    if cfg_path.exists():
        try:
            existing = json.loads(cfg_path.read_text(encoding="utf-8"))
            existing["permission"] = cfg["permission"]
            cfg = existing
        except ValueError:
            pass
    cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8", newline="\n")

    argv = [*npm_program("opencode", "opencode-ai/bin/opencode.exe"), "run", "--format", "json", "-m", model, "--dir", str(cwd), prompt]
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout_s)
        out, err, code, timed_out = proc.stdout.decode("utf-8", "replace"), proc.stderr.decode("utf-8", "replace"), proc.returncode, False
    except subprocess.TimeoutExpired as e:
        out, err, code, timed_out = (e.stdout or b"").decode("utf-8", "replace"), "timeout", None, True
    wall = round(time.perf_counter() - t0, 2)
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(out + "\n--- stderr ---\n" + err, encoding="utf-8", newline="\n")
    parsed = oc_events.parse_stream(out, checkout=cwd)
    dx_used, dx_cmds, hook_fired = detect_dx_usage(parsed["tool_calls"])
    return {
        "code": code,
        "timed_out": timed_out,
        "wall_s": wall,
        "text": parsed["text"],
        "tokens": parsed["tokens"],
        "provider_cost_usd": parsed["cost_usd"],
        "num_turns": len(parsed["turns"]),
        "dx_used": dx_used,
        "dx_calls": dx_cmds,
        "hook_fired": hook_fired,
        "errors": parsed["errors"][:3],
    }


def run_claude(model: str, prompt: str, cwd: Path, env: dict[str, str], log: Path, timeout_s: int = TIMEOUT_S) -> dict:
    claude_exe = shutil.which("claude", path=env.get("PATH")) or "claude"
    argv = [
        claude_exe, "-p", prompt,
        "--output-format", "stream-json", "--verbose",
        "--model", model,
        "--permission-mode", "dontAsk",
        "--allowedTools", "Bash,Read,Grep,Glob",
    ]
    cenv = {
        **env,
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
        "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1",
        "ENABLE_CLAUDEAI_MCP_SERVERS": "false",
        "DISABLE_AUTOUPDATER": "1",
    }
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(argv, cwd=cwd, env=cenv, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout_s)
        out, err, code, timed_out = proc.stdout.decode("utf-8", "replace"), proc.stderr.decode("utf-8", "replace"), proc.returncode, False
    except subprocess.TimeoutExpired as e:
        out, err, code, timed_out = (e.stdout or b"").decode("utf-8", "replace"), "timeout", None, True
    wall = round(time.perf_counter() - t0, 2)
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(out + "\n--- stderr ---\n" + err, encoding="utf-8", newline="\n")

    text_chunks: list[str] = []
    calls: list[dict] = []
    tokens = {"input": 0, "output": 0, "reasoning": 0, "cache_read": 0, "cache_write": 0}
    provider_cost = 0.0
    num_turns = 0
    errors: list[str] = []
    for line in out.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        etype = ev.get("type")
        if etype == "assistant":
            msg = ev.get("message") or {}
            for blk in msg.get("content") or []:
                if not isinstance(blk, dict):
                    continue
                if blk.get("type") == "text":
                    text_chunks.append(blk.get("text") or "")
                elif blk.get("type") == "tool_use":
                    inp = blk.get("input") if isinstance(blk.get("input"), dict) else {}
                    calls.append({"tool": blk.get("name"), "command": inp.get("command") or ""})
        elif etype == "result":
            if ev.get("result"):
                text_chunks.append(str(ev["result"]))
            usage = ev.get("usage") or {}
            tokens["input"] = int(usage.get("input_tokens") or 0)
            tokens["output"] = int(usage.get("output_tokens") or 0)
            tokens["cache_read"] = int(usage.get("cache_read_input_tokens") or 0)
            tokens["cache_write"] = int(usage.get("cache_creation_input_tokens") or 0)
            provider_cost = float(ev.get("total_cost_usd") or 0.0)
            num_turns = int(ev.get("num_turns") or 0)
            if ev.get("is_error"):
                errors.append(str(ev.get("result") or "claude error")[:200])
    dx_used, dx_cmds, hook_fired = detect_dx_usage(calls)
    return {
        "code": code,
        "timed_out": timed_out,
        "wall_s": wall,
        "text": "\n".join(text_chunks),
        "tokens": tokens,
        "provider_cost_usd": round(provider_cost, 6),
        "num_turns": num_turns,
        "dx_used": dx_used,
        "dx_calls": dx_cmds,
        "hook_fired": hook_fired,
        "errors": errors,
    }


def run_copilot(model: str, prompt: str, cwd: Path, env: dict[str, str], log: Path, arm: str, timeout_s: int = TIMEOUT_S) -> dict:
    usage_file = log.with_suffix(".usage.json")
    log.parent.mkdir(parents=True, exist_ok=True)
    argv = [
        *npm_program("copilot", "@github/copilot/npm-loader.js"),
        "-p", prompt, "-C", str(cwd), "--model", model,
        "--output-format", "json", "--usage-output-file", str(usage_file),
        "--disable-builtin-mcps", "--disable-mcp-server", "github-mcp-server", "--deny-tool", "github-mcp-server",
        "--disallow-temp-dir", "--deny-url", "*",
        "--allow-tool", "shell(*)", "--allow-tool", "read", "--allow-tool", "grep", "--allow-tool", "glob",
        "--deny-tool", "write",
    ]
    if arm == "baseline":
        argv.append("--no-custom-instructions")
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout_s)
        out, err, code, timed_out = proc.stdout.decode("utf-8", "replace"), proc.stderr.decode("utf-8", "replace"), proc.returncode, False
    except subprocess.TimeoutExpired as e:
        out, err, code, timed_out = (e.stdout or b"").decode("utf-8", "replace"), "timeout", None, True
    wall = round(time.perf_counter() - t0, 2)
    log.write_text(out + "\n--- stderr ---\n" + err, encoding="utf-8", newline="\n")

    text_chunks, calls, errors = [], [], []
    turns = 0
    for line in out.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        data = ev.get("data") or {}
        kind = ev.get("type")
        if kind == "session.error":
            errors.append(str(data.get("message") or "session error")[:200])
        elif kind == "assistant.message":
            turns += 1
            if data.get("content"):
                text_chunks.append(data["content"])
        elif kind == "tool.execution_start":
            args = data.get("arguments") if isinstance(data.get("arguments"), dict) else {}
            calls.append({
                "tool": data.get("mcpToolName") or data.get("toolName") or "?",
                "command": args.get("command") or args.get("cmd") or "",
            })
    tokens = {"input": 0, "output": 0, "reasoning": 0, "cache_read": 0, "cache_write": 0}
    try:
        usage = json.loads(usage_file.read_text(encoding="utf-8"))
        details = usage.get("tokenDetails") or {}
        for k in ("input", "output", "cache_read", "cache_write"):
            tokens[k] = int((details.get(k) or {}).get("tokenCount") or 0)
    except (OSError, ValueError):
        pass
    dx_used, dx_cmds, hook_fired = detect_dx_usage(calls)
    return {
        "code": code,
        "timed_out": timed_out,
        "wall_s": wall,
        "text": "\n".join(text_chunks),
        "tokens": tokens,
        "provider_cost_usd": 0.0,
        "num_turns": turns,
        "dx_used": dx_used,
        "dx_calls": dx_cmds,
        "hook_fired": hook_fired,
        "errors": errors,
    }


# --------------------------------------------------------------------------- set runner


def run_agy(model: str, prompt: str, cwd: Path, env: dict[str, str], log: Path, allow_external: bool, timeout_s: int = TIMEOUT_S) -> dict:
    agy_exe = shutil.which("agy", path=env.get("PATH")) or "agy"
    argv = [
        agy_exe, "-p", prompt,
        "--model", model,
        "--output-format", "stream-json",
        "--dangerously-skip-permissions",
        "--print-timeout", f"{timeout_s}s",
    ]
    if allow_external:
        argv += ["--add-dir", str(cwd.parent)]
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout_s + 15)
        out, err, code, timed_out = proc.stdout.decode("utf-8", "replace"), proc.stderr.decode("utf-8", "replace"), proc.returncode, False
    except subprocess.TimeoutExpired as e:
        out, err, code, timed_out = (e.stdout or b"").decode("utf-8", "replace"), "timeout", None, True
    wall = round(time.perf_counter() - t0, 2)
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(out + "\n--- stderr ---\n" + err, encoding="utf-8", newline="\n")

    text_chunks: list[str] = []
    calls: list[dict] = []
    tokens = {"input": 0, "output": 0, "reasoning": 0, "cache_read": 0, "cache_write": 0}
    num_turns = 0
    errors: list[str] = []
    seen_steps: set[int] = set()
    for line in out.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        etype = ev.get("event")
        if etype == "step_update":
            su = ev.get("step_update") or {}
            if su.get("step_type") == "tool" and su.get("state") == "DONE":
                idx = int(su.get("step_index") or -1)
                if idx not in seen_steps:
                    seen_steps.add(idx)
                    ti = su.get("tool_info") or {}
                    params = ti.get("parameters") if isinstance(ti.get("parameters"), dict) else {}
                    calls.append({
                        "tool": su.get("tool_name") or ti.get("name") or "?",
                        "command": params.get("CommandLine") or params.get("command") or "",
                        "output": str(ti.get("output") or "")[:400],
                    })
        elif etype == "result":
            res = ev.get("result") or {}
            if res.get("response"):
                text_chunks.append(str(res["response"]))
            usage = res.get("usage") or {}
            tokens["input"] = int(usage.get("input_tokens") or 0)
            tokens["output"] = int(usage.get("output_tokens") or 0)
            tokens["reasoning"] = int(usage.get("thinking_tokens") or 0)
            tokens["cache_read"] = int(usage.get("cache_read_tokens") or 0)
            num_turns = int(res.get("num_turns") or 0)
            if res.get("status") != "SUCCESS":
                errors.append(str(res.get("error") or res.get("status") or "agy error")[:200])
    dx_used, dx_cmds, hook_fired = detect_dx_usage(calls)
    return {
        "code": code,
        "timed_out": timed_out,
        "wall_s": wall,
        "text": "\n".join(text_chunks),
        "tokens": tokens,
        "provider_cost_usd": 0.0,
        "num_turns": num_turns,
        "dx_used": dx_used,
        "dx_calls": dx_cmds,
        "hook_fired": hook_fired,
        "errors": errors,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run paired live-agent HR1 benchmark set")
    parser.add_argument("--host", choices=("opencode", "claude", "copilot", "agy"), required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--set", dest="set_name", required=True)
    parser.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    parser.add_argument("--work", type=Path, default=None)
    parser.add_argument("--jdk-bin", type=Path, default=_default_jdk_bin())
    parser.add_argument("--reps", type=int, default=1)
    parser.add_argument("--timeout", type=int, default=TIMEOUT_S)
    parser.add_argument("--cap-usd", type=float, default=5.0)
    parser.add_argument("--only", nargs="*", default=None, help="optional subset of task IDs")
    args = parser.parse_args()

    tasks = [t for t in HR1_REAL_TASKS if not args.only or t.id in args.only]
    if not tasks:
        print("No matching tasks.", file=sys.stderr)
        return 1

    prices = load_list_prices()
    run_dir = RUNS_ROOT / args.set_name
    run_dir.mkdir(parents=True, exist_ok=True)
    records_path = run_dir / "runs.jsonl"
    manifest_path = run_dir / "manifest.json"
    if not manifest_path.exists():
        manifest_path.write_text(json.dumps({
            "set": args.set_name,
            "host": args.host,
            "model": args.model,
            "reps": args.reps,
            "cap_usd": args.cap_usd,
            "tasks": [t.id for t in tasks],
            "dx_setup": f"dx setup --host {args.host} --note (zero MCP; silent hooks + skills + 4-line note)",
            "created_utc": datetime.now(timezone.utc).isoformat(),
        }, indent=2) + "\n", encoding="utf-8")

    # Resume support: skip (task_id, arm, rep) already recorded with status == "ok"
    done_keys: set[tuple[str, str, int]] = set()
    spent_usd = 0.0
    if records_path.exists():
        for ln in records_path.read_text(encoding="utf-8").splitlines():
            if not ln.strip():
                continue
            r = json.loads(ln)
            spent_usd += float(r.get("cost_usd") or r.get("provider_cost_usd") or 0.0)
            if r.get("status") == "ok":
                done_keys.add((r["task_id"], r["arm"], int(r["rep"])))

    own_work = args.work is None
    work_dir = Path(tempfile.mkdtemp(prefix=f"dx-hr1-{args.set_name}-")) if own_work else args.work
    work_dir.mkdir(parents=True, exist_ok=True)
    logs_dir = work_dir / "logs" / args.set_name

    try:
        for rep in range(args.reps):
            for task in tasks:
                for arm in ARMS:
                    if (task.id, arm, rep) in done_keys:
                        print(f"SKIP {task.id} {arm} r{rep} (already ok)", flush=True)
                        continue
                    if spent_usd >= args.cap_usd:
                        print(f"STOP: reached cap ${args.cap_usd:.2f} (spent ${spent_usd:.4f})", flush=True)
                        return 0

                    print(f"RUN  {task.id:34s} {arm:8s} r{rep} ...", flush=True)
                    cwd = prepare_workspace(task, args.cache, work_dir)
                    env = build_env(arm, args.jdk_bin if (args.jdk_bin and args.jdk_bin.is_dir()) else None)
                    setup_s = 0.0
                    hook_proc: subprocess.Popen | None = None
                    try:
                        if arm == "dx":
                            setup_s, hook_proc = setup_dx_arm(task, cwd, args.host, env, cache=args.cache)
                        prompt = prompt_for(task)
                        log_file = logs_dir / f"{task.id}__{arm}__r{rep}.log"
                        allow_ext = task.workspace_kind == "xrepo-commons"

                        if args.host == "opencode":
                            res = run_opencode(args.model, prompt, cwd, env, log_file, allow_ext, args.timeout)
                        elif args.host == "claude":
                            res = run_claude(args.model, prompt, cwd, env, log_file, args.timeout)
                        elif args.host == "agy":
                            res = run_agy(args.model, prompt, cwd, env, log_file, allow_ext, args.timeout)
                        else:
                            res = run_copilot(args.model, prompt, cwd, env, log_file, arm, args.timeout)
                    finally:
                        if hook_proc is not None and hook_proc.poll() is None:
                            hook_proc.terminate()
                            try:
                                hook_proc.wait(timeout=5)
                            except subprocess.TimeoutExpired:
                                hook_proc.kill()

                    items = parse_items(res["text"])
                    quota_or_err = bool(items is None and (res["timed_out"] or res["code"] is None or (res["errors"] and not res["text"].strip())))
                    status = "quota_or_timeout" if quota_or_err else ("ok" if items is not None else "unparsed")
                    sc = score_real_task(task, items or [])
                    list_cost = compute_list_cost(args.model, res["tokens"], prices)
                    cost_usd = list_cost if list_cost is not None else float(res["provider_cost_usd"] or 0.0)
                    spent_usd += cost_usd

                    rec = {
                        "task_id": task.id,
                        "readme_row": task.readme_row,
                        "category": task.category,
                        "arm": arm,
                        "rep": rep,
                        "host": args.host,
                        "model": args.model,
                        "status": status,
                        "precision": sc.precision,
                        "recall": sc.recall,
                        "f1": sc.f1,
                        "exact_match": sc.exact_match,
                        "tokens": res["tokens"],
                        "cost_usd": round(cost_usd, 6),
                        "provider_cost_usd": round(float(res["provider_cost_usd"] or 0.0), 6),
                        "wall_s": res["wall_s"],
                        "setup_s": setup_s,
                        "num_turns": res["num_turns"],
                        "dx_used": res["dx_used"],
                        "dx_calls": res["dx_calls"],
                        "hook_fired": res["hook_fired"],
                        "predicted_count": len(items) if items is not None else 0,
                        "gold_count": len(task.gold),
                        "errors": res["errors"],
                        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                    }
                    with records_path.open("a", encoding="utf-8", newline="\n") as fh:
                        fh.write(json.dumps(rec, separators=(",", ":")) + "\n")
                    print(
                        f"{task.id:34s} {arm:8s} r{rep}  status={status:8s}  F1={sc.f1:.3f}  "
                        f"cost=${cost_usd:.4f}  wall={res['wall_s']:5.1f}s  dx={res['dx_used']}({len(res['dx_calls'])})",
                        flush=True,
                    )
    finally:
        if own_work:
            shutil.rmtree(work_dir, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
