# Role: adapter
"""Testes TDD da Spec 0019: faxina MVI, poda 11->10 agentes e telemetria de eficácia."""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings, strategies as st

from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter
from suite.services.project_db_service import project_init, project_migrate_legacy, project_query
from suite.services.workspace_doctor_service import workspace_doctor

ROOT = Path(__file__).resolve().parent.parent


def _rev(rid: int, spec_id: str, role: str, verdict: str, ts: str) -> dict[str, Any]:
    return {"id": rid, "spec_id": spec_id, "reviewer_role": role, "verdict": verdict, "created_at": ts}
def _gap(gid: str, blocking: int | bool, status: str) -> dict[str, Any]:
    return {"id": gid, "blocking": blocking, "status": status}
def _gate(stage: str, rule: str, outcome: str, hits: int) -> dict[str, Any]:
    return {"gate_stage": stage, "rule_code": rule, "outcome": outcome, "hit_count": hits}


def test_efficacy_policy_empty_and_zero_division_guard() -> None:
    """0019-c3: entradas vazias/inválidas retornam métricas zeradas sem divisão por zero."""
    from suite.policies.efficacy_telemetry_policy import summarize_efficacy_telemetry

    assert summarize_efficacy_telemetry([], [], []) == {
        "specs_audited": 0, "first_pass_approval_rate": {"spec-reviewer": None, "security-reviewer": None},
        "avg_review_rounds_per_spec": 0.0, "top_gate_blocks": [],
        "blocking_gaps": {"open": 0, "resolved": 0}, "recommendations": [],
    }
    noisy = summarize_efficacy_telemetry(
        [_rev(1, "", "spec-reviewer", "APPROVED", "2026-12-01T00:00:00Z"), _rev(2, "   ", "security-reviewer", "REJECTED", "2026-12-01T00:00:01Z"), _rev(3, "spec-only-one", "spec-reviewer", "APPROVED", "2026-12-01T00:00:02Z")],
        [_gap("g-nb-open", 0, "open"), _gap("g-nb-bool", False, "resolved")],
        [_gate("PreToolUse", "zero_hits", "blocked", 0), _gate("PreToolUse", "neg_hits", "blocked", -3), _gate("PreToolUse", "allowed_rule", "allowed", 12), _gate("verify", "ok_rule", "passed", 7)],
    )
    assert noisy["specs_audited"] == 1
    assert noisy["first_pass_approval_rate"] == {"spec-reviewer": 1.0, "security-reviewer": None}
    assert noisy["avg_review_rounds_per_spec"] == 1.0
    assert noisy["top_gate_blocks"] == []
    assert noisy["blocking_gaps"] == {"open": 0, "resolved": 0}
    assert noisy["recommendations"] == []


def test_efficacy_policy_ordering_rounds_top5_and_blocking_gaps() -> None:
    """0019-c3: ordena por (created_at, id), calcula rodadas arredondadas, top 5 bloqueios e gaps bloqueantes."""
    from suite.policies.efficacy_telemetry_policy import summarize_efficacy_telemetry

    reviews = [
        _rev(1, "spec-1", "spec-reviewer", "APPROVED", "2026-12-01T10:00:00Z"),
        _rev(2, "spec-1", "security-reviewer", "APPROVED", "2026-12-01T10:01:00Z"),
        # spec-2 fora de ordem temporal e com empate de timestamp desempatado por id
        _rev(4, "spec-2", "spec-reviewer", "APPROVED", "2026-12-01T12:00:00Z"),
        _rev(3, "spec-2", "spec-reviewer", "REJECTED", "2026-12-01T11:00:00Z"),
        _rev(6, "spec-2", "security-reviewer", "APPROVED", "2026-12-01T11:30:00Z"),
        _rev(5, "spec-2", "security-reviewer", "REJECTED", "2026-12-01T11:30:00Z"),
        _rev(7, "spec-3", "spec-reviewer", "APPROVED", "2026-12-01T13:00:00Z"),
    ]
    gaps = [_gap("g1", 1, "open"), _gap("g2", True, "open"), _gap("g3", 1, "resolved"), _gap("g4", 0, "open"), _gap("g5", False, "resolved")]
    gates = [
        _gate("PreToolUse", "r1", "blocked", 2), _gate("Stop", "r2", "blocked", 9),
        _gate("verify", "r3", "failed", 6), _gate("review_verdict", "r4", "rejected", 4),
        _gate("PreToolUse", "r5", "blocked", 7), _gate("Stop", "r6", "blocked", 3),
        _gate("verify", "r7", "blocked", 1), _gate("PreToolUse", "ok_pass", "allowed", 99),
    ]
    summary = summarize_efficacy_telemetry(reviews, gaps, gates)
    assert summary["specs_audited"] == 3
    assert summary["first_pass_approval_rate"]["spec-reviewer"] == pytest.approx(2 / 3, abs=0.01)
    assert summary["first_pass_approval_rate"]["security-reviewer"] == 0.5
    assert summary["avg_review_rounds_per_spec"] == 1.33  # (1 + 2 + 1) / 3
    assert summary["blocking_gaps"] == {"open": 2, "resolved": 1}
    assert len(summary["top_gate_blocks"]) == 5
    assert [item["rule_code"] for item in summary["top_gate_blocks"]] == ["r2", "r5", "r3", "r4", "r6"]
    assert summary["top_gate_blocks"][0] == {"gate_stage": "Stop", "rule_code": "r2", "hit_count": 9}
    assert len(summary["recommendations"]) >= 2


