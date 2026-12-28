# Role: adapter
"""Testes TDD (Fase Red) para fallback de .venv em worktrees, exit code 2 na mutação AST e check_file_gates."""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from suite.adapters import mutation_runner_adapter as mra
from suite.adapters import verification_state_adapter as vsa
from suite.adapters import verify_command_adapter as vca
from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter
from suite.adapters.silent_subprocess_adapter import resolve_real_python_executable
from suite.services import verification_service as vs

_GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_DATE": "2020-01-01T00:00:00Z",
    "GIT_COMMITTER_DATE": "2020-01-01T00:00:00Z",
}


def _create_secondary_worktree(main_repo: Path, wt_path: Path, branch: str) -> Path:
    subprocess.run(
        ["git", "worktree", "add", "-q", "-b", branch, str(wt_path)],
        cwd=str(main_repo),
        env=_GIT_ENV,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return wt_path


def _make_trusted_pep405_venv(root: Path, venv_name: str = ".venv") -> Path:
    real_py = Path(resolve_real_python_executable()).resolve()
    venv_dir = root / venv_name
    is_nt = os.name == "nt"
    bin_dir = venv_dir / ("Scripts" if is_nt else "bin")
    bin_dir.mkdir(parents=True, exist_ok=True)
    (venv_dir / "pyvenv.cfg").write_text(
        f"home = {real_py.parent}\nversion = 3.14.0\n",
        encoding="utf-8",
    )
    exe = bin_dir / ("python.exe" if is_nt else "python")
    exe.write_bytes(b"stub-python")
    return exe


def _create_dir_link(link_path: Path, target_dir: Path) -> bool:
    if os.name == "nt":
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link_path), str(target_dir)],
            capture_output=True,
            check=False,
        )
        return proc.returncode == 0 and link_path.exists()
    try:
        os.symlink(str(target_dir), str(link_path), target_is_directory=True)
        return True
    except OSError:
        return False


def _remove_dir_link(link_path: Path) -> None:
    if not link_path.exists() and not link_path.is_symlink():
        return
    if os.name == "nt":
        os.rmdir(link_path)
    else:
        link_path.unlink()


