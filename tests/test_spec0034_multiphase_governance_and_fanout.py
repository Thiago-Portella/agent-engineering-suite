# Role: adapter
"""Testes TDD da Spec 0034: governança multi-fase (draft/spec_id), fan-out limitado, ciclo R2 e README."""

from __future__ import annotations

import ast, asyncio, importlib.util, inspect, json, re
from contextlib import closing
from pathlib import Path
from typing import Any, Callable

import pytest
from hypothesis import given, settings, strategies as st

from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter
from suite.adapters.review_tx_validation_adapter import _check_target_criteria_status, recheck_spec_approval_tx
from suite.adapters.verification_store_adapter import VerificationStoreAdapter
from suite.policies.markdown_link_policy import extract_relative_markdown_links, find_broken_markdown_links
from suite.policies.python_ast_guard import validate_python_ast_guard
from suite.policies.review_evidence_policy import evaluate_project_math_gates
from suite.services.lifecycle_service import _spec_allowed_for_active_binding, dispatch_hook_event
from suite.services.project_db_service import (
    project_init, project_sync_modules, project_upsert_criterion,
    project_upsert_gap, project_upsert_spec, project_upsert_vision,
)
from suite.services.project_gate_service import (
    evaluate_project_stop_gate, read_project_spec_status, validate_and_record_project_review,
)

ROOT_DIR = Path(__file__).resolve().parent.parent
AUDIT_FANOUT_SCRIPT = ROOT_DIR / "skills" / "context-discovery" / "scripts" / "audit_fanout.py"


def _resolve_script_source(script_path: Path) -> str:
    spec = importlib.util.find_spec(script_path.stem)
    if spec is not None and spec.origin and Path(spec.origin).is_file():
        return Path(spec.origin).read_text(encoding="utf-8")
    return script_path.read_text(encoding="utf-8")


def _exec_audit_fanout(
    args_dict: dict[str, Any], agent_handler: Callable[[str, dict[str, Any]], Any],
) -> tuple[dict[str, Any], list[int], list[dict[str, Any]], list[str]]:
    src = _resolve_script_source(AUDIT_FANOUT_SCRIPT)
    batch_sizes, agent_calls, printed = [], [], []

    def fake_phase(name: str) -> None:
        assert isinstance(name, str) and name.strip()

    async def fake_parallel(items: list[Any], fn: Callable[[Any], Any]) -> list[Any]:
        batch_sizes.append(len(items))
        return list(await asyncio.gather(*(fn(item) for item in items)))

    async def fake_agent(
        prompt: str | None = None, schema: dict[str, Any] | None = None, role: str | None = None,
        type_name: str = "self", workspace: str = "inherit", model: str | None = None,
    ) -> Any:
        kw = {"schema": schema, "role": role, "type_name": type_name, "workspace": workspace, "model": model}
        agent_calls.append({"prompt": prompt or "", **kw})
        out = agent_handler(prompt or "", kw)
        return await out if inspect.isawaitable(out) else out

    code = compile(src, str(AUDIT_FANOUT_SCRIPT), "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
    ns: dict[str, Any] = {
        "__name__": "__workflow__", "__file__": str(AUDIT_FANOUT_SCRIPT),
        "agent": fake_agent, "parallel": fake_parallel, "phase": fake_phase,
        "log": lambda *p: None, "print": lambda *p: printed.append(" ".join(str(x) for x in p)),
        "args": args_dict, "WORKSPACES": ["/ws"],
    }
    maybe_coro = eval(code, ns)
    if inspect.iscoroutine(maybe_coro):
        asyncio.run(maybe_coro)
    return ns, batch_sizes, agent_calls, printed


def _load_resolve_max_concurrency() -> Callable[[Any], int]:
    src = _resolve_script_source(AUDIT_FANOUT_SCRIPT)
    tree = ast.parse(src, filename=str(AUDIT_FANOUT_SCRIPT))
    defs = [n for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom, ast.Assign, ast.AnnAssign, ast.FunctionDef))]
    ns: dict[str, Any] = {}
    exec(compile(ast.Module(body=defs[:8], type_ignores=[]), str(AUDIT_FANOUT_SCRIPT), "exec"), ns)
    fn = ns["_resolve_max_concurrency"]
    assert callable(fn)
    return fn