def test_efficacy_policy_recommendation_exact_boundaries() -> None:
    """0019-c3: valida fronteiras exatas (< 0.6 com >= 2 specs, hit_count >= 5, open > 0)."""
    from suite.policies.efficacy_telemetry_policy import summarize_efficacy_telemetry

    healthy_reviews = [
        _rev(1, "s1", "spec-reviewer", "APPROVED", "2026-12-01T01:00:00Z"),
        _rev(2, "s2", "spec-reviewer", "APPROVED", "2026-12-01T02:00:00Z"),
        _rev(3, "s3", "spec-reviewer", "APPROVED", "2026-12-01T03:00:00Z"),
        _rev(4, "s4", "spec-reviewer", "REJECTED", "2026-12-01T04:00:00Z"),
        _rev(5, "s5", "spec-reviewer", "REJECTED", "2026-12-01T05:00:00Z"),
    ]
    healthy = summarize_efficacy_telemetry(healthy_reviews, [_gap("g-res", 1, "resolved")], [_gate("Stop", "minor", "blocked", 4)])
    assert healthy["first_pass_approval_rate"]["spec-reviewer"] == 0.6
    assert healthy["recommendations"] == []

    # Apenas 1 spec rejeitada (rate=0.0, < 2 specs) não dispara recomendação de taxa baixa
    single_rej = summarize_efficacy_telemetry([_rev(1, "s1", "security-reviewer", "REJECTED", "2026-12-01T01:00:00Z")], [], [])
    assert single_rej["first_pass_approval_rate"]["security-reviewer"] == 0.0
    assert single_rej["recommendations"] == []

    # Fronteiras que devem disparar recomendações individualmente
    assert len(summarize_efficacy_telemetry([], [_gap("g-open", 1, "open")], [])["recommendations"]) >= 1
    assert len(summarize_efficacy_telemetry([], [], [_gate("PreToolUse", "heavy", "blocked", 5)])["recommendations"]) >= 1
    low_rate = summarize_efficacy_telemetry(
        [_rev(1, "s1", "spec-reviewer", "APPROVED", "2026-12-01T01:00:00Z"), _rev(2, "s2", "spec-reviewer", "REJECTED", "2026-12-01T02:00:00Z")],
        [],
        [],
    )
    assert len(low_rate["recommendations"]) >= 1


_REV_ST = st.fixed_dictionaries({
    "id": st.integers(min_value=1, max_value=500), "spec_id": st.sampled_from(["", "  ", "spec-a", "spec-b", "spec-c", "spec-d"]),
    "reviewer_role": st.sampled_from(["spec-reviewer", "security-reviewer", "other-role"]), "verdict": st.sampled_from(["APPROVED", "REJECTED"]),
    "created_at": st.sampled_from(["2026-12-01T00:00:00Z", "2026-12-02T00:00:00Z", "2026-12-03T00:00:00Z"]),
})
_GAP_ST = st.fixed_dictionaries({"id": st.sampled_from(["g1", "g2", "g3", "g4"]), "blocking": st.sampled_from([0, 1, True, False]), "status": st.sampled_from(["open", "resolved", "deferred"])})
_GATE_ST = st.fixed_dictionaries({
    "gate_stage": st.sampled_from(["PreToolUse", "Stop", "verify", "review_verdict"]), "rule_code": st.sampled_from(["r1", "r2", "r3", "r4", "r5", "r6"]),
    "outcome": st.sampled_from(["blocked", "failed", "rejected", "allowed", "passed"]), "hit_count": st.integers(min_value=0, max_value=20),
})


