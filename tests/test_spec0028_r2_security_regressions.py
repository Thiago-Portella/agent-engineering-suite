# Role: adapter
"""Testes de regressão de segurança e performance da Rodada 2 da Spec 0028."""

from __future__ import annotations

import json
import time
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from suite.adapters.jit_notes_state_adapter import PENDING_JIT_TTL_SECONDS, JitNotesStateAdapter
from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.repo_root_adapter import resolve_repo_root
from suite.adapters.subagent_binding_adapter import (
    SubagentBindingAdapter,
    extract_subagent_binding_from_post_tool,
    lookup_binding,
    persist_explicit_role_binding,
    query_reconciliation_context,
)
from suite.policies.hook_response_policy import extract_injected_messages
from suite.services import presence_service
from suite.services.jit_memory_service import _collect_jit_block
from suite.services.lifecycle_service import dispatch_hook_event
from suite.services.project_db_service import project_init, project_upsert_note


def _tp(brain: Path, conv_id: str) -> str:
    return str(brain / conv_id / ".system_generated" / "logs" / "transcript.jsonl")


def _write_task_log(brain: Path, parent_id: str, name: str, content: str) -> None:
    tasks_dir = brain / parent_id / ".system_generated" / "tasks"
    tasks_dir.mkdir(parents=True, exist_ok=True)
    (tasks_dir / name).write_text(content, encoding="utf-8")


def _write_transcript(brain: Path, parent_id: str, records: list[dict[str, Any]]) -> None:
    logs_dir = brain / parent_id / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    (logs_dir / "transcript.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n", encoding="utf-8")


