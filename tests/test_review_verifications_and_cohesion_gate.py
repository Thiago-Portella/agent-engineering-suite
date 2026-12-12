# Role: adapter
"""Testes completos da política de auditoria linha a linha, trava anti-fachada, teto de coesão e migração v11."""

import json, shutil, sqlite3
from pathlib import Path

import pytest
from hypothesis import given, strategies as st

from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter
from suite.adapters.review_verification_adapter import ensure_v11_schema_columns, verify_code_refs_on_disk
from suite.adapters.verification_store_adapter import VerificationStoreAdapter
from suite.controllers.mcp_server import handle_jsonrpc_request
from suite.controllers.suite_cli import main as cli_main
from suite.policies.review_verification_policy import GENERIC_NOTE_PLACEHOLDERS, MAX_CRITERIA_PER_SPEC, evaluate_verification_completeness, normalize_and_validate_verification_rows, parse_code_ref, validate_spec_cohesion_limit
from suite.services.project_db_service import project_init, project_query, project_record_decision, project_sync_modules, project_upsert_criterion, project_upsert_gap, project_upsert_spec, project_upsert_vision
from suite.services.review_certification_service import submit_review_verdict


def _make_row(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "kind": "criterion",
        "target_id": "c1",
        "writer_ref": "src/writer.py:2",
        "consumer_ref": "src/consumer.py:2",
        "test_ref": "tests/test_effect.py:2",
        "outcome": "fulfilled_full",
        "notes": "Fluxo real validado do escritor ao consumidor em teste.",
    }
    base.update(overrides)
    return base


def _seed_presence(ws: Path) -> None:
    store = PresenceStoreAdapter()
    store.upsert_session("r-root", str(ws), str(ws), "m", "feat", "ACTIVE", 10.0)
    store.upsert_session("c-spec", str(ws), str(ws), "m", "", "ACTIVE", 11.0, explicit_role="spec-reviewer")
    store.upsert_session("c-coder", str(ws), str(ws), "m", "", "ACTIVE", 11.0, explicit_role="coder")
    vstore = VerificationStoreAdapter(store)
    target = ws / "src" / "writer.py"
    vstore.mark_tree_dirty("c-coder", str(target), is_new_file=True, repo_root=str(ws))
    _, digest = vstore.compute_candidate_entries_and_digest([str(target)])
    vstore.mark_tree_verified("c-coder", "pytest", digest)


_COH_WS_TPL: Path | None = None
def _seed_ws(tmp_path: Path, name: str = "ws") -> Path:
    global _COH_WS_TPL
    ws = tmp_path / name
    if _COH_WS_TPL is not None and _COH_WS_TPL.is_dir():
        shutil.copytree(_COH_WS_TPL, ws)
    else:
        (ws / "src").mkdir(parents=True, exist_ok=True); (ws / "tests").mkdir(parents=True, exist_ok=True)
        (ws / "src" / "writer.py").write_text("# Role: policy\ndef write_val() -> int:\n    return 7\n\n", encoding="utf-8")
        (ws / "src" / "consumer.py").write_text("# Role: service\ndef read_val() -> int:\n    return 7\n", encoding="utf-8")
        (ws / "tests" / "test_effect.py").write_text("# Role: adapter\ndef test_fx() -> None:\n    assert 7 == 7\n", encoding="utf-8")
        assert project_init(str(ws), name="demo", stack="python", verify_cmd="pytest")["ok"] is True
        project_sync_modules(str(ws))
        tpl = tmp_path / "_coh_tpl"; shutil.copytree(ws, tpl); _COH_WS_TPL = tpl
    _seed_presence(ws)
    return ws


def _valid_ev() -> dict[str, object]:
    return {
        "reachability": ["cli -> src/consumer.py -> src/writer.py::write_val"],
        "orphans_checked": True,
        "vision_alignment": "Alinhado ao objetivo principal da entrega v11",
        "e2e_evidence": "pytest tests/test_effect.py validou escritor e consumidor",
    }


def _call_mcp(name: str, args: dict[str, object]) -> dict[str, object]:
    resp = handle_jsonrpc_request({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})
    assert resp is not None
    return json.loads(resp["result"]["content"][0]["text"])


