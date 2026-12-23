# Role: adapter
"""Testes TDD da Spec 0036-c1: hooks.json sem git.exe+sh.exe e lazy imports no cliente IPC."""

from __future__ import annotations

import ast
from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from suite.adapters import hook_ipc_adapter, hook_ipc_fingerprint_adapter
from suite.adapters.plugin_data_paths import updater_log_path
from suite.controllers import hook_dispatcher
from suite.services import hook_ipc_service

ROOT_DIR = Path(__file__).resolve().parent.parent

_EXPECTED_HOOK_EVENTS: tuple[tuple[str, str, bool], ...] = (
    ("SessionStart", "session-start", False),
    ("PreInvocation", "pre-invocation", False),
    ("PreToolUse", "pre-tool", True),
    ("PostToolUse", "post-tool", True),
    ("Stop", "stop", False),
)


def _extract_hook_command(suite_hooks: dict[str, Any], event_key: str, nested: bool) -> str:
    entry = suite_hooks[event_key][0]
    if nested:
        return str(entry["hooks"][0]["command"])
    return str(entry["command"])


def _has_physical_nul_file(directory: Path) -> bool:
    return any(name.lower() == "nul" for name in os.listdir(directory))


def test_hooks_json_direct_launcher_eliminates_git_chain_and_runs_in_cmd_and_sh(tmp_path: Path) -> None:
    hooks_cfg = json.loads((ROOT_DIR / "hooks.json").read_text(encoding="utf-8"))
    suite_hooks = hooks_cfg["agent-engineering-suite"]
    assert suite_hooks["enabled"] is True

    commands: dict[str, str] = {}
    for event_key, cli_event, nested in _EXPECTED_HOOK_EVENTS:
        cmd = _extract_hook_command(suite_hooks, event_key, nested)
        commands[cli_event] = cmd
        assert "git -c alias.suitehook" not in cmd
        assert "suitehook" not in cmd
        assert "git " not in cmd
        assert "nul" not in cmd.lower()
        assert f"bin\\run-hook.cmd {cli_event}" in cmd
        assert f"./bin/run-hook {cli_event}" in cmd

    base_env = {
        **os.environ,
        "SUITE_DISABLE_BG_SPAWN": "1",
    }
    session_payload = '{"conversationId":"c0036-launcher","workspacePaths":[]}'
    pre_tool_payload = '{"conversationId":"c0036-launcher","toolCall":{"name":"read_file","args":{}}}'

    def _run_case(name: str, args: Any, *, shell: bool, stdin_text: str) -> tuple[str, subprocess.CompletedProcess[str]]:
        pdata = tmp_path / f"pdata_{name}"
        env = {**base_env, "SUITE_DATA_DIR": str(pdata), "PLUGIN_DATA": str(pdata)}
        proc = subprocess.run(
            args,
            shell=shell,
            input=stdin_text,
            text=True,
            capture_output=True,
            cwd=str(ROOT_DIR),
            env=env,
            check=True,
        )
        return name, proc

    jobs: list[tuple[str, Any, bool, str]] = []
    if os.name == "nt":
        # Execução via lista ["cmd.exe", "/c", cmd] (contrato test_manual_and_catalog_sync) e shell=True
        jobs.append(("cmd_list", ["cmd.exe", "/c", commands["session-start"]], False, session_payload))
        jobs.append(("cmd_shell", commands["pre-tool"], True, pre_tool_payload))
    sh_bin = shutil.which("sh")
    if sh_bin is not None:
        jobs.append(("sh", [sh_bin, "-c", commands["session-start"]], False, session_payload))

    results: dict[str, subprocess.CompletedProcess[str]] = {}
    with ThreadPoolExecutor(max_workers=max(1, len(jobs))) as pool:
        futs = [pool.submit(_run_case, n, a, shell=sh, stdin_text=inp) for n, a, sh, inp in jobs]
        for fut in futs:
            name, proc = fut.result()
            results[name] = proc

    if "cmd_list" in results:
        assert json.loads(results["cmd_list"].stdout.strip()) == {}
        assert results["cmd_list"].stderr.strip() == ""
    if "cmd_shell" in results:
        assert json.loads(results["cmd_shell"].stdout.strip()) == {"decision": "allow"}
        assert results["cmd_shell"].stderr.strip() == ""
        assert not _has_physical_nul_file(ROOT_DIR)
    if "sh" in results:
        assert json.loads(results["sh"].stdout.strip()) == {}
        assert results["sh"].stderr.strip() == ""
        assert not _has_physical_nul_file(ROOT_DIR)


