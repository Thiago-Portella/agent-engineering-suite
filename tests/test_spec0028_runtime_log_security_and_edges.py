# Role: adapter
"""Testes TDD da Spec 0028 (Parte 2): segurança FS do adaptador de logs, fila JIT WAL, IPC protojson e bordas."""

from __future__ import annotations

import io
import json
import os
import time
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from suite.adapters import antigravity_runtime_log_adapter as rla
from suite.adapters import code_intel_cache_adapter as cica
from suite.adapters.jit_notes_state_adapter import (
    MAX_PENDING_JIT_CONTENT_CHARS,
    PENDING_JIT_TTL_SECONDS,
    JitNotesStateAdapter,
)
from suite.adapters.plugin_data_paths import updater_log_path
from suite.adapters.presence_store_adapter import PRESENCE_SCHEMA_VERSION, PresenceStoreAdapter
from suite.adapters.subagent_binding_adapter import SubagentBindingAdapter
from suite.adapters.verification_store_adapter import VerificationStoreAdapter
from suite.controllers import hook_dispatcher
from suite.policies.antigravity_runtime_binding_policy import (
    extract_brain_dir_and_conv_from_transcript_path,
    parse_parent_transcript_invoke_bindings,
    parse_workflow_task_log_for_child,
)
from suite.policies.hook_response_policy import extract_injected_messages
from suite.services import jit_memory_service as jms
from suite.services import session_lifecycle_service as sls
from suite.services.lifecycle_service import dispatch_hook_event
from suite.services.project_db_service import project_init, project_upsert_note


def _link_dir(target_dir: Path, link_path: Path) -> None:
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target_dir), str(link_path))
    else:
        os.symlink(target_dir, link_path, target_is_directory=True)


def _unlink_dir(link_path: Path) -> None:
    if link_path.exists() or link_path.is_symlink():
        (link_path.rmdir if os.name == "nt" else link_path.unlink)()


def _assert_sqlite_ok(conn: Any) -> None:
    assert [r[0] for r in conn.execute("PRAGMA integrity_check;").fetchall()] == ["ok"]
    assert conn.execute("PRAGMA foreign_key_check;").fetchall() == []


