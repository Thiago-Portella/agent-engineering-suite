# Role: adapter
"""Regressões in-process da Rodada 2 da Spec 0039: B3 (FF 1 filho/diff None), B4 (mutants Topo) e #7 (spec_id)."""

from __future__ import annotations

import os, shutil, sys, time
from pathlib import Path
from subprocess import CompletedProcess as _CP
from typing import Any

import pytest

from suite.adapters.integration_merge_adapter import (
    _collect_walk_merged_candidates,
    _map_child_touched_files,
    _resolve_child_heads,
    _verify_child_blobs_digest,
    assess_topo_integration_merge,
)
from suite.adapters.presence_graph_adapter import PresenceGraphAdapter
from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.project_db_write_adapter import ProjectDbWriteAdapter
from suite.adapters.subagent_binding_adapter import SubagentBindingAdapter
from suite.adapters.verification_store_adapter import VerificationStoreAdapter
from suite.policies.spec_wave_policy import compute_spec_wave_slot_count, validate_spec_wave_plan
from suite.services import review_certification_service as _rcs, verification_service as _vs
from suite.services.checkpoint_service import dispatch_checkpoint_tool
from suite.services.project_db_service import project_init, project_sync_modules, project_upsert_criterion, project_upsert_spec, project_upsert_vision
from suite.services.review_certification_service import get_tree_gate_status, submit_review_verdict
from suite.services.verification_service import evaluate_stop_gate

_H_BASE, _H_A1, _H_A2, _H_B = "0" * 40, "1" * 40, "a" * 40, "b" * 40
_H_M1, _H_M2, _H_OLD_M, _H_OTHER = "c" * 40, "d" * 40, "e" * 40, "f" * 40
_B_A1, _B_A2, _B_B, _B_TA, _B_TB, _B_UNR = "2" * 40, "3" * 40, "4" * 40, "5" * 40, "6" * 40, "7" * 40
_MOD_A1, _MOD_A2, _MOD_B = "# Role: value\nVAL_A1 = 1\n", "# Role: value\nVAL_A2 = 2\n", "# Role: value\nVAL_B = 3\n"
_TST_A = "# Role: adapter\ndef test_a() -> None:\n    assert 1 + 1 == 2\n"
_TST_B = "# Role: adapter\ndef test_b() -> None:\n    assert 2 + 2 == 4\n"


def _valid_ev(sid: str) -> dict[str, Any]:
    return {"reachability": [f"cli -> service -> {sid}"], "orphans_checked": True, "vision_alignment": f"Alinhado M39 {sid}", "e2e_evidence": f"pytest {sid}"}


def _verifs(cid: str, vid: str, mod_rel: str, tst_rel: str, sid: str) -> list[dict[str, str]]:
    return [
        {"kind": "criterion", "target_id": cid, "writer_ref": f"{mod_rel}:2", "consumer_ref": "README.md:1", "test_ref": f"{tst_rel}:2", "outcome": "fulfilled_full", "notes": f"Critério {sid}."},
        {"kind": "vision", "target_id": vid, "writer_ref": f"{mod_rel}:2", "consumer_ref": "README.md:1", "test_ref": f"{tst_rel}:2", "outcome": "fulfilled_full", "notes": f"Visão {vid}."},
    ]


