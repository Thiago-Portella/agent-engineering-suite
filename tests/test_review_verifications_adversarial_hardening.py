# Role: adapter
"""Testes adversariais dos achados das 2 auditorias hostis da Spec 0011 (anti-fachada, coesão, disco e SQLite)."""

from __future__ import annotations
import os, shutil, sqlite3
from contextlib import closing
from pathlib import Path
import pytest
from hypothesis import given, strategies as st
from suite.adapters.code_ref_disk_adapter import verify_code_refs_on_disk
from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter
from suite.adapters.review_verification_adapter import record_review_audit_and_verifications_atomic
from suite.adapters.verification_store_adapter import VerificationStoreAdapter
from suite.policies.review_verification_policy import MAX_CRITERIA_PER_SPEC, check_domain_scope_cohesion, evaluate_verification_completeness, normalize_and_validate_verification_rows, parse_code_ref, validate_spec_domain_scope
from suite.services.project_db_service import project_init, project_query, project_record_decision, project_sync_modules, project_upsert_criterion, project_upsert_gap, project_upsert_spec, project_upsert_vision
from suite.services.project_gate_service import evaluate_project_stop_gate
from suite.services.review_certification_service import submit_review_verdict

def _make_row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {"kind": "criterion", "target_id": "c1", "writer_ref": "src/a.py:2", "consumer_ref": "src/b.py:2", "test_ref": "tests/test_a.py:2", "outcome": "fulfilled_full", "notes": "Fluxo real auditado com escritor, consumidor e teste."}
    row.update(overrides)
    return row

def _valid_evidence() -> dict[str, object]:
    return {"reachability": ["cli -> src/b.py -> src/a.py::fn"], "orphans_checked": True, "vision_alignment": "Alinhado aos requisitos da Spec 0011.", "e2e_evidence": "pytest tests/test_a.py validou o fluxo completo."}

_ADV_WS_TPL: Path | None = None
def _seed_ws(tmp_path: Path, name: str) -> Path:
    global _ADV_WS_TPL
    ws = tmp_path / name
    if _ADV_WS_TPL is not None and _ADV_WS_TPL.is_dir():
        shutil.copytree(_ADV_WS_TPL, ws)
    else:
        (ws / "src").mkdir(parents=True, exist_ok=True); (ws / "tests").mkdir(parents=True, exist_ok=True)
        (ws / "src" / "a.py").write_text("# Role: policy\ndef fn() -> int:\n    return 1\n\n", encoding="utf-8")
        (ws / "src" / "b.py").write_text("# Role: service\ndef call_fn() -> int:\n    return 1\n", encoding="utf-8")
        (ws / "tests" / "test_a.py").write_text("# Role: adapter\ndef test_fn() -> None:\n    assert 1 == 1\n", encoding="utf-8")
        assert project_init(str(ws), name="adv", stack="python", verify_cmd="pytest")["ok"] is True
        project_sync_modules(str(ws))
        tpl = tmp_path / "_adv_tpl"; shutil.copytree(ws, tpl); _ADV_WS_TPL = tpl
    store = PresenceStoreAdapter()
    store.upsert_session("r-root", str(ws), str(ws), "m", "adv", "ACTIVE", 10.0)
    store.upsert_session("c-spec", str(ws), str(ws), "m", "", "ACTIVE", 11.0, explicit_role="spec-reviewer"); store.upsert_session("c-coder", str(ws), str(ws), "m", "", "ACTIVE", 11.0, explicit_role="coder")
    vstore = VerificationStoreAdapter(store); target = ws / "src" / "a.py"
    vstore.mark_tree_dirty("c-coder", str(target), is_new_file=True, repo_root=str(ws)); _, digest = vstore.compute_candidate_entries_and_digest([str(target)]); vstore.mark_tree_verified("c-coder", "pytest", digest)
    return ws
