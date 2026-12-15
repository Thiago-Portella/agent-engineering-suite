# Role: adapter
"""Regressões R19 da Spec 0024: sanitização de PATH relativo/subárvores, guarda verify_cmd e micro-paridades smoke."""

from __future__ import annotations
import os
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any
import pytest
from suite.adapters import silent_subprocess_adapter, smoke_probe_adapter, static_analysis_adapter, verification_state_adapter
from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter
from suite.adapters.silent_subprocess_adapter import resolve_real_python_executable
from suite.adapters.smoke_probe_adapter import _resolve_workspace_tokens, execute_isolated_smoke_probe
from suite.adapters.verify_command_adapter import guard_executable_not_in_workspace, sanitize_env_path, which_without_cwd


def _write_exe_pair(base_dir: Path, name: str, marker: str) -> tuple[Path, Path]:
    base_dir.mkdir(parents=True, exist_ok=True)
    exe_p, bare_p = base_dir / f"{name}.exe", base_dir / name
    exe_p.write_text(f"{marker}-exe", encoding="utf-8"); bare_p.write_text(f"{marker}-bare", encoding="utf-8")
    if os.name != "nt": bare_p.chmod(0o755)
    return exe_p, bare_p


def test_r19_1_relative_path_decoy_blocked_and_env_path_sanitized(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Arrange: workspace e CWD irmãos, decoy go em <ws_root>/sub e diretório confiável externo.
    ws_root, cwd_dir, ext_bin, iso_dir = tmp_path / "ws", tmp_path / "cwd", tmp_path / "ext_bin", tmp_path / "iso"
    ws_sub, cwd_sub, iso_sub = ws_root / "sub", cwd_dir / "sub", iso_dir / "bin"
    for d in (ws_root, cwd_dir, cwd_sub, iso_sub): d.mkdir(parents=True, exist_ok=True)
    (ws_root / "go.mod").write_text("module example.com/r19\ngo 1.22\n", encoding="utf-8")
    decoy_exe, decoy_bare = _write_exe_pair(ws_sub, "go", "decoy")
    _write_exe_pair(ext_bin, "go", "trusted")
    silent_calls: list[list[str]] = []
    monkeypatch.setattr(static_analysis_adapter, "run_silent", lambda argv, **_kw: silent_calls.append(list(argv)))
    monkeypatch.setattr(smoke_probe_adapter, "run_silent", lambda argv, **_kw: silent_calls.append(list(argv)))
    monkeypatch.chdir(cwd_dir)
    # Act / Assert 1: PATH="./sub" com runner=None bloqueia static e smoke fail-closed sem chamar run_silent.
    monkeypatch.setenv("PATH", "./sub")
    st_res = static_analysis_adapter.run_repo_static_checks(ws_root, "go", available_tools={"go"}, runner=None)
    sm_res = execute_isolated_smoke_probe(ws_root, cmd_override="go build ./...", runner=None)
    assert st_res["ok"] is False and "decoy" in st_res["error"].lower()
    assert sm_res["ok"] is False and sm_res["executed"] is False and "decoy" in sm_res["error"].lower()
    assert silent_calls == []
    # Act / Assert 2: sanitize_env_path remove relativos e subárvores de ws/cwd/extra preservando Python e ext_bin.
    py_dir = Path(resolve_real_python_executable()).parent
    dirty = os.pathsep.join(["", ".", "./sub", "sub", str(ws_root), str(ws_sub), str(cwd_sub), str(iso_sub), str(py_dir), str(ext_bin)])
    monkeypatch.setenv("PATH", dirty)
    entries = [p for p in sanitize_env_path(ws_root, extra_dirs=(iso_dir,), prepend_dirs=(str(py_dir),)).split(os.pathsep) if p]
    resolved_entries = {Path(p).resolve() for p in entries}
    assert all(bad not in entries for bad in (".", "./sub", "sub"))
    assert all(bad.resolve() not in resolved_entries for bad in (ws_root, ws_sub, cwd_sub, iso_sub))
    assert py_dir.resolve() in resolved_entries and ext_bin.resolve() in resolved_entries
    assert sum(1 for p in entries if Path(p).resolve() == py_dir.resolve()) == 1
    # Act / Assert 3 (cross-layer + non-clobber): runner de static e smoke recebe env["PATH"] sanitizado.
    seen_envs: list[str] = []
    def _rec(_argv: list[str], *, cwd: Path, env: dict[str, str], timeout: float) -> Any:
        seen_envs.append(env["PATH"]); return SimpleNamespace(returncode=0, stdout="ok", stderr="")
    assert static_analysis_adapter.run_repo_static_checks(ws_root, "go", available_tools={"go"}, runner=_rec)["ok"]
    assert execute_isolated_smoke_probe(ws_root, cmd_override="go build ./...", runner=_rec)["ok"]
    assert len(seen_envs) == 2
    for env_path in seen_envs:
        parts = [p for p in env_path.split(os.pathsep) if p]
        env_res = {Path(p).resolve() for p in parts}
        assert "./sub" not in parts and "sub" not in parts
        assert ws_sub.resolve() not in env_res and cwd_sub.resolve() not in env_res and ext_bin.resolve() in env_res
    assert decoy_exe.read_text(encoding="utf-8") == "decoy-exe" and decoy_bare.read_text(encoding="utf-8") == "decoy-bare"


def test_r19_2_which_without_cwd_subtree_shadowing_and_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Arrange: decoy em <ws_root>/sub e binário confiável irmão em <sys_bin> fora de ws_root e CWD.
    ws_root, cwd_dir, sys_bin = tmp_path / "ws", tmp_path / "cwd", tmp_path / "sys_bin"
    ws_sub = ws_root / "sub"
    cwd_dir.mkdir()
    decoy_exe, _ = _write_exe_pair(ws_sub, "go", "decoy")
    sys_exe, sys_bare = _write_exe_pair(sys_bin, "go", "sys")
    expected_sys = (sys_exe if os.name == "nt" else sys_bare).resolve()
    monkeypatch.chdir(cwd_dir)
    # Act / Assert 1: pula <ws_root>/sub e resolve <sys_bin>/go(.exe).
    monkeypatch.setenv("PATH", os.pathsep.join([str(ws_sub), str(sys_bin)]))
    resolved = which_without_cwd("go", extra_exclude_dirs=(ws_root,))
    assert resolved is not None and Path(resolved).resolve() == expected_sys
    assert guard_executable_not_in_workspace(resolved, ws_root) is None
    assert guard_executable_not_in_workspace(str(decoy_exe), ws_root) is not None
    # Act / Assert 2: apenas <ws_root>/sub no PATH -> None em which_without_cwd e bloqueio fail-closed na guarda.
    monkeypatch.setenv("PATH", str(ws_sub))
    assert which_without_cwd("go", extra_exclude_dirs=(ws_root,)) is None
    guard_err = guard_executable_not_in_workspace("go", ws_root)
    assert guard_err is not None and "decoy" in guard_err.lower()
    assert decoy_exe.read_text(encoding="utf-8") == "decoy-exe" and sys_exe.read_text(encoding="utf-8") == "sys-exe"


def test_r19_3_verification_state_adapter_blocks_subtree_decoy_without_run_silent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Arrange: projeto Go com verify_cmd='go test ./...', decoy apenas em <ws_root>/sub e patched_runner=None.
    ws_root, cwd_dir = tmp_path / "ws_ver", tmp_path / "cwd"
    ws_sub = ws_root / "sub"
    cwd_dir.mkdir(); ws_root.mkdir()
    (ws_root / "go.mod").write_text("module example.com/ver\ngo 1.22\n", encoding="utf-8")
    _write_exe_pair(ws_sub, "go", "decoy")
    sql_set = "INSERT OR REPLACE INTO project_meta (key, value, updated_at) VALUES (?, ?, '2026-12-15T00:00:00Z');"
    with closing(ProjectDbCoreAdapter.connect_rw(ws_root)) as conn:
        conn.execute(sql_set, ("verify_cmd", "go test ./...")); conn.execute(sql_set, ("sibling_key", "intact")); conn.commit()
    spawned: list[Any] = []
    monkeypatch.setattr(silent_subprocess_adapter.subprocess, "run", lambda *a, **kw: spawned.append((a, kw)))
    monkeypatch.chdir(cwd_dir); monkeypatch.setenv("PATH", str(ws_sub))
    assert verification_state_adapter.run_silent is verification_state_adapter._DEFAULT_RUN_SILENT
    # Act / Assert: bloqueia fail-closed sem invocar subprocesso e preserva estado irmão no SQLite.
    res = verification_state_adapter.execute_full_workspace_verification(str(ws_root), [], [])
    assert res["ok"] is False and res["static_passed"] is True and res["smoke_passed"] is False
    assert "decoy" in res["error"].lower() and spawned == []
    with closing(ProjectDbCoreAdapter.connect_ro(ws_root)) as conn:
        assert conn.execute("SELECT value FROM project_meta WHERE key = 'sibling_key'").fetchone()[0] == "intact"
    assert ProjectDbCoreAdapter.check_integrity(ws_root)["ok"] is True


def test_r19_4_resolve_workspace_tokens_micro_parities(tmp_path: Path) -> None:
    # Arrange: workspace com app.py, go.mod e iso_dir.
    ws_root, iso_dir = tmp_path / "ws_tok", tmp_path / "iso"
    ws_root.mkdir(); iso_dir.mkdir()
    app_py = ws_root / "app.py"
    app_py.write_text("print('ok')\n", encoding="utf-8")
    (ws_root / "go.mod").write_text("module example.com/tok\ngo 1.22\n", encoding="utf-8")
    # Act / Assert: espaços à esquerda em flags e '-C=' / '-o=' em go build bloqueados; controles positivos aceitos.
    for toks in (["python", "app.py", " -f../outside"], ["python", "app.py", " --config=../outside"], ["go", "build", "-C=.", "./..."], ["go", "build", "-o=smoke_out", "./..."]):
        with pytest.raises(ValueError):
            _resolve_workspace_tokens(toks, ws_root, iso_dir)
    py_ok = _resolve_workspace_tokens(["python", "app.py", "--help"], ws_root, iso_dir)
    assert Path(py_ok[1]) == app_py.resolve() and py_ok[2] == "--help"
    go_ok = _resolve_workspace_tokens(["go", "build", "-C", ".", "-o", "smoke_out", "./..."], ws_root, iso_dir)
    assert go_ok[1:6] == ["build", "-C", str(ws_root.resolve()), "-o", str((iso_dir / "smoke_out").resolve())]
    calls: list[list[str]] = []
    for bad_cmd in ("go build -C=. ./...", "go build -o=smoke_out ./..."):
        res = execute_isolated_smoke_probe(ws_root, cmd_override=bad_cmd, runner=lambda a, **_kw: calls.append(list(a)))
        assert res["ok"] is False and res["executed"] is False and len(res["error"]) > 0
    assert calls == [] and app_py.read_text(encoding="utf-8") == "print('ok')\n"
