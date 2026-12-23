# Role: adapter
"""Testes TDD E2E da Spec 0039 (c0039-05): certificação em 2 níveis na Integração no Topo e Stop em worktrees."""

from __future__ import annotations

import hashlib, os, shutil, sqlite3, tempfile, time
from contextlib import closing
from pathlib import Path
from subprocess import CompletedProcess, run as _sp_run
from typing import Any

from hypothesis import given, settings, strategies as st
import pytest

from suite.adapters import integration_merge_adapter as _ima
from suite.adapters.integration_merge_adapter import assess_topo_integration_merge
from suite.adapters.presence_graph_adapter import PresenceGraphAdapter
from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter
from suite.adapters.subagent_binding_adapter import SubagentBindingAdapter
from suite.adapters.verification_store_adapter import VerificationStoreAdapter
from suite.policies.agent_gate_policy import should_require_reviews_after_integration
from suite.policies.project_schema_ddl import PROJECT_DB_USER_VERSION, PROJECT_SCHEMA_SQL
from suite.services import review_certification_service as _rcs, verification_service as _vs
from suite.services.project_db_service import project_init, project_sync_modules, project_upsert_criterion, project_upsert_spec, project_upsert_vision
from suite.services.review_certification_service import get_tree_gate_status, submit_review_verdict
from suite.services.verification_service import evaluate_stop_gate, process_post_tool_gate, process_pre_tool_gate

_GIT_ENV = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z"}
_MOD_A_TXT, _MOD_B_TXT = "# Role: value\nVAL_A = 10\n", "# Role: value\nVAL_B = 20\n"
_TEST_A_TXT = "# Role: adapter\ndef test_spec_a() -> None:\n    assert 2 + 2 == 4\n"
_TEST_B_TXT = "# Role: adapter\ndef test_spec_b() -> None:\n    assert 2 + 2 == 4\n"

def _git(cwd: Path, *args: str, check: bool = True, input_text: str | None = None) -> Any:
    return _sp_run(["git", *args], cwd=str(cwd), env=_GIT_ENV, capture_output=True, text=True, check=check, input=input_text)

def _valid_ev(label: str) -> dict[str, Any]:
    return {"reachability": [f"cli -> service -> {label}"], "orphans_checked": True, "vision_alignment": f"Alinhado ao marco M39 para {label}", "e2e_evidence": f"pytest real validado em disco para {label}"}

def _seed_spec_in_db(repo: Path, spec_id: str, vis_id: str, crit_id: str) -> None:
    project_upsert_vision(str(repo), item_id=vis_id, milestone="M39", domain=spec_id, title=f"Visão {spec_id}", status="partial")
    project_upsert_spec(str(repo), spec_id=spec_id, title=f"Spec {spec_id}", scope_kind="user_facing", domain_scope=spec_id, vision_item_ids=[vis_id], rejected_alternatives=["Misturar diffs no mesmo diretório (Rejeitada: acopla ondas)"], status="active")
    project_upsert_criterion(str(repo), criterion_id=crit_id, spec_id=spec_id, given_when_then=f"Given {spec_id} When executado Then passa", status="verified_e2e", entry_point=f"cli:{spec_id}", e2e_evidence=f"pytest {spec_id} verde")

def _verifs(cid: str, vid: str, mod_name: str, test_name: str, sid: str) -> list[dict[str, str]]:
    return [
        {"kind": "criterion", "target_id": cid, "writer_ref": f"src/{mod_name}:2", "consumer_ref": "README.md:1", "test_ref": f"tests/{test_name}:2", "outcome": "fulfilled_full", "notes": f"Verificado em disco para {sid}."},
        {"kind": "vision", "target_id": vid, "writer_ref": f"src/{mod_name}:2", "consumer_ref": "README.md:1", "test_ref": f"tests/{test_name}:2", "outcome": "fulfilled_full", "notes": f"Visão {vid} coberta em disco."},
    ]

@pytest.fixture(scope="module")
def wave_base_template(tmp_path_factory: pytest.TempPathFactory, template_git_repo: Path) -> dict[str, Path]:
    tag = hashlib.sha256((PROJECT_SCHEMA_SQL + _MOD_A_TXT + _TEST_A_TXT + _MOD_B_TXT + _TEST_B_TXT).encode("utf-8")).hexdigest()[:8]
    cache_dir = Path(tempfile.gettempdir()) / f"suite_spec39_wave_tpl2_v{PROJECT_DB_USER_VERSION}_{tag}"
    if (cache_dir / "merged_repo" / ".git" / "HEAD").is_file() and (cache_dir / "lite_repo" / ".agents" / "project.db").is_file() and (cache_dir / "wt_a" / ".git").is_file():
        return {"git": cache_dir / "merged_repo", "lite": cache_dir / "lite_repo", "wt_a": cache_dir / "wt_a"}
    base_dir = tmp_path_factory.mktemp(f"spec39_two_level_tpl_{os.getpid()}")
    repo, wt_tpl = base_dir / "merged_repo", base_dir / "wt_a"
    shutil.copytree(template_git_repo, repo)
    for sid, mod_name, test_name, mod_txt, tst_txt in (("spec-a", "mod_a.py", "test_mod_a.py", _MOD_A_TXT, _TEST_A_TXT), ("spec-b", "mod_b.py", "test_mod_b.py", _MOD_B_TXT, _TEST_B_TXT)):
        _git(repo, "checkout", "-q", "-b", f"feat/{sid}", "main")
        (repo / "src").mkdir(parents=True, exist_ok=True); (repo / "tests").mkdir(parents=True, exist_ok=True)
        (repo / "src" / mod_name).write_text(mod_txt, encoding="utf-8"); (repo / "tests" / test_name).write_text(tst_txt, encoding="utf-8")
        _git(repo, "add", "src", "tests"); _git(repo, "commit", "-q", "-m", f"feat({sid}): implement")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "--no-ff", "-q", "-m", "merge spec-a", "feat/spec-a"); _git(repo, "merge", "--no-ff", "-q", "-m", "merge spec-b", "feat/spec-b")
    _git(repo, "worktree", "add", "-q", str(wt_tpl), "feat/spec-a")
    shutil.rmtree(repo / ".git" / "hooks", ignore_errors=True)
    assert project_init(str(repo), name="demo-39", stack="python", verify_cmd="pytest")["ok"] is True
    _seed_spec_in_db(repo, "spec-a", "vis-a", "crit-a"); _seed_spec_in_db(repo, "spec-b", "vis-b", "crit-b"); project_sync_modules(str(repo))
    st_t = PresenceStoreAdapter(); bt_t, vt_t = SubagentBindingAdapter(st_t), VerificationStoreAdapter(store=st_t)
    for sid, vid, cid, mn, tn in (("spec-a", "vis-a", "crit-a", "mod_a.py", "test_mod_a.py"), ("spec-b", "vis-b", "crit-b", "mod_b.py", "test_mod_b.py")):
        sub_t, c_t, sp_t, sc_t = f"tpl-sub-{sid}", f"tpl-c-{sid}", f"tpl-sp-{sid}", f"tpl-sc-{sid}"
        bt_t.bind_child_session(c_t, sub_t, "coder", 1.0); bt_t.bind_child_session(sp_t, sub_t, "spec-reviewer", 1.1); bt_t.bind_child_session(sc_t, sub_t, "security-reviewer", 1.2)
        ps = [str(repo / "src" / mn), str(repo / "tests" / tn)]
        for p in ps: vt_t.mark_tree_dirty(c_t, p, is_new_file=True, repo_root=str(repo.resolve()))
        _, d_t = vt_t.compute_candidate_entries_and_digest(ps, workspace=str(repo))
        vt_t.mark_tree_verified(sub_t, "pytest -q", d_t, static_passed=True, smoke_passed=True, smoke_cmd="smoke")
        assert submit_review_verdict(str(repo), sp_t, "spec-reviewer", "APPROVED", f"ok {sid}", spec_id=sid, evidence=_valid_ev(sid), verifications=_verifs(cid, vid, mn, tn, sid))["ok"] is True
        assert submit_review_verdict(str(repo), sc_t, "security-reviewer", "APPROVED", f"ok sec {sid}", spec_id=sid)["ok"] is True
    lite = base_dir / "lite_repo"
    shutil.copytree(repo, lite, ignore=shutil.ignore_patterns(".git"))
    (lite / ".git").mkdir(parents=True, exist_ok=True); (lite / ".git" / "HEAD").write_text("d" * 40 + "\n", encoding="utf-8")
    stage = Path(tempfile.gettempdir()) / f"suite_spec39_wave_st2_{os.getpid()}"
    try:
        if not (cache_dir / "wt_a" / ".git").is_file():
            shutil.rmtree(stage, ignore_errors=True); stage.mkdir(parents=True)
            shutil.copytree(repo, stage / "merged_repo"); shutil.copytree(lite, stage / "lite_repo"); shutil.copytree(wt_tpl, stage / "wt_a")
            os.replace(stage, cache_dir)
    except OSError:
        shutil.rmtree(stage, ignore_errors=True)
    return {"git": repo, "lite": lite, "wt_a": wt_tpl}