def _seed_child_env(tmp_path: Path, prefix: str, specs: list[tuple[str, list[tuple[str, str]]]]) -> dict[str, Any]:
    repo = tmp_path / f"{prefix}_repo"
    (repo / ".git").mkdir(parents=True); (repo / ".git" / "HEAD").write_text(_H_M2 + "\n", encoding="utf-8"); (repo / "README.md").write_text("# R2 Demo\n", encoding="utf-8")
    for _, files in specs:
        for rel, body in files:
            fp = repo / rel; fp.parent.mkdir(parents=True, exist_ok=True); fp.write_text(body, encoding="utf-8")
    assert project_init(str(repo), name=prefix, stack="python", verify_cmd="pytest")["ok"] is True
    for sid, _ in specs:
        project_upsert_vision(str(repo), item_id=f"vis-{sid}", milestone="M39", domain=sid, title=f"Vis {sid}", status="partial")
        project_upsert_spec(str(repo), spec_id=sid, title=f"Spec {sid}", scope_kind="user_facing", domain_scope=sid, vision_item_ids=[f"vis-{sid}"], rejected_alternatives=["Alternativa rejeitada"], status="active")
        project_upsert_criterion(str(repo), criterion_id=f"crit-{sid}", spec_id=sid, given_when_then=f"Given {sid} When run Then ok", status="verified_e2e", entry_point=f"cli:{sid}", e2e_evidence="pytest ok")
    project_sync_modules(str(repo))
    store = PresenceStoreAdapter()
    graph, binder, vstore = PresenceGraphAdapter(store), SubagentBindingAdapter(store), VerificationStoreAdapter(store)
    now, topo_id, repo_str, subs = time.time(), f"{prefix}-topo", str(repo.resolve()), {}
    store.upsert_session(topo_id, repo_str, repo_str, "m", "Integrar R2", "ACTIVE", now, explicit_role="orchestrator")
    for idx, (sid, files) in enumerate(specs, start=1):
        sub_id, wt = f"{prefix}-sub-{sid}", tmp_path / f"{prefix}_wt_{sid}"
        subs[sid] = sub_id
        graph.record_subagent_spawn(topo_id, repo_str, now + idx, agent_role="orchestrator", child_conv_id=sub_id, workspace_path=str(wt))
        vstore.set_active_spec(sub_id, sid)
        coder_id, sp_id, sc_id = f"{prefix}-c-{sid}", f"{prefix}-sp-{sid}", f"{prefix}-sc-{sid}"
        binder.bind_child_session(coder_id, sub_id, "coder", now + idx + 0.1); binder.bind_child_session(sp_id, sub_id, "spec-reviewer", now + idx + 0.2); binder.bind_child_session(sc_id, sub_id, "security-reviewer", now + idx + 0.3)
        wt_paths: list[str] = []
        for rel, body in files:
            wp = wt / rel; wp.parent.mkdir(parents=True, exist_ok=True); wp.write_text(body, encoding="utf-8")
            vstore.mark_tree_dirty(coder_id, str(wp), is_new_file=True, repo_root=str(wt.resolve())); wt_paths.append(str(wp))
        _, dig = vstore.compute_candidate_entries_and_digest(wt_paths, workspace=str(wt.resolve()))
        vstore.mark_tree_verified(sub_id, "pytest -q", dig, static_passed=True, smoke_passed=True, smoke_cmd="smoke")
        mod_rel, tst_rel = next(r for r, _ in files if r.startswith("src/")), next(r for r, _ in files if r.startswith("tests/"))
        assert submit_review_verdict(str(repo), sp_id, "spec-reviewer", "APPROVED", f"ok {sid}", spec_id=sid, evidence=_valid_ev(sid), verifications=_verifs(f"crit-{sid}", f"vis-{sid}", mod_rel, tst_rel, sid))["ok"] is True
        assert submit_review_verdict(str(repo), sc_id, "security-reviewer", "APPROVED", f"ok sec {sid}", spec_id=sid)["ok"] is True
        shutil.rmtree(wt)
    return {"repo": repo, "store": store, "vstore": vstore, "topo_id": topo_id, "subs": subs}


def _make_git_runner(*, head: str, rev_list: str, refs: dict[str, str], blobs: dict[str, str], diff_out: str = "", diff_rc: int = 0, mb_sha: str = _H_BASE, for_each_ref: str = "") -> Any:
    def _runner(argv: list[str], **_kw: Any) -> Any:
        cmd = argv[1:]
        if cmd[:2] == ["rev-parse", "--verify"] and cmd[-1] in {"MERGE_HEAD", "REBASE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD"}: return _CP(argv, 1, stdout="", stderr="")
        if cmd[:2] == ["rev-parse", "--verify"]:
            sha = head if cmd[-1] == "HEAD" else refs.get(cmd[-1], "")
            return _CP(argv, 0 if sha else 128, stdout=(sha + "\n") if sha else "", stderr="")
        if cmd[0] == "status": return _CP(argv, 0, stdout="", stderr="")
        if cmd[0] == "rev-list": return _CP(argv, 0, stdout=rev_list, stderr="")
        if cmd[:2] == ["merge-base", "--octopus"]: return _CP(argv, 0, stdout=mb_sha + "\n", stderr="")
        if cmd[:2] == ["merge-base", "--is-ancestor"]: return _CP(argv, 0, stdout="", stderr="")
        if cmd[0] == "diff-tree": return _CP(argv, diff_rc, stdout=diff_out if diff_rc == 0 else "", stderr="diff-tree failed" if diff_rc != 0 else "")
        if cmd[0] == "for-each-ref": return _CP(argv, 0, stdout=for_each_ref, stderr="")
        if cmd[0] == "show" and len(cmd) >= 2 and cmd[1] in blobs: return _CP(argv, 0, stdout=blobs[cmd[1]], stderr="")
        return _CP(argv, 1, stdout="", stderr="unexpected")
    return _runner


def test_b3a_verify_child_blobs_digest_fail_closed_when_diff_none(tmp_path: Path) -> None:
    """B3a: _verify_child_blobs_digest falha fechado por padrão quando child_diff=None e só aceita None com require_diff=False."""
    env = _seed_child_env(tmp_path, "b3a", [("spec-a", [("src/mod_a1.py", _MOD_A1), ("tests/test_a.py", _TST_A)])])
    repo, vstore, sub_a = env["repo"], env["vstore"], env["subs"]["spec-a"]
    cstate = vstore.get_tree_state(sub_a)
    child = {"root_session_id": sub_a, "conversation_id": sub_a, "workspace_path": str(tmp_path / "b3a_wt_spec-a"), "active_spec_id": "spec-a"}
    blobs = {f"{_H_A2}:src/mod_a1.py": _MOD_A1, f"{_H_A2}:tests/test_a.py": _TST_A}
    runner = _make_git_runner(head=_H_A2, rev_list="", refs={}, blobs=blobs)

    assert _verify_child_blobs_digest(str(repo), child, cstate, _H_A2, None, runner) is False
    assert _verify_child_blobs_digest(str(repo), child, cstate, _H_A2, None, runner, require_diff=False) is True
    good_diff = {"src/mod_a1.py": ("100644", _B_A1), "tests/test_a.py": ("100644", _B_TA)}
    assert _verify_child_blobs_digest(str(repo), child, cstate, _H_A2, good_diff, runner) is True
    assert _verify_child_blobs_digest(str(repo), child, cstate, _H_A2, {**good_diff, "src/unreviewed.py": ("100644", _B_UNR)}, runner) is False


