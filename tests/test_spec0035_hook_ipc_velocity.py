# Role: adapter
"""Testes TDD da Spec 0035-c1: bin/run-hook sem subshells, os.scandir em fingerprint e TTL IPC."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import threading
from pathlib import Path
from typing import Any

import pytest

from suite.adapters import hook_ipc_adapter, hook_ipc_fingerprint_adapter
from suite.policies.project_schema_ddl import PROJECT_DB_USER_VERSION

ROOT_DIR = Path(__file__).resolve().parent.parent


def _send_raw_ipc(port: int, token: str, event: str = "pre-tool") -> dict[str, Any]:
    req = (json.dumps({"token": token, "event": event, "payload": {}}) + "\n").encode("utf-8")
    with socket.create_connection(("127.0.0.1", port), timeout=1.0) as sock:
        sock.settimeout(2.0)
        sock.sendall(req)
        raw = sock.makefile("rb").readline()
    return json.loads(raw.decode("utf-8"))


def test_run_hook_posix_launcher_eliminates_dirname_pwd_tr_forks_and_executes(tmp_path: Path) -> None:
    launcher = ROOT_DIR / "bin" / "run-hook"
    raw_bytes = launcher.read_bytes()
    assert b"\r\n" not in raw_bytes, "bin/run-hook deve manter LF puro para compatibilidade POSIX"
    script = raw_bytes.decode("utf-8")
    assert script.startswith("#!/bin/sh\n")
    assert re.search(r"\bdirname\b", script) is None
    assert re.search(r"\btr\b", script) is None
    assert re.search(r"\bpwd\b", script) is None
    assert "${0%/*}" in script
    assert "PLUGIN_ROOT=$PWD" in script
    assert "${REQ_SHA%%[![:alnum:]]*}" in script
    assert "${READY_SHA%%[![:alnum:]]*}" in script

    sh_bin = shutil.which("sh")
    if sh_bin is None:
        return
    # Valida fast-path .venv com CRLF em .ready_sha256 e mismatch em sh real
    pdata = tmp_path / "sh_pdata"
    fake_vpy = pdata / ".venv" / "bin" / "python"
    fake_vpy.parent.mkdir(parents=True, exist_ok=True)
    fake_vpy.write_text('#!/bin/sh\nprintf \'{"venv_fast":true,"root":"%s","arg":"%s"}\\n\' "$PLUGIN_ROOT" "$3"\n', encoding="utf-8", newline="\n")
    fake_vpy.chmod(0o755)
    req_sha = (ROOT_DIR / "requirements.sha256").read_text(encoding="utf-8").strip()
    (pdata / ".venv" / ".ready_sha256").write_bytes(f"  {req_sha}  \r\n".encode("utf-8"))

    env = {**os.environ, "SUITE_DATA_DIR": str(pdata), "PLUGIN_DATA": str(pdata), "SUITE_DISABLE_BG_SPAWN": "1"}
    proc_match = subprocess.run(
        [sh_bin, "./bin/run-hook", "session-start"],
        cwd=str(ROOT_DIR),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    out_match = json.loads(proc_match.stdout.strip())
    assert out_match["venv_fast"] is True
    assert out_match["arg"] == "session-start"
    assert Path(out_match["root"]).name == ROOT_DIR.name

    # Quando .ready_sha256 diverge, pula a .venv falsa e executa hook_dispatcher real
    (pdata / ".venv" / ".ready_sha256").write_bytes(b"deadbeef0000\r\n")
    proc_sys = subprocess.run(
        [sh_bin, str(launcher.as_posix()), "session-start"],
        input='{"conversationId":"sh-test-0035","workspacePaths":[]}',
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(proc_sys.stdout.strip()) == {}


def test_compute_suite_code_fingerprint_scandir_parity_and_change_sensitivity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src_dir = tmp_path / "src"
    suite_dir = src_dir / "suite"
    for rel, content in (
        ("a-b.py", "X = 1\n"),
        ("a/c.py", "Y = 2\n"),
        ("sub/deep/mod.py", "Z = 3\n"),
        ("notes.txt", "ignored\n"),
        ("__pycache__/cached.py", "IGNORED_CACHE = 1\n"),
        (".hidden/secret.py", "IGNORED_HIDDEN = 1\n"),
    ):
        target = suite_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    # Referência canônica do contrato SHA-256 (ordem POSIX sobre relpath)
    expected_entries: list[tuple[str, int, int]] = []
    for rel in ("a-b.py", "a/c.py", "sub/deep/mod.py"):
        st = (suite_dir / rel).stat()
        expected_entries.append((rel, st.st_size, st.st_mtime_ns))
    expected_entries.sort(key=lambda item: item[0])
    expected_hash = hashlib.sha256()
    for rel, size, mtime_ns in expected_entries:
        expected_hash.update(f"{rel}\0{size}\0{mtime_ns}\n".encode("utf-8"))

    fp1 = hook_ipc_fingerprint_adapter.compute_suite_code_fingerprint(src_dir)
    assert fp1 == {
        "src_root": str(src_dir.resolve()),
        "schema_user_version": PROJECT_DB_USER_VERSION,
        "code_fingerprint": expected_hash.hexdigest(),
    }

    # Alterar __pycache__, diretório oculto ou arquivo não-.py não altera o fingerprint
    (suite_dir / "__pycache__" / "cached.py").write_text("CHANGED_CACHE = 999\n", encoding="utf-8")
    (suite_dir / ".hidden" / "secret.py").write_text("CHANGED_HIDDEN = 999\n", encoding="utf-8")
    (suite_dir / "notes.txt").write_text("changed notes\n", encoding="utf-8")
    assert hook_ipc_fingerprint_adapter.compute_suite_code_fingerprint(src_dir) == fp1

    # Mudança de mtime_ns em módulo .py altera o fingerprint
    deep_mod = suite_dir / "sub" / "deep" / "mod.py"
    st_before = deep_mod.stat()
    os.utime(deep_mod, ns=(st_before.st_atime_ns, st_before.st_mtime_ns + 5_000_000_000))
    fp_mtime = hook_ipc_fingerprint_adapter.compute_suite_code_fingerprint(src_dir)
    assert fp_mtime["code_fingerprint"] != fp1["code_fingerprint"]

    # Mudança de tamanho (preservando mtime_ns idêntico) altera o fingerprint
    ac_mod = suite_dir / "a" / "c.py"
    ac_st = ac_mod.stat()
    ac_mod.write_text("Y = 2\nEXTRA = 123456\n", encoding="utf-8")
    os.utime(ac_mod, ns=(ac_st.st_atime_ns, ac_st.st_mtime_ns))
    fp_size = hook_ipc_fingerprint_adapter.compute_suite_code_fingerprint(src_dir)
    assert fp_size["code_fingerprint"] != fp_mtime["code_fingerprint"]

    # Diretório src sem subpasta suite retorna hash vazio determinístico
    empty_src = tmp_path / "no_suite_src"
    empty_src.mkdir()
    fp_empty = hook_ipc_fingerprint_adapter.compute_suite_code_fingerprint(empty_src)
    assert fp_empty["code_fingerprint"] == hashlib.sha256(b"").hexdigest()

    # Paridade bit-a-bit contra referência os.walk na árvore real do repositório
    real_suite = ROOT_DIR / "src" / "suite"
    walk_entries: list[tuple[str, int, int]] = []
    for cur_dir, dirnames, filenames in os.walk(str(real_suite)):
        dirnames[:] = sorted(d for d in dirnames if d != "__pycache__" and not d.startswith("."))
        for fname in filenames:
            if not fname.endswith(".py"):
                continue
            full = os.path.join(cur_dir, fname)
            st = os.stat(full)
            walk_entries.append((os.path.relpath(full, str(real_suite)).replace("\\", "/"), st.st_size, st.st_mtime_ns))
    walk_entries.sort(key=lambda item: item[0])
    walk_hash = hashlib.sha256()
    for rel, size, mtime_ns in walk_entries:
        walk_hash.update(f"{rel}\0{size}\0{mtime_ns}\n".encode("utf-8"))
    assert hook_ipc_fingerprint_adapter.compute_suite_code_fingerprint()["code_fingerprint"] == walk_hash.hexdigest()

    # Erros transitórios de os.scandir ou stat são ignorados sem exceção
    real_scandir = os.scandir

    class _BrokenEntry:
        name = "broken.py"
        path = str(suite_dir / "broken.py")

        def is_dir(self, *, follow_symlinks: bool = True) -> bool:
            return False

        def stat(self) -> os.stat_result:
            raise OSError("transient stat error")

    class _FakeScanCtx:
        def __init__(self, items: list[Any]) -> None:
            self._items = items

        def __enter__(self) -> list[Any]:
            return self._items

        def __exit__(self, *_a: Any) -> None:
            return None

    def _scandir_with_broken(path: str) -> Any:
        if Path(path) == suite_dir:
            with real_scandir(path) as it:
                return _FakeScanCtx([*list(it), _BrokenEntry()])
        raise OSError("transient scandir error")

    monkeypatch.setattr(hook_ipc_fingerprint_adapter.os, "scandir", _scandir_with_broken)
    fp_partial = hook_ipc_fingerprint_adapter.compute_suite_code_fingerprint(src_dir)
    assert len(fp_partial["code_fingerprint"]) == 64


def test_ipc_server_fingerprint_ttl_cache_burst_expiry_and_monkeypatch_bypass(
    isolated_plugin_data: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert hook_ipc_adapter._IPC_FP_CHECK_TTL_S == 3.0
    clock = [100.0]
    scandir_calls = 0
    real_scandir = os.scandir

    def _counting_scandir(path: str) -> Any:
        nonlocal scandir_calls
        scandir_calls += 1
        return real_scandir(path)

    handler_events: list[str] = []
    srv = hook_ipc_adapter.start_hook_ipc_server(lambda ev, _pl: (handler_events.append(ev), {"decision": "allow"})[1])
    orig_stop = hook_ipc_adapter.stop_hook_ipc_server
    desc_path = hook_ipc_adapter.hook_ipc_descriptor_path()
    try:
        desc = json.loads(desc_path.read_text(encoding="utf-8"))
        port, token = int(desc["port"]), str(desc["token"])
        monkeypatch.setattr(hook_ipc_adapter.time, "monotonic", lambda: clock[0])
        monkeypatch.setattr(hook_ipc_fingerprint_adapter.os, "scandir", _counting_scandir)

        # 1ª requisição: computa fingerprint via os.scandir
        assert _send_raw_ipc(port, token, "ev-1") == {"ipc_ok": True, "result": {"decision": "allow"}}
        assert scandir_calls > 0
        calls_per_scan = scandir_calls
        assert srv._last_fp_check_mono == 100.0
        assert srv._last_fp_fresh is True

        # 2ª requisição dentro do TTL (delta = 1.0s < 3.0s): usa cache, zero scandir extra
        clock[0] = 101.0
        assert _send_raw_ipc(port, token, "ev-2") == {"ipc_ok": True, "result": {"decision": "allow"}}
        assert scandir_calls == calls_per_scan

        # 3ª requisição no limite inferior do TTL (delta = 2.9s < 3.0s): ainda usa cache
        clock[0] = 102.9
        assert _send_raw_ipc(port, token, "ev-3") == {"ipc_ok": True, "result": {"decision": "allow"}}
        assert scandir_calls == calls_per_scan

        # 4ª requisição exatamente na expiração (delta = 3.0s >= 3.0s): recomputa
        clock[0] = 103.0
        assert _send_raw_ipc(port, token, "ev-4") == {"ipc_ok": True, "result": {"decision": "allow"}}
        assert scandir_calls == 2 * calls_per_scan
        assert srv._last_fp_check_mono == 103.0

        # 5ª requisição dentro da nova janela (delta = 1.0s < 3.0s): volta a acertar o cache
        clock[0] = 104.0
        assert _send_raw_ipc(port, token, "ev-5") == {"ipc_ok": True, "result": {"decision": "allow"}}
        assert scandir_calls == 2 * calls_per_scan

        # Se estado anterior foi stale (_last_fp_fresh=False), nunca reaproveita cache mesmo dentro do TTL
        srv._last_fp_fresh = False
        assert hook_ipc_adapter._is_server_fingerprint_fresh(srv) is True
        assert scandir_calls == 3 * calls_per_scan
        assert srv._last_fp_fresh is True

        # 6ª requisição DENTRO do TTL (delta = 0.5s), mas com monkeypatch -> stale_server imediato!
        clock[0] = 104.5
        stopped_ev = threading.Event()
        fp_boot = dict(srv.boot_fingerprint)
        monkeypatch.setattr(hook_ipc_adapter, "stop_hook_ipc_server", lambda s: (orig_stop(s), stopped_ev.set())[0])
        monkeypatch.setattr(
            hook_ipc_fingerprint_adapter,
            "compute_suite_code_fingerprint",
            lambda *_a, **_kw: {**fp_boot, "code_fingerprint": "b" * 64},
        )
        assert _send_raw_ipc(port, token, "ev-stale") == {"ipc_ok": False, "error": "stale_server"}
        assert stopped_ev.wait(timeout=2.0) is True
        assert handler_events == ["ev-1", "ev-2", "ev-3", "ev-4", "ev-5"]
    finally:
        orig_stop(srv)
