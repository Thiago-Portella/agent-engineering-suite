# Role: adapter
"""Testes TDD da Spec 0015: memória ativa ([PROJECT-NOTES]) e telemetria de gates (gate_telemetry)."""

from __future__ import annotations

import io, json, re, sqlite3, time
from contextlib import closing, redirect_stdout
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, strategies as st

from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter
from suite.adapters.review_verification_adapter import ensure_v11_schema_columns
from suite.adapters.subagent_binding_adapter import SubagentBindingAdapter
from suite.adapters.verification_store_adapter import VerificationStoreAdapter
from suite.controllers.hook_dispatcher import dispatch_hook_event
from suite.controllers.mcp_server import dispatch_mcp_tool
from suite.controllers.suite_cli import main as suite_cli_main
from suite.policies.hook_response_policy import extract_injected_messages
from suite.services.project_db_service import project_init, project_upsert_note
from suite.services.review_certification_service import submit_review_verdict, verify_workspace_suite
from suite.services.workspace_doctor_service import workspace_doctor

REPO_ROOT = Path(__file__).resolve().parent.parent


def _note(nid: str, kind: str, priority: str, topic: str, body: str, updated_at: str) -> dict[str, Any]:
    return {"id": nid, "kind": kind, "priority": priority, "topic": topic, "body": body, "updated_at": updated_at}


def test_memory_notes_policy_ordering_truncation_and_empty() -> None:
    """0015-c1: ordena critical > high > pitfall > demais, limita a 8 notas, trunca corpo e retorna '' se vazio."""
    from suite.policies.memory_notes_policy import select_and_format_session_notes

    assert select_and_format_session_notes([]) == ""
    notes = [
        _note("n-low-1", "convention", "low", "T10", "Baixa prioridade 1", "2026-01-10T00:00:00Z"),
        _note("n-med-1", "pattern", "medium", "T9", "Media prioridade 1", "2026-01-09T00:00:00Z"),
        _note("n-pit-2", "pitfall", "low", "PitfallB", "Armadilha mais antiga", "2026-01-02T00:00:00Z"),
        _note("n-pit-1", "pitfall", "medium", "PitfallA", "Armadilha mais recente", "2026-01-08T00:00:00Z"),
        _note("n-high-b", "pattern", "high", "HighB", "Alta empate B", "2026-01-05T00:00:00Z"),
        _note("n-high-a", "pattern", "high", "HighA", "Alta empate A", "2026-01-05T00:00:00Z"),
        _note("n-crit-2", "intelligence", "critical", "CritOld", "Critica antiga", "2026-01-03T00:00:00Z"),
        _note("n-crit-1", "intelligence", "critical", "CritNew", "X" * 240, "2026-01-12T00:00:00Z"),
        _note("n-med-2", "convention", "medium", "T8", "Media recente", "2026-01-11T00:00:00Z"),
        _note("n-low-2", "pattern", "low", "T11", "Baixa mais antiga", "2026-01-01T00:00:00Z"),
    ]
    out = select_and_format_session_notes(notes, max_notes=8, max_body_chars=60, max_total_chars=900)
    assert "[PROJECT-NOTES]" in out and len(out) <= 900
    assert "X" * 100 not in out
    expected = ["CritNew", "CritOld", "HighA", "HighB", "PitfallA", "PitfallB", "T8", "T9"]
    positions = [out.index(tok) for tok in expected]
    assert positions == sorted(positions)
    assert "T10" not in out and "T11" not in out


_ID_ALPHA, _TXT_ALPHA = "abcdefghijklmnopqrstuvwxyz0123456789_-", "abcdefghijklmnopqrstuvwxyz0123456789 _-.,:;[]<>áéíóú\n\t"
@given(
    notes=st.lists(
        st.fixed_dictionaries({
            "id": st.text(alphabet=_ID_ALPHA, min_size=1, max_size=16), "kind": st.sampled_from(["intelligence", "pattern", "pitfall", "convention"]),
            "priority": st.sampled_from(["critical", "high", "medium", "low"]), "topic": st.text(alphabet=_TXT_ALPHA, min_size=1, max_size=40),
            "body": st.text(alphabet=_TXT_ALPHA, min_size=0, max_size=180), "updated_at": st.sampled_from(["2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z", "2026-01-03T00:00:00Z"]),
        }),
        min_size=0, max_size=14, unique_by=lambda n: n["id"],
    ),
    max_total_chars=st.integers(min_value=64, max_value=1400),
)
def test_memory_notes_policy_property_budget_and_determinism(notes: list[dict[str, Any]], max_total_chars: int) -> None:
    """0015-c1 (propriedade): nunca excede max_total_chars e saída é 100% determinística."""
    from suite.policies.memory_notes_policy import select_and_format_session_notes

    out_a = select_and_format_session_notes(notes, max_total_chars=max_total_chars)
    out_b = select_and_format_session_notes(list(reversed(notes)), max_total_chars=max_total_chars)
    assert len(out_a) <= max_total_chars
    assert out_a == out_b
    assert (out_a == "") == (len(notes) == 0)