_RESOLVE_MAX_CONCURRENCY = _load_resolve_max_concurrency()


def _seed_multiphase_workspace(ws: Path) -> tuple[dict[str, Any], list[dict[str, str]]]:
    (ws / "src").mkdir(parents=True)
    (ws / "tests").mkdir(parents=True)
    (ws / "src" / "app.py").write_text(
        "# Role: policy\ndef produce_token(raw: str) -> str:\n    return raw.strip().lower()\n\n"
        "def consume_token(raw: str) -> bool:\n    return len(produce_token(raw)) > 0\n",
        encoding="utf-8",
    )
    (ws / "tests" / "test_app.py").write_text(
        "# Role: adapter\ndef test_consume_token() -> None:\n    assert len('abc'.strip()) == 3\n",
        encoding="utf-8",
    )
    assert project_init(str(ws), name="multi-phase", stack="python", verify_cmd="pytest")["ok"] is True
    project_sync_modules(str(ws))
    project_upsert_vision(str(ws), item_id="v-a", milestone="M1", domain="auth", title="Auth", status="planned")
    project_upsert_vision(str(ws), item_id="v-b", milestone="M2", domain="billing", title="Billing", status="planned")
    project_upsert_spec(str(ws), spec_id="sp-a", title="Spec A", domain_scope="auth", vision_item_ids=["v-a"], rejected_alternatives=["Abordagem A rejeitada"], status="active")
    project_upsert_criterion(str(ws), criterion_id="a-c1", spec_id="sp-a", given_when_then="Given token When valid Then accepted", status="verified_e2e", entry_point="src/app.py:consume_token", e2e_evidence="pytest tests/test_app.py OK", vision_item_id="v-a")
    project_upsert_spec(str(ws), spec_id="sp-b", title="Spec B incompleta", domain_scope="", vision_item_ids=[], rejected_alternatives=[], status="active")
    project_upsert_criterion(str(ws), criterion_id="b-c1", spec_id="sp-b", given_when_then="Given fatura When pendente Then bloqueia", status="pending")
    project_upsert_gap(str(ws), gap_id="gap-b", spec_id="sp-b", title="Lacuna exclusiva de sp-b", detail="Falta consumidor de billing", blocking=True, status="open")
    evidence = {
        "reachability": ["src/app.py:produce_token -> src/app.py:consume_token"],
        "orphans_checked": True,
        "vision_alignment": "v-a coberto integralmente em sp-a",
        "e2e_evidence": "pytest tests/test_app.py passou em 0.1s",
    }
    verifications = [
        {"kind": "criterion", "target_id": "a-c1", "outcome": "fulfilled_full", "writer_ref": "src/app.py:2-3", "consumer_ref": "src/app.py:5-6", "test_ref": "tests/test_app.py:2-3", "notes": "Fluxo completo verificado de ponta a ponta"},
        {"kind": "vision", "target_id": "v-a", "outcome": "fulfilled_full", "writer_ref": "src/app.py:2-3", "consumer_ref": "src/app.py:5-6", "test_ref": "tests/test_app.py:2-3", "notes": "Item de visao v-a atendido no modulo auth"},
    ]
    return evidence, verifications