def _setup_two_child_wave(tmp_path: Path, base_template: dict[str, Path], *, prefix: str = "w1", live_wt_a: bool = False, real_git: bool = False, approve_b_sec: bool = True, sec_b_omit_spec_id: bool = False, include_b: bool = True, real_submit: bool = False) -> dict[str, Any]:
    repo, wt_a, wt_b = tmp_path / f"{prefix}_repo", tmp_path / f"{prefix}_wt_a", tmp_path / f"{prefix}_wt_b"
    shutil.copytree(base_template["git" if (live_wt_a or real_git) else "lite"], repo)
    if live_wt_a:
        shutil.copytree(base_template["wt_a"], wt_a)
        (wt_a / ".git").unlink(missing_ok=True); (wt_a / ".git").write_text(f"gitdir: {(repo / '.git' / 'worktrees' / 'wt_a').as_posix()}\n", encoding="utf-8")
        (repo / ".git" / "worktrees" / "wt_a" / "gitdir").write_text(f"{(wt_a / '.git').as_posix()}\n", encoding="utf-8")
    store = PresenceStoreAdapter()
    graph, binder, vstore = PresenceGraphAdapter(store), SubagentBindingAdapter(store), VerificationStoreAdapter(store)
    now, topo_id, sub_a, sub_b, repo_str = time.time(), f"{prefix}-topo", f"{prefix}-sub-a", f"{prefix}-sub-b", str(repo.resolve())
    store.upsert_session(topo_id, repo_str, repo_str, "m", "Integrar onda", "ACTIVE", now, explicit_role="orchestrator")
    graph.record_subagent_spawn(topo_id, repo_str, now + 1.0, agent_role="orchestrator", child_conv_id=sub_a, workspace_path=str(wt_a.resolve() if live_wt_a else wt_a))
    vstore.set_active_spec(sub_a, "spec-a")
    specs_cfg = [(sub_a, wt_a, "spec-a", "vis-a", "crit-a", "mod_a.py", "test_mod_a.py", _MOD_A_TXT, _TEST_A_TXT, True, False, live_wt_a)]
    if include_b:
        graph.record_subagent_spawn(topo_id, repo_str, now + 2.0, agent_role="orchestrator", child_conv_id=sub_b, workspace_path=str(wt_b))
        vstore.set_active_spec(sub_b, "spec-b")
        specs_cfg.append((sub_b, wt_b, "spec-b", "vis-b", "crit-b", "mod_b.py", "test_mod_b.py", _MOD_B_TXT, _TEST_B_TXT, approve_b_sec, sec_b_omit_spec_id, False))
    if real_submit:
        with closing(sqlite3.connect(str(ProjectDbCoreAdapter.project_db_path(repo)))) as _dc: _dc.execute("DELETE FROM review_audits;"); _dc.commit()
    for sub_id, wt, sid, vid, cid, mod_name, test_name, mod_txt, tst_txt, do_sec, omit_sid, is_live_wt in specs_cfg:
        coder_id, spec_rev, sec_rev = f"{prefix}-coder-{sid}", f"{prefix}-spec-rev-{sid}", f"{prefix}-sec-rev-{sid}"
        binder.bind_child_session(coder_id, sub_id, "coder", now + 3.0); binder.bind_child_session(spec_rev, sub_id, "spec-reviewer", now + 3.1); binder.bind_child_session(sec_rev, sub_id, "security-reviewer", now + 3.2)
        mod_path, test_path = wt / "src" / mod_name, wt / "tests" / test_name
        touched_paths, dirty_root = [mod_path, test_path], str(wt.resolve())
        for p in touched_paths: vstore.mark_tree_dirty(coder_id, str(p), is_new_file=True, repo_root=dirty_root)
        if real_submit:
            if not is_live_wt:
                mod_path.parent.mkdir(parents=True, exist_ok=True); test_path.parent.mkdir(parents=True, exist_ok=True)
                mod_path.write_text(mod_txt, encoding="utf-8"); test_path.write_text(tst_txt, encoding="utf-8")
            review_ws = str(wt) if is_live_wt else str(repo)
            _, c_dig = vstore.compute_candidate_entries_and_digest([str(p) for p in touched_paths], workspace=dirty_root)
            vstore.mark_tree_verified(sub_id, "pytest -q", c_dig, static_passed=True, smoke_passed=True, smoke_cmd="smoke")
            assert submit_review_verdict(review_ws, spec_rev, "spec-reviewer", "APPROVED", f"ok {sid}", spec_id=sid, evidence=_valid_ev(sid), verifications=_verifs(cid, vid, mod_name, test_name, sid))["ok"] is True
            if do_sec: assert submit_review_verdict(review_ws, sec_rev, "security-reviewer", "APPROVED", f"ok sec {sid}", **({} if omit_sid else {"spec_id": sid}))["ok"] is True
            if not is_live_wt: shutil.rmtree(wt, ignore_errors=True)
        else:
            m_sha, t_sha = hashlib.sha256((repo / "src" / mod_name).read_bytes()).hexdigest(), hashlib.sha256((repo / "tests" / test_name).read_bytes()).hexdigest()
            c_dig = _ima.compute_files_snapshot_digest([(str(mod_path.resolve()), m_sha), (str(test_path.resolve()), t_sha)])
            p_dig = _ima.compute_files_snapshot_digest([(str(mod_path.resolve()), m_sha)])
            vstore.mark_tree_verified(sub_id, "pytest -q", c_dig, static_passed=True, smoke_passed=True, smoke_cmd="smoke")
            vstore.record_signed_verdict(spec_rev, "spec-reviewer", "APPROVED", c_dig, f"ok {sid}", prod_files_digest=p_dig)
            if do_sec: vstore.record_signed_verdict(sec_rev, "security-reviewer", "APPROVED", c_dig, f"ok sec {sid}", prod_files_digest=p_dig)
            with closing(sqlite3.connect(str(ProjectDbCoreAdapter.project_db_path(repo)))) as _ac: _ac.execute("UPDATE review_audits SET files_digest = ? WHERE spec_id = ?", (c_dig, sid)); _ac.commit()
    return {"repo": repo, "wt_a": wt_a, "wt_b": wt_b, "store": store, "vstore": vstore, "topo_id": topo_id, "sub_a": sub_a, "sub_b": sub_b}