@pytest.fixture(scope="module")
def shared_adv_ws(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return _seed_ws(tmp_path_factory.mktemp("adv_shared"), "shared_ws")

@given(sep=st.sampled_from([",", ";", "+", "/", "|", " e ", " and ", " & "]), a=st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=3, max_size=8), b=st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=3, max_size=8))
def test_property_multi_domain_scope_always_blocked_without_override(sep: str, a: str, b: str) -> None:
    scope = f"{a}{sep}{b}"
    assert validate_spec_domain_scope(scope, has_human_override=False) != []
    assert validate_spec_domain_scope(scope, has_human_override=True) == []

def test_adversarial_overlap_inverted_enclosing_case_and_prod_test_ref() -> None:
    for c_ref in ("src/a.py:9-20", "src/a.py:8-15", "src/a.py:9-25", "src/a.py:12-14", "SRC/a.py:10-20"):
        rows, errs = normalize_and_validate_verification_rows([_make_row(writer_ref="src/a.py:10-20", consumer_ref=c_ref)])
        assert rows == [] and any("anti-fachada" in e for e in errs)
    rows_case, errs_case = normalize_and_validate_verification_rows([_make_row(writer_ref="src/a.py:2", consumer_ref="SRC/a.py:2")])
    assert rows_case == [] and any("anti-fachada" in e for e in errs_case)
    for bad_t in ("src/a.py:5", "specs/0011.md:1", "src/spec/handler.py:5"):
        rows_prod_t, errs_prod_t = normalize_and_validate_verification_rows([_make_row(test_ref=bad_t)])
        assert rows_prod_t == [] and any("caminho real de teste" in e for e in errs_prod_t)
    rows_non_str, errs_non_str = normalize_and_validate_verification_rows([_make_row(writer_ref=123), _make_row(writer_ref="")])
    assert rows_non_str == [] and sum("referência obrigatória ausente" in e for e in errs_non_str) == 2
    dup_rows, dup_errs = normalize_and_validate_verification_rows([_make_row(target_id="c1"), _make_row(target_id="C1", writer_ref="src/a.py:3", consumer_ref="src/b.py:3")])
    assert len(dup_rows) == 1 and any("duplicado" in e for e in dup_errs)
    ok_rows, ok_errs = normalize_and_validate_verification_rows([_make_row(target_id="c1", writer_ref="src/a.py:10-20", consumer_ref="src/a.py:21-25", test_ref="tests/helper_case.py:2"), _make_row(target_id="c2", writer_ref="src/a.py:10-20", consumer_ref="src/a.py:21-25", test_ref="pkg/app.spec.ts:2")])
    assert ok_errs == [] and len(ok_rows) == 2 and normalize_and_validate_verification_rows([])[1] and len(normalize_and_validate_verification_rows("not-a-list")[1]) == 1