def test_b3b_single_child_fast_forward_blocks_fail_closed(tmp_path: Path) -> None:
    """B3b: Fast-forward de 1 único Sub-Orchestrator (1 ou 2 commits) falha fechado e _collect_walk_merged_candidates não devolve topo_head."""
    env = _seed_child_env(tmp_path, "b3b", [("spec-a", [("src/mod_a1.py", _MOD_A1), ("tests/test_a.py", _TST_A)])])
    repo, store, topo_id = env["repo"], env["store"], env["topo_id"]
    blobs = {f"{_H_A1}:src/mod_a1.py": _MOD_A1, f"{_H_A1}:tests/test_a.py": _TST_A, f"{_H_A2}:src/mod_a1.py": _MOD_A1, f"{_H_A2}:tests/test_a.py": _TST_A}

    # 1) Fast-forward com 1 commit
    r_ff1 = _make_git_runner(head=_H_A1, rev_list=f"{_H_A1} {_H_BASE}\n", refs={"refs/heads/feat/spec-a": _H_A1}, blobs=blobs)
    assert _collect_walk_merged_candidates(str(repo), _H_A1, r_ff1) == []
    res_ff1 = assess_topo_integration_merge(str(repo), topo_id, store, integration_verify_valid=True, runner=r_ff1)
    assert res_ff1["skip_topo_reviews"] is False and res_ff1["clean_merge_verified"] is False and res_ff1["reason"] == "merge_not_verified_clean"

    # 2) Fast-forward com 2 commits (1º commit introduz src/unreviewed.py)
    r_ff2 = _make_git_runner(head=_H_A2, rev_list=f"{_H_A2} {_H_A1}\n{_H_A1} {_H_BASE}\n", refs={"refs/heads/feat/spec-a": _H_A2}, blobs=blobs)
    res_ff2 = assess_topo_integration_merge(str(repo), topo_id, store, integration_verify_valid=True, runner=r_ff2)
    assert res_ff2["skip_topo_reviews"] is False and res_ff2["clean_merge_verified"] is False and res_ff2["reason"] == "merge_not_verified_clean"


def test_b3c_single_child_no_ff_two_commits_ok_unreviewed_and_diff_error(tmp_path: Path) -> None:
    """B3c: Merge --no-ff de 1 filho com 2 commits aprova quando completo (incl. walk fallback), bloqueia em arquivo extra e falha de diff-tree."""
    env = _seed_child_env(tmp_path, "b3c", [("spec-a", [("src/mod_a1.py", _MOD_A1), ("src/mod_a2.py", _MOD_A2), ("tests/test_a.py", _TST_A)])])
    repo, store, topo_id = env["repo"], env["store"], env["topo_id"]
    blobs = {f"{_H_A2}:src/mod_a1.py": _MOD_A1, f"{_H_A2}:src/mod_a2.py": _MOD_A2, f"{_H_A2}:tests/test_a.py": _TST_A}
    rev_no_ff = f"{_H_M1} {_H_BASE} {_H_A2}\n{_H_BASE} {_H_OLD_M}\n{_H_OLD_M} {'8'*40} {_H_OTHER}\n"
    clean_entries = f":000000 100644 {'0'*40} {_B_A1} A\x00src/mod_a1.py\x00:000000 100644 {'0'*40} {_B_A2} A\x00src/mod_a2.py\x00:000000 100644 {'0'*40} {_B_TA} A\x00tests/test_a.py\x00"
    clean_diff = f"{_H_M1}\x00{clean_entries}{_H_A2}\x00{clean_entries}"

    # (i) 2 commits integralmente aprovados -> skip_topo_reviews=True (também exercita walk fallback sem ref de branch e 2 candidatos no walk)
    r_ok = _make_git_runner(head=_H_M1, rev_list=rev_no_ff, refs={"refs/heads/feat/spec-a": _H_A2}, blobs=blobs, diff_out=clean_diff)
    ok_res = assess_topo_integration_merge(str(repo), topo_id, store, integration_verify_valid=True, runner=r_ok)
    assert ok_res["skip_topo_reviews"] is True and ok_res["clean_merge_verified"] is True and ok_res["reason"] == "clean_merge_of_approved_sub_orchestrators"

    r_walk = _make_git_runner(head=_H_M1, rev_list=rev_no_ff, refs={}, blobs=blobs, diff_out=clean_diff)
    walk_res = assess_topo_integration_merge(str(repo), topo_id, store, integration_verify_valid=True, runner=r_walk)
    assert walk_res["skip_topo_reviews"] is True and walk_res["clean_merge_verified"] is True

    # (ii) 1º commit contém src/unreviewed.py fora de touched_files -> bloqueia fail-closed
    extra_entries = clean_entries + f":000000 100644 {'0'*40} {_B_UNR} A\x00src/unreviewed.py\x00"
    r_extra = _make_git_runner(head=_H_M1, rev_list=rev_no_ff, refs={"refs/heads/feat/spec-a": _H_A2}, blobs=blobs, diff_out=f"{_H_M1}\x00{extra_entries}{_H_A2}\x00{extra_entries}")
    extra_res = assess_topo_integration_merge(str(repo), topo_id, store, integration_verify_valid=True, runner=r_extra)
    assert extra_res["skip_topo_reviews"] is False and extra_res["clean_merge_verified"] is False

    # (iii) Falha em diff-tree (returncode=1) -> bloqueia fail-closed
    r_err = _make_git_runner(head=_H_M1, rev_list=rev_no_ff, refs={"refs/heads/feat/spec-a": _H_A2}, blobs=blobs, diff_rc=1)
    err_res = assess_topo_integration_merge(str(repo), topo_id, store, integration_verify_valid=True, runner=r_err)
    assert err_res["skip_topo_reviews"] is False and err_res["clean_merge_verified"] is False


