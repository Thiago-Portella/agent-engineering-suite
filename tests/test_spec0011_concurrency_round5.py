# Role: adapter
"""Testes de fechamento de concorrência e robustez da Spec 0011 (rodada 5 do security-reviewer)."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from suite.adapters.code_ref_disk_adapter import verify_code_refs_on_disk
from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter, _LAST_SQL_EXPORT, _db_stat_key, _remember_sql_export
from suite.adapters.review_tx_validation_adapter import recheck_spec_approval_tx
from suite.adapters.review_verification_adapter import record_review_audit_and_verifications_atomic
from suite.controllers.project_cli_controller import _read_json_arg_file
from suite.policies.review_verification_policy import parse_code_ref
from suite.services.project_db_service import (
    project_init,
    project_query,
    project_upsert_criterion,
    project_upsert_gap,
    project_upsert_spec,
    project_upsert_vision,
)
from suite.services.project_gate_service import evaluate_project_stop_gate, validate_and_record_project_review
from suite.services.review_certification_service import submit_review_verdict


def _row(kind: str, target_id: str, outcome: str = "fulfilled_full", notes: str = "Fluxo real auditado com escritor e teste.") -> dict[str, str]:
    return {
        "kind": kind,
        "target_id": target_id,
        "writer_ref": "src/a.py:2",
        "consumer_ref": "src/b.py:2",
        "test_ref": "tests/test_a.py:2",
        "outcome": outcome,
        "notes": notes,
    }


def _valid_ev() -> dict[str, object]:
    return {
        "reachability": ["cli -> src/b.py -> src/a.py"],
        "orphans_checked": True,
        "vision_alignment": "Alinhado à Spec 0011.",
        "e2e_evidence": "pytest validou o fluxo completo.",
    }


def test_presence_store_detects_legacy_replacement_at_same_path_and_closes_connections(tmp_path: Path) -> None:
    db_path = tmp_path / "presence_mesh.db"
    store1 = PresenceStoreAdapter(db_path)
    conn1 = store1.connect()
    assert isinstance(conn1, sqlite3.Connection)
    conn1.close()
    with pytest.raises(sqlite3.ProgrammingError):
        conn1.execute("SELECT 1")

    # Substitui o arquivo no MESMO caminho por banco legado sem a coluna async_wait_ts
    db_path.unlink()
    for suf in ("-wal", "-shm"):
        Path(f"{db_path}{suf}").unlink(missing_ok=True)
    with closing(sqlite3.connect(str(db_path))) as leg:
        leg.executescript(
            "CREATE TABLE verification_trees (root_session_id TEXT PRIMARY KEY, repo_root TEXT NOT NULL DEFAULT '', dirty_code INTEGER NOT NULL DEFAULT 0);"
        )
        leg.commit()

    store2 = PresenceStoreAdapter(db_path)
    with closing(store2.connect()) as conn2:
        cols = {str(r["name"]) for r in conn2.execute("PRAGMA table_info(verification_trees);").fetchall()}
    assert "async_wait_ts" in cols


def test_atomic_review_recheck_blocks_missing_vision_blocking_gap_pending_criterion_and_bad_cut(tmp_path: Path) -> None:
    assert callable(recheck_spec_approval_tx)
    ws = tmp_path / "tx_recheck_ws"
    ws.mkdir()
    assert project_init(str(ws), name="tx-recheck")["ok"] is True
    project_upsert_vision(str(ws), item_id="vis-1", milestone="M1", domain="sec", title="Visao obrigatoria", status="partial")
    project_upsert_spec(
        str(ws), spec_id="sp-tx", title="Spec TX", domain_scope="security", vision_item_ids=["vis-1"],
        rejected_alternatives=["Validar fora de BEGIN IMMEDIATE (Rejeitada: vulnerável a TOCTOU)"], status="active",
    )
    project_upsert_criterion(str(ws), criterion_id="c1", spec_id="sp-tx", given_when_then="G W T", status="verified_e2e", entry_point="cli:a", e2e_evidence="ok")

    # 1. Falta cobertura de spec_vision_links (vis-1) -> rollback automático dentro do BEGIN IMMEDIATE
    with pytest.raises(ValueError, match="vis-1"):
        record_review_audit_and_verifications_atomic(
            ws, spec_id="sp-tx", target_spec_id="sp-tx", files_digest="d1", reviewer_role="spec-reviewer",
            reviewer_conv_id="c-spec", verdict="APPROVED", evidence=_valid_ev(), summary="ok",
            verified_rows=[_row("criterion", "c1")],
        )
    assert project_query(str(ws), sql="SELECT id FROM review_audits")["rows"] == []

    # 2. simplified_with_cut sem lacuna/decisão -> rollback automático
    with pytest.raises(ValueError, match="simplified_with_cut"):
        record_review_audit_and_verifications_atomic(
            ws, spec_id="sp-tx", target_spec_id="sp-tx", files_digest="d1", reviewer_role="spec-reviewer",
            reviewer_conv_id="c-spec", verdict="APPROVED", evidence=_valid_ev(), summary="ok",
            verified_rows=[_row("criterion", "c1", outcome="simplified_with_cut"), _row("vision", "vis-1")],
        )

    # 3. Lacuna blocking=1 aberta -> rollback automático
    project_upsert_gap(str(ws), gap_id="gap-blk", title="Bloqueio real", spec_id="sp-tx", blocking=True, status="open")
    with pytest.raises(ValueError, match="Lacunas abertas bloqueantes"):
        record_review_audit_and_verifications_atomic(
            ws, spec_id="sp-tx", target_spec_id="sp-tx", files_digest="d1", reviewer_role="spec-reviewer",
            reviewer_conv_id="c-spec", verdict="APPROVED", evidence=_valid_ev(), summary="ok",
            verified_rows=[_row("criterion", "c1"), _row("vision", "vis-1")],
        )
    project_upsert_gap(str(ws), gap_id="gap-blk", title="Bloqueio resolvido", spec_id="sp-tx", blocking=True, status="resolved")

    # 4. Critério pending -> rollback automático
    project_upsert_criterion(str(ws), criterion_id="c1", spec_id="sp-tx", given_when_then="G W T", status="pending")
    with pytest.raises(ValueError, match="bloqueado em 'pending'"):
        record_review_audit_and_verifications_atomic(
            ws, spec_id="sp-tx", target_spec_id="sp-tx", files_digest="d1", reviewer_role="spec-reviewer",
            reviewer_conv_id="c-spec", verdict="APPROVED", evidence=_valid_ev(), summary="ok",
            verified_rows=[_row("criterion", "c1"), _row("vision", "vis-1")],
        )
    assert project_query(str(ws), sql="SELECT id FROM review_audits")["rows"] == []

    # 5. Estado coerente (critério verified_e2e + visão coberta + 0 lacunas bloqueantes) -> grava atomicamente
    project_upsert_criterion(str(ws), criterion_id="c1", spec_id="sp-tx", given_when_then="G W T", status="verified_e2e", entry_point="cli:a", e2e_evidence="ok")
    res, count = record_review_audit_and_verifications_atomic(
        ws, spec_id="sp-tx", target_spec_id="sp-tx", files_digest="d1", reviewer_role="spec-reviewer",
        reviewer_conv_id="c-spec", verdict="APPROVED", evidence=_valid_ev(), summary="ok",
        verified_rows=[_row("criterion", "c1"), _row("vision", "vis-1")],
    )
    assert res["ok"] is True and count == 2


def test_read_json_arg_file_rejects_invalid_utf8_and_project_db_core_bounds(tmp_path: Path) -> None:
    bad_utf8 = tmp_path / "invalid_utf8.json"
    bad_utf8.write_bytes(b"\xff\xfe\x00invalid")
    with pytest.raises(ValueError, match="UTF-8 válido"):
        _read_json_arg_file(bad_utf8, "--params-json")

    # _db_stat_key retorna None em caminho inexistente sem escapar FileNotFoundError
    assert _db_stat_key(tmp_path / "nao_existe.db") is None

    # _LAST_SQL_EXPORT aplica teto de 64 entradas
    _LAST_SQL_EXPORT.clear()
    for i in range(70):
        _remember_sql_export(f"k-{i}", (i, i, "x"))
    assert len(_LAST_SQL_EXPORT) <= 64


def test_round6_blocks_inactive_spec_bypass_gap_downgrade_and_invalid_gaps_type(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SUITE_PRESENCE_DB", str(tmp_path / "presence_r6.db"))
    ws = tmp_path / "r6_ws"
    (ws / "src").mkdir(parents=True)
    (ws / "tests").mkdir(parents=True)
    (ws / "src" / "a.py").write_text("# Role: policy\nVAL = 1\n", encoding="utf-8")
    (ws / "src" / "b.py").write_text("# Role: service\nUSE = 2\n", encoding="utf-8")
    (ws / "tests" / "test_a.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    assert project_init(str(ws), name="r6")["ok"] is True
    project_upsert_vision(str(ws), item_id="vis-r6", milestone="M1", domain="security", title="Visao R6", status="partial")
    rej_r6 = ["Permitir aprovação em spec inativa (Rejeitada: permite bypass de revisão)"]
    project_upsert_spec(str(ws), spec_id="sp-act", title="Ativa", domain_scope="security", vision_item_ids=["vis-r6"], rejected_alternatives=rej_r6, status="active")
    project_upsert_spec(str(ws), spec_id="sp-old", title="Antiga", domain_scope="security", status="completed")
    project_upsert_spec(str(ws), spec_id="sp-draft", title="Rascunho", domain_scope="security", status="draft")
    project_upsert_criterion(str(ws), criterion_id="c1", spec_id="sp-act", given_when_then="G W T", status="verified_e2e", entry_point="cli:a", e2e_evidence="ok")
    project_upsert_criterion(str(ws), criterion_id="c2", spec_id="sp-old", given_when_then="G W T", status="verified_e2e", entry_point="cli:b", e2e_evidence="ok")
    from suite.services.project_db_service import project_sync_modules
    project_sync_modules(str(ws))
    vis_r6_row = _row("vision", "vis-r6")

    # 1) Aprovar spec completed ou draft enquanto existe spec active -> BLOQUEADO
    ok_old, msg_old, _ = validate_and_record_project_review(
        workspace=str(ws), spec_id="sp-old", files_digest="d1", reviewer_role="spec-reviewer",
        reviewer_conv_id="c-r6", verdict="APPROVED", evidence=_valid_ev(), gaps=None, summary="ok",
        verifications=[_row("criterion", "c2")],
    )
    assert ok_old is False and "não está ativa" in msg_old
    ok_draft, msg_draft, _ = validate_and_record_project_review(
        workspace=str(ws), spec_id="sp-draft", files_digest="d1", reviewer_role="spec-reviewer",
        reviewer_conv_id="c-r6", verdict="APPROVED", evidence=_valid_ev(), gaps=None, summary="ok",
        verifications=[_row("criterion", "c2")],
    )
    assert ok_draft is False and "não está ativa" in msg_draft

    # 2) Enviar gaps=[{id: g-block, blocking: False, status: resolved}] dentro de APPROVED -> BLOQUEADO
    project_upsert_gap(str(ws), gap_id="g-block", title="Bloqueio real", spec_id="sp-act", blocking=True, status="open")
    ok_down, msg_down, _ = validate_and_record_project_review(
        workspace=str(ws), spec_id="sp-act", files_digest="d1", reviewer_role="spec-reviewer",
        reviewer_conv_id="c-r6", verdict="APPROVED", evidence=_valid_ev(),
        gaps=[{"id": "g-block", "title": "Tentativa", "blocking": False, "status": "resolved"}],
        summary="ok", verifications=[_row("criterion", "c1"), vis_r6_row],
    )
    assert ok_down is False and "rebaixar ou resolver lacuna bloqueante aberta" in msg_down

    # 3) submit_review_verdict com gaps=[123] e gaps=123 -> erro estruturado sem AttributeError/TypeError
    pstore = PresenceStoreAdapter()
    pstore.upsert_session("root-r6", str(ws), str(ws), "m", "task", "ACTIVE", 100.0, explicit_role="main")
    pstore.upsert_session("conv-spec-r6", str(ws), str(ws), "m", "review", "ACTIVE", 100.0, explicit_role="spec-reviewer")
    for bad_gaps in ([123], 123):
        res_bad = submit_review_verdict(
            str(ws), "conv-spec-r6", "spec-reviewer", "APPROVED", "ok",
            spec_id="sp-act", evidence=_valid_ev(), gaps=bad_gaps,  # type: ignore[arg-type]
            verifications=[_row("criterion", "c1"), vis_r6_row],
        )
        assert res_bad["ok"] is False and "lista de objetos JSON" in res_bad["error"]

    # Stop gate exige cobertura de todas as specs ativas quando há aprovação registrada
    project_upsert_gap(str(ws), gap_id="g-block", title="Resolvido", spec_id="sp-act", blocking=True, status="resolved")
    ok_ap, _, _ = validate_and_record_project_review(
        workspace=str(ws), spec_id="sp-act", files_digest="d1", reviewer_role="spec-reviewer",
        reviewer_conv_id="c-r6", verdict="APPROVED", evidence=_valid_ev(), gaps=None, summary="ok",
        verifications=[_row("criterion", "c1"), vis_r6_row],
    )
    assert ok_ap is True
    project_upsert_spec(
        str(ws), spec_id="sp-act2", title="Segunda Ativa", domain_scope="audit",
        vision_item_ids=["vis-r6"], rejected_alternatives=rej_r6, status="active",
    )
    project_upsert_criterion(str(ws), criterion_id="c3", spec_id="sp-act2", given_when_then="G W T", status="verified_e2e", entry_point="cli:c", e2e_evidence="ok")
    stop_ok, stop_errs = evaluate_project_stop_gate(str(ws))
    assert stop_ok is False and any("sp-act2" in e for e in stop_errs)


def test_round6_bom_reserved_devices_del_char_and_deferred_sql_export(tmp_path: Path) -> None:
    ws = tmp_path / "bom_ws"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "bom.py").write_bytes(b"\xef\xbb\xbf\nreal = 1\n")
    errs_bom = verify_code_refs_on_disk(ws, [("v[0].writer_ref", "src/bom.py", 1, 1)])
    assert errs_bom and "vazia" in errs_bom[0]
    assert verify_code_refs_on_disk(ws, [("v[0].writer_ref", "src/bom.py", 2, 2)]) == []

    for bad_ref in ("CONIN$:1", "CONOUT$:1", "COM0:1", "LPT0:1", "src/a\x7f.py:1"):
        with pytest.raises(ValueError):
            parse_code_ref(bad_ref)
    for bad_path in ("CONIN$", "CONOUT$", "COM0", "LPT0", "src/a\x7f.py"):
        errs_dev = verify_code_refs_on_disk(ws, [("v[0].writer_ref", bad_path, 1, 1)])
        assert errs_dev

    # Exportação determinística usa BEGIN DEFERRED e encerra transação limpa (in_transaction == False)
    assert project_init(str(ws), name="mvcc")["ok"] is True
    core = ProjectDbCoreAdapter()
    with closing(core.connect_ro(ws)) as ro_conn:
        sql_path = core.export_deterministic_sql(ws, conn=ro_conn)
        assert sql_path.is_file() and ro_conn.in_transaction is False
        assert "BEGIN TRANSACTION;" in sql_path.read_text(encoding="utf-8")
