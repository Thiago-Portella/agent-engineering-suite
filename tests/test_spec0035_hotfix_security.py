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
from suite.policies.readonly_command_policy import _norm_abs_workspace, is_safe_readonly_command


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
