# Role: adapter
"""Testes de regressão R4 da Spec 0039: SEC-C1 (HEAD merge/commit), SEC-C2 (peer worktree), SPEC-1 e SPEC-2."""

from __future__ import annotations

import hashlib, os, shutil, subprocess, tempfile, time
from contextlib import closing
from pathlib import Path
from subprocess import CompletedProcess

import pytest

from suite.adapters import project_scale_config_adapter as psca, verification_state_adapter as vsa
from suite.adapters.presence_graph_adapter import PresenceGraphAdapter
from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter
from suite.adapters.subagent_binding_adapter import SubagentBindingAdapter
from suite.adapters.verification_store_adapter import VerificationStoreAdapter
from suite.adapters.workspace_session_adapter import has_mvi_context_dir, has_project_db_store
from suite.services.project_db_service import (
    project_init, project_sync_modules, project_upsert_criterion, project_upsert_spec, project_upsert_vision,
)
from suite.services.review_certification_service import submit_review_verdict
from suite.services.session_lifecycle_service import MVI_STOP_GUARD_REASON, evaluate_mvi_stop_guard
from suite.services.verification_service import evaluate_stop_gate, process_post_tool_gate, process_pre_tool_gate
from suite.services.workspace_doctor_service import build_session_start_workspace_hint

_GIT_ENV = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z"}
_MOD_A = "# Role: value\nVAL_A = 10\n"
_TEST_A = "# Role: adapter\ndef test_mod_a() -> None:\n    assert 2 + 2 == 4\n"


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=str(cwd), env=_GIT_ENV, capture_output=True, text=True, check=True)


def _seed_meta(ws: Path, meta: dict[str, str]) -> None:
    with closing(ProjectDbCoreAdapter.connect_rw(ws)) as conn:
        for k, v in meta.items():
            conn.execute("INSERT OR REPLACE INTO project_meta (key, value, updated_at) VALUES (?, ?, '2026-01-01T00:00:00Z');", (k, v))
        conn.commit()