def _run_cli(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, object]]:
    capsys.readouterr()
    rc = cli_main(argv)
    return rc, json.loads(capsys.readouterr().out)


@given(
    start=st.integers(min_value=1, max_value=500),
    span=st.integers(min_value=0, max_value=40),
    seg=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789_", min_size=2, max_size=8).filter(lambda s: s[0].isalpha()),
)
def test_property_parse_code_ref_roundtrip_and_non_overlap(start: int, span: int, seg: str) -> None:
    end = start + span
    raw = f"src/{seg}.py:{start}" if span == 0 else f"src/{seg}.py:{start}-{end}"
    assert parse_code_ref(raw) == (f"src/{seg}.py", start, end)
    rows, errs = normalize_and_validate_verification_rows([_make_row(writer_ref=raw, consumer_ref=f"src/{seg}.py:{end + 1}")])
    assert errs == [] and len(rows) == 1 and rows[0]["writer_ref"] == raw


@given(placeholder=st.sampled_from(sorted(GENERIC_NOTE_PLACEHOLDERS)))
def test_property_placeholder_notes_always_rejected(placeholder: str) -> None:
    rows, errs = normalize_and_validate_verification_rows([_make_row(notes=placeholder)])
    assert rows == [] and any("notes" in e for e in errs)


def test_parse_code_ref_and_normalize_rows_positive_negative_and_boundaries() -> None:
    assert parse_code_ref("src/a.py:10") == ("src/a.py", 10, 10)
    assert parse_code_ref("src\\a.py:10-20") == ("src/a.py", 10, 20)
    assert parse_code_ref("src/a.py:10-10") == ("src/a.py", 10, 10)
    for bad in ("", " src/a.py:1", "../x.py:1", "src/../x.py:1", "src//a.py:1", "src/.:1", "C:/a.py:1", "/etc/passwd:1", "~/a.py:1", "src/a.py:0", "src/a.py:-1", "src/a.py:20-10", "src/a.py:01", "src/a.py"):
        with pytest.raises(ValueError):
            parse_code_ref(bad)
    with pytest.raises(ValueError):
        parse_code_ref(123)  # type: ignore[arg-type] -- valida rejeição de entrada não-string

    assert normalize_and_validate_verification_rows([])[0] == []
    assert normalize_and_validate_verification_rows(["not-a-dict"])[1]
    bad_rows = [
        _make_row(kind="invalid", target_id="x", outcome="unknown", notes="1234567"),
        _make_row(writer_ref="src/a.py:5-10", consumer_ref="src/a.py:5-10"),
        _make_row(writer_ref="src/a.py:5-10", consumer_ref="src/a.py:7-12"),
        _make_row(writer_ref="src/a.py:5-10", consumer_ref="src/a.py:10-12"),
        _make_row(writer_ref="src/a.py:5", consumer_ref="src/b.py:5", test_ref="src/a.py:5"),
        _make_row(writer_ref="src/a.py:5", consumer_ref="src/b.py:5", test_ref="src/b.py:5"),
        _make_row(writer_ref="", consumer_ref="src/b.py:5"),
    ]
    norm, errs = normalize_and_validate_verification_rows(bad_rows)
    assert norm == [] and len(errs) >= 9
    ok_rows, ok_errs = normalize_and_validate_verification_rows([_make_row(target_id="c1", notes="12345678", writer_ref="src/a.py:5-10", consumer_ref="src/a.py:11-15")])
    assert ok_errs == [] and len(ok_rows) == 1 and ok_rows[0]["writer_ref"] == "src/a.py:5-10"


