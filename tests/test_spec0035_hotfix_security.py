# Role: adapter
"""Testes determinísticos do hotfix de segurança da Spec 0035 (COVERAGE_FILE, NaN/Inf e case POSIX)."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from suite.adapters.diff_coverage_adapter import _try_read_dot_coverage_lines, measure_python_diff_coverage
from suite.adapters.mutation_runner_adapter import run_isolated_mutation_trial
from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.repo_root_adapter import canonicalize_fs_path, resolve_touched_repo_root
from suite.adapters.verification_store_adapter import VerificationStoreAdapter
from suite.policies.readonly_command_policy import _norm_abs_workspace, is_safe_readonly_command
from suite.services.project_db_service import (
    project_init,
    project_sync_modules,
    project_upsert_criterion,
    project_upsert_gap,
    project_upsert_spec,
    project_upsert_vision,
)
from suite.services.review_certification_service import submit_review_verdict
from suite.services.verification_service import evaluate_stop_gate


def _seed_ws(base: Path, name: str) -> tuple[Path, Path, Path]:
    ws = base / name
    pkg, tdir = ws / "src" / "pkg", ws / "tests"
    pkg.mkdir(parents=True, exist_ok=True)
    tdir.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    mod = pkg / "calc_policy.py"
    test_f = tdir / "test_calc.py"
    mod.write_text(
        "# Role: policy\ndef calc(x: int) -> int:\n    if x > 0:\n        return x + 1\n    return x - 1\n",
        encoding="utf-8",
    )
    test_f.write_text(
        "# Role: adapter\nfrom pkg.calc_policy import calc\ndef test_calc():\n    assert calc(2) == 3\n",
        encoding="utf-8",
    )
    return ws, mod, test_f


def _nums_to_numbits(nums: list[int]) -> bytes:
    buf = bytearray((max(nums) // 8) + 1)
    for ln in nums:
        if ln >= 0:
            buf[ln // 8] |= 1 << (ln % 8)
    return bytes(buf)


def _write_dot_coverage(cov_path: Path, lines_by_file: dict[str, list[int]], *, mtime: float) -> None:
    if cov_path.exists():
        cov_path.unlink()
    with closing(sqlite3.connect(str(cov_path))) as conn:
        conn.executescript(
            "CREATE TABLE coverage_schema (version integer);"
            "CREATE TABLE meta (key text, value text, unique (key));"
            "CREATE TABLE file (id integer primary key, path text, unique (path));"
            "CREATE TABLE context (id integer primary key, context text, unique (context));"
            "CREATE TABLE line_bits (file_id integer, context_id integer, numbits blob, unique (file_id, context_id));"
        )
        conn.execute("INSERT INTO coverage_schema (version) VALUES (7)")
        conn.execute("INSERT INTO meta (key, value) VALUES ('has_arcs', '0')")
        conn.execute("INSERT INTO context (id, context) VALUES (1, '')")
        for fid, (fpath, lines) in enumerate(lines_by_file.items(), start=1):
            conn.execute("INSERT INTO file (id, path) VALUES (?, ?)", (fid, fpath))
            conn.execute(
                "INSERT INTO line_bits (file_id, context_id, numbits) VALUES (?, 1, ?)",
                (fid, _nums_to_numbits(lines)),
            )
        conn.commit()
    os.utime(cov_path, (mtime, mtime))


def test_mutation_runner_isolates_coverage_file_in_trial_tmp_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws, mod, _test_f = _seed_ws(tmp_path, "mut_cov_iso")
    ws_cov = (ws / ".coverage").resolve()
    monkeypatch.setenv("COVERAGE_FILE", str(ws_cov))
    captured: list[dict[str, Any]] = []

    def _rec_runner(argv: list[str], cwd: Any = None, env: dict[str, str] | None = None, **_kw: Any) -> subprocess.CompletedProcess[str]:
        env_map = dict(env or {})
        cov_val = env_map.get("COVERAGE_FILE", "")
        cov_p = Path(cov_val) if cov_val else Path()
        captured.append(
            {
                "cov_file": cov_val,
                "hyp_dir": env_map.get("HYPOTHESIS_STORAGE_DIRECTORY", ""),
                "has_sitecustomize": (cov_p.parent / "sitecustomize.py").is_file() if cov_val else False,
            }
        )
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="1 failed")

    res = run_isolated_mutation_trial(
        str(mod),
        f'"{sys.executable}" -m pytest',
        max_mutants=2,
        cwd_override=ws,
        use_cache=False,
        runner=_rec_runner,
        max_workers=1,
    )
    assert res["success"] is True and res["killed"] >= 2 and len(captured) >= 2
    seen_cov_files: set[str] = set()
    for rec in captured:
        assert rec["cov_file"], rec
        cov_p = Path(rec["cov_file"])
        hyp_p = Path(rec["hyp_dir"])
        assert cov_p.name == ".coverage"
        assert cov_p.parent.name.startswith("suite_mut_")
        assert cov_p.parent == hyp_p.parent
        assert rec["has_sitecustomize"] is True
        assert cov_p.resolve(strict=False) != ws_cov
        assert not cov_p.resolve(strict=False).is_relative_to(ws.resolve())
        seen_cov_files.add(rec["cov_file"])
    assert len(seen_cov_files) == len(captured)


def test_diff_coverage_fallback_isolates_coverage_file_in_tmp_root(tmp_path: Path) -> None:
    ws, _mod, test_f = _seed_ws(tmp_path, "diff_cov_iso")
    ws_cov = (ws / ".coverage").resolve()
    rel_sources = {"tests/test_calc.py": test_f.read_text(encoding="utf-8")}
    rel_map = {"tests/test_calc.py": test_f}
    diff_map = {"src/pkg/calc_policy.py": {3, 4}}
    observed: list[dict[str, Any]] = []

    def _rec_runner(argv: list[str], cwd: Any = None, env: dict[str, str] | None = None, **_kw: Any) -> subprocess.CompletedProcess[str]:
        env_map = dict(env or {})
        cov_val = env_map.get("COVERAGE_FILE", "")
        cov_p = Path(cov_val) if cov_val else Path()
        tmp_root = cov_p.parent
        observed.append(
            {
                "cov_file": cov_val,
                "hyp_dir": env_map.get("HYPOTHESIS_STORAGE_DIRECTORY", ""),
                "has_sitecustomize": (tmp_root / "sitecustomize.py").is_file() if cov_val else False,
            }
        )
        out_dir = tmp_root / "cov_out"
        if out_dir.is_dir():
            (out_dir / "diff_cov_1.json").write_text(json.dumps({"src/pkg/calc_policy.py": [3, 4]}), encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0, stdout="1 passed\n", stderr="")

    res = measure_python_diff_coverage(
        ws,
        diff_map,
        rel_sources,
        rel_map,
        py_exe=sys.executable,
        runner=_rec_runner,
        env_base={**os.environ, "COVERAGE_FILE": str(ws_cov)},
    )
    assert res["ok"] is True and res["covered_lines"] == 2 and len(observed) == 1
    rec = observed[0]
    assert rec["cov_file"], rec
    cov_p = Path(rec["cov_file"])
    hyp_p = Path(rec["hyp_dir"])
    assert cov_p.name == ".coverage"
    assert cov_p.parent.name.startswith("suite_cov_")
    assert cov_p.parent == hyp_p.parent
    assert rec["has_sitecustomize"] is True
    assert cov_p.resolve(strict=False) != ws_cov
    assert not cov_p.resolve(strict=False).is_relative_to(ws.resolve())


def test_try_read_dot_coverage_lines_fail_closed_for_nan_and_inf(tmp_path: Path) -> None:
    ws, _mod, _test_f = _seed_ws(tmp_path, "dot_cov_nan_inf")
    t0 = 1_700_000_500.0
    _write_dot_coverage(ws / ".coverage", {"src/pkg/calc_policy.py": [2, 3, 4]}, mtime=t0)
    diff_map = {"src/pkg/calc_policy.py": {3, 4}}

    assert _try_read_dot_coverage_lines(ws, diff_map, suite_start_ts=t0 - 1.0) == {"src/pkg/calc_policy.py": {2, 3, 4}}
    assert _try_read_dot_coverage_lines(ws, diff_map, suite_start_ts=t0) == {"src/pkg/calc_policy.py": {2, 3, 4}}
    assert _try_read_dot_coverage_lines(ws, diff_map, suite_start_ts=t0 + 0.5) is None
    assert _try_read_dot_coverage_lines(ws, diff_map, suite_start_ts=float("nan")) is None
    assert _try_read_dot_coverage_lines(ws, diff_map, suite_start_ts=float("inf")) is None


def test_readonly_posix_case_sensitive_windows_insensitive_and_spaced_dot_segments() -> None:
    # POSIX preserva case: /tmp/repo != /tmp/Repo.
    assert is_safe_readonly_command(
        'bin/suite-cli smoke-probe --workspace /tmp/repo --cmd "python -m app.cli --help" --json',
        allowed_workspaces=("/tmp/Repo",),
    ) is False
    assert is_safe_readonly_command(
        'bin/suite-cli smoke-probe --workspace /tmp/Repo --cmd "python -m app.cli --help" --json',
        allowed_workspaces=("/tmp/repo",),
    ) is False
    assert is_safe_readonly_command(
        'bin/suite-cli smoke-probe --workspace /tmp/repo --cmd "python -m app.cli --help" --json',
        allowed_workspaces=("/tmp/repo",),
    ) is True
    assert is_safe_readonly_command(
        'bin/suite-cli smoke-probe --workspace /tmp/Repo/Sub --cmd "python -m app.cli --help" --json',
        allowed_workspaces=("/tmp/Repo",),
    ) is True

    # Windows permanece case-insensitive.
    assert is_safe_readonly_command(
        r'suite-cli.cmd smoke-probe --workspace "T:\Codigos\App" --cmd "python -m app.cli --help" --json',
        allowed_workspaces=(r"t:\codigos\app",),
    ) is True
    assert is_safe_readonly_command(
        r'suite-cli.cmd smoke-probe --workspace "t:\codigos\app\Sub" --cmd "python -m app.cli --help" --json',
        allowed_workspaces=(r"T:\Codigos\App",),
    ) is True
    assert is_safe_readonly_command(
        r'suite-cli.cmd smoke-probe --workspace "D:\Codigos\App" --cmd "python -m app.cli --help" --json',
        allowed_workspaces=(r"t:\codigos\app",),
    ) is False

    # Segmentos com espaço ao redor de "." ou ".." são bloqueados.
    for spaced_ws, allow in (
        ("/tmp/ .. /repo", ("/tmp",)),
        ("/tmp/ . /repo", ("/tmp",)),
        (r"T:\Codigos\App\ . \sub", (r"t:\codigos\app",)),
        (r"T:\Codigos\App\ .. \sub", (r"t:\codigos\app",)),
    ):
        assert is_safe_readonly_command(
            f'bin/suite-cli smoke-probe --workspace "{spaced_ws}" --cmd "python -m app.cli --help" --json',
            allowed_workspaces=allow,
        ) is False, spaced_ws
        assert _norm_abs_workspace(spaced_ws) == "", spaced_ws

    assert _norm_abs_workspace("/tmp/Repo/") == "/tmp/Repo"
    assert _norm_abs_workspace("/tmp/repo/") == "/tmp/repo"
    assert _norm_abs_workspace(r"T:\Codigos\App\\") == "t:/codigos/app"
    assert _norm_abs_workspace("//server/share") == ""
    assert _norm_abs_workspace("rel/path") == ""
    assert _norm_abs_workspace("C:/") == ""
    assert _norm_abs_workspace("/") == ""


def _seed_project_repo(base: Path, name: str, *, with_git: bool = True) -> tuple[Path, Path]:
    repo = base / name
    if with_git:
        (repo / ".git").mkdir(parents=True, exist_ok=True)
    (repo / "src").mkdir(parents=True, exist_ok=True)
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    mod = repo / "src" / "mod.py"
    cons = repo / "src" / "consumer_service.py"
    tfile = repo / "tests" / "test_mod.py"
    mod.write_text("# Role: policy\ndef calc(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
    cons.write_text("# Role: service\ndef run_calc(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
    tfile.write_text("# Role: adapter\ndef test_mod() -> None:\n    assert 1 + 1 == 2\n", encoding="utf-8")
    assert project_init(str(repo), name=name, stack="python", verify_cmd="pytest")["ok"] is True
    assert project_sync_modules(str(repo))["ok"] is True
    return repo, mod


def _seed_approved_spec(repo: Path, spec_id: str) -> tuple[dict[str, object], list[dict[str, str]]]:
    assert project_upsert_vision(str(repo), item_id="vis-b", milestone="M1", domain="core-b", title="Fluxo B", status="partial")["ok"]
    assert project_upsert_spec(
        str(repo),
        spec_id=spec_id,
        title="Spec Repo B",
        scope_kind="user_facing",
        domain_scope="core-b",
        vision_item_ids=["vis-b"],
        rejected_alternatives=["Resolver via workspace IDE (Rejeitada: cruza project.db errado)"],
        status="active",
    )["ok"]
    assert project_upsert_criterion(
        str(repo),
        criterion_id="ac-b1",
        spec_id=spec_id,
        given_when_then="Given cross-repo edit When stop gate runs Then uses target repo",
        status="verified_e2e",
        entry_point="cli:stop-gate",
        e2e_evidence="pytest tests/test_mod.py verde",
    )["ok"]
    evidence: dict[str, object] = {
        "reachability": ["hook -> verification_service -> src/mod.py::calc"],
        "orphans_checked": True,
        "vision_alignment": "Alinhado ao marco M1 do repositorio alvo",
        "e2e_evidence": "pytest tests/test_mod.py executou e validou fluxo real",
    }
    verifs = [
        {
            "kind": "criterion",
            "target_id": "ac-b1",
            "writer_ref": "src/mod.py:2",
            "consumer_ref": "src/consumer_service.py:2",
            "test_ref": "tests/test_mod.py:2",
            "outcome": "fulfilled_full",
            "notes": "Cadeia escritor->consumidor->teste validada em disco.",
        },
        {
            "kind": "vision",
            "target_id": "vis-b",
            "writer_ref": "src/mod.py:2-3",
            "consumer_ref": "src/consumer_service.py:2-3",
            "test_ref": "tests/test_mod.py:2-3",
            "outcome": "fulfilled_full",
            "notes": "Item de visao coberto de ponta a ponta em disco.",
        },
    ]
    return evidence, verifs


def _bind_cross_ws_session(
    ws_ide: Path, ws_target: Path, mod_target: Path, prefix: str, *, is_new_file: bool, spec_id: str
) -> tuple[str, VerificationStoreAdapter]:
    store = PresenceStoreAdapter()
    root_id = f"{prefix}-root"
    store.upsert_session(root_id, str(ws_ide), str(ws_ide), "m", "cross-ws", "ACTIVE", 100.0)
    for role in ("spec-reviewer", "security-reviewer", "coder"):
        store.upsert_session(f"{prefix}-{role}", str(ws_ide), str(ws_ide), "m", "", "ACTIVE", 101.0, explicit_role=role)
    vstore = VerificationStoreAdapter(store)
    vstore.mark_tree_dirty(f"{prefix}-coder", str(mod_target), is_new_file=is_new_file, repo_root=str(ws_ide))
    vstore.set_active_spec(root_id, spec_id)
    _, digest = vstore.compute_candidate_entries_and_digest([str(mod_target)], workspace=str(ws_target))
    vstore.mark_tree_verified(f"{prefix}-coder", "pytest", digest)
    return root_id, vstore


def test_stop_gate_cross_workspace_uses_touched_repo_project_db_and_allows_clean_target(tmp_path: Path) -> None:
    ws_ide, _ = _seed_project_repo(tmp_path, "repo_a_ide", with_git=True)
    assert project_upsert_spec(str(ws_ide), spec_id="spec-repo-a", title="Spec A", scope_kind="user_facing", status="active")["ok"]
    assert project_upsert_gap(
        str(ws_ide), gap_id="gap-repo-a-blocker", title="Bloqueio aberto em repo A", spec_id="spec-repo-a", blocking=True, status="open"
    )["ok"]

    ws_target, mod_target = _seed_project_repo(tmp_path, "repo_b_target", with_git=True)
    evidence, verifs = _seed_approved_spec(ws_target, "spec-repo-b")
    root_id, _ = _bind_cross_ws_session(ws_ide, ws_target, mod_target, "cw-allow", is_new_file=True, spec_id="spec-repo-b")
    assert submit_review_verdict(
        str(ws_target), "cw-allow-spec-reviewer", "spec-reviewer", "APPROVED", "ok", spec_id="spec-repo-b", evidence=evidence, verifications=verifs
    )["ok"]
    assert submit_review_verdict(str(ws_target), "cw-allow-security-reviewer", "security-reviewer", "APPROVED", "ok")["ok"]

    res = evaluate_stop_gate({"conversationId": root_id, "workspacePaths": [str(ws_ide)], "terminationReason": "NO_TOOL_CALL"})
    assert res == {"decision": "allow"}


def test_stop_gate_cross_workspace_fail_closed_blocks_target_gap_and_measures_target_diff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import suite.services.verification_service as vs

    ws_ide, mod_ide = _seed_project_repo(tmp_path, "repo_a_clean", with_git=True)
    ws_target, mod_target = _seed_project_repo(tmp_path, "repo_b_dirty_gap", with_git=True)
    evidence, verifs = _seed_approved_spec(ws_target, "spec-repo-b")
    root_id, _ = _bind_cross_ws_session(ws_ide, ws_target, mod_target, "cw-blk", is_new_file=True, spec_id="spec-repo-b")
    assert submit_review_verdict(
        str(ws_target), "cw-blk-spec-reviewer", "spec-reviewer", "APPROVED", "ok", spec_id="spec-repo-b", evidence=evidence, verifications=verifs
    )["ok"]
    assert submit_review_verdict(str(ws_target), "cw-blk-security-reviewer", "security-reviewer", "APPROVED", "ok")["ok"]

    assert project_upsert_gap(
        str(ws_target), gap_id="gap-repo-b-blocker", title="Lacuna critica no repo B", spec_id="spec-repo-b", blocking=True, status="open"
    )["ok"]
    blocked = evaluate_stop_gate({"conversationId": root_id, "workspacePaths": [str(ws_ide)], "terminationReason": "NO_TOOL_CALL"})
    assert blocked["decision"] == "continue"
    assert "gap-repo-b-blocker" in blocked["reason"] or "bloqueantes" in blocked["reason"]

    # Medição de diff e relativização devem usar ws_target (não ws_ide) em edição substancial de arquivo existente.
    ws_ide_diff = tmp_path / "repo_a_diff"
    (ws_ide_diff / ".git").mkdir(parents=True, exist_ok=True)
    root_diff, _ = _bind_cross_ws_session(ws_ide_diff, ws_target, mod_target, "cw-diff", is_new_file=False, spec_id="spec-repo-b")
    diff_workspaces: list[str] = []

    def _fake_diff(workspace: Any, candidate_files: Any = None, **_kw: Any) -> dict[str, int]:
        diff_workspaces.append(canonicalize_fs_path(str(workspace)))
        return {"src/mod.py": 45}

    monkeypatch.setattr(vs, "measure_changed_lines_by_file", _fake_diff)
    rev_blocked = evaluate_stop_gate({"conversationId": root_diff, "workspacePaths": [str(ws_ide_diff)], "terminationReason": "NO_TOOL_CALL"})
    assert rev_blocked["decision"] == "continue" and "REVISÃO INDEPENDENTE OBRIGATÓRIA" in rev_blocked["reason"]
    assert diff_workspaces == [canonicalize_fs_path(ws_target)]

    # Bordas fail-closed do resolvedor de raiz por arquivos tocados (sem .git, mesmo ws, ancestral, relativos, vazios e multi-repo).
    nongit_ws, nongit_mod = _seed_project_repo(tmp_path, "repo_c_nongit", with_git=False)
    ws_ide_canon = canonicalize_fs_path(ws_ide)
    ws_target_canon = canonicalize_fs_path(ws_target)
    assert resolve_touched_repo_root([str(nongit_mod)], ws_ide_canon, ws_ide_canon) == canonicalize_fs_path(nongit_ws)
    assert resolve_touched_repo_root([str(mod_target)], ws_ide_canon, ws_ide_canon) == ws_target_canon
    assert resolve_touched_repo_root(["", "  ", str(mod_target)], ws_ide_canon, ws_ide_canon) == ws_target_canon
    assert resolve_touched_repo_root(["", "  "], ws_ide_canon, ws_ide_canon) is None
    assert resolve_touched_repo_root([str(mod_target)], ws_target_canon, ws_target_canon) is None
    assert resolve_touched_repo_root(["src/mod.py"], ws_ide_canon, ws_ide_canon) is None
    assert resolve_touched_repo_root([str(mod_ide), str(mod_target)], ws_ide_canon, ws_ide_canon) is None
    assert resolve_touched_repo_root([str(mod_target), str(nongit_mod)], ws_ide_canon, ws_ide_canon) is None
    assert resolve_touched_repo_root([], ws_ide_canon, ws_ide_canon) is None

    # Caminho externo sem .git, .worktree_root nem .agents/project.{db,sql} -> None.
    orphan_path = str(Path(tmp_path.anchor) / "__suite_orphan_no_markers__" / "src" / "a.py")
    assert resolve_touched_repo_root([orphan_path], ws_ide_canon, ws_ide_canon) is None

    # Raiz via .worktree_root e via .agents/project.sql sem project.db.
    wt_main, wt_child = tmp_path / "wt_main_repo", tmp_path / "wt_child_repo"
    wt_main.mkdir(parents=True, exist_ok=True)
    (wt_child / "src").mkdir(parents=True, exist_ok=True)
    (wt_child / ".worktree_root").write_text(str(wt_main), encoding="utf-8")
    wt_mod = wt_child / "src" / "wt_mod.py"
    wt_mod.write_text("# Role: policy\nX = 1\n", encoding="utf-8")
    assert resolve_touched_repo_root([str(wt_mod)], ws_ide_canon, ws_ide_canon) == canonicalize_fs_path(wt_main)

    sql_only_ws = tmp_path / "repo_sql_only"
    (sql_only_ws / ".agents").mkdir(parents=True, exist_ok=True)
    (sql_only_ws / ".agents" / "project.sql").write_text("-- sql\n", encoding="utf-8")
    (sql_only_ws / "src").mkdir(parents=True, exist_ok=True)
    sql_mod = sql_only_ws / "src" / "s.py"
    sql_mod.write_text("# Role: policy\nY = 1\n", encoding="utf-8")
    assert resolve_touched_repo_root([str(sql_mod)], ws_ide_canon, ws_ide_canon) == canonicalize_fs_path(sql_only_ws)

    # Ancestral externo com .agents/project.db não deve sequestrar subdiretórios irmãos.
    outer = tmp_path / "outer_with_db"
    (outer / ".agents").mkdir(parents=True, exist_ok=True)
    (outer / ".agents" / "project.db").write_bytes(b"")
    inner_ide, inner_other = outer / "sub_a", outer / "sub_b" / "src" / "x.py"
    inner_ide.mkdir(parents=True, exist_ok=True)
    inner_other.parent.mkdir(parents=True, exist_ok=True)
    inner_other.write_text("# Role: policy\nX = 1\n", encoding="utf-8")
    assert resolve_touched_repo_root([str(inner_other)], canonicalize_fs_path(inner_ide), canonicalize_fs_path(inner_ide)) is None

    # dirty_code=True em cross-repo deve passar [eff_repo_root] para detect_workspace_stack.
    ws_ide_py, ws_target_rs = tmp_path / "ide_py_dirty", tmp_path / "target_rs_dirty"
    (ws_ide_py / ".git").mkdir(parents=True, exist_ok=True)
    (ws_ide_py / "pyproject.toml").write_text("[project]\nname='ide'\n", encoding="utf-8")
    (ws_target_rs / ".git").mkdir(parents=True, exist_ok=True)
    (ws_target_rs / "Cargo.toml").write_text("[package]\nname='rs'\nversion='0.1.0'\n", encoding="utf-8")
    (ws_target_rs / "src").mkdir(parents=True, exist_ok=True)
    rs_mod = ws_target_rs / "src" / "lib.rs"
    rs_mod.write_text("// Role: policy\npub fn ok() -> i32 { 1 }\n", encoding="utf-8")
    pstore = PresenceStoreAdapter()
    pstore.upsert_session("cw-dirty-root", str(ws_ide_py), str(ws_ide_py), "m", "dirty-rs", "ACTIVE", 150.0)
    VerificationStoreAdapter(pstore).mark_tree_dirty("cw-dirty-root", str(rs_mod), is_new_file=True, repo_root=str(ws_ide_py))
    seen_stack_ws: list[list[str]] = []
    orig_detect = vs.detect_workspace_stack

    def _spy_detect(ws_paths: list[str], tfiles: list[str]) -> tuple[str, Path | None]:
        seen_stack_ws.append(list(ws_paths))
        return orig_detect(ws_paths, tfiles)

    monkeypatch.setattr(vs, "detect_workspace_stack", _spy_detect)
    dirty_res = evaluate_stop_gate({"conversationId": "cw-dirty-root", "workspacePaths": [str(ws_ide_py)], "terminationReason": "NO_TOOL_CALL"})
    assert dirty_res["decision"] == "continue" and "(rust)" in dirty_res["reason"] and "cargo test" in dirty_res["reason"]
    assert seen_stack_ws == [[canonicalize_fs_path(ws_target_rs)]]