def test_runtime_binding_policy_path_and_transcript_exact_boundaries() -> None:
    """0028-c1/c2: fronteiras exatas de extract_brain_dir_and_conv e parse_parent_transcript_invoke_bindings."""
    # Fronteira len(body) == 5 (POSIX) vs 4 (curto), drive Windows, UNC, relativo com/sem ':' e caracteres proibidos
    assert extract_brain_dir_and_conv_from_transcript_path("/brain/conv1234/.system_generated/logs/transcript.jsonl") == ("/brain", "conv1234")
    assert extract_brain_dir_and_conv_from_transcript_path("/conv1234/.system_generated/logs/transcript.jsonl") is None
    assert extract_brain_dir_and_conv_from_transcript_path("C:\\Users\\u\\.gemini\\brain\\conv-1234\\.system_generated\\logs\\transcript.jsonl") == ("C:/Users/u/.gemini/brain", "conv-1234")
    assert extract_brain_dir_and_conv_from_transcript_path("brain/conv1234/.system_generated/logs/transcript_full.jsonl") == ("brain", "conv1234")
    for bad_path in (
        "", "   ", "C:/conv1234/.system_generated/logs/transcript.jsonl",
        "C:/a:b/conv1234/.system_generated/logs/transcript.jsonl",
        "/a:b/conv1234/.system_generated/logs/transcript.jsonl",
        "bad:dir/conv1234/.system_generated/logs/transcript.jsonl",
        "//server/share/conv1234/.system_generated/logs/transcript.jsonl",
        "/brain/../escape/conv1234/.system_generated/logs/transcript.jsonl",
        "/brain/./conv1234/.system_generated/logs/transcript.jsonl",
        "/brain/conv1234/.system_generated/logs/transcript.jsonl\x00",
        "/brain/conv\n1234/.system_generated/logs/transcript.jsonl",
        "/brain/conv\r1234/.system_generated/logs/transcript.jsonl",
        "/brain/conv1234/.system_generated/logs/other.jsonl",
        "/brain/conv1234/other/logs/transcript.jsonl",
        "/brain/ab/.system_generated/logs/transcript.jsonl",
        "/brain/ conv1234 /.system_generated/logs/transcript.jsonl",
        "/brain//conv1234/.system_generated/logs/transcript.jsonl",
    ):
        assert extract_brain_dir_and_conv_from_transcript_path(bad_path) is None, f"Esperado None: {bad_path!r}"
    assert extract_brain_dir_and_conv_from_transcript_path(None) is None  # type: ignore[arg-type] -- valida guarda

    assert parse_workflow_task_log_for_child("", "child-1234") == ""
    assert parse_workflow_task_log_for_child("- [agent:orchestrator] orch: running (child-1234)\n", "child-1234") == ""
    assert parse_workflow_task_log_for_child("- [agent:spec-reviewer] rev: running (child-1234)\n", "../bad") == ""

    # parse_parent_transcript_invoke_bindings: bordas de JSON, tipos, snake_case, regex fallback e call_idx fora do intervalo
    assert parse_parent_transcript_invoke_bindings("") == {}
    assert parse_parent_transcript_invoke_bindings("{}", target_step_idx=True) == {}  # type: ignore[arg-type] -- bool rejeitado
    planner_only = json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "invoke_subagent", "args": {"TypeName": "coder"}}]})
    generic_only = json.dumps({"step_index": 2, "type": "GENERIC", "content": 'Created the following subagent: {"conversationId": "child-1111"}'})
    assert parse_parent_transcript_invoke_bindings(planner_only) == {}
    assert parse_parent_transcript_invoke_bindings(generic_only) == {}

    tricky_lines = [
        "{malformed-json",
        "[1, 2, 3]",
        json.dumps({"step_index": -1, "type": "PLANNER_RESPONSE", "tool_calls": []}),
        json.dumps({"step_index": "bad", "type": "PLANNER_RESPONSE", "tool_calls": []}),
        json.dumps({"step_index": True, "type": "PLANNER_RESPONSE", "tool_calls": []}),
        json.dumps({"step_index": 1, "type": "GENERIC", "content": 'Created the following subagent: {"conversationId": "before-planner-1"}'}),
        json.dumps({"stepIndex": 10, "type": "PLANNER_RESPONSE", "toolCalls": "not-a-list"}),
        json.dumps({
            "stepIndex": 20,
            "type": "PLANNER_RESPONSE",
            "toolCalls": [
                "non-dict-call",
                {"name": "invoke_subagent", "args": {"typeName": '"spec-reviewer"'}},
                {"name": "invoke_subagent", "args": {"name": '"coder"'}},
                {"name": "invoke_subagent", "args": {"TypeName": '"unclosed'}},
                {"name": "invoke_subagent", "args": {"TypeName": "orchestrator"}},
            ],
        }),
        json.dumps({"stepIndex": 21, "type": "GENERIC", "content": 'Created the following subagent: {"conversationId": "ignored-non-dict"}'}),
        json.dumps({"stepIndex": 22, "type": "GENERIC", "content": 'Created the following subagent: {"conversation_id": "child-snake-22"}'}),
        json.dumps({"stepIndex": 23, "type": "GENERIC", "content": 'Created the following subagent: {"conversationId": "child-regex-23", broken'}),
        json.dumps({"stepIndex": 24, "type": "GENERIC", "content": 'Created the following subagent: [1, 2]'}),
        json.dumps({"stepIndex": 25, "type": "GENERIC", "content": 'Created the following subagent: {"conversationId": "child-orch-25"}'}),
        json.dumps({"stepIndex": 30, "type": "GENERIC", "content": 'Created the following subagent: {"conversationId": "child-oob-30"}'}),
    ]
    parsed = parse_parent_transcript_invoke_bindings("\n".join(tricky_lines))
    assert parsed == {"child-snake-22": "spec-reviewer", "child-regex-23": "coder"}
    assert parse_parent_transcript_invoke_bindings("\n".join(tricky_lines), target_step_idx=22) == {
        "child-snake-22": "spec-reviewer",
        "child-regex-23": "coder",
    }