def test_adversarial_cohesion_override_cannot_leak_across_specs(shared_adv_ws: Path) -> None:
    ws = shared_adv_ws
    project_upsert_spec(str(ws), spec_id="sp-10", title="Spec Dez", domain_scope="auth", status="draft")
    project_upsert_spec(str(ws), spec_id="sp-1", title="Spec Um", domain_scope="review-gate", status="draft")
    project_record_decision(str(ws), decision_id="dec-sp10-compact", title="Override de coesão para sp10", rationale="cohesion_override para sp10", status="decided", approved_by_human=True)
    project_record_decision(str(ws), decision_id="dec-sp10", title="Excecao de limite de criterio / coesao para sp-10", rationale="Aprovado exclusivamente para sp-10.", status="decided", approved_by_human=True)
    project_record_decision(str(ws), decision_id="dec-delim", title="Escopo delimitado da sp-1", rationale="Texto delimitado sem marcador real.", status="decided", approved_by_human=True)
    for idx in range(1, MAX_CRITERIA_PER_SPEC + 1):
        assert project_upsert_criterion(str(ws), criterion_id=f"cn-{idx}", spec_id="sp-1", given_when_then=f"GWT {idx}")["ok"] is True
        assert project_upsert_criterion(str(ws), criterion_id=f"cx-{idx}", spec_id="sp-10", given_when_then=f"GWT {idx}")["ok"] is True
    with pytest.raises(ValueError, match="Limite de coesão"):
        project_upsert_criterion(str(ws), criterion_id="cn-9", spec_id="sp-1", given_when_then="GWT 9")
    for bad_dec in ("dec-sp10", "dec-delim", "dec-sp10-compact"):
        with pytest.raises(ValueError, match=bad_dec):
            project_upsert_criterion(str(ws), criterion_id="cn-9", spec_id="sp-1", given_when_then="GWT 9", allow_oversized_decision_id=bad_dec)
    with pytest.raises(ValueError, match="dec-sp10-compact"):
        project_upsert_criterion(str(ws), criterion_id="cx-9", spec_id="sp-10", given_when_then="GWT 9", allow_oversized_decision_id="dec-sp10-compact")
    project_record_decision(str(ws), decision_id="dec-sp-1", title="Override de coesão para sp-1", rationale="Aprovado limite extra de critérios na sp-1.", status="decided", approved_by_human=True)
    assert project_upsert_criterion(str(ws), criterion_id="cn-9", spec_id="sp-1", given_when_then="GWT 9", allow_oversized_decision_id="dec-sp-1")["ok"] is True

def test_adversarial_nonexistent_spec_id_blocks_approval(tmp_path: Path) -> None:
    ws = _seed_ws(tmp_path, "missing_spec")
    res = submit_review_verdict(str(ws), "c-spec", "spec-reviewer", "APPROVED", "ok", spec_id="nao-existe", evidence=_valid_evidence(), verifications=None)
    assert res["ok"] is False and "nao-existe" in str(res.get("error", ""))
    assert project_query(str(ws), sql="SELECT id, verdict FROM review_audits")["rows"] == []
    project_upsert_spec(str(ws), spec_id="sp-draft-only", title="Rascunho", domain_scope="auth", status="draft")
    res_bypass = submit_review_verdict(str(ws), "c-spec", "spec-reviewer", "APPROVED", "ok", spec_id=None, evidence=_valid_evidence(), verifications=None)
    assert res_bypass["ok"] is False and "spec_id explícito" in str(res_bypass.get("error", ""))

