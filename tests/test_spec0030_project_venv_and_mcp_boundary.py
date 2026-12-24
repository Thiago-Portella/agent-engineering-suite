# Role: adapter
"""Testes determinísticos e por propriedades da Spec 0030 (.venv PEP-405, guarda MCP $PLUGIN_ROOT e schemas)."""

from __future__ import annotations

import os, site, sys, time, venv
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from hypothesis import given, settings, strategies as st

from suite.adapters import diff_coverage_adapter as dca, mutation_runner_adapter as mra, tmp_workspace_adapter as twa, verification_state_adapter as vsa, verify_command_adapter as vca
from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.verification_store_adapter import VerificationStoreAdapter
from suite.controllers import mcp_server, suite_cli
from suite.policies.agent_gate_policy import validate_review_verdict_submission
from suite.policies.mcp_tools_catalog import TOOLS_CATALOG
from suite.services import checkpoint_service as cks, code_intel_service as cis, review_certification_service as rcs

CANONICAL_14_TABLES = (
    "project_meta", "vision_items", "specs", "spec_vision_links", "acceptance_criteria",
    "decisions", "modules", "tasks", "task_dependencies", "knowledge_notes",
    "reachability_gaps", "review_audits", "review_verifications", "gate_telemetry",
)


def _make_stub_venv(ws: Path, venv_name: str = ".venv", *, posix: bool = False, py_name: str | None = None, cfg_text: str | None = "home = C:/Python314\nversion = 3.14.0\n") -> Path:
    venv_dir = ws / venv_name
    bin_dir = venv_dir / ("bin" if posix else "Scripts")
    bin_dir.mkdir(parents=True, exist_ok=True)
    if cfg_text is not None: (venv_dir / "pyvenv.cfg").write_text(cfg_text, encoding="utf-8")
    exe = bin_dir / (py_name or ("python3" if posix else "python.exe"))
    exe.write_bytes(b"stub-python")
    return exe


