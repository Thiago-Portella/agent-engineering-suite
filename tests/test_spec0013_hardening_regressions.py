# Role: adapter
"""Regressões de endurecimento da Rodada 2 da Spec 0013 (IPC, mutação paralela/E2E/segurança, zero-SQLite e user_version)."""

from __future__ import annotations

import json, os, socket, sqlite3, subprocess, sys, threading
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from suite.adapters import hook_ipc_adapter, project_db_core_adapter
from suite.adapters.hook_ipc_fingerprint_adapter import compute_suite_code_fingerprint
from suite.adapters.mutation_runner_adapter import parse_safe_test_argv
from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter
from suite.adapters.verification_state_adapter import execute_mutation_trial
from suite.controllers import hook_dispatcher
from suite.services.lifecycle_service import dispatch_hook_event
from suite.services.review_certification_service import run_incremental_mutation_check


def _completed(rc: int = 0, out: str = "1 passed\n") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=["pytest"], returncode=rc, stdout=out, stderr="")


def _seed_ws(tmp_path: Path, name: str, *, with_subtest: bool = False) -> tuple[Path, Path, Path]:
    ws = tmp_path / name
    (ws / "src" / "pkg").mkdir(parents=True, exist_ok=True)
    (ws / "tests").mkdir(parents=True, exist_ok=True)
    mod = ws / "src" / "pkg" / "rules.py"
    mod.write_text("# Role: policy\ndef check(a: int, b: int) -> bool:\n    return a > 0 and b > 0 and a != b\n", encoding="utf-8")
    tfile = ws / "tests" / "test_rules.py"
    tfile.write_text(
        "# Role: adapter\nimport unittest\nfrom pkg.rules import check\n"
        "class RulesTests(unittest.TestCase):\n"
        "    def test_boundaries(self) -> None:\n"
        "        self.assertTrue(check(1, 2)); self.assertFalse(check(0, 2))\n"
        "        self.assertFalse(check(1, 0)); self.assertFalse(check(2, 2))\n",
        encoding="utf-8",
    )
    if with_subtest:
        sub = ws / "tests" / "unit" / "test_sub.py"
        sub.parent.mkdir(parents=True, exist_ok=True)
        sub.write_text("from pkg.rules import check\ndef test_s() -> None:\n    assert check(2, 3)\n", encoding="utf-8")
    return ws, mod, tfile


def _serve_single_raw_response(payload: bytes) -> tuple[int, threading.Thread, threading.Event]:
    srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv_sock.bind(("127.0.0.1", 0))
    srv_sock.listen(1)
    port, done = int(srv_sock.getsockname()[1]), threading.Event()

    def _worker() -> None:
        try:
            srv_sock.settimeout(2.0)
            conn, _ = srv_sock.accept()
            with conn:
                conn.settimeout(1.0); conn.recv(4096); conn.sendall(payload); done.set()
        finally:
            srv_sock.close()

    th = threading.Thread(target=_worker, daemon=True)
    th.start()
    return port, th, done


# --- 1. IPC loopback endurecido (0013-c6 + Security #1/#2) ---

@pytest.mark.parametrize("raw_reply", [b'{"ipc_ok": false, "error": "unauthorized"}\n', b'{"ipc_ok": true, "result": {"decision": "allow"}}'])
def test_ipc_error_or_truncated_line_returns_none_and_falls_back_locally(
    isolated_plugin_data: Path, monkeypatch: pytest.MonkeyPatch, raw_reply: bytes
) -> None:
    # Descritor precisa do fingerprint atual (Spec 0023-c2) para exercitar o socket TCP real
    fp = compute_suite_code_fingerprint()
    port, th, done = _serve_single_raw_response(raw_reply)
    desc = isolated_plugin_data / "hook_ipc.json"
    desc.write_text(json.dumps({"port": port, "token": "tok-abc", "pid": os.getpid(), **fp}), encoding="utf-8")
    assert hook_ipc_adapter.try_dispatch_via_ipc("pre-tool", {"conversationId": "c-err"}, timeout_sec=0.5) is None
    th.join(timeout=2.0)
    assert done.is_set()

    port2, th2, done2 = _serve_single_raw_response(raw_reply)
    desc.write_text(json.dumps({"port": port2, "token": "tok-abc", "pid": os.getpid(), **fp}), encoding="utf-8")
    local_calls: list[str] = []
    out_chunks: list[str] = []
    monkeypatch.setattr(hook_dispatcher, "_read_stdin_payload", lambda: {"conversationId": "c-fb"})
    monkeypatch.setattr(hook_dispatcher, "dispatch_hook_event", lambda ev, pl: (local_calls.append(ev) or {"decision": "deny", "reason": "local-guard"}))
    monkeypatch.setattr("sys.stdout.write", lambda s: out_chunks.append(s) or len(s))
    monkeypatch.setattr("sys.stdout.flush", lambda: None)

    assert hook_dispatcher.main(["pre-tool"]) == 0
    th2.join(timeout=2.0)
    assert done2.is_set()
    assert local_calls == ["pre-tool"]
    assert json.loads("".join(out_chunks)) == {"decision": "deny", "reason": "local-guard"}