def test_session_start_injects_top_8_notes_and_respects_empty_or_missing_db(tmp_path: Path) -> None:
    """0015-c1: SessionStart injeta top 8 [PROJECT-NOTES], omite sem notas e não cria DB se ausente."""
    from suite.adapters.gate_telemetry_adapter import read_top_knowledge_notes

    ws_full = tmp_path / "ws_full"
    ws_full.mkdir()
    assert project_init(str(ws_full), name="demo")["ok"] is True
    specs = [
        ("n01", "intelligence", "critical", "TopCrit1", "C1"), ("n02", "pattern", "critical", "TopCrit2", "C2"),
        ("n03", "pattern", "high", "TopHigh1", "H1"), ("n04", "convention", "high", "TopHigh2", "H2"),
        ("n05", "pitfall", "low", "TopPit1", "P1"), ("n06", "pitfall", "medium", "TopPit2", "P2"),
        ("n07", "pattern", "medium", "TopMed1", "M1"), ("n08", "convention", "medium", "TopMed2", "M2"),
        ("n09", "pattern", "low", "DropLow1", "L1"), ("n10", "convention", "low", "DropLow2", "L2"),
    ]
    for nid, kind, prio, topic, body in specs:
        project_upsert_note(str(ws_full), note_id=nid, kind=kind, priority=prio, topic=topic, body=body)
    assert len(read_top_knowledge_notes(ws_full, limit=8)) == 8
    res_full = dispatch_hook_event("session-start", {"conversationId": "c15-full", "workspacePaths": [str(ws_full)]})
    assert set(res_full.keys()) == {"injectSteps"} and "additionalContext" not in res_full and "systemMessage" not in res_full
    ctx = "\n".join(extract_injected_messages(res_full))
    assert "[PROJECT-NOTES]" in ctx
    for topic in ("TopCrit1", "TopCrit2", "TopHigh1", "TopHigh2", "TopPit1", "TopPit2", "TopMed1", "TopMed2"):
        assert topic in ctx
    assert "DropLow1" not in ctx and "DropLow2" not in ctx

    ws_empty, ws_none = tmp_path / "ws_empty", tmp_path / "ws_none"
    ws_empty.mkdir()
    ws_none.mkdir()
    assert project_init(str(ws_empty), name="empty")["ok"] is True
    res_empty = dispatch_hook_event("session-start", {"conversationId": "c15-empty", "workspacePaths": [str(ws_empty)]})
    assert set(res_empty.keys()) <= {"injectSteps"} and "additionalContext" not in res_empty and "systemMessage" not in res_empty
    assert "[PROJECT-NOTES]" not in "\n".join(extract_injected_messages(res_empty))
    assert read_top_knowledge_notes(ws_none, limit=8) == []
    res_none = dispatch_hook_event("session-start", {"conversationId": "c15-none", "workspacePaths": [str(ws_none)]})
    assert not (ws_none / ".agents" / "project.db").exists()
    assert set(res_none.keys()) <= {"injectSteps"} and "additionalContext" not in res_none and "systemMessage" not in res_none
    none_msgs = extract_injected_messages(res_none)
    assert "[PROJECT-NOTES]" not in "\n".join(none_msgs) and all("\n" not in m for m in none_msgs)


def test_prompts_and_guidelines_reference_notes_and_gate_telemetry() -> None:
    """0015-c2 & 0015-c6: prompts citam knowledge_notes (<=80 linhas); regras/skill citam 14 tabelas e gate_telemetry."""
    for rel in ("agents/coder.md", "agents/test-engineer.md"):
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert len(text.splitlines()) <= 80, f"{rel} excede 80 linhas"
        assert "knowledge_notes" in text, f"{rel} deve citar knowledge_notes"
    for rel in ("rules/AGENTS.md", "skills/closed-loop-engineering/SKILL.md"):
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert "14 Tabelas Canônicas" in text, f"{rel} deve citar 14 Tabelas Canônicas"
        assert "gate_telemetry" in text, f"{rel} deve citar gate_telemetry"