def test_runtime_log_adapter_security_traversal_junctions_toctou_and_bounded_caps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """0028-c1/c2 segurança FS: traversal, divergência conv_id, junctions/reparse, TOCTOU, head 64KB, tail 256KB e caps 8/6."""
    assert rla.MAX_CANDIDATE_PARENTS == 6 and rla.MAX_TASK_LOGS_TO_SCAN == 8
    brain = tmp_path / "brain"
    outside = tmp_path / "outside"
    brain.mkdir()
    outside.mkdir()

    child_id = "child-sec-1000"
    good_tp = str(brain / child_id / ".system_generated" / "logs" / "transcript.jsonl")

    # Validação de IDs/caminhos inválidos, divergência expected_conv_id e extração positiva de PostToolUse transcript
    assert rla.resolve_child_role_from_parent_logs(good_tp, "../bad", ["parent-1000"]) is None
    assert rla.resolve_child_role_from_parent_logs(good_tp, child_id, "parent-1000") is None  # str não aceita como sequence
    assert rla.resolve_child_role_from_parent_logs(str(brain / "other-conv" / ".system_generated" / "logs" / "transcript.jsonl"), child_id, ["parent-1000"]) is None
    assert rla.resolve_post_tool_invoke_bindings_from_transcript(good_tp, "../bad") == []
    assert rla.resolve_post_tool_invoke_bindings_from_transcript(good_tp, "other-parent") == []
    pos_parent = "parent-post-ok1"
    pos_logs = brain / pos_parent / ".system_generated" / "logs"
    pos_logs.mkdir(parents=True)
    pos_tp = pos_logs / "transcript.jsonl"
    pos_tp.write_text(
        "\n".join([
            json.dumps({"step_index": 5, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "invoke_subagent", "args": {"TypeName": '"spec-reviewer"'}}]}),
            json.dumps({"step_index": 6, "type": "GENERIC", "content": f'Created the following subagent: {{"conversationId": "{child_id}"}}'}),
        ]) + "\n",
        encoding="utf-8",
    )
    assert rla.resolve_post_tool_invoke_bindings_from_transcript(str(pos_tp), pos_parent, step_idx=6) == [(child_id, "spec-reviewer")]

    # _is_link_or_reparse fail-closed em arquivo ausente vs regular vs junction real
    reg_file = brain / "plain.txt"
    reg_file.write_text("ok\n", encoding="utf-8")
    assert rla._is_link_or_reparse(reg_file) is False
    assert rla._is_link_or_reparse(brain / "missing_file.txt") is True

    # _safe_child_dir bloqueia nomes perigosos e fuga TOCTOU no resolve()
    real_sub = brain / "real_sub"
    real_sub.mkdir()
    assert rla._safe_child_dir(brain, "real_sub") == real_sub
    for bad_name in ("", ".", "..", "a/b", "a\\b", "a:b", "a\x00b", " real_sub "):
        assert rla._safe_child_dir(brain, bad_name) is None
    orig_resolve = Path.resolve
    monkeypatch.setattr(Path, "resolve", lambda self, *a, **kw: outside.resolve() if self == real_sub else orig_resolve(self, *a, **kw))
    assert rla._safe_child_dir(brain, "real_sub") is None
    monkeypatch.undo()

    # conv_dir como arquivo regular (não diretório) é rejeitado (mata L124 Or->And); ausente é aceito
    file_as_conv = brain / "conv-is-file"
    file_as_conv.write_text("not a dir\n", encoding="utf-8")
    assert rla._validate_brain_dir_from_transcript_path(str(file_as_conv / ".system_generated" / "logs" / "transcript.jsonl"), "conv-is-file") is None
    assert rla._validate_brain_dir_from_transcript_path(good_tp, child_id) == brain

    # Junction em parent_dir e em tasks_dir é bloqueada
    (outside / ".system_generated" / "tasks").mkdir(parents=True)
    (outside / ".system_generated" / "tasks" / "task-1.log").write_text(f"- [agent:coder] c: running ({child_id})\n", encoding="utf-8")
    junc_parent = brain / "parent-junc-1"
    _link_dir(outside, junc_parent)
    try:
        assert rla._is_link_or_reparse(junc_parent) is True
        assert rla.resolve_child_role_from_parent_logs(good_tp, child_id, ["parent-junc-1"]) is None
    finally:
        _unlink_dir(junc_parent)

    # _safe_read_bounded: fronteira exata de tail `start - 1 == b'\n'` (mata L85 Sub->Add) e head cap 64KB
    tail_file = brain / "tail_exact.jsonl"
    # 'AAA\n' (4B) + 'LINE_KEEP\n' (10B) -> total 14B; max_bytes=10 -> start=4, byte at start-1 is b'\n' -> mantém 'LINE_KEEP\n'!
    tail_file.write_bytes(b"AAA\nLINE_KEEP\n")
    assert rla._safe_read_bounded(tail_file, brain, max_bytes=10, from_tail=True) == "LINE_KEEP\n"
    # Corte no meio da linha descarta fragmento parcial inicial
    assert rla._safe_read_bounded(tail_file, brain, max_bytes=12, from_tail=True) == "LINE_KEEP\n"
    assert rla._safe_read_bounded(tail_file, brain, max_bytes=0, from_tail=True) == ""
    assert rla._safe_read_bounded(tail_file, brain, max_bytes=3, from_tail=False) == "AAA"

    # Head cap 64KB em task-*.log: entrada além de 65536 bytes não é lida
    p_head = "parent-head-1"
    tasks_head = brain / p_head / ".system_generated" / "tasks"
    tasks_head.mkdir(parents=True)
    (tasks_head / "notes.log").write_text(f"- [agent:coder] wrong-name: running ({child_id})\n", encoding="utf-8")
    (tasks_head / "task-big.log").write_text(("x" * (rla.MAX_TASK_LOG_HEAD_BYTES + 128)) + f"\n- [agent:coder] late: running ({child_id})\n", encoding="utf-8")
    assert rla.resolve_child_role_from_parent_logs(good_tp, child_id, [p_head]) is None

    # Cap <= 8 task logs (MAX_TASK_LOGS_TO_SCAN): 10 arquivos com mtimes crescentes -> 8º mais novo encontrado, 9º mais velho ignorado
    p_cap8 = "parent-cap8-1"
    tasks_8 = brain / p_cap8 / ".system_generated" / "tasks"
    tasks_8.mkdir(parents=True)
    base_ns = int(time.time() * 1_000_000_000) - 20_000_000_000
    for idx in range(10):
        lf = tasks_8 / f"task-{idx:02d}.log"
        body = f"- [agent:spec-reviewer] rev: running ({child_id})\n" if idx == 1 else "- [phase] idle\n"
        lf.write_text(body, encoding="utf-8")
        os.utime(lf, ns=(base_ns + idx * 1_000_000_000, base_ns + idx * 1_000_000_000))
    # idx=1 é o 9º mais recente (ranks 9..2 são os top 8) -> não encontrado
    assert rla.resolve_child_role_from_parent_logs(good_tp, child_id, [p_cap8]) is None
    # Coloca no idx=2 (8º mais recente) -> encontrado
    (tasks_8 / "task-02.log").write_text(f"- [agent:spec-reviewer] rev: running ({child_id})\n", encoding="utf-8")
    os.utime(tasks_8 / "task-02.log", ns=(base_ns + 2 * 1_000_000_000, base_ns + 2 * 1_000_000_000))
    assert rla.resolve_child_role_from_parent_logs(good_tp, child_id, [p_cap8]) == (p_cap8, "spec-reviewer")

    # Cap <= 6 candidate parents (MAX_CANDIDATE_PARENTS, mata L178 GtE->Gt): 7º ignorado, 6º encontrado
    empty_parents = [f"parent-empty-{i}" for i in range(6)]
    for pid in empty_parents:
        (brain / pid / ".system_generated").mkdir(parents=True)
    seventh = "parent-seventh-7"
    tasks_7 = brain / seventh / ".system_generated" / "tasks"
    tasks_7.mkdir(parents=True)
    (tasks_7 / "task-01.log").write_text(f"- [agent:security-reviewer] sec: running ({child_id})\n", encoding="utf-8")
    assert rla.resolve_child_role_from_parent_logs(good_tp, child_id, [*empty_parents, seventh]) is None
    assert rla.resolve_child_role_from_parent_logs(good_tp, child_id, [child_id, "../bad", empty_parents[0], empty_parents[0], *empty_parents[1:5], seventh]) == (seventh, "security-reviewer")


