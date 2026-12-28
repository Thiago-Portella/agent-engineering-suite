# Role: adapter
"""Testes de governança SQLite, trava Decided, sync de módulos, migração legado, DAG e doctor."""

from __future__ import annotations

from pathlib import Path

import pytest

from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter
from suite.adapters.project_db_tasks_adapter import ProjectDbTasksAdapter
from suite.adapters.project_db_write_adapter import ProjectDbWriteAdapter
from suite.adapters.project_legacy_scanner_adapter import collect_legacy_project_artifacts, scan_disk_modules
from suite.services.project_db_service import (
    project_init, project_migrate_legacy, project_query, project_record_decision, project_sync_modules,
    project_upsert_criterion, project_upsert_gap, project_upsert_spec, project_upsert_vision,
)
from suite.services.task_workspace_service import save_feature_tasks, tasks_complete, tasks_ready, tasks_status
from suite.services.workspace_doctor_service import workspace_doctor


def test_governance_vision_specs_criteria_and_gaps_lifecycle(tmp_path: Path) -> None:
    ws = tmp_path / "ws_gov"
    ws.mkdir()
    assert project_init(str(ws), name="gov-proj", stack="python")["ok"] is True

    vis = project_upsert_vision(
        str(ws), item_id="V-01", milestone="M1", domain="cli",
        title="Comandos do usuário", description="Fluxo principal", status="partial",
    )
    assert vis["ok"] is True and vis["status"] == "partial"

    spec_uf = project_upsert_spec(
        str(ws), spec_id="S-01", title="Busca interativa", milestone="M1",
        scope_kind="user_facing", proposal="Permitir busca rápida",
        rejected_alternatives=["Regex livre sem limite"], status="active",
    )
    spec_fd = project_upsert_spec(
        str(ws), spec_id="S-02", title="Infraestrutura de índice", milestone="M1",
        scope_kind="foundation_scope", status="active",
    )
    assert spec_uf["scope_kind"] == "user_facing"
    assert spec_fd["scope_kind"] == "foundation_scope"

    c1 = project_upsert_criterion(
        str(ws), criterion_id="AC-01", spec_id="S-01",
        given_when_then="Given índice pronto When busca termo Then retorna resultado",
        status="pending", vision_item_id="V-01",
    )
    assert c1["status"] == "pending"
    c1_done = project_upsert_criterion(
        str(ws), criterion_id="AC-01", spec_id="S-01",
        given_when_then="Given índice pronto When busca termo Then retorna resultado",
        status="verified_e2e", entry_point="cli search",
        e2e_evidence="pytest tests/test_e2e.py::test_search", vision_item_id="V-01",
    )
    assert c1_done["status"] == "verified_e2e"
    c2 = project_upsert_criterion(
        str(ws), criterion_id="AC-02", spec_id="S-02",
        given_when_then="Given fundação pronta When integrador plugar Then expõe busca",
        status="foundation_deferred",
    )
    assert c2["status"] == "foundation_deferred"

    gap_open = project_upsert_gap(
        str(ws), gap_id="GAP-01", title="Falta ligar comando na CLI", detail="Handler ausente",
        spec_id="S-01", criterion_id="AC-01", blocking=True, target_milestone="M1", status="open",
    )
    assert gap_open["blocking"] is True and gap_open["status"] == "open"
    gap_res = project_upsert_gap(
        str(ws), gap_id="GAP-01", title="Falta ligar comando na CLI", detail="Conectado no entrypoint",
        spec_id="S-01", criterion_id="AC-01", blocking=True, target_milestone="M1", status="resolved",
    )
    assert gap_res["status"] == "resolved"
    assert ProjectDbCoreAdapter.check_integrity(ws)["ok"] is True