def test_gate_telemetry_schema_v12_migration_and_deterministic_dump(tmp_path: Path) -> None:
    """0015-c3: user_version==13, migração idempotente de v11 e round-trip dump->rebuild determinístico."""
    from suite.adapters.gate_telemetry_adapter import record_gate_telemetry_hit

    ws_new = tmp_path / "ws_v12"
    ws_new.mkdir()
    assert project_init(str(ws_new), name="v12")["ok"] is True
    with closing(sqlite3.connect(str(ws_new / ".agents" / "project.db"))) as conn:
        assert int(conn.execute("PRAGMA user_version;").fetchone()[0]) == 13
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='gate_telemetry';").fetchone()

    ws_leg = tmp_path / "ws_v11_legacy"
    db_leg = ws_leg / ".agents" / "project.db"
    db_leg.parent.mkdir(parents=True)
    with closing(sqlite3.connect(str(db_leg))) as conn:
        conn.execute("CREATE TABLE specs (id TEXT PRIMARY KEY, title TEXT NOT NULL);")
        conn.execute("PRAGMA user_version = 11;")
        conn.commit()
        ensure_v11_schema_columns(conn)
        ensure_v11_schema_columns(conn)
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='gate_telemetry';").fetchone()
    with closing(ProjectDbCoreAdapter.connect_rw(ws_leg)) as conn:
        assert int(conn.execute("PRAGMA user_version;").fetchone()[0]) == 13
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='gate_telemetry';").fetchone()

    assert record_gate_telemetry_hit(ws_new, "PreToolUse", "u7_forbidden_filename", "blocked") is True
    assert record_gate_telemetry_hit(ws_new, "PreToolUse", "u7_forbidden_filename", "blocked") is True
    dump_1 = ProjectDbCoreAdapter.export_deterministic_sql(ws_new).read_text(encoding="utf-8")
    dump_2 = ProjectDbCoreAdapter.export_deterministic_sql(ws_new).read_text(encoding="utf-8")
    assert dump_1 == dump_2 and "INSERT INTO gate_telemetry" in dump_1
    gt_line = dump_1.split("INSERT INTO gate_telemetry", 1)[1].splitlines()[0]
    assert re.search(r"\d{4}-\d{2}-\d{2}T", gt_line) is None
    assert "updated_at" not in gt_line

    assert project_init(str(ws_new), rebuild_from_sql=True)["ok"] is True
    with closing(sqlite3.connect(str(ws_new / ".agents" / "project.db"))) as conn:
        assert [r[0] for r in conn.execute("PRAGMA integrity_check;").fetchall()] == ["ok"]
        assert conn.execute("PRAGMA foreign_key_check;").fetchall() == []
        row = conn.execute("SELECT gate_stage, rule_code, outcome, hit_count FROM gate_telemetry;").fetchone()
        assert row == ("PreToolUse", "u7_forbidden_filename", "blocked", 2)