def test_b4_topo_mutants_survived_parity_blocks_gate_and_stop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """B4: last_verified_mutants_survived != 0 ou bool (True/False) no Topo bloqueia get_tree_gate_status e evaluate_stop_gate."""
    env = _seed_child_env(tmp_path, "b4", [("spec-a", [("src/mod_a1.py", _MOD_A1), ("tests/test_a.py", _TST_A)]), ("spec-b", [("src/mod_b.py", _MOD_B), ("tests/test_b.py", _TST_B)])])
    repo, store, vstore, topo_id = env["repo"], env["store"], env["vstore"], env["topo_id"]
    topo_files = [repo / "src" / "mod_a1.py", repo / "src" / "mod_b.py", repo / "tests" / "test_a.py", repo / "tests" / "test_b.py"]
    for fp in topo_files:
        vstore.mark_tree_dirty(topo_id, str(fp), is_new_file=True, repo_root=str(repo.resolve()))
    _, dig = vstore.compute_candidate_entries_and_digest([str(fp) for fp in topo_files], workspace=str(repo))

    blobs = {f"{_H_A2}:src/mod_a1.py": _MOD_A1, f"{_H_A2}:tests/test_a.py": _TST_A, f"{_H_B}:src/mod_b.py": _MOD_B, f"{_H_B}:tests/test_b.py": _TST_B}
    diff_2 = (
        f"{_H_M2}\x00:000000 100644 {'0'*40} {_B_A1} A\x00src/mod_a1.py\x00:000000 100644 {'0'*40} {_B_TA} A\x00tests/test_a.py\x00"
        f":000000 100644 {'0'*40} {_B_B} A\x00src/mod_b.py\x00:000000 100644 {'0'*40} {_B_TB} A\x00tests/test_b.py\x00"
        f"{_H_A2}\x00:000000 100644 {'0'*40} {_B_A1} A\x00src/mod_a1.py\x00:000000 100644 {'0'*40} {_B_TA} A\x00tests/test_a.py\x00"
        f"{_H_B}\x00:000000 100644 {'0'*40} {_B_B} A\x00src/mod_b.py\x00:000000 100644 {'0'*40} {_B_TB} A\x00tests/test_b.py\x00"
    )
    runner = _make_git_runner(head=_H_M2, rev_list=f"{_H_M2} {_H_M1} {_H_B}\n{_H_M1} {_H_BASE} {_H_A2}\n", refs={"refs/heads/feat/spec-a": _H_A2, "refs/heads/feat/spec-b": _H_B}, blobs=blobs, diff_out=diff_2)

    def _wrapped(rr: str, rid: str, st: PresenceStoreAdapter, *, integration_verify_valid: bool) -> dict[str, Any]:
        return assess_topo_integration_merge(rr, rid, st, integration_verify_valid=integration_verify_valid, runner=runner)

    monkeypatch.setattr(_rcs, "assess_topo_integration_merge", _wrapped)
    monkeypatch.setattr(_vs, "assess_topo_integration_merge", _wrapped)

    # 1) mutants_survived = 1 -> bloqueia ambos
    vstore.mark_tree_verified(topo_id, "tools/dev.py check", dig, mutants_survived=1, static_passed=True, smoke_passed=True, smoke_cmd="smoke")
    gs1 = get_tree_gate_status(str(repo), conv_id=topo_id, store=store)
    assert gs1["verify_receipt"]["valid"] is False and gs1["requires_reviews"] is True and len(gs1["pending_reviews"]) == 2 and "integration_merge_bypass_reason" not in gs1
    st1 = evaluate_stop_gate({"conversationId": topo_id, "workspacePaths": [str(repo)], "terminationReason": "NO_TOOL_CALL"}, store=store)
    assert st1["decision"] == "continue" and "VERIFICAÇÃO COMPLETA OBRIGATÓRIA" in st1["reason"]

    # 2) mutants_survived bool (True e False) -> rejeita fail-closed (impede int(False)==0)
    orig_get_state = VerificationStoreAdapter.get_tree_state
    for bool_val in (True, False):
        def _patched_state(self: VerificationStoreAdapter, rid: str, _bv: bool = bool_val) -> dict[str, Any]:
            st = orig_get_state(self, rid)
            return {**st, "last_verified_mutants_survived": _bv} if rid == topo_id else st
        monkeypatch.setattr(VerificationStoreAdapter, "get_tree_state", _patched_state)
        gs_b = get_tree_gate_status(str(repo), conv_id=topo_id, store=store)
        assert gs_b["verify_receipt"]["valid"] is False and gs_b["requires_reviews"] is True and len(gs_b["pending_reviews"]) == 2 and "integration_merge_bypass_reason" not in gs_b
        st_b = evaluate_stop_gate({"conversationId": topo_id, "workspacePaths": [str(repo)], "terminationReason": "NO_TOOL_CALL"}, store=store)
        assert st_b["decision"] == "continue" and "VERIFICAÇÃO COMPLETA OBRIGATÓRIA" in st_b["reason"]
    monkeypatch.setattr(VerificationStoreAdapter, "get_tree_state", orig_get_state)

    # 3) mutants_survived = 0 -> volta a liberar Topo
    vstore.mark_tree_verified(topo_id, "tools/dev.py check", dig, mutants_survived=0, static_passed=True, smoke_passed=True, smoke_cmd="smoke")
    gs0 = get_tree_gate_status(str(repo), conv_id=topo_id, store=store)
    assert gs0["verify_receipt"]["valid"] is True and gs0["requires_reviews"] is False and gs0["pending_reviews"] == [] and gs0["integration_merge_bypass_reason"] == "clean_merge_of_approved_sub_orchestrators"
    assert evaluate_stop_gate({"conversationId": topo_id, "workspacePaths": [str(repo)], "terminationReason": "NO_TOOL_CALL"}, store=store) == {"decision": "allow"}


