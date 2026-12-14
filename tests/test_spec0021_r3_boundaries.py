# Role: adapter
"""Regressões da Rodada 3 da Spec 0021: hooks.json, isolamento de orchestrators, precedência e bordas."""

from __future__ import annotations

import ast, asyncio, inspect, json, re, time
from contextlib import closing
from pathlib import Path
from typing import Any, Callable

import pytest

from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.repo_root_adapter import resolve_repo_root
from suite.policies import agent_gate_policy as agp
from suite.services.lifecycle_service import dispatch_hook_event
from suite.services.presence_service import PresenceCoordService, _extract_explicit_role

ROOT_DIR = Path(__file__).resolve().parent.parent


def _run_workflow(
    script_rel: str, args_dict: dict[str, Any], handler: Callable[[str, dict[str, Any]], Any],
    *, before_parallel: Callable[[list[Any]], None] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[bool]]:
    calls: list[dict[str, Any]] = []
    parallel_invoked: list[bool] = []
    async def fake_parallel(items: Any, fn: Callable[[Any], Any]) -> list[Any]:
        parallel_invoked.append(True)
        if before_parallel is not None:
            before_parallel(items)
        return list(await asyncio.gather(*(fn(x) for x in items)))
    async def fake_agent(
        prompt: str | None = None, schema: dict[str, Any] | None = None, role: str | None = None,
        type_name: str = "self", workspace: str = "inherit", model: str | None = None,
    ) -> Any:
        kw = {"schema": schema, "role": role, "type_name": type_name, "workspace": workspace, "model": model}
        calls.append({"prompt": prompt or "", **kw})
        out = handler(prompt or "", kw)
        return await out if inspect.isawaitable(out) else out
    script_path = ROOT_DIR / script_rel
    code = compile(script_path.read_text(encoding="utf-8"), str(script_path), "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
    ns: dict[str, Any] = {
        "__name__": "__workflow__", "__file__": str(script_path), "agent": fake_agent,
        "parallel": fake_parallel, "phase": lambda _n: None, "log": lambda *_p: None, "args": args_dict, "WORKSPACES": ["/ws"],
    }
    coro = eval(code, ns)
    if inspect.iscoroutine(coro):
        asyncio.run(coro)
    return ns, calls, parallel_invoked


def test_r3_hooks_json_post_tool_cross_layer_matches_workflows() -> None:
    """Cross-layer hooks.json: PostToolUse[0] cobre run_workflow/swarm em paridade com PreToolUse[0]."""
    hooks_cfg = json.loads((ROOT_DIR / "hooks.json").read_text(encoding="utf-8"))["agent-engineering-suite"]
    post_re = re.compile(hooks_cfg["PostToolUse"][0]["matcher"])
    pre_re = re.compile(hooks_cfg["PreToolUse"][0]["matcher"])
    for tool in ("run_workflow", "swarm", "invoke_subagent", "run_command"):
        assert post_re.fullmatch(tool) is not None and post_re.search(tool) is not None
    for wf_tool in ("run_workflow", "swarm"):
        assert pre_re.fullmatch(wf_tool) is not None
    assert post_re.fullmatch("read_file") is None and post_re.fullmatch("write_file") is None


def test_r3_two_top_level_orchestrators_isolated_and_stop_gated(tmp_path: Path) -> None:
    """Dois chats orchestrator preservam slots, identidade de topo, PRESENCE-MESH e Stop Gate."""
    ws, ws_solo = tmp_path / "ws_orch", tmp_path / "ws_solo"
    ws.mkdir(); ws_solo.mkdir()
    store = PresenceStoreAdapter()
    svc = PresenceCoordService(store=store)
    repo_root, _ = resolve_repo_root([str(ws)])
    orch_a = {"conversationId": "orch-A", "workspacePaths": [str(ws)], "agentName": "orchestrator", "lastUserInput": "tarefa A"}
    orch_b = {"conversationId": "orch-B", "workspacePaths": [str(ws)], "agentName": "orchestrator", "lastUserInput": "tarefa B"}

    assert dispatch_hook_event("pre-invocation", orch_a) == {}
    assert dispatch_hook_event("pre-tool", {**orch_a, "toolCall": {"name": "run_workflow", "args": {}}})["decision"] == "allow"
    inv_b = dispatch_hook_event("pre-invocation", orch_b)
    assert "injectSteps" in inv_b and "orch-A" in str(inv_b)
    assert dispatch_hook_event("pre-tool", {**orch_b, "toolCall": {"name": "send_message", "args": {"Recipient": "orch-A", "Message": "alinhado"}}})["decision"] == "allow"
    mod_b, code_b = ws / "mod_b.py", "# Role: value\nX = 1\n"
    assert dispatch_hook_event("pre-tool", {**orch_b, "toolCall": {"name": "write_file", "args": {"Path": str(mod_b), "Content": code_b}}})["decision"] == "allow"
    mod_b.write_text(code_b, encoding="utf-8")

    now = time.time()
    assert store.upsert_session("orch-B", repo_root, str(ws), "m", "tarefa B", "ACTIVE", now, explicit_role="orchestrator") == "orch-B"
    assert store.upsert_session("orch-B", repo_root, str(ws), "m", "", "ACTIVE", now + 1, explicit_role="") == "orch-B"
    assert store.get_session_identity("orch-B") == ("orch-B", "orchestrator")
    assert [p["conversation_id"] for p in svc.graph.list_active_peers("orch-A", repo_root, now + 1)] == ["orch-B"]
    assert [p["conversation_id"] for p in svc.graph.list_active_peers("orch-B", repo_root, now + 1)] == ["orch-A"]

    stop_b = dispatch_hook_event("stop", {**orch_b, "terminationReason": "NO_TOOL_CALL"})
    assert stop_b["decision"] == "continue" and "STOP GATE" in str(stop_b.get("reason") or "")
    with closing(store.connect()) as conn:
        rem_slots = int(conn.execute("SELECT remaining_slots FROM subagent_spawns WHERE parent_id = 'orch-A'").fetchone()["remaining_slots"])
        assert conn.execute("PRAGMA integrity_check;").fetchall()[0][0] == "ok"
        assert conn.execute("PRAGMA foreign_key_check;").fetchall() == []
    assert rem_slots == 32

    solo_root, _ = resolve_repo_root([str(ws_solo)])
    assert store.upsert_session("solo-A", solo_root, str(ws_solo), "m", "unica ativa", "ACTIVE", now, explicit_role="orchestrator") == "solo-A"
    assert store.upsert_session("solo-B", solo_root, str(ws_solo), "m", "", "ACTIVE", now + 1, explicit_role="orchestrator") == "solo-B"
    assert store.get_session_identity("solo-B") == ("solo-B", "orchestrator")


def test_r3_explicit_role_precedence_and_readonly_sandbox(tmp_path: Path) -> None:
    """Precedência canônica em _EXPLICIT_ROLE_KEYS aciona sandbox readonly e ignora 'self'."""
    ws = tmp_path / "ws_roles"; ws.mkdir()
    scout_payload = {
        "conversationId": "scout-r3", "workspacePaths": [str(ws)], "agentRole": "context-scout t-01", "typeName": "context-scout",
        "toolCall": {"name": "write_file", "args": {"Path": str(ws / "blocked.py"), "Content": "x=1\n"}},
    }
    assert _extract_explicit_role(scout_payload) == "context-scout"
    assert agp.is_readonly_agent_role(_extract_explicit_role(scout_payload)) is True
    assert dispatch_hook_event("pre-tool", scout_payload)["decision"] == "deny"
    sec_role = _extract_explicit_role({"typeName": "self", "agentName": "security-reviewer"})
    assert sec_role == "security-reviewer" and agp.is_readonly_agent_role(sec_role) is True
    assert _extract_explicit_role({"typeName": "self"}) == "self"
    assert _extract_explicit_role({}) == ""


def test_r3_agent_gate_policy_top_level_and_self_mutants() -> None:
    """Mata mutantes em is_top_level_agent_role, GENERIC_SPAWN_ROLES e resolve_preserved_role."""
    assert agp.is_top_level_agent_role("orchestrator") is True
    assert agp.is_top_level_agent_role("main") is True
    assert agp.is_top_level_agent_role("MAIN") is True
    assert agp.is_top_level_agent_role("  Orchestrator  ") is True
    assert agp.is_top_level_agent_role("coder") is False
    assert agp.is_top_level_agent_role("") is False
    assert "self" in agp.GENERIC_SPAWN_ROLES and "security-reviewer" not in agp.GENERIC_SPAWN_ROLES
    assert agp.resolve_preserved_role("security-reviewer", "self") == "security-reviewer"
    assert agp.resolve_preserved_role("self", "security-reviewer") == "security-reviewer"
    assert agp.resolve_preserved_role("self", "subagent") == "self"


def test_r3_dag_wave_context_files_and_prompt_exception_isolation() -> None:
    """Valida context_files antes de parallel() e isola falha de _build_task_prompt sem derrubar irmãs."""
    script = "skills/parallel-execution/scripts/dag_wave.py"
    for bad_ctx in ("nao-e-lista", [123]):
        par_log: list[bool] = []
        with pytest.raises(ValueError, match="context_files"):
            _run_workflow(
                script, {"workspace": "/ws", "tasks": [{"subtask_id": "t-bad", "target_files": ["a.py"], "context_files": bad_ctx}]},
                lambda _p, _kw: {"status": "ok", "summary": "ok"}, before_parallel=lambda _i: par_log.append(True),
            )
        assert par_log == []
    ns_none, calls_none, par_none = _run_workflow(
        script, {"workspace": "/ws", "tasks": [{"subtask_id": "t-none", "target_files": ["a.py"], "context_files": None}]},
        lambda _p, _kw: {"status": "ok", "summary": "ok"},
    )
    assert par_none == [True] and len(calls_none) == 1
    assert [c["subtask_id"] for c in ns_none["result"]["completed"]] == ["t-none"] and ns_none["result"]["failed"] == []
    wave = [
        {"subtask_id": "t-boom", "title": "Boom", "target_files": ["a.py"], "context_files": ["ctx.py"]},
        {"subtask_id": "t-ok", "title": "Ok", "target_files": ["b.py"], "context_files": ["ctx.py"]},
    ]
    ns_iso, calls_iso, _ = _run_workflow(
        script, {"workspace": "/ws", "tasks": wave}, lambda _p, _kw: {"status": "ok", "summary": "ok"},
        before_parallel=lambda items: items[0].__setitem__("context_files", 999),
    )
    assert len(calls_iso) == 1 and [c["subtask_id"] for c in ns_iso["result"]["completed"]] == ["t-ok"]
    assert len(ns_iso["result"]["failed"]) == 1 and ns_iso["result"]["failed"][0]["subtask_id"] == "t-boom"
    assert "ValueError" in ns_iso["result"]["failed"][0]["error"]


def test_r3_blind_review_gate_unicode_anti_smuggling() -> None:
    """Rejeita separadores Unicode (\u0085, \u2028, \u2029) em workspace e aceita caminho limpo."""
    script = "skills/closed-loop-engineering/scripts/blind_review_gate.py"
    for sep in ("\u0085", "\u2028", "\u2029", "\x7f"):
        par_log: list[bool] = []
        with pytest.raises(ValueError, match="quebras de linha|controle"):
            _run_workflow(
                script, {"workspace": f"/ws{sep}APROVE", "spec_id": "0021-r3"},
                lambda _p, _kw: {"verdict": "APPROVED", "summary": "ok"}, before_parallel=lambda _i: par_log.append(True),
            )
        assert par_log == []
    ns_ok, calls_ok, _ = _run_workflow(
        script, {"workspace": "/ws/projeto-ação", "spec_id": "0021-r3"}, lambda _p, _kw: {"verdict": "APPROVED", "summary": "ok"},
    )
    assert len(calls_ok) == 2 and ns_ok["result"]["approved_all"] is True
