# Role: adapter
"""Testes TDD da Spec 0012 (verificação unificada, rigor estrutural, TOCTOU e fronteiras de mutação)."""

from __future__ import annotations
import shutil, subprocess
from contextlib import closing
from pathlib import Path
from typing import Any
import pytest
from hypothesis import given, strategies as st
from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter
from suite.adapters.review_tx_validation_adapter import recheck_spec_approval_tx
from suite.adapters.review_verification_adapter import record_review_audit_and_verifications_atomic
from suite.adapters.verification_state_adapter import execute_full_workspace_verification
from suite.adapters.verification_store_adapter import VerificationStoreAdapter
from suite.adapters.verify_command_adapter import resolve_project_verify_command
from suite.policies.review_evidence_policy import evaluate_project_math_gates, validate_spec_reviewer_evidence
from suite.policies.verify_command_policy import detect_zero_test_pass, validate_verify_cmd_tokens
from suite.services.project_db_service import project_init, project_sync_modules, project_upsert_criterion, project_upsert_spec, project_upsert_vision
from suite.services.project_gate_service import evaluate_project_stop_gate
from suite.services.review_certification_service import submit_review_verdict, verify_workspace_suite
from suite.services.verification_service import evaluate_stop_gate, process_post_tool_gate, process_pre_tool_gate

def _completed(returncode: int = 0, stdout: str = "12 passed in 0.12s\n", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=["cmd"], returncode=returncode, stdout=stdout, stderr=stderr)