def test_item7_checkpoint_worktree_ensure_validates_spec_id_via_normalize_spec_branch(tmp_path: Path) -> None:
    """#7: dispatch_checkpoint_tool(worktree_ensure) rejeita spec_id inválido com a mesma regra estrita de spec_wave_policy."""
    repo, pdata = tmp_path / "wt_repo", Path(os.environ["PLUGIN_DATA"])
    (repo / ".git").mkdir(parents=True)
    (repo / ".git" / "HEAD").write_text(_H_BASE + "\n", encoding="utf-8")
    calls: list[list[str]] = []

    def _fake_wt_runner(argv: list[str], **_kw: Any) -> Any:
        calls.append(list(argv))
        if argv[1:3] == ["rev-parse", "--show-toplevel"]:
            return _CP(argv, 0, stdout=str(repo) + "\n", stderr="")
        if argv[1:3] == ["rev-parse", "--verify"]:
            return _CP(argv, 0, stdout=_H_BASE + "\n", stderr="")
        if argv[1:3] == ["show-ref", "--verify"]:
            return _CP(argv, 1, stdout="", stderr="")
        return _CP(argv, 0, stdout="", stderr="")

    for bad in ("a/b", "-foo", "spec..1", ".hidden", "spec.lock", 123, False):
        res = dispatch_checkpoint_tool({"action": "worktree_ensure", "workspace": str(repo), "session_id": "s1", "spec_id": bad}, data_dir=pdata, runner=_fake_wt_runner)
        assert res["ok"] is False and res.get("skipped") is False and str(res.get("error") or "").strip()
    assert calls == []

    res_ok = dispatch_checkpoint_tool({"action": "worktree_ensure", "workspace": str(repo), "session_id": "s1", "spec_id": "spec-ok"}, data_dir=pdata, runner=_fake_wt_runner)
    assert res_ok["ok"] is True and res_ok["branch"] == "feat/spec-ok"
    res_empty = dispatch_checkpoint_tool({"action": "worktree_ensure", "workspace": str(repo), "session_id": "s2", "spec_id": ""}, data_dir=pdata, runner=_fake_wt_runner)
    assert res_empty["ok"] is True and res_empty["branch"].startswith("suite/wt-")
    res_br = dispatch_checkpoint_tool({"action": "worktree_ensure", "workspace": str(repo), "session_id": "s3", "spec_id": "a/b", "branch": "feat/override"}, data_dir=pdata, runner=_fake_wt_runner)
    assert res_br["ok"] is True and res_br["branch"] == "feat/override"
    res_none = dispatch_checkpoint_tool({"action": "worktree_ensure", "workspace": str(repo), "session_id": "s4"}, data_dir=pdata, runner=_fake_wt_runner)
    assert res_none["ok"] is True and res_none["branch"].startswith("suite/wt-") and len(calls) >= 4