def test_adversarial_cut_authorization_strict_scope_and_canonical_id(tmp_path: Path) -> None:
    ws = _seed_ws(tmp_path, "cut_auth")
    project_upsert_vision(str(ws), item_id="vis-cut", milestone="M1", domain="review-gate", title="Visao corte controlado", status="partial")
    project_upsert_spec(str(ws), spec_id="sp-outra", title="Spec Outra", domain_scope="billing", status="draft")
    project_upsert_spec(str(ws), spec_id="sp-1", title="Spec Atual", domain_scope="review-gate", vision_item_ids=["vis-cut"], rejected_alternatives=["Aprovar cortes sem lacuna formal (Rejeitada: mascara pendências)"], status="active")
    project_upsert_criterion(str(ws), criterion_id="c1", spec_id="sp-1", given_when_then="G W T", status="verified_e2e", entry_point="cli:a", e2e_evidence="ok")
    project_upsert_gap(str(ws), gap_id="gap-outra", title="Atualiza Spec", detail="Cita sp-1 mas pertence a outra spec", spec_id="sp-outra", blocking=False, status="open")
    project_upsert_gap(str(ws), gap_id="gap-global", title="Geral c1", detail="Gap global sem spec_id nem criterion_id", spec_id=None, blocking=False, status="open")
    project_record_decision(str(ws), decision_id="dec-outra", title="Atualiza Spec", rationale="Decisao de outra spec", status="decided", approved_by_human=True)
    vis_row = _make_row(kind="vision", target_id="vis-cut", writer_ref="src/a.py:3", consumer_ref="src/b.py:3")
    assert submit_review_verdict(str(ws), "c-spec", "spec-reviewer", "APPROVED", "ok", spec_id="sp-1", evidence=_valid_evidence(), verifications=[_make_row(outcome="simplified_with_cut", notes="Atualiza Spec mantendo fluxo simplificado."), vis_row])["ok"] is False
    assert submit_review_verdict(str(ws), "c-spec", "spec-reviewer", "APPROVED", "ok", spec_id="sp-1", evidence=_valid_evidence(), verifications=[_make_row(outcome="simplified_with_cut", notes="Referencia indevida a gap-outra e dec-outra."), vis_row])["ok"] is False
    assert submit_review_verdict(str(ws), "c-spec", "spec-reviewer", "APPROVED", "ok", spec_id="sp-1", evidence=_valid_evidence(), verifications=[_make_row(outcome="simplified_with_cut", notes="Tentando usar gap-global sem vínculo formal."), vis_row])["ok"] is False
    project_upsert_gap(str(ws), gap_id="gap-sp1", title="Corte controlado c1", spec_id="sp-1", criterion_id="c1", blocking=False, status="open")
    project_record_decision(str(ws), decision_id="dec-prom-cut", title="Corte aprovado sp-1 prom-ui", rationale="cut_approved na sp-1 para prom-ui", status="decided", approved_by_human=True)
    res_ok = submit_review_verdict(str(ws), "c-spec", "spec-reviewer", "APPROVED", "ok", spec_id="sp-1", evidence=_valid_evidence(), verifications=[_make_row(outcome="simplified_with_cut", notes="Autorizado formalmente via gap-sp1 aberto."), _make_row(kind="promise", target_id="prom-ui", outcome="simplified_with_cut", notes="Promessa simplificada via dec-prom-cut."), vis_row])
    assert res_ok["ok"] is True and res_ok["verifications_recorded"] == 3
    partial_errs = evaluate_verification_completeness(normalized_rows=[{"kind": "criterion", "target_id": "c1", "outcome": "simplified_with_cut", "notes": "Citando gap-sp10 sem match exato."}], required_criteria_ids={"c1"}, linked_vision_ids=set(), open_gap_targets={"gap-sp1", "   ", 123}, human_approved_cut_ids=set(), disk_ref_errors=[])  # type: ignore[arg-type] -- valida descarte de item não-string e espaços em open_gap_targets
    assert len(partial_errs) == 1