def test_disk_verification_and_completeness_rules_end_to_end(tmp_path: Path) -> None:
    ws = _seed_ws(tmp_path, "disk_ws")
    project_upsert_vision(str(ws), item_id="v-1", milestone="M1", domain="qa", title="Anti fachada", status="partial")
    project_upsert_spec(
        str(ws), spec_id="sp-11", title="Spec 11", domain_scope="review-gate", vision_item_ids=["v-1"],
        rejected_alternatives=["Validar apenas por regex solto (Rejeitada: frágil sem disco)"], status="active",
    )
    project_upsert_criterion(str(ws), criterion_id="c1", spec_id="sp-11", given_when_then="G W T 1", status="verified_e2e", entry_point="cli:a", e2e_evidence="ok")
    project_upsert_criterion(str(ws), criterion_id="c2", spec_id="sp-11", given_when_then="G W T 2", status="verified_e2e", entry_point="cli:b", e2e_evidence="ok")

    disk_errs = verify_code_refs_on_disk(ws, [("a", "src/missing.py", 1, 1), ("b", "src/writer.py", 1, 999), ("c", "src/writer.py", 4, 4), ("d", "../escape.py", 1, 1)])
    assert len(disk_errs) == 4 and any("inexistente" in e for e in disk_errs) and any("excede" in e for e in disk_errs) and any("vazia" in e for e in disk_errs)

    c1_row = _make_row(kind="criterion", target_id="c1")
    c2_row = _make_row(kind="criterion", target_id="c2", writer_ref="src/writer.py:3", consumer_ref="src/consumer.py:3")
    v1_row = _make_row(kind="vision", target_id="v-1", writer_ref="src/writer.py:2-3", consumer_ref="src/consumer.py:2-3")

    assert submit_review_verdict(str(ws), "c-spec", "spec-reviewer", "APPROVED", "ok", spec_id="sp-11", evidence=_valid_ev(), verifications=[_make_row(writer_ref="src/nope.py:1"), c2_row, v1_row])["ok"] is False
    assert submit_review_verdict(str(ws), "c-spec", "spec-reviewer", "APPROVED", "ok", spec_id="sp-11", evidence=_valid_ev(), verifications=[_make_row(writer_ref="src/writer.py:999"), c2_row, v1_row])["ok"] is False
    assert submit_review_verdict(str(ws), "c-spec", "spec-reviewer", "APPROVED", "ok", spec_id="sp-11", evidence=_valid_ev(), verifications=[_make_row(writer_ref="src/writer.py:4"), c2_row, v1_row])["ok"] is False
    assert submit_review_verdict(str(ws), "c-spec", "spec-reviewer", "APPROVED", "ok", spec_id="sp-11", evidence=_valid_ev(), verifications=[_make_row(consumer_ref="src/writer.py:2"), c2_row, v1_row])["ok"] is False
    assert submit_review_verdict(str(ws), "c-spec", "spec-reviewer", "APPROVED", "ok", spec_id="sp-11", evidence=_valid_ev(), verifications=[c1_row, v1_row])["ok"] is False
    assert submit_review_verdict(str(ws), "c-spec", "spec-reviewer", "APPROVED", "ok", spec_id="sp-11", evidence=_valid_ev(), verifications=[c1_row, c2_row])["ok"] is False
    assert submit_review_verdict(str(ws), "c-spec", "spec-reviewer", "APPROVED", "ok", spec_id="sp-11", evidence=_valid_ev(), verifications=[{**c1_row, "outcome": "not_met"}, c2_row, v1_row])["ok"] is False
    assert submit_review_verdict(str(ws), "c-spec", "spec-reviewer", "APPROVED", "ok", spec_id="sp-11", evidence=_valid_ev(), verifications=[{**c1_row, "outcome": "simplified_with_cut"}, c2_row, v1_row])["ok"] is False

    # Autorização de simplified_with_cut por gap não-bloqueante aberto e por decisão humana.
    project_upsert_gap(str(ws), gap_id="gap-cut-1", title="Corte temporario c1", spec_id="sp-11", blocking=False, status="open")
    ok_gap = submit_review_verdict(str(ws), "c-spec", "spec-reviewer", "APPROVED", "ok", spec_id="sp-11", evidence=_valid_ev(), verifications=[{**c1_row, "outcome": "simplified_with_cut", "notes": "Autorizado via gap-cut-1 aberto"}, c2_row, v1_row])
    assert ok_gap["ok"] is True and ok_gap["verifications_recorded"] == 3

    project_upsert_gap(str(ws), gap_id="gap-cut-1", title="Resolvido", spec_id="sp-11", blocking=False, status="resolved")
    project_record_decision(str(ws), decision_id="dec-cut-v1", title="Corte aprovado sp-11 para v-1", rationale="cut_approved na sp-11 para v-1", status="decided", approved_by_human=True)
    ok_full = submit_review_verdict(str(ws), "c-spec", "spec-reviewer", "APPROVED", "ok", spec_id="sp-11", evidence=_valid_ev(), verifications=[c1_row, c2_row, {**v1_row, "outcome": "simplified_with_cut", "notes": "Aprovado pela decisao dec-cut-v1"}])
    assert ok_full["ok"] is True and ok_full["verifications_recorded"] == 3

    rows = project_query(str(ws), sql="SELECT kind, target_id, outcome FROM review_verifications ORDER BY id")["rows"]
    assert len(rows) == 3 and {r["target_id"] for r in rows} == {"c1", "c2", "v-1"}
    sql_dump = ProjectDbCoreAdapter.project_sql_path(ws).read_text(encoding="utf-8")
    assert "INSERT INTO review_verifications" in sql_dump and "INSERT INTO spec_vision_links" in sql_dump
    assert ProjectDbCoreAdapter.check_integrity(ws)["ok"] is True

    # Direto na policy: erro de disco + alvo por target_id direto em open_gap_targets.
    comp_errs = evaluate_verification_completeness(
        normalized_rows=[{**c1_row, "outcome": "simplified_with_cut"}],
        required_criteria_ids={"c1"}, linked_vision_ids=set(), open_gap_targets={"c1"},
        human_approved_cut_ids=set(), disk_ref_errors=["falha sintética"],
    )
    assert len(comp_errs) == 1 and "falha sintética" in comp_errs[0]