@settings(max_examples=20, deadline=None)
@given(review_rows=st.lists(_REV_ST, max_size=12), gap_rows=st.lists(_GAP_ST, max_size=8), gate_rows=st.lists(_GATE_ST, max_size=10))
def test_efficacy_policy_property_invariants(review_rows: list[dict[str, Any]], gap_rows: list[dict[str, Any]], gate_rows: list[dict[str, Any]]) -> None:
    """0019-c3 (propriedade): invariantes numéricos e zero divisão por zero em entradas arbitrárias."""
    from suite.policies.efficacy_telemetry_policy import summarize_efficacy_telemetry

    out = summarize_efficacy_telemetry(review_rows, gap_rows, gate_rows)
    assert out["specs_audited"] >= 0
    for role in ("spec-reviewer", "security-reviewer"):
        rate = out["first_pass_approval_rate"][role]
        assert rate is None or (0.0 <= rate <= 1.0)
    assert out["avg_review_rounds_per_spec"] >= 0.0
    assert len(out["top_gate_blocks"]) <= 5
    hits = [int(item["hit_count"]) for item in out["top_gate_blocks"]]
    assert all(h > 0 for h in hits) and hits == sorted(hits, reverse=True)
    assert out["blocking_gaps"]["open"] >= 0 and out["blocking_gaps"]["resolved"] >= 0
    assert isinstance(out["recommendations"], list)


def test_workspace_doctor_efficacy_without_project_db_is_zeroed_and_readonly(tmp_path: Path) -> None:
    """0019-c4: sem .agents/project.db retorna efficacy_telemetry zerado sem criar arquivo em disco."""
    from suite.adapters.gate_telemetry_adapter import read_efficacy_telemetry_summary

    ws = tmp_path / "no_db_ws"
    ws.mkdir()
    direct = read_efficacy_telemetry_summary(ws)
    report = workspace_doctor(str(ws))
    assert report["efficacy_telemetry"] == direct
    assert direct["specs_audited"] == 0
    assert direct["first_pass_approval_rate"] == {"spec-reviewer": None, "security-reviewer": None}
    assert direct["avg_review_rounds_per_spec"] == 0.0
    assert direct["top_gate_blocks"] == []
    assert direct["blocking_gaps"] == {"open": 0, "resolved": 0}
    assert not (ws / ".agents" / "project.db").exists()
    assert not (ws / ".agents").exists()