def test_adversarial_disk_binary_blank_end_and_realpath_alias(tmp_path: Path) -> None:
    ws = tmp_path / "disk_hard"
    for d in ("src", "tests", "assets"):
        (ws / d).mkdir(parents=True, exist_ok=True)
    (ws / "src" / "a.py").write_text("# Role: policy\ndef fn() -> int:\n\n    return 1\n", encoding="utf-8")
    (ws / "src" / "b.py").write_text("# Role: service\ndef call_fn() -> int:\n    return 1\n", encoding="utf-8")
    (ws / "tests" / "test_a.py").write_text("# Role: adapter\ndef test_fn() -> None:\n    assert 1 == 1\n", encoding="utf-8")
    (ws / "assets" / "bin.dat").write_bytes(b"ELF\x00\x01\x02\nline2\n")
    (ws / "assets" / "late_bin.dat").write_bytes((b"a" * 9216) + b"\x00\ntail\n")
    for rel in ("assets/bin.dat", "assets/late_bin.dat"):
        bin_errs = verify_code_refs_on_disk(ws, [("bin", rel, 1, 1)])
        assert len(bin_errs) == 1 and "binário" in bin_errs[0]
    blank_end_errs = verify_code_refs_on_disk(ws, [("end", "src/a.py", 1, 3)])
    assert len(blank_end_errs) == 1 and "final" in blank_end_errs[0] and "vazia" in blank_end_errs[0]
    ads_dev_errs = verify_code_refs_on_disk(ws, [("ads", "src/a.py:stream", 1, 1), ("sp", "src/CON .py", 1, 1), ("dot", "src/a.py.", 1, 1)])
    assert len(ads_dev_errs) == 3 and any("NTFS ADS" in e for e in ads_dev_errs) and any("reservado" in e for e in ads_dev_errs)
    triple_missing_errs = verify_code_refs_on_disk(ws, [("w", "src/a.py", 1, 1)], row_triples=[("verifications[0]", ("src/a.py", 1, 1), ("src/b.py", 1, 1), ("tests/test_a.py", 1, 1))])
    assert any("não foi previamente lida" in e for e in triple_missing_errs)
    alias_rel = "SRC/a.py"
    try:
        os.symlink(ws / "src" / "a.py", ws / "src" / "a_link.py")
        os.symlink(ws / "src" / "a.py", ws / "tests" / "test_fake_link.py")
        os.symlink(ws / "tests" / "test_a.py", ws / "src" / "fake_prod_link.py")
        alias_rel = "src/a_link.py"
        sym_role_errs = verify_code_refs_on_disk(ws, [("verifications[0].test_ref", "tests/test_fake_link.py", 1, 1), ("verifications[0].writer_ref", "src/fake_prod_link.py", 1, 1)])
        assert len(sym_role_errs) == 2 and all("anti-symlink" in e for e in sym_role_errs)
    except OSError:
        alias_rel = "SRC/a.py"
    alias_errs = verify_code_refs_on_disk(ws, [("w", "src/a.py", 1, 2), ("c", alias_rel, 2, 2), ("t", "tests/test_a.py", 2, 2)], row_triples=[("verifications[0]", ("src/a.py", 1, 2), (alias_rel, 2, 2), ("tests/test_a.py", 2, 2))])
    assert any("mesmo arquivo físico" in e for e in alias_errs)