def test_gate_telemetry_records_blocks_without_allow_or_spontaneous_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """0015-c4: bloqueios PreToolUse/Stop/verify/REJECTED gravam hits; allow não grava; sem DB não cria DB."""
    from suite.adapters.gate_telemetry_adapter import read_gate_telemetry_summary, record_gate_telemetry_hit
    from suite.policies.gate_telemetry_policy import classify_gate_block, summarize_gate_telemetry

    assert classify_gate_block("PreToolUse", "Nome genérico proibido: utils.py")[0] == "PreToolUse"
    assert summarize_gate_telemetry([]) == {"total_blocks": 0, "by_stage": {}, "top_rules": []}

    ws = tmp_path / "ws_blocks"
    ws.mkdir()
    assert project_init(str(ws), name="blocks")["ok"] is True
    allow_payload = {"conversationId": "c15-allow", "workspacePaths": [str(ws)], "toolCall": {"name": "write_file", "args": {"Path": str(ws / "src" / "clean_policy.py"), "Content": "# Role: policy\nX = 1\n"}}}
    assert dispatch_hook_event("pre-tool", allow_payload)["decision"] == "allow"
    assert read_gate_telemetry_summary(ws)["total_blocks"] == 0

    deny_payload = {"conversationId": "c15-deny", "workspacePaths": [str(ws)], "toolCall": {"name": "write_file", "args": {"Path": str(ws / "src" / "utils.py"), "Content": "# Role: policy\nX = 1\n"}}}
    assert dispatch_hook_event("pre-tool", deny_payload)["decision"] == "deny"

    target = ws / "src" / "mod.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("# Role: policy\nA = 1\n", encoding="utf-8")
    pstore = PresenceStoreAdapter()
    VerificationStoreAdapter(store=pstore).mark_tree_dirty("c15-stop", str(target), is_new_file=True, repo_root=str(ws))
    stop_payload = {"conversationId": "c15-stop", "workspacePaths": [str(ws)], "terminationReason": "NO_TOOL_CALL", "fullyIdle": True}
    assert dispatch_hook_event("stop", stop_payload)["decision"] == "continue"

    monkeypatch.setattr("suite.services.review_certification_service.execute_full_workspace_verification", lambda **_: {"ok": False, "command": "pytest", "error": "falha simulada", "mutants_survived": 0})
    assert verify_workspace_suite(str(ws), conv_id="c15-stop")["ok"] is False

    assert submit_review_verdict(str(ws), "c15-stop", "spec-reviewer", "APPROVED", "spoof")["ok"] is False
    binder = SubagentBindingAdapter(pstore)
    binder.bind_child_session("c15-rev", "c15-stop", "spec-reviewer", time.time())
    assert submit_review_verdict(str(ws), "c15-rev", "spec-reviewer", "REJECTED", "criterio ausente")["ok"] is True
    before_approved = read_gate_telemetry_summary(ws)["total_blocks"]
    binder.bind_child_session("c15-sec", "c15-stop", "security-reviewer", time.time())
    assert submit_review_verdict(str(ws), "c15-sec", "security-reviewer", "APPROVED", "limpo")["ok"] is True
    assert read_gate_telemetry_summary(ws)["total_blocks"] == before_approved

    summary = read_gate_telemetry_summary(ws)
    assert summary["total_blocks"] >= 5
    assert {"PreToolUse", "Stop", "verify", "review_verdict"}.issubset(set(summary["by_stage"]))

    ws_nodb = tmp_path / "ws_no_db"
    ws_nodb.mkdir()
    assert record_gate_telemetry_hit(ws_nodb, "PreToolUse", "u7_forbidden_filename") is False
    nodb_payload = {"conversationId": "c15-nodb", "workspacePaths": [str(ws_nodb)], "toolCall": {"name": "write_file", "args": {"Path": str(ws_nodb / "utils.py"), "Content": "# Role: policy\nX = 1\n"}}}
    assert dispatch_hook_event("pre-tool", nodb_payload)["decision"] == "deny"
    assert not (ws_nodb / ".agents" / "project.db").exists()


def test_workspace_doctor_exposes_gate_telemetry_cli_mcp_parity_and_no_side_effects(tmp_path: Path) -> None:
    """0015-c5: workspace_doctor agrega gate_telemetry com paridade CLI == MCP e zero side-effects sem DB."""
    from suite.adapters.gate_telemetry_adapter import record_gate_telemetry_hit

    ws = tmp_path / "ws_doc"
    ws.mkdir()
    assert project_init(str(ws), name="doc")["ok"] is True
    for _ in range(3):
        assert record_gate_telemetry_hit(ws, "PreToolUse", "u7_missing_role", "blocked") is True
    assert record_gate_telemetry_hit(ws, "Stop", "stop_dirty_code", "blocked") is True

    doc_svc, doc_mcp = workspace_doctor(str(ws)), dispatch_mcp_tool("workspace_doctor", {"workspace": str(ws)})
    buf = io.StringIO()
    with redirect_stdout(buf):
        suite_cli_main(["doctor", "--workspace", str(ws)])
    doc_cli = json.loads(buf.getvalue())

    gt = doc_svc["gate_telemetry"]
    assert gt["total_blocks"] == 4
    assert gt["by_stage"] == {"PreToolUse": 3, "Stop": 1}
    assert gt["top_rules"][0]["rule_code"] == "u7_missing_role" and gt["top_rules"][0]["hit_count"] == 3
    assert doc_mcp["gate_telemetry"] == gt == doc_cli["gate_telemetry"]

    ws_clean = tmp_path / "ws_clean_nodb"
    ws_clean.mkdir()
    assert workspace_doctor(str(ws_clean))["gate_telemetry"] == {"total_blocks": 0, "by_stage": {}, "top_rules": []}
    assert list(ws_clean.iterdir()) == []