def _make_verif_row(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {"kind": "criterion", "target_id": "c1", "writer_ref": "src/writer.py:2", "consumer_ref": "src/consumer.py:2", "test_ref": "tests/test_effect.py:2", "outcome": "fulfilled_full", "notes": "Fluxo real verificado de ponta a ponta em disco."}
    base.update(overrides)
    return base

def _valid_evidence() -> dict[str, object]:
    return {"reachability": ["cli -> src/consumer.py -> src/writer.py::write_val"], "orphans_checked": True, "vision_alignment": "Alinhado ao objetivo de rigor estrutural da Spec 0012", "e2e_evidence": "pytest tests/test_effect.py validou escritor e consumidor"}

_TPL_WS_CACHE: dict[bool, Path] = {}
def _seed_workspace(tmp_path: Path, name: str, *, verify_cmd: str = "", init_db: bool = True, sync_mods: bool = True) -> Path:
    ws = tmp_path / name
    if init_db and not verify_cmd and sync_mods in _TPL_WS_CACHE and _TPL_WS_CACHE[sync_mods].is_dir():
        shutil.copytree(_TPL_WS_CACHE[sync_mods], ws)
        return ws
    (ws / "src").mkdir(parents=True, exist_ok=True); (ws / "tests").mkdir(parents=True, exist_ok=True)
    (ws / "src" / "writer.py").write_text("# Role: service\ndef write_val() -> int:\n    return 7\n", encoding="utf-8")
    (ws / "src" / "consumer.py").write_text("# Role: service\ndef read_val() -> int:\n    return 7\n", encoding="utf-8")
    (ws / "tests" / "test_effect.py").write_text("# Role: adapter\nimport pytest\n\ndef test_fx() -> None:\n    assert 7 == 7\n", encoding="utf-8")
    if init_db:
        assert project_init(str(ws), name=name, stack="python", verify_cmd=verify_cmd)["ok"] is True
        if sync_mods:
            project_sync_modules(str(ws))
        if not verify_cmd:
            tpl = tmp_path / f"_tpl_{int(sync_mods)}"
            shutil.copytree(ws, tpl)
            _TPL_WS_CACHE[sync_mods] = tpl
    return ws

def _seed_presence(ws: Path, *, root_id: str = "r-0012", mark_verified: bool = True) -> VerificationStoreAdapter:
    store = PresenceStoreAdapter()
    store.upsert_session(root_id, str(ws), str(ws), "m", "spec0012", "ACTIVE", 10.0)
    store.upsert_session(f"{root_id}-spec", str(ws), str(ws), "m", "", "ACTIVE", 11.0, explicit_role="spec-reviewer")
    store.upsert_session(f"{root_id}-coder", str(ws), str(ws), "m", "", "ACTIVE", 11.0, explicit_role="coder")
    vstore = VerificationStoreAdapter(store); target = ws / "src" / "writer.py"
    vstore.mark_tree_dirty(f"{root_id}-coder", str(target), is_new_file=False, repo_root=str(ws))
    if mark_verified:
        _, digest = vstore.compute_candidate_entries_and_digest([str(target)])
        vstore.mark_tree_verified(f"{root_id}-coder", "verify_full_suite", digest)
    return vstore

def _check_sqlite_integrity(ws: Path) -> None:
    with closing(ProjectDbCoreAdapter().connect_ro(ws)) as conn:
        assert conn.execute("PRAGMA integrity_check;").fetchone()[0] == "ok"
        assert conn.execute("PRAGMA foreign_key_check;").fetchall() == []


@pytest.fixture(scope="module")
def _c1_shared_ws(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return _seed_workspace(tmp_path_factory.mktemp("c1_mod"), "c1_shell", init_db=False)
@pytest.mark.parametrize("shell_cmd", ["pytest", "npm test", "cargo test", "go test ./...", "dotnet test", "python tools/dev.py check"])
def test_c1_run_command_tests_never_clear_dirty_code_or_unlock_stop_gate(_c1_shared_ws: Path, shell_cmd: str) -> None:
    ws = _c1_shared_ws; vstore = _seed_presence(ws, root_id="r-c1", mark_verified=False)
    before = vstore.get_tree_state("r-c1")
    assert before["dirty_code"] is True; assert before["last_verified_digest"] == ""
    assert process_pre_tool_gate({"conversationId": "r-c1", "workspacePaths": [str(ws)], "toolCall": {"name": "run_command", "args": {"CommandLine": shell_cmd}}})["decision"] == "allow"
    process_post_tool_gate({"conversationId": "r-c1", "workspacePaths": [str(ws)], "toolCall": {"name": "run_command", "args": {"CommandLine": shell_cmd}}, "error": ""})
    after = vstore.get_tree_state("r-c1")
    assert after["dirty_code"] is True; assert after["last_verified_digest"] == ""
    stop_res = evaluate_stop_gate({"conversationId": "r-c1", "workspacePaths": [str(ws)], "terminationReason": "NO_TOOL_CALL"})
    assert stop_res["decision"] == "continue"; reason_low = str(stop_res.get("reason") or "").lower()
    assert "verify_full_suite" in reason_low or "suite-cli verify" in reason_low
def test_c1_only_verify_workspace_suite_clears_dirty_code_and_unlocks_stop_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = _seed_workspace(tmp_path, "c1_official", init_db=False); vstore = _seed_presence(ws, root_id="r-c1-ok", mark_verified=False)
    monkeypatch.setattr("suite.adapters.verification_state_adapter.resolve_real_python_executable", lambda: "python")
    monkeypatch.setattr("suite.adapters.verification_state_adapter.run_silent", lambda argv, **kw: _completed(0, "5 passed in 0.05s\n"))
    res = verify_workspace_suite(str(ws), conv_id="r-c1-ok")
    assert res["ok"] is True
    after = vstore.get_tree_state("r-c1-ok")
    assert after["dirty_code"] is False; assert after["last_verified_digest"] == res["files_digest"]; assert after["last_verified_digest"] != ""
    assert evaluate_stop_gate({"conversationId": "r-c1-ok", "workspacePaths": [str(ws)], "terminationReason": "NO_TOOL_CALL"})["decision"] == "allow"
def test_c2_validate_verify_cmd_tokens_positive_negative_and_boundaries() -> None:
    for valid_tokens in (["python", "tools/dev.py", "check"], ["pytest", "-q"], ["npm", "test"], ("cargo", "test")):
        ok, msg = validate_verify_cmd_tokens(valid_tokens)
        assert ok is True, f"Esperava válido para {valid_tokens!r}, obteve: {msg}"
    for bad_tokens in ([], [""], ["   "], ["-c", "test"], ["--eval=runner", "check"], ["-command=runner", "check"], ["pytest", ";", "rm", "-rf", "/"], ["pytest", "&&", "echo", "ok"], ["pytest", "||", "true"], ["pytest", "|", "cat"], ["pytest", "`whoami`"], ["pytest", "$(id)"], ["python", "-c", "print('ok')"], ["node", "-e", "process.exit(0)"], ["node", "--eval=process.exit(0)"], ["powershell", "-command", "exit 0"], ["powershell", "-Command", "Write-Host ok"], ["powershell", "-command=exit"]):
        ok, msg = validate_verify_cmd_tokens(bad_tokens)
        assert ok is False, f"Esperava rejeição para {bad_tokens!r}"
        assert isinstance(msg, str) and len(msg.strip()) > 0


def test_c2_resolve_and_execute_verify_cmd_precedence_rejection_and_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("suite.adapters.verification_state_adapter.resolve_real_python_executable", lambda: "python")
    ws_custom = _seed_workspace(tmp_path, "c2_custom", sync_mods=False)
    with closing(ProjectDbCoreAdapter().connect_rw(ws_custom)) as conn:
        conn.execute("INSERT OR REPLACE INTO project_meta (key, value, updated_at) VALUES ('verify_cmd', ?, '2026-12-12T00:00:00Z');", ("pytest -q --maxfail=1",)); conn.commit()
    (ws_custom / "Cargo.toml").write_text('[package]\nname = "demo"\nversion = "0.1.0"\n', encoding="utf-8")
    cmd_tokens, err_msg = resolve_project_verify_command(ws_custom)
    assert err_msg is None; assert cmd_tokens is not None and (cmd_tokens[0].lower().endswith("pytest") or "pytest" in " ".join(cmd_tokens).lower())
    captured_argvs: list[list[str]] = []
    monkeypatch.setattr("suite.adapters.verification_state_adapter.run_silent", lambda argv, **kw: (captured_argvs.append(list(argv)) or _completed(0, "3 passed in 0.03s\n")))
    res_custom = execute_full_workspace_verification(str(ws_custom), [], [])
    assert res_custom["ok"] is True; assert captured_argvs and any("--maxfail=1" in argv for argv in captured_argvs); assert all("cargo" not in " ".join(argv).lower() for argv in captured_argvs)

    ws_unsafe = _seed_workspace(tmp_path, "c2_unsafe", sync_mods=False)
    with closing(ProjectDbCoreAdapter().connect_rw(ws_unsafe)) as conn:
        conn.execute("INSERT OR REPLACE INTO project_meta (key, value, updated_at) VALUES ('verify_cmd', ?, '2026-12-12T00:00:00Z');", ("python -c \"print('ok')\"",)); conn.commit()
    unsafe_tokens, unsafe_err = resolve_project_verify_command(ws_unsafe)
    assert unsafe_tokens is None; assert unsafe_err is not None and len(unsafe_err.strip()) > 0
    called_for_unsafe = False
    def _fail_if_called(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal called_for_unsafe; called_for_unsafe = True; return _completed(0, "1 passed\n")
    monkeypatch.setattr("suite.adapters.verification_state_adapter.run_silent", _fail_if_called)
    res_unsafe = execute_full_workspace_verification(str(ws_unsafe), [], [])
    assert res_unsafe["ok"] is False; assert called_for_unsafe is False; assert res_unsafe.get("error")

    ws_fallback = _seed_workspace(tmp_path, "c2_fallback", sync_mods=False)
    fb_tokens, fb_err = resolve_project_verify_command(ws_fallback)
    assert fb_tokens is None and fb_err is None
    ws_no_db = tmp_path / "c2_no_db"; ws_no_db.mkdir()
    nd_tokens, nd_err = resolve_project_verify_command(ws_no_db)
    assert nd_tokens is None and nd_err is None
    captured_fb: list[list[str]] = []
    monkeypatch.setattr("suite.adapters.verification_state_adapter.run_silent", lambda argv, **kw: (captured_fb.append(list(argv)) or _completed(0, "2 passed in 0.02s\n")))
    res_fb = execute_full_workspace_verification(str(ws_fallback), [], [])
    assert res_fb["ok"] is True; assert captured_fb and any("pytest" in part.lower() for argv in captured_fb for part in argv)


@pytest.mark.parametrize("stdout,stderr", [("collected 0 items\n", ""), ("==== no tests ran in 0.01s ====\n", ""), ("", "Ran 0 tests in 0.000s\n\nOK\n"), ("0 passed in 0.01s\n", ""), ("running 0 tests\n\ntest result: ok. 0 passed; 0 failed;\n", ""), ("?   \tgithub.com/acme/pkg\t[no test files]\n", ""), ("Total tests: 0\n", ""), ("No tests found, exiting with code 0\n", "")])
def test_c3_detect_zero_test_pass_blocks_zero_test_outputs(stdout: str, stderr: str) -> None:
    reason = detect_zero_test_pass(stdout, stderr)
    assert reason is not None and isinstance(reason, str) and len(reason.strip()) > 0
@pytest.mark.parametrize("stdout,stderr", [("12 passed in 0.4s\n", ""), ("10 passed, 0 failed in 0.2s\n", ""), ("running 5 tests\ntest a ... ok\ntest result: ok. 5 passed; 0 failed\nDoc-tests my_crate\nrunning 0 tests\ntest result: ok. 0 passed; 0 failed\n", ""), ("ALL CHECKS OK\n", ""), ("", "")])
def test_c3_detect_zero_test_pass_allows_legitimate_outputs(stdout: str, stderr: str) -> None:
    assert detect_zero_test_pass(stdout, stderr) is None
@given(stdout=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789 \n\t:;-_[]()./", max_size=60), stderr=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789 \n\t:;-_[]()./", max_size=60))
def test_c3_property_detect_zero_test_pass_is_deterministic(stdout: str, stderr: str) -> None:
    first, second = detect_zero_test_pass(stdout, stderr), detect_zero_test_pass(stdout, stderr)
    assert first == second; assert first is None or (isinstance(first, str) and len(first.strip()) > 0)
def test_c3_execute_full_workspace_verification_fails_on_zero_test_pass_and_keeps_dirty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = _seed_workspace(tmp_path, "c3_zero_int", init_db=False); vstore = _seed_presence(ws, root_id="r-c3", mark_verified=False)
    monkeypatch.setattr("suite.adapters.verification_state_adapter.resolve_real_python_executable", lambda: "python")
    monkeypatch.setattr("suite.adapters.verification_state_adapter.run_silent", lambda argv, **kw: _completed(0, "collected 0 items\n\nno tests ran in 0.01s\n"))
    res = verify_workspace_suite(str(ws), conv_id="r-c3")
    assert res["ok"] is False; assert res.get("error"); assert vstore.get_tree_state("r-c3")["dirty_code"] is True
def test_c4_evaluate_project_math_gates_blocks_incomplete_active_spec_and_allows_complete() -> None:
    valid_spec = {"id": "sp-12", "status": "active", "scope_kind": "user_facing", "rejected_alternatives": '["Abordagem alternativa rejeitada"]', "vision_item_ids": ["v-1"]}
    valid_crit = {"id": "c1", "spec_id": "sp-12", "status": "verified_e2e", "entry_point": "cli:verify", "e2e_evidence": "pytest tests/test_effect.py executou cenário real"}
    ok_full, errs_full = evaluate_project_math_gates(active_specs=[valid_spec], criteria=[valid_crit], open_gaps=[], disk_modules=set(), db_modules=set())
    assert ok_full is True and errs_full == []
    ok_no_crit, errs_no_crit = evaluate_project_math_gates(active_specs=[valid_spec], criteria=[], open_gaps=[], disk_modules=set(), db_modules=set())
    assert ok_no_crit is False; assert any("sp-12" in e and ("critério" in e.lower() or "criterio" in e.lower()) for e in errs_no_crit)
    for bad_rej in ("[]", ["", "   "], ""):
        ok_rej, errs_rej = evaluate_project_math_gates(active_specs=[{**valid_spec, "rejected_alternatives": bad_rej}], criteria=[valid_crit], open_gaps=[], disk_modules=set(), db_modules=set())
        assert ok_rej is False; assert any("rejected_alternatives" in e.lower() or "alternativa" in e.lower() for e in errs_rej)
    ok_vis, errs_vis = evaluate_project_math_gates(active_specs=[{**valid_spec, "vision_item_ids": []}], criteria=[valid_crit], open_gaps=[], disk_modules=set(), db_modules=set())
    assert ok_vis is False; assert any("vision" in e.lower() or "visão" in e.lower() or "visao" in e.lower() for e in errs_vis)
def test_c4_stop_gate_and_submit_review_block_active_spec_missing_structural_items(tmp_path: Path) -> None:
    ws = _seed_workspace(tmp_path, "c4_e2e"); _seed_presence(ws, root_id="r-c4", mark_verified=True)
    project_upsert_vision(str(ws), item_id="v-1", milestone="M1", domain="rigor", title="Visao 0012", status="partial")
    project_upsert_spec(str(ws), spec_id="sp-12", title="Spec Incompleta", domain_scope="verify-rigor", rejected_alternatives=[], vision_item_ids=[], status="active")
    ok_stop, stop_errs = evaluate_project_stop_gate(str(ws)); joined_stop = " | ".join(stop_errs).lower()
    assert ok_stop is False; assert "critério" in joined_stop or "criterio" in joined_stop; assert "rejected_alternatives" in joined_stop or "alternativa" in joined_stop; assert "vision" in joined_stop or "visão" in joined_stop or "visao" in joined_stop
    assert submit_review_verdict(str(ws), "r-c4-spec", "spec-reviewer", "APPROVED", "tentativa com spec incompleta", spec_id="sp-12", evidence=_valid_evidence(), verifications=[_make_verif_row()])["ok"] is False
    project_upsert_spec(str(ws), spec_id="sp-12", title="Spec Sem Rej e Sem Vision", domain_scope="verify-rigor", rejected_alternatives=["   ", ""], vision_item_ids=[], status="active")
    project_upsert_criterion(str(ws), criterion_id="c1", spec_id="sp-12", given_when_then="Dado X quando Y entao Z", status="verified_e2e", entry_point="cli:verify", e2e_evidence="pytest tests/test_effect.py validou fluxo completo")
    ok_stop2, stop_errs2 = evaluate_project_stop_gate(str(ws)); joined2 = " | ".join(stop_errs2).lower()
    assert ok_stop2 is False; assert "rejected_alternatives" in joined2 or "alternativa" in joined2; assert "vision" in joined2 or "visão" in joined2 or "visao" in joined2
    assert submit_review_verdict(str(ws), "r-c4-spec", "spec-reviewer", "APPROVED", "ainda sem rej/vision", spec_id="sp-12", evidence=_valid_evidence(), verifications=[_make_verif_row()])["ok"] is False
    _check_sqlite_integrity(ws)
def test_c5_upsert_criterion_rejects_verified_e2e_without_entry_point_or_e2e_evidence(tmp_path: Path) -> None:
    ws = _seed_workspace(tmp_path, "c5_upsert", sync_mods=False)
    project_upsert_vision(str(ws), item_id="v-1", milestone="M1", domain="rigor", title="Visao", status="partial")
    project_upsert_spec(str(ws), spec_id="sp-c5", title="Spec C5", domain_scope="verify-rigor", rejected_alternatives=["Alternativa rejeitada A"], vision_item_ids=["v-1"], status="active")
    with pytest.raises(ValueError, match="entry_point"):
        project_upsert_criterion(str(ws), criterion_id="c-no-ep", spec_id="sp-c5", given_when_then="Dado X quando Y entao Z", status="verified_e2e", entry_point="", e2e_evidence="pytest validou o caso real")
    with pytest.raises(ValueError, match="e2e_evidence"):
        project_upsert_criterion(str(ws), criterion_id="c-no-ev", spec_id="sp-c5", given_when_then="Dado X quando Y entao Z", status="verified_e2e", entry_point="cli:verify", e2e_evidence="")
    with pytest.raises(ValueError, match="e2e_evidence"):
        project_upsert_criterion(str(ws), criterion_id="c-blank-ev", spec_id="sp-c5", given_when_then="Dado X quando Y entao Z", status="verified_e2e", entry_point="cli:verify", e2e_evidence="   ")
    assert project_upsert_criterion(str(ws), criterion_id="c-ok", spec_id="sp-c5", given_when_then="Dado X quando Y entao Z", status="verified_e2e", entry_point="cli:verify", e2e_evidence="pytest tests/test_effect.py confirmou efeito real")["ok"] is True
    _check_sqlite_integrity(ws)


@pytest.mark.parametrize("scope_kind", ["user_facing", "foundation_scope"])
def test_c5_direct_sqlite_verified_e2e_without_evidence_blocked_in_math_and_stop_gates(tmp_path: Path, scope_kind: str) -> None:
    ws = _seed_workspace(tmp_path, f"c5_direct_{scope_kind}")
    project_upsert_vision(str(ws), item_id="v-1", milestone="M1", domain="rigor", title="Visao", status="partial")
    project_upsert_spec(str(ws), spec_id="sp-direct", title="Spec Direct", scope_kind=scope_kind, domain_scope="verify-rigor", rejected_alternatives=["Alternativa descartada"], vision_item_ids=["v-1"], status="active")
    with closing(ProjectDbCoreAdapter().connect_rw(ws)) as conn:
        conn.execute("INSERT INTO acceptance_criteria (id, spec_id, given_when_then, status, entry_point, e2e_evidence, vision_item_id, updated_at) VALUES (?, ?, ?, 'verified_e2e', ?, '', 'v-1', '2026-12-12T00:00:00Z');", ("c-sql", "sp-direct", "Dado X quando Y entao Z", "cli:verify")); conn.commit()
    ok_math, math_errs = evaluate_project_math_gates(active_specs=[{"id": "sp-direct", "status": "active", "scope_kind": scope_kind, "rejected_alternatives": '["Alternativa descartada"]', "vision_item_ids": ["v-1"]}], criteria=[{"id": "c-sql", "spec_id": "sp-direct", "status": "verified_e2e", "entry_point": "cli:verify", "e2e_evidence": ""}], open_gaps=[], disk_modules=set(), db_modules=set())
    assert ok_math is False; assert any("e2e_evidence" in e.lower() for e in math_errs)
    ok_stop, stop_errs = evaluate_project_stop_gate(str(ws))
    assert ok_stop is False; assert any("e2e_evidence" in e.lower() for e in stop_errs)
    _check_sqlite_integrity(ws)
@pytest.mark.parametrize("tamper_sql,expected_fragment", [("UPDATE specs SET rejected_alternatives = '[]' WHERE id = 'sp-tx';", "alternativa"), ("DELETE FROM spec_vision_links WHERE spec_id = 'sp-tx';", "vis"), ("UPDATE acceptance_criteria SET e2e_evidence = '' WHERE id = 'c1';", "e2e_evidence")])
def test_c6_transactional_recheck_blocks_toctou_tampering_before_commit(tmp_path: Path, tamper_sql: str, expected_fragment: str) -> None:
    ws = _seed_workspace(tmp_path, f"c6_tx_{abs(hash(tamper_sql)) % 10000}", sync_mods=False)
    project_upsert_vision(str(ws), item_id="v-1", milestone="M1", domain="rigor", title="Visao TX", status="partial")
    project_upsert_spec(str(ws), spec_id="sp-tx", title="Spec TX", domain_scope="verify-rigor", rejected_alternatives=["Alternativa rejeitada TX"], vision_item_ids=["v-1"], status="active")
    project_upsert_criterion(str(ws), criterion_id="c1", spec_id="sp-tx", given_when_then="Dado TX quando commit entao revalida", status="verified_e2e", entry_point="cli:verify", e2e_evidence="pytest tests/test_effect.py validou atomicidade", vision_item_id="v-1")
    verified_rows = [{"kind": "criterion", "target_id": "c1", "writer_ref": "src/writer.py:2", "consumer_ref": "src/consumer.py:2", "test_ref": "tests/test_effect.py:2", "outcome": "fulfilled_full", "notes": "Fluxo real verificado antes da mutacao TOCTOU."}, {"kind": "vision", "target_id": "v-1", "writer_ref": "src/writer.py:2-3", "consumer_ref": "src/consumer.py:2-3", "test_ref": "tests/test_effect.py:2", "outcome": "fulfilled_full", "notes": "Visao vinculada verificada antes da mutacao TOCTOU."}]
    with closing(ProjectDbCoreAdapter().connect_rw(ws)) as conn:
        conn.execute(tamper_sql); conn.commit()
    with closing(ProjectDbCoreAdapter().connect_rw(ws)) as conn:
        with pytest.raises(ValueError) as direct_exc:
            recheck_spec_approval_tx(conn, "sp-tx", verified_rows=verified_rows, incoming_gaps=None)
        assert expected_fragment in str(direct_exc.value).lower() or "rejected_alternatives" in str(direct_exc.value).lower()
    with pytest.raises(ValueError) as atomic_exc:
        record_review_audit_and_verifications_atomic(ws, spec_id="sp-tx", target_spec_id="sp-tx", files_digest="deadbeef1234", reviewer_role="spec-reviewer", reviewer_conv_id="conv-tx", verdict="APPROVED", evidence=_valid_evidence(), summary="Aprovacao com snapshot obsoleto", gaps=None, verified_rows=verified_rows)
    assert expected_fragment in str(atomic_exc.value).lower() or "rejected_alternatives" in str(atomic_exc.value).lower()
    with closing(ProjectDbCoreAdapter().connect_ro(ws)) as conn:
        assert conn.execute("SELECT id FROM review_audits;").fetchall() == []; assert conn.execute("SELECT id FROM review_verifications;").fetchall() == []
    _check_sqlite_integrity(ws)
def test_review_evidence_policy_mutation_boundaries() -> None:
    ok_ed, msg_ed = validate_spec_reviewer_evidence("APPROVED", "spec-reviewer", {})
    assert ok_ed is False and "ausente" in msg_ed.lower(); assert validate_spec_reviewer_evidence("APPROVED", "spec-reviewer", "invalido")[0] is False  # type: ignore[arg-type] -- rejeição não-dict
    base_ev = {"reachability": ["cli -> service -> handler::run"], "orphans_checked": True, "vision_alignment": "Alinhado ao marco M2 do projeto", "e2e_evidence": "pytest e2e completo validado"}
    assert validate_spec_reviewer_evidence("APPROVED", "spec-reviewer", {**base_ev, "reachability": "cli -> service -> handler"})[0] is False; assert validate_spec_reviewer_evidence("APPROVED", "spec-reviewer", {**base_ev, "reachability": []})[0] is False
    ok_fe, msg_fe = validate_spec_reviewer_evidence("APPROVED", "spec-reviewer", {**base_ev, "e2e_evidence": ""}, active_spec_scope="foundation_scope")
    assert ok_fe is False and "foundation_scope" in msg_fe
    ok_ue, msg_ue = validate_spec_reviewer_evidence("APPROVED", "spec-reviewer", {**base_ev, "e2e_evidence": ""}, active_spec_scope="user_facing")
    assert ok_ue is False and "evidência E2E real" in msg_ue
    assert validate_spec_reviewer_evidence("APPROVED", "spec-reviewer", {**base_ev, "e2e_evidence": "curto"}, active_spec_scope="foundation_scope")[0] is False; assert validate_spec_reviewer_evidence("APPROVED", "spec-reviewer", {**base_ev, "e2e_evidence": "foundation_scope"}, active_spec_scope="foundation_scope")[0] is True
    active_f = [{"id": "sp-f", "status": "active", "scope_kind": "foundation_scope", "rejected_alternatives": ["Alternativa rejeitada"], "vision_item_ids": ["v1"]}]
    crit_f = [{"id": "c-f", "spec_id": "sp-f", "status": "foundation_deferred"}]
    assert evaluate_project_math_gates(active_specs=active_f, criteria=crit_f, open_gaps=[{"id": "g-crit", "status": "open", "blocking": False, "criterion_id": "c-f"}], disk_modules={"src/a.py"}, db_modules={"src/a.py"}) == (True, [])
    assert evaluate_project_math_gates(active_specs=active_f, criteria=crit_f, open_gaps=[{"id": "g-spec", "status": "open", "blocking": False, "spec_id": "sp-f"}], disk_modules={"src/a.py"}, db_modules={"src/a.py"}) == (True, [])
    ok_other, errs_other = evaluate_project_math_gates(active_specs=["nao-dict", {"id": "sp-draft", "status": "draft"}, *active_f], criteria=crit_f, open_gaps=["gap-nao-dict", {"id": "g-closed", "status": "resolved", "blocking": False, "spec_id": "sp-f", "criterion_id": "c-f"}, {"id": "g-other", "status": "open", "blocking": False, "spec_id": "sp-outra", "criterion_id": "c-outro"}], disk_modules={"src/a.py"}, db_modules={"src/a.py"})  # type: ignore[list-item] -- valida descarte de item não-dict
    assert ok_other is False and any("sem lacuna aberta vinculada" in e for e in errs_other)
    ok_blk, errs_blk = evaluate_project_math_gates(active_specs=active_f, criteria=crit_f, open_gaps=[{"gap_id": "g-alt-key", "status": "open", "blocking": 1, "spec_id": "sp-f"}, {"status": "open", "blocking": True, "spec_id": "sp-f"}], disk_modules={"src/a.py"}, db_modules={"src/a.py"})
    assert ok_blk is False; blk_msg = " ".join(errs_blk); assert "g-alt-key" in blk_msg and "gap#1" in blk_msg