@pytest.fixture(scope="module")
def real_pep405_project(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    ws = tmp_path_factory.mktemp("spec0030_real_venv_ws")
    venv.EnvBuilder(with_pip=False, system_site_packages=True).create(str(ws / ".venv"))
    sp_dirs = [p for p in site.getsitepackages() if Path(p).is_dir()]
    target_sp = ws / ".venv" / ("Lib/site-packages" if os.name == "nt" else f"lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages")
    if target_sp.is_dir() and sp_dirs: (target_sp / "_inherit_host.pth").write_text("\n".join(sp_dirs) + "\n", encoding="utf-8")
    (ws / "src").mkdir(); (ws / "tests").mkdir()
    mod = ws / "src" / "calc_policy.py"
    mod.write_text("#!/usr/bin/env python3\n# Role: policy\n\ndef is_positive_limit(value: int, limit: int) -> bool:\n    if value > 0 and value <= limit:\n        return True\n    return False\n", encoding="utf-8")
    (ws / "tests" / "test_calc_policy.py").write_text(
        "import sys\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))\n"
        "from calc_policy import is_positive_limit\ndef test_boundaries():\n"
        "    assert is_positive_limit(1, 5) is True and is_positive_limit(5, 5) is True\n"
        "    assert is_positive_limit(0, 5) is False and is_positive_limit(6, 5) is False\n",
        encoding="utf-8",
    )
    return ws, mod


class _OsNameProxy:
    def __init__(self, fake_name: str) -> None: self.name = fake_name
    def __getattr__(self, item: str) -> Any: return getattr(os, item)


@settings(max_examples=15, deadline=None, database=None)
@given(venv_name=st.sampled_from([".venv", "venv"]), cfg_key=st.sampled_from(["home", "HOME", "version", "Version"]), cfg_val=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789./_-", min_size=1, max_size=24), is_posix=st.booleans(), posix_exe=st.sampled_from(["python", "python3"]))
def test_c1_property_pep405_venv_validation_and_guard(tmp_path_factory: pytest.TempPathFactory, venv_name: str, cfg_key: str, cfg_val: str, is_posix: bool, posix_exe: str) -> None:
    ws = tmp_path_factory.mktemp("prop_venv")
    exe = _make_stub_venv(ws, venv_name, posix=is_posix, py_name=(posix_exe if is_posix else "python.exe"), cfg_text=f"{cfg_key} = {cfg_val}\n")
    orig_vca_os = vca.os
    try:
        vca.os = _OsNameProxy("posix" if is_posix else "nt")  # type: ignore[assignment] -- simula os.name POSIX/NT isolado no módulo sem quebrar pathlib
        assert vca._has_valid_pyvenv_cfg(ws / venv_name) is True
        assert vca.is_trusted_project_venv_python(exe, ws) is True
        resolved = vca.resolve_project_venv_python(ws)
        assert resolved is not None and Path(resolved).resolve() == exe.resolve()
        assert vca.guard_executable_not_in_workspace(str(exe), ws, allow_project_venv=True) is None
        blocked = vca.guard_executable_not_in_workspace(str(exe), ws, allow_project_venv=False)
        assert blocked is not None and "Executável bloqueado" in blocked
    finally:
        vca.os = orig_vca_os


def test_c1_pyvenv_cfg_reparse_and_decoy_boundaries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = tmp_path / "cfg_decoy_ws"; ws.mkdir()
    assert vca._is_symlink_or_reparse(ws / "missing_file") is True
    regular = ws / "ok.txt"; regular.write_text("x", encoding="utf-8")
    assert vca._is_symlink_or_reparse(regular) is False
    monkeypatch.setattr(Path, "is_symlink", lambda self: self == regular)
    assert vca._is_symlink_or_reparse(regular) is True
    monkeypatch.undo()
    orig_lstat = os.lstat
    monkeypatch.setattr(vca.os, "lstat", lambda p: SimpleNamespace(st_file_attributes=0x0400) if Path(p) == regular else orig_lstat(p))
    assert vca._is_symlink_or_reparse(regular) is True
    monkeypatch.undo()

    vdir = ws / ".venv"; vdir.mkdir(); cfg = vdir / "pyvenv.cfg"
    assert vca._has_valid_pyvenv_cfg(vdir) is False
    cfg.write_bytes(b"")
    assert vca._has_valid_pyvenv_cfg(vdir) is False
    cfg.write_text("# header\nno_equals\nother = val\nhome =   \n", encoding="utf-8")
    assert vca._has_valid_pyvenv_cfg(vdir) is False
    head = b"# header\nhome = C:/Python314\n"
    cfg.write_bytes(head + b"a" * (8192 - len(head)))
    assert len(cfg.read_bytes()) == 8192 and vca._has_valid_pyvenv_cfg(vdir) is True
    cfg.write_bytes(head + b"a" * (8193 - len(head)))
    assert len(cfg.read_bytes()) == 8193 and vca._has_valid_pyvenv_cfg(vdir) is False
    cfg.write_text("version = 3.14.0\n", encoding="utf-8")
    orig_open = Path.open
    monkeypatch.setattr(Path, "open", lambda self, *a, **kw: (_ for _ in ()).throw(PermissionError("denied")) if self == cfg else orig_open(self, *a, **kw))
    assert vca._has_valid_pyvenv_cfg(vdir) is False
    monkeypatch.undo()
    monkeypatch.setattr(vca, "_is_symlink_or_reparse", lambda p: Path(p) == cfg)
    assert vca._has_valid_pyvenv_cfg(vdir) is False
    monkeypatch.undo()

    valid_exe = _make_stub_venv(ws, ".venv", posix=(os.name != "nt"), py_name=("python" if os.name != "nt" else "PYTHON.EXE"))
    assert vca.is_trusted_project_venv_python(valid_exe, ws) is True
    root_py = ws / ("python" if os.name != "nt" else "python.exe"); root_py.write_bytes(b"decoy")
    evil_cmd = ws / ".venv" / "Scripts" / "evil.cmd"; evil_cmd.parent.mkdir(parents=True, exist_ok=True); evil_cmd.write_text("@echo off\n", encoding="utf-8")
    py_cmd = ws / ".venv" / "Scripts" / "python.cmd"; py_cmd.write_text("@echo off\n", encoding="utf-8")
    bad_bin = ws / ".venv" / "other" / ("python" if os.name != "nt" else "python.exe"); bad_bin.parent.mkdir(parents=True, exist_ok=True); bad_bin.write_bytes(b"x")
    nested_venv = _make_stub_venv(ws / "sub", ".venv", posix=(os.name != "nt"))
    no_cfg = _make_stub_venv(ws, "venv", posix=(os.name != "nt"), cfg_text=None)
    dotdot = Path(f"{ws}{os.sep}.venv{os.sep}Scripts{os.sep}..{os.sep}Scripts{os.sep}python.exe")
    for cand in (root_py, evil_cmd, py_cmd, bad_bin, nested_venv, no_cfg, Path(".venv/Scripts/python.exe"), dotdot, ws / ".venv" / "Scripts" / "missing.exe"):
        assert vca.is_trusted_project_venv_python(cand, ws) is False
        if cand.is_absolute() and cand.exists():
            assert vca.guard_executable_not_in_workspace(str(cand), ws, allow_project_venv=True) is not None

    venv_dir, bin_dir = valid_exe.parent.parent, valid_exe.parent
    for bad_target in (venv_dir, bin_dir):
        monkeypatch.setattr(vca, "_is_symlink_or_reparse", lambda p, bt=bad_target: Path(p) == bt)
        assert vca.is_trusted_project_venv_python(valid_exe, ws) is False
    for hit_call in (1, 2, 3, 4):
        seq = {"n": 0}
        monkeypatch.setattr(vca, "_is_symlink_or_reparse", lambda p, hc=hit_call, s=seq: (s.__setitem__("n", s["n"] + 1) or s["n"] == hc))
        assert vca.is_trusted_project_venv_python(valid_exe, ws) is False
    monkeypatch.undo()

    orig_resolve = Path.resolve
    monkeypatch.setattr(vca, "_is_symlink_or_reparse", lambda p: Path(p) == valid_exe)
    for target_res, expected in ((root_py.resolve(), False), (evil_cmd.resolve(), False), (bin_dir.resolve(), False), (valid_exe.resolve(), True), (Path(sys.executable).resolve(), True)):
        monkeypatch.setattr(Path, "resolve", lambda self, strict=False, tr=target_res: tr if (self == valid_exe and strict) else orig_resolve(self, strict=strict))
        assert vca.is_trusted_project_venv_python(valid_exe, ws) is expected
    monkeypatch.setattr(Path, "resolve", lambda self, strict=False: (_ for _ in ()).throw(OSError("broken")) if (self == valid_exe and strict) else orig_resolve(self, strict=strict))
    assert vca.is_trusted_project_venv_python(valid_exe, ws) is False
    monkeypatch.undo()

    outside_dir = tmp_path / "outside_dir"; outside_dir.mkdir()
    monkeypatch.setattr(Path, "resolve", lambda self, strict=False: outside_dir if self == bin_dir and not strict else orig_resolve(self, strict=strict))
    assert vca.is_trusted_project_venv_python(valid_exe, ws) is False
    monkeypatch.undo()
    monkeypatch.setattr(Path, "resolve", lambda self, strict=False: (_ for _ in ()).throw(OSError("bad")) if self == ws else orig_resolve(self, strict=strict))
    assert vca.resolve_project_venv_python(ws) is None
    monkeypatch.undo()

    ext_home, ext_rand, ws_home = tmp_path / "ext_home", tmp_path / "ext_rand", ws / "in_ws_home"
    for d in (ext_home, ext_rand, ws_home, ext_home / "python.exe"): d.mkdir(parents=True, exist_ok=True)
    ext_py, ext_up, ext_px, ext_px_up = ext_home / "python3.14.exe", ext_home / "PYTHON3.13.EXE", ext_home / "python3.14", ext_home / "PYTHON3.13"
    ext_cmd, ext_bat, ext_sh, rand_py, ws_home_py = ext_home / "cmd.exe", ext_home / "evil.bat", ext_home / "sh", ext_rand / "python.exe", ws_home / "python3.14.exe"
    for fp in (ext_py, ext_up, ext_px, ext_px_up, ext_cmd, ext_bat, ext_sh, rand_py, ws_home_py): fp.write_bytes(b"x")
    orig_is_dir, orig_is_file, unc_dir, unc_py, sh_abs = Path.is_dir, Path.is_file, Path("\\\\server\\share"), Path("\\\\server\\share\\python.exe"), Path("/bin/sh")
    monkeypatch.setattr(Path, "is_dir", lambda self: True if self == unc_dir else orig_is_dir(self))
    monkeypatch.setattr(Path, "is_file", lambda self: True if self in {unc_py, sh_abs} else orig_is_file(self))
    monkeypatch.setattr(vca, "_is_symlink_or_reparse", lambda p: False if Path(p) == unc_dir else Path(p) == valid_exe)
    for text, exp_h in ((f"other = {ext_rand}\nhome = {ext_home}\nhome = {ext_rand}\n", ext_home), ("version = 3.14.0\n", None), ("home = .\n", None), (f"home = {ext_py}\n", None), ("home = \\\\server\\share\n", None), ("home = //server/share\n", None)):
        cfg.write_text(text, encoding="utf-8"); assert vca._read_valid_pyvenv_home(vdir) == (True, exp_h)
    cfg.write_text(f"home = {ext_home}\n", encoding="utf-8")
    for target_res, expected in ((ext_py.resolve(), True), (ext_up.resolve(), True), (ext_cmd.resolve(), False), (ext_bat.resolve(), False), (ext_px.resolve(), False), ((ext_home / "python.exe").resolve(), False), (rand_py.resolve(), False), (unc_py, False)):
        monkeypatch.setattr(Path, "resolve", lambda self, strict=False, tr=target_res: tr if (self == valid_exe and strict) else orig_resolve(self, strict=strict))
        assert vca.is_trusted_project_venv_python(valid_exe, ws) is expected
    for bad_cfg in ("version = 3.14.0\n", "home = \\\\server\\share\n", f"home = {ws_home}\n"):
        cfg.write_text(bad_cfg, encoding="utf-8")
        monkeypatch.setattr(Path, "resolve", lambda self, strict=False: ext_py.resolve() if (self == valid_exe and strict) else orig_resolve(self, strict=strict))
        assert vca.is_trusted_project_venv_python(valid_exe, ws) is False
    assert vca._is_valid_external_python_target(ws_home_py.resolve(), ws.resolve(), ws_home) is False
    cfg.write_text(f"home = {ext_home}\n", encoding="utf-8")
    monkeypatch.setattr(vca, "_is_symlink_or_reparse", lambda p: Path(p) in {valid_exe, ext_home})
    assert vca._read_valid_pyvenv_home(vdir) == (True, None) and vca.is_trusted_project_venv_python(valid_exe, ws) is False
    monkeypatch.setattr(vca, "_is_symlink_or_reparse", lambda p: Path(p) == valid_exe)
    monkeypatch.setattr(Path, "resolve", lambda self, strict=False: (_ for _ in ()).throw(OSError("home_err")) if self == ext_home else (ext_py.resolve() if (self == valid_exe and strict) else orig_resolve(self, strict=strict)))
    assert vca.is_trusted_project_venv_python(valid_exe, ws) is False
    posix_exe = _make_stub_venv(ws, ".venv", posix=True, py_name="python3", cfg_text=f"home = {ext_home}\n")
    monkeypatch.setattr(vca, "_is_symlink_or_reparse", lambda p: Path(p) == posix_exe)
    orig_vca_os = vca.os
    try:
        vca.os = _OsNameProxy("posix")  # type: ignore[assignment] -- testa validação de symlink externo em semântica POSIX
        for target_res, expected in ((ext_px.resolve(), True), (ext_sh.resolve(), False), (sh_abs, False), (ext_py.resolve(), False), (ext_px_up.resolve(), False), (rand_py.resolve(), False)):
            monkeypatch.setattr(Path, "resolve", lambda self, strict=False, tr=target_res: tr if (self == posix_exe and strict) else orig_resolve(self, strict=strict))
            assert vca.is_trusted_project_venv_python(posix_exe, ws) is expected
    finally:
        vca.os = orig_vca_os


def test_c1_e2e_real_venv_diff_coverage_and_mutation(real_pep405_project: tuple[Path, Path]) -> None:
    ws, mod = real_pep405_project
    venv_py = vca.resolve_project_venv_python(ws)
    assert venv_py is not None and Path(venv_py).is_relative_to(ws.resolve())
    assert vca.guard_executable_not_in_workspace(venv_py, ws, allow_project_venv=True) is None
    assert vsa.PURE_ROLE_RE.search("#!/usr/bin/env python3\n# Role: policy\n") is not None
    assert vsa.MUTABLE_ROLE_RE.search("#!/usr/bin/env python3\n# Role: adapter\n") is not None
    test_file = ws / "tests" / "test_calc_policy.py"
    cov = dca.measure_python_diff_coverage(
        ws, {"src/calc_policy.py": {4, 5, 6, 7}},
        {"tests/test_calc_policy.py": test_file.read_text(encoding="utf-8")},
        {"tests/test_calc_policy.py": test_file}, py_exe=venv_py, min_ratio=0.8, timeout_sec=20.0,
    )
    assert cov["ok"] is True and cov["available"] is True and cov["ratio"] == 1.0
    mut = mra.run_isolated_mutation_trial(
        str(mod), "python -m pytest tests/test_calc_policy.py -q",
        max_mutants=1, timeout_sec=20, allowed_root=ws, cwd_override=ws, disable_plugin_autoload=True, use_cache=False, target_lines={5},
    )
    assert mut["success"] is True and mut["mutants_tested"] >= 1 and mut["survived"] == []


def test_c1_diff_cov_mutation_and_verify_inprocess(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = tmp_path / "inproc_ws"
    (ws / "src").mkdir(parents=True)
    (ws / "tests").mkdir(parents=True)
    mod = ws / "src" / "demo_policy.py"
    mod.write_text("#!/usr/bin/env python3\n# Role: policy\ndef f(x: int) -> bool:\n    return x > 1\n", encoding="utf-8")
    tfile = ws / "tests" / "test_demo_policy.py"
    tfile.write_text("from src.demo_policy import f\ndef test_f(): assert f(2)\n", encoding="utf-8")
    venv_py = _make_stub_venv(ws, ".venv", posix=(os.name != "nt"))
    decoy_py = ws / "decoy" / "python.exe"
    decoy_py.parent.mkdir()
    decoy_py.write_bytes(b"bad")

    assert str(venv_py.parent) in dca._python_prefix_dirs(str(venv_py), ws.resolve())
    assert str(Path(sys.executable).parent) in dca._python_prefix_dirs(sys.executable, ws.resolve())
    assert dca._python_prefix_dirs(str(decoy_py), ws.resolve()) == ()
    orig_resolve = Path.resolve
    monkeypatch.setattr(Path, "resolve", lambda self, strict=False: Path(sys.executable).resolve() if self == decoy_py else orig_resolve(self, strict=strict))
    assert dca._python_prefix_dirs(str(decoy_py), ws.resolve()) == ()
    monkeypatch.undo()

    rel_src, rel_map = {"tests/test_demo_policy.py": tfile.read_text(encoding="utf-8")}, {"tests/test_demo_policy.py": tfile}
    for r_arg in (None, dca._DEFAULT_RUN_SILENT):
        blk = dca.measure_python_diff_coverage(ws, {"src/demo_policy.py": {3, 4}}, rel_src, rel_map, py_exe=str(decoy_py), runner=r_arg)
        assert blk["ok"] is False and "Executável bloqueado" in str(blk.get("error", ""))
    seen_cov: list[list[str]] = []
    res_c = dca.measure_python_diff_coverage(
        ws, {"src/demo_policy.py": {3, 4}}, rel_src, rel_map, py_exe=str(decoy_py),
        runner=lambda a, cwd, env, timeout: (seen_cov.append(list(a)), SimpleNamespace(returncode=1, stdout="", stderr=""))[1],
    )
    assert res_c["ok"] is True and res_c["available"] is False and seen_cov

    seen_mut: list[tuple[list[str], dict[str, str]]] = []
    def _fake_mut(argv: list[str], cwd: Path, env: dict[str, str], timeout: float) -> SimpleNamespace:
        seen_mut.append((list(argv), dict(env)))
        return SimpleNamespace(returncode=1, stdout="", stderr="killed")
    def _custom_run(argv: list[str], cwd: Path, env: dict[str, str], timeout: float) -> SimpleNamespace:
        return _fake_mut(argv, cwd, env, timeout)
    monkeypatch.setattr(mra, "run_silent", _fake_mut)
    m_venv = mra.run_isolated_mutation_trial(str(mod), "python -m pytest -q", max_mutants=1, cwd_override=ws, use_cache=False, target_lines={4})
    assert m_venv["success"] is True and Path(seen_mut[-1][0][0]).resolve() == venv_py.resolve()
    assert seen_mut[-1][1]["PATH"].split(os.pathsep)[0] == str(venv_py.parent)

    ws_plain = tmp_path / "no_venv_ws"
    (ws_plain / "src").mkdir(parents=True)
    mod2 = ws_plain / "src" / "m_policy.py"
    mod2.write_text("# Role: policy\ndef g(x: int) -> bool:\n    return x > 0\n", encoding="utf-8")
    monkeypatch.setenv("PATH", "")
    m_ext = mra.run_isolated_mutation_trial(str(mod2), "python -m pytest -q", max_mutants=1, cwd_override=None, use_cache=False, target_lines={3})
    assert m_ext["success"] is True and Path(seen_mut[-1][0][0]).resolve() == Path(vsa.resolve_real_python_executable()).resolve()
    assert seen_mut[-1][1]["PATH"].split(os.pathsep)[0] == str(Path(seen_mut[-1][0][0]).parent)

    m_blk = mra.run_isolated_mutation_trial(str(mod), "python -m pytest -q", max_mutants=1, cwd_override=ws, use_cache=False, python_resolver=lambda: str(decoy_py))
    assert m_blk["success"] is False and "Executável bloqueado" in str(m_blk.get("error", ""))
    mra.run_isolated_mutation_trial(str(mod), "python -m pytest -q", max_mutants=1, cwd_override=ws, use_cache=False, runner=_custom_run, python_resolver=lambda: str(decoy_py))
    assert str(decoy_py.parent) not in seen_mut[-1][1]["PATH"].split(os.pathsep)
    monkeypatch.setattr(Path, "resolve", lambda self, strict=False: Path(sys.executable).resolve() if self == decoy_py else orig_resolve(self, strict=strict))
    mra.run_isolated_mutation_trial(str(mod), "python -m pytest -q", max_mutants=1, cwd_override=ws, use_cache=False, runner=_custom_run, python_resolver=lambda: str(decoy_py))
    assert str(decoy_py.parent) not in seen_mut[-1][1]["PATH"].split(os.pathsep)
    monkeypatch.undo()

    guard_flags: list[tuple[bool, bool]] = []
    orig_guard = mra.guard_executable_not_in_workspace
    monkeypatch.setattr(mra, "guard_executable_not_in_workspace", lambda e, r, *, allow_node_bin=False, allow_project_venv=False: (guard_flags.append((allow_node_bin, allow_project_venv)), orig_guard(e, r, allow_node_bin=allow_node_bin, allow_project_venv=allow_project_venv))[1])
    monkeypatch.setattr(mra, "run_silent", _fake_mut)
    mra.run_isolated_mutation_trial(str(mod), "python -m pytest -q", max_mutants=1, cwd_override=ws, use_cache=False)
    mra.run_isolated_mutation_trial(str(mod), "vitest run", max_mutants=1, cwd_override=ws, use_cache=False)
    assert (False, True) in guard_flags and (True, False) in guard_flags
    monkeypatch.undo()

    seen_res: list[Any] = []
    monkeypatch.setattr(vsa, "run_isolated_mutation_trial", lambda **kw: (seen_res.append(kw["python_resolver"]), {"success": True, "survived": []})[1])
    def _custom_py() -> str: return sys.executable
    vsa.execute_mutation_trial(str(mod), "python -m pytest", python_resolver=_custom_py)
    vsa.execute_mutation_trial(str(mod), "python -m pytest")
    monkeypatch.setattr(vsa, "resolve_real_python_executable", _custom_py)
    vsa.execute_mutation_trial(str(mod), "python -m pytest")
    assert seen_res == [_custom_py, None, _custom_py]
    monkeypatch.undo()

    cap_runs, cov_pys = [], []
    for attr, fn in (
        ("run_repo_static_checks", lambda *a, **kw: {"ok": True, "error": ""}),
        ("execute_isolated_smoke_probe", lambda *a, **kw: {"ok": True, "command": "smoke"}),
        ("measure_changed_line_numbers_by_file", lambda *a, **kw: {"src/demo_policy.py": {3, 4}}),
        ("execute_mutation_trial", lambda *a, **kw: {"success": True, "survived": []}),
        ("measure_python_diff_coverage", lambda *a, **kw: (cov_pys.append(kw["py_exe"]), {"ok": True, "available": True, "ratio": 1.0, "min_ratio": 0.8, "covered_lines": 2, "total_lines": 2, "uncovered_by_file": {}})[1]),
        ("_can_run_plain_python_tests", lambda *a, **kw: False),
        ("run_silent", lambda a, cwd, env, timeout: (cap_runs.append((list(a), dict(env))), SimpleNamespace(returncode=0, stdout="1 passed in 0.01s\n", stderr=""))[1]),
    ):
        monkeypatch.setattr(vsa, attr, fn)

    rv = vsa.execute_full_workspace_verification(str(ws), ["src/demo_policy.py"], [])
    assert rv["ok"] is True and Path(cap_runs[-1][0][0]).resolve() == venv_py.resolve()
    assert cap_runs[-1][1]["PATH"].split(os.pathsep)[0] == str(venv_py.parent) and Path(cov_pys[-1]).resolve() == venv_py.resolve()
    (ws / "tools").mkdir()
    (ws / "tools" / "dev.py").write_text("print('ok')\n", encoding="utf-8")
    monkeypatch.setenv("PATH", "")
    assert vsa.execute_full_workspace_verification(str(ws), ["src/demo_policy.py"], [])["ok"] is True
    assert Path(cap_runs[-1][0][0]).resolve() == venv_py.resolve() and cap_runs[-1][1]["PATH"].split(os.pathsep)[0] == str(venv_py.parent)
    (ws / "tools" / "dev.py").unlink()

    ws_dec = tmp_path / "vsa_dec_ws"
    (ws_dec / "tests").mkdir(parents=True)
    (ws_dec / "tests" / "test_x.py").write_text("def test_x(): assert True\n", encoding="utf-8")
    dec2 = ws_dec / "bad" / "python.exe"
    dec2.parent.mkdir()
    dec2.write_bytes(b"bad")
    monkeypatch.setattr(vsa, "resolve_real_python_executable", lambda: str(dec2))
    assert vsa.execute_full_workspace_verification(str(ws_dec), [], [])["ok"] is True
    assert str(dec2.parent) not in cap_runs[-1][1]["PATH"].split(os.pathsep)
    monkeypatch.setattr(Path, "resolve", lambda self, strict=False: Path(sys.executable).resolve() if self == dec2 else orig_resolve(self, strict=strict))
    vsa.execute_full_workspace_verification(str(ws_dec), [], [])
    assert str(dec2.parent) not in cap_runs[-1][1]["PATH"].split(os.pathsep)
    monkeypatch.undo()
    monkeypatch.setattr(vsa, "run_repo_static_checks", lambda *a, **kw: {"ok": True, "error": ""})
    monkeypatch.setattr(vsa, "resolve_real_python_executable", lambda: str(dec2))
    r_blk = vsa.execute_full_workspace_verification(str(ws_dec), [], [])
    assert r_blk["ok"] is False and "Executável bloqueado" in r_blk["error"]


def test_c2_mcp_plugin_root_guard_mutating_vs_readonly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(Path(mcp_server.__file__).resolve().parents[3])
    mutating_cases: list[tuple[str, dict[str, Any], str]] = [
        ("project_init", {}, "workspace"), ("project_upsert_note", {"topic": "t", "body": "b"}, "workspace"),
        ("tasks_status", {"feature": "f", "save_tasks": []}, "workspace"), ("tasks_complete", {"feature": "f", "subtask_id": "s1"}, "workspace"),
        ("tmp_clean", {}, "workspace"), ("tmp_clean", {"dry_run": False}, "workspace"),
        ("session_bundle", {"action": "init", "session_id": "s1"}, "workspace"), ("workspace_checkpoint", {"action": "save"}, "workspace"),
        ("record_review_verdict", {"reviewer_role": "spec-reviewer", "verdict": "APPROVED"}, "workspace"),
        ("verify_full_suite", {}, "workspace"), ("telemetry_migrate_jsonl", {}, "project_dir"),
    ]
    ro_cases: list[tuple[str, dict[str, Any], str]] = [
        ("project_query", {"sql": "SELECT 1"}, "workspace"), ("gate_status", {"conv_id": None}, "workspace"), ("presence_status", {"conv_id": None}, "workspace"),
        ("tasks_ready", {"feature": "f"}, "workspace"), ("tasks_status", {"feature": "f"}, "workspace"), ("tmp_clean", {"dry_run": True}, "workspace"),
        ("session_bundle", {"action": "read", "session_id": "s"}, "workspace"), ("workspace_checkpoint", {"action": "list"}, "workspace"),
        ("workspace_checkpoint", {"action": None}, "workspace"), ("workspace_doctor", {}, "workspace"), ("telemetry_scan", {}, "project_dir"),
        ("telemetry_verify", {}, "project_dir"), ("code_intel", {"mode": "repo_map"}, "workspace"),
        ("run_mutation_check", {"target_file": "src/mod.py", "test_command": "pytest"}, "workspace"),
    ]
    for bad_ws in (None, "", ".", "./", ".\\", "./.", ".\\."):
        for tool_name, base_args, key in (*mutating_cases, *ro_cases):
            with pytest.raises(ValueError, match=f"exige '{key}' explícito"):
                mcp_server.dispatch_mcp_tool(tool_name, dict(base_args) if bad_ws is None else {**base_args, key: bad_ws})
            if bad_ws is None:
                with pytest.raises(ValueError, match=f"exige '{key}' explícito"):
                    mcp_server.dispatch_mcp_tool(tool_name, {**base_args, key: None})
    cap: list[tuple[str, Any]] = []
    for attr, fn in (
        ("dispatch_project_tool", lambda n, a: (cap.append((n, a["workspace"])), {"ok": True})[1]),
        ("get_tree_gate_status", lambda ws, cid: (cap.append(("gate_status", (ws, cid))), {"ok": True})[1]),
        ("tasks_ready", lambda ws, f, max_parallel=4: (cap.append(("tasks_ready", ws)), {"ok": True})[1]),
        ("tasks_status", lambda ws, f, save_tasks=None: (cap.append(("tasks_status", ws)), {"ok": True})[1]),
        ("tmp_clean", lambda ws, **kw: (cap.append(("tmp_clean", (ws, kw["dry_run"]))), {"ok": True})[1]),
        ("session_bundle", lambda ws, act, sid, **kw: (cap.append(("session_bundle", (ws, act))), {"ok": True})[1]),
        ("workspace_doctor", lambda ws: (cap.append(("workspace_doctor", ws)), {"ok": True})[1]),
        ("telemetry_scan", lambda p: (cap.append(("telemetry_scan", p)), {"ok": True})[1]),
        ("telemetry_verify", lambda p, s: (cap.append(("telemetry_verify", p)), {"ok": True})[1]),
        ("verify_workspace_suite", lambda ws, cid: (cap.append(("verify_full_suite", (ws, cid))), {"ok": True})[1]),
        ("submit_review_verdict", lambda ws, cid, *a, **kw: (cap.append(("record_review_verdict", (ws, cid))), {"ok": True})[1]),
        ("tasks_complete", lambda ws, *a, **kw: (cap.append(("tasks_complete", ws)), {"ok": True})[1]),
        ("telemetry_migrate", lambda p, purge: (cap.append(("telemetry_migrate_jsonl", p)), {"ok": True})[1]),
        ("run_incremental_mutation_check", lambda tf, tc, max_mutants=12, fast=False, workspace="": (cap.append(("run_mutation_check", workspace)), {"ok": True})[1]),
    ):
        monkeypatch.setattr(mcp_server, attr, fn)
    monkeypatch.setattr(mcp_server.PresenceCoordService, "get_workspace_status", lambda self, ws, cid: (cap.append(("presence_status", (ws, cid))), {"ok": True})[1])
    monkeypatch.setattr(cks, "dispatch_checkpoint_tool", lambda a: (cap.append(("workspace_checkpoint", (a["workspace"], a.get("action")))), {"ok": True})[1])
    monkeypatch.setattr(cis, "run_code_intel", lambda ws, **kw: (cap.append(("code_intel", ws)), {"ok": True})[1])
    ext = str(tmp_path)
    for name, a in (
        *((n, {**b, k: ext}) for n, b, k in ro_cases), ("project_init", {"workspace": ext}),
        ("verify_full_suite", {"workspace": ext, "conv_id": None}), ("verify_full_suite", {"workspace": ext, "conv_id": "v-1"}),
        ("record_review_verdict", {"workspace": ext, "conv_id": None, "reviewer_role": "spec-reviewer", "verdict": "APPROVED"}),
        ("record_review_verdict", {"workspace": ext, "conv_id": "r-1", "reviewer_role": "spec-reviewer", "verdict": "APPROVED"}),
        ("tasks_complete", {"workspace": ext, "feature": "f", "subtask_id": "s1"}), ("tmp_clean", {"workspace": ext, "dry_run": False}),
        ("session_bundle", {"workspace": ext, "action": "init", "session_id": "s1"}), ("workspace_checkpoint", {"workspace": ext, "action": "save"}),
        ("telemetry_migrate_jsonl", {"project_dir": ext}),
    ):
        assert mcp_server.dispatch_mcp_tool(name, a)["ok"] is True
    assert ("project_query", ext) in cap and ("presence_status", (ext, "")) in cap and ("gate_status", (ext, "default")) in cap and ("run_mutation_check", ext) in cap
    assert ("verify_full_suite", (ext, "default")) in cap and ("verify_full_suite", (ext, "v-1")) in cap
    assert ("record_review_verdict", (ext, "")) in cap and ("record_review_verdict", (ext, "r-1")) in cap
    monkeypatch.chdir(tmp_path)
    for name, a in (*((n, {**b, k: None}) for n, b, k in ro_cases), ("gate_status", {"workspace": ".", "conv_id": "c-1"}), ("presence_status", {"workspace": ".", "conv_id": "p-1"})):
        assert mcp_server.dispatch_mcp_tool(name, a)["ok"] is True
    assert ("project_query", ".") in cap and ("presence_status", (".", "")) in cap and ("presence_status", (".", "p-1")) in cap and ("run_mutation_check", "") in cap
    assert ("gate_status", (".", "default")) in cap and ("gate_status", (".", "c-1")) in cap


def test_c2_mutation_check_workspace_cli_and_tmp_adapter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    ws = tmp_path / "proj_mut"
    (ws / "src").mkdir(parents=True)
    target = ws / "src" / "mod.py"
    target.write_text("# Role: policy\ndef f(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
    outside = tmp_path / "escape.py"
    outside.write_text("x = 1\n", encoding="utf-8")

    ws_res, cand = twa.resolve_workspace_target_path(str(ws), "src/mod.py")
    assert ws_res == ws.resolve() and cand == target.resolve()
    with pytest.raises(ValueError, match="Arquivo alvo fora do workspace informado."):
        twa.resolve_workspace_target_path(str(ws), "../escape.py")
    with pytest.raises(FileNotFoundError, match=r"\.agents/project\.db.*\.tmp/tasks/missing-feat"):
        twa.read_feature_workspace(str(ws), "missing-feat")
    with pytest.raises(FileNotFoundError, match=r"\.agents/project\.db.*\.tmp/tasks/missing-feat"):
        twa.complete_subtask_record(str(ws), "missing-feat", "s1", "done")

    trials: list[dict[str, Any]] = []
    monkeypatch.setattr(rcs, "execute_mutation_trial", lambda **kw: (trials.append(kw), {"success": True, "mutants_tested": 1, "survived": []})[1])
    ok_res = rcs.run_incremental_mutation_check("src/mod.py", "pytest -q", fast=True, workspace=str(ws))
    assert ok_res["success"] is True and trials[-1]["allowed_root"] == ws.resolve() and Path(trials[-1]["target_file"]) == target.resolve()
    for bad in ("../escape.py", str(outside)):
        assert rcs.run_incremental_mutation_check(bad, "pytest -q", workspace=str(ws)) == {"success": False, "error": "Arquivo alvo fora do workspace informado."}
    assert rcs.run_incremental_mutation_check(str(target), "pytest -q", workspace="")["success"] is True and "allowed_root" not in trials[-1]

    mcp_calls: list[dict[str, Any]] = []
    def _spy_inc(target_file: str, test_command: str, max_mutants: int = 12, fast: bool = False, workspace: str = "") -> dict[str, Any]:
        mcp_calls.append({"target_file": target_file, "fast": fast, "workspace": workspace})
        return {"success": True}
    monkeypatch.setattr(mcp_server, "run_incremental_mutation_check", _spy_inc)
    monkeypatch.chdir(ws)
    mcp_server.dispatch_mcp_tool("run_mutation_check", {"target_file": "src/mod.py", "test_command": "pytest", "fast": True, "workspace": str(ws)})
    mcp_server.dispatch_mcp_tool("run_mutation_check", {"target_file": "src/mod.py", "test_command": "pytest", "workspace": None})
    mcp_server.dispatch_mcp_tool("run_mutation_check", {"target_file": "src/mod.py", "test_command": "pytest", "workspace": "   "})
    assert mcp_calls == [
        {"target_file": "src/mod.py", "fast": True, "workspace": str(ws)},
        {"target_file": "src/mod.py", "fast": False, "workspace": ""},
        {"target_file": "src/mod.py", "fast": False, "workspace": ""},
    ]

    assert suite_cli.main(["mutation-check", "--target-file", "src/mod.py", "--test-command", "pytest -q", "--workspace", str(ws)]) == 0
    assert '"success": true' in capsys.readouterr().out
    assert suite_cli.main(["mutation-check", "--target-file", "../escape.py", "--test-command", "pytest -q", "--workspace", str(ws)]) == 1
    assert "fora do workspace informado" in capsys.readouterr().out


def test_c3_mcp_catalog_schemas_anti_spoofing_and_env_conv_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert len(TOOLS_CATALOG) == 30
    by_name = {t["name"]: t for t in TOOLS_CATALOG}
    pq = by_name["project_query"]
    assert pq["inputSchema"]["properties"]["params"]["items"] == {"type": "string"} and "sql" in pq["description"]
    for table in CANONICAL_14_TABLES:
        assert table in pq["description"]
    rmc = by_name["run_mutation_check"]
    assert "workspace" in rmc["inputSchema"]["properties"]
    assert all(tok in rmc["description"] for tok in ("target_file", "test_command", "workspace"))
    assert "conv_id" in by_name["record_review_verdict"]["description"] and "NAO_RAIZ" in by_name["record_review_verdict"]["description"]

    for cid in ("", "root-1"):
        err = validate_review_verdict_submission(cid, "root-1", "spec-reviewer", "spec-reviewer", "APPROVED")
        assert err is not None and "Anti-Spoofing: a sessão coordenadora raiz não pode auto-aprovar código" in err and "Conversation ID" in err
    assert validate_review_verdict_submission("rev-1", "root-1", "spec-reviewer", "spec-reviewer", "APPROVED") is None

    ws = tmp_path / "rev_ws"
    ws.mkdir()
    now_ts = time.time()
    pstore = PresenceStoreAdapter()
    pstore.upsert_session("root-c3", str(ws), str(ws), "m", "task", "ACTIVE", now_ts, explicit_role="orchestrator")
    pstore.upsert_session("rev-spec-1", str(ws), str(ws), "m", "", "ACTIVE", now_ts, explicit_role="spec-reviewer")
    pstore.upsert_session("rev-sec-2", str(ws), str(ws), "m", "", "ACTIVE", now_ts, explicit_role="security-reviewer")
    VerificationStoreAdapter().mark_tree_verified("root-c3", "pytest", "d" * 64)
    monkeypatch.setattr(rcs, "validate_and_record_project_review", lambda **kw: (True, "ok", {}))

    monkeypatch.delenv("AGY_CONVERSATION_ID", raising=False)
    monkeypatch.delenv("AGY_SESSION_ID", raising=False)
    no_env = rcs.submit_review_verdict(str(ws), "", "spec-reviewer", "APPROVED", "ok")
    assert no_env["ok"] is False and "Conversation ID" in no_env["error"]
    monkeypatch.setenv("AGY_CONVERSATION_ID", "root-c3")
    root_env = rcs.submit_review_verdict(str(ws), "", "spec-reviewer", "APPROVED", "ok")
    assert root_env["ok"] is False and "auto-aprovar código" in root_env["error"]
    monkeypatch.setenv("AGY_CONVERSATION_ID", "rev-spec-1")
    assert rcs.submit_review_verdict(str(ws), "", "spec-reviewer", "APPROVED", "v1")["ok"] is True
    assert rcs.submit_review_verdict(str(ws), "default", "spec-reviewer", "APPROVED", "v2")["ok"] is True
    monkeypatch.delenv("AGY_CONVERSATION_ID", raising=False)
    monkeypatch.setenv("AGY_SESSION_ID", "rev-sec-2")
    assert rcs.submit_review_verdict(str(ws), "", "security-reviewer", "APPROVED", "sec")["ok"] is True
    monkeypatch.setenv("AGY_CONVERSATION_ID", "root-c3")
    assert rcs.submit_review_verdict(str(ws), "rev-spec-1", "spec-reviewer", "APPROVED", "re-sign")["ok"] is True
    with closing(pstore.connect()) as conn:
        conn.execute("UPDATE agent_sessions SET agent_role = 'security-reviewer' WHERE conversation_id = 'rev-spec-1'")
        conn.execute("UPDATE subagent_direct_bindings SET agent_role = 'security-reviewer' WHERE child_conversation_id = 'rev-spec-1'")
        conn.commit()
    dup = rcs.submit_review_verdict(str(ws), "rev-spec-1", "security-reviewer", "APPROVED", "hijack")
    assert dup["ok"] is False and "já assinou como" in dup["error"]