def test_r2_mutation_boundaries_worktree_prefix_branch_and_empty_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Cobre fronteiras exatas de _map_child_touched_files, _resolve_child_heads e get_tree_gate_status com workspace=''."""
    repo = tmp_path / "mk_repo"
    (repo / ".git" / "worktrees" / "wt1").mkdir(parents=True)
    (repo / "src").mkdir(parents=True)
    mf = repo / "src" / "main_f.py"
    mf.write_text("# Role: value\nM = 1\n", encoding="utf-8")

    # 1) Inferência de prefixo de worktree removido exige len(prefixes) == 1 (1 prefixo aprova, 2 prefixos falham fechado)
    rem1, rem2 = tmp_path / "removed_wt_one", tmp_path / "removed_wt_two"
    diff_rels = {"src/mod_a1.py", "tests/test_a.py"}
    mapped_ok = _map_child_touched_files({"repo_root": str(repo), "touched_files": [str(rem1 / "src" / "mod_a1.py"), str(rem1 / "tests" / "test_a.py")]}, {"workspace_path": str(repo)}, str(repo), diff_rels)
    assert mapped_ok is not None and sorted(r for _, r in mapped_ok) == ["src/mod_a1.py", "tests/test_a.py"]
    assert _map_child_touched_files({"repo_root": str(repo), "touched_files": [str(rem1 / "src" / "mod_a1.py"), str(rem2 / "tests" / "test_a.py")]}, {"workspace_path": str(repo)}, str(repo), diff_rels) is None

    # 2) _resolve_child_heads resolve apenas c_spec OU apenas c_branch sem depender de fallback for-each-ref/rev-list
    r_spec = _make_git_runner(head=_H_M1, rev_list="", refs={"refs/heads/feat/spec-a": _H_A2}, blobs={})
    assert _resolve_child_heads(str(repo), _H_M1, [({"workspace_path": str(rem1), "active_spec_id": "spec-a"}, {"repo_root": str(rem1), "active_spec_id": "spec-a"})], r_spec, check_ancestor=False) == [_H_A2]
    r_br = _make_git_runner(head=_H_M1, rev_list="", refs={"refs/heads/custom/only": _H_A2}, blobs={})
    assert _resolve_child_heads(str(repo), _H_M1, [({"workspace_path": str(rem1), "branch": "custom/only"}, {"repo_root": str(rem1)})], r_br, check_ancestor=False) == [_H_A2]
    assert _resolve_child_heads(str(repo), _H_M1, [({"workspace_path": str(rem1), "active_spec_id": "bad..spec"}, {"repo_root": str(rem1)})], r_spec, check_ancestor=False) is None

    # 3) get_tree_gate_status com workspace="" preserva ws_base (worktree secundário) e cai para proj_ws em measure_changed_lines_by_file
    assert project_init(str(repo), name="mk-wt-sens", stack="python")["ok"] is True
    ProjectDbWriteAdapter().upsert_meta(repo, "sensitive_paths", '["src/wt_f.py"]')
    (repo / "tests").mkdir(parents=True)
    tf = repo / "tests" / "test_dummy.py"
    tf.write_text("def test_d() -> None:\n    assert 1 == 1\n", encoding="utf-8")
    wt_r = tmp_path / "mk_wt1"
    (wt_r / "src").mkdir(parents=True)
    (wt_r / ".git").write_text(f"gitdir: {(repo / '.git' / 'worktrees' / 'wt1').as_posix()}\n", encoding="utf-8")
    wf = wt_r / "src" / "wt_f.py"
    wf.write_text("# Role: value\nW = 1\n", encoding="utf-8")
    store = PresenceStoreAdapter()
    vstore = VerificationStoreAdapter(store)
    sid_wt, sid_ln = "mk-empty-ws-wt", "mk-empty-ws-lines"
    vstore.mark_tree_dirty(sid_wt, str(wf), is_new_file=False, repo_root=str(wt_r.resolve()))
    vstore.mark_tree_dirty(sid_wt, str(tf), is_new_file=False, repo_root=str(wt_r.resolve()))
    gs_wt = get_tree_gate_status(workspace="", conv_id=sid_wt, store=store)
    assert gs_wt["requires_reviews"] is True and len(gs_wt["pending_reviews"]) == 2

    vstore.mark_tree_dirty(sid_ln, str(mf), is_new_file=False, repo_root=str(repo.resolve()))
    repo_canon = str(repo.resolve())
    monkeypatch.setattr(_rcs, "resolve_repo_root", lambda _ws: (repo_canon, repo_canon))
    seen_ws: list[str] = []

    def _fake_changed_lines(ws_arg: str, files: list[str]) -> dict[str, int]:
        seen_ws.append(ws_arg)
        return {files[0]: 40} if ws_arg else {}

    monkeypatch.setattr(_rcs, "measure_changed_lines_by_file", _fake_changed_lines)
    gs_ln = get_tree_gate_status(workspace="", conv_id=sid_ln, store=store)
    assert gs_ln["requires_reviews"] is True and seen_ws == [repo_canon]


def test_r2_dev_run_all_tests_cpu_fallback_and_multi_shard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Cobre fallback os.cpu_count() or 2 e distribuição multi-shard em tools/dev.py::run_all_tests."""
    root_str = str(Path(__file__).resolve().parent.parent)
    if root_str not in sys.path:
        sys.path.insert(0, root_str)
    from tools import dev as tools_dev

    fake_root = tmp_path / "dev_root"
    (fake_root / "tests").mkdir(parents=True)
    for i in range(6):
        (fake_root / "tests" / f"test_s{i}.py").write_text("def test_ok():\n    assert 1 == 1\n", encoding="utf-8")
    seen_shards: list[int] = []

    def _fake_shard(idx: int, shard_files: list[str], _run_tmp: Path) -> Any:
        seen_shards.append(idx)
        return _CP(["pytest", *shard_files], 0, stdout="1 passed in 0.05s\n", stderr="")

    monkeypatch.setattr(tools_dev, "ROOT", fake_root)
    monkeypatch.setattr(tools_dev, "_run_test_shard", _fake_shard)
    monkeypatch.setattr(tools_dev.os, "cpu_count", lambda: 8)
    assert tools_dev.run_all_tests() == 0
    assert len(seen_shards) > 2

    seen_shards.clear()
    monkeypatch.setattr(tools_dev.os, "cpu_count", lambda: None)
    assert tools_dev.run_all_tests() == 0
    assert len(seen_shards) == 2