def test_decided_lock_blocks_silent_change_and_allows_human_approval(tmp_path: Path) -> None:
    ws = tmp_path / "ws_dec"
    ws.mkdir()
    project_init(str(ws), name="dec-proj")

    created = project_record_decision(
        str(ws), decision_id="DEC-001", title="Usar SQLite WAL",
        rationale="Persistência transacional determinística", status="decided",
    )
    assert created["ok"] is True and created["status"] == "decided"

    with pytest.raises(PermissionError, match="approved_by_human=True"):
        project_record_decision(
            str(ws), decision_id="DEC-001", title="Trocar para JSON",
            rationale="Tentativa silenciosa", status="superseded", approved_by_human=False,
        )

    before = project_query(str(ws), sql="SELECT title, status FROM decisions WHERE id = ?", params=["DEC-001"])
    assert before["rows"][0]["title"] == "Usar SQLite WAL"
    assert before["rows"][0]["status"] == "decided"

    project_record_decision(
        str(ws), decision_id="DEC-002", title="SQLite WAL v2",
        rationale="Nova decisão substituta", status="decided", approved_by_human=True,
    )
    updated = project_record_decision(
        str(ws), decision_id="DEC-001", title="Usar SQLite WAL v2",
        rationale="Revisão aprovada pelo mantenedor", status="superseded",
        approved_by_human=True, superseded_by="DEC-002",
    )
    assert updated["ok"] is True and updated["approved_by_human"] is True

    after = project_query(
        str(ws), sql="SELECT title, status, approved_by_human, superseded_by FROM decisions WHERE id = ?", params=["DEC-001"]
    )
    assert after["rows"][0] == {
        "title": "Usar SQLite WAL v2", "status": "superseded", "approved_by_human": 1, "superseded_by": "DEC-002",
    }
    sql_dump = ProjectDbCoreAdapter.project_sql_path(ws).read_text(encoding="utf-8")
    assert "DEC-001" in sql_dump and "DEC-002" in sql_dump
    assert ProjectDbCoreAdapter.check_integrity(ws)["ok"] is True


def test_sync_modules_python_and_intmud_detects_removed_files(tmp_path: Path) -> None:
    py_ws = tmp_path / "py_repo"
    (py_ws / "src" / "pkg").mkdir(parents=True)
    (py_ws / "tools").mkdir(parents=True)
    (py_ws / "src" / "pkg" / "rules.py").write_text("# Role: policy\ndef f() -> int:\n    return 1\n", encoding="utf-8")
    mod_b = py_ws / "tools" / "check.py"
    mod_b.write_text("# Role: controller\ndef main() -> None:\n    pass\n", encoding="utf-8")

    project_init(str(py_ws), name="py-repo", stack="python")
    sync1 = project_sync_modules(str(py_ws), summaries={"src/pkg/rules.py": "Regras puras"})
    assert sync1["ok"] is True and sync1["synced"] == 2 and sync1["removed"] == []
    sql_file = ProjectDbCoreAdapter.project_sql_path(py_ws)
    sql_before = sql_file.read_text(encoding="utf-8")
    mtime_before = sql_file.stat().st_mtime_ns
    assert project_sync_modules(str(py_ws))["synced"] == 2
    assert sql_file.read_text(encoding="utf-8") == sql_before and sql_file.stat().st_mtime_ns == mtime_before

    mod_b.unlink()
    sync2 = project_sync_modules(str(py_ws))
    assert sync2["synced"] == 1
    assert sync2["removed"] == ["tools/check.py"]
    rows = project_query(str(py_ws), sql="SELECT path, role, summary, status FROM modules ORDER BY path")["rows"]
    assert rows == [{"path": "src/pkg/rules.py", "role": "policy", "summary": "Regras puras", "status": "active"}]

    mud_ws = tmp_path / "mud_repo"
    for sub in ("mud/aiye", "apps/api/src", "apps/api/tests"):
        (mud_ws / sub).mkdir(parents=True)
    (mud_ws / "mud" / "aiye" / "combat.int").write_text("// Role: service\nclasse combat\n", encoding="utf-8")
    project_init(str(mud_ws), name="mud-repo", stack="intmud")
    assert project_sync_modules(str(mud_ws))["synced"] == 0
    (mud_ws / "apps" / "api" / "src" / "orders.ts").write_text("// Role: service\nexport const ok = 1;\n", encoding="utf-8")
    (mud_ws / "apps" / "api" / "tests" / "orders.test.ts").write_text("test('x', () => expect(1).toBe(1));\n", encoding="utf-8")
    project_init(str(mud_ws), source_roots=["apps/api/src"], test_roots=["apps/api/tests"])
    assert project_sync_modules(str(mud_ws))["synced"] == 1
    assert project_query(str(mud_ws), sql="SELECT path, role FROM modules")["rows"] == [{"path": "apps/api/src/orders.ts", "role": "service"}]


