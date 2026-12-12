# Role: adapter
"""Testes de rigor matemático de revisão, anti-assinatura-cruzada, sandbox read-only e Stop Gate SQLite."""

import shutil
from pathlib import Path

from hypothesis import given, strategies as st

from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter
from suite.adapters.verification_store_adapter import VerificationStoreAdapter
from suite.policies.agent_gate_policy import is_safe_readonly_command, is_safe_readonly_mcp_tool
from suite.policies.review_evidence_policy import (
    GENERIC_PLACEHOLDERS,
    evaluate_project_math_gates,
    validate_spec_reviewer_evidence,
)
from suite.services.project_db_service import (
    project_init, project_query, project_sync_modules,
    project_upsert_criterion, project_upsert_gap, project_upsert_spec, project_upsert_vision,
)
from suite.services.project_gate_service import evaluate_project_stop_gate
from suite.services.review_certification_service import submit_review_verdict
from suite.services.verification_service import evaluate_stop_gate, process_pre_tool_gate


_REV_WS_TPL: Path | None = None
def _seed_workspace_and_tree(tmp_path: Path) -> tuple[Path, Path, str]:
    global _REV_WS_TPL
    ws = tmp_path / "proj"
    src_mod = ws / "src" / "core_policy.py"
    if _REV_WS_TPL is not None and _REV_WS_TPL.is_dir():
        shutil.copytree(_REV_WS_TPL, ws)
    else:
        cons_mod, test_mod = ws / "src" / "core_service.py", ws / "tests" / "test_e2e.py"
        src_mod.parent.mkdir(parents=True, exist_ok=True); test_mod.parent.mkdir(parents=True, exist_ok=True)
        src_mod.write_text("# Role: policy\ndef calc(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
        cons_mod.write_text("# Role: service\ndef run_calc(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
        test_mod.write_text("# Role: adapter\ndef test_calc() -> None:\n    assert True\n", encoding="utf-8")
        assert project_init(str(ws), name="demo", stack="python", verify_cmd="pytest")["ok"] is True
        tpl = tmp_path / "_rev_tpl"; shutil.copytree(ws, tpl); _REV_WS_TPL = tpl
    store, root_id = PresenceStoreAdapter(), "root-orch"
    store.upsert_session(root_id, str(ws), str(ws), "m", "feature", "ACTIVE", 100.0)
    for cid, role in (("child-spec", "spec-reviewer"), ("child-sec", "security-reviewer"), ("child-coder", "coder")):
        store.upsert_session(cid, str(ws), str(ws), "m", "", "ACTIVE", 101.0, explicit_role=role)
    vstore = VerificationStoreAdapter(store)
    vstore.mark_tree_dirty("child-coder", str(src_mod), is_new_file=True, repo_root=str(ws))
    _, digest = vstore.compute_candidate_entries_and_digest([str(src_mod)])
    vstore.mark_tree_verified("child-coder", "pytest", digest)
    return ws, src_mod, root_id


def _valid_evidence() -> dict[str, object]:
    return {
        "reachability": ["cli -> service -> src/core_policy.py::calc"], "orphans_checked": True,
        "vision_alignment": "Alinhado ao marco M1 descrito no roadmap do projeto",
        "e2e_evidence": "pytest tests/test_e2e.py passou cobrindo calc via CLI real",
    }


def _valid_verifs(target_id: str, vision_id: str | None = None) -> list[dict[str, str]]:
    rows = [{"kind": "criterion", "target_id": target_id, "writer_ref": "src/core_policy.py:2", "consumer_ref": "src/core_service.py:2", "test_ref": "tests/test_e2e.py:2", "outcome": "fulfilled_full", "notes": "Verificado escritor, consumidor e teste real em disco."}]
    if vision_id:
        rows.append({"kind": "vision", "target_id": vision_id, "writer_ref": "src/core_policy.py:2-3", "consumer_ref": "src/core_service.py:2-3", "test_ref": "tests/test_e2e.py:2-3", "outcome": "fulfilled_full", "notes": "Item de visão coberto no fluxo real verificado em disco."})
    return rows


def test_spec_reviewer_evidence_gate_blocks_missing_and_invalid(tmp_path: Path) -> None:
    ws, _, _ = _seed_workspace_and_tree(tmp_path)
    project_sync_modules(str(ws))
    project_upsert_vision(str(ws), item_id="vis-1", milestone="M1", domain="core-cli", title="Fluxo CLI completo", status="partial")
    project_upsert_spec(str(ws), spec_id="sp-1", title="Fluxo CLI", scope_kind="user_facing", domain_scope="core-cli", vision_item_ids=["vis-1"], rejected_alternatives=["Script solto sem política pura (Rejeitada: acopla IO)"], status="active")
    project_upsert_criterion(str(ws), criterion_id="ac-1", spec_id="sp-1", given_when_then="Given x When calc Then x+1", status="verified_e2e", entry_point="cli:calc", e2e_evidence="teste e2e verde")

    no_ev = submit_review_verdict(str(ws), "child-spec", "spec-reviewer", "APPROVED", "ok", spec_id="sp-1")
    assert no_ev["ok"] is False and "ausente" in no_ev["error"].lower()

    bad_orphans = {**_valid_evidence(), "orphans_checked": False}
    r_orph = submit_review_verdict(str(ws), "child-spec", "spec-reviewer", "APPROVED", "ok", spec_id="sp-1", evidence=bad_orphans)
    assert r_orph["ok"] is False and "orphans_checked" in r_orph["error"]

    short_ev = {"reachability": ["curto"], "orphans_checked": True, "vision_alignment": "curto", "e2e_evidence": "ok"}
    r_short = submit_review_verdict(str(ws), "child-spec", "spec-reviewer", "APPROVED", "ok", spec_id="sp-1", evidence=short_ev)
    assert r_short["ok"] is False
    assert all(k in r_short["error"] for k in ("reachability", "vision_alignment", "e2e_evidence"))

    ok_res = submit_review_verdict(str(ws), "child-spec", "spec-reviewer", "APPROVED", "Revisão validada E2E", spec_id="sp-1", evidence=_valid_evidence(), verifications=_valid_verifs("ac-1", "vis-1"))
    assert ok_res["ok"] is True and ok_res["project_store"] is True

    audits = project_query(str(ws), sql="SELECT spec_id, reviewer_role, verdict, orphans_checked FROM review_audits;")
    assert audits["row_count"] == 1
    assert audits["rows"][0] == {"spec_id": "sp-1", "reviewer_role": "spec-reviewer", "verdict": "APPROVED", "orphans_checked": 1}
    assert ProjectDbCoreAdapter.check_integrity(ws)["ok"] is True


def test_spec_reviewer_rejected_records_reachability_gaps_without_evidence(tmp_path: Path) -> None:
    ws, _, _ = _seed_workspace_and_tree(tmp_path)
    project_upsert_spec(str(ws), spec_id="sp-2", title="Tela", scope_kind="user_facing", status="active")

    # Veredito não canônico é rejeitado pela política; REJECTED grava lacunas sem exigir evidência de aprovação.
    bad_verdict = submit_review_verdict(str(ws), "child-spec", "spec-reviewer", "CHANGES_REQUESTED", "precisa ligar", spec_id="sp-2")
    assert bad_verdict["ok"] is False and "Veredito inválido" in bad_verdict["error"]

    gaps = [{"gap_id": "gap-ui-1", "title": "Botão desconectado", "detail": "Sem rota na CLI", "blocking": True}]
    rej_res = submit_review_verdict(
        str(ws), "child-spec", "spec-reviewer", "REJECTED", "Lacuna de alcançabilidade",
        spec_id="sp-2", gaps=gaps,
    )
    assert rej_res["ok"] is True and rej_res["audit"]["gaps_recorded"] == 1

    rows = project_query(str(ws), sql="SELECT id, spec_id, blocking, status FROM reachability_gaps;")["rows"]
    assert rows == [{"id": "gap-ui-1", "spec_id": "sp-2", "blocking": 1, "status": "open"}]


def test_anti_cross_signature_blocks_mismatched_and_non_reviewer_roles(tmp_path: Path) -> None:
    ws, _, root_id = _seed_workspace_and_tree(tmp_path)

    sec_as_spec = submit_review_verdict(str(ws), "child-sec", "spec-reviewer", "APPROVED", "tentativa", evidence=_valid_evidence())
    assert sec_as_spec["ok"] is False and "Anti-Spoofing" in sec_as_spec["error"]

    spec_as_sec = submit_review_verdict(str(ws), "child-spec", "security-reviewer", "APPROVED", "tentativa")
    assert spec_as_sec["ok"] is False and "Anti-Spoofing" in spec_as_sec["error"]

    coder_try = submit_review_verdict(str(ws), "child-coder", "spec-reviewer", "APPROVED", "tentativa", evidence=_valid_evidence())
    assert coder_try["ok"] is False and "Anti-Spoofing" in coder_try["error"]

    root_try = submit_review_verdict(str(ws), root_id, "security-reviewer", "APPROVED", "tentativa")
    assert root_try["ok"] is False and "Anti-Spoofing" in root_try["error"]

    legit_sec = submit_review_verdict(str(ws), "child-sec", "security-reviewer", "APPROVED", "Sem falhas")
    assert legit_sec["ok"] is True


def test_readonly_sandbox_allows_project_query_and_blocks_project_mutations(tmp_path: Path) -> None:
    ws, _, _ = _seed_workspace_and_tree(tmp_path)
    assert is_safe_readonly_mcp_tool("project_query") is True
    assert is_safe_readonly_command("suite-cli project query --sql 'SELECT 1'") is True
    assert is_safe_readonly_command("suite-cli project upsert-spec --id x --title y") is False

    mutating_tools = (
        "project_upsert_spec", "project_record_decision", "project_upsert_criterion",
        "project_init", "project_migrate_legacy",
    )
    for conv_id in ("child-spec", "child-sec"):
        allow_mcp = process_pre_tool_gate({
            "conversationId": conv_id, "workspacePaths": [str(ws)],
            "toolCall": {"name": "call_mcp_tool", "args": {"ServerName": "agent-engineering-suite", "ToolName": "project_query", "Arguments": {"sql": "SELECT 1"}}},
        })
        assert allow_mcp["decision"] == "allow"
        allow_cli = process_pre_tool_gate({
            "conversationId": conv_id, "workspacePaths": [str(ws)],
            "toolCall": {"name": "run_command", "args": {"CommandLine": "suite-cli project query --sql 'SELECT id FROM specs'"}},
        })
        assert allow_cli["decision"] == "allow"
        for tool in mutating_tools:
            assert is_safe_readonly_mcp_tool(tool) is False
            denied = process_pre_tool_gate({
                "conversationId": conv_id, "workspacePaths": [str(ws)],
                "toolCall": {"name": "call_mcp_tool", "args": {"ServerName": "agent-engineering-suite", "ToolName": tool, "Arguments": {}}},
            })
            assert denied["decision"] == "deny" and "SOMENTE-LEITURA" in denied["reason"]


def test_project_stop_gate_math_rules_end_to_end(tmp_path: Path) -> None:
    ws, _, root_id = _seed_workspace_and_tree(tmp_path)
    project_upsert_vision(str(ws), item_id="vis-uf", milestone="M1", domain="core-cli", title="Feature de visão", status="partial")
    rej_alts = ["Implementar sem portão estrutural (Rejeitada: permite falso-verde)"]
    project_upsert_spec(str(ws), spec_id="uf-1", title="Feature", scope_kind="user_facing", domain_scope="core-cli", vision_item_ids=["vis-uf"], rejected_alternatives=rej_alts, status="active")
    project_upsert_criterion(str(ws), criterion_id="c-1", spec_id="uf-1", given_when_then="G W T", status="pending")

    ok, fails = evaluate_project_stop_gate(str(ws))
    assert not ok and any("pending" in f for f in fails) and any("ausentes no banco" in f for f in fails)

    project_sync_modules(str(ws))
    project_upsert_criterion(str(ws), criterion_id="c-1", spec_id="uf-1", given_when_then="G W T", status="foundation_deferred")
    ok_def_uf, fails_def_uf = evaluate_project_stop_gate(str(ws))
    assert not ok_def_uf and any("verified_e2e" in f for f in fails_def_uf)

    project_upsert_spec(str(ws), spec_id="uf-1", title="Feature", scope_kind="foundation_scope", domain_scope="core-cli", vision_item_ids=["vis-uf"], rejected_alternatives=rej_alts, status="active")
    ok_no_gap, fails_no_gap = evaluate_project_stop_gate(str(ws))
    assert not ok_no_gap and any("sem lacuna aberta vinculada" in f for f in fails_no_gap)

    project_upsert_gap(str(ws), gap_id="g-def", title="Integrar na fase 2", spec_id="uf-1", criterion_id="c-1", blocking=False, status="open")
    ok_with_non_blocking, fails_nb = evaluate_project_stop_gate(str(ws))
    assert ok_with_non_blocking is True and fails_nb == []

    project_upsert_gap(str(ws), gap_id="g-blk", title="Bloqueio ativo", spec_id="uf-1", blocking=True, status="open")
    ok_blk, fails_blk = evaluate_project_stop_gate(str(ws))
    assert not ok_blk and any("bloqueantes" in f for f in fails_blk)

    # Fecha bloqueio, promove para user_facing + verified_e2e e valida Stop Gate completo.
    project_upsert_gap(str(ws), gap_id="g-blk", title="Resolvido", spec_id="uf-1", blocking=True, status="resolved")
    project_upsert_spec(str(ws), spec_id="uf-1", title="Feature", scope_kind="user_facing", domain_scope="core-cli", vision_item_ids=["vis-uf"], rejected_alternatives=rej_alts, status="active")
    project_upsert_criterion(str(ws), criterion_id="c-1", spec_id="uf-1", given_when_then="G W T", status="verified_e2e", entry_point="cli:calc", e2e_evidence="pytest verde")
    assert submit_review_verdict(str(ws), "child-spec", "spec-reviewer", "APPROVED", "ok", spec_id="uf-1", evidence=_valid_evidence(), verifications=_valid_verifs("c-1", "vis-uf"))["ok"]
    assert submit_review_verdict(str(ws), "child-sec", "security-reviewer", "APPROVED", "ok")["ok"]

    # Novo módulo em disco não sincronizado bloqueia evaluate_stop_gate até project_sync_modules.
    extra = ws / "src" / "extra_mod.py"
    extra.write_text("# Role: value\nX = 1\n", encoding="utf-8")
    blocked_stop = evaluate_stop_gate({"conversationId": root_id, "workspacePaths": [str(ws)], "terminationReason": "NO_TOOL_CALL"})
    assert blocked_stop["decision"] == "continue" and "ausentes no banco" in blocked_stop["reason"]

    project_sync_modules(str(ws))
    passed_stop = evaluate_stop_gate({"conversationId": root_id, "workspacePaths": [str(ws)], "terminationReason": "NO_TOOL_CALL"})
    assert passed_stop["decision"] == "allow"
    assert ProjectDbCoreAdapter.check_integrity(ws)["ok"] is True


@given(placeholder=st.sampled_from(sorted(GENERIC_PLACEHOLDERS)))
def test_property_placeholders_always_rejected_for_spec_approval(placeholder: str) -> None:
    ok, _ = validate_spec_reviewer_evidence(
        "APPROVED",
        "spec-reviewer",
        {
            "reachability": [placeholder],
            "orphans_checked": True,
            "vision_alignment": placeholder,
            "e2e_evidence": placeholder,
        },
    )
    assert ok is False


def test_boundary_math_gates_empty_entry_point_and_exact_lengths() -> None:
    ok_bound, _ = validate_spec_reviewer_evidence(
        "APPROVED", "spec-reviewer",
        {"reachability": ["a" * 10], "orphans_checked": True, "vision_alignment": "b" * 8, "e2e_evidence": "c" * 10},
    )
    assert ok_bound is True
    ok_short, _ = validate_spec_reviewer_evidence(
        "APPROVED", "spec-reviewer",
        {"reachability": ["a" * 9], "orphans_checked": True, "vision_alignment": "b" * 7, "e2e_evidence": "c" * 9},
    )
    assert ok_short is False

    ok_ep, errs = evaluate_project_math_gates(
        active_specs=[{"id": "s1", "status": "active", "scope_kind": "user_facing"}],
        criteria=[{"id": "c1", "spec_id": "s1", "status": "verified_e2e", "entry_point": ""}],
        open_gaps=[], disk_modules={"src/a.py"}, db_modules={"src/a.py"},
    )
    assert not ok_ep and any("sem entry_point" in e for e in errs)