def test_r3_h2_common_base_in_child_set_or_equals_topo_head_blocks_fail_closed(tmp_path: Path) -> None:
    """H2: common_base in child_set (H_A ancestral de H_B em FF ou M2) ou common_base == topo_head bloqueiam fail-closed."""
    env = _seed_child_env(tmp_path, "h2", [
        ("spec-a", [("src/mod_a1.py", _MOD_A1), ("tests/test_a.py", _TST_A)]),
        ("spec-b", [("src/mod_b.py", _MOD_B), ("tests/test_b.py", _TST_B)]),
    ])
    repo, store, topo_id = env["repo"], env["store"], env["topo_id"]
    blobs = {f"{_H_A2}:src/mod_a1.py": _MOD_A1, f"{_H_A2}:tests/test_a.py": _TST_A, f"{_H_B}:src/mod_b.py": _MOD_B, f"{_H_B}:tests/test_b.py": _TST_B}
    refs = {"refs/heads/feat/spec-a": _H_A2, "refs/heads/feat/spec-b": _H_B}
    entries_a = f":000000 100644 {'0'*40} {_B_A1} A\x00src/mod_a1.py\x00:000000 100644 {'0'*40} {_B_TA} A\x00tests/test_a.py\x00"
    entries_b = f":000000 100644 {'0'*40} {_B_B} A\x00src/mod_b.py\x00:000000 100644 {'0'*40} {_B_TB} A\x00tests/test_b.py\x00"

    # 1) BASE -> H_A(mod_a1 + backdoor_a) -> H_B(mod_b): topo_head=H_B e merge-base --octopus retorna H_A (common_base in child_set).
    diff_ff = f"{_H_B}\x00{entries_b}{_H_A2}\x00"
    r_ff = _make_git_runner(head=_H_B, rev_list=f"{_H_B} {_H_A2}\n{_H_A2} {_H_BASE}\n", refs=refs, blobs=blobs, diff_out=diff_ff, mb_sha=_H_A2)
    res_ff = assess_topo_integration_merge(str(repo), topo_id, store, integration_verify_valid=True, runner=r_ff)
    assert res_ff["skip_topo_reviews"] is False and res_ff["clean_merge_verified"] is False and res_ff["reason"] == "merge_not_verified_clean"

    # 2) M2(H_A, H_B) onde merge-base --octopus retorna H_A (common_base in child_set, common_base != topo_head).
    diff_m2_anc = f"{_H_M2}\x00{entries_b}{_H_A2}\x00{_H_B}\x00{entries_b}"
    r_m2_anc = _make_git_runner(head=_H_M2, rev_list=f"{_H_M2} {_H_A2} {_H_B}\n", refs=refs, blobs=blobs, diff_out=diff_m2_anc, mb_sha=_H_A2)
    res_m2_anc = assess_topo_integration_merge(str(repo), topo_id, store, integration_verify_valid=True, runner=r_m2_anc)
    assert res_m2_anc["skip_topo_reviews"] is False and res_m2_anc["clean_merge_verified"] is False and res_m2_anc["reason"] == "merge_not_verified_clean"

    # 3) common_base == topo_head (M2 fora de child_set) -> falha fechado!
    diff_full = f"{_H_M2}\x00{entries_a}{entries_b}{_H_A2}\x00{entries_a}{_H_B}\x00{entries_b}"
    rev_clean = f"{_H_M2} {_H_M1} {_H_B}\n{_H_M1} {_H_BASE} {_H_A2}\n"
    r_eq_head = _make_git_runner(head=_H_M2, rev_list=rev_clean, refs=refs, blobs=blobs, diff_out=diff_full, mb_sha=_H_M2)
    res_eq_head = assess_topo_integration_merge(str(repo), topo_id, store, integration_verify_valid=True, runner=r_eq_head)
    assert res_eq_head["skip_topo_reviews"] is False and res_eq_head["clean_merge_verified"] is False and res_eq_head["reason"] == "merge_not_verified_clean"

    # 4) Controle positivo: mesmo grafo com common_base == _H_BASE continua aprovando.
    r_ok = _make_git_runner(head=_H_M2, rev_list=rev_clean, refs=refs, blobs=blobs, diff_out=diff_full, mb_sha=_H_BASE)
    res_ok = assess_topo_integration_merge(str(repo), topo_id, store, integration_verify_valid=True, runner=r_ok)
    assert res_ok["skip_topo_reviews"] is True and res_ok["clean_merge_verified"] is True