def test_c1_math_gates_target_spec_isolation_and_global_gaps() -> None:
    specs = [
        {"id": "sp-a", "status": "active", "scope_kind": "user_facing", "rejected_alternatives": ["Alt A"]},
        {"id": "sp-b", "status": "active", "scope_kind": "user_facing", "rejected_alternatives": []},
    ]
    criteria = [
        {"id": "a-c1", "spec_id": "sp-a", "status": "verified_e2e", "entry_point": "app:run", "e2e_evidence": "ok"},
        {"id": "b-c1", "spec_id": "sp-b", "status": "pending", "entry_point": "", "e2e_evidence": ""},
    ]
    gaps: list[Any] = [
        "entrada-invalida-ignorada",
        {"id": "gap-a-closed", "spec_id": "sp-a", "status": "resolved", "blocking": 1},
        {"id": "gap-b", "spec_id": "sp-b", "status": "open", "blocking": 1},
    ]
    links = {"sp-a": {"v-a"}, "sp-b": set()}

    ok_a, errs_a = evaluate_project_math_gates(active_specs=specs, criteria=criteria, open_gaps=gaps, disk_modules={"src/app.py"}, db_modules={"src/app.py"}, spec_vision_links_by_spec=links, target_spec_id="sp-a")
    assert ok_a is True and errs_a == []
    ok_a_trim, errs_a_trim = evaluate_project_math_gates(active_specs=specs, criteria=criteria, open_gaps=gaps, disk_modules={"src/app.py"}, db_modules={"src/app.py"}, spec_vision_links_by_spec=links, target_spec_id=" sp-a ")
    assert ok_a_trim is True and errs_a_trim == []

    ok_all, errs_all = evaluate_project_math_gates(active_specs=specs, criteria=criteria, open_gaps=gaps, disk_modules={"src/app.py"}, db_modules={"src/app.py"}, spec_vision_links_by_spec=links, target_spec_id=None)
    assert ok_all is False and any("gap-b" in e for e in errs_all) and any("b-c1" in e for e in errs_all)

    ok_b, errs_b = evaluate_project_math_gates(active_specs=specs, criteria=criteria, open_gaps=gaps, disk_modules={"src/app.py"}, db_modules={"src/app.py"}, spec_vision_links_by_spec=links, target_spec_id="sp-b")
    assert ok_b is False and any("gap-b" in e for e in errs_b) and any("b-c1" in e for e in errs_b) and any("spec_vision_links" in e for e in errs_b)

    for blocking_gap in (
        {"id": "gap-a", "spec_id": "sp-a", "status": "open", "blocking": 1},
        {"id": "gap-global-none", "spec_id": None, "status": "open", "blocking": True},
        {"id": "gap-global-empty", "spec_id": "", "status": "open", "blocking": 1},
    ):
        ok_blk, errs_blk = evaluate_project_math_gates(active_specs=specs, criteria=criteria, open_gaps=[*gaps, blocking_gap], disk_modules={"src/app.py"}, db_modules={"src/app.py"}, spec_vision_links_by_spec=links, target_spec_id="sp-a")
        assert ok_blk is False and any(blocking_gap["id"] in e for e in errs_blk)

    bad_a_criteria = [{"id": "a-c1", "spec_id": "sp-a", "status": "pending", "entry_point": "", "e2e_evidence": ""}]
    ok_pend_a, errs_pend_a = evaluate_project_math_gates(active_specs=specs, criteria=bad_a_criteria, open_gaps=[], disk_modules=set(), db_modules=set(), spec_vision_links_by_spec=links, target_spec_id="sp-a")
    assert ok_pend_a is False and any("a-c1" in e for e in errs_pend_a)