@pytest.fixture(scope="module")
def shared_coh_ws(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return _seed_ws(tmp_path_factory.mktemp("coh_shared"), "ws")


def test_spec_cohesion_limit_max_8_and_human_override(shared_coh_ws: Path) -> None:
    assert validate_spec_cohesion_limit(MAX_CRITERIA_PER_SPEC - 1, True, False) == []
    assert validate_spec_cohesion_limit(MAX_CRITERIA_PER_SPEC, False, False) == []
    assert validate_spec_cohesion_limit(MAX_CRITERIA_PER_SPEC, True, False) != []
    assert validate_spec_cohesion_limit(MAX_CRITERIA_PER_SPEC, True, True) == []

    ws = shared_coh_ws
    project_upsert_spec(str(ws), spec_id="sp-coh", title="Coesao", status="draft")
    for idx in range(1, MAX_CRITERIA_PER_SPEC + 1):
        assert project_upsert_criterion(str(ws), criterion_id=f"c{idx}", spec_id="sp-coh", given_when_then=f"GWT {idx}")["ok"] is True
    assert project_upsert_criterion(str(ws), criterion_id="c8", spec_id="sp-coh", given_when_then="GWT 8 atualizado")["ok"] is True
    with pytest.raises(ValueError, match="Limite de coesão"):
        project_upsert_criterion(str(ws), criterion_id="c9", spec_id="sp-coh", given_when_then="GWT 9")
    with pytest.raises(ValueError, match="override"):
        project_upsert_criterion(str(ws), criterion_id="c9", spec_id="sp-coh", given_when_then="GWT 9", allow_oversized_decision_id="dec-missing")

    project_record_decision(str(ws), decision_id="dec-sp-coh-9", title="Aceita cohesion_override para sp-coh", rationale="Aprovada excecao_coesao humana para sp-coh", status="decided", approved_by_human=True)
    assert project_upsert_criterion(str(ws), criterion_id="c9", spec_id="sp-coh", given_when_then="GWT 9", allow_oversized_decision_id="dec-sp-coh-9")["ok"] is True


def test_v11_migration_cli_mcp_parity_and_bool_limit_rejection(tmp_path: Path, shared_coh_ws: Path, capsys: pytest.CaptureFixture[str]) -> None:
    old_db = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(old_db))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.executescript(
        "CREATE TABLE vision_items (id TEXT PRIMARY KEY, milestone TEXT, domain TEXT, title TEXT, description TEXT, status TEXT, updated_at TEXT);"
        "CREATE TABLE specs (id TEXT PRIMARY KEY, title TEXT, milestone TEXT, scope_kind TEXT, proposal TEXT, tech_notes TEXT, rejected_alternatives TEXT, status TEXT, updated_at TEXT);"
    )
    ensure_v11_schema_columns(conn)
    ensure_v11_schema_columns(conn)
    spec_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(specs);").fetchall()}
    tables = {str(r["name"]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table';").fetchall()}
    fks = [dict(r) for r in conn.execute("PRAGMA foreign_key_list(review_verifications);").fetchall()]
    assert any(fk["table"] == "specs" and fk["from"] == "spec_id" and fk["to"] == "id" and fk["on_delete"] == "CASCADE" for fk in fks)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO review_verifications (spec_id, reviewer_conv_id, reviewer_role, kind, target_id, writer_ref, consumer_ref, test_ref, outcome) VALUES ('ghost', 'c', 'spec-reviewer', 'criterion', 'c1', 'a:1', 'b:1', 'tests/t.py:1', 'fulfilled_full');")
    conn.execute("INSERT INTO specs (id, title, status, updated_at) VALUES ('s-leg', 'Legado', 'active', 'now');")
    conn.execute("INSERT INTO review_verifications (spec_id, reviewer_conv_id, reviewer_role, kind, target_id, writer_ref, consumer_ref, test_ref, outcome) VALUES ('s-leg', 'c', 'spec-reviewer', 'criterion', 'c1', 'a:1', 'b:1', 'tests/t.py:1', 'fulfilled_full');")
    conn.execute("DELETE FROM specs WHERE id = 's-leg';")
    assert conn.execute("SELECT COUNT(*) FROM review_verifications WHERE spec_id = 's-leg';").fetchone()[0] == 0
    conn.close()
    assert "domain_scope" in spec_cols and {"spec_vision_links", "review_verifications"}.issubset(tables)

    ws = shared_coh_ws
    _seed_presence(ws)
    with pytest.raises(ValueError, match="limit inválido"):
        project_query(str(ws), sql="SELECT 1", limit=True)  # type: ignore[arg-type] -- valida rejeição explícita de bool em limit

    assert _call_mcp("project_upsert_vision", {"workspace": str(ws), "id": "vis-a", "milestone": "M1", "domain": "qa", "title": "V A"})["ok"] is True
    rc_spec, cli_spec = _run_cli([
        "project", "upsert-spec", "--workspace", str(ws), "--id", "sp-cli", "--title", "Spec CLI",
        "--domain-scope", "qa-gate", "--vision-item-ids", "vis-a",
        "--rejected-alternatives-json", json.dumps(["Manter apenas CLI sem MCP (Rejeitada: quebra paridade)"]),
        "--status", "active",
    ], capsys)
    assert rc_spec == 0 and cli_spec["domain_scope"] == "qa-gate" and cli_spec["vision_item_ids"] == ["vis-a"]
    assert project_upsert_criterion(str(ws), criterion_id="crit-1", spec_id="sp-cli", given_when_then="G W T", status="verified_e2e", entry_point="cli:x", e2e_evidence="ok")["ok"] is True

    ver_payload = [_make_row(kind="criterion", target_id="crit-1"), _make_row(kind="vision", target_id="vis-a", writer_ref="src/writer.py:3", consumer_ref="src/consumer.py:3")]
    rc_rev, cli_rev = _run_cli(["review-verdict", "--workspace", str(ws), "--conv-id", "c-spec", "--reviewer-role", "spec-reviewer", "--verdict", "APPROVED", "--spec-id", "sp-cli", "--evidence-json", json.dumps(_valid_ev()), "--verifications-json", json.dumps(ver_payload)], capsys)
    mcp_rev = _call_mcp("record_review_verdict", {"workspace": str(ws), "conv_id": "c-spec", "reviewer_role": "spec-reviewer", "verdict": "APPROVED", "spec_id": "sp-cli", "evidence": _valid_ev(), "verifications": ver_payload})
    assert rc_rev == 0 and cli_rev["ok"] is True and mcp_rev["ok"] is True and cli_rev["verifications_recorded"] == mcp_rev["verifications_recorded"] == 2
