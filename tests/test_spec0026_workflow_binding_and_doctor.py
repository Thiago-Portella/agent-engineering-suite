# Role: adapter
"""Testes TDD da Spec 0026 (Parte 2): workflow child-binding, background launch, doctor e catálogo 10/15/30."""

from __future__ import annotations

import json, re, sqlite3, time
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings, strategies as st

from suite.adapters import gate_telemetry_adapter as gta
from suite.adapters.plugin_data_paths import updater_log_path
from suite.adapters.presence_store_adapter import PRESENCE_SCHEMA_VERSION, PresenceStoreAdapter
from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter
from suite.adapters.repo_root_adapter import read_git_ref_fast, resolve_repo_root
from suite.policies.agent_gate_policy import is_background_workflow_launch, is_workflow_child_payload
from suite.policies.checkpoint_policy import AUTO_SESSION_LABEL
from suite.policies.efficacy_telemetry_policy import STATIC_AND_RIGOR_RULE_CODES, summarize_efficacy_telemetry
from suite.policies.gate_telemetry_policy import classify_gate_block
from suite.policies.hook_response_policy import extract_injected_messages
from suite.policies.mcp_tools_catalog import TOOLS_CATALOG
from suite.policies.project_schema_ddl import PROJECT_SCHEMA_SQL
from suite.services.lifecycle_service import dispatch_hook_event
from suite.services.presence_service import PresenceCoordService
from suite.services.project_db_service import project_init
from suite.services.workspace_doctor_service import workspace_doctor

REPO_ROOT = Path(__file__).resolve().parent.parent
_FINISH_SUFFIX = "When you are done, call the finish tool with your result."


def _assert_sqlite_ok(conn: Any) -> None:
    assert [r[0] for r in conn.execute("PRAGMA integrity_check;").fetchall()] == ["ok"]
    assert conn.execute("PRAGMA foreign_key_check;").fetchall() == []


def test_agent_gate_policy_background_workflow_launch_detection() -> None:
    """0026-c4: detecta launch background de run_workflow/swarm em banners, sub-envelopes seguros e blocos MCP."""
    for positive in (
        {"toolResult": "Workflow is running as a background task."},
        {"tool_result": "Started BACKGROUND TASK WITH TASK ID wf-42"},
        {"toolResponse": {"status": "running"}},
        {"tool_response": {"status": " BACKGROUND "}},
        {"output": {"task": {"status": "queued"}}},
        {"toolCall": {"result": {"async": True}}},
        {"tool_call": {"text": "running as a background task"}},
        {"async": True},
        {"background": True},
        {"result": {"background": True}},
        {"toolResult": {"content": [{"type": "text", "text": "Running as a background task with task ID wf-7"}]}},
    ):
        assert is_background_workflow_launch(positive) is True, f"Esperado True: {positive}"

    # Contrato seguro de sub-envelopes (_WF_SUB_ENVELOPE_KEYS): depth=1/2 -> True; depth=3 e chaves de domínio -> False
    assert is_background_workflow_launch({"toolResult": {"workflow": {"task": {"status": "running"}}}}) is True
    assert is_background_workflow_launch({"toolResult": {"workflow": {"task": {"result": {"status": "running"}}}}}) is False
    assert is_background_workflow_launch({"output": [{"nested": {"status": "queued"}}]}) is False

    for negative in (
        {},
        {"toolResult": "Workflow completed synchronously."},
        {"toolResult": {"content": "Workflow completed synchronously."}},
        {"toolResult": {"content": [{"type": "text", "text": "Workflow completed synchronously."}]}},
        {"toolResponse": {"status": "completed", "async": False, "background": "true"}},
        {"toolResult": None},
        {"toolResult": 123},
        {"otherKey": "running as a background task"},
    ):
        assert is_background_workflow_launch(negative) is False, f"Esperado False: {negative}"
    assert is_background_workflow_launch(None) is False  # type: ignore[arg-type] -- valida guarda defensiva


