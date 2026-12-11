# Role: adapter
"""Testes de correção da corrida de papéis paralelos via subagent_direct_bindings e precedência determinística."""

from contextlib import closing
from pathlib import Path

from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.subagent_binding_adapter import (
    SubagentBindingAdapter,
    extract_subagent_binding_from_post_tool,
    lookup_binding,
)
from suite.services.lifecycle_service import dispatch_hook_event
from suite.services.presence_service import PresenceCoordService


def _ws(tmp_path: Path) -> str:
    root = tmp_path / "ws_race"
    root.mkdir(parents=True, exist_ok=True)
    return str(root)


def _spawn_pre_tool(root_id: str, ws: str, role: str) -> dict[str, object]:
    return {
        "conversationId": root_id,
        "workspacePaths": [ws],
        "toolCall": {"name": "invoke_subagent", "args": {"TypeName": role, "Prompt": f"run {role}"}},
    }


def _spawn_post_tool(root_id: str, ws: str, role: str, child_id: str, nested: bool = False) -> dict[str, object]:
    result_obj: object = {"data": {"conversationId": child_id}} if nested else {"conversationId": child_id}
    return {
        "conversationId": root_id,
        "workspacePaths": [ws],
        "toolCall": {"name": "invoke_subagent", "args": {"TypeName": role}},
        "toolResult": result_obj,
    }


