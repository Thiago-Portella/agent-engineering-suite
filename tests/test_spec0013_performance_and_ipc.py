# Role: adapter
"""Testes TDD Red da Spec 0013 (c4, c5, c6): PostToolUse zero-cost, PRAGMA user_version, dev.py e IPC loopback."""

from __future__ import annotations

import json
import socket
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from suite.adapters import plugin_data_paths, presence_store_adapter, verification_state_adapter, workspace_session_adapter
from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.controllers import hook_dispatcher
from suite.policies.python_ast_guard import JUDGE_REQUIRED_TOKENS
from suite.services.lifecycle_service import dispatch_hook_event

ROOT = Path(__file__).resolve().parent.parent


def _init_session_with_code_edit(ws: Path, conv_id: str) -> Path:
    (ws / ".git").mkdir(exist_ok=True)
    (ws / "src").mkdir(exist_ok=True)
    target = ws / "src" / "mod.py"
    target.write_text("# Role: policy\ndef ok() -> bool:\n    return True\n", encoding="utf-8")
    payload = {
        "conversationId": conv_id,
        "workspacePaths": [str(ws)],
        "lastUserInput": "implement spec0013",
        "toolCall": {
            "name": "write_file",
            "args": {"Path": str(target), "Content": "# Role: policy\ndef ok() -> bool:\n    return True\n"},
        },
    }
    assert dispatch_hook_event("pre-tool", payload)["decision"] == "allow"
    return target


# --- 0013-c4: PostToolUse custo zero em comandos read-only ---

def test_c4_post_tool_readonly_command_zero_git_inspect_and_zero_manifest_rewrite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "c4_ws"
    ws.mkdir()
    target = _init_session_with_code_edit(ws, "conv-c4-ro")
    manifest_file = ws / ".tmp" / "sessions" / "conv-c4-ro" / ".manifest.json"
    assert manifest_file.is_file()

    git_calls = 0
    json_writes = 0
    manifest_writes = 0
    orig_git = verification_state_adapter.inspect_git_modified_code_files
    orig_atomic = plugin_data_paths.atomic_write_json_text
    orig_manifest = workspace_session_adapter.write_session_manifest

    def count_git(workspace_dir: str | Path) -> list[Path]:
        nonlocal git_calls
        git_calls += 1
        return orig_git(workspace_dir)

    def count_atomic(t: Path, text: str) -> None:
        nonlocal json_writes
        json_writes += 1
        orig_atomic(t, text)

    def count_manifest(workspace: str, session_id: str, manifest: dict[str, Any]) -> Path:
        nonlocal manifest_writes
        manifest_writes += 1
        return orig_manifest(workspace, session_id, manifest)

    monkeypatch.setattr("suite.adapters.verification_state_adapter.inspect_git_modified_code_files", count_git)
    monkeypatch.setattr("suite.services.review_certification_service.inspect_git_modified_code_files", count_git)
    monkeypatch.setattr("suite.services.verification_service.inspect_git_modified_code_files", count_git)
    monkeypatch.setattr("suite.adapters.plugin_data_paths.atomic_write_json_text", count_atomic)
    monkeypatch.setattr("suite.adapters.workspace_session_adapter.write_session_manifest", count_manifest)
    monkeypatch.setattr("suite.services.workspace_doctor_service.write_session_manifest", count_manifest)

    ro_payload = {
        "conversationId": "conv-c4-ro",
        "workspacePaths": [str(ws)],
        "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}},
    }
    assert dispatch_hook_event("pre-tool", ro_payload)["decision"] == "allow"
    dispatch_hook_event("post-tool", ro_payload)
    assert git_calls == 0
    assert json_writes == 0
    assert manifest_writes == 0

    # Comando armado que modifica .py continua detectando e atualizando .manifest.json
    armed_payload = {
        "conversationId": "conv-c4-ro",
        "workspacePaths": [str(ws)],
        "toolCall": {"name": "run_command", "args": {"CommandLine": "python -c \"print(1)\""}},
    }
    assert dispatch_hook_event("pre-tool", armed_payload)["decision"] == "allow"
    extra_py = ws / "src" / "generated.py"
    extra_py.write_text("# Role: policy\ndef g() -> int:\n    return 2\n", encoding="utf-8")
    dispatch_hook_event("post-tool", armed_payload)
    assert manifest_writes >= 1
    manifest_data = json.loads(manifest_file.read_text(encoding="utf-8"))
    assert "src/generated.py" in manifest_data.get("files", []) or str(target.name) in str(manifest_data)


# --- 0013-c5: PRAGMA user_version + store único + tools/dev.py passagem única ---