def test_adversarial_domain_scope_consumer_atomicity_and_fk_cascade(tmp_path: Path) -> None:
    ws = _seed_ws(tmp_path, "dom_tx_fk")
    assert validate_spec_domain_scope("ab") != [] and validate_spec_domain_scope("abc") == [] and validate_spec_domain_scope("review-gate") == []
    assert check_domain_scope_cohesion(["invalido", {"id": ""}, {"id": "s1", "scope_kind": "user_facing", "domain_scope": ""}], set()) != []  # type: ignore[list-item] -- valida descarte de item não-dict e id vazio
    assert check_domain_scope_cohesion([{"id": "s1", "scope_kind": "user_facing", "domain_scope": ""}], {"s1"}) == []
    with pytest.raises(ValueError, match="múltiplos domínios"):
        project_upsert_spec(str(ws), spec_id="sp-multi", title="Multi", domain_scope="economia, combate, audio", status="active")
    assert project_query(str(ws), sql="SELECT id FROM specs WHERE id = ?", params=["sp-multi"])["rows"] == []
    project_upsert_vision(str(ws), item_id="vis-dom", milestone="M1", domain="review-gate", title="Visao dominio unico", status="partial")
    rej_dom = ["Permitir múltiplos domínios por spec (Rejeitada: destrói coesão)"]
    assert project_upsert_spec(str(ws), spec_id="sp-ok", title="Sem Domínio", scope_kind="user_facing", domain_scope="", vision_item_ids=["vis-dom"], rejected_alternatives=rej_dom, status="active")["ok"] is True
    project_upsert_criterion(str(ws), criterion_id="c1", spec_id="sp-ok", given_when_then="G W T", status="verified_e2e", entry_point="cli:ok", e2e_evidence="ok")
    vis_dom_row = _make_row(kind="vision", target_id="vis-dom", writer_ref="src/a.py:3", consumer_ref="src/b.py:3")
    res_no_dom = submit_review_verdict(str(ws), "c-spec", "spec-reviewer", "APPROVED", "ok", spec_id="sp-ok", evidence=_valid_evidence(), verifications=[_make_row(), vis_dom_row])
    assert res_no_dom["ok"] is False and "domain_scope ausente" in str(res_no_dom.get("error", ""))
    ok_empty, errs_empty = evaluate_project_stop_gate(str(ws))
    assert ok_empty is False and any("domain_scope ausente" in e for e in errs_empty)
    assert project_upsert_spec(str(ws), spec_id="sp-ok", title="Coesa", scope_kind="user_facing", domain_scope="review-gate", vision_item_ids=["vis-dom"], rejected_alternatives=rej_dom, status="active")["ok"] is True
    assert evaluate_project_stop_gate(str(ws))[0] is True
    res_val_err = submit_review_verdict(str(ws), "c-spec", "spec-reviewer", "REJECTED", "falha", spec_id="sp-ok", gaps=[{"gap_id": "", "title": ""}])
    assert res_val_err["ok"] is False and "error" in res_val_err
    with pytest.raises(ValueError, match="vision_items"):
        project_upsert_spec(str(ws), spec_id="sp-rollback", title="Atomic", domain_scope="review-gate", vision_item_ids=["vis-inexistente"], status="draft")
    assert project_query(str(ws), sql="SELECT id FROM specs WHERE id = ?", params=["sp-rollback"])["rows"] == []
    with pytest.raises(ValueError):
        record_review_audit_and_verifications_atomic(str(ws), spec_id="spec-fantasma", target_spec_id="spec-fantasma", files_digest="dig", reviewer_role="spec-reviewer", reviewer_conv_id="c-spec", verdict="APPROVED", evidence=_valid_evidence(), summary="ok", verified_rows=[dict(_make_row())])  # type: ignore[list-item] -- valida rejeição FK de spec inexistente
    _, rec_cnt = record_review_audit_and_verifications_atomic(str(ws), spec_id="sp-ok", target_spec_id="sp-ok", files_digest="dig", reviewer_role="spec-reviewer", reviewer_conv_id="c-spec", verdict="APPROVED", evidence=_valid_evidence(), summary="ok", verified_rows=[dict(_make_row()), dict(vis_dom_row)])  # type: ignore[list-item] -- dict compatível com linhas normalizadas
    assert rec_cnt == 2
    conn = ProjectDbCoreAdapter().connect_rw(ws)
    try:
        conn.execute("DELETE FROM specs WHERE id = 'sp-ok';")
        conn.commit()
        assert conn.execute("SELECT COUNT(*) AS n FROM review_verifications WHERE spec_id = 'sp-ok';").fetchone()["n"] == 0
    finally:
        conn.close()
    assert ProjectDbCoreAdapter.check_integrity(ws)["ok"] is True