def test_ipc_client_subprocess_avoids_server_only_modules_and_warning_imports(tmp_path: Path) -> None:
    pdata = tmp_path / "ipc_lazy_pdata"
    pdata.mkdir()
    src_root = str((ROOT_DIR / "src").resolve())
    forbidden_modules = ["socketserver", "threading", "atexit", "hmac", "secrets", "logging"]
    probe_script = f"""
import io, json, sys
sys.path.insert(0, {src_root!r})

from suite.controllers import hook_dispatcher
from suite.services import hook_ipc_service

assert not hasattr(hook_dispatcher, "INJECT_STEP_EVENTS")
assert not hasattr(hook_dispatcher, "build_hook_warning_response")
assert "suite.adapters.hook_ipc_adapter" not in sys.modules

# Caminho cliente sem descritor IPC ativo: retorna None sem carregar módulos exclusivos de servidor
assert hook_ipc_service.try_remote_hook_dispatch("pre-tool", {{"conversationId": "lazy-1"}}) is None

from suite.adapters import hook_ipc_adapter
assert hook_ipc_adapter.try_dispatch_via_ipc("pre-tool", {{"conversationId": "lazy-2"}}) is None
hook_ipc_adapter.stop_hook_ipc_server(None)
hook_ipc_adapter.stop_hook_ipc_server(object())

# Caminho feliz de hook_dispatcher.main com retorno IPC remoto
hook_dispatcher.try_remote_hook_dispatch = lambda _ev, _pl: {{"decision": "allow"}}
orig_stdin, orig_stdout = sys.stdin, sys.stdout
buf = io.StringIO()
sys.stdin = io.StringIO(json.dumps({{"conversationId": "lazy-main"}}))
sys.stdout = buf
try:
    rc = hook_dispatcher.main(["pre-tool"])
finally:
    sys.stdin, sys.stdout = orig_stdin, orig_stdout
assert rc == 0
assert json.loads(buf.getvalue()) == {{"decision": "allow"}}

# __getattr__ deve falhar fechado para nomes desconhecidos sem inicializar servidor
try:
    getattr(hook_ipc_adapter, "nonexistent_symbol_0036")
except AttributeError:
    attr_err = True
else:
    attr_err = False
assert attr_err is True

loaded_forbidden = [m for m in {forbidden_modules!r} if m in sys.modules]
print(json.dumps({{"loaded_forbidden": loaded_forbidden}}))
"""
    env = {
        **os.environ,
        "SUITE_DATA_DIR": str(pdata),
        "PLUGIN_DATA": str(pdata),
        "SUITE_DISABLE_BG_SPAWN": "1",
    }
    env.pop("PYTHONPATH", None)  # isola probe de sitecustomize.py externo (ex.: runner de diff-coverage)
    proc = subprocess.run(
        [sys.executable, "-B", "-c", probe_script],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    report = json.loads(proc.stdout.strip())
    assert report["loaded_forbidden"] == []


def test_ipc_server_lifecycle_pep562_classes_and_stale_server_shutdown(
    isolated_plugin_data: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(AttributeError):
        getattr(hook_ipc_adapter, "not_a_real_server_class")

    server_cls = hook_ipc_adapter._HookIpcTcpServer
    handler_cls = hook_ipc_adapter._HookIpcRequestHandler
    assert server_cls is not handler_cls
    assert hasattr(server_cls, "serve_forever") and hasattr(handler_cls, "_dispatch_request")

    received: list[tuple[str, dict[str, Any]]] = []

    def _handler(ev: str, payload: dict[str, Any]) -> dict[str, Any]:
        received.append((ev, payload))
        return {"decision": "allow", "echo_event": ev}

    srv = hook_ipc_service.start_mcp_hook_ipc_server(_handler)
    orig_stop = hook_ipc_adapter.stop_hook_ipc_server
    desc_path = hook_ipc_adapter.hook_ipc_descriptor_path()
    log_path = updater_log_path(isolated_plugin_data)
    before_log = log_path.read_text(encoding="utf-8") if log_path.is_file() else ""
    try:
        assert isinstance(srv, server_cls)
        assert desc_path.is_file()

        # Roundtrip feliz cliente -> servidor
        reply = hook_ipc_service.try_remote_hook_dispatch("pre-tool", {"conversationId": "c36-ok"})
        assert reply == {"decision": "allow", "echo_event": "pre-tool"}
        assert len(received) == 1

        # Fronteira exata _MAX_LINE_BYTES (aceito) vs _MAX_LINE_BYTES + 1 (rejeitado)
        desc = json.loads(desc_path.read_text(encoding="utf-8"))
        orig_max_line = hook_ipc_adapter._MAX_LINE_BYTES
        try:
            limit = 256
            monkeypatch.setattr(hook_ipc_adapter, "_MAX_LINE_BYTES", limit)
            base_len = len((json.dumps({"token": desc["token"], "event": "pre-tool", "payload": {"p": ""}}) + "\n").encode("utf-8"))
            exact_req = (json.dumps({"token": desc["token"], "event": "pre-tool", "payload": {"p": "a" * (limit - base_len)}}) + "\n").encode("utf-8")
            over_req = (json.dumps({"token": desc["token"], "event": "pre-tool", "payload": {"p": "a" * (limit - base_len + 1)}}) + "\n").encode("utf-8")
            assert len(exact_req) == limit and len(over_req) == limit + 1
            with socket.create_connection(("127.0.0.1", int(desc["port"])), timeout=1.0) as sock:
                sock.settimeout(2.0)
                sock.sendall(exact_req)
                exact_resp = json.loads(sock.makefile("rb").readline().decode("utf-8"))
            assert exact_resp == {"ipc_ok": True, "result": {"decision": "allow", "echo_event": "pre-tool"}}
            with socket.create_connection(("127.0.0.1", int(desc["port"])), timeout=1.0) as sock:
                sock.settimeout(2.0)
                sock.sendall(over_req)
                over_resp = json.loads(sock.makefile("rb").readline().decode("utf-8"))
            assert over_resp == {"ipc_ok": False, "error": "invalid_request"}
            assert len(received) == 2
        finally:
            monkeypatch.setattr(hook_ipc_adapter, "_MAX_LINE_BYTES", orig_max_line)

        # Stale server: cliente cai em None com diagnóstico e servidor se auto-encerra
        stopped_ev = threading.Event()
        fp_boot = dict(srv.boot_fingerprint)
        monkeypatch.setattr(hook_ipc_adapter, "stop_hook_ipc_server", lambda s: (orig_stop(s), stopped_ev.set())[0])
        monkeypatch.setattr(
            hook_ipc_fingerprint_adapter,
            "compute_suite_code_fingerprint",
            lambda *_a, **_kw: {**fp_boot, "code_fingerprint": "f" * 64},
        )
        assert hook_ipc_service.try_remote_hook_dispatch("pre-tool", {"conversationId": "c36-stale"}) is None

        raw_req = (json.dumps({"token": desc["token"], "event": "pre-tool", "payload": {}}) + "\n").encode("utf-8")
        with socket.create_connection(("127.0.0.1", int(desc["port"])), timeout=1.0) as sock:
            sock.settimeout(2.0)
            sock.sendall(raw_req)
            resp_line = sock.makefile("rb").readline()
        assert json.loads(resp_line.decode("utf-8")) == {"ipc_ok": False, "error": "stale_server"}
        assert stopped_ev.wait(timeout=2.0) is True
        assert not desc_path.exists()
        assert len(received) == 2

        delta_log = log_path.read_text(encoding="utf-8")[len(before_log) :].lower()
        assert "hook_ipc_client" in delta_log and "hook_ipc_server" in delta_log
    finally:
        orig_stop(srv)
        # Segunda parada é idempotente
        hook_ipc_service.stop_mcp_hook_ipc_server(srv)


def test_hook_dispatcher_layer_purity_and_lazy_warning_path(
    isolated_plugin_data: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    disp_path = ROOT_DIR / "src" / "suite" / "controllers" / "hook_dispatcher.py"
    tree = ast.parse(disp_path.read_text(encoding="utf-8"))

    top_level_imported_names: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.ImportFrom):
            top_level_imported_names.update(alias.name for alias in node.names)
    assert "INJECT_STEP_EVENTS" not in top_level_imported_names
    assert "build_hook_warning_response" not in top_level_imported_names

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("suite.adapters")
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("suite.adapters")

    # Erro de stdin em session-start deve carregar política de warning sob demanda e emitir injectSteps
    monkeypatch.setattr(hook_dispatcher, "try_remote_hook_dispatch", lambda _ev, _pl: None)
    monkeypatch.setattr(hook_dispatcher.sys, "stdin", io.StringIO("{invalid-json"))
    rc_bad = hook_dispatcher.main(["session-start"])
    out_bad = capsys.readouterr()
    assert rc_bad == 0
    parsed_bad = json.loads(out_bad.out)
    assert "injectSteps" in parsed_bad and "[SUITE-HOOK-WARNING]" in out_bad.out
    assert "[hook_dispatcher]" in out_bad.err

    # Erro interno em pre-tool deve retornar allow fail-open e registrar aviso
    monkeypatch.setattr(
        hook_dispatcher,
        "dispatch_hook_event",
        lambda _ev, _pl: (_ for _ in ()).throw(RuntimeError("simulated_0036_err")),
    )
    monkeypatch.setattr(hook_dispatcher.sys, "stdin", io.StringIO(json.dumps({"conversationId": "c36-err"})))
    rc_err = hook_dispatcher.main(["pre-tool"])
    out_err = capsys.readouterr()
    assert rc_err == 0
    assert json.loads(out_err.out) == {"decision": "allow"}
    assert "simulated_0036_err" in out_err.err