def test_c5_presence_store_user_version_skips_ddl_and_pragma_table_info_on_cold_open(
    isolated_plugin_data: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = isolated_plugin_data / "presence_mesh.db"
    PresenceStoreAdapter(db_path=db_path)

    with closing(sqlite3.connect(str(db_path))) as raw:
        version = int(raw.execute("PRAGMA user_version;").fetchone()[0])
        assert version >= 2
        assert raw.execute("PRAGMA integrity_check;").fetchone()[0] == "ok"
        assert raw.execute("PRAGMA foreign_key_check;").fetchall() == []

    presence_store_adapter._INITIALIZED_DBS.clear()
    ddl_calls: list[str] = []
    orig_connect = PresenceStoreAdapter.connect

    class _SpyConn:
        def __init__(self, inner: sqlite3.Connection) -> None:
            self._inner = inner

        def executescript(self, sql: str) -> sqlite3.Cursor:
            ddl_calls.append("executescript")
            return self._inner.executescript(sql)

        def execute(self, sql: str, *args: Any, **kwargs: Any) -> sqlite3.Cursor:
            if "table_info" in sql.lower():
                ddl_calls.append("table_info")
            return self._inner.execute(sql, *args, **kwargs)

        def close(self) -> None:
            self._inner.close()

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

    monkeypatch.setattr(PresenceStoreAdapter, "connect", lambda self, init_wal=False: _SpyConn(orig_connect(self, init_wal=init_wal)))
    PresenceStoreAdapter(db_path=db_path)
    assert ddl_calls == []


def test_c5_tools_dev_preserves_judge_lock_tokens_and_line_budget() -> None:
    dev_text = (ROOT / "tools" / "dev.py").read_text(encoding="utf-8")
    assert len(dev_text.splitlines()) <= 350
    required_five = (*JUDGE_REQUIRED_TOKENS, "check_clean_tree_and_sqlite")
    for token in required_five:
        assert token in dev_text, f"Token obrigatório ausente em tools/dev.py: {token}"


# --- 0013-c6: Listener IPC loopback no servidor MCP + cliente fino + fallback ---

def test_c6_hook_ipc_server_roundtrip_auth_rejection_stop_and_local_fallback(
    isolated_plugin_data: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from suite.services.hook_ipc_service import (
        start_mcp_hook_ipc_server,
        stop_mcp_hook_ipc_server,
        try_remote_hook_dispatch,
    )

    desc_path = isolated_plugin_data / "hook_ipc.json"
    assert not desc_path.exists()
    assert try_remote_hook_dispatch("pre-tool", {"conversationId": "none"}) is None

    received: list[tuple[str, dict[str, Any]]] = []

    def fake_handler(event_name: str, payload: dict[str, Any]) -> dict[str, Any]:
        received.append((event_name, payload))
        return {"decision": "allow", "handled_by": "ipc", "event": event_name}

    srv = start_mcp_hook_ipc_server(fake_handler)
    try:
        assert desc_path.is_file()
        meta = json.loads(desc_path.read_text(encoding="utf-8"))
        assert isinstance(meta.get("port"), int) and meta["port"] > 0
        assert isinstance(meta.get("token"), str) and len(meta["token"]) >= 16
        assert isinstance(meta.get("pid"), int) and meta["pid"] > 0

        reply = try_remote_hook_dispatch("pre-tool", {"conversationId": "c6", "toolCall": {"name": "read_file"}})
        assert reply is not None
        assert reply["decision"] == "allow" and reply["handled_by"] == "ipc"
        assert len(received) == 1 and received[0][0] == "pre-tool"

        # Requisição TCP direta com token inválido é rejeitada sem executar handler
        bad_req = json.dumps({"token": "wrong-token", "event": "pre-tool", "payload": {}}).encode("utf-8") + b"\n"
        with socket.create_connection(("127.0.0.1", int(meta["port"])), timeout=2.0) as sock:
            sock.sendall(bad_req)
            sock.shutdown(socket.SHUT_WR)
            raw_resp = sock.recv(4096)
        assert len(received) == 1
        if raw_resp.strip():
            parsed = json.loads(raw_resp.decode("utf-8", errors="replace"))
            assert parsed.get("ok") is False or "error" in parsed
    finally:
        stop_mcp_hook_ipc_server(srv)

    assert not desc_path.exists()
    with pytest.raises(OSError):
        with socket.create_connection(("127.0.0.1", int(meta["port"])), timeout=0.3):
            pass

    # Sem servidor/descriptor: fallback local transparente no hook_dispatcher
    assert try_remote_hook_dispatch("pre-tool", {"conversationId": "c6-fb"}) is None
    local_called: list[str] = []
    monkeypatch.setattr(hook_dispatcher, "dispatch_hook_event", lambda ev, pl: (local_called.append(ev) or {"decision": "allow"}))
    monkeypatch.setattr(hook_dispatcher, "_read_stdin_payload", lambda: {"conversationId": "c6-fb"})
    out_chunks: list[str] = []
    monkeypatch.setattr("sys.stdout.write", lambda s: out_chunks.append(s) or len(s))
    monkeypatch.setattr("sys.stdout.flush", lambda: None)
    assert hook_dispatcher.main(["pre-tool"]) == 0
    assert local_called == ["pre-tool"]
    assert json.loads("".join(out_chunks))["decision"] == "allow"