def _mark_topo_merged_and_verified(repo: Path, vstore: VerificationStoreAdapter, topo_id: str, files: list[Path], *, verify: bool = True) -> str:
    for f in files: vstore.mark_tree_dirty(topo_id, str(f), is_new_file=True, repo_root=str(repo.resolve()))
    _, dig = vstore.compute_candidate_entries_and_digest([str(f) for f in files], workspace=str(repo))
    if verify: vstore.mark_tree_verified(topo_id, "tools/dev.py check", dig, static_passed=True, smoke_passed=True, smoke_cmd="smoke")
    return dig

@settings(max_examples=20, deadline=None, database=None)
@given(requires_reviews=st.booleans(), has_pending=st.booleans(), skip_val=st.sampled_from([True, False, None, 1, "true"]))
def test_c0039_05_property_should_require_reviews_after_integration_fail_closed(requires_reviews: bool, has_pending: bool, skip_val: Any) -> None:
    """0039-c5 (propriedade): bypass só ocorre com requires_reviews=True, pending não-vazio e skip_topo_reviews is True."""
    pending = ["spec-reviewer (pendente)", "security-reviewer (pendente)"] if has_pending else []
    eff_req, eff_pend, bypass = should_require_reviews_after_integration(requires_reviews, pending, {"skip_topo_reviews": skip_val, "reason": "clean_merge_of_approved_sub_orchestrators"})
    should_bypass = requires_reviews and has_pending and (skip_val is True)
    assert eff_req is (False if should_bypass else requires_reviews); assert eff_pend == ([] if should_bypass else pending); assert bool(bypass) is should_bypass
    assert should_require_reviews_after_integration(True, pending, None) == (True, pending, "")
    assert should_require_reviews_after_integration(True, ["spec-reviewer"], {"skip_topo_reviews": True, "reason": ""}) == (False, [], "clean_merge_of_approved_sub_orchestrators")
    assert should_require_reviews_after_integration(True, ["spec-reviewer"], {"skip_topo_reviews": True, "reason": "custom_clean_reason"}) == (False, [], "custom_clean_reason")

_H_BASE, _H_A, _H_B, _H_M1, _H_M2, _H_DOC, _H_TWK = "0" * 40, "a" * 40, "b" * 40, "c" * 40, "d" * 40, "e" * 40, "f" * 40
_BLOB_A, _BLOB_B = "1" * 40, "2" * 40
_CLEAN_REV = f"{_H_M2} {_H_M1} {_H_B}\n{_H_M1} {_H_BASE} {_H_A}\n"
_CLEAN_DIFF = (
    f"{_H_M2}\x00:000000 100644 {'0'*40} {_BLOB_A} A\x00src/mod_a.py\x00:000000 100644 {'0'*40} {_BLOB_B} A\x00src/mod_b.py\x00"
    f"{_H_A}\x00:000000 100644 {'0'*40} {_BLOB_A} A\x00src/mod_a.py\x00{_H_B}\x00:000000 100644 {'0'*40} {_BLOB_B} A\x00src/mod_b.py\x00"
)
_DEFAULT_BLOBS = {f"{_H_A}:src/mod_a.py": _MOD_A_TXT, f"{_H_A}:tests/test_mod_a.py": _TEST_A_TXT, f"{_H_B}:src/mod_b.py": _MOD_B_TXT, f"{_H_B}:tests/test_mod_b.py": _TEST_B_TXT}

def _fake_git_runner(*, head: str = _H_M2, status_out: str = "", in_prog: str = "", rev_list: str = _CLEAN_REV, diff_by_stdin: dict[str, str] | None = None, default_diff: str = _CLEAN_DIFF, ancestor_ok: bool = True, mb_ok: bool = True, blobs: dict[str, str] | None = None) -> Any:
    _cp, blob_map = CompletedProcess, {**_DEFAULT_BLOBS, **(blobs or {})}
    def _runner(argv: list[str], **kw: Any) -> Any:
        cmd = argv[1:]
        if cmd[:2] == ["rev-parse", "--verify"] and cmd[-1] in {"MERGE_HEAD", "REBASE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD"}:
            return _cp(argv, 0 if cmd[-1] == in_prog else 1, stdout=(head if cmd[-1] == in_prog else ""), stderr="")
        if cmd[:2] == ["rev-parse", "--verify"]:
            sha = {"HEAD": head, "refs/heads/feat/spec-a": _H_A, "refs/heads/feat/spec-b": _H_B}.get(cmd[-1], "")
            return _cp(argv, 0 if sha else 128, stdout=(sha + "\n") if sha else "", stderr="")
        if cmd[0] == "status": return _cp(argv, 0, stdout=status_out, stderr="")
        if cmd[0] == "rev-list": return _cp(argv, 0, stdout=rev_list, stderr="")
        if cmd[:2] == ["merge-base", "--is-ancestor"]: return _cp(argv, 0 if ancestor_ok else 1, stdout="", stderr="")
        if cmd[:2] == ["merge-base", "--octopus"]: return _cp(argv, 0 if mb_ok else 1, stdout=(_H_BASE + "\n") if mb_ok else "", stderr="")
        if cmd[0] == "diff-tree": return _cp(argv, 0, stdout=(diff_by_stdin.get(str(kw.get("input_text") or ""), default_diff) if diff_by_stdin is not None else default_diff), stderr="")
        if cmd[0] == "for-each-ref": return _cp(argv, 0, stdout=f"{_H_A}\tfeat/spec-a\n{_H_B}\tfeat/spec-b\n", stderr="")
        if cmd[0] == "show" and len(cmd) >= 2 and cmd[1] in blob_map: return _cp(argv, 0, stdout=blob_map[cmd[1]], stderr="")
        return _cp(argv, 1, stdout="", stderr="unexpected")
    return _runner

def _bind_git_runner(monkeypatch: pytest.MonkeyPatch, runner: Any) -> Any:
    def _wrapped(repo_root: str, root_session_id: str, store: PresenceStoreAdapter, *, integration_verify_valid: bool) -> dict[str, Any]:
        return assess_topo_integration_merge(repo_root, root_session_id, store, integration_verify_valid=integration_verify_valid, runner=runner)
    monkeypatch.setattr(_rcs, "assess_topo_integration_merge", _wrapped); monkeypatch.setattr(_vs, "assess_topo_integration_merge", _wrapped)
    return runner

def _install_git_memo(monkeypatch: pytest.MonkeyPatch) -> Any:
    git_memo, bytes_memo, orig_run_git, orig_bytes = {}, {}, _ima._run_git, _ima.run_silent_bytes
    def _memo_run_git(argv: list[str], cwd: str | Path, runner: Any, *, input_text: str | None = None) -> Any:
        key = (tuple(argv), str(cwd), str(input_text or ""))
        return git_memo[key] if key in git_memo else git_memo.setdefault(key, orig_run_git(argv, cwd, runner, input_text=input_text))
    def _memo_bytes(argv: list[str], **kw: Any) -> Any:
        key = (tuple(argv), str(kw.get("cwd") or ""), kw.get("input_bytes") or b"")
        return bytes_memo[key] if key in bytes_memo else bytes_memo.setdefault(key, orig_bytes(argv, **kw))
    monkeypatch.setattr(_ima, "_run_git", _memo_run_git); monkeypatch.setattr(_ima, "run_silent_bytes", _memo_bytes)
    return _memo_bytes