def test_agent_gate_policy_workflow_child_payload_detection() -> None:
    """0026-c4: identifica filho de workflow por metadado explícito ou sufixo estrito de finish tool."""
    for positive in (
        {"workflowId": "wf-1"},
        {"workflow_id": "wf-2"},
        {"parentConversationId": "parent-1"},
        {"parent_conversation_id": "parent-2"},
        {"isWorkflowAgent": True},
        {"is_workflow_agent": True},
        {"lastUserInput": f"Execute a subtarefa.\n{_FINISH_SUFFIX}"},
        {"lastUserInput": f"<USER_REQUEST>Execute.\n{_FINISH_SUFFIX}</USER_REQUEST>"},
        {"lastUserInput": f"<USER_REQUEST>Execute.\n{_FINISH_SUFFIX}\n<ADDITIONAL_METADATA>meta</ADDITIONAL_METADATA></USER_REQUEST>"},
        {"lastUserInput": f"<USER_REQUEST>Execute.\n{_FINISH_SUFFIX}</USER_REQUEST>\n<ADDITIONAL_METADATA>x</ADDITIONAL_METADATA>"},
    ):
        assert is_workflow_child_payload(positive) is True, f"Esperado True: {positive}"

    for negative in (
        {},
        {"workflowId": "   ", "isWorkflowAgent": False, "is_workflow_agent": "true"},
        {"lastUserInput": "Prompt humano comum pedindo refatoração."},
        {"lastUserInput": f"{_FINISH_SUFFIX} texto extra depois do sufixo"},
        {"lastUserInput": f"{_FINISH_SUFFIX}<ADDITIONAL_METADATA>a</ADDITIONAL_METADATA></ADDITIONAL_METADATA>"},
        {"lastUserInput": "Sem tag de abertura</ADDITIONAL_METADATA>"},
    ):
        assert is_workflow_child_payload(negative) is False, f"Esperado False: {negative}"
    assert is_workflow_child_payload(None) is False  # type: ignore[arg-type] -- valida guarda defensiva


@settings(max_examples=20, deadline=None)
@given(
    prompt=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789 \n.,:_-", max_size=40),
    wrap_req=st.booleans(),
    add_meta=st.booleans(),
    meta_body=st.text(alphabet="abc123 :=\n", max_size=16),
)
def test_property_is_workflow_child_payload_strict_invariants(prompt: str, wrap_req: bool, add_meta: bool, meta_body: str) -> None:
    """0026-c4 (propriedade): prompt humano sem sufixo estrito nunca dá falso positivo; com sufixo estrito sempre dá True."""
    assert is_workflow_child_payload({"lastUserInput": prompt}) is False
    assert is_workflow_child_payload({"lastUserInput": f"{prompt}\n{_FINISH_SUFFIX} trailing"}) is False
    full = f"{prompt}\n{_FINISH_SUFFIX}"
    if wrap_req:
        full = f"<USER_REQUEST>{full}</USER_REQUEST>"
    if add_meta:
        full = f"{full}\n<ADDITIONAL_METADATA>{meta_body}</ADDITIONAL_METADATA>"
    assert is_workflow_child_payload({"lastUserInput": full}) is True