def test_c1_e2e_multiphase_review_tx_recheck_and_stop_gate_isolation(tmp_path: Path) -> None:
    ws = tmp_path / "ws_multi"
    evidence, verifications = _seed_multiphase_workspace(ws)

    ok_amb, msg_amb, meta_amb = validate_and_record_project_review(workspace=str(ws), spec_id=None, files_digest="a" * 64, reviewer_role="spec-reviewer", reviewer_conv_id="rev-amb", verdict="APPROVED", evidence=evidence, gaps=None, summary="amb", verifications=verifications)
    assert ok_amb is False and "múltiplas specs ativas" in msg_amb.lower()
    assert meta_amb.get("verification_failures") == [msg_amb]

    ok_a, msg_a, meta_a = validate_and_record_project_review(workspace=str(ws), spec_id="sp-a", files_digest="a" * 64, reviewer_role="spec-reviewer", reviewer_conv_id="rev-a", verdict="APPROVED", evidence=evidence, gaps=None, summary="sp-a ok", verifications=verifications)
    assert ok_a is True and msg_a == "OK"
    assert meta_a["project_store"] is True and meta_a["verifications_recorded"] == 2

    assert evaluate_project_stop_gate(str(ws), active_spec_id="sp-a") == (True, [])
    ok_stop_b, errs_stop_b = evaluate_project_stop_gate(str(ws), active_spec_id="sp-b")
    assert ok_stop_b is False and any("gap-b" in e or "b-c1" in e for e in errs_stop_b)
    ok_stop_all, errs_stop_all = evaluate_project_stop_gate(str(ws), active_spec_id=None)
    assert ok_stop_all is False and any("b-c1" in e for e in errs_stop_all)

    with closing(ProjectDbCoreAdapter.connect_rw(ws)) as conn:
        recheck_spec_approval_tx(conn, "sp-a", verified_rows=verifications, incoming_gaps=None)
        conn.execute("UPDATE specs SET domain_scope = '' WHERE id = 'sp-a';")
        with pytest.raises(ValueError, match="domain_scope"):
            recheck_spec_approval_tx(conn, "sp-a", verified_rows=verifications, incoming_gaps=None)
        conn.execute("UPDATE specs SET domain_scope = 'auth' WHERE id = 'sp-a';")
        conn.commit()

    project_upsert_gap(str(ws), gap_id="gap-global", spec_id=None, title="Lacuna global", detail="Bloqueio geral", blocking=True, status="open")
    ok_g_rev, msg_g_rev, meta_g_rev = validate_and_record_project_review(workspace=str(ws), spec_id="sp-a", files_digest="b" * 64, reviewer_role="spec-reviewer", reviewer_conv_id="rev-g", verdict="APPROVED", evidence=evidence, gaps=None, summary="blocked", verifications=verifications)
    assert ok_g_rev is False and "gap-global" in msg_g_rev and meta_g_rev.get("math_failures")
    ok_g_stop, errs_g_stop = evaluate_project_stop_gate(str(ws), active_spec_id="sp-a")
    assert ok_g_stop is False and any("gap-global" in e for e in errs_g_stop)
    with closing(ProjectDbCoreAdapter.connect_ro(ws)) as conn:
        with pytest.raises(ValueError, match="gap-global"):
            recheck_spec_approval_tx(conn, "sp-a", verified_rows=verifications, incoming_gaps=None)

    integrity = ProjectDbCoreAdapter.check_integrity(ws)
    assert integrity["ok"] is True and integrity["foreign_key_check"] == []


