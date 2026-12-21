# Role: adapter
"""Testes da Spec 0035 (c0035-04): descrições MCP telemetry/review, no-op .sha256 e export opcional."""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from suite.adapters import project_db_core_adapter as core_mod
from suite.adapters import project_schema_repair_adapter as repair_mod
from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter
from suite.adapters.project_db_write_adapter import ProjectDbWriteAdapter
from suite.controllers.mcp_server import handle_jsonrpc_request
from suite.policies.mcp_tools_catalog import TOOLS_CATALOG
from suite.services.project_db_service import project_init


def test_mcp_catalog_30_tools_telemetry_params_and_review_verdict_types() -> None:
    """Valida catálogo travado em 30 tools, (params: ...) nas 4 telemetry_* e tipos de record_review_verdict."""
    assert len(TOOLS_CATALOG) == 30
    names = [str(tool["name"]) for tool in TOOLS_CATALOG]
    assert len(set(names)) == 30

    resp = handle_jsonrpc_request({"jsonrpc": "2.0", "id": 35, "method": "tools/list", "params": {}})
    assert resp is not None
    listed = resp["result"]["tools"]
    assert len(listed) == 30
    by_name = {str(tool["name"]): tool for tool in listed}

    for tool in listed:
        desc = tool.get("description")
        assert isinstance(desc, str) and desc.strip() != "", f"Tool '{tool['name']}' sem description"

    telemetry_tools = (
        "telemetry_scan",
        "telemetry_migrate_jsonl",
        "telemetry_verify",
        "telemetry_register_plugin",
    )
    for tname in telemetry_tools:
        tool = by_name[tname]
        desc = str(tool["description"])
        props = dict(tool["inputSchema"]["properties"])
        assert "(params:" in desc, f"{tname} deve explicitar '(params: ...)' na description"
        params_segment = desc.split("(params:", 1)[1]
        for prop_name in props:
            assert prop_name in params_segment, f"{tname} deve listar '{prop_name}' em (params: ...)"

    rev_desc = str(by_name["record_review_verdict"]["description"])
    for token in (
        "conv_id=<SEU_SUBAGENT_ID_NAO_RAIZ>",
        "reachability: list[str]",
        "vision_alignment: str",
        "verifications: list[dict]",
    ):
        assert token in rev_desc, f"record_review_verdict description sem '{token}'"