def test_jit_pending_queue_wal_caps_ttl_readonly_fastpath_and_custom_store_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """0028-c4: JitNotesStateAdapter (cap, TTL, truncamento 8192, RO fast-path, schema v4) e isolamento custom_store."""
    assert PRESENCE_SCHEMA_VERSION == 5
    custom_store = PresenceStoreAdapter(tmp_path / "custom_jit_queue.db")
    default_store = PresenceStoreAdapter()
    q = JitNotesStateAdapter(custom_store)

    assert q.enqueue_pending_jit_context("", "msg") is False
    assert q.enqueue_pending_jit_context("conv-q1", "   ") is False
    assert q.drain_pending_jit_context("") == []

    # Fast-path read-only quando fila está vazia (zero _write_tx)
    q.enqueue_pending_jit_context("seed-tbl", "x", now_ts=100.0)
    monkeypatch.setattr(q, "_write_tx", lambda: (_ for _ in ()).throw(AssertionError("write_tx proibido em fila vazia")))
    assert q.drain_pending_jit_context("empty-conv", now_ts=100.0) == []
    monkeypatch.undo()

    # Cap max_per_session=2: 2 itens mantidos (mata L302 Gt->GtE); 3º poda o mais antigo (mata L301)
    assert q.enqueue_pending_jit_context("conv-cap", "m1", now_ts=1000.0, max_per_session=2) is True
    assert q.enqueue_pending_jit_context("conv-cap", "m2", now_ts=1001.0, max_per_session=2) is True
    assert q.drain_pending_jit_context("conv-cap", now_ts=1002.0) == ["m1", "m2"]
    assert q.drain_pending_jit_context("conv-cap", now_ts=1003.0) == []

    assert q.enqueue_pending_jit_context("conv-cap", "a1", now_ts=1000.0, max_per_session=2) is True
    assert q.enqueue_pending_jit_context("conv-cap", "a2", now_ts=1001.0, max_per_session=2) is True
    assert q.enqueue_pending_jit_context("conv-cap", "a3", now_ts=1002.0, max_per_session=2) is True
    assert q.drain_pending_jit_context("conv-cap", now_ts=1003.0) == ["a2", "a3"]

    # TTL expiração e default now_ts=None (mata L292 Is->IsNot e L293 Sub->Add)
    assert q.enqueue_pending_jit_context("conv-ttl", "old-msg", now_ts=1000.0) is True
    assert q.drain_pending_jit_context("conv-ttl", now_ts=1000.0 + PENDING_JIT_TTL_SECONDS + 1.0) == []
    assert q.enqueue_pending_jit_context("conv-now", "live-msg") is True
    assert q.drain_pending_jit_context("conv-now") == ["live-msg"]

    # Truncamento em MAX_PENDING_JIT_CONTENT_CHARS (8192)
    oversized = "Z" * (MAX_PENDING_JIT_CONTENT_CHARS + 500)
    assert q.enqueue_pending_jit_context("conv-big", oversized, now_ts=2000.0) is True
    drained_big = q.drain_pending_jit_context("conv-big", now_ts=2001.0)
    assert len(drained_big) == 1 and len(drained_big[0]) == MAX_PENDING_JIT_CONTENT_CHARS

    # jit_memory_service e session_lifecycle_service respeitam custom_store (mata `store or PresenceStoreAdapter()` Or->And)
    assert jms._extract_conversation_id({"conversationId": "cid-1"}) == "cid-1"
    assert jms._extract_conversation_id({"conversation_id": "cid-2"}) == "cid-2"
    assert jms._extract_conversation_id({}) == "default"

    jms.record_hook_warning_context("warn-c1", "[SUITE-HOOK-WARNING] w1", enqueue=True, store=custom_store)
    jms.record_hook_warning_context("warn-c2", "[SUITE-HOOK-WARNING] w2", enqueue=False, store=custom_store)
    jms.record_hook_warning_context("", "[SUITE-HOOK-WARNING] w3", enqueue=True, store=custom_store)
    assert jms.drain_pre_invocation_jit_blocks({"conversationId": "warn-c1"}, store=custom_store) == ["[SUITE-HOOK-WARNING] w1"]
    assert jms.drain_pre_invocation_jit_blocks({"conversationId": "warn-c1"}, store=default_store) == []
    assert jms.drain_pre_invocation_jit_blocks({"conversationId": "warn-c2"}, store=custom_store) == []

    # finalize_approved_stop_session grava lembrete de commit estritamente em custom_store e retorna {"decision":"allow"}
    git_ws = tmp_path / "git_proj"
    (git_ws / ".git").mkdir(parents=True)
    readme = git_ws / "README.md"
    readme.write_text("dirty\n", encoding="utf-8")
    monkeypatch.setattr(sls, "has_uncommitted_git_changes", lambda _ws: True)
    vstore_custom = VerificationStoreAdapter(custom_store)
    vstore_custom.mark_tree_dirty("stop-custom-1", str(readme), repo_root=str(git_ws))
    vstore_custom.mark_tree_verified("stop-custom-1", "pytest", "digest-ok")
    stop_res = sls.finalize_approved_stop_session(
        {
            "conversationId": "stop-custom-1",
            "workspacePaths": [str(git_ws)],
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
        },
        {"decision": "allow"},
        store=custom_store,
    )
    assert stop_res == {"decision": "allow"}
    drained_stop = jms.drain_pre_invocation_jit_blocks({"conversationId": "stop-custom-1"}, store=custom_store)
    assert len(drained_stop) == 1 and "smart-commit-worktrees" in drained_stop[0]
    assert jms.drain_pre_invocation_jit_blocks({"conversationId": "stop-custom-1"}, store=default_store) == []

    # PresenceStoreAdapter.get_reconciliation_context: vazio, direct específico, direct genérico, existing_root e cap 6
    assert custom_store.get_reconciliation_context("", str(git_ws), time.time()) == (False, "", "", [])
    now = time.time()
    SubagentBindingAdapter(custom_store).bind_child_session("c-spec-dir", "root-a", "spec-reviewer", now)
    assert custom_store.get_reconciliation_context("c-spec-dir", str(git_ws), now) == (True, "spec-reviewer", "root-a", [])
    SubagentBindingAdapter(custom_store).bind_child_session("c-gen-dir", "root-a", "subagent", now)
    custom_store.upsert_session("c-gen-dir", str(git_ws), str(git_ws), "m", "", "ACTIVE", now)
    has_d, ex_role, ex_root, cands = custom_store.get_reconciliation_context("c-gen-dir", str(git_ws), now)
    assert has_d is False and ex_role == "subagent" and ex_root == "root-a" and "root-a" in cands

    with closing(custom_store.connect()) as conn:
        _assert_sqlite_ok(conn)