def test_workflow_background_launch_preserves_spawns_and_async_wait_and_sync_clears(
    tmp_path: Path, isolated_plugin_data: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """0026-c4 E2E: launch background mantém subagent_spawns e async_wait; launch síncrono limpa; mata mutante And->Or."""
    assert isolated_plugin_data.is_dir()
    ws = tmp_path / "ws_wf_bg"
    ws.mkdir()
    parent_id = "orch-bg-1"
    base_parent = {"conversationId": parent_id, "workspacePaths": [str(ws)], "lastUserInput": "Rodar workflow paralelo"}

    start_res = dispatch_hook_event("session-start", base_parent)
    assert set(start_res.keys()) <= {"injectSteps"} and "systemMessage" not in start_res
    assert "[PRESENCE-MESH]" not in "\n".join(extract_injected_messages(start_res))
    assert dispatch_hook_event("pre-tool", {**base_parent, "toolCall": {"name": "run_workflow", "args": {}}})["decision"] == "allow"

    store = PresenceStoreAdapter()
    with closing(store.connect()) as conn:
        sp = conn.execute("SELECT remaining_slots FROM subagent_spawns WHERE parent_id = ?;", (parent_id,)).fetchone()
        vt = conn.execute("SELECT async_wait_ts FROM verification_trees WHERE root_session_id = ?;", (parent_id,)).fetchone()
    assert sp is not None and int(sp["remaining_slots"]) >= 32 and vt is not None and float(vt["async_wait_ts"]) > 0.0

    # PostToolUse com marcador background NÃO limpa subagent_spawns nem desarma async_wait
    bg_post = {**base_parent, "toolCall": {"name": "run_workflow", "args": {}}, "toolResult": "Running as a background task with task ID wf-99"}
    assert dispatch_hook_event("post-tool", bg_post) == {}
    with closing(store.connect()) as conn:
        sp_bg = conn.execute("SELECT remaining_slots FROM subagent_spawns WHERE parent_id = ?;", (parent_id,)).fetchone()
        vt_bg = conn.execute("SELECT async_wait_ts FROM verification_trees WHERE root_session_id = ?;", (parent_id,)).fetchone()
    assert sp_bg is not None and int(sp_bg["remaining_slots"]) >= 32 and vt_bg is not None and float(vt_bg["async_wait_ts"]) > 0.0

    # PresenceCoordService.on_post_tool_use direto em background vs parent_id vazio
    svc = PresenceCoordService(store=store)
    assert svc.on_post_tool_use(bg_post) == {"cleared_workflow_spawns": 0, "background_workflow": True}
    assert svc.on_post_tool_use({"toolCall": {"name": "run_workflow", "args": {}}}) == {}

    # Casos divergentes (sem pending_spawn) para matar mutante `not post_res.get("background_workflow") and not is_background_workflow_launch(payload)` (And -> Or)
    with closing(store.connect()) as conn:
        conn.execute("DELETE FROM subagent_spawns WHERE parent_id = ?;", (parent_id,))
    orig_on_post = PresenceCoordService.on_post_tool_use
    sync_post = {**base_parent, "toolCall": {"name": "run_workflow", "args": {}}, "toolResult": "completed ok"}
    monkeypatch.setattr(PresenceCoordService, "on_post_tool_use", lambda _self, _p: {"cleared_workflow_spawns": 0, "background_workflow": True})
    assert dispatch_hook_event("post-tool", sync_post) == {}
    with closing(store.connect()) as conn:
        assert float(conn.execute("SELECT async_wait_ts FROM verification_trees WHERE root_session_id = ?;", (parent_id,)).fetchone()["async_wait_ts"]) > 0.0

    monkeypatch.setattr(PresenceCoordService, "on_post_tool_use", lambda _self, _p: {"cleared_workflow_spawns": 0})
    assert dispatch_hook_event("post-tool", bg_post) == {}
    with closing(store.connect()) as conn:
        assert float(conn.execute("SELECT async_wait_ts FROM verification_trees WHERE root_session_id = ?;", (parent_id,)).fetchone()["async_wait_ts"]) > 0.0

    # Restaura on_post_tool_use real + re-popula spawn: PostToolUse síncrono limpa subagent_spawns e desarma async_wait
    monkeypatch.setattr(PresenceCoordService, "on_post_tool_use", orig_on_post)
    assert dispatch_hook_event("pre-tool", {**base_parent, "toolCall": {"name": "run_workflow", "args": {}}})["decision"] == "allow"
    assert dispatch_hook_event("post-tool", sync_post) == {}
    with closing(store.connect()) as conn:
        assert conn.execute("SELECT COUNT(*) FROM subagent_spawns WHERE parent_id = ?;", (parent_id,)).fetchone()[0] == 0
        assert float(conn.execute("SELECT async_wait_ts FROM verification_trees WHERE root_session_id = ?;", (parent_id,)).fetchone()["async_wait_ts"]) == 0.0
        _assert_sqlite_ok(conn)


def test_workflow_child_binding_isolation_typed_slots_late_update_and_schema_v4(
    tmp_path: Path, isolated_plugin_data: Path,
) -> None:
    """0026-c4 E2E: filhos vinculam ao pai sem falso peer e sem consumir slots tipados; chat humano e orchestrator isolados."""
    assert isolated_plugin_data.is_dir() and PRESENCE_SCHEMA_VERSION == 4
    ws = tmp_path / "ws_wf_bind"
    ws.mkdir()
    store = PresenceStoreAdapter()
    parent_id = "orch-root"
    p_payload = {"conversationId": parent_id, "workspacePaths": [str(ws)], "agentRole": "orchestrator", "lastUserInput": "Orquestrar onda"}
    dispatch_hook_event("session-start", p_payload)
    assert dispatch_hook_event("pre-tool", {**p_payload, "toolCall": {"name": "run_workflow", "args": {}}})["decision"] == "allow"
    assert dispatch_hook_event("pre-tool", {**p_payload, "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "spec-reviewer"}}})["decision"] == "allow"

    # Filho de workflow com sufixo finish vincula-se ao pai sem [PRESENCE-MESH] e sem tocar slot tipado spec-reviewer
    child_payload = {"conversationId": "wf-child-1", "workspacePaths": [str(ws)], "lastUserInput": f"Executar subtarefa t-1.\n{_FINISH_SUFFIX}"}
    child_res = dispatch_hook_event("session-start", child_payload)
    assert "[PRESENCE-MESH]" not in json.dumps(child_res, ensure_ascii=False)
    assert store.get_session_identity("wf-child-1") == (parent_id, "subagent")
    with closing(store.connect()) as conn:
        typed = conn.execute("SELECT remaining_slots FROM subagent_spawns WHERE parent_id = ? AND agent_role = 'spec-reviewer';", (parent_id,)).fetchone()
        generic = conn.execute("SELECT remaining_slots FROM subagent_spawns WHERE parent_id = ? AND agent_role = 'subagent';", (parent_id,)).fetchone()
    assert typed is not None and int(typed["remaining_slots"]) == 1 and generic is not None and int(generic["remaining_slots"]) == 31

    # Vinculação tardia no UPDATE de upsert_session; orchestrator existente ou explicit_role=orchestrator nunca é sequestrado
    repo_root, _ = resolve_repo_root([str(ws)])
    now = time.time()
    assert store.upsert_session("wf-late", repo_root, repo_root, "m", "Inicial", "ACTIVE", now, is_workflow_child=False) == "wf-late"
    assert store.upsert_session("wf-late", repo_root, repo_root, "m", "Inicial", "ACTIVE", now + 1, is_workflow_child=True) == parent_id
    assert store.get_session_identity("wf-late") == (parent_id, "subagent")
    with closing(store.connect()) as conn:
        conn.execute("DELETE FROM subagent_spawns WHERE parent_id = ? AND agent_role = 'subagent';", (parent_id,))
        conn.execute("INSERT INTO subagent_spawns (parent_id, root_session_id, agent_role, remaining_slots, repo_root, spawned_at) VALUES (?, ?, 'run_workflow', 1, ?, ?);", (parent_id, parent_id, repo_root, now))
    assert store.upsert_session("wf-role-preserve", repo_root, repo_root, "m", "WF", "ACTIVE", now + 1, is_workflow_child=True) == parent_id
    assert store.get_session_identity("wf-role-preserve") == (parent_id, "run_workflow")
    with closing(store.connect()) as conn:
        conn.execute("INSERT INTO subagent_spawns (parent_id, root_session_id, agent_role, remaining_slots, repo_root, spawned_at) VALUES (?, ?, 'subagent', 8, ?, ?);", (parent_id, parent_id, repo_root, now))

    assert store.upsert_session("orch-other", repo_root, repo_root, "m", "Outro orch", "ACTIVE", now, explicit_role="orchestrator") == "orch-other"
    assert store.upsert_session("orch-other", repo_root, repo_root, "m", "Outro orch", "ACTIVE", now + 1, is_workflow_child=True) == "orch-other"
    assert store.get_session_identity("orch-other") == ("orch-other", "orchestrator")
    assert store.upsert_session("top-explicit", repo_root, repo_root, "m", "Top", "ACTIVE", now) == "top-explicit"
    assert store.upsert_session("top-explicit", repo_root, repo_root, "m", "Top", "ACTIVE", now + 1, explicit_role="orchestrator", is_workflow_child=True) == "top-explicit"

    # 2º chat humano independente de topo permanece 100% isolado como main e detecta peer [PRESENCE-MESH]
    human_res = dispatch_hook_event("session-start", {"conversationId": "chat-human-b", "workspacePaths": [str(ws)], "lastUserInput": "Corrigir bug de login"})
    assert store.get_session_identity("chat-human-b") == ("chat-human-b", "main")
    assert "[PRESENCE-MESH]" in json.dumps(human_res, ensure_ascii=False)

    # Fail-closed sem spawn genérico ativo: filho órfão não sequestra sessão alheia
    assert dispatch_hook_event("post-tool", {**p_payload, "toolCall": {"name": "run_workflow", "args": {}}, "toolResult": "finished"}) == {}
    orphan_res = dispatch_hook_event("session-start", {"conversationId": "wf-orphan", "workspacePaths": [str(ws)], "workflowId": "wf-dead", "lastUserInput": "Orfao"})
    assert store.get_session_identity("wf-orphan") == ("wf-orphan", "main") and "[PRESENCE-MESH]" in json.dumps(orphan_res, ensure_ascii=False)

    with closing(store.connect()) as conn:
        _assert_sqlite_ok(conn)


def test_gate_and_efficacy_telemetry_automation_metrics_boundaries() -> None:
    """0026-c4: classify_gate_block (static/smoke) e summarize_efficacy_telemetry (retrocompat 6 chaves vs automation_metrics)."""
    assert classify_gate_block("verify", "ruff check falhou na análise estática") == ("verify", "static_analysis_failed", "blocked")
    assert classify_gate_block("verify", "mypy reported 2 errors") == ("verify", "static_analysis_failed", "blocked")
    assert classify_gate_block("verify", "smoke_probe falhou em timeout") == ("verify", "smoke_failed", "blocked")

    # 3 args posicionais preservam exatamente 6 chaves sem automation_metrics
    legacy = summarize_efficacy_telemetry([], [], [])
    assert set(legacy.keys()) == {"specs_audited", "first_pass_approval_rate", "avg_review_rounds_per_spec", "top_gate_blocks", "blocking_gaps", "recommendations"}

    # Somente note_rows OU somente auto_checkpoints_count já inclui automation_metrics (mata Or -> And)
    only_cp = summarize_efficacy_telemetry([], [], [], auto_checkpoints_count=3)
    assert only_cp["automation_metrics"] == {"auto_learned_notes": 0, "scoped_jit_notes": 0, "auto_checkpoints": 3, "static_and_rigor_blocks": 0}
    only_notes = summarize_efficacy_telemetry([], [], [], note_rows=[])
    assert only_notes["automation_metrics"] == {"auto_learned_notes": 0, "scoped_jit_notes": 0, "auto_checkpoints": 0, "static_and_rigor_blocks": 0}

    notes = [
        {"id": "auto-reject-s1-aaa", "path_globs": '["src/a.py"]'},
        {"id": "auto-reject-s2-bbb", "path_globs": "[]"},
        {"id": "manual-scoped", "path_globs": '["tests/*.py"]'},
        {"id": "manual-bad-json", "path_globs": "[broken"},
        {"id": "manual-global", "path_globs": None},
    ]
    gates = [
        {"gate_stage": "verify", "rule_code": "static_analysis_failed", "outcome": "blocked", "hit_count": 3},
        {"gate_stage": "verify", "rule_code": "smoke_failed", "outcome": "failed", "hit_count": 2},
        {"gate_stage": "verify", "rule_code": "mutants_survived", "outcome": "rejected", "hit_count": 1},
        {"gate_stage": "verify", "rule_code": "diff_coverage_low", "outcome": "blocked", "hit_count": 0},
        {"gate_stage": "verify", "rule_code": "code_hygiene_u7_ast", "outcome": "allowed", "hit_count": 10},
        {"gate_stage": "stop", "rule_code": "other_rule", "outcome": "blocked", "hit_count": 7},
    ]
    full = summarize_efficacy_telemetry([], [], gates, note_rows=notes, auto_checkpoints_count=-4)
    assert full["automation_metrics"] == {"auto_learned_notes": 2, "scoped_jit_notes": 2, "auto_checkpoints": 0, "static_and_rigor_blocks": 6}


@settings(max_examples=20, deadline=None)
@given(
    note_rows=st.lists(
        st.fixed_dictionaries({
            "id": st.sampled_from(["auto-reject-a", "auto-reject-b", "manual-1", ""]),
            "path_globs": st.sampled_from(['["src/a.py"]', "[]", '["a/*.py", "b.py"]', "[invalid", None]),
        }),
        max_size=8,
    ),
    gate_rows=st.lists(
        st.fixed_dictionaries({
            "gate_stage": st.sampled_from(["PreToolUse", "verify", "Stop"]),
            "rule_code": st.sampled_from([*sorted(STATIC_AND_RIGOR_RULE_CODES), "other_rule"]),
            "outcome": st.sampled_from(["blocked", "failed", "rejected", "allowed", "passed"]),
            "hit_count": st.integers(-2, 10),
        }),
        max_size=8,
    ),
    cp_count=st.one_of(st.none(), st.integers(-5, 25)),
)
def test_property_summarize_efficacy_automation_metrics_invariants(
    note_rows: list[dict[str, Any]], gate_rows: list[dict[str, Any]], cp_count: int | None,
) -> None:
    """0026-c4 (propriedade): invariantes numéricos e não-negatividade de automation_metrics."""
    out = summarize_efficacy_telemetry([], [], gate_rows, note_rows=note_rows, auto_checkpoints_count=cp_count)
    am = out["automation_metrics"]
    assert 0 <= am["auto_learned_notes"] <= len(note_rows) and 0 <= am["scoped_jit_notes"] <= len(note_rows)
    assert am["auto_checkpoints"] == max(0, int(cp_count or 0))
    expected_blocks = sum(
        int(r["hit_count"]) for r in gate_rows
        if r["outcome"] in {"blocked", "failed", "rejected"} and int(r["hit_count"]) > 0 and r["rule_code"] in STATIC_AND_RIGOR_RULE_CODES
    )
    assert am["static_and_rigor_blocks"] == expected_blocks


def test_workspace_doctor_automation_metrics_v12_fallback_and_no_agents_creation(
    tmp_path: Path, fast_git_repo: Path, isolated_plugin_data: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """0026-c4 E2E: workspace_doctor expõe automation_metrics, suporta fallback v12 sem path_globs e não cria .agents/."""
    assert isolated_plugin_data.is_dir()
    plain_ws = tmp_path / "no_agents_ws"
    plain_ws.mkdir()
    doc_empty = workspace_doctor(str(plain_ws))
    assert doc_empty["efficacy_telemetry"]["automation_metrics"] == {"auto_learned_notes": 0, "scoped_jit_notes": 0, "auto_checkpoints": 0, "static_and_rigor_blocks": 0}
    assert not (plain_ws / ".agents").exists()

    # Repo Git real + project.db populado + 1 checkpoint auto-session + 1 manual
    assert project_init(str(fast_git_repo), name="doctor-demo")["ok"] is True
    with closing(ProjectDbCoreAdapter.connect_rw(fast_git_repo)) as conn:
        conn.execute(
            "INSERT INTO knowledge_notes (id, kind, priority, topic, body, path_globs, updated_at) VALUES "
            "('auto-reject-s1-1234', 'pitfall', 'high', 'Auto', 'Body', '[\"src/a.py\"]', '2026-12-15T00:00:00Z'), "
            "('manual-scoped', 'pattern', 'medium', 'Manual', 'Body', '[\"tests/*.py\"]', '2026-12-15T00:00:00Z'), "
            "('manual-global', 'convention', 'low', 'Global', 'Body', '[]', '2026-12-15T00:00:00Z');"
        )
        conn.execute(
            "INSERT INTO gate_telemetry (gate_stage, rule_code, outcome, hit_count) VALUES "
            "('verify', 'static_analysis_failed', 'blocked', 4), ('verify', 'smoke_failed', 'failed', 2), ('verify', 'ok', 'allowed', 9);"
        )
        conn.commit()
        _assert_sqlite_ok(conn)
    ProjectDbCoreAdapter.export_deterministic_sql(fast_git_repo)
    head_sha = read_git_ref_fast(fast_git_repo, "HEAD") or ""
    for sid, lbl in (("sess-doc-1", AUTO_SESSION_LABEL), ("sess-doc-2", AUTO_SESSION_LABEL), ("sess-doc-1", "manual-snap")):
        rf = fast_git_repo / ".git" / "refs" / "suite-checkpoints" / sid / lbl
        rf.parent.mkdir(parents=True, exist_ok=True); rf.write_text(head_sha + "\n", encoding="utf-8")
        assert read_git_ref_fast(fast_git_repo, f"refs/suite-checkpoints/{sid}/{lbl}") == head_sha
    assert head_sha and (fast_git_repo / ".git" / "refs" / "suite-checkpoints" / "sess-doc-2" / AUTO_SESSION_LABEL).is_file()
    assert (fast_git_repo / ".git" / "refs" / "suite-checkpoints" / "sess-doc-1" / "manual-snap").is_file()

    doc_pop = workspace_doctor(str(fast_git_repo))
    assert doc_pop["efficacy_telemetry"]["automation_metrics"] == {
        "auto_learned_notes": 1, "scoped_jit_notes": 2, "auto_checkpoints": 2, "static_and_rigor_blocks": 6,
    }

    # Fallback defensivo quando list_checkpoint_refs falha
    monkeypatch.setattr(gta, "list_checkpoint_refs", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("cp_list_boom")))
    assert gta.read_efficacy_telemetry_summary(fast_git_repo)["automation_metrics"]["auto_checkpoints"] == 0
    assert "cp_list_boom" in updater_log_path().read_text(encoding="utf-8")
    monkeypatch.undo()

    # Fallback v12 sem coluna path_globs em knowledge_notes
    v12_ws = tmp_path / "ws_v12_doctor"
    (v12_ws / ".agents").mkdir(parents=True)
    v12_db = v12_ws / ".agents" / "project.db"
    v12_ddl = re.sub(r",\s*path_globs\b[^,\)\n]*|\bpath_globs\b[^,\)\n]*,\s*", "", PROJECT_SCHEMA_SQL)
    with closing(sqlite3.connect(str(v12_db))) as conn:
        conn.executescript(v12_ddl)
        conn.execute("INSERT INTO knowledge_notes (id, kind, priority, topic, body, updated_at) VALUES ('auto-reject-v12', 'pitfall', 'high', 'V12', 'Body', '2026-01-01T00:00:00Z');")
        conn.execute("PRAGMA user_version = 12;")
        conn.commit()
    v12_eff = gta.read_efficacy_telemetry_summary(v12_ws)
    assert v12_eff["automation_metrics"] == {"auto_learned_notes": 1, "scoped_jit_notes": 0, "auto_checkpoints": 0, "static_and_rigor_blocks": 0}


def test_spec0026_locked_catalog_10_15_30_and_new_modules_registered() -> None:
    """0026-c5: catálogo travado em 10 agentes, 15 skills e 30 ferramentas MCP + novos módulos em project.db::modules."""
    assert len(list((REPO_ROOT / "agents").glob("*.md"))) == 10
    assert len(list((REPO_ROOT / "skills").glob("*/SKILL.md"))) == 15
    assert len(TOOLS_CATALOG) == 30
    with closing(ProjectDbCoreAdapter.connect_ro(REPO_ROOT)) as conn:
        rows = {
            str(r["path"]): str(r["role"])
            for r in conn.execute(
                "SELECT path, role FROM modules WHERE path IN ('src/suite/policies/jit_blast_radius_policy.py', 'src/suite/policies/review_learning_policy.py');"
            ).fetchall()
        }
        _assert_sqlite_ok(conn)
    assert rows == {
        "src/suite/policies/jit_blast_radius_policy.py": "policy",
        "src/suite/policies/review_learning_policy.py": "policy",
    }
