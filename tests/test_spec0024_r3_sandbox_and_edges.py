# Role: adapter
"""Regressões R3 da Spec 0024: sandbox smoke-probe, RCE JS, dirty_code sem --cmd, Go multi-pkg, Stop Gate e Scripts."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from suite.adapters import verify_command_adapter
from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.silent_subprocess_adapter import resolve_real_python_executable
from suite.adapters.smoke_probe_adapter import _build_isolated_env, execute_isolated_smoke_probe
from suite.adapters.verification_store_adapter import VerificationStoreAdapter
from suite.policies.agent_gate_policy import is_safe_readonly_command
from suite.policies.smoke_execution_policy import validate_smoke_cmd_tokens
from suite.policies.verify_command_policy import validate_static_cmd_tokens, validate_verify_cmd_tokens
from suite.services.lifecycle_service import dispatch_hook_event
from suite.services.review_certification_service import get_tree_gate_status
from suite.services.verification_service import evaluate_stop_gate


def test_r3_smoke_runner_allowlist_write_escapes_and_isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    blocked_cmds = (
        ["pytest", "--junitxml=hooks.json"],
        ["pytest", "--log-file=README.md"],
        ["pytest", "--basetemp=."],
        ["pytest", "--override-ini=x=1"],
        ["pytest", "-o", "x=1"],
        ["python", "-m", "pytest", "--junitxml=hooks.json"],
        ["cargo", "fmt", "--manifest-path", "Cargo.toml"],
        ["cargo", "fix", "--manifest-path", "Cargo.toml"],
        ["cargo", "update", "--manifest-path", "Cargo.toml"],
        ["cargo", "check", "--manifest-path", "Cargo.toml"],
        ["python", "src/suite/controllers/suite_cli.py.", "presence", "clear-stale", "--ttl", "0"],
        ["python", "-mpip", "cache", "purge"],
        ["python", "-m", "py_compile", "src/a.py"],
        ["python", "-m", "json.tool", "plugin.json", "src/a.py"],
        ["suite-cli"],
        ["go", "run", "."],
        ["go", "test", "./..."],
        ["go", "build", "-o=smoke_out", "./..."],
        ["nvgt", "-c", "main.txt"],
        ["nvgt", "-c", ".nvgt"],
    )
    for cmd in blocked_cmds:
        ok, reason = validate_smoke_cmd_tokens(cmd)
        assert ok is False and len(reason) > 0, cmd
        joined = " ".join(cmd)
        assert is_safe_readonly_command(f'bin/suite-cli smoke-probe --cmd "{joined}"') is False, joined

    ok_empty_mod, reason_empty_mod = validate_smoke_cmd_tokens(["python", "-m"])
    assert ok_empty_mod is False and "(vazio)" in reason_empty_mod

    for allowed in (
        ["pytest", "-q"], ["python", "-m", "pytest", "-q"], ["cargo", "--help"],
        ["go", "version"], ["go", "help"], ["nvgt", "--help"],
        ["suite-cli", "presence", "status"], ["python", "-m", "suite.controllers.suite_cli", "status"],
    ):
        assert validate_smoke_cmd_tokens(allowed) == (True, ""), allowed

    rejected_probe_lines = (
        'bin/suite-cli smoke-probe --workspace= "--cmd=python -c 1"',
        'bin/suite-cli smoke-probe --workspace "" "--cmd=python -c 1"',
        'bin/suite-cli smoke-probe --workspace /outro/dir --cmd "python app.py --help"',
        'bin/suite-cli smoke-probe --workspace .. --cmd "python app.py --help"',
    )
    for raw_line in rejected_probe_lines:
        assert is_safe_readonly_command(raw_line) is False, raw_line
    assert is_safe_readonly_command('bin/suite-cli smoke-probe --workspace . --cmd "python app.py --help"') is True

    ws, iso_dir = tmp_path / "ws_env", tmp_path / "iso_env"
    (ws / "src").mkdir(parents=True)
    iso_dir.mkdir()
    monkeypatch.setenv("PATH", r"C:\Users\u\AppData\Local\Microsoft\WindowsApps" + os.pathsep + os.environ.get("PATH", ""))
    env = _build_isolated_env(ws, iso_dir)
    assert env["PYTEST_ADDOPTS"] == "-p no:cacheprovider"
    assert Path(env["HYPOTHESIS_STORAGE_DIRECTORY"]).resolve().is_relative_to(iso_dir.resolve())
    path_parts = env["PATH"].split(os.pathsep)
    py_dir = str(Path(resolve_real_python_executable()).parent)
    assert os.path.normcase(os.path.normpath(path_parts[0])) == os.path.normcase(os.path.normpath(py_dir))
    assert next(i for i, p in enumerate(path_parts) if "windowsapps" in p.lower()) > 0


def test_r3_node_bun_rce_preload_blocked_and_pytest_ra_preserved() -> None:
    rce_cmds = (
        ["node", "--import", "data:text/javascript,1", "app.js"],
        ["node", "--loader", "data:text/javascript,1", "app.js"],
        ["node", "-r", "foo", "app.js"],
        ["bun", "--preload", "foo", "app.js"],
        ["node", "--experimental-loader=data:text/javascript,1", "app.js"],
        ["node", "--require=foo", "app.js"],
    )
    for cmd in rce_cmds:
        for validator in (validate_verify_cmd_tokens, validate_static_cmd_tokens, validate_smoke_cmd_tokens):
            ok, reason = validator(cmd)
            assert ok is False and len(reason) > 0, (validator.__name__, cmd)
        joined = " ".join(cmd)
        assert is_safe_readonly_command(joined) is False, joined
        assert is_safe_readonly_command(f'bin/suite-cli smoke-probe --cmd "{joined}"') is False, joined

    for validator in (validate_verify_cmd_tokens, validate_static_cmd_tokens, validate_smoke_cmd_tokens):
        assert validator(["pytest", "-ra"]) == (True, ""), validator.__name__
    assert is_safe_readonly_command("pytest -ra") is True
    assert is_safe_readonly_command('bin/suite-cli smoke-probe --cmd "pytest -ra"') is True


def test_r3_smoke_probe_without_cmd_tracks_dirty_code(tmp_path: Path) -> None:
    ws = tmp_path / "ws_nocmd"
    ws.mkdir()
    app_py = ws / "app.py"
    app_py.write_text("# Role: controller\nX = 1\n", encoding="utf-8")
    payload = {
        "conversationId": "conv-smoke-nocmd",
        "workspacePaths": [str(ws)],
        "toolCall": {"name": "run_command", "args": {"CommandLine": "bin/suite-cli smoke-probe --workspace ."}},
    }
    assert dispatch_hook_event("pre-tool", payload)["decision"] == "allow"
    dispatch_hook_event("post-tool", payload)
    assert get_tree_gate_status(str(ws), conv_id="conv-smoke-nocmd")["dirty_code"] is False

    assert dispatch_hook_event("pre-tool", payload)["decision"] == "allow"
    app_py.write_text("# Role: controller\nX = 2\n", encoding="utf-8")
    dispatch_hook_event("post-tool", payload)
    assert get_tree_gate_status(str(ws), conv_id="conv-smoke-nocmd")["dirty_code"] is True


def test_r3_go_multipkg_suite_cli_workspace_stop_gate_and_scripts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws_go = tmp_path / "ws_go_multi"
    (ws_go / "cmd" / "app").mkdir(parents=True)
    (ws_go / "cmd" / "cli").mkdir(parents=True)
    (ws_go / "go.mod").write_text("module example.com/multi\n", encoding="utf-8")
    (ws_go / "cmd" / "app" / "main.go").write_text("package main\nfunc main() {}\n", encoding="utf-8")
    (ws_go / "cmd" / "cli" / "main.go").write_text("package main\nfunc main() {}\n", encoding="utf-8")
    calls: list[dict[str, Any]] = []

    def _rec_runner(argv: list[str], cwd: Any = None, env: dict[str, str] | None = None, **_kw: Any) -> subprocess.CompletedProcess[str]:
        out_val = argv[argv.index("-o") + 1] if "-o" in argv and argv.index("-o") + 1 < len(argv) else ""
        calls.append({"argv": list(argv), "cwd": Path(cwd), "env": dict(env or {}), "out_dir": out_val, "out_is_dir": bool(out_val) and Path(out_val).is_dir()})
        return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")

    for override, target in (("", "./..."), ("go build -C . -o smoke_out ./cmd/app", "./cmd/app"), ("go build -C . ./cmd/app", "./cmd/app")):
        res = execute_isolated_smoke_probe(ws_go, cmd_override=override, runner=_rec_runner, stack_id="go")
        rec = calls[-1]
        assert res["ok"] is True and res["executed"] is True and not rec["cwd"].exists()
        assert rec["out_is_dir"] is True and Path(rec["out_dir"]).resolve().is_relative_to(rec["cwd"].resolve())
        assert rec["argv"][1:] == ["build", "-C", str(ws_go.resolve()), "-o", rec["out_dir"], target]
        assert rec["env"]["GOCACHE"] == str(rec["cwd"].resolve() / "gocache")

    ws_cli = tmp_path / "ws_cli_ro"
    ws_cli.mkdir()
    keep = ws_cli / "keep.txt"
    keep.write_text("intact", encoding="utf-8")
    res_cli = execute_isolated_smoke_probe(ws_cli, cmd_override="suite-cli doctor --workspace .", runner=_rec_runner)
    argv_cli = calls[-1]["argv"]
    assert res_cli["ok"] is True and res_cli["executed"] is True
    assert argv_cli[argv_cli.index("--workspace") + 1] == str(ws_cli.resolve())
    res_cli_eq = execute_isolated_smoke_probe(ws_cli, cmd_override="suite-cli doctor --workspace=.", runner=_rec_runner)
    assert res_cli_eq["ok"] is True and f"--workspace={ws_cli.resolve()}" in calls[-1]["argv"]
    assert execute_isolated_smoke_probe(ws_cli, cmd_override="suite-cli doctor --workspace ..", runner=_rec_runner)["ok"] is False
    assert keep.read_text(encoding="utf-8") == "intact"

    ws_stop = tmp_path / "ws_stop"
    (ws_stop / "src").mkdir(parents=True)
    mod_py = ws_stop / "src" / "v.py"
    mod_py.write_text("# Role: value\nVAL = 1\n", encoding="utf-8")
    store = PresenceStoreAdapter()
    vstore = VerificationStoreAdapter(store)
    _, digest = vstore.compute_candidate_entries_and_digest([str(mod_py)], workspace=ws_stop)
    for cid, s_ok, m_ok, exp in (("r3-bad-st", False, True, "continue"), ("r3-bad-sm", True, False, "continue"), ("r3-ok", True, True, "allow")):
        vstore.mark_tree_dirty(cid, str(mod_py), is_new_file=False, repo_root=str(ws_stop))
        vstore.mark_tree_verified(cid, "tools/dev.py check", digest, mutants_survived=0, static_passed=s_ok, smoke_passed=m_ok)
        st = vstore.get_tree_state(cid)
        assert st["dirty_code"] is False and st["last_verified_digest"] == digest
        assert evaluate_stop_gate({"conversationId": cid, "workspacePaths": [str(ws_stop)], "terminationReason": "NO_TOOL_CALL"}, store=store)["decision"] == exp

    fake_py_dir = tmp_path / "fake_py"
    scripts_dir = fake_py_dir / "Scripts"
    scripts_dir.mkdir(parents=True)
    fake_py = fake_py_dir / "python.exe"
    fake_py.write_text("", encoding="utf-8")
    fake_tool = scripts_dir / ("ruff.exe" if os.name == "nt" else "ruff")
    fake_tool.write_text("", encoding="utf-8")
    monkeypatch.setattr(verify_command_adapter, "resolve_real_python_executable", lambda: str(fake_py))
    assert verify_command_adapter.find_python_sibling_tool("ruff") == str(fake_tool)
    assert verify_command_adapter.find_python_sibling_tool("missing_tool") is None
    assert verify_command_adapter.find_python_sibling_tool("") is None