def test_remove_descriptor_if_owned_preserves_other_token_even_with_same_pid(tmp_path: Path) -> None:
    desc, same_pid = tmp_path / "hook_ipc.json", os.getpid()
    desc.write_text(json.dumps({"port": 45123, "token": "token-owner-B", "pid": same_pid}), encoding="utf-8")
    hook_ipc_adapter._remove_descriptor_if_owned(desc, same_pid, "token-owner-A")
    assert desc.is_file()
    assert json.loads(desc.read_text(encoding="utf-8"))["token"] == "token-owner-B"
    hook_ipc_adapter._remove_descriptor_if_owned(desc, same_pid, "token-owner-B")
    assert not desc.exists()


# --- 2. Mutação paralela, fail-fast, E2E MetaPathFinder, parse_safe_test_argv, alvo auto e cache ---

def test_execute_mutation_trial_parallel_barrier_and_early_stop_count(tmp_path: Path) -> None:
    ws, mod, _ = _seed_ws(tmp_path, "par_barrier")
    barrier, lock, call_idx, parallel_reached = threading.Barrier(2, timeout=2.0), threading.Lock(), 0, False

    def runner(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        nonlocal call_idx, parallel_reached
        with lock:
            call_idx += 1; my_id = call_idx
        if my_id == 1:
            return _completed(1, "probe killed\n")
        if my_id in (2, 3):
            barrier.wait()
            with lock:
                parallel_reached = True
            return _completed(0, "survived\n") if my_id == 2 else _completed(1, "killed\n")
        return _completed(1, "killed\n")

    res = execute_mutation_trial(str(mod), "pytest tests/test_rules.py", max_mutants=10, cwd_override=ws, fast=True, use_cache=False, runner=runner)
    assert parallel_reached is True
    assert res["success"] is False
    assert len(res["survived"]) >= 1
    assert 2 <= res["mutants_tested"] < 10


def test_e2e_sitecustomize_metapath_finder_kills_mutant_without_touching_original(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws, mod, _ = _seed_ws(tmp_path, "e2e_mut")
    original = mod.read_text(encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str((ws / "src").resolve()))
    res = execute_mutation_trial(
        str(mod), f'"{sys.executable}" -m unittest discover -s tests',
        max_mutants=2, timeout_sec=15, cwd_override=ws, use_cache=False,
    )
    assert res["success"] is True, res
    assert res["killed"] == 2 and res["mutants_tested"] == 2 and res["survived"] == []
    assert mod.read_text(encoding="utf-8") == original


@pytest.mark.parametrize("bad_cmd", ['python -Bc "import os" pytest', 'python -Ic "1" pytest', "npm exec foo", "uv run bash"])
def test_parse_safe_test_argv_blocks_bypass_attempts(bad_cmd: str) -> None:
    with pytest.raises(ValueError):
        parse_safe_test_argv(bad_cmd, python_resolver=lambda: sys.executable)


@pytest.mark.parametrize("good_cmd", ["pytest -q", "python -m unittest", "python -m pytest"])
def test_parse_safe_test_argv_accepts_legitimate_runners(good_cmd: str) -> None:
    assert len(parse_safe_test_argv(good_cmd, python_resolver=lambda: sys.executable)) >= 2


def test_run_incremental_mutation_check_generic_pytest_appends_referencing_test(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws, mod, _ = _seed_ws(tmp_path, "auto_target")
    (ws / ".git").mkdir()
    (ws / "tests" / "test_other.py").write_text("def test_noop() -> None:\n    assert 1 == 1\n", encoding="utf-8")
    captured: list[list[str]] = []

    def spy_run(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        captured.append(list(argv))
        return _completed(1, "killed\n")

    monkeypatch.setattr("suite.adapters.verification_state_adapter.run_silent", spy_run)
    res = run_incremental_mutation_check(str(mod), "pytest", max_mutants=1)
    assert res["success"] is True and captured
    assert "tests/test_rules.py" in captured[0]
    assert "tests/test_other.py" not in captured[0]


def test_mutation_cache_invalidated_by_conftest_and_subdir_test_changes(tmp_path: Path) -> None:
    ws, mod, _ = _seed_ws(tmp_path, "cache_inv", with_subtest=True)
    conftest, sub_test, calls = ws / "tests" / "conftest.py", ws / "tests" / "unit" / "test_sub.py", 0
    conftest.write_text("# conftest v1\n", encoding="utf-8")

    def killer(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        nonlocal calls
        calls += 1
        return _completed(1, "killed\n")

    r1 = execute_mutation_trial(str(mod), "pytest", max_mutants=1, cwd_override=ws, runner=killer)
    assert r1["success"] is True and r1.get("cache_hit") is False and calls == 1
    r2 = execute_mutation_trial(str(mod), "pytest", max_mutants=1, cwd_override=ws, runner=killer)
    assert r2.get("cache_hit") is True and calls == 1
    conftest.write_text("# conftest v2\n", encoding="utf-8")
    r3 = execute_mutation_trial(str(mod), "pytest", max_mutants=1, cwd_override=ws, runner=killer)
    assert r3.get("cache_hit") is False and calls == 2
    sub_test.write_text(sub_test.read_text(encoding="utf-8") + "# bump\n", encoding="utf-8")
    r4 = execute_mutation_trial(str(mod), "pytest", max_mutants=1, cwd_override=ws, runner=killer)
    assert r4.get("cache_hit") is False and calls == 3


# --- 3. PostToolUse zero-SQLite (0013-c4) + PRAGMA user_version em .agents/project.db (0013-c5) ---

@pytest.mark.parametrize("tool_call", [
    {"name": "read_file", "args": {"Path": "README.md"}},
    {"name": "project_query", "args": {"sql": "SELECT 1"}},
    {"name": "run_command", "args": {"CommandLine": "git status"}},
])
def test_post_tool_readonly_events_open_zero_sqlite_connections(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool_call: dict[str, Any]) -> None:
    sqlite_opens = 0

    def fail_connect(*args: Any, **kwargs: Any) -> Any:
        nonlocal sqlite_opens
        sqlite_opens += 1
        raise AssertionError("SQLite não deve ser aberto em PostToolUse read-only")

    monkeypatch.setattr(sqlite3, "connect", fail_connect)
    monkeypatch.setattr(PresenceStoreAdapter, "connect", fail_connect)
    out = dispatch_hook_event("post-tool", {"conversationId": "c-ro-0", "workspacePaths": [str(tmp_path)], "toolCall": tool_call})
    assert out == {}
    assert sqlite_opens == 0


def test_project_db_cold_open_checks_user_version_and_skips_schema_ddl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = tmp_path / "proj_uv"
    ws.mkdir()
    db_path = ProjectDbCoreAdapter.ensure_db(ws)
    with closing(sqlite3.connect(str(db_path))) as raw:
        assert int(raw.execute("PRAGMA user_version;").fetchone()[0]) >= 11
        assert raw.execute("PRAGMA integrity_check;").fetchone()[0] == "ok"
        assert raw.execute("PRAGMA foreign_key_check;").fetchall() == []

    project_db_core_adapter._INITIALIZED_PROJECT_DBS.clear()
    script_calls: list[str] = []
    real_connect = sqlite3.connect

    class _SpyConn:
        def __init__(self, inner: sqlite3.Connection) -> None:
            self._inner = inner

        def executescript(self, sql: str) -> sqlite3.Cursor:
            script_calls.append(sql)
            return self._inner.executescript(sql)

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

    monkeypatch.setattr(project_db_core_adapter.sqlite3, "connect", lambda *a, **kw: _SpyConn(real_connect(*a, **kw)))
    with closing(project_db_core_adapter._open_initialized_rw(db_path)) as conn:
        assert int(conn.execute("PRAGMA user_version;").fetchone()[0]) >= 11
    assert script_calls == []