def test_r3_compute_spec_wave_slot_count_exact_boundaries() -> None:
    """Cobertura completa de compute_spec_wave_slot_count: dict, Args/args dict e JSON, specs, max_parallel_specs e None."""
    bad_input: Any = "not-a-dict"
    assert compute_spec_wave_slot_count(None) == 2
    assert compute_spec_wave_slot_count({}) == 2
    assert compute_spec_wave_slot_count(bad_input) == 2

    # specs (list/tuple): 0 -> fallback 2, 1 -> 1, 2 -> 2, 3 -> 3, 5 -> cap 3
    assert compute_spec_wave_slot_count({"specs": []}) == 2
    assert compute_spec_wave_slot_count({"specs": [{"spec_id": "a"}]}) == 1
    assert compute_spec_wave_slot_count({"specs": ({"spec_id": "a"}, {"spec_id": "b"})}) == 2
    assert compute_spec_wave_slot_count({"specs": [{"spec_id": f"s{i}"} for i in range(3)]}) == 3
    assert compute_spec_wave_slot_count({"specs": [{"spec_id": f"s{i}"} for i in range(5)]}) == 3

    # Args / args como dict ou string JSON válida/inválida
    assert compute_spec_wave_slot_count({"Args": {"specs": [{"spec_id": "a"}]}}) == 1
    assert compute_spec_wave_slot_count({"args": {"specs": [{"spec_id": "a"}, {"spec_id": "b"}, {"spec_id": "c"}]}}) == 3
    assert compute_spec_wave_slot_count({"Args": '{"specs": [{"spec_id": "a"}]}'}) == 1
    assert compute_spec_wave_slot_count({"args": '{"max_parallel_specs": 3}'}) == 3
    assert compute_spec_wave_slot_count({"args": "{json invalido"}) == 2
    assert compute_spec_wave_slot_count({"args": "   "}) == 2
    assert compute_spec_wave_slot_count({"Args": "[1, 2, 3]"}) == 2
    assert compute_spec_wave_slot_count({"Args": 999}) == 2

    # max_parallel_specs: int estrito clamped em [1, 3]; bool/str/None ignorados -> 2
    assert compute_spec_wave_slot_count({"max_parallel_specs": 1}) == 1
    assert compute_spec_wave_slot_count({"max_parallel_specs": 2}) == 2
    assert compute_spec_wave_slot_count({"max_parallel_specs": 3}) == 3
    assert compute_spec_wave_slot_count({"max_parallel_specs": 5}) == 3
    assert compute_spec_wave_slot_count({"max_parallel_specs": 0}) == 1
    assert compute_spec_wave_slot_count({"max_parallel_specs": -2}) == 1
    assert compute_spec_wave_slot_count({"max_parallel_specs": True}) == 2
    assert compute_spec_wave_slot_count({"max_parallel_specs": False}) == 2
    assert compute_spec_wave_slot_count({"max_parallel_specs": "3"}) == 2
    assert compute_spec_wave_slot_count({"max_parallel_specs": None}) == 2

    # Precedência: specs não-vazio vence max_parallel_specs; specs vazio cai para max_parallel_specs
    assert compute_spec_wave_slot_count({"max_parallel_specs": 3, "Args": {"specs": [{"spec_id": "only1"}]}}) == 1
    assert compute_spec_wave_slot_count({"specs": [], "args": '{"max_parallel_specs": 3}'}) == 3


def test_r3_spec_wave_wildcard_suffix_overlap_symmetry() -> None:
    """Mata mutante AST em spec_wave_policy:169 (Add->Sub) nos dois lados da sobreposição de sufixos wildcard."""
    with pytest.raises(ValueError, match="Conflito de target_globs"):
        validate_spec_wave_plan([
            {"spec_id": "s1", "target_globs": ["src/foo_*.py"], "prompt": "A"},
            {"spec_id": "s2", "target_globs": ["src/foo_*_test.py"], "prompt": "B"},
        ])
    with pytest.raises(ValueError, match="Conflito de target_globs"):
        validate_spec_wave_plan([
            {"spec_id": "s1", "target_globs": ["src/foo_*_test.py"], "prompt": "A"},
            {"spec_id": "s2", "target_globs": ["src/foo_*.py"], "prompt": "B"},
        ])
    ok_plan = validate_spec_wave_plan([
        {"spec_id": "s1", "target_globs": ["src/foo_*.py"], "prompt": "A"},
        {"spec_id": "s2", "target_globs": ["src/foo_*.rs"], "prompt": "B"},
    ])
    assert len(ok_plan["specs"]) == 2