def test_workspace_doctor_efficacy_with_populated_project_db(tmp_path: Path) -> None:
    """0019-c4: lê review_audits, reachability_gaps e gate_telemetry reais via workspace_doctor."""
    from suite.adapters.gate_telemetry_adapter import read_efficacy_telemetry_summary

    ws = tmp_path / "pop_db_ws"
    ws.mkdir()
    assert project_init(str(ws), name="efficacy-demo")["ok"] is True
    with closing(ProjectDbCoreAdapter.connect_rw(ws)) as conn:
        conn.execute("INSERT INTO specs (id, title, status, updated_at) VALUES ('spec-1', 'S1', 'completed', '2026-12-01T00:00:00Z'), ('spec-2', 'S2', 'completed', '2026-12-01T00:00:00Z');")
        conn.execute(
            "INSERT INTO review_audits (spec_id, files_digest, reviewer_role, verdict, created_at) VALUES "
            "('spec-1', 'd1', 'spec-reviewer', 'APPROVED', '2026-12-01T01:00:00Z'), "
            "('spec-2', 'd2', 'spec-reviewer', 'REJECTED', '2026-12-01T02:00:00Z'), "
            "('spec-2', 'd3', 'spec-reviewer', 'APPROVED', '2026-12-01T03:00:00Z');"
        )
        conn.execute(
            "INSERT INTO reachability_gaps (id, spec_id, title, blocking, status, updated_at) VALUES "
            "('g-open', 'spec-1', 'Gap aberto', 1, 'open', '2026-12-01T01:00:00Z'), "
            "('g-done', 'spec-2', 'Gap resolvido', 1, 'resolved', '2026-12-01T02:00:00Z'), "
            "('g-info', 'spec-2', 'Nao bloqueante', 0, 'open', '2026-12-01T02:00:00Z');"
        )
        conn.execute("INSERT INTO gate_telemetry (gate_stage, rule_code, outcome, hit_count) VALUES ('PreToolUse', 'code_hygiene_u7_ast', 'blocked', 6), ('PreToolUse', 'ok_pass', 'allowed', 10);")
        conn.commit()
        assert [r[0] for r in conn.execute("PRAGMA integrity_check;").fetchall()] == ["ok"]
        assert conn.execute("PRAGMA foreign_key_check;").fetchall() == []
    ProjectDbCoreAdapter.export_deterministic_sql(ws)

    direct = read_efficacy_telemetry_summary(ws)
    eff = workspace_doctor(str(ws))["efficacy_telemetry"]
    assert eff == direct
    assert eff["specs_audited"] == 2
    assert eff["first_pass_approval_rate"] == {"spec-reviewer": 0.5, "security-reviewer": None}
    assert eff["avg_review_rounds_per_spec"] == 1.5
    assert eff["blocking_gaps"] == {"open": 1, "resolved": 1}
    assert eff["top_gate_blocks"] == [{"gate_stage": "PreToolUse", "rule_code": "code_hygiene_u7_ast", "hit_count": 6}]
    assert len(eff["recommendations"]) >= 1


def test_agent_catalog_pruned_to_10_and_context_setup_sqlite_first() -> None:
    """0019-c1/c5: agents/context-manager.md removido, exatamente 10 agentes e context-setup sem MVI."""
    assert not (ROOT / "agents" / "context-manager.md").exists()
    assert len(list((ROOT / "agents").glob("*.md"))) == 10
    skill_text = (ROOT / "skills" / "context-setup" / "SKILL.md").read_text(encoding="utf-8")
    for forbidden in ("context-manager", "decisions-log.md", "living-notes.md", "project-intelligence.md", "<!-- Context:"):
        assert forbidden not in skill_text


def test_mvi_cleanup_removed_from_dev_policy_and_adapter() -> None:
    """0019-c2: remove validação ativa de MVI e fallbacks obsoletos de tools/dev.py, policy e adapter."""
    import suite.adapters.workspace_session_adapter as wsa_mod
    import suite.policies.context_mvi_policy as cmp_mod

    dev_text = (ROOT / "tools" / "dev.py").read_text(encoding="utf-8")
    for forbidden in ("validate_mvi_context", "collect_mvi_workspace", "docs/ARCHITECTURE.md", "specs/0001-tech.md"):
        assert forbidden not in dev_text
    assert not hasattr(cmp_mod, "validate_mvi_context")
    assert not hasattr(wsa_mod, "collect_mvi_workspace")


def test_project_migrate_legacy_still_migrates_decisions_log(tmp_path: Path) -> None:
    """0019-c2: project_migrate_legacy preserva migração de .agents/context/decisions-log.md."""
    ws = tmp_path / "legacy_ws"
    ctx_dir = ws / ".agents" / "context"
    ctx_dir.mkdir(parents=True)
    (ctx_dir / "decisions-log.md").write_text("# Decisions Log\n- **Decided (DEC-001):** Usar SQLite-first para governança.\n", encoding="utf-8")

    result = project_migrate_legacy(str(ws))
    assert result["ok"] is True
    assert result["migrated"]["decisions"] >= 1
    assert (ws / ".agents" / "project.db").is_file()
    assert (ws / ".agents" / "project.sql").is_file()
    queried = project_query(str(ws), sql="SELECT id, status FROM decisions WHERE id = 'DEC-001'")
    assert queried["ok"] is True
    assert queried["rows"] == [{"id": "DEC-001", "status": "decided"}]
    assert ProjectDbCoreAdapter.check_integrity(ws)["ok"] is True