def test_c1_e2e_draft_backlog_stop_gate_and_single_active_incoming_gap(tmp_path: Path) -> None:
    ws = tmp_path / "ws_draft"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "app.py").write_text("# Role: policy\ndef calc() -> int:\n    return 1\n", encoding="utf-8")
    assert project_init(str(ws), name="draft-proj", stack="python", verify_cmd="pytest")["ok"] is True
    project_sync_modules(str(ws))
    project_upsert_spec(str(ws), spec_id="0001-done", title="Done", status="completed")
    project_upsert_spec(str(ws), spec_id="0003-arch", title="Arch", status="archived")

    ev = {"reachability": ["src/app.py:calc -> cli"], "orphans_checked": True, "vision_alignment": "no_vision_doc", "e2e_evidence": "pytest tests/test_app.py OK"}
    ok_clean, msg_clean, _ = validate_and_record_project_review(workspace=str(ws), spec_id=None, files_digest="c" * 64, reviewer_role="spec-reviewer", reviewer_conv_id="rev-clean", verdict="APPROVED", evidence=ev, gaps=None, summary="ok", verifications=None)
    assert ok_clean is True and msg_clean == "OK"

    project_upsert_spec(str(ws), spec_id="0002-draft", title="Backlog Draft", status="draft")
    project_upsert_criterion(str(ws), criterion_id="d-c1", spec_id="0002-draft", given_when_then="G W T", status="pending")
    with closing(ProjectDbCoreAdapter.connect_rw(ws)) as conn:
        conn.execute("INSERT INTO specs (id, title, status, updated_at) VALUES ('0004-paused', 'Paused', 'paused', '2026-01-01T00:00:00Z');")
        conn.commit()
    ProjectDbCoreAdapter.export_deterministic_sql(ws)

    assert evaluate_project_stop_gate(str(ws), active_spec_id=None) == (True, [])
    assert evaluate_project_stop_gate(str(ws), active_spec_id="0001-done") == (True, [])
    assert evaluate_project_stop_gate(str(ws), active_spec_id="0003-arch") == (True, [])
    ok_ed, errs_ed = evaluate_project_stop_gate(str(ws), active_spec_id="0002-draft")
    assert ok_ed is False and any("0002-draft" in e and "rascunho" in e and "status='draft'" in e for e in errs_ed)
    ok_ep, errs_ep = evaluate_project_stop_gate(str(ws), active_spec_id="0004-paused")
    assert ok_ep is False and any("0004-paused" in e and "não está ativa" in e and "status='paused'" in e for e in errs_ep)
    ok_em, errs_em = evaluate_project_stop_gate(str(ws), active_spec_id="9999-missing")
    assert ok_em is False and any("9999-missing" in e and "não encontrada" in e for e in errs_em)

    ok_rd, msg_rd, meta_rd = validate_and_record_project_review(workspace=str(ws), spec_id="0002-draft", files_digest="c" * 64, reviewer_role="spec-reviewer", reviewer_conv_id="rev-d", verdict="APPROVED", evidence=ev, gaps=None, summary="no", verifications=None)
    assert ok_rd is False and "rascunho" in msg_rd.lower() and meta_rd.get("verification_failures")
    ok_rn, msg_rn, meta_rn = validate_and_record_project_review(workspace=str(ws), spec_id=None, files_digest="c" * 64, reviewer_role="spec-reviewer", reviewer_conv_id="rev-n", verdict="APPROVED", evidence=ev, gaps=None, summary="no", verifications=None)
    assert ok_rn is False and "rascunho" in msg_rn.lower() and meta_rn.get("verification_failures")

    # Single active spec without explicit spec_id: incoming gap inherits target_spec_id.
    ws_one = tmp_path / "ws_one"
    ev_one, ver_one = _seed_multiphase_workspace(ws_one)
    project_upsert_spec(str(ws_one), spec_id="sp-b", title="Spec B draft", status="draft")
    ok_inc, msg_inc, _ = validate_and_record_project_review(workspace=str(ws_one), spec_id=None, files_digest="d" * 64, reviewer_role="spec-reviewer", reviewer_conv_id="rev-inc", verdict="APPROVED", evidence=ev_one, gaps=[{"gap_id": "gap-in-a", "title": "Bloqueio", "detail": "Novo", "blocking": True, "status": "open"}], summary="blk", verifications=ver_one)
    assert ok_inc is False and "gap-in-a" in msg_inc
    project_upsert_spec(str(ws_one), spec_id="sp-a", title="Spec A", scope_kind="foundation_scope", domain_scope="auth", vision_item_ids=["v-a"], rejected_alternatives=["Alt A"], status="active")
    project_upsert_criterion(str(ws_one), criterion_id="a-c1", spec_id="sp-a", status="foundation_deferred")
    ok_def, msg_def, _ = validate_and_record_project_review(workspace=str(ws_one), spec_id=None, files_digest="e" * 64, reviewer_role="spec-reviewer", reviewer_conv_id="rev-def", verdict="APPROVED", evidence={**ev_one, "e2e_evidence": "foundation_scope"}, gaps=[{"gap_id": "gap-def-a", "title": "Adiado", "detail": "Deferred a-c1", "blocking": False, "status": "open"}], summary="deferred ok", verifications=ver_one)
    assert ok_def is True and msg_def == "OK"