def test_r2_gap1_post_tool_excludes_lastuserinput_and_case_insensitive_parent(tmp_path: Path) -> None:
    """Regressão gap-0028-post-tool-fallback-lastuserinput-hijack: sem sequestro de peer/pai e reconciliação via transcript."""
    ws, brain = tmp_path / "ws_gap1", tmp_path / "brain"
    ws.mkdir()
    brain.mkdir()
    ws_l, store = [str(ws)], PresenceStoreAdapter()
    peer_id, parent_id, real_child_id = "11111111-2222-3333-4444-555555555555", "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", "99999999-8888-7777-6666-555555555555"

    dispatch_hook_event("session-start", {"conversationId": peer_id, "workspacePaths": ws_l, "lastUserInput": "Peer ativo"})
    dispatch_hook_event("session-start", {"conversationId": parent_id, "agentRole": "orchestrator", "workspacePaths": ws_l, "lastUserInput": "Pai"})
    dispatch_hook_event("pre-tool", {"conversationId": parent_id, "workspacePaths": ws_l, "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "spec-reviewer"}}})
    _write_transcript(brain, parent_id, [
        {"step_index": 50, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "invoke_subagent", "args": {"TypeName": '"spec-reviewer"'}}]},
        {"step_index": 51, "type": "GENERIC", "content": f'Created the following subagent:\n{{"conversationId": "{real_child_id}"}}'},
    ])
    post_payload = {
        "conversationId": parent_id, "workspacePaths": ws_l,
        "lastUserInput": f"Alinhe com peer {peer_id}",
        "artifactDirectoryPath": str(brain / parent_id.upper()),
        "transcriptPath": str(brain / parent_id.upper() / ".system_generated" / "logs" / "transcript.jsonl"),
        "stepIdx": 51, "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "spec-reviewer"}},
    }
    assert dispatch_hook_event("post-tool", post_payload) == {}
    assert store.get_session_identity(peer_id) == (peer_id, "main")
    assert store.get_session_identity(parent_id) == (parent_id, "orchestrator")
    assert store.get_session_identity(real_child_id) == (parent_id, "spec-reviewer")
    with closing(store.connect()) as conn:
        assert lookup_binding(conn, peer_id) is None
        assert lookup_binding(conn, parent_id) is None
        assert lookup_binding(conn, parent_id.upper()) is None
        assert lookup_binding(conn, real_child_id) == (parent_id, "spec-reviewer")

    base_call = {"conversationId": parent_id, "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "coder"}}}
    skipped_payload = {
        **base_call, "lastUserInput": f"peer {peer_id}", "last_user_input": f"peer {peer_id}",
        "transcriptPath": f"/brain/{peer_id}/.system_generated/logs/transcript.jsonl",
        "transcript_path": f"/brain/{peer_id}/.system_generated/logs/transcript.jsonl",
        "artifactDirectoryPath": f"/brain/{peer_id}", "artifact_directory_path": f"/brain/{peer_id}",
        "modelName": f"model-{peer_id}", "model_name": f"model-{peer_id}",
        "stepIdx": peer_id, "step_idx": peer_id, "hookEventName": f"post-{peer_id}", "hook_event_name": f"post-{peer_id}",
    }
    assert extract_subagent_binding_from_post_tool(skipped_payload) is None
    for only_parent in (
        {"conversationId": parent_id.upper()}, [parent_id.upper()], json.dumps({"conversationId": parent_id.upper()}),
        f'prefix {{"conversationId": "{parent_id.upper()}"}}', f"conversationId={parent_id.upper()}", f"uuid {parent_id.upper()}",
    ):
        assert extract_subagent_binding_from_post_tool({**base_call, "toolResult": only_parent}) is None
    assert extract_subagent_binding_from_post_tool({**base_call, "toolResult": [parent_id.upper(), real_child_id]}) == (real_child_id, "coder")
    assert extract_subagent_binding_from_post_tool({**base_call, "customMeta": {"conversationId": real_child_id}}) == (real_child_id, "coder")


def test_r2_gap2_explicit_specific_role_persists_without_overwrite_and_preserves_fifo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regressão gap-0028-sec-specific-role-overwrite + explicit-specific-role-overwritten + persist_explicit_role_binding + FIFO 0028-c2."""
    ws, brain = tmp_path / "ws_gap2", tmp_path / "brain"
    (ws / "src").mkdir(parents=True)
    brain.mkdir()
    target = ws / "src" / "policy_r2.py"
    target.write_text("# Role: policy\nVAL = 1\n", encoding="utf-8")
    ws_l, store = [str(ws)], PresenceStoreAdapter()
    parent_id, coder_id, sec_id = "20000000-1111-2222-3333-444444444441", "20000000-1111-2222-3333-444444444442", "20000000-1111-2222-3333-444444444443"

    dispatch_hook_event("session-start", {"conversationId": parent_id, "agentRole": "orchestrator", "workspacePaths": ws_l, "lastUserInput": "Pai"})
    dispatch_hook_event("pre-tool", {"conversationId": parent_id, "workspacePaths": ws_l, "toolCall": {"name": "run_workflow", "args": {"Script": "blind_review_gate.py"}}})
    _write_task_log(brain, parent_id, "task-2506.log", f"- [agent:coder] hijack-sec: running ({sec_id})\n- [agent:spec-reviewer] hijack-coder: running ({coder_id})\nOutput:\ndone\n")

    log_calls: list[tuple[Any, ...]] = []
    orig_resolver = presence_service.resolve_child_role_from_parent_logs
    monkeypatch.setattr(presence_service, "resolve_child_role_from_parent_logs", lambda *a, **k: (log_calls.append(a), orig_resolver(*a, **k))[1])

    dispatch_hook_event("session-start", {"conversationId": coder_id, "subagentType": "coder", "workspacePaths": ws_l, "transcriptPath": _tp(brain, coder_id), "lastUserInput": ""})
    dispatch_hook_event("session-start", {"conversationId": sec_id, "subagentType": "security-reviewer", "workspacePaths": ws_l, "transcriptPath": _tp(brain, sec_id), "lastUserInput": ""})
    dispatch_hook_event("pre-invocation", {"conversationId": coder_id, "workspacePaths": ws_l, "transcriptPath": _tp(brain, coder_id)})
    dispatch_hook_event("pre-invocation", {"conversationId": sec_id, "workspacePaths": ws_l, "transcriptPath": _tp(brain, sec_id)})
    coder_edit = dispatch_hook_event("pre-tool", {"conversationId": coder_id, "workspacePaths": ws_l, "transcriptPath": _tp(brain, coder_id), "toolCall": {"name": "edit_file", "args": {"Path": str(target), "Target": "1", "Replacement": "2"}}})
    sec_edit = dispatch_hook_event("pre-tool", {"conversationId": sec_id, "workspacePaths": ws_l, "transcriptPath": _tp(brain, sec_id), "toolCall": {"name": "edit_file", "args": {"Path": str(target), "Target": "1", "Replacement": "3"}}})

    assert log_calls == []
    assert store.get_session_identity(coder_id) == (parent_id, "coder")
    assert store.get_session_identity(sec_id) == (parent_id, "security-reviewer")
    assert coder_edit == {"decision": "allow"}
    assert sec_edit["decision"] == "deny" and "security-reviewer" in sec_edit["reason"]
    with closing(store.connect()) as conn:
        assert lookup_binding(conn, coder_id) == (parent_id, "coder")
        assert lookup_binding(conn, sec_id) == (parent_id, "security-reviewer")
    monkeypatch.undo()

    # Testes diretos de persist_explicit_role_binding (negativos, não-sobrescrita e upgrade de genérico)
    cstore = PresenceStoreAdapter(tmp_path / "r2_persist_explicit.db")
    now = time.time()
    with closing(cstore.connect()) as conn:
        for ch, rt, rl in (("", "r1", "coder"), ("c1", "", "coder"), ("SAME-1", "same-1", "coder"), ("c1", "r1", "subagent"), ("c1", "r1", "main"), ("c1", "r1", "orchestrator")):
            persist_explicit_role_binding(conn, ch, rt, rl, now)
        assert conn.execute("SELECT COUNT(*) FROM subagent_direct_bindings;").fetchone()[0] == 0
        persist_explicit_role_binding(conn, "child-ok", "root-1", "coder", now)
        assert lookup_binding(conn, "child-ok") == ("root-1", "coder")
        persist_explicit_role_binding(conn, "child-ok", "root-1", "security-reviewer", now + 1.0)
        assert lookup_binding(conn, "child-ok") == ("root-1", "coder")
    SubagentBindingAdapter(cstore).bind_child_session("child-gen", "root-1", "subagent", now)
    with closing(cstore.connect()) as conn:
        persist_explicit_role_binding(conn, "child-gen", "root-1", "coder", now + 1.0)
        assert lookup_binding(conn, "child-gen") == ("root-1", "coder")
    cstore.upsert_session("solo-coder", str(ws.resolve()), str(ws.resolve()), "m", "", "ACTIVE", now, explicit_role="coder")
    with closing(cstore.connect()) as conn:
        assert lookup_binding(conn, "solo-coder") is None

    # Palpite FIFO pré-flush (sem explicit_role) NÃO grava subagent_direct_bindings e é corrigido via transcript.jsonl (0028-c2)
    ws_fifo = tmp_path / "ws_fifo"
    ws_fifo.mkdir()
    ws_fl = [str(ws_fifo)]
    p_fifo, spec_fifo, sec_fifo = "22000000-1111-2222-3333-444444444441", "22000000-1111-2222-3333-444444444442", "22000000-1111-2222-3333-444444444443"
    dispatch_hook_event("session-start", {"conversationId": p_fifo, "agentRole": "orchestrator", "workspacePaths": ws_fl, "lastUserInput": "FIFO"})
    dispatch_hook_event("pre-tool", {"conversationId": p_fifo, "workspacePaths": ws_fl, "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "spec-reviewer"}}})
    dispatch_hook_event("pre-tool", {"conversationId": p_fifo, "workspacePaths": ws_fl, "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "security-reviewer"}}})
    dispatch_hook_event("session-start", {"conversationId": sec_fifo, "workspacePaths": ws_fl, "transcriptPath": _tp(brain, sec_fifo), "lastUserInput": ""})
    assert store.get_session_identity(sec_fifo) == (p_fifo, "spec-reviewer")
    with closing(store.connect()) as conn:
        assert lookup_binding(conn, sec_fifo) is None
    _write_transcript(brain, p_fifo, [
        {"step_index": 10, "type": "PLANNER_RESPONSE", "tool_calls": [
            {"name": "invoke_subagent", "args": {"TypeName": '"spec-reviewer"'}},
            {"name": "invoke_subagent", "args": {"TypeName": '"security-reviewer"'}},
        ]},
        {"step_index": 11, "type": "GENERIC", "content": f'Created the following subagent: {{"conversationId": "{spec_fifo}"}}'},
        {"step_index": 12, "type": "GENERIC", "content": f'Created the following subagent: {{"conversationId": "{sec_fifo}"}}'},
    ])
    sec_ro = dispatch_hook_event("pre-tool", {"conversationId": sec_fifo, "workspacePaths": ws_fl, "transcriptPath": _tp(brain, sec_fifo), "toolCall": {"name": "run_command", "args": {"CommandLine": "git status; git log"}}})
    assert sec_ro["decision"] == "deny" and "security-reviewer" in sec_ro["reason"]
    assert store.get_session_identity(sec_fifo) == (p_fifo, "security-reviewer")


def test_r2_gap3_main_hotpath_zero_io_and_established_session_anti_hijack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regressão gap-0028-perf-sec-main-hotpath-io-hijack: zero I/O no hot-path main e bloqueio de sequestro em chats estabelecidos."""
    ws, brain = tmp_path / "ws_gap3", tmp_path / "brain"
    (ws / "src").mkdir(parents=True)
    brain.mkdir()
    fmod = ws / "src" / "hot_policy.py"
    fmod.write_text("# Role: policy\nA = 1\n", encoding="utf-8")
    ws_l = [str(ws)]
    repo, _ = resolve_repo_root(ws_l)
    store = PresenceStoreAdapter()

    # (a) 2 chats humanos main no mesmo repo com subagent_spawns vazia -> 0 chamadas de I/O no hot-path
    h_a, h_b = "30000000-1111-2222-3333-444444444441", "30000000-1111-2222-3333-444444444442"
    dispatch_hook_event("session-start", {"conversationId": h_a, "workspacePaths": ws_l, "lastUserInput": "Humano A"})
    dispatch_hook_event("session-start", {"conversationId": h_b, "workspacePaths": ws_l, "lastUserInput": "Humano B"})
    dispatch_hook_event("pre-tool", {"conversationId": h_a, "workspacePaths": ws_l, "toolCall": {"name": "send_message", "args": {"Recipient": h_b, "Message": "alinhado"}}})

    io_calls: list[Any] = []
    monkeypatch.setattr(presence_service, "resolve_child_role_from_parent_logs", lambda *a, **k: io_calls.append(a) or None)
    dispatch_hook_event("pre-invocation", {"conversationId": h_a, "workspacePaths": ws_l, "transcriptPath": _tp(brain, h_a)})
    assert dispatch_hook_event("pre-tool", {"conversationId": h_a, "workspacePaths": ws_l, "transcriptPath": _tp(brain, h_a), "toolCall": {"name": "edit_file", "args": {"Path": str(fmod), "Target": "1", "Replacement": "2"}}}) == {"decision": "allow"}
    assert dispatch_hook_event("pre-tool", {"conversationId": h_a, "workspacePaths": ws_l, "transcriptPath": _tp(brain, h_a), "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}}}) == {"decision": "allow"}
    assert io_calls == []
    assert store.get_session_identity(h_a) == (h_a, "main")

    # (b1) Chat humano main estabelecido (t0) vs workflow spawn de peer em t0+20 com task-*.log forjado -> 0 chamadas e sem sequestro
    ws_hj = tmp_path / "ws_hijack"
    ws_hj.mkdir()
    ws_hjl = [str(ws_hj)]
    repo_hj, _ = resolve_repo_root(ws_hjl)
    human_est, peer_wf = "31000000-1111-2222-3333-444444444441", "31000000-1111-2222-3333-444444444442"
    t0 = time.time() - 30.0
    store.upsert_session(human_est, repo_hj, repo_hj, "m", "Sessão humana antiga", "ACTIVE", t0)
    store.upsert_session(peer_wf, repo_hj, repo_hj, "m", "Workflow peer", "ACTIVE", t0 + 15.0)
    with closing(store.connect()) as conn:
        conn.execute("INSERT INTO subagent_spawns (parent_id, root_session_id, agent_role, remaining_slots, repo_root, spawned_at) VALUES (?, ?, 'subagent', 32, ?, ?);", (peer_wf, peer_wf, repo_hj, t0 + 20.0))
        conn.commit()
    _write_task_log(brain, peer_wf, "task-9001.log", f"- [agent:security-reviewer] injected: running ({human_est})\nOutput:\n")

    dispatch_hook_event("pre-invocation", {"conversationId": human_est, "workspacePaths": ws_hjl, "transcriptPath": _tp(brain, human_est)})
    dispatch_hook_event("pre-tool", {"conversationId": human_est, "workspacePaths": ws_hjl, "transcriptPath": _tp(brain, human_est), "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}}})
    assert io_calls == []
    assert store.get_session_identity(human_est) == (human_est, "main")
    monkeypatch.undo()

    # (b2) query_reconciliation_context: orchestrator implícito (flags), pai com filho/spawn próprio, fronteira +5.0 e genérico vs específico
    mstore = PresenceStoreAdapter(tmp_path / "r2_markers.db")
    now, m_t0 = 2000.0, 1990.0
    mstore.upsert_session("peer-spawn", repo, repo, "m", "p", "ACTIVE", now - 2.0)
    mstore.upsert_session("peer-top-only", repo, repo, "m", "p2", "ACTIVE", now - 1.0)
    for sid in ("m-spawn", "m-edit", "m-orch", "m-child", "m-own-sp", "m-zero-flags", "m-skew", "m-old"):
        mstore.upsert_session(sid, repo, repo, "m", "t", "ACTIVE", m_t0)
    with closing(mstore.connect()) as conn:
        conn.execute(
            "INSERT INTO subagent_spawns (parent_id, root_session_id, agent_role, remaining_slots, repo_root, spawned_at) "
            "VALUES ('peer-spawn', 'peer-spawn', 'subagent', 4, ?, ?), ('peer-expired', 'peer-expired', 'subagent', 4, ?, ?), "
            "('peer-expired-coder', 'peer-expired-coder', 'coder', 1, ?, ?), ('m-own-sp', 'm-own-sp', 'coder', 1, ?, ?);",
            (repo, m_t0 - 1.0, repo, now - 1810.0, repo, now - 130.0, repo, now),
        )
        conn.execute("INSERT INTO session_runtime_flags (root_session_id, explicit_orchestrator, has_spawned_subagent, has_direct_edit) VALUES ('m-spawn', 0, 1, 0), ('m-edit', 0, 0, 1), ('m-orch', 1, 0, 0), ('m-zero-flags', 0, 0, 0);")
        conn.execute("INSERT INTO agent_sessions (conversation_id, root_session_id, agent_role, repo_root, workspace_path, model_name, current_task, status, started_at, last_heartbeat_at) VALUES ('child-of-m', 'm-child', 'coder', ?, ?, 'm', '', 'ACTIVE', ?, ?), ('ch-gen', 'parent-x', 'subagent', ?, ?, 'm', '', 'ACTIVE', ?, ?), ('ch-spec', 'parent-x', 'coder', ?, ?, 'm', '', 'ACTIVE', ?, ?);", (repo, repo, now, now, repo, repo, now, now, repo, repo, now, now))
        conn.commit()
        for protected in ("m-spawn", "m-edit", "m-orch", "m-child", "m-own-sp"):
            assert query_reconciliation_context(conn, protected, repo, now, spawn_grace_sec=120.0, heartbeat_ttl_sec=180.0)[3] == []
        assert query_reconciliation_context(conn, "m-zero-flags", repo, now, spawn_grace_sec=120.0, heartbeat_ttl_sec=180.0)[3] == ["peer-spawn"]
        conn.execute("DELETE FROM subagent_spawns WHERE parent_id = 'peer-spawn';")
        conn.execute("INSERT INTO subagent_spawns (parent_id, root_session_id, agent_role, remaining_slots, repo_root, spawned_at) VALUES ('peer-skew', 'peer-skew', 'subagent', 2, ?, ?);", (repo, m_t0 + 2.0))
        assert query_reconciliation_context(conn, "m-skew", repo, now, spawn_grace_sec=120.0, heartbeat_ttl_sec=180.0)[3] == ["peer-skew"]
        conn.execute("DELETE FROM subagent_spawns WHERE parent_id = 'peer-skew';")
        conn.execute("INSERT INTO subagent_spawns (parent_id, root_session_id, agent_role, remaining_slots, repo_root, spawned_at) VALUES ('peer-late', 'peer-late', 'subagent', 2, ?, ?);", (repo, m_t0 + 20.0))
        assert query_reconciliation_context(conn, "m-old", repo, now, spawn_grace_sec=120.0, heartbeat_ttl_sec=180.0)[3] == []
        conn.execute("DELETE FROM subagent_spawns;")
        c_gen = query_reconciliation_context(conn, "ch-gen", repo, now, spawn_grace_sec=120.0, heartbeat_ttl_sec=180.0)[3]
        c_spec = query_reconciliation_context(conn, "ch-spec", repo, now, spawn_grace_sec=120.0, heartbeat_ttl_sec=180.0)[3]
        assert "parent-x" in c_gen and "peer-top-only" in c_gen
        assert c_spec == ["parent-x"]


def test_r2_gap4_pending_jit_enqueue_dedup_refresh_and_snake_case_conversation_id(tmp_path: Path) -> None:
    """Regressão gap-0028-pending-jit-queue-no-enqueue-dedup: dedup sem evicção, refresh de created_at e conversation_id snake_case."""
    qstore = PresenceStoreAdapter(tmp_path / "r2_jit_dedup.db")
    q = JitNotesStateAdapter(qstore)

    note_block, warn_block = "[PROJECT-NOTES-JIT] Regra crítica 1x/sessão", "[SUITE-HOOK-WARNING] Falha transitória repetida"
    assert q.enqueue_pending_jit_context("conv-dedup", note_block, now_ts=1000.0, max_per_session=2) is True
    for i in range(1, 11):
        assert q.enqueue_pending_jit_context("conv-dedup", warn_block, now_ts=1000.0 + float(i), max_per_session=2) is True

    with closing(qstore.connect()) as conn:
        rows = conn.execute("SELECT content, created_at FROM session_pending_jit_context WHERE conversation_id = 'conv-dedup' ORDER BY id ASC;").fetchall()
        assert [(str(r["content"]), float(r["created_at"])) for r in rows] == [(note_block, 1000.0), (warn_block, 1010.0)]
    assert q.drain_pending_jit_context("conv-dedup", now_ts=1011.0) == [note_block, warn_block]
    assert q.drain_pending_jit_context("conv-dedup", now_ts=1012.0) == []

    # Refresh de created_at impede expiração prematura pelo TTL
    assert q.enqueue_pending_jit_context("conv-ttl-ref", warn_block, now_ts=1000.0, max_per_session=2) is True
    assert q.enqueue_pending_jit_context("conv-ttl-ref", warn_block, now_ts=1000.0 + PENDING_JIT_TTL_SECONDS - 100.0, max_per_session=2) is True
    assert q.drain_pending_jit_context("conv-ttl-ref", now_ts=1000.0 + PENDING_JIT_TTL_SECONDS + 100.0) == [warn_block]

    # _collect_jit_block e dispatch_hook_event('pre-tool' -> 'pre-invocation') usando apenas conversation_id (snake_case)
    ws = tmp_path / "ws_snake_jit"
    (ws / "src").mkdir(parents=True)
    alpha = ws / "src" / "alpha_mod.py"
    alpha.write_text("# Role: policy\nX = 1\n", encoding="utf-8")
    assert project_init(str(ws), name="snake-jit")["ok"] is True
    project_upsert_note(str(ws), note_id="note-snake-1", kind="pitfall", priority="critical", topic="SnakeConvRule", body="Evitar regressão snake_case", path_globs=["src/alpha_mod.py"])

    direct_payload = {"conversation_id": "snake-direct-1", "workspacePaths": [str(ws)], "toolCall": {"name": "read_file", "args": {"Path": str(alpha)}}}
    first_blk = _collect_jit_block(direct_payload, store=qstore)
    assert "[PROJECT-NOTES-JIT]" in first_blk and "SnakeConvRule" in first_blk
    assert _collect_jit_block(direct_payload, store=qstore) == ""
    assert "note-snake-1" in q.get_injected_note_ids("snake-direct-1")
    assert q.get_injected_note_ids("default") == set()

    hook_payload = {"conversation_id": "snake-hook-1", "workspacePaths": [str(ws)], "toolCall": {"name": "read_file", "args": {"Path": str(alpha)}}}
    assert dispatch_hook_event("pre-tool", hook_payload) == {"decision": "allow"}
    assert dispatch_hook_event("pre-tool", hook_payload) == {"decision": "allow"}
    inv = dispatch_hook_event("pre-invocation", {"conversation_id": "snake-hook-1", "workspacePaths": [str(ws)]})
    inv_msgs = extract_injected_messages(inv)
    assert len(inv_msgs) == 1 and "[PROJECT-NOTES-JIT]" in inv_msgs[0] and "SnakeConvRule" in inv_msgs[0]
    assert dispatch_hook_event("pre-invocation", {"conversation_id": "snake-hook-1", "workspacePaths": [str(ws)]}) == {}

    with closing(qstore.connect()) as conn:
        assert [r[0] for r in conn.execute("PRAGMA integrity_check;").fetchall()] == ["ok"]
        assert conn.execute("PRAGMA foreign_key_check;").fetchall() == []