def test_adversarial_round3_hardlink_devices_utf8_test_refs_cohesion_cut_audit_and_type(tmp_path: Path) -> None:
    for bad_ref in ("CON:1", "src/CON.py:1", "src/CON .py:1", "src/prn.txt:1", "src/COM1.py:1", "src/LPT9.py:1", "src/a\x01.py:1", "src/a.:1"):
        with pytest.raises(ValueError):
            parse_code_ref(bad_ref)
    with pytest.raises(ValueError, match="espaços externos"):
        parse_code_ref(" src/a.py:1")
    for field in ("writer_ref", "consumer_ref"):
        rows_t, errs_t = normalize_and_validate_verification_rows([_make_row(**{field: "tests/test_x.py:2"})])
        assert rows_t == [] and any(field in e and "teste" in e for e in errs_t)
    ws = _seed_ws(tmp_path, "round3_ws")
    bad_utf8, hard_dst = ws / "src" / "bad_utf8.py", ws / "src" / "a_hard.py"
    bad_utf8.write_bytes(b"# ok\n\xff\xfe\n")
    utf8_errs = verify_code_refs_on_disk(ws, [("u", "src/bad_utf8.py", 1, 1), ("dev", "src/CON.py", 1, 1), ("ctl", "src/a\x07.py", 1, 1)])
    assert len(utf8_errs) == 3 and any("UTF-8" in e for e in utf8_errs) and any("reservado" in e for e in utf8_errs) and any("controle" in e for e in utf8_errs)
    os.link(ws / "src" / "a.py", hard_dst)
    hard_errs = verify_code_refs_on_disk(ws, [("w", "src/a.py", 1, 2), ("c", "src/a_hard.py", 2, 2), ("t", "tests/test_a.py", 2, 2)], row_triples=[("verifications[0]", ("src/a.py", 1, 2), ("src/a_hard.py", 2, 2), ("tests/test_a.py", 2, 2))])
    assert any("mesmo arquivo físico" in e for e in hard_errs)
    bad_utf8.unlink(); hard_dst.unlink()
    with pytest.raises(ValueError, match="lista"):
        project_upsert_spec(str(ws), spec_id="sp-bad-vis", title="Bad Vis", domain_scope="review-gate", vision_item_ids="vis-1", status="draft")  # type: ignore[arg-type] -- valida rejeição de string em vision_item_ids
    project_upsert_vision(str(ws), item_id="vis-1", milestone="M1", domain="qa", title="Visao 1", status="partial")
    project_upsert_spec(str(ws), spec_id="sp-r3", title="Spec R3", domain_scope="review-gate", vision_item_ids=["vis-1"], rejected_alternatives=["Ignorar hardlinks/dispositivos (Rejeitada: permite bypass em disco)"], status="active")
    project_record_decision(str(ws), decision_id="dec-lim", title="Define limite de timeout para sp-r3", rationale="Apenas limite tecnico de sp-r3", status="decided", approved_by_human=True)
    for idx in range(1, MAX_CRITERIA_PER_SPEC + 1):
        project_upsert_criterion(str(ws), criterion_id=f"c{idx}", spec_id="sp-r3", given_when_then=f"G {idx}", status="verified_e2e", entry_point="cli:a", e2e_evidence="ok")
    with pytest.raises(ValueError, match="Limite de coesão"):
        project_upsert_criterion(str(ws), criterion_id="c9", spec_id="sp-r3", given_when_then="G 9")
    with pytest.raises(ValueError, match="dec-lim"):
        project_upsert_criterion(str(ws), criterion_id="c9", spec_id="sp-r3", given_when_then="G 9", allow_oversized_decision_id="dec-lim")
    project_record_decision(str(ws), decision_id="dec-coh-ok", title="Aprova cohesion_override para sp-r3", rationale="excecao_coesao explicita", status="decided", approved_by_human=True)
    with pytest.raises(ValueError, match="Limite de coesão"):
        project_upsert_criterion(str(ws), criterion_id="c9", spec_id="sp-r3", given_when_then="G 9")
    assert project_upsert_criterion(str(ws), criterion_id="c9", spec_id="sp-r3", given_when_then="G 9", status="verified_e2e", entry_point="cli:a", e2e_evidence="ok", allow_oversized_decision_id="dec-coh-ok")["ok"] is True
    project_upsert_gap(str(ws), gap_id="gap-only-c1", title="Corte apenas de c1", spec_id="sp-r3", criterion_id="c1", blocking=False, status="open")
    base_rows = [_make_row(kind="criterion", target_id=f"c{i}") for i in range(1, 10)] + [_make_row(kind="vision", target_id="vis-1")]
    bad_c2 = [({**r, "outcome": "simplified_with_cut", "notes": "Tentando reutilizar gap-only-c1 em c2"} if r["target_id"] == "c2" else r) for r in base_rows]
    assert submit_review_verdict(str(ws), "c-spec", "spec-reviewer", "APPROVED", "ok", spec_id="sp-r3", evidence=_valid_evidence(), verifications=bad_c2)["ok"] is False
    bad_vis = [({**r, "outcome": "simplified_with_cut", "notes": "Tentando usar dec-coh-ok sem cut_approved"} if r["target_id"] == "vis-1" else r) for r in base_rows]
    assert submit_review_verdict(str(ws), "c-spec", "spec-reviewer", "APPROVED", "ok", spec_id="sp-r3", evidence=_valid_evidence(), verifications=bad_vis)["ok"] is False
    assert evaluate_verification_completeness(normalized_rows=[{"kind": "criterion", "target_id": "c2", "outcome": "simplified_with_cut", "notes": "Cita gap-only-c1 e 999"}], required_criteria_ids={"c2"}, linked_vision_ids=set(), open_gap_targets={"c1": {"gap-only-c1"}, "c2": {"   ", 999}}, human_approved_cut_ids={}, disk_ref_errors=[]) != []  # type: ignore[dict-item] -- valida descarte de item não-string/vazio em mapa de autorizações
    ok_rows = [({**r, "outcome": "simplified_with_cut", "notes": "Corte c1 autorizado por gap-only-c1"} if r["target_id"] == "c1" else r) for r in base_rows]
    res_auto = submit_review_verdict(str(ws), "c-spec", "spec-reviewer", "APPROVED", "ok", spec_id=None, evidence=_valid_evidence(), verifications=ok_rows)
    assert res_auto["ok"] is True
    audits = project_query(str(ws), sql="SELECT spec_id, verdict FROM review_audits ORDER BY id DESC LIMIT 1")["rows"]
    assert audits and audits[0]["spec_id"] == "sp-r3" and audits[0]["verdict"] == "APPROVED"

    with closing(ProjectDbCoreAdapter.connect_rw(ws)) as conn_dir:
        conn_dir.execute("UPDATE specs SET status = 'draft' WHERE id = 'sp-r3';")
        conn_dir.execute("INSERT INTO specs (id, title, scope_kind, domain_scope, status, updated_at) VALUES ('sp-direct9', 'Direto 9', 'user_facing', 'review-gate', 'active', 'now');")
        conn_dir.executemany("INSERT INTO acceptance_criteria (id, spec_id, given_when_then, status, entry_point, e2e_evidence, updated_at) VALUES (?, 'sp-direct9', ?, 'verified_e2e', 'cli:a', 'ok', 'now');", [(f"d{i}", f"G {i}") for i in range(1, 10)])
        conn_dir.commit()
    res_direct9 = submit_review_verdict(str(ws), "c-spec", "spec-reviewer", "APPROVED", "ok", spec_id="sp-direct9", evidence=_valid_evidence(), verifications=[_make_row(kind="criterion", target_id=f"d{i}") for i in range(1, 10)])
    assert res_direct9["ok"] is False and "Limite de coesão" in str(res_direct9.get("error", ""))
    db_path = ProjectDbCoreAdapter.project_db_path(ws)
    ProjectDbCoreAdapter.project_sql_path(ws).unlink(missing_ok=True); db_path.unlink(missing_ok=True)
    with closing(sqlite3.connect(str(db_path))) as leg:
        leg.executescript("CREATE TABLE vision_items (id TEXT PRIMARY KEY, milestone TEXT, domain TEXT, title TEXT, description TEXT, status TEXT, updated_at TEXT); CREATE TABLE specs (id TEXT PRIMARY KEY, title TEXT, milestone TEXT, scope_kind TEXT, proposal TEXT, tech_notes TEXT, rejected_alternatives TEXT, status TEXT, updated_at TEXT);"); leg.commit()
    with closing(ProjectDbCoreAdapter.connect_rw(ws)) as conn_mig:
        assert "domain_scope" in {str(r[1]) for r in conn_mig.execute("PRAGMA table_info(specs);").fetchall()}