def test_export_deterministic_sql_skips_sha256_rewrite_on_noop_and_repairs_when_missing_or_divergent(
    tmp_path: Path,
    isolated_plugin_data: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Valida que export_deterministic_sql pula record_applied_sql_sha256 em no-op e grava se ausente/divergente."""
    assert isolated_plugin_data.is_dir()
    ws = tmp_path / "ws_sql_noop"
    ws.mkdir()
    assert project_init(str(ws), name="noop-demo", stack="python")["ok"] is True

    db_path = ProjectDbCoreAdapter.project_db_path(ws)
    sql_path = ProjectDbCoreAdapter.project_sql_path(ws)
    state_file = repair_mod._state_file_path(db_path)
    expected_sha = repair_mod.compute_sql_sha256(sql_path)
    assert state_file.is_file()
    assert repair_mod.read_applied_sql_sha256(db_path) == expected_sha

    # Popula _SYNC_CHECK_CACHE para confirmar que o no-op não invalida o cache de sincronia
    assert repair_mod.is_db_divergent_from_sql(db_path, sql_path) is False
    resolved_db = str(db_path.resolve(strict=False)).lower()
    cached_before = [k for k in repair_mod._SYNC_CHECK_CACHE if str(k[0][0]).lower() == resolved_db]
    assert len(cached_before) >= 1

    sha_mtime_before = state_file.stat().st_mtime_ns
    record_calls: list[tuple[Path, Path]] = []
    orig_record = core_mod.record_applied_sql_sha256

    def spy_record(d_path: Path, s_path: Path) -> None:
        record_calls.append((d_path, s_path))
        orig_record(d_path, s_path)

    monkeypatch.setattr(core_mod, "record_applied_sql_sha256", spy_record)

    # 1) 2ª execução sem alteração (same=True e .sha256 coincidente): zero escrita e cache preservado
    ProjectDbCoreAdapter.export_deterministic_sql(ws)
    assert record_calls == []
    assert state_file.stat().st_mtime_ns == sha_mtime_before
    cached_after = [k for k in repair_mod._SYNC_CHECK_CACHE if str(k[0][0]).lower() == resolved_db]
    assert cached_after == cached_before

    # 2) Mesmo conteúdo em project.sql, mas .sha256 ausente -> deve gravar normalmente
    state_file.unlink()
    assert not state_file.exists()
    ProjectDbCoreAdapter.export_deterministic_sql(ws)
    assert len(record_calls) == 1
    assert state_file.is_file()
    assert repair_mod.read_applied_sql_sha256(db_path) == expected_sha

    # 3) Mesmo conteúdo em project.sql, mas .sha256 divergente -> deve regravar corrigindo o hash
    state_file.write_text("0" * 64 + "\n", encoding="utf-8")
    assert repair_mod.read_applied_sql_sha256(db_path) == "0" * 64
    ProjectDbCoreAdapter.export_deterministic_sql(ws)
    assert len(record_calls) == 2
    assert repair_mod.read_applied_sql_sha256(db_path) == expected_sha

    # 4) Nova escrita real (same=False) -> reescreve project.sql e atualiza .sha256 para novo hash
    writer = ProjectDbWriteAdapter()
    writer.upsert_meta(ws, "summary", "atualizado-real", export=True)
    new_sha = repair_mod.compute_sql_sha256(sql_path)
    assert new_sha != expected_sha
    assert len(record_calls) == 3
    assert repair_mod.read_applied_sql_sha256(db_path) == new_sha


def test_project_db_write_adapter_optional_export_false_and_default_true(
    tmp_path: Path,
    isolated_plugin_data: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Valida export=False opcional e export=True padrão nos 6 métodos públicos de upsert."""
    assert isolated_plugin_data.is_dir()
    ws = tmp_path / "ws_write_export"
    ws.mkdir()
    assert project_init(str(ws), name="export-flag-demo")["ok"] is True

    writer = ProjectDbWriteAdapter()
    sql_path = ProjectDbCoreAdapter.project_sql_path(ws)

    orig_export = ProjectDbCoreAdapter.export_deterministic_sql
    export_calls = 0

    def counting_export(cls: type[ProjectDbCoreAdapter], workspace: str | Path, *, conn: Any = None) -> Path:
        nonlocal export_calls
        export_calls += 1
        return orig_export.__func__(cls, workspace, conn=conn)

    monkeypatch.setattr(ProjectDbCoreAdapter, "export_deterministic_sql", classmethod(counting_export))

    # Fase 1: export=False em todos os 6 métodos não dispara export_deterministic_sql
    assert writer.upsert_vision(ws, item_id="v-noexp", milestone="M1", domain="core", title="Vision NoExp", export=False)["ok"] is True
    assert writer.upsert_spec(ws, spec_id="s-noexp", title="Spec NoExp", export=False)["ok"] is True
    assert writer.upsert_criterion(ws, criterion_id="c-noexp", spec_id="s-noexp", given_when_then="Given A When B Then C", export=False)["ok"] is True
    assert writer.record_decision(ws, decision_id="d-noexp", title="Dec NoExp", rationale="Motivo", export=False)["ok"] is True
    assert writer.upsert_gap(ws, gap_id="g-noexp", title="Gap NoExp", spec_id="s-noexp", export=False)["ok"] is True
    assert writer.upsert_note(ws, note_id="n-noexp", kind="pattern", topic="Note NoExp", body="Corpo", export=False)["ok"] is True
    assert export_calls == 0

    sql_before = sql_path.read_text(encoding="utf-8")
    for token in ("v-noexp", "s-noexp", "c-noexp", "d-noexp", "g-noexp", "n-noexp"):
        assert token not in sql_before

    with closing(ProjectDbCoreAdapter.connect_ro(ws)) as conn:
        assert conn.execute("SELECT id FROM vision_items WHERE id = 'v-noexp';").fetchone() is not None
        assert conn.execute("SELECT id FROM specs WHERE id = 's-noexp';").fetchone() is not None
        assert conn.execute("SELECT id FROM acceptance_criteria WHERE id = 'c-noexp';").fetchone() is not None
        assert conn.execute("SELECT id FROM decisions WHERE id = 'd-noexp';").fetchone() is not None
        assert conn.execute("SELECT id FROM reachability_gaps WHERE id = 'g-noexp';").fetchone() is not None
        assert conn.execute("SELECT id FROM knowledge_notes WHERE id = 'n-noexp';").fetchone() is not None

    # Fase 2: comportamento padrão (export=True omitido) exporta imediatamente em cada chamada
    assert writer.upsert_vision(ws, item_id="v-def", milestone="M1", domain="core", title="Vision Def")["ok"] is True
    assert writer.upsert_spec(ws, spec_id="s-def", title="Spec Def")["ok"] is True
    assert writer.upsert_criterion(ws, criterion_id="c-def", spec_id="s-def", given_when_then="Given X When Y Then Z")["ok"] is True
    assert writer.record_decision(ws, decision_id="d-def", title="Dec Def", rationale="Razao")["ok"] is True
    assert writer.upsert_gap(ws, gap_id="g-def", title="Gap Def", spec_id="s-def")["ok"] is True
    assert writer.upsert_note(ws, note_id="n-def", kind="convention", topic="Note Def", body="Detalhe")["ok"] is True
    assert export_calls == 6

    sql_after = sql_path.read_text(encoding="utf-8")
    for token in ("v-noexp", "s-noexp", "c-noexp", "d-noexp", "g-noexp", "n-noexp", "v-def", "s-def", "c-def", "d-def", "g-def", "n-def"):
        assert token in sql_after