def test_e2e_c3_c4_five_hooks_protojson_merge_and_dispatcher_ipc_sanitization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """0028-c3/c4 E2E: SessionStart/PreToolUse/PreInvocation merge non-clobber e sanitização IPC/fail-open em hook_dispatcher.main."""
    ws = tmp_path / "ws_proto_e2e"
    (ws / "src").mkdir(parents=True)
    mod, caller = ws / "src" / "core_policy.py", ws / "src" / "caller_svc.py"
    mod.write_text("# Role: policy\ndef calc_val(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
    caller.write_text("# Role: service\nfrom core_policy import calc_val\nOUT = calc_val(2)\n", encoding="utf-8")
    assert project_init(str(ws), name="proto-e2e")["ok"] is True
    project_upsert_note(str(ws), note_id="global-1", kind="convention", priority="high", topic="GlobalProto", body="Nota global")
    project_upsert_note(str(ws), note_id="scoped-1", kind="pitfall", priority="critical", topic="ScopedCore", body="Nota JIT core", path_globs=["src/core_policy.py"])
    cica.load_or_update_index(str(ws))

    # SessionStart com peer ativo mescla [PRESENCE-MESH] + [PROJECT-NOTES] em injectSteps sem chaves proibidas
    ws_l = [str(ws)]
    start_alpha = dispatch_hook_event("session-start", {"conversationId": "peer-alpha", "workspacePaths": ws_l, "lastUserInput": "Peer 1"})
    assert set(start_alpha.keys()) <= {"injectSteps"} and "systemMessage" not in start_alpha
    start_beta = dispatch_hook_event("session-start", {"conversationId": "peer-beta", "workspacePaths": ws_l, "lastUserInput": "Peer 2"})
    assert set(start_beta.keys()) == {"injectSteps"} and "systemMessage" not in start_beta and "additionalContext" not in start_beta
    beta_text = "\n".join(extract_injected_messages(start_beta))
    assert "[PRESENCE-MESH]" in beta_text and "[PROJECT-NOTES]" in beta_text and "GlobalProto" in beta_text

    # PreToolUse (read_file fast-path + edit_file full path) retorna {"decision":"allow"} limpo; PreInvocation drena 1x mesclado com [PRESENCE-MESH]
    assert dispatch_hook_event("pre-tool", {"conversationId": "peer-alpha", "workspacePaths": ws_l, "toolCall": {"name": "read_file", "args": {"Path": str(mod)}}}) == {"decision": "allow"}
    assert dispatch_hook_event("pre-tool", {"conversationId": "peer-alpha", "workspacePaths": ws_l, "toolCall": {"name": "send_message", "args": {"Recipient": "peer-beta", "Message": "alinhado"}}}) == {"decision": "allow"}
    assert dispatch_hook_event("pre-tool", {"conversationId": "peer-alpha", "workspacePaths": ws_l, "toolCall": {"name": "edit_file", "args": {"Path": str(mod), "Target": "x + 1", "Replacement": "x + 2"}}}) == {"decision": "allow"}

    inv_alpha = dispatch_hook_event("pre-invocation", {"conversationId": "peer-alpha", "workspacePaths": ws_l})
    assert set(inv_alpha.keys()) == {"injectSteps"} and "additionalContext" not in inv_alpha
    inv_text = "\n".join(extract_injected_messages(inv_alpha))
    assert "[PROJECT-NOTES-JIT]" in inv_text and "ScopedCore" in inv_text
    assert "[BLAST-RADIUS-JIT]" in inv_text and "src/caller_svc.py" in inv_text
    assert "[PRESENCE-MESH]" in inv_text
    # 2º PreInvocation retorna {} (dreno atômico 1x e digest de peers inalterado sem pendência)
    assert dispatch_hook_event("pre-invocation", {"conversationId": "peer-alpha", "workspacePaths": ws_l}) == {}

    # hook_dispatcher.main sanitiza payloads sujos retornados pelo IPC remoto em todos os 5 eventos + argv vazio
    dirty_ipc = {
        "session-start": {"injectSteps": [{"systemMessage": {"systemMessage": "ipc-ss"}}], "additionalContext": "drop", "systemMessage": "drop"},
        "pre-invocation": {"injectSteps": [{"systemMessage": {"systemMessage": "ipc-pi"}}], "message": "drop"},
        "pre-tool": {"decision": "deny", "reason": "bloqueio ipc", "additionalContext": "drop", "auto_worktree_path": "/wt"},
        "post-tool": {"decision": "allow", "additionalContext": "drop", "extra": 1},
        "stop": {"decision": "continue", "reason": "stop ipc", "message": "drop", "systemMessage": "drop"},
    }
    for ev, raw_remote in dirty_ipc.items():
        monkeypatch.setattr(hook_dispatcher, "try_remote_hook_dispatch", lambda _e, _p, r=raw_remote: r)
        monkeypatch.setattr(hook_dispatcher.sys, "stdin", io.StringIO("{}"))
        assert hook_dispatcher.main([ev]) == 0
        out = json.loads(capsys.readouterr().out)
        assert not ({"additionalContext", "auto_worktree_path", "message", "systemMessage"} & set(out.keys()))
        if ev == "post-tool":
            assert out == {}
        elif ev == "pre-tool":
            assert out == {"decision": "deny", "reason": "bloqueio ipc"}
        elif ev == "stop":
            assert out == {"decision": "continue", "reason": "stop ipc"}
        else:
            assert set(out.keys()) == {"injectSteps"}

    assert hook_dispatcher.main([]) == 0
    assert json.loads(capsys.readouterr().out) == {"decision": "allow"}

    # Erro interno sem conversationId NÃO enfileira (mata hook_dispatcher L32 And->Or); com conversationId enfileira e drena
    monkeypatch.setattr(hook_dispatcher, "try_remote_hook_dispatch", lambda _e, _p: None)
    monkeypatch.setattr(hook_dispatcher, "dispatch_hook_event", lambda _e, _p: (_ for _ in ()).throw(RuntimeError("ipc_boom")))
    monkeypatch.setattr(hook_dispatcher.sys, "stdin", io.StringIO("{}"))
    assert hook_dispatcher.main(["pre-tool"]) == 0
    assert json.loads(capsys.readouterr().out) == {"decision": "allow"}
    assert "[SUITE-HOOK-WARNING]" in updater_log_path().read_text(encoding="utf-8")
    assert JitNotesStateAdapter().drain_pending_jit_context("default") == []

    monkeypatch.setattr(hook_dispatcher.sys, "stdin", io.StringIO(json.dumps({"conversationId": "err-drain-1"})))
    assert hook_dispatcher.main(["stop"]) == 0
    assert json.loads(capsys.readouterr().out) == {"decision": "allow"}
    inv_err = dispatch_hook_event("pre-invocation", {"conversationId": "err-drain-1"})
    assert "[SUITE-HOOK-WARNING]" in "\n".join(extract_injected_messages(inv_err)) and "ipc_boom" in "\n".join(extract_injected_messages(inv_err))
