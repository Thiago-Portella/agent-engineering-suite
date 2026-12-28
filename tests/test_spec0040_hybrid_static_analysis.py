# Role: adapter
"""Testes TDD da Spec 0040 (crit-0040-01): análise estática híbrida Python+TS por subprojeto tocado."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from suite.adapters import static_analysis_adapter
from suite.adapters.static_analysis_adapter import (
    _discover_touched_node_subprojects,
    _guard_static_executable,
    _is_path_symlink_or_reparse,
    run_repo_static_checks,
)
from suite.policies.static_analysis_policy import (
    format_subproject_check_label,
    is_ts_js_source_path,
    normalize_subproject_rel_paths,
    plan_subproject_node_checks,
)


def _node_bin_name(tool: str) -> str:
    return f"{tool}.cmd" if os.name == "nt" else tool


def _create_hybrid_monorepo(tmp_path: Path) -> Path:
    ws = tmp_path / "hybrid_monorepo"
    for rel in (
        "tools",
        "src",
        "cloud/api/src",
        "cloud/api/node_modules/.bin",
        "cloud/web/src",
        "cloud/web/node_modules/.bin",
        "cloud/other/src",
        "cloud/other/node_modules/.bin",
    ):
        (ws / rel).mkdir(parents=True, exist_ok=True)
    (ws / "tools" / "dev.py").write_text("# Role: controller\n", encoding="utf-8")
    (ws / "pyproject.toml").write_text("[project]\nname = 'hybrid'\n", encoding="utf-8")
    (ws / "src" / "app.py").write_text("# Role: service\nVALUE = 1\n", encoding="utf-8")

    (ws / "cloud" / "api" / "tsconfig.json").write_text("{}\n", encoding="utf-8")
    (ws / "cloud" / "api" / "package.json").write_text(
        json.dumps({"name": "api", "scripts": {"build": "tsc"}}), encoding="utf-8"
    )
    (ws / "cloud" / "api" / "node_modules" / ".bin" / _node_bin_name("tsc")).write_text("tsc-api", encoding="utf-8")
    (ws / "cloud" / "api" / "src" / "asaas_policy.ts").write_text("// Role: policy\nexport const x = 1;\n", encoding="utf-8")
    (ws / "cloud" / "api" / "src" / "extra.tsx").write_text("// Role: value\nexport const y = 2;\n", encoding="utf-8")

    (ws / "cloud" / "web" / "tsconfig.json").write_text("{}\n", encoding="utf-8")
    (ws / "cloud" / "web" / "eslint.config.js").write_text("export default [];\n", encoding="utf-8")
    (ws / "cloud" / "web" / "node_modules" / ".bin" / _node_bin_name("tsc")).write_text("tsc-web", encoding="utf-8")
    (ws / "cloud" / "web" / "node_modules" / ".bin" / _node_bin_name("eslint")).write_text("eslint-web", encoding="utf-8")
    (ws / "cloud" / "web" / "src" / "login.ts").write_text("// Role: controller\nexport const z = 3;\n", encoding="utf-8")

    (ws / "cloud" / "other" / "tsconfig.json").write_text("{}\n", encoding="utf-8")
    (ws / "cloud" / "other" / "node_modules" / ".bin" / _node_bin_name("tsc")).write_text("tsc-other", encoding="utf-8")
    (ws / "cloud" / "other" / "src" / "unused.ts").write_text("// Role: value\nexport const u = 0;\n", encoding="utf-8")
    return ws


def test_c1_policy_ts_paths_labels_and_subproject_plan() -> None:
    for ok_path in ("a.ts", "cloud/api/src/App.tsx", "cloud\\web\\index.js", "ui/View.JSX", "types.d.ts"):
        assert is_ts_js_source_path(ok_path) is True, ok_path
    for bad_path in ("src/app.py", "package.json", "cloud/api/", ".ts", "", "   "):
        assert is_ts_js_source_path(bad_path) is False, bad_path

    assert normalize_subproject_rel_paths(["cloud\\web\\", "cloud/api", "cloud/api/", ".", "", "  "]) == [
        "cloud/api",
        "cloud/web",
    ]
    assert format_subproject_check_label("cloud\\api/", ["tsc", "--noEmit"]) == "cloud/api:tsc --noEmit"
    assert format_subproject_check_label("", ["ruff", "check", "--no-cache", "."]) == "ruff check --no-cache ."

    # Subprojetos executam apenas checks estáticos puros (tsc --noEmit / eslint .), nunca npm run build.
    assert plan_subproject_node_checks({"tsc", "eslint", "npm"}, has_tsconfig=True, has_eslint_config=True) == [
        ["tsc", "--noEmit"],
        ["eslint", "."],
    ]
    assert plan_subproject_node_checks({"tsc", "npm"}, has_tsconfig=True, has_eslint_config=True) == [
        ["tsc", "--noEmit"]
    ]
    assert plan_subproject_node_checks({"eslint"}, has_tsconfig=False, has_eslint_config=True) == [["eslint", "."]]
    assert plan_subproject_node_checks({"npm"}, has_tsconfig=True, has_eslint_config=True) == []
    assert plan_subproject_node_checks({"tsc", "eslint"}, has_tsconfig=False, has_eslint_config=False) == []


def test_c1_hybrid_monorepo_runs_root_python_and_touched_ts_subprojects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _create_hybrid_monorepo(tmp_path)
    monkeypatch.setenv("PATH", "")
    calls: list[tuple[list[str], Path]] = []

    def _fake_runner(argv: list[str], cwd: Path, **_kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append((list(argv), Path(cwd).resolve()))
        return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")

    res = run_repo_static_checks(
        ws,
        "python",
        runner=_fake_runner,
        available_tools={"ruff"},
        touched_files=[
            "src/app.py",
            "cloud/web/src/login.ts",
            "cloud/api/src/asaas_policy.ts",
            "cloud/api/src/extra.tsx",
        ],
    )
    assert res["ok"] is True and res["error"] == ""
    labels = [c["command"] for c in res["checks"]]
    assert labels == [
        "ruff check --no-cache --select E9,F .",
        "cloud/api:tsc --noEmit",
        "cloud/web:tsc --noEmit",
        "cloud/web:eslint .",
    ]
    assert [cwd for _, cwd in calls] == [
        ws.resolve(),
        (ws / "cloud" / "api").resolve(),
        (ws / "cloud" / "web").resolve(),
        (ws / "cloud" / "web").resolve(),
    ]
    assert Path(calls[1][0][0]).resolve() == (ws / "cloud" / "api" / "node_modules" / ".bin" / _node_bin_name("tsc")).resolve()
    assert calls[1][0][1:] == ["--noEmit"]
    assert Path(calls[2][0][0]).resolve() == (ws / "cloud" / "web" / "node_modules" / ".bin" / _node_bin_name("tsc")).resolve()
    assert Path(calls[3][0][0]).resolve() == (ws / "cloud" / "web" / "node_modules" / ".bin" / _node_bin_name("eslint")).resolve()
    assert calls[3][0][1:] == ["."]
    assert all("other" not in str(cwd) for _, cwd in calls)
    assert all("build" not in " ".join(argv) for argv, _ in calls)


def test_c1_subproject_failure_fails_closed_with_diagnostic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _create_hybrid_monorepo(tmp_path)
    monkeypatch.setenv("PATH", "")

    def _fail_api_runner(argv: list[str], cwd: Path, **_kw: Any) -> subprocess.CompletedProcess[str]:
        if Path(cwd).resolve() == (ws / "cloud" / "api").resolve():
            return subprocess.CompletedProcess(
                argv, 2, stdout="", stderr="src/asaas_policy.ts(12,5): error TS2322: Type mismatch"
            )
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    res = run_repo_static_checks(
        ws,
        "python",
        runner=_fail_api_runner,
        available_tools={"ruff"},
        touched_files=["src/app.py", "cloud/api/src/asaas_policy.ts", "cloud/web/src/login.ts"],
    )
    assert res["ok"] is False
    assert "cloud/api:tsc --noEmit" in res["error"]
    assert "TS2322" in res["error"]
    failed = [c for c in res["checks"] if c["exit_code"] != 0]
    assert len(failed) == 1 and failed[0]["command"] == "cloud/api:tsc --noEmit" and failed[0]["exit_code"] == 2


def test_c1_discover_subprojects_anti_traversal_symlink_and_package_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _create_hybrid_monorepo(tmp_path)
    outside = tmp_path / "escape"
    outside.mkdir()
    (outside / "tsconfig.json").write_text("{}\n", encoding="utf-8")
    (outside / "a.ts").write_text("export const e = 1;\n", encoding="utf-8")

    # Subprojeto apenas com package.json e subprojeto aninhado (deve escolher o ancestral mais próximo).
    pkg_only = ws / "cloud" / "worker"
    (pkg_only / "src").mkdir(parents=True)
    (pkg_only / "package.json").write_text('{"name": "worker"}\n', encoding="utf-8")
    (pkg_only / "eslint.config.js").write_text("export default [];\n", encoding="utf-8")
    (pkg_only / "src" / "handler.js").write_text("export const h = 1;\n", encoding="utf-8")

    nested_admin = ws / "cloud" / "web" / "apps" / "admin"
    (nested_admin / "src").mkdir(parents=True)
    (nested_admin / "tsconfig.json").write_text("{}\n", encoding="utf-8")
    (nested_admin / "src" / "panel.jsx").write_text("export const p = 1;\n", encoding="utf-8")

    # Arquivo .ts diretamente na raiz (com package.json na raiz) não deve ser duplicado como subprojeto.
    (ws / "package.json").write_text('{"name": "root"}\n', encoding="utf-8")
    (ws / "root_script.ts").write_text("export const r = 1;\n", encoding="utf-8")

    discovered = _discover_touched_node_subprojects(
        ws,
        [
            "../escape/a.ts",
            "cloud/api/../../escape/a.ts",
            str(outside / "a.ts"),
            "cloud/api/node_modules/pkg/index.js",
            "root_script.ts",
            "src/app.py",
            "",
            str(pkg_only / "src" / "handler.js"),
            "cloud/web/apps/admin/src/panel.jsx",
            "cloud/api/src/asaas_policy.ts",
        ],
    )
    assert [p.relative_to(ws.resolve()).as_posix() for p in discovered] == [
        "cloud/api",
        "cloud/web/apps/admin",
        "cloud/worker",
    ]
    assert _discover_touched_node_subprojects(ws, None) == []
    assert _discover_touched_node_subprojects(ws, []) == []

    # Proteção anti-symlink / anti-reparse / fail-closed em OSError.
    target_api = (ws / "cloud" / "api").resolve()
    orig_is_symlink = Path.is_symlink
    with monkeypatch.context() as mp:
        mp.setattr(Path, "is_symlink", lambda self: True if self.resolve(strict=False) == target_api else orig_is_symlink(self))
        assert _discover_touched_node_subprojects(ws, ["cloud/api/src/asaas_policy.ts"]) == []

    orig_lstat = os.lstat
    with monkeypatch.context() as mp:
        mp.setattr(os, "lstat", lambda p, *a, **kw: SimpleNamespace(st_file_attributes=0x0400) if Path(p).resolve(strict=False) == target_api else orig_lstat(p, *a, **kw))
        assert _is_path_symlink_or_reparse(target_api) is True
        assert _discover_touched_node_subprojects(ws, ["cloud/api/src/asaas_policy.ts"]) == []
    with monkeypatch.context() as mp:
        def _fake_lstat_err(path: Any, *args: Any, **kwargs: Any) -> Any:
            if Path(path).resolve(strict=False) == target_api:
                raise OSError("lstat denied")
            return orig_lstat(path, *args, **kwargs)

        mp.setattr(os, "lstat", _fake_lstat_err)
        assert _is_path_symlink_or_reparse(target_api) is True
        assert _discover_touched_node_subprojects(ws, ["cloud/api/src/asaas_policy.ts"]) == []
    # Arquivo .ts removido no diff ainda resolve para o subprojeto pai se não houver symlink.
    assert _is_path_symlink_or_reparse(ws / "cloud" / "api" / "src" / "deleted.ts") is False
    assert [p.relative_to(ws.resolve()).as_posix() for p in _discover_touched_node_subprojects(ws, ["cloud/api/src/deleted.ts"])] == ["cloud/api"]


def test_c1_subproject_guard_containment_and_backward_compatibility(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _create_hybrid_monorepo(tmp_path)
    api_dir = (ws / "cloud" / "api").resolve()
    api_tsc = (api_dir / "node_modules" / ".bin" / _node_bin_name("tsc")).resolve()
    other_tsc = (ws / "cloud" / "other" / "node_modules" / ".bin" / _node_bin_name("tsc")).resolve()
    root_decoy = (ws / _node_bin_name("tsc")).resolve()
    root_decoy.write_text("decoy-root", encoding="utf-8")

    # Guard contido ao subprojeto: aceita binário próprio de cloud/api, bloqueia irmão e decoy na raiz.
    assert _guard_static_executable(api_dir, ["tsc", "--noEmit"], [str(api_tsc), "--noEmit"], extra_dirs=(ws.resolve(),)) is None
    assert _guard_static_executable(api_dir, ["tsc", "--noEmit"], [str(other_tsc), "--noEmit"], extra_dirs=(ws.resolve(),)) is not None
    assert _guard_static_executable(api_dir, ["tsc", "--noEmit"], [str(root_decoy), "--noEmit"], extra_dirs=(ws.resolve(),)) is not None

    # Execução com runner=None passa pelo guard real e executa subprojeto mesmo com 0 checks na raiz.
    monkeypatch.setenv("PATH", "")
    invoked: list[tuple[list[str], Path]] = []

    def _fake_run_silent(argv: list[str], cwd: Path, **_kw: Any) -> subprocess.CompletedProcess[str]:
        invoked.append((list(argv), Path(cwd).resolve()))
        return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")

    monkeypatch.setattr(static_analysis_adapter, "run_silent", _fake_run_silent)
    res_sub_only = run_repo_static_checks(
        ws, "python", available_tools=set(), touched_files=["cloud/api/src/asaas_policy.ts"]
    )
    assert res_sub_only["ok"] is True
    assert [c["command"] for c in res_sub_only["checks"]] == ["cloud/api:tsc --noEmit"]
    assert len(invoked) == 1 and invoked[0][1] == api_dir and Path(invoked[0][0][0]).resolve() == api_tsc

    # Retrocompatibilidade 100%: omitir touched_files executa apenas checks da raiz (ignora subprojetos TS).
    invoked.clear()
    res_compat = run_repo_static_checks(ws, "python", runner=_fake_run_silent, available_tools={"ruff"})
    assert res_compat["ok"] is True
    assert [c["command"] for c in res_compat["checks"]] == ["ruff check --no-cache --select E9,F ."]
    assert len(invoked) == 1 and invoked[0][1] == ws.resolve()