def test_sec_c1_head_helpers_fast_path_worktree_fallback_and_diff_tree(
    fast_git_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SEC-C1 (unidade): read_git_head_sha fast-path/worktree/fallback e inspect_git_head_transition_code_files."""
    no_git, fake_git = tmp_path / "plain_no_git", tmp_path / "fake_empty_git"
    no_git.mkdir(); (fake_git / ".git").mkdir(parents=True)
    assert vsa.read_git_head_sha("") == ""; assert vsa.read_git_head_sha(tmp_path / "missing_dir") == ""; assert vsa.read_git_head_sha(no_git) == ""

    real_head = (fast_git_repo / ".git" / "refs" / "heads" / "main").read_text(encoding="utf-8").strip().lower()
    assert len(real_head) == 40
    wt_ref, wt_det, sub_dir = tmp_path / "wt_ref", tmp_path / "wt_det", fast_git_repo / "sub"
    g_ref, g_det = fast_git_repo / ".git" / "worktrees" / "wt_ref", fast_git_repo / ".git" / "worktrees" / "wt_det"
    for d in (wt_ref, wt_det, sub_dir, g_ref, g_det): d.mkdir(parents=True, exist_ok=True)
    (g_ref / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (wt_ref / ".git").write_text(f"gitdir: {g_ref.as_posix()}\n", encoding="utf-8")
    (g_det / "HEAD").write_text(real_head.upper() + "\n", encoding="utf-8")
    (wt_det / ".git").write_text(f"gitdir: {g_det.as_posix()}\n", encoding="utf-8")

    # Fast path (repo principal, subdiretório, worktree ref/detached e fake .git) sem subprocesso
    monkeypatch.setattr(vsa, "run_silent", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("sem subprocesso")))
    assert vsa.read_git_head_sha(fast_git_repo) == real_head; assert vsa.read_git_head_sha(sub_dir) == real_head
    assert vsa.read_git_head_sha(wt_ref) == real_head; assert vsa.read_git_head_sha(wt_det) == real_head
    assert vsa.read_git_head_sha(fake_git) == ""

    # Fallback via git rev-parse com GIT_DIR definido (uppercase normalizado + erro/OSError -> "")
    monkeypatch.setenv("GIT_DIR", str(fast_git_repo / ".git"))
    monkeypatch.setattr(vsa, "run_silent", lambda argv, **_k: CompletedProcess(argv, 0, real_head.upper() + "\n", ""))
    assert vsa.read_git_head_sha(fast_git_repo) == real_head
    monkeypatch.setattr(vsa, "run_silent", lambda argv, **_k: CompletedProcess(argv, 128, "", "fatal"))
    assert vsa.read_git_head_sha(fast_git_repo) == ""
    monkeypatch.setattr(vsa, "run_silent", lambda *_a, **_k: (_ for _ in ()).throw(OSError("no git")))
    assert vsa.read_git_head_sha(fast_git_repo) == ""
    monkeypatch.delenv("GIT_DIR")

    # inspect_git_head_transition_code_files: validação fail-closed + parser -z (A/M/D/non-tracked/dedup)
    sha1, sha2 = "a" * 40, "b" * 40
    assert vsa.inspect_git_head_transition_code_files(fast_git_repo, "", sha2) == []
    assert vsa.inspect_git_head_transition_code_files(fast_git_repo, sha1, sha1) == []
    assert vsa.inspect_git_head_transition_code_files(fast_git_repo, "--bad", sha2) == []
    assert vsa.inspect_git_head_transition_code_files(tmp_path / "missing", sha1, sha2) == []
    (fast_git_repo / "src").mkdir(exist_ok=True)
    added_p, mod_p = fast_git_repo / "src" / "new_a.py", fast_git_repo / "src" / "upd_b.py"
    added_p.write_text(_MOD_A, encoding="utf-8"); mod_p.write_text(_MOD_A, encoding="utf-8")
    raw_z = "A\x00src/new_a.py\x00A\x00src/new_a.py\x00M\x00src/upd_b.py\x00D\x00src/deleted.py\x00A\x00README.md\x00"
    monkeypatch.setattr(vsa, "run_silent", lambda argv, **_k: CompletedProcess(argv, 0, raw_z, ""))
    assert vsa.inspect_git_head_transition_code_files(fast_git_repo, sha1, sha2) == [(added_p.resolve(), True), (mod_p.resolve(), False)]
    monkeypatch.setattr(vsa, "run_silent", lambda argv, **_k: CompletedProcess(argv, 1, "", "err"))
    assert vsa.inspect_git_head_transition_code_files(fast_git_repo, sha1, sha2) == []
    monkeypatch.setattr(vsa, "run_silent", lambda *_a, **_k: (_ for _ in ()).throw(OSError("boom")))
    assert vsa.inspect_git_head_transition_code_files(fast_git_repo, sha1, sha2) == []


def _prepare_c1_repo(template_git_repo: Path, dst: Path) -> None:
    tag = hashlib.sha256((_MOD_A + _TEST_A).encode("utf-8")).hexdigest()[:8]
    cache = Path(tempfile.gettempdir()) / f"suite_r4_c1_premerge2_{tag}"
    if not ((cache / ".git" / "refs" / "heads" / "feat" / "spec-a").is_file() and (cache / ".agents" / "project.db").is_file()):
        stage = Path(tempfile.gettempdir()) / f"suite_r4_c1_st2_{os.getpid()}"
        shutil.rmtree(stage, ignore_errors=True); shutil.copytree(template_git_repo, stage)
        (stage / ".gitignore").write_text(".agents/project.db\n.agents/project.db-*\n", encoding="utf-8")
        project_init(str(stage), name="r4-c1", stack="python", verify_cmd="pytest")
        project_upsert_vision(str(stage), item_id="vis-a", milestone="M39", domain="spec-a", title="Visão A", status="partial")
        project_upsert_spec(str(stage), spec_id="spec-a", title="Spec A", scope_kind="user_facing", domain_scope="spec-a", vision_item_ids=["vis-a"], rejected_alternatives=["Alt rejeitada"], status="active")
        project_upsert_criterion(str(stage), criterion_id="crit-a", spec_id="spec-a", given_when_then="Given A When run Then ok", status="verified_e2e", entry_point="cli:a", e2e_evidence="pytest OK")
        _git(stage, "add", ".gitignore", ".agents/project.sql"); _git(stage, "commit", "-q", "-m", "chore: seed")
        _git(stage, "checkout", "-q", "-b", "feat/spec-a", "main")
        (stage / "src").mkdir(exist_ok=True); (stage / "tests").mkdir(exist_ok=True)
        (stage / "src" / "mod_a.py").write_text(_MOD_A, encoding="utf-8")
        (stage / "tests" / "test_mod_a.py").write_text(_TEST_A, encoding="utf-8")
        _git(stage, "add", "src/mod_a.py", "tests/test_mod_a.py"); _git(stage, "commit", "-q", "-m", "feat(spec-a): add mod_a")
        _git(stage, "checkout", "-q", "main")
        try: os.replace(stage, cache)
        except OSError: shutil.copytree(stage, dst); shutil.rmtree(stage, ignore_errors=True); return
    shutil.copytree(cache, dst)


def test_sec_c1_e2e_clean_merge_dirties_and_blocks_while_verified_commit_stays_clean(
    template_git_repo: Path, tmp_path: Path
) -> None:
    """SEC-C1 (E2E Git real): git merge --no-ff limpo suja dirty_code e bloqueia Stop; git commit verificado não re-suja."""
    repo, wt_a = tmp_path / "repo_c1", tmp_path / "r4_wt_a"
    _prepare_c1_repo(template_git_repo, repo)

    store = PresenceStoreAdapter()
    graph, binder, vstore = PresenceGraphAdapter(store), SubagentBindingAdapter(store), VerificationStoreAdapter(store)
    now, repo_str, topo_id, sub_a = time.time(), str(repo.resolve()), "r4-topo", "r4-sub-a"
    store.upsert_session(topo_id, repo_str, repo_str, "m", "Integrar spec-a", "ACTIVE", now, explicit_role="orchestrator")
    graph.record_subagent_spawn(topo_id, repo_str, now + 1.0, agent_role="orchestrator", child_conv_id=sub_a, workspace_path=str(wt_a))
    vstore.set_active_spec(sub_a, "spec-a")
    binder.bind_child_session("r4-coder-a", sub_a, "coder", now + 2.0)
    binder.bind_child_session("r4-spec-a", sub_a, "spec-reviewer", now + 2.1)
    binder.bind_child_session("r4-sec-a", sub_a, "security-reviewer", now + 2.2)

    # 1) PreToolUse -> git merge --no-ff REAL (working tree limpa) -> PostToolUse marca dirty_code=True
    merge_pl = {"conversationId": topo_id, "workspacePaths": [repo_str], "toolCall": {"name": "run_command", "args": {"CommandLine": "git merge --no-ff feat/spec-a"}}}
    assert process_pre_tool_gate(merge_pl, store=store) == {"decision": "allow"}
    assert any(k == "__head__" for k, _ in vstore.get_tree_state(topo_id)["pre_cmd_snapshot"])
    _git(repo, "merge", "--no-ff", "-q", "-m", "merge spec-a", "feat/spec-a")
    assert _git(repo, "status", "--porcelain").stdout.strip() == ""
    sig: list[bool] = []
    process_post_tool_gate(merge_pl, store=store, touched_signal=sig)
    st_merged = vstore.get_tree_state(topo_id)
    mod_a_abs, test_a_abs = str((repo / "src" / "mod_a.py").resolve()), str((repo / "tests" / "test_mod_a.py").resolve())
    assert sig == [True]; assert st_merged["dirty_code"] is True
    assert {mod_a_abs, test_a_abs}.issubset(set(st_merged["touched_files"]))
    assert mod_a_abs in st_merged["new_prod_files"] and test_a_abs not in st_merged["new_prod_files"]
    stop_pl = {"conversationId": topo_id, "workspacePaths": [repo_str], "terminationReason": "NO_TOOL_CALL"}
    stop_dirty = evaluate_stop_gate(stop_pl, store=store)
    assert stop_dirty["decision"] == "continue" and "VERIFICAÇÃO COMPLETA OBRIGATÓRIA" in stop_dirty["reason"]

    # 2) Pós mark_tree_verified no Topo: filho NÃO APPROVED bloqueia; após filho APPROVED libera allow
    assert (repo / ".agents" / "project.sql").is_file()
    project_sync_modules(repo_str)
    _, topo_dig = vstore.compute_candidate_entries_and_digest(st_merged["touched_files"], workspace=repo_str)
    vstore.mark_tree_verified(topo_id, "tools/dev.py check", topo_dig, static_passed=True, smoke_passed=True, smoke_cmd="smoke")
    stop_unapp = evaluate_stop_gate(stop_pl, store=store)
    assert stop_unapp["decision"] == "continue" and "REVISÃO INDEPENDENTE OBRIGATÓRIA" in stop_unapp["reason"]

    (wt_a / "src").mkdir(parents=True); (wt_a / "tests").mkdir(parents=True)
    wt_mod, wt_tst = wt_a / "src" / "mod_a.py", wt_a / "tests" / "test_mod_a.py"
    wt_mod.write_text(_MOD_A, encoding="utf-8"); wt_tst.write_text(_TEST_A, encoding="utf-8")
    for p in (wt_mod, wt_tst): vstore.mark_tree_dirty("r4-coder-a", str(p), is_new_file=True, repo_root=str(wt_a.resolve()))
    _, sub_dig = vstore.compute_candidate_entries_and_digest([str(wt_mod), str(wt_tst)], workspace=str(wt_a.resolve()))
    vstore.mark_tree_verified(sub_a, "pytest -q", sub_dig, static_passed=True, smoke_passed=True, smoke_cmd="smoke")
    ev = {"reachability": ["cli -> service -> mod_a"], "orphans_checked": True, "vision_alignment": "Alinhado ao marco M39 para spec-a", "e2e_evidence": "pytest real validado em disco para spec-a"}
    verifs = [
        {"kind": "criterion", "target_id": "crit-a", "writer_ref": "src/mod_a.py:2", "consumer_ref": "README.md:1", "test_ref": "tests/test_mod_a.py:2", "outcome": "fulfilled_full", "notes": "Critério verificado em disco para spec-a."},
        {"kind": "vision", "target_id": "vis-a", "writer_ref": "src/mod_a.py:2", "consumer_ref": "README.md:1", "test_ref": "tests/test_mod_a.py:2", "outcome": "fulfilled_full", "notes": "Visão vis-a coberta em disco."},
    ]
    assert submit_review_verdict(repo_str, "r4-spec-a", "spec-reviewer", "APPROVED", "ok spec", spec_id="spec-a", evidence=ev, verifications=verifs)["ok"] is True
    assert submit_review_verdict(repo_str, "r4-sec-a", "security-reviewer", "APPROVED", "ok sec", spec_id="spec-a")["ok"] is True
    shutil.rmtree(wt_a, ignore_errors=True)
    assert evaluate_stop_gate(stop_pl, store=store) == {"decision": "allow"}

    # 3) git commit REAL pós write_file + mark_tree_verified NÃO re-suja dirty_code
    commit_id, mod_c, mod_c_txt = "r4-commit-clean", repo / "src" / "mod_c.py", "# Role: value\nVAL_C = 30\n"
    store.upsert_session(commit_id, repo_str, repo_str, "m", "Commit limpo", "ACTIVE", now + 5.0, explicit_role="orchestrator")
    write_pl = {"conversationId": commit_id, "workspacePaths": [repo_str], "toolCall": {"name": "write_file", "args": {"Path": str(mod_c), "Content": mod_c_txt}}}
    assert process_pre_tool_gate(write_pl, store=store) == {"decision": "allow"}
    mod_c.write_text(mod_c_txt, encoding="utf-8")
    _, dig_c = vstore.compute_candidate_entries_and_digest([str(mod_c)], workspace=repo_str)
    vstore.mark_tree_verified(commit_id, "tools/dev.py check", dig_c, static_passed=True, smoke_passed=True, smoke_cmd="smoke")
    assert vstore.get_tree_state(commit_id)["dirty_code"] is False
    commit_pl = {"conversationId": commit_id, "workspacePaths": [repo_str], "toolCall": {"name": "run_command", "args": {"CommandLine": "git add src/mod_c.py && git commit -m feat"}}}
    assert process_pre_tool_gate(commit_pl, store=store) == {"decision": "allow"}
    _git(repo, "add", "src/mod_c.py"); _git(repo, "commit", "-q", "-m", "feat: add mod_c")
    sig_commit: list[bool] = []
    process_post_tool_gate(commit_pl, store=store, touched_signal=sig_commit)
    assert sig_commit == [False]; assert vstore.get_tree_state(commit_id)["dirty_code"] is False


def test_sec_c2_is_recent_peer_write_respects_workspace_path_and_post_tool_dirty(tmp_path: Path) -> None:
    """SEC-C2: Sub-Orchestrator em wt_a não suprime dirty_code em main; peer no mesmo main e fallback repo_root mantidos."""
    main, wt_a = tmp_path / "main_repo", tmp_path / "wt_a"
    (main / "src").mkdir(parents=True); (wt_a / "src").mkdir(parents=True)
    main_mod, wt_mod = main / "src" / "mod_a.py", wt_a / "src" / "mod_a.py"
    main_mod.write_text(_MOD_A, encoding="utf-8"); wt_mod.write_text(_MOD_A, encoding="utf-8")

    store = PresenceStoreAdapter()
    graph, vstore = PresenceGraphAdapter(store), VerificationStoreAdapter(store)
    now, main_str, wt_str = time.time(), str(main.resolve()), str(wt_a.resolve())
    store.upsert_session("topo-c2", main_str, main_str, "m", "Topo", "ACTIVE", now, explicit_role="orchestrator")
    graph.record_subagent_spawn("topo-c2", main_str, now, agent_role="orchestrator", child_conv_id="sub-c2", workspace_path=wt_str)
    graph.record_touched_file("sub-c2", main_str, "src/mod_a.py", now)

    assert vstore.is_recent_peer_write("topo-c2", main_str, str(main_mod)) is False
    assert vstore.is_recent_peer_write("topo-c2", main_str, str(wt_mod)) is True
    assert vstore.is_recent_peer_write("topo-c2", main_str, "") is False

    sh_pl = {"conversationId": "topo-c2", "workspacePaths": [main_str], "toolCall": {"name": "run_command", "args": {"CommandLine": "echo update"}}}
    assert process_pre_tool_gate(sh_pl, store=store) == {"decision": "allow"}
    main_mod.write_text(_MOD_A + "VAL_B = 2\n", encoding="utf-8")
    sig: list[bool] = []
    process_post_tool_gate(sh_pl, store=store, touched_signal=sig)
    assert sig == [True] and vstore.get_tree_state("topo-c2")["dirty_code"] is True

    store.upsert_session("peer-main", main_str, main_str, "m", "Peer", "ACTIVE", now)
    graph.record_touched_file("peer-main", main_str, "src/shared.py", now)
    assert vstore.is_recent_peer_write("topo-c2", main_str, str(main / "src" / "shared.py")) is True
    store.upsert_session("peer-legacy", main_str, "", "m", "Legacy", "ACTIVE", now)
    graph.record_touched_file("peer-legacy", main_str, "src/legacy.py", now)
    assert vstore.is_recent_peer_write("topo-c2", main_str, str(main / "src" / "legacy.py")) is True
    assert vstore.is_recent_peer_write("topo-c2", "", str(main / "src" / "legacy.py")) is True
    assert vstore.is_recent_peer_write("topo-c2", wt_str, str(main / "src" / "legacy.py")) is True
    assert vstore.is_recent_peer_write("topo-c2", wt_str, str(wt_a / "src" / "legacy.py")) is False


def test_spec1_scale_config_centralized_in_secondary_worktree_and_cache_invalidation(
    tmp_path: Path, isolated_plugin_data: Path
) -> None:
    """SPEC-1: worktree sem project.sql lê project_meta central; project.sql congelado não envenena cache."""
    assert isolated_plugin_data.is_dir()
    main, wt_nosql, wt_frozen = tmp_path / "main_s1", tmp_path / "wt_nosql", tmp_path / "wt_frozen"
    for nm, wt in (("wt_nosql", wt_nosql), ("wt_frozen", wt_frozen)):
        (main / ".git" / "worktrees" / nm).mkdir(parents=True); wt.mkdir()
        (wt / ".git").write_text(f"gitdir: {(main / '.git' / 'worktrees' / nm).as_posix()}\n", encoding="utf-8")

    _seed_meta(main, {"verify_timeout_sec": "333", "hygiene_exempt_globs": '["generated/**/*.py"]'})
    assert not (wt_nosql / ".agents").exists()
    psca._SCALE_CONFIG_CACHE.clear()
    cfg_wt = psca.load_project_scale_config(wt_nosql)
    assert cfg_wt.verify_timeout_sec == 333.0; assert cfg_wt.hygiene_exempt_globs == ("generated/**/*.py",)
    assert not (wt_nosql / ".agents").exists()
    assert str(main.resolve()) in psca._SCALE_CONFIG_CACHE and str(wt_nosql.resolve()) not in psca._SCALE_CONFIG_CACHE
    assert psca._store_stat_fingerprint(wt_nosql) == psca._store_stat_fingerprint(main)

    (wt_frozen / ".agents").mkdir()
    frozen_sql = wt_frozen / ".agents" / "project.sql"
    frozen_sql.write_text("-- frozen snapshot\nCOMMIT;\n", encoding="utf-8")
    orig_frozen = frozen_sql.read_bytes()
    assert psca.load_project_scale_config(wt_frozen).verify_timeout_sec == 333.0
    _seed_meta(main, {"verify_timeout_sec": "444", "hygiene_exempt_globs": '["generated/**/*.py", "vendor/gen/*.py"]'})
    cfg_upd = psca.load_project_scale_config(wt_frozen)
    assert cfg_upd.verify_timeout_sec == 444.0; assert cfg_upd.hygiene_exempt_globs == ("generated/**/*.py", "vendor/gen/*.py")
    assert frozen_sql.read_bytes() == orig_frozen


def test_spec2_has_project_db_store_centralized_mvi_guard_and_session_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SPEC-2: worktree secundário reconhece main/.agents/project.db em has_project_db_store, MVI guard e hint."""
    main, wt = tmp_path / "main_s2", tmp_path / "wt_s2"
    (main / ".git" / "worktrees" / "wt_s2").mkdir(parents=True); (main / ".agents").mkdir(parents=True); wt.mkdir()
    db_file = main / ".agents" / "project.db"
    db_file.write_bytes(b"sqlite-placeholder")
    (wt / ".git").write_text(f"gitdir: {(main / '.git' / 'worktrees' / 'wt_s2').as_posix()}\n", encoding="utf-8")
    assert not (wt / ".agents").exists()

    assert has_project_db_store(str(tmp_path / "nonexistent_dir")) is False
    assert has_project_db_store(str(wt)) is True; assert has_mvi_context_dir(str(wt)) is True

    store = PresenceStoreAdapter()
    vstore, wt_file = VerificationStoreAdapter(store), wt / "src" / "x.py"
    wt_file.parent.mkdir(parents=True); wt_file.write_text(_MOD_A, encoding="utf-8")
    vstore.mark_tree_dirty("s2-root", str(wt_file), is_new_file=True, repo_root=str(wt.resolve()))
    _, dig = vstore.compute_candidate_entries_and_digest([str(wt_file)], workspace=str(wt.resolve()))
    vstore.mark_tree_verified("s2-root", "pytest", dig, static_passed=True, smoke_passed=True, smoke_cmd="smoke")

    stop_pl = {"conversationId": "s2-root", "workspacePaths": [str(wt)], "terminationReason": "NO_TOOL_CALL"}
    assert evaluate_mvi_stop_guard(stop_pl, store=store) == {"decision": "allow"}
    assert build_session_start_workspace_hint([str(wt)]) == ""

    orig_is_symlink = Path.is_symlink
    monkeypatch.setattr(Path, "is_symlink", lambda self: True if self == db_file else orig_is_symlink(self))
    assert has_project_db_store(str(wt)) is False
    monkeypatch.undo()

    db_file.unlink()
    assert has_project_db_store(str(wt)) is False
    assert evaluate_mvi_stop_guard(stop_pl, store=store) == {"decision": "continue", "reason": MVI_STOP_GUARD_REASON}
    assert "project.db" in build_session_start_workspace_hint([str(wt)])