def test_project_migrate_legacy_imports_retires_and_preserves_readme(tmp_path: Path) -> None:
    ws = tmp_path / "legacy_repo"
    for sub in ("docs", "specs", ".agents/context", "src"):
        (ws / sub).mkdir(parents=True)

    (ws / "README.md").write_text("# Projeto Legado\n", encoding="utf-8")
    (ws / "docs" / "VISAO_E_DESIGN.md").write_text("# Visão\n## Combate\nSistema tático.\n", encoding="utf-8")
    (ws / "specs" / "0001-proposal.md").write_text("# Proposta\n**Status:** active\n- **Decided:** Busca local\n", encoding="utf-8")
    (ws / "docs" / "ARCHITECTURE.md").write_text("| App | `src/app.py` | `service` | Entrada principal |\n", encoding="utf-8")
    (ws / ".agents" / "context" / "decisions-log.md").write_text("- DEC-10: Exportar dump SQL determinístico\n", encoding="utf-8")
    (ws / "src" / "app.py").write_text("# Role: service\ndef run() -> int:\n    return 0\n", encoding="utf-8")

    res = project_migrate_legacy(str(ws), retire_legacy_files=True)
    assert res["ok"] is True
    assert res["migrated"]["vision_items"] >= 1
    assert res["migrated"]["specs"] == 1
    assert res["migrated"]["decisions"] >= 2
    assert res["migrated"]["modules"] == 1
    assert ProjectDbCoreAdapter.project_db_path(ws).is_file()
    assert ProjectDbCoreAdapter.project_sql_path(ws).is_file()
    assert (ws / "README.md").is_file()
    assert (ws / "src" / "app.py").is_file()
    assert not (ws / "docs" / "VISAO_E_DESIGN.md").exists()
    assert not (ws / "specs").exists()
    assert not (ws / "docs" / "ARCHITECTURE.md").exists()
    assert not (ws / ".agents" / "context").exists()
    assert ProjectDbCoreAdapter.check_integrity(ws)["ok"] is True


def test_sqlite_first_dag_tasks_and_workspace_doctor_project_db_block(tmp_path: Path) -> None:
    ws = tmp_path / "ws_dag"
    ws.mkdir()
    assert save_feature_tasks(str(ws), "feat-x", [])["ok"] is False

    project_init(str(ws), name="dag-proj", stack="python")
    saved = save_feature_tasks(
        str(ws),
        "feat-x",
        [
            {"id": "T1", "title": "Base", "role": "coder", "files": ["src/a.py"], "depends_on": []},
            {"id": "T2", "title": "Paralela", "role": "coder", "files": ["src/b.py"], "depends_on": []},
            {"id": "T3", "title": "Dependente", "role": "test-engineer", "files": ["tests/test_a.py"], "depends_on": ["T1"]},
        ],
    )
    assert saved["ok"] is True and saved["persisted"] is True and saved["upserted_count"] == 3

    ready1 = tasks_ready(str(ws), "feat-x", max_parallel=4)
    assert ready1["ok"] is True
    assert [item["id"] for item in ready1["batch"]] == ["T1", "T2"]

    done1 = tasks_complete(str(ws), "feat-x", "T1", "Base concluída", agent_id="coder-1")
    assert done1["ok"] is True and done1["completed_count"] == 1 and done1["agent_id"] == "coder-1"

    ready2 = tasks_ready(str(ws), "feat-x", max_parallel=4)
    assert [item["id"] for item in ready2["batch"]] == ["T2", "T3"]

    st = tasks_status(str(ws), "feat-x")
    assert st["ok"] is True and st["total"] == 3 and st["completed"] == 1 and st["pending"] == 2

    pdb = workspace_doctor(str(ws))["project_db"]
    assert pdb["present"] is True
    assert pdb["status"] == "ok"
    assert pdb["ok"] is True
    assert pdb["integrity_ok"] is True
    assert pdb["foreign_keys_ok"] is True

    tasks_ad = ProjectDbTasksAdapter()
    assert tasks_ad.has_feature(ws, "feat-x") is True
    assert tasks_ad.has_feature(ws, "nao-existe") is False
    write_ad = ProjectDbWriteAdapter()
    snap = write_ad.read_gate_snapshot(ws)
    assert isinstance(snap["active_specs"], list)
    assert scan_disk_modules(ws) == []
    assert collect_legacy_project_artifacts(ws)["legacy_paths"] == []