def test_c0039_05_scenario1_clean_merge_and_topo_verify_skips_duplicate_reviews(tmp_path: Path, wave_base_template: dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    """Cenário 1 (E2E Git real): merge limpo --no-ff de 2 filhos APPROVED (wt_a vivo + wt_b fallback) + README.md + verify verde libera Topo."""
    env = _setup_two_child_wave(tmp_path, wave_base_template, prefix="s1", live_wt_a=True, sec_b_omit_spec_id=True, real_submit=True)
    repo, store, vstore, topo_id = env["repo"], env["store"], env["vstore"], env["topo_id"]
    (repo / "README.md").write_text("# Demo\n- Integrado spec-a e spec-b\n", encoding="utf-8")
    _mark_topo_merged_and_verified(repo, vstore, topo_id, [repo / "src" / "mod_a.py", repo / "src" / "mod_b.py", repo / "tests" / "test_mod_a.py", repo / "tests" / "test_mod_b.py"], verify=True)
    _install_git_memo(monkeypatch)
    assessment = assess_topo_integration_merge(str(repo), topo_id, store, integration_verify_valid=True)
    assert assessment == {"skip_topo_reviews": True, "reason": "clean_merge_of_approved_sub_orchestrators", "child_count": 2, "approved_children": 2, "clean_merge_verified": True, "has_new_wiring_or_conflict_edits": False}
    gs = get_tree_gate_status(str(repo), conv_id=topo_id)
    assert gs["verify_receipt"]["valid"] is True; assert gs["requires_reviews"] is False; assert gs["pending_reviews"] == []
    assert gs["integration_merge_bypass_reason"] == "clean_merge_of_approved_sub_orchestrators"
    assert evaluate_stop_gate({"conversationId": topo_id, "workspacePaths": [str(repo)], "terminationReason": "NO_TOOL_CALL"}, store=store) == {"decision": "allow"}
    assert ProjectDbCoreAdapter.check_integrity(repo)["ok"] is True

def test_c0039_05_scenario1b_doc_only_commit_and_removed_worktree_fallback(tmp_path: Path, wave_base_template: dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    """Cenário 1b: commit exclusivo de .agents/project.sql+README.md e worktrees removidos (fallback branch) mantêm bypass."""
    env = _setup_two_child_wave(tmp_path, wave_base_template, prefix="s1b", sec_b_omit_spec_id=True)
    repo, store, vstore, topo_id = env["repo"], env["store"], env["vstore"], env["topo_id"]
    _mark_topo_merged_and_verified(repo, vstore, topo_id, [repo / "src" / "mod_a.py", repo / "src" / "mod_b.py"], verify=True)
    doc_diff = {f"{_H_DOC} {_H_M2}\n": f"{_H_DOC}\x00:100644 100644 {'3'*40} {'4'*40} M\x00.agents/project.sql\x00:100644 100644 {'5'*40} {'6'*40} M\x00README.md\x00"}
    runner = _bind_git_runner(monkeypatch, _fake_git_runner(head=_H_DOC, rev_list=f"{_H_DOC} {_H_M2}\n{_CLEAN_REV}", diff_by_stdin=doc_diff, default_diff=_CLEAN_DIFF.replace(_H_M2, _H_DOC, 1)))
    after_doc = assess_topo_integration_merge(str(repo), topo_id, store, integration_verify_valid=True, runner=runner)
    assert after_doc["skip_topo_reviews"] is True; assert after_doc["clean_merge_verified"] is True; assert after_doc["has_new_wiring_or_conflict_edits"] is False; assert after_doc["reason"] == "clean_merge_of_approved_sub_orchestrators"
    assert evaluate_stop_gate({"conversationId": topo_id, "workspacePaths": [str(repo)], "terminationReason": "NO_TOOL_CALL"}, store=store) == {"decision": "allow"}

def test_c0039_05_scenario2_clean_merge_without_topo_verify_blocks_fail_closed(tmp_path: Path, wave_base_template: dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    """Cenário 2: merge limpo com filhos APPROVED mas sem verify integrado verde no Topo bloqueia fail-closed."""
    env = _setup_two_child_wave(tmp_path, wave_base_template, prefix="s2")
    repo, store, vstore, topo_id = env["repo"], env["store"], env["vstore"], env["topo_id"]
    _mark_topo_merged_and_verified(repo, vstore, topo_id, [repo / "src" / "mod_a.py", repo / "src" / "mod_b.py"], verify=False)
    runner = _bind_git_runner(monkeypatch, _fake_git_runner())
    assessment = assess_topo_integration_merge(str(repo), topo_id, store, integration_verify_valid=False, runner=runner)
    assert assessment["skip_topo_reviews"] is False; assert assessment["reason"] == "integration_verify_not_valid"; assert assessment["clean_merge_verified"] is True; assert assessment["has_new_wiring_or_conflict_edits"] is False
    gs = get_tree_gate_status(str(repo), conv_id=topo_id)
    assert gs["verify_receipt"]["valid"] is False; assert gs["requires_reviews"] is True; assert len(gs["pending_reviews"]) == 2; assert "integration_merge_bypass_reason" not in gs
    stop_res = evaluate_stop_gate({"conversationId": topo_id, "workspacePaths": [str(repo)], "terminationReason": "NO_TOOL_CALL"}, store=store)
    assert stop_res["decision"] == "continue"; assert "VERIFICAÇÃO COMPLETA OBRIGATÓRIA" in stop_res["reason"]

def test_c0039_05_scenario3a_uncommitted_new_wiring_requires_blind_reviews(tmp_path: Path, wave_base_template: dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    """Cenário 3a: arquivo novo src/wiring.py não-comitado pós-merge bloqueia exigindo dupla revisão cega."""
    env = _setup_two_child_wave(tmp_path, wave_base_template, prefix="s3a")
    repo, store, vstore, topo_id = env["repo"], env["store"], env["vstore"], env["topo_id"]
    wiring = repo / "src" / "wiring.py"
    wiring.write_text("# Role: service\nfrom src.mod_a import VAL_A\nTOTAL = VAL_A + 1\n", encoding="utf-8")
    project_sync_modules(str(repo))
    _mark_topo_merged_and_verified(repo, vstore, topo_id, [repo / "src" / "mod_a.py", repo / "src" / "mod_b.py", wiring], verify=True)
    runner = _bind_git_runner(monkeypatch, _fake_git_runner(status_out="?? src/wiring.py\x00 M .agents/project.sql\x00"))
    a_unc = assess_topo_integration_merge(str(repo), topo_id, store, integration_verify_valid=True, runner=runner)
    assert a_unc["clean_merge_verified"] is True; assert a_unc["has_new_wiring_or_conflict_edits"] is True; assert a_unc["skip_topo_reviews"] is False; assert a_unc["reason"] == "new_wiring_or_conflict_edits_detected"
    gs_unc = get_tree_gate_status(str(repo), conv_id=topo_id)
    assert gs_unc["requires_reviews"] is True; assert len(gs_unc["pending_reviews"]) == 2; assert "integration_merge_bypass_reason" not in gs_unc
    stop_unc = evaluate_stop_gate({"conversationId": topo_id, "workspacePaths": [str(repo)], "terminationReason": "NO_TOOL_CALL"}, store=store)
    assert stop_unc["decision"] == "continue"; assert "REVISÃO INDEPENDENTE OBRIGATÓRIA" in stop_unc["reason"]

def test_c0039_05_scenario3b_committed_post_merge_edit_requires_blind_reviews(tmp_path: Path, wave_base_template: dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    """Cenário 3b: commit de edição manual pós-merge (1 linha alterada em mod_a.py) bloqueia exigindo revisão cega."""
    env = _setup_two_child_wave(tmp_path, wave_base_template, prefix="s3b")
    repo, store, vstore, topo_id = env["repo"], env["store"], env["vstore"], env["topo_id"]
    _mark_topo_merged_and_verified(repo, vstore, topo_id, [repo / "src" / "mod_a.py", repo / "src" / "mod_b.py"], verify=True)
    tweak_diff = {f"{_H_TWK} {_H_M2}\n": f"{_H_TWK}\x00:100644 100644 {_BLOB_A} {'9'*40} M\x00src/mod_a.py\x00"}
    runner = _bind_git_runner(monkeypatch, _fake_git_runner(head=_H_TWK, rev_list=f"{_H_TWK} {_H_M2}\n{_CLEAN_REV}", diff_by_stdin=tweak_diff))
    a_com = assess_topo_integration_merge(str(repo), topo_id, store, integration_verify_valid=True, runner=runner)
    assert a_com["clean_merge_verified"] is True; assert a_com["has_new_wiring_or_conflict_edits"] is True; assert a_com["skip_topo_reviews"] is False; assert a_com["reason"] == "new_wiring_or_conflict_edits_detected"
    stop_com = evaluate_stop_gate({"conversationId": topo_id, "workspacePaths": [str(repo)], "terminationReason": "NO_TOOL_CALL"}, store=store)
    assert stop_com["decision"] == "continue"; assert "REVISÃO INDEPENDENTE OBRIGATÓRIA" in stop_com["reason"]

def test_c0039_05_scenario4_manual_conflict_resolution_diverging_from_children_blocks(tmp_path: Path, wave_base_template: dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    """Cenário 4: conflito pendente real em .git/MERGE_HEAD e resolução manual divergente dos filhos exigem dupla revisão cega."""
    env = _setup_two_child_wave(tmp_path, wave_base_template, prefix="s4")
    repo, store, vstore, topo_id = env["repo"], env["store"], env["vstore"], env["topo_id"]
    merge_head = repo / ".git" / "MERGE_HEAD"
    merge_head.write_text(_H_B + "\n", encoding="utf-8"); assert merge_head.is_file()
    mid_merge = assess_topo_integration_merge(str(repo), topo_id, store, integration_verify_valid=True)
    assert mid_merge["clean_merge_verified"] is False; assert mid_merge["has_new_wiring_or_conflict_edits"] is True; assert mid_merge["skip_topo_reviews"] is False
    merge_head.unlink()
    _mark_topo_merged_and_verified(repo, vstore, topo_id, [repo / "src" / "mod_a.py", repo / "src" / "mod_b.py"], verify=True)
    diverged = (
        f"{_H_M2}\x00:000000 100644 {'0'*40} {_BLOB_A} A\x00src/mod_a.py\x00:000000 100644 {'0'*40} {_BLOB_B} A\x00src/mod_b.py\x00:100644 100644 {'0'*40} {'7'*40} M\x00src/shared_mod.py\x00"
        f"{_H_A}\x00:000000 100644 {'0'*40} {_BLOB_A} A\x00src/mod_a.py\x00:100644 100644 {'0'*40} {'8'*40} M\x00src/shared_mod.py\x00"
        f"{_H_B}\x00:000000 100644 {'0'*40} {_BLOB_B} A\x00src/mod_b.py\x00:100644 100644 {'0'*40} {'9'*40} M\x00src/shared_mod.py\x00"
    )
    runner = _bind_git_runner(monkeypatch, _fake_git_runner(default_diff=diverged))
    resolved = assess_topo_integration_merge(str(repo), topo_id, store, integration_verify_valid=True, runner=runner)
    assert resolved["skip_topo_reviews"] is False; assert resolved["reason"] in {"new_wiring_or_conflict_edits_detected", "merge_not_verified_clean"}
    gs = get_tree_gate_status(str(repo), conv_id=topo_id)
    assert gs["requires_reviews"] is True; assert len(gs["pending_reviews"]) == 2
    stop_res = evaluate_stop_gate({"conversationId": topo_id, "workspacePaths": [str(repo)], "terminationReason": "NO_TOOL_CALL"}, store=store)
    assert stop_res["decision"] == "continue"; assert "REVISÃO INDEPENDENTE OBRIGATÓRIA" in stop_res["reason"]
    assert resolved["child_count"] == 2

def test_c0039_05_scenario5_unapproved_or_dirty_child_blocks_fail_closed(tmp_path: Path, wave_base_template: dict[str, Path]) -> None:
    """Cenário 5: filho sem APPROVED, sem review_audits, com mutants_survived>0 ou dirty_code=True bloqueia fail-closed."""
    env = _setup_two_child_wave(tmp_path, wave_base_template, prefix="s5", approve_b_sec=False)
    repo, store, vstore, topo_id, sub_b, wt_b = env["repo"], env["store"], env["vstore"], env["topo_id"], env["sub_b"], env["wt_b"]
    _mark_topo_merged_and_verified(repo, vstore, topo_id, [repo / "src" / "mod_a.py", repo / "src" / "mod_b.py"], verify=True)
    res_unapp = assess_topo_integration_merge(str(repo), topo_id, store, integration_verify_valid=True)
    assert res_unapp["child_count"] == 2; assert res_unapp["approved_children"] == 1; assert res_unapp["skip_topo_reviews"] is False; assert res_unapp["reason"] == "unapproved_child_sub_orchestrators"
    stop_unapp = evaluate_stop_gate({"conversationId": topo_id, "workspacePaths": [str(repo)], "terminationReason": "NO_TOOL_CALL"}, store=store)
    assert stop_unapp["decision"] == "continue"; assert "REVISÃO INDEPENDENTE OBRIGATÓRIA" in stop_unapp["reason"]
    (wt_b / "src").mkdir(parents=True, exist_ok=True); (wt_b / "tests").mkdir(parents=True, exist_ok=True)
    (wt_b / "src" / "mod_b.py").write_text(_MOD_B_TXT, encoding="utf-8"); (wt_b / "tests" / "test_mod_b.py").write_text(_TEST_B_TXT, encoding="utf-8")
    assert submit_review_verdict(str(repo), "s5-sec-rev-spec-b", "security-reviewer", "APPROVED", "ok sec b", spec_id="spec-b")["ok"] is True
    shutil.rmtree(wt_b, ignore_errors=True)
    vstore.set_active_spec(sub_b, "spec-never-audited")
    res_no_audit = assess_topo_integration_merge(str(repo), topo_id, store, integration_verify_valid=True)
    assert res_no_audit["child_count"] == 2; assert res_no_audit["approved_children"] == 1; assert res_no_audit["skip_topo_reviews"] is False; assert res_no_audit["reason"] == "unapproved_child_sub_orchestrators"
    vstore.set_active_spec(sub_b, "spec-b")
    assert assess_topo_integration_merge(str(repo), topo_id, store, integration_verify_valid=True, runner=_fake_git_runner())["skip_topo_reviews"] is True
    b_dig = str(vstore.get_tree_state(sub_b)["last_verified_digest"])
    vstore.mark_tree_verified(sub_b, "pytest -q", b_dig, mutants_survived=1, static_passed=True, smoke_passed=True, smoke_cmd="smoke")
    res_mut = assess_topo_integration_merge(str(repo), topo_id, store, integration_verify_valid=True, runner=_fake_git_runner())
    assert res_mut["approved_children"] == 1; assert res_mut["skip_topo_reviews"] is False; assert res_mut["reason"] == "unapproved_child_sub_orchestrators"
    vstore.mark_tree_verified(sub_b, "pytest -q", b_dig, mutants_survived=0, static_passed=True, smoke_passed=True, smoke_cmd="smoke")
    vstore.mark_tree_dirty(sub_b, str(wt_b / "src" / "mod_b.py"), is_new_file=False, repo_root=str(wt_b.resolve()))
    res_dirty = assess_topo_integration_merge(str(repo), topo_id, store, integration_verify_valid=True)
    assert res_dirty["child_count"] == 2; assert res_dirty["approved_children"] == 1; assert res_dirty["skip_topo_reviews"] is False; assert res_dirty["reason"] == "unapproved_child_sub_orchestrators"

def test_c0039_05_scenario6_sub_orchestrator_cannot_bypass_and_git_errors_fail_closed(tmp_path: Path, wave_base_template: dict[str, Path]) -> None:
    """Cenário 6: Sub-Orchestrator nunca obtém bypass; branch não-mesclada, bordas de protocolo e erro Git fail-closed."""
    env = _setup_two_child_wave(tmp_path, wave_base_template, prefix="s6")
    repo, store, vstore, topo_id, sub_a, wt_a = env["repo"], env["store"], env["vstore"], env["topo_id"], env["sub_a"], env["wt_a"]
    sub_res = assess_topo_integration_merge(str(wt_a), sub_a, store, integration_verify_valid=True)
    assert sub_res["skip_topo_reviews"] is False; assert sub_res["reason"] == "no_child_sub_orchestrators"; assert sub_res["child_count"] == 0
    assert assess_topo_integration_merge(str(repo), "", store, integration_verify_valid=True)["skip_topo_reviews"] is False
    assert _ima._is_child_approved({"root_session_id": "", "conversation_id": ""}, str(repo), vstore) is False
    assert _ima._resolve_child_heads(str(repo), _H_M2, [({"workspace_path": str(wt_a), "active_spec_id": "spec-a", "branch": "feat/nonexistent"}, vstore.get_tree_state(sub_a))], _fake_git_runner(), check_ancestor=False) is None
    unm = assess_topo_integration_merge(str(repo), topo_id, store, integration_verify_valid=True, runner=_fake_git_runner(rev_list=f"{_H_M2} {_H_BASE}\n", ancestor_ok=False))
    assert unm["approved_children"] == 2; assert unm["clean_merge_verified"] is False; assert unm["skip_topo_reviews"] is False; assert unm["reason"] == "merge_not_verified_clean"
    assert assess_topo_integration_merge(str(repo), topo_id, store, integration_verify_valid=True, runner=_fake_git_runner(in_prog="MERGE_HEAD"))["has_new_wiring_or_conflict_edits"] is True
    assert assess_topo_integration_merge(str(repo), topo_id, store, integration_verify_valid=True, runner=_fake_git_runner(status_out="UU src/shared_mod.py\x00"))["has_new_wiring_or_conflict_edits"] is True
    assert assess_topo_integration_merge(str(repo), topo_id, store, integration_verify_valid=True, runner=_fake_git_runner(status_out="R  src/new.py\x00src/old.py\x00"))["has_new_wiring_or_conflict_edits"] is True
    assert assess_topo_integration_merge(str(repo), topo_id, store, integration_verify_valid=True, runner=_fake_git_runner(status_out="bad\x00"))["skip_topo_reviews"] is False
    assert assess_topo_integration_merge(str(repo), topo_id, store, integration_verify_valid=True, runner=_fake_git_runner(mb_ok=False))["skip_topo_reviews"] is False
    err_res = assess_topo_integration_merge(str(repo), topo_id, store, integration_verify_valid=True, runner=lambda a, **_k: CompletedProcess(a, 128, "", "fatal"))
    assert err_res["clean_merge_verified"] is False; assert err_res["skip_topo_reviews"] is False; assert err_res["reason"] == "merge_not_verified_clean"
    def _oserr(_a: list[str], **_k: Any) -> Any: raise OSError("git executable missing")
    os_err_res = assess_topo_integration_merge(str(repo), topo_id, store, integration_verify_valid=True, runner=_oserr)
    assert os_err_res["clean_merge_verified"] is False; assert os_err_res["skip_topo_reviews"] is False
    (wt_a / "src").mkdir(parents=True, exist_ok=True)
    extra_sub = wt_a / "src" / "extra_sub.py"
    extra_sub.write_text("# Role: value\nEXTRA = 1\n", encoding="utf-8")
    vstore.mark_tree_dirty(sub_a, str(extra_sub), is_new_file=True, repo_root=str(wt_a.resolve()))
    _, sub_dig = vstore.compute_candidate_entries_and_digest([str(extra_sub)], workspace=str(wt_a))
    vstore.mark_tree_verified(sub_a, "pytest -q", sub_dig, static_passed=True, smoke_passed=True, smoke_cmd="smoke")
    sub_gs = get_tree_gate_status(str(wt_a), conv_id=sub_a)
    assert sub_gs["requires_reviews"] is True; assert len(sub_gs["pending_reviews"]) >= 1; assert "integration_merge_bypass_reason" not in sub_gs
    sub_stop = evaluate_stop_gate({"conversationId": sub_a, "workspacePaths": [str(wt_a)], "terminationReason": "NO_TOOL_CALL"}, store=store)
    assert sub_stop["decision"] == "continue"; assert "REVISÃO INDEPENDENTE OBRIGATÓRIA" in sub_stop["reason"]

def test_fix39c_brecha1_pre_wave_topo_commit_backdoor_blocks_fail_closed(tmp_path: Path, wave_base_template: dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    """Fix C (Brecha 1): commit pré-onda src/backdoor.py no Topo (fora dos child_diffs) bloqueia fail-closed."""
    env = _setup_two_child_wave(tmp_path, wave_base_template, prefix="fc1")
    repo, store, vstore, topo_id = env["repo"], env["store"], env["vstore"], env["topo_id"]
    backdoor = repo / "src" / "backdoor.py"
    backdoor.write_text("# Role: value\nBACKDOOR = True\n", encoding="utf-8")
    project_sync_modules(str(repo))
    _mark_topo_merged_and_verified(repo, vstore, topo_id, [backdoor, repo / "src" / "mod_a.py", repo / "src" / "mod_b.py"], verify=True)
    runner = _bind_git_runner(monkeypatch, _fake_git_runner())
    res = assess_topo_integration_merge(str(repo), topo_id, store, integration_verify_valid=True, runner=runner)
    assert res["clean_merge_verified"] is True; assert res["has_new_wiring_or_conflict_edits"] is True
    assert res["skip_topo_reviews"] is False; assert res["reason"] == "new_wiring_or_conflict_edits_detected"
    stop_res = evaluate_stop_gate({"conversationId": topo_id, "workspacePaths": [str(repo)], "terminationReason": "NO_TOOL_CALL"}, store=store)
    assert stop_res["decision"] == "continue"; assert "REVISÃO INDEPENDENTE OBRIGATÓRIA" in stop_res["reason"]

def test_fix39c_brecha2_child_branch_amend_blocks_fail_closed(tmp_path: Path, wave_base_template: dict[str, Path]) -> None:
    """Fix C (Brecha 2a): amend no conteúdo da branch do filho fora do files_digest aprovado bloqueia fail-closed."""
    env = _setup_two_child_wave(tmp_path, wave_base_template, prefix="fc2a")
    repo, store, vstore, topo_id = env["repo"], env["store"], env["vstore"], env["topo_id"]
    _mark_topo_merged_and_verified(repo, vstore, topo_id, [repo / "src" / "mod_a.py", repo / "src" / "mod_b.py"], verify=True)
    amended_runner = _fake_git_runner(blobs={f"{_H_A}:src/mod_a.py": "# Role: value\nVAL_A = 999\n"})
    res_amend = assess_topo_integration_merge(str(repo), topo_id, store, integration_verify_valid=True, runner=amended_runner)
    assert res_amend["skip_topo_reviews"] is False; assert res_amend["clean_merge_verified"] is False

def test_fix39c_brecha2b_child_branch_extra_file_blocks_fail_closed(tmp_path: Path, wave_base_template: dict[str, Path]) -> None:
    """Fix C (Brecha 2b): arquivo extra src/sneaky.py na branch do filho fora de touched_files bloqueia fail-closed."""
    env = _setup_two_child_wave(tmp_path, wave_base_template, prefix="fc2b")
    repo, store, vstore, topo_id = env["repo"], env["store"], env["vstore"], env["topo_id"]
    _mark_topo_merged_and_verified(repo, vstore, topo_id, [repo / "src" / "mod_a.py", repo / "src" / "mod_b.py"], verify=True)
    sneaky_diff = (
        f"{_H_M2}\x00:000000 100644 {'0'*40} {_BLOB_A} A\x00src/mod_a.py\x00:000000 100644 {'0'*40} {_BLOB_B} A\x00src/mod_b.py\x00:000000 100644 {'0'*40} {'3'*40} A\x00src/sneaky.py\x00"
        f"{_H_A}\x00:000000 100644 {'0'*40} {_BLOB_A} A\x00src/mod_a.py\x00:000000 100644 {'0'*40} {'3'*40} A\x00src/sneaky.py\x00"
        f"{_H_B}\x00:000000 100644 {'0'*40} {_BLOB_B} A\x00src/mod_b.py\x00"
    )
    res_extra = assess_topo_integration_merge(str(repo), topo_id, store, integration_verify_valid=True, runner=_fake_git_runner(default_diff=sneaky_diff))
    assert res_extra["skip_topo_reviews"] is False; assert res_extra["clean_merge_verified"] is False

def test_fix39c_brecha3_empty_active_spec_validates_project_db_audits_by_digest(tmp_path: Path, wave_base_template: dict[str, Path]) -> None:
    """Fix C (Brecha 3): active_spec_id vazio (pós-completed) exige review_audits no .agents/project.db pelo files_digest."""
    env = _setup_two_child_wave(tmp_path, wave_base_template, prefix="fc3")
    repo, store, vstore, topo_id, sub_b = env["repo"], env["store"], env["vstore"], env["topo_id"], env["sub_b"]
    _mark_topo_merged_and_verified(repo, vstore, topo_id, [repo / "src" / "mod_a.py", repo / "src" / "mod_b.py"], verify=True)
    vstore.set_active_spec(sub_b, "")
    runner = _fake_git_runner()
    res_ok = assess_topo_integration_merge(str(repo), topo_id, store, integration_verify_valid=True, runner=runner)
    assert res_ok["approved_children"] == 2; assert res_ok["skip_topo_reviews"] is True
    db_path = ProjectDbCoreAdapter.project_db_path(repo)
    b_dig = str(vstore.get_tree_state(sub_b)["last_verified_digest"])
    with closing(sqlite3.connect(str(db_path))) as conn:
        conn.execute("DELETE FROM review_audits WHERE files_digest = ?", (b_dig,)); conn.commit()
    res_missing = assess_topo_integration_merge(str(repo), topo_id, store, integration_verify_valid=True, runner=runner)
    assert res_missing["approved_children"] == 1; assert res_missing["skip_topo_reviews"] is False; assert res_missing["reason"] == "unapproved_child_sub_orchestrators"

def test_fix39c_removed_worktree_custom_branch_and_post_approval_tamper(tmp_path: Path, wave_base_template: dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    """Fix C (Brecha 2): worktree removido + branch customizada custom/my-spec + workspace=inherit validados via blobs Git."""
    repo, wt = tmp_path / "fc5_repo", tmp_path / "fc5_wt"
    fc5_tag = hashlib.sha256((PROJECT_SCHEMA_SQL + "CUSTOM=42").encode("utf-8")).hexdigest()[:8]
    fc5_tpl = Path(tempfile.gettempdir()) / f"suite_spec39_fc5_v{PROJECT_DB_USER_VERSION}_{fc5_tag}"
    if (fc5_tpl / ".git" / "refs" / "heads" / "custom" / "my-spec").is_file() and (fc5_tpl / ".agents" / "project.db").is_file():
        shutil.copytree(fc5_tpl, repo)
    else:
        shutil.copytree(wave_base_template["git"], repo)
        _seed_spec_in_db(repo, "my-spec", "vis-my", "crit-my")
        _git(repo, "worktree", "add", "-q", "-b", "custom/my-spec", str(wt), "main")
        (wt / "src" / "custom_mod.py").write_text("# Role: value\nCUSTOM = 42\n", encoding="utf-8")
        (wt / "tests" / "test_custom_mod.py").write_text("# Role: adapter\ndef test_custom() -> None:\n    assert 42 == 42\n", encoding="utf-8")
        _git(wt, "add", "src/custom_mod.py", "tests/test_custom_mod.py"); _git(wt, "commit", "-q", "-m", "feat(my-spec): custom branch")
        project_sync_modules(str(wt))
        shutil.rmtree(wt)
        _git(repo, "merge", "--no-ff", "-q", "-m", "merge custom/my-spec", "custom/my-spec")
        st_f = Path(tempfile.gettempdir()) / f"suite_spec39_fc5_stage_{os.getpid()}"
        try: shutil.rmtree(st_f, ignore_errors=True); shutil.copytree(repo, st_f); os.replace(st_f, fc5_tpl)
        except OSError: shutil.rmtree(st_f, ignore_errors=True)
    mod_p, tst_p = wt / "src" / "custom_mod.py", wt / "tests" / "test_custom_mod.py"
    mod_p.parent.mkdir(parents=True, exist_ok=True); tst_p.parent.mkdir(parents=True, exist_ok=True)
    mod_p.write_text("# Role: value\nCUSTOM = 42\n", encoding="utf-8"); tst_p.write_text("# Role: adapter\ndef test_custom() -> None:\n    assert 42 == 42\n", encoding="utf-8")
    store = PresenceStoreAdapter()
    graph, binder, vstore = PresenceGraphAdapter(store), SubagentBindingAdapter(store), VerificationStoreAdapter(store)
    now, topo_id, sub_id, repo_str = time.time(), "fc5-topo", "fc5-sub", str(repo.resolve())
    store.upsert_session(topo_id, repo_str, repo_str, "m", "Integrar custom", "ACTIVE", now, explicit_role="orchestrator")
    graph.record_subagent_spawn(topo_id, repo_str, now + 1.0, agent_role="orchestrator", child_conv_id=sub_id, workspace_path=repo_str)
    vstore.set_active_spec(sub_id, "my-spec")
    binder.bind_child_session("fc5-coder", sub_id, "coder", now + 2.0); binder.bind_child_session("fc5-spec", sub_id, "spec-reviewer", now + 2.1); binder.bind_child_session("fc5-sec", sub_id, "security-reviewer", now + 2.2)
    for p in (mod_p, tst_p): vstore.mark_tree_dirty("fc5-coder", str(p), is_new_file=True, repo_root=str(wt.resolve()))
    _, c_dig = vstore.compute_candidate_entries_and_digest([str(mod_p), str(tst_p)], workspace=str(wt))
    vstore.mark_tree_verified(sub_id, "pytest -q", c_dig, static_passed=True, smoke_passed=True, smoke_cmd="smoke")
    assert submit_review_verdict(str(repo), "fc5-spec", "spec-reviewer", "APPROVED", "ok my", spec_id="my-spec", evidence=_valid_ev("my-spec"), verifications=_verifs("crit-my", "vis-my", "custom_mod.py", "test_custom_mod.py", "my-spec"))["ok"] is True
    assert submit_review_verdict(str(repo), "fc5-sec", "security-reviewer", "APPROVED", "ok sec my", spec_id="my-spec")["ok"] is True
    shutil.rmtree(wt); assert not wt.exists()
    _mark_topo_merged_and_verified(repo, vstore, topo_id, [repo / "src" / "custom_mod.py", repo / "tests" / "test_custom_mod.py"], verify=True)
    memo_bytes = _install_git_memo(monkeypatch)
    ok_res = assess_topo_integration_merge(str(repo), topo_id, store, integration_verify_valid=True)
    assert ok_res["skip_topo_reviews"] is True; assert ok_res["clean_merge_verified"] is True

    def _tampered_bytes(argv: list[str], **kw: Any) -> Any:
        proc = memo_bytes(argv, **kw)
        return CompletedProcess(proc.args, proc.returncode, stdout=proc.stdout.replace(b"CUSTOM = 42", b"CUSTOM = 99"), stderr=proc.stderr)
    monkeypatch.setattr(_ima, "run_silent_bytes", _tampered_bytes)
    tampered = assess_topo_integration_merge(str(repo), topo_id, store, integration_verify_valid=True)
    assert tampered["skip_topo_reviews"] is False; assert tampered["clean_merge_verified"] is False

def test_fix39c_stop_gate_and_pretool_in_secondary_worktree_e2e(tmp_path: Path, wave_base_template: dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    """Fix C (Item 1): evaluate_stop_gate, process_pre/post_tool_gate e get_tree_gate_status em wt_a usam wt_a."""
    env = _setup_two_child_wave(tmp_path, wave_base_template, prefix="fc6", live_wt_a=True, include_b=False)
    repo, wt_a, store, vstore, sub_a = env["repo"], env["wt_a"], env["store"], env["vstore"], env["sub_a"]
    assert not (wt_a / "src" / "mod_b.py").exists(); assert (repo / "src" / "mod_b.py").is_file()
    assert evaluate_stop_gate({"conversationId": sub_a, "workspacePaths": [str(wt_a)], "terminationReason": "NO_TOOL_CALL"}, store=store) == {"decision": "allow"}
    assert evaluate_stop_gate({"conversationId": sub_a, "workspacePaths": [str(repo)], "terminationReason": "NO_TOOL_CALL"}, store=store) == {"decision": "allow"}
    gs_wt = get_tree_gate_status(str(wt_a), conv_id=sub_a, store=store)
    assert gs_wt["verify_receipt"]["valid"] is True and gs_wt["pending_reviews"] == []
    # _is_child_approved com live wt_a existe mas arquivos removidos (candidates=[]) rejeita fail-closed
    ch_a = {"root_session_id": sub_a, "conversation_id": sub_a, "workspace_path": str(wt_a), "active_spec_id": "spec-a"}
    assert _ima._is_child_approved(ch_a, str(repo), vstore) is True
    m_bak, t_bak = (wt_a / "src" / "mod_a.py").read_text(encoding="utf-8"), (wt_a / "tests" / "test_mod_a.py").read_text(encoding="utf-8")
    (wt_a / "src" / "mod_a.py").unlink(); (wt_a / "tests" / "test_mod_a.py").unlink()
    assert _ima._is_child_approved(ch_a, str(repo), vstore) is False
    (wt_a / "src" / "mod_a.py").write_text(m_bak, encoding="utf-8"); (wt_a / "tests" / "test_mod_a.py").write_text(t_bak, encoding="utf-8")
    # PreToolUse + PostToolUse (run_command) em wt_a preservam dirty_code e repo_root=wt_a
    assert process_pre_tool_gate({"conversationId": sub_a, "workspacePaths": [str(wt_a)], "toolCall": {"name": "run_command", "args": {"CommandLine": "python -c 'pass'"}}}, store=store)["decision"] == "allow"
    (wt_a / "src" / "mod_a.py").write_text("# Role: value\nVAL_A = 11\n", encoding="utf-8")
    touched_sig: list[bool] = []
    process_post_tool_gate({"conversationId": sub_a, "workspacePaths": [str(wt_a)], "toolCall": {"name": "run_command", "args": {"CommandLine": "python -c 'pass'"}}}, store=store, touched_signal=touched_sig)
    assert touched_sig == [True]
    unsynced = wt_a / "src" / "unsynced_a.py"
    pre = process_pre_tool_gate({"conversationId": sub_a, "workspacePaths": [str(wt_a)], "toolCall": {"name": "write_file", "args": {"Path": str(unsynced), "Content": "# Role: value\nU = 1\n"}}}, store=store)
    assert pre["decision"] == "allow"
    unsynced.write_text("# Role: value\nU = 1\n", encoding="utf-8")
    tstate_a = vstore.get_tree_state(sub_a)
    assert Path(tstate_a["repo_root"]).resolve() == wt_a.resolve(); assert str((wt_a / "src" / "mod_a.py").resolve()) in tstate_a["touched_files"]
    _, new_dig = vstore.compute_candidate_entries_and_digest(tstate_a["touched_files"], workspace=str(wt_a))
    vstore.mark_tree_verified(sub_a, "pytest -q", new_dig, static_passed=True, smoke_passed=True, smoke_cmd="smoke")
    vstore.record_signed_verdict("fc6-spec-rev-spec-a", "spec-reviewer", "APPROVED", new_dig, "ok")
    vstore.record_signed_verdict("fc6-sec-rev-spec-a", "security-reviewer", "APPROVED", new_dig, "ok")
    blocked = evaluate_stop_gate({"conversationId": sub_a, "workspacePaths": [str(wt_a)], "terminationReason": "NO_TOOL_CALL"}, store=store)
    assert blocked["decision"] == "continue"; assert "ausentes no banco" in blocked["reason"]
    # get_tree_gate_status fronteiras em memória: auto_root em wt_a sem sessão na raiz, repo aninhado em wt_a e subdiretório src
    store.mark_session_status(env["topo_id"], "STOPPED", time.time()); store.mark_session_status(sub_a, "STOPPED", time.time())
    with closing(store.connect()) as _c: _c.execute("DELETE FROM verification_trees;"); _c.commit()
    monkeypatch.delenv("AGY_CONVERSATION_ID", raising=False); monkeypatch.delenv("AGY_SESSION_ID", raising=False)
    vstore.mark_tree_dirty("sub-only-wt", str(wt_a / "src" / "mod_a.py"), is_new_file=False, repo_root=_ima.canonicalize_fs_path(wt_a))
    assert get_tree_gate_status(str(wt_a), conv_id="default", store=store)["root_session_id"] == "sub-only-wt"
    nested = wt_a / "scratch" / "nested_repo"; (nested / ".git").mkdir(parents=True); nf = nested / "x.py"; nf.write_text("# Role: value\nX = 1\n", encoding="utf-8")
    vstore.mark_tree_dirty("sub-nested", str(nf), is_new_file=True, repo_root=str(nested.resolve()))
    assert get_tree_gate_status(str(wt_a), conv_id="sub-nested", store=store)["requires_reviews"] is False
    shutil.rmtree(wt_a / "scratch")
    tf = repo / "tests" / "mod_inside_tests.py"; tf.write_text("# Role: value\nT = 1\n", encoding="utf-8")
    vstore.mark_tree_dirty("sub-subdir", str(tf), is_new_file=True, repo_root=str((repo / "tests").resolve()))
    assert get_tree_gate_status(str(repo / "tests"), conv_id="sub-subdir", store=store)["requires_reviews"] is True