def test_resolve_project_venv_python_falls_back_to_main_repo_in_secondary_worktree(
    fast_git_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Arrange: repo principal com .venv PEP-405 confiável e worktree secundário real sem .venv
    main_repo = fast_git_repo
    wt = _create_secondary_worktree(main_repo, tmp_path / "wt_venv", "feat/wt-venv")
    main_py = _make_trusted_pep405_venv(main_repo, ".venv")
    assert vca.is_trusted_project_venv_python(main_py, main_repo) is True

    # Act & Assert 1: fallback seguro do worktree secundário para o .venv real do repo principal
    resolved = vca.resolve_project_venv_python(wt)
    assert resolved is not None
    assert Path(resolved).resolve() == main_py.resolve()

    # Act & Assert 2: guard libera o .venv do repo principal quando allow_project_venv=True (mesmo com extra_dirs)
    assert vca.guard_executable_not_in_workspace(str(main_py), wt, allow_project_venv=True) is None
    assert vca.guard_executable_not_in_workspace(str(main_py), wt, extra_dirs=(main_repo,), allow_project_venv=True) is None
    blocked = vca.guard_executable_not_in_workspace(str(main_py), wt, extra_dirs=(main_repo,), allow_project_venv=False)
    assert blocked is not None and "bloqueado" in blocked.lower()

    # Act & Assert 3: junction/symlink .venv dentro do worktree continua rejeitada por is_trusted_project_venv_python
    wt_venv_link = wt / ".venv"
    created_link = _create_dir_link(wt_venv_link, main_repo / ".venv")
    wt_link_py = wt_venv_link / ("Scripts" if os.name == "nt" else "bin") / main_py.name
    try:
        if not created_link:
            wt_link_py = _make_trusted_pep405_venv(wt, ".venv")
            orig_is_reparse = vca._is_symlink_or_reparse
            monkeypatch.setattr(
                vca,
                "_is_symlink_or_reparse",
                lambda p: True if Path(p).resolve(strict=False) == wt_venv_link.resolve(strict=False) else orig_is_reparse(p),
            )
        assert vca.is_trusted_project_venv_python(wt_link_py, wt) is False
        assert vca.guard_executable_not_in_workspace(str(wt_link_py), wt, allow_project_venv=True) is not None
        fallback_with_junction = vca.resolve_project_venv_python(wt)
        assert fallback_with_junction is not None
        assert Path(fallback_with_junction).resolve() == main_py.resolve()
        assert Path(fallback_with_junction).resolve().is_relative_to(main_repo.resolve())
    finally:
        monkeypatch.undo()
        if created_link:
            _remove_dir_link(wt_venv_link)


def test_mutation_trial_pytest_exit2_fails_closed_when_baseline_fails_and_kills_when_baseline_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Arrange: módulo com múltiplos mutantes AST e teste referenciando-o
    monkeypatch.delenv("PYTHONPATH", raising=False)
    ws = tmp_path / "mut_exit2_ws"
    (ws / "src").mkdir(parents=True)
    (ws / "tests").mkdir(parents=True)
    target = ws / "src" / "calc_policy.py"
    target.write_text(
        "# Role: policy\n"
        "def score(a: int, b: int) -> int:\n"
        "    if a > 0 and b <= 10:\n"
        "        return a + b\n"
        "    return a - b\n",
        encoding="utf-8",
    )
    (ws / "tests" / "test_calc_policy.py").write_text(
        "# Role: adapter\n"
        "from calc_policy import score\n"
        "def test_score():\n"
        "    assert score(2, 5) == 7\n",
        encoding="utf-8",
    )

    # Caso A: falso-positivo bloqueado (exit 2 tanto com mutação quanto no baseline -> falha fechada, baseline 1x)
    lock_a = threading.Lock()
    counts_a = {"mutated": 0, "baseline": 0}

    def _runner_both_exit2(
        argv: list[str], cwd: Path, env: dict[str, str] | None = None, timeout: float = 20.0
    ) -> subprocess.CompletedProcess[str]:
        is_mut = "suite_mut_" in (env or {}).get("PYTHONPATH", "")
        with lock_a:
            counts_a["mutated" if is_mut else "baseline"] += 1
        return subprocess.CompletedProcess(
            argv, 2, stdout="", stderr="ModuleNotFoundError: No module named 'wx'\n"
        )

    res_a = mra.run_isolated_mutation_trial(
        str(target), "pytest", max_mutants=6, cwd_override=ws, use_cache=False, runner=_runner_both_exit2, max_workers=2
    )
    err_a = str(res_a.get("error") or "").lower()
    assert res_a["success"] is False, res_a
    assert ("coleta/ambiente" in err_a) or ("sem mutação" in err_a), res_a
    assert counts_a["baseline"] == 1
    assert counts_a["mutated"] >= 1

    # Caso B: mutante letal na importação (exit 2 com mutação, exit 0 no baseline -> killed, baseline 1x)
    lock_b = threading.Lock()
    counts_b = {"mutated": 0, "baseline": 0}

    def _runner_mut_exit2_base_ok(
        argv: list[str], cwd: Path, env: dict[str, str] | None = None, timeout: float = 20.0
    ) -> subprocess.CompletedProcess[str]:
        is_mut = "suite_mut_" in (env or {}).get("PYTHONPATH", "")
        with lock_b:
            counts_b["mutated" if is_mut else "baseline"] += 1
        if is_mut:
            return subprocess.CompletedProcess(argv, 2, stdout="", stderr="ImportError from mutant\n")
        return subprocess.CompletedProcess(argv, 0, stdout="1 passed\n", stderr="")

    res_b = mra.run_isolated_mutation_trial(
        str(target), "pytest", max_mutants=4, cwd_override=ws, use_cache=False, runner=_runner_mut_exit2_base_ok, max_workers=2
    )
    assert res_b["success"] is True, res_b
    assert res_b["mutants_tested"] >= 2
    assert res_b["killed"] == res_b["mutants_tested"]
    assert res_b["survived"] == []
    assert counts_b["baseline"] == 1

    # Caso C: OSError no baseline falha fechado preservando mensagem de erro
    lock_c = threading.Lock()
    counts_c = {"baseline": 0}

    def _runner_base_oserror(
        argv: list[str], cwd: Path, env: dict[str, str] | None = None, timeout: float = 20.0
    ) -> subprocess.CompletedProcess[str]:
        is_mut = "suite_mut_" in (env or {}).get("PYTHONPATH", "")
        if is_mut:
            return subprocess.CompletedProcess(argv, 2, stdout="", stderr="collection error\n")
        with lock_c:
            counts_c["baseline"] += 1
        raise OSError("boom")

    res_c = mra.run_isolated_mutation_trial(
        str(target), "pytest", max_mutants=4, cwd_override=ws, use_cache=False, runner=_runner_base_oserror, max_workers=2
    )
    assert res_c["success"] is False, res_c
    assert "boom" in str(res_c.get("error") or ""), res_c
    assert counts_c["baseline"] == 1


def test_check_file_gates_in_secondary_worktree_emits_untested_warning_without_workspace_arg(
    fast_git_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Arrange: worktree secundário com módulo órfão, módulo testado e pasta tests/ local
    wt = _create_secondary_worktree(fast_git_repo, tmp_path / "wt_gates", "feat/wt-gates")
    (wt / "src").mkdir(parents=True, exist_ok=True)
    (wt / "tests").mkdir(parents=True, exist_ok=True)
    orphan_mod = wt / "src" / "orphan_mod.py"
    orphan_mod.write_text(
        "# Role: policy\n"
        "def double(value: int) -> int:\n"
        "    return value * 2\n",
        encoding="utf-8",
    )
    tested_mod = wt / "src" / "tested_mod.py"
    tested_mod.write_text(
        "# Role: policy\n"
        "def triple(value: int) -> int:\n"
        "    return value * 3\n",
        encoding="utf-8",
    )
    (wt / "tests" / "test_dummy.py").write_text(
        "# Role: adapter\n"
        "from tested_mod import triple\n"
        "def test_triple():\n"
        "    assert triple(2) == 6\n",
        encoding="utf-8",
    )
    diag_logs: list[tuple[str, str]] = []
    monkeypatch.setattr(vs, "append_diagnostic_log", lambda tag, msg: diag_logs.append((tag, msg)))

    # Act: check_file_gates sem passar workspace em worktree secundário
    res_orphan = vs.check_file_gates(str(orphan_mod))
    res_tested = vs.check_file_gates(str(tested_mod))

    # Assert: emite warning de módulo sem referência em testes e não registra erro no log
    assert res_orphan["ok"] is True, res_orphan
    assert res_orphan["violations"] == []
    assert any("src/orphan_mod.py" in w for w in res_orphan["warnings"]), res_orphan
    assert res_tested["ok"] is True, res_tested
    assert not any("src/tested_mod.py" in w for w in res_tested["warnings"]), res_tested
    assert not any(tag == "check_file_gates" for tag, _ in diag_logs), diag_logs


def test_execute_full_workspace_verification_dev_py_uses_main_repo_venv_in_secondary_worktree(
    fast_git_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Arrange: repo principal com .venv PEP-405 válido + tools/dev.py e worktree secundário sem .venv
    main_repo = fast_git_repo.resolve()
    main_venv_py = _make_trusted_pep405_venv(main_repo, ".venv")
    wt_dir = _create_secondary_worktree(main_repo, tmp_path / "wt_dev_py", "feat/wt-dev-py")
    for root in (main_repo, wt_dir):
        (root / "tools").mkdir(parents=True, exist_ok=True)
        (root / "tools" / "dev.py").write_text("print('ok')\n", encoding="utf-8")
    (wt_dir / "src").mkdir(parents=True, exist_ok=True)
    (wt_dir / "src" / "mod_policy.py").write_text(
        "# Role: policy\ndef calc(x: int) -> int:\n    return x + 1\n",
        encoding="utf-8",
    )
    (wt_dir / "tests").mkdir(parents=True, exist_ok=True)
    (wt_dir / "tests" / "test_mod_policy.py").write_text(
        "# Role: adapter\nfrom mod_policy import calc\ndef test_calc():\n    assert calc(1) == 2\n",
        encoding="utf-8",
    )
    assert not (wt_dir / ".venv").exists()

    cap_runs: list[tuple[list[str], dict[str, str]]] = []
    for attr, fn in (
        ("run_repo_static_checks", lambda *a, **kw: {"ok": True, "error": ""}),
        ("execute_isolated_smoke_probe", lambda *a, **kw: {"ok": True, "command": "smoke"}),
        ("measure_changed_line_numbers_by_file", lambda *a, **kw: {"src/mod_policy.py": {2, 3}}),
        ("execute_mutation_trial", lambda *a, **kw: {"success": True, "survived": []}),
        (
            "measure_python_diff_coverage",
            lambda *a, **kw: {
                "ok": True,
                "available": True,
                "ratio": 1.0,
                "min_ratio": 0.8,
                "covered_lines": 2,
                "total_lines": 2,
                "uncovered_by_file": {},
            },
        ),
        (
            "run_silent",
            lambda argv, cwd, env, timeout: (
                cap_runs.append((list(argv), dict(env))),
                SimpleNamespace(returncode=0, stdout="1 passed in 0.01s\n", stderr=""),
            )[1],
        ),
    ):
        monkeypatch.setattr(vsa, attr, fn)
    monkeypatch.setenv("PATH", "")

    # Act & Assert 1: worktree secundário com tools/dev.py herda .venv PEP-405 do repo principal
    rv = vsa.execute_full_workspace_verification(str(wt_dir), ["src/mod_policy.py"], [])
    assert rv["ok"] is True, rv
    assert Path(cap_runs[-1][0][0]).resolve() == main_venv_py.resolve()
    assert cap_runs[-1][0][2].endswith("dev.py")
    assert cap_runs[-1][0][3] == "check"
    assert str(main_venv_py) in rv["command"]
    assert cap_runs[-1][1]["PATH"].split(os.pathsep)[0] == str(main_venv_py.parent)

    # Act & Assert 2: sem .venv no worktree nem no repo principal, fallback usa resolve_real_python_executable()
    shutil.rmtree(main_repo / ".venv")
    real_py = Path(resolve_real_python_executable())
    rv_no_venv = vsa.execute_full_workspace_verification(str(wt_dir), ["src/mod_policy.py"], [])
    assert rv_no_venv["ok"] is True, rv_no_venv
    assert Path(cap_runs[-1][0][0]).resolve() == real_py.resolve()
    assert cap_runs[-1][0][2].endswith("dev.py")
    assert cap_runs[-1][0][3] == "check"
    assert str(real_py) in rv_no_venv["command"]
    assert cap_runs[-1][1]["PATH"].split(os.pathsep)[0] == str(real_py.parent)


def test_verify_cmd_python_resolves_main_repo_venv_in_secondary_worktree(
    fast_git_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Arrange: repo principal com .venv PEP-405, tools/dev.py, project_meta.verify_cmd e worktree secundário sem .venv
    main_repo = fast_git_repo.resolve()
    main_venv_py = _make_trusted_pep405_venv(main_repo, ".venv")
    wt_dir = _create_secondary_worktree(main_repo, tmp_path / "wt_verify_cmd", "feat/wt-verify-cmd")
    for root in (main_repo, wt_dir):
        (root / "tools").mkdir(parents=True, exist_ok=True)
        (root / "tools" / "dev.py").write_text("print('ok')\n", encoding="utf-8")
    (wt_dir / "src").mkdir(parents=True, exist_ok=True)
    (wt_dir / "src" / "mod_policy.py").write_text(
        "# Role: policy\ndef calc(x: int) -> int:\n    return x + 1\n",
        encoding="utf-8",
    )
    (wt_dir / "tests").mkdir(parents=True, exist_ok=True)
    (wt_dir / "tests" / "test_mod_policy.py").write_text(
        "# Role: adapter\nfrom mod_policy import calc\ndef test_calc():\n    assert calc(1) == 2\n",
        encoding="utf-8",
    )
    with closing(ProjectDbCoreAdapter.connect_rw(main_repo)) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO project_meta (key, value, updated_at) VALUES (?, ?, ?);",
            ("verify_cmd", "python tools/dev.py check", "2026-01-01T00:00:00Z"),
        )
        conn.commit()
    assert ProjectDbCoreAdapter.check_integrity(main_repo)["ok"] is True
    assert not (wt_dir / ".venv").exists()

    # Act & Assert 1: resolve_project_verify_command resolve .venv do repo principal no worktree secundário
    argv, err = vca.resolve_project_verify_command(wt_dir)
    assert err is None
    assert argv is not None
    assert Path(argv[0]).resolve() == main_venv_py.resolve()
    assert argv[1:] == ["tools/dev.py", "check"]
    assert vca.guard_executable_not_in_workspace(argv[0], wt_dir, allow_node_bin=True, allow_project_venv=True) is None

    # Act & Assert 2: execute_full_workspace_verification propaga o .venv resolvido e o PATH sem stub de resolve/guard
    cap_runs: list[tuple[list[str], dict[str, str]]] = []
    for attr, fn in (
        ("run_repo_static_checks", lambda *a, **kw: {"ok": True, "error": ""}),
        ("execute_isolated_smoke_probe", lambda *a, **kw: {"ok": True, "command": "smoke"}),
        ("measure_changed_line_numbers_by_file", lambda *a, **kw: {"src/mod_policy.py": {2, 3}}),
        ("execute_mutation_trial", lambda *a, **kw: {"success": True, "survived": []}),
        (
            "measure_python_diff_coverage",
            lambda *a, **kw: {
                "ok": True,
                "available": True,
                "ratio": 1.0,
                "min_ratio": 0.8,
                "covered_lines": 2,
                "total_lines": 2,
                "uncovered_by_file": {},
            },
        ),
        (
            "run_silent",
            lambda argv_in, cwd, env, timeout: (
                cap_runs.append((list(argv_in), dict(env))),
                SimpleNamespace(returncode=0, stdout="1 passed in 0.01s\n", stderr=""),
            )[1],
        ),
    ):
        monkeypatch.setattr(vsa, attr, fn)
    monkeypatch.setenv("PATH", "")

    rv = vsa.execute_full_workspace_verification(str(wt_dir), ["src/mod_policy.py"], [])
    assert rv["ok"] is True, rv
    assert Path(cap_runs[-1][0][0]).resolve() == main_venv_py.resolve()
    assert cap_runs[-1][0][1:] == ["tools/dev.py", "check"]
    assert cap_runs[-1][1]["PATH"].split(os.pathsep)[0] == str(main_venv_py.parent)

    # Act & Assert 3: contraprovas anti-regressão de _normalize_executable (default e ws_root=None)
    suite_py = vca.resolve_real_python_executable()
    assert vca._normalize_executable(["python", "-V"], ws_root=wt_dir)[0] == suite_py
    assert vca._normalize_executable(["python", "-V"], ws_root=None, prefer_project_venv=True)[0] == suite_py

    # Act & Assert 4: fallback sem .venv no worktree nem no repo principal usa resolve_real_python_executable()
    shutil.rmtree(main_repo / ".venv")
    argv_fb, err_fb = vca.resolve_project_verify_command(wt_dir)
    assert err_fb is None
    assert argv_fb is not None
    assert argv_fb[0] == suite_py
    assert argv_fb[1:] == ["tools/dev.py", "check"]