def test_parallel_race_out_of_order_session_start_fixed_by_post_tool_direct_binding(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    root_id = "root-1"
    dispatch_hook_event("session-start", {"conversationId": root_id, "workspacePaths": [ws], "lastUserInput": "onda paralela"})

    # Orquestrador dispara em paralelo na ordem FIFO: coder, spec-reviewer, security-reviewer.
    for role in ("coder", "spec-reviewer", "security-reviewer"):
        assert dispatch_hook_event("pre-tool", _spawn_pre_tool(root_id, ws, role))["decision"] == "allow"

    # Corrida real: filhos acordam FORA DE ORDEM no SessionStart trocando os slots FIFO!
    dispatch_hook_event("session-start", {"conversationId": "conv-spec-real", "workspacePaths": [ws]})
    dispatch_hook_event("session-start", {"conversationId": "conv-sec-real", "workspacePaths": [ws]})
    dispatch_hook_event("session-start", {"conversationId": "conv-coder-real", "workspacePaths": [ws]})

    store = PresenceStoreAdapter()
    # Antes do PostToolUse, o FIFO atribuiu papéis trocados (conv-spec-real virou coder).
    assert store.get_session_identity("conv-spec-real") == (root_id, "coder")
    assert store.get_session_identity("conv-sec-real") == (root_id, "spec-reviewer")
    assert store.get_session_identity("conv-coder-real") == (root_id, "security-reviewer")

    # PostToolUse de cada invoke_subagent vincula child_conv_id -> papel exato e corrige agent_sessions.
    dispatch_hook_event("post-tool", _spawn_post_tool(root_id, ws, "coder", "conv-coder-real"))
    dispatch_hook_event("post-tool", _spawn_post_tool(root_id, ws, "spec-reviewer", "conv-spec-real", nested=True))
    dispatch_hook_event("post-tool", _spawn_post_tool(root_id, ws, "security-reviewer", "conv-sec-real"))

    assert store.get_session_identity("conv-spec-real") == (root_id, "spec-reviewer")
    assert store.get_session_identity("conv-sec-real") == (root_id, "security-reviewer")
    assert store.get_session_identity("conv-coder-real") == (root_id, "coder")

    # Novo heartbeat/pre-invocation sem explicit_role mantém o papel exato via binding direto.
    dispatch_hook_event("pre-invocation", {"conversationId": "conv-spec-real", "workspacePaths": [ws], "invocationNum": 2})
    assert store.get_session_identity("conv-spec-real") == (root_id, "spec-reviewer")


def test_direct_binding_registered_before_child_session_start(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    root_id = "root-1"
    svc = PresenceCoordService()
    svc.on_session_or_invocation({"conversationId": root_id, "workspacePaths": [ws], "lastUserInput": "task"}, "session-start")
    svc.on_pre_tool_use(_spawn_pre_tool(root_id, ws, "coder"))

    # PostToolUse chega antes do filho disparar SessionStart.
    bound = svc.on_post_tool_use(_spawn_post_tool(root_id, ws, "security-reviewer", "conv-early"))
    assert bound["agent_role"] == "security-reviewer"
    assert bound["updated_existing_session"] is False

    svc.on_session_or_invocation({"conversationId": "conv-early", "workspacePaths": [ws]}, "session-start")
    assert svc.store.get_session_identity("conv-early") == (root_id, "security-reviewer")


def test_explicit_role_in_hook_payload_takes_precedence_over_fifo_and_heuristics(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    root_id = "root-1"
    dispatch_hook_event("session-start", {"conversationId": root_id, "workspacePaths": [ws], "lastUserInput": "feature"})
    dispatch_hook_event("pre-tool", _spawn_pre_tool(root_id, ws, "coder"))

    # Payload já informa subagentType/agentRole explícito; deve vencer o slot FIFO de coder.
    dispatch_hook_event(
        "session-start",
        {"conversationId": "conv-exp-1", "workspacePaths": [ws], "subagentType": "spec-reviewer"},
    )
    dispatch_hook_event(
        "session-start",
        {"conversationId": "conv-exp-2", "workspacePaths": [ws], "agent_role": "security-reviewer"},
    )
    store = PresenceStoreAdapter()
    assert store.get_session_identity("conv-exp-1") == (root_id, "spec-reviewer")
    assert store.get_session_identity("conv-exp-2") == (root_id, "security-reviewer")

    # Papel genérico ('main' / 'subagent') no payload não sobrescreve papel real já resolvido.
    dispatch_hook_event(
        "pre-invocation",
        {"conversationId": "conv-exp-1", "workspacePaths": [ws], "agentRole": "subagent", "invocationNum": 2},
    )
    assert store.get_session_identity("conv-exp-1") == (root_id, "spec-reviewer")


def test_fifo_fallback_preserved_when_no_direct_binding_or_explicit_role(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    root_id = "root-1"
    svc = PresenceCoordService()
    svc.on_session_or_invocation({"conversationId": root_id, "workspacePaths": [ws], "lastUserInput": "legacy"}, "session-start")
    svc.on_pre_tool_use(_spawn_pre_tool(root_id, ws, "coder"))
    svc.on_pre_tool_use(_spawn_pre_tool(root_id, ws, "test-engineer"))

    svc.on_session_or_invocation({"conversationId": "legacy-c1", "workspacePaths": [ws]}, "session-start")
    svc.on_session_or_invocation({"conversationId": "legacy-c2", "workspacePaths": [ws]}, "session-start")
    assert svc.store.get_session_identity("legacy-c1") == (root_id, "coder")
    assert svc.store.get_session_identity("legacy-c2") == (root_id, "test-engineer")

    # Sem mais slots FIFO e com única sessão raiz ativa, cai no fallback genérico 'subagent'.
    svc.on_session_or_invocation({"conversationId": "legacy-extra", "workspacePaths": [ws]}, "session-start")
    assert svc.store.get_session_identity("legacy-extra") == (root_id, "subagent")


def test_precedence_direct_binding_over_explicit_over_fifo_and_stale_cleanup(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    root_id = "root-1"
    store = PresenceStoreAdapter()
    binding_adapter = SubagentBindingAdapter(store)
    store.upsert_session(root_id, ws, ws, "m", "raiz", "ACTIVE", 100.0)

    # Registra vínculo direto como security-reviewer e tenta sobrescrever com explicit_role diferente.
    res = binding_adapter.bind_child_session("child-prec", root_id, "security-reviewer", 101.0)
    assert res["agent_role"] == "security-reviewer"
    store.upsert_session("child-prec", ws, ws, "m", "", "ACTIVE", 102.0, explicit_role="coder")
    assert store.get_session_identity("child-prec") == (root_id, "security-reviewer")

    # Mesmo em atualização subsequente tentando explicit_role='spec-reviewer', direct binding prevalece.
    store.upsert_session("child-prec", ws, ws, "m", "", "ACTIVE", 103.0, explicit_role="spec-reviewer")
    assert store.get_session_identity("child-prec") == (root_id, "security-reviewer")

    # Sessão expirada e vínculo antigo são limpos por clear_stale; vínculo recente permanece intacto.
    binding_adapter.bind_child_session("fresh-child", root_id, "spec-reviewer", 1900.0)
    store.upsert_session("expired-child", ws, ws, "m", "", "IDLE", 10.0, explicit_role="coder")
    removed = store.clear_stale(now_ts=2000.0, ttl_sec=500.0)
    assert removed >= 2
    assert store.get_session_identity("expired-child") == ("expired-child", "main")

    with closing(store.connect()) as conn:
        assert lookup_binding(conn, "child-prec") is None
        assert lookup_binding(conn, "fresh-child") == (root_id, "spec-reviewer")
        assert lookup_binding(conn, "") is None
        assert conn.execute("PRAGMA integrity_check;").fetchall()[0][0] == "ok"
        assert conn.execute("PRAGMA foreign_key_check;").fetchall() == []


def test_extract_subagent_binding_formats_and_negative_cases() -> None:
    # String JSON e texto com UUID / chave-valor.
    uuid_str = "12345678-1234-5678-1234-567812345678"
    p_json = {
        "toolCall": {"name": "invoke_subagent", "args": {"type_name": "Spec-Reviewer"}},
        "toolOutput": f'{{"child_conversation_id": "{uuid_str}"}}',
    }
    assert extract_subagent_binding_from_post_tool(p_json) == (uuid_str, "spec-reviewer")

    p_kv = {
        "tool_input": {"role": "coder"},
        "response": "Subagente iniciado com conversation_id=conv-abc-99 em paralelo",
    }
    assert extract_subagent_binding_from_post_tool(p_kv) == ("conv-abc-99", "coder")

    p_uuid = {
        "toolCall": {"args": {"TypeName": "security-reviewer"}},
        "result": f"spawned {uuid_str}",
    }
    assert extract_subagent_binding_from_post_tool(p_uuid) == (uuid_str, "security-reviewer")

    # Casos negativos e borda: sem papel, sem resultado ou payload vazio retornam None.
    assert extract_subagent_binding_from_post_tool({}) is None
    assert extract_subagent_binding_from_post_tool({"toolCall": {"args": {}}, "toolResult": {"id": "c1"}}) is None
    assert extract_subagent_binding_from_post_tool({"toolCall": {"args": {"TypeName": "coder"}}, "toolResult": ""}) is None


def test_real_antigravity_post_tool_response_fixes_swapped_parallel_reviewers(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    root_id = "d3e21f2d-61df-4334-b4e4-0c0fff0d8f73"
    spec_id = "c44da0e5-0df6-468e-bd34-52ebbe2aadfe"
    sec_id = "8926045f-0b73-4120-b61e-1ed2dc24c838"

    dispatch_hook_event("session-start", {"conversationId": root_id, "workspacePaths": [ws], "lastUserInput": "revisão paralela"})
    # Ordem de spawn FIFO: 1) spec-reviewer, 2) security-reviewer.
    assert dispatch_hook_event("pre-tool", _spawn_pre_tool(root_id, ws, "spec-reviewer"))["decision"] == "allow"
    assert dispatch_hook_event("pre-tool", _spawn_pre_tool(root_id, ws, "security-reviewer"))["decision"] == "allow"

    # Corrida real: security-reviewer acorda primeiro e consome o slot de spec-reviewer, invertendo ambos.
    dispatch_hook_event("session-start", {"conversationId": sec_id, "workspacePaths": [ws]})
    dispatch_hook_event("session-start", {"conversationId": spec_id, "workspacePaths": [ws]})
    store = PresenceStoreAdapter()
    assert store.get_session_identity(sec_id) == (root_id, "spec-reviewer")
    assert store.get_session_identity(spec_id) == (root_id, "security-reviewer")

    # Formato real do Antigravity com tool_input/tool_response (string contendo JSON embarcado) e subagent_type.
    post_sec = {
        "conversationId": root_id,
        "workspacePaths": [ws],
        "tool_name": "invoke_subagent",
        "tool_input": {"TypeName": "security-reviewer", "Prompt": "auditar segurança"},
        "tool_response": f'Created At: 2026-12-11T10:00:00-03:00\nCreated the following subagent:\n{{\n  "conversationId": "{sec_id}"\n}}',
    }
    post_spec = {
        "conversationId": root_id,
        "workspacePaths": [ws],
        "toolName": "invoke_subagent",
        "toolInput": {"subagent_type": "spec-reviewer"},
        "tool_result": f'Created At: 2026-12-11T10:00:01-03:00\nCreated the following subagent:\n{{\n  "conversationId": "{spec_id}"\n}}',
    }
    dispatch_hook_event("post-tool", post_sec)
    dispatch_hook_event("post-tool", post_spec)

    # Binding direto sobrescreve agent_sessions e tem precedência garantida em get_session_identity.
    assert store.get_session_identity(sec_id) == (root_id, "security-reviewer")
    assert store.get_session_identity(spec_id) == (root_id, "spec-reviewer")
    # Garante também que o parent conversationId nunca é extraído por engano como filho.
    assert extract_subagent_binding_from_post_tool(
        {"conversationId": root_id, "tool_input": {"TypeName": "coder"}, "tool_response": f"parent={root_id}"}
    ) is None