def test_c1_r2_toctou_draft_spec_status_and_pre_tool_lifecycle_binding(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws, no_store = tmp_path / "ws_r2", tmp_path / "plain_no_store"
    no_store.mkdir()
    ev, ver = _seed_multiphase_workspace(ws)
    project_upsert_spec(str(ws), spec_id="sp-b", title="Spec B draft", status="draft")
    ok_a, _, _ = validate_and_record_project_review(workspace=str(ws), spec_id="sp-a", files_digest="f" * 64, reviewer_role="spec-reviewer", reviewer_conv_id="rev-r2", verdict="APPROVED", evidence=ev, gaps=None, summary="ok", verifications=ver)
    assert ok_a is True

    # _check_target_criteria_status isola target_spec_id em spec nao-ativa; recheck_spec_approval_tx bloqueia draft sob TOCTOU (0 ativas).
    done_row = {"id": "sp-done", "status": "completed", "scope_kind": "user_facing", "rejected_alternatives": ["Alt"]}
    done_crit = [{"id": "d1", "spec_id": "sp-done", "status": "verified_e2e", "entry_point": "a:b", "e2e_evidence": "ok"}]
    other_gap = [{"id": "gap-other", "spec_id": "sp-other", "status": "open", "blocking": 1}]
    assert _check_target_criteria_status(done_row, done_crit, other_gap, {"sp-done": {"v1"}}) == []

    ws_toctou = tmp_path / "ws_toctou"
    assert project_init(str(ws_toctou), name="toctou", stack="python", verify_cmd="pytest")["ok"] is True
    project_upsert_spec(str(ws_toctou), spec_id="0002-draft", title="Draft TOCTOU", status="draft")
    with closing(ProjectDbCoreAdapter.connect_ro(ws_toctou)) as conn:
        with pytest.raises(ValueError, match="rascunho.*draft"):
            recheck_spec_approval_tx(conn, "0002-draft", verified_rows=ver, incoming_gaps=None)

    # read_project_spec_status e _spec_allowed_for_active_binding (com/sem store, ativo/draft/ausente/erro).
    assert read_project_spec_status("", "sp-a") == (False, None)
    assert read_project_spec_status(str(ws), "") == (False, None)
    assert read_project_spec_status(str(no_store), "sp-a") == (False, None)
    assert read_project_spec_status(str(ws), "sp-a") == (True, "active")
    assert read_project_spec_status(str(ws), "sp-b") == (True, "draft")
    assert read_project_spec_status(str(ws), "9999-missing") == (True, None)
    assert _spec_allowed_for_active_binding({"workspacePaths": [str(no_store)]}, {}, "sp-any") is True
    assert _spec_allowed_for_active_binding({}, {"workspace": str(ws)}, "sp-a") is True
    assert _spec_allowed_for_active_binding({}, {"workspace": str(ws)}, "sp-b") is False
    with monkeypatch.context() as mp:
        mp.setattr(ProjectDbCoreAdapter, "execute_readonly_query", staticmethod(lambda *_a, **_k: (_ for _ in ()).throw(ValueError("err"))))
        assert read_project_spec_status(str(ws), "sp-a") == (True, None)

    # Ciclo E2E PreToolUse -> Stop gate: draft nao captura; active captura; completed/archived limpa sem deadlock.
    vstore = VerificationStoreAdapter()
    conv, ws_l = "r2-root", [str(ws)]
    dispatch_hook_event("session-start", {"conversationId": conv, "workspacePaths": ws_l, "lastUserInput": "R2"})

    def _mcp_pre(cid: str, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return dispatch_hook_event(
            "pre-tool",
            {"conversationId": cid, "workspacePaths": ws_l, "toolCall": {"name": "call_mcp_tool", "args": {"ServerName": "agent-engineering-suite", "ToolName": tool, "Arguments": arguments}}},
        )

    for tool, args in (
        ("project_upsert_spec", {"spec_id": "sp-b", "status": "draft"}),
        ("project_upsert_spec", {"spec_id": "sp-b"}),
        ("project_upsert_criterion", {"spec_id": "sp-b", "criterion_id": "b-c1"}),
        ("project_upsert_gap", {"spec_id": "sp-b", "gap_id": "gap-b"}),
    ):
        assert _mcp_pre(conv, tool, args)["decision"] == "allow"
        assert vstore.get_tree_state(conv)["active_spec_id"] == ""
    assert dispatch_hook_event("stop", {"conversationId": conv, "workspacePaths": ws_l, "terminationReason": "NO_TOOL_CALL", "fullyIdle": True}) == {"decision": "allow"}

    assert _mcp_pre(conv, "project_upsert_spec", {"spec_id": "sp-a", "status": "active"})["decision"] == "allow"
    assert vstore.get_tree_state(conv)["active_spec_id"] == "sp-a"
    assert _mcp_pre(conv, "project_upsert_criterion", {"spec_id": "sp-b", "criterion_id": "b-c1"})["decision"] == "allow"
    assert vstore.get_tree_state(conv)["active_spec_id"] == "sp-a"
    assert _mcp_pre(conv, "project_upsert_spec", {"spec_id": "sp-other", "status": "completed"})["decision"] == "allow"
    assert vstore.get_tree_state(conv)["active_spec_id"] == "sp-a"

    # Limpeza via subagente filho vinculado à raiz (exercita tree_root = root_id or conv_id) e liberação no Stop gate.
    dispatch_hook_event("pre-tool", {"conversationId": conv, "workspacePaths": ws_l, "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "coder"}}})
    dispatch_hook_event("session-start", {"conversationId": "r2-child", "workspacePaths": ws_l, "lastUserInput": ""})
    assert _mcp_pre("r2-child", "project_upsert_spec", {"spec_id": "sp-a", "status": "completed"})["decision"] == "allow"
    assert vstore.get_tree_state(conv)["active_spec_id"] == ""
    assert dispatch_hook_event("stop", {"conversationId": conv, "workspacePaths": ws_l, "terminationReason": "NO_TOOL_CALL", "fullyIdle": True}) == {"decision": "allow"}

    # Re-captura via status omitido (sp-a active no banco) + limpeza por archived + re-captura via criterion ativo.
    assert _mcp_pre(conv, "project_upsert_spec", {"spec_id": "sp-a"})["decision"] == "allow"
    assert vstore.get_tree_state(conv)["active_spec_id"] == "sp-a"
    assert _mcp_pre(conv, "project_upsert_spec", {"spec_id": "sp-a", "status": "archived"})["decision"] == "allow"
    assert vstore.get_tree_state(conv)["active_spec_id"] == ""
    assert _mcp_pre(conv, "project_upsert_criterion", {"spec_id": "sp-a", "criterion_id": "a-c1"})["decision"] == "allow"
    assert vstore.get_tree_state(conv)["active_spec_id"] == "sp-a"


@settings(max_examples=20, deadline=None, database=None)
@given(raw=st.one_of(st.none(), st.integers(min_value=-50, max_value=150), st.booleans(), st.floats(allow_nan=True, allow_infinity=True), st.text(alphabet="0123456789abc ", max_size=6)))
def test_c2_property_resolve_max_concurrency(raw: Any) -> None:
    if raw is None:
        assert _RESOLVE_MAX_CONCURRENCY(raw) == 8
    elif isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
        resolved = _RESOLVE_MAX_CONCURRENCY(raw)
        assert resolved == min(raw, 12) and 1 <= resolved <= 12
    else:
        with pytest.raises(ValueError, match="max_concurrency"):
            _RESOLVE_MAX_CONCURRENCY(raw)


def test_c2_resolve_max_concurrency_exact_boundaries() -> None:
    assert _RESOLVE_MAX_CONCURRENCY(None) == 8
    assert _RESOLVE_MAX_CONCURRENCY(1) == 1
    assert _RESOLVE_MAX_CONCURRENCY(8) == 8
    assert _RESOLVE_MAX_CONCURRENCY(11) == 11
    assert _RESOLVE_MAX_CONCURRENCY(12) == 12
    assert _RESOLVE_MAX_CONCURRENCY(13) == 12
    assert _RESOLVE_MAX_CONCURRENCY(100) == 12
    for invalid in (0, -1, -99, True, False, "8", "", 4.0, float("nan"), float("inf"), float("-inf"), [4]):
        with pytest.raises(ValueError, match="max_concurrency"):
            _RESOLVE_MAX_CONCURRENCY(invalid)


def test_c2_e2e_audit_fanout_chunking_order_and_json_contract() -> None:
    src = AUDIT_FANOUT_SCRIPT.read_text(encoding="utf-8")
    assert validate_python_ast_guard("skills/context-discovery/scripts/audit_fanout.py", src) == []

    def _handler(prompt: str, _kw: dict[str, Any]) -> dict[str, Any]:
        part = next(line.split(":", 1)[1].strip() for line in prompt.splitlines() if line.startswith("Partição atribuída:"))
        return {"has_findings": True, "findings": [{"file": part, "message": f"checked {part}"}]}

    parts_20 = [f"src/mod_{i:02d}.py" for i in range(20)]
    ns20, batches20, calls20, out20 = _exec_audit_fanout({"workspace": "/ws", "goal": "Auditar 20", "partitions": parts_20}, _handler)
    assert batches20 == [8, 8, 4] and len(calls20) == 20
    assert ns20["result"]["max_concurrency"] == 8 and ns20["result"]["partitions_audited"] == 20
    assert [f["file"] for f in ns20["result"]["findings"]] == parts_20
    parsed20 = json.loads(out20[-1])
    assert parsed20["max_concurrency"] == 8 and parsed20["partitions_audited"] == 20

    parts_25 = [f"src/p_{i:02d}.py" for i in range(25)]
    ns25, batches25, calls25, out25 = _exec_audit_fanout({"workspace": "/ws", "goal": "Auditar 25", "partitions": parts_25, "max_concurrency": 50}, _handler)
    assert batches25 == [12, 12, 1] and len(calls25) == 25
    assert ns25["result"]["max_concurrency"] == 12
    assert [f["file"] for f in ns25["result"]["findings"]] == parts_25
    assert json.loads(out25[-1])["max_concurrency"] == 12

    parts_5 = [f"src/s_{i}.py" for i in range(5)]
    ns5, batches5, _, _ = _exec_audit_fanout({"workspace": "/ws", "goal": "Auditar 5", "partitions": parts_5, "max_concurrency": 3}, _handler)
    assert batches5 == [3, 2] and ns5["result"]["max_concurrency"] == 3
    assert [f["file"] for f in ns5["result"]["findings"]] == parts_5

    for bad in (0, -1, True, False, "8", 2.5):
        with pytest.raises(ValueError, match="max_concurrency"):
            _exec_audit_fanout({"workspace": "/ws", "goal": "Bad", "partitions": ["src/a.py"], "max_concurrency": bad}, _handler)


def test_c3_readme_documents_specs_0032_to_0034_catalog_and_zero_broken_links() -> None:
    readme_text = (ROOT_DIR / "README.md").read_text(encoding="utf-8")
    for token in (
        "project_scale_config_adapter", "prod_files_digest", "max_concurrency",
        "status='draft'", "validate_and_record_project_review", "audit_fanout.py",
        "PRESENCE_SCHEMA_VERSION = 5", "skip_approved=True", "10 Agents", "15 Skills", "30 Ferramentas MCP",
    ):
        assert token in readme_text, f"README.md sem mencao esperada: {token}"

    assert len(list((ROOT_DIR / "agents").glob("*.md"))) == 10
    assert len(list((ROOT_DIR / "skills").glob("*/SKILL.md"))) == 15
    assert len(extract_relative_markdown_links(readme_text)) >= 1
    rel_targets = [t.split("#", 1)[0].split("?", 1)[0] for t in re.findall(r"\[[^\]]+\]\(([^)\s]+)\)", readme_text) if not t.startswith(("http://", "https://", "#", "mailto:"))]
    assert len(rel_targets) >= 10
    assert [t for t in rel_targets if not (ROOT_DIR / t).exists()] == []
    existing = {t for t in rel_targets if (ROOT_DIR / t).exists()}
    assert len(existing) == len(set(rel_targets))
    assert find_broken_markdown_links({"README.md": readme_text}, existing) == []