def test_sqlite_first_clean_cut_passes_mvi_guard_hint_and_doctor(fast_git_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import suite.adapters.workspace_session_adapter as wsa
    import suite.services.workspace_doctor_service as wds
    from suite.services.session_lifecycle_service import evaluate_mvi_stop_guard
    from suite.services.verification_service import VerificationStoreAdapter

    monkeypatch.setattr(wds, "get_suite_status", lambda: {"venv": {"ready": True}, "active_python": "py", "version": "1"})
    monkeypatch.setattr(wsa, "presence_db_path", lambda: fast_git_repo / ".tmp" / "clean_presence.db")
    project_init(str(fast_git_repo), name="clean-cut", stack="python")
    assert not (fast_git_repo / ".agents" / "context").exists() and wsa.has_mvi_context_dir(str(fast_git_repo)) is True
    assert wds.build_session_start_workspace_hint([str(fast_git_repo)]) == ""
    doc = workspace_doctor(str(fast_git_repo))
    assert doc["mvi"]["status"] == "sqlite_first" and doc["mvi"]["ok"] is True and doc["severity"] == "healthy"
    VerificationStoreAdapter().mark_tree_dirty("cc-1", str(fast_git_repo / "src" / "a.py"))
    VerificationStoreAdapter().mark_tree_verified("cc-1", "pytest", "ok")
    stop_pl = {"conversationId": "cc-1", "workspacePaths": [str(fast_git_repo)], "terminationReason": "NO_TOOL_CALL", "fullyIdle": True}
    assert evaluate_mvi_stop_guard(stop_pl) == {"decision": "allow"}


def test_tasks_ready_maps_u7_arch_roles_to_coder_and_preserves_agents(tmp_path: Path) -> None:
    ws = tmp_path / "ws_u7_roles"
    ws.mkdir()
    project_init(str(ws), name="u7-roles", stack="python")

    u7_roles = ("entity", "value", "policy", "port", "adapter", "Adapter", "service", "controller")
    explicit_agents = ("test-engineer", "doc-writer", "nvgt-audiogame-specialist")
    subtasks: list[dict[str, object]] = [
        {"id": f"U{idx}", "title": f"Papel {role_name}", "role": role_name, "files": [f"src/u{idx}.py"], "depends_on": []}
        for idx, role_name in enumerate(u7_roles, start=1)
    ]
    subtasks.extend(
        {"id": f"A{idx}", "title": f"Agente {agent_name}", "role": agent_name, "files": [f"src/a{idx}.py"], "depends_on": []}
        for idx, agent_name in enumerate(explicit_agents, start=1)
    )
    subtasks.append(
        {
            "id": "B1",
            "title": "Ambos role e suggested_agent",
            "role": "adapter",
            "suggested_agent": "test-engineer",
            "files": ["src/b1.py"],
            "depends_on": [],
        }
    )

    adapter = ProjectDbTasksAdapter()
    upserted = adapter.upsert_feature_tasks(ws, "feat-u7", subtasks)
    assert upserted["ok"] is True and upserted["upserted_count"] == len(subtasks)

    read_doc = adapter.read_feature_tasks(ws, "feat-u7")
    ready = tasks_ready(str(ws), "feat-u7", max_parallel=20)
    assert ready["ok"] is True

    read_by_id = {item["id"]: item for item in read_doc["subtasks"]}
    ready_by_id = {item["id"]: item for item in ready["batch"]}
    assert set(read_by_id) == set(ready_by_id) == {str(item["id"]) for item in subtasks}

    for idx, role_name in enumerate(u7_roles, start=1):
        sid = f"U{idx}"
        assert read_by_id[sid]["role"] == role_name
        assert read_by_id[sid]["suggested_agent"] == "coder"
        assert ready_by_id[sid]["role"] == role_name
        assert ready_by_id[sid]["suggested_agent"] == "coder"

    for idx, agent_name in enumerate(explicit_agents, start=1):
        sid = f"A{idx}"
        assert read_by_id[sid]["suggested_agent"] == agent_name
        assert ready_by_id[sid]["suggested_agent"] == agent_name

    assert read_by_id["B1"]["suggested_agent"] == "test-engineer"
    assert ready_by_id["B1"]["suggested_agent"] == "test-engineer"
    assert ProjectDbCoreAdapter.check_integrity(ws)["ok"] is True
