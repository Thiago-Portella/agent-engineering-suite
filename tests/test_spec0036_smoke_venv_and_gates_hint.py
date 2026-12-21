# Role: adapter
"""Testes TDD da Spec 0036 (t36-02): .venv em smoke_probe_adapter e aviso de módulo sem teste em check_file_gates."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from suite.adapters import smoke_probe_adapter as spa
from suite.adapters import verify_command_adapter as vca
from suite.adapters.silent_subprocess_adapter import resolve_real_python_executable
from suite.controllers import suite_cli
from suite.services.verification_service import check_file_gates


class _OsNameProxy:
    def __init__(self, fake_name: str) -> None:
        self.name = fake_name

    def __getattr__(self, item: str) -> Any:
        return getattr(os, item)


def _make_stub_venv(ws: Path, venv_name: str = ".venv", *, posix: bool = False, cfg_text: str | None = "home = C:/Python314\nversion = 3.14.0\n") -> Path:
    venv_dir = ws / venv_name
    bin_dir = venv_dir / ("bin" if posix else "Scripts")
    bin_dir.mkdir(parents=True, exist_ok=True)
    if cfg_text is not None:
        (venv_dir / "pyvenv.cfg").write_text(cfg_text, encoding="utf-8")
    exe = bin_dir / ("python" if posix else "python.exe")
    exe.write_bytes(b"stub-python")
    return exe


def _make_recorder() -> tuple[list[dict[str, Any]], Any]:
    calls: list[dict[str, Any]] = []

    def _rec(argv: list[str], cwd: Any = None, env: dict[str, str] | None = None, **_kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append({"argv": list(argv), "cwd": Path(cwd), "env": dict(env or {})})
        return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")

    return calls, _rec


def test_smoke_probe_bare_python_resolves_project_venv_and_guard_flags(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for ok_tok in ("python", "python3", "py", "python.exe", "PYTHON.EXE", "python3.exe", "py.exe", " python "):
        assert spa._is_bare_python_token(ok_tok) is True, ok_tok
    for bad_tok in ("", "   ", "node", "pytest", "dist/app/python.exe", "C:/dir/python.exe", "/usr/bin/python3", "../python", ".venv/Scripts/python.exe"):
        assert spa._is_bare_python_token(bad_tok) is False, bad_tok

    ws = tmp_path / "ws_venv"
    ws.mkdir()
    app_py = ws / "app.py"
    app_py.write_text("print('usage: demo')\n", encoding="utf-8")
    cli_js = ws / "cli.js"
    cli_js.write_text("console.log('ok');\n", encoding="utf-8")
    venv_py = _make_stub_venv(ws, ".venv", posix=(os.name != "nt"))

    calls, rec = _make_recorder()
    for head in ("python", "python3", "py"):
        res = spa.execute_isolated_smoke_probe(ws, cmd_override=f"{head} app.py --help", runner=rec)
        assert res["ok"] is True and res["executed"] is True, res
        assert Path(calls[-1]["argv"][0]).resolve() == venv_py.resolve()
        assert Path(calls[-1]["argv"][1]).resolve() == app_py.resolve()
        assert calls[-1]["argv"][2:] == ["--help"]
        assert Path(calls[-1]["env"]["PATH"].split(os.pathsep)[0]).resolve() == venv_py.parent.resolve()

    # Verifica resolução POSIX (.venv/bin/python) e semântica nt vs posix de trailing dot em _is_bare_python_token.
    ws_posix = tmp_path / "ws_posix_venv"
    ws_posix.mkdir()
    (ws_posix / "app.py").write_text("print('ok')\n", encoding="utf-8")
    posix_py = _make_stub_venv(ws_posix, ".venv", posix=True)
    orig_vca_os, orig_spa_os = vca.os, spa.os
    try:
        spa.os = _OsNameProxy("nt")  # type: ignore[assignment] -- testa normalização nt de trailing dot
        assert spa._is_bare_python_token("python.exe.") is True
        assert spa._is_bare_python_token("python.") is True
        vca.os = _OsNameProxy("posix")  # type: ignore[assignment] -- testa resolução POSIX .venv/bin/python isolada
        spa.os = _OsNameProxy("posix")  # type: ignore[assignment] -- testa semântica POSIX em _is_bare_python_token
        assert spa._is_bare_python_token("python.exe.") is False
        assert spa._is_bare_python_token("python.") is False
        res_px = spa.execute_isolated_smoke_probe(ws_posix, cmd_override="python app.py --help", runner=rec)
        assert res_px["ok"] is True and Path(calls[-1]["argv"][0]).resolve() == posix_py.resolve()
    finally:
        vca.os, spa.os = orig_vca_os, orig_spa_os

    # runner=None passa allow_project_venv=True para Python nu e allow_project_venv=False para outros runners.
    guard_calls: list[tuple[str, bool, bool]] = []
    orig_guard = spa.guard_executable_not_in_workspace

    def _spy_guard(exe: str, root: Path, *, extra_dirs: tuple[Path, ...] = (), allow_node_bin: bool = False, allow_project_venv: bool = False) -> str | None:
        guard_calls.append((exe, allow_node_bin, allow_project_venv))
        return orig_guard(exe, root, extra_dirs=extra_dirs, allow_node_bin=allow_node_bin, allow_project_venv=allow_project_venv)

    monkeypatch.setattr(spa, "guard_executable_not_in_workspace", _spy_guard)
    monkeypatch.setattr(spa, "run_silent", rec)
    res_real_guard = spa.execute_isolated_smoke_probe(ws, cmd_override="python app.py --help")
    assert res_real_guard["ok"] is True and res_real_guard["executed"] is True
    assert Path(guard_calls[-1][0]).resolve() == venv_py.resolve()
    assert guard_calls[-1][1:] == (False, True)

    res_node = spa.execute_isolated_smoke_probe(ws, cmd_override="node cli.js --help")
    assert res_node["ok"] is True and guard_calls[-1][1:] == (False, False)
    assert app_py.read_text(encoding="utf-8") == "print('usage: demo')\n"


def test_smoke_probe_venv_fallback_decoy_and_security_boundaries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws_plain = tmp_path / "ws_no_venv"
    ws_plain.mkdir()
    app_py = ws_plain / "app.py"
    app_py.write_text("import sys\nprint('usage: plain-smoke', sys.argv[1:])\n", encoding="utf-8")

    # Sem .venv: fallback para Python real e execução E2E real (runner=None).
    calls, rec = _make_recorder()
    res_rec = spa.execute_isolated_smoke_probe(ws_plain, cmd_override="python app.py --help", runner=rec)
    real_py = Path(resolve_real_python_executable()).resolve()
    assert res_rec["ok"] is True and Path(calls[-1]["argv"][0]).resolve() == real_py
    assert Path(calls[-1]["env"]["PATH"].split(os.pathsep)[0]).resolve() == real_py.parent

    res_e2e = spa.execute_isolated_smoke_probe(ws_plain, cmd_override="python app.py --help", timeout_sec=10.0)
    assert res_e2e["ok"] is True and res_e2e["executed"] is True and res_e2e["exit_code"] == 0
    assert "plain-smoke" in res_e2e["stdout_excerpt"]

    # .venv sem pyvenv.cfg (decoy) é ignorado e faz fallback para Python real.
    ws_decoy_cfg = tmp_path / "ws_decoy_cfg"
    ws_decoy_cfg.mkdir()
    (ws_decoy_cfg / "app.py").write_text("print('ok')\n", encoding="utf-8")
    _make_stub_venv(ws_decoy_cfg, ".venv", posix=(os.name != "nt"), cfg_text=None)
    res_dec_cfg = spa.execute_isolated_smoke_probe(ws_decoy_cfg, cmd_override="python app.py --help", runner=rec)
    assert res_dec_cfg["ok"] is True and Path(calls[-1]["argv"][0]).resolve() == real_py

    # Se resolver de venv retornar binário malicioso dentro do workspace, guarda bloqueia (runner=None) e PATH não inclui decoy.
    evil_py = ws_plain / "evil_bin" / ("python.exe" if os.name == "nt" else "python")
    evil_py.parent.mkdir()
    evil_py.write_bytes(b"decoy")
    silent_hits: list[list[str]] = []
    monkeypatch.setattr(spa, "resolve_project_venv_python", lambda _r: str(evil_py))
    monkeypatch.setattr(spa, "run_silent", lambda argv, **_kw: (silent_hits.append(list(argv)), subprocess.CompletedProcess(argv, 0, "", ""))[1])
    res_blk = spa.execute_isolated_smoke_probe(ws_plain, cmd_override="python app.py --help")
    assert res_blk["ok"] is False and res_blk["executed"] is False and "bloqueado" in res_blk["error"].lower()
    assert silent_hits == []

    res_inj = spa.execute_isolated_smoke_probe(ws_plain, cmd_override="python app.py --help", runner=rec)
    assert res_inj["ok"] is True
    assert all(Path(p).resolve() != evil_py.parent.resolve() for p in calls[-1]["env"]["PATH"].split(os.pathsep) if p)
    monkeypatch.undo()

    # Symlink dentro do workspace apontando para Python fora do workspace: parent está em root -> NÃO entra no PATH.
    outside_py = tmp_path / "outside_bin" / ("python.exe" if os.name == "nt" else "python")
    outside_py.parent.mkdir(parents=True, exist_ok=True)
    outside_py.write_bytes(b"real-outside")
    link_dir = ws_plain / "evil_link_dir"
    link_dir.mkdir(exist_ok=True)
    link_py = link_dir / outside_py.name
    try:
        os.symlink(str(outside_py), str(link_py))
    except OSError:
        link_py.write_bytes(b"fake-link")
        orig_resolve = Path.resolve
        monkeypatch.setattr(
            Path,
            "resolve",
            lambda self, strict=False: orig_resolve(outside_py, strict=False) if self == link_py else orig_resolve(self, strict=strict),
        )
    iso_dir = tmp_path / "iso_link_env"
    iso_dir.mkdir(exist_ok=True)
    env_link = spa._build_isolated_env(ws_plain, iso_dir, py_exe=str(link_py))
    assert all(Path(p).resolve() != link_dir.resolve() for p in env_link["PATH"].split(os.pathsep) if p)
    monkeypatch.undo()

    # Caminhos absolutos externos e relativos fora de dist/ continuam bloqueados; dist/ continua isolado do .venv.
    ws_sec = tmp_path / "ws_sec"
    (ws_sec / "dist" / "app").mkdir(parents=True)
    dist_py = ws_sec / "dist" / "app" / "python.exe"
    dist_py.write_bytes(b"MZ")
    venv_sec = _make_stub_venv(ws_sec, ".venv", posix=(os.name != "nt"))
    for bad_cmd in (f'"{venv_sec}" app.py --help', "/tmp/evil/python app.py --help", "C:/evil/python.exe app.py --help", ".venv/Scripts/python.exe app.py --help"):
        res_bad = spa.execute_isolated_smoke_probe(ws_sec, cmd_override=bad_cmd, runner=rec)
        assert res_bad["ok"] is False and res_bad["executed"] is False, (bad_cmd, res_bad)

    res_dist = spa.execute_isolated_smoke_probe(ws_sec, cmd_override="dist/app/python.exe --help", runner=rec)
    assert res_dist["ok"] is True and Path(calls[-1]["argv"][0]).resolve() == dist_py.resolve()
    assert Path(calls[-1]["argv"][0]).resolve() != venv_sec.resolve()


def test_check_file_gates_untested_module_warning_and_boundaries(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ws = tmp_path / "proj_gates"
    (ws / "src").mkdir(parents=True)
    (ws / "tests").mkdir()
    mod = ws / "src" / "new_policy.py"
    mod.write_text("# Role: policy\ndef calc(x: int) -> int:\n    return x + 1\n", encoding="utf-8")

    # 1. Módulo de produção sem referência AST em tests/ (mesmo com tests/ vazio): ok=True + warning informativo.
    expected_warn = "Módulo de produção 'src/new_policy.py' ainda não possui referência direta em testes (será exigido em verify_full_suite)."
    res_empty_tests = check_file_gates("src/new_policy.py", workspace=ws)
    assert res_empty_tests["ok"] is True and res_empty_tests["violations"] == []
    assert res_empty_tests["warnings"] == [expected_warn]

    # Com outro teste que NÃO importa new_policy: ainda emite warning.
    (ws / "tests" / "test_other.py").write_text("def test_other():\n    assert 1 + 1 == 2\n", encoding="utf-8")
    res_untested = check_file_gates("src/new_policy.py", workspace=ws)
    assert res_untested["ok"] is True and res_untested["violations"] == []
    assert res_untested["warnings"] == [expected_warn]

    # Checagem em memória (arquivo novo ainda não gravado em disco) também emite warning.
    res_mem = check_file_gates("src/pending_policy.py", content="# Role: policy\ndef p() -> int:\n    return 2\n", is_new_file=True, workspace=ws)
    assert res_mem["ok"] is True and res_mem["violations"] == []
    assert res_mem["warnings"] == ["Módulo de produção 'src/pending_policy.py' ainda não possui referência direta em testes (será exigido em verify_full_suite)."]

    # Módulo com violação real continua falhando (ok=False) sem suprimir violations nem quebrar warnings.
    res_viol = check_file_gates("src/no_role.py", content="def bad() -> int:\n    return 0\n", is_new_file=True, workspace=ws)
    assert res_viol["ok"] is False and len(res_viol["violations"]) >= 1
    assert res_viol["warnings"] == ["Módulo de produção 'src/no_role.py' ainda não possui referência direta em testes (será exigido em verify_full_suite)."]

    # 2. Quando um teste importa o módulo via AST, warnings fica vazio.
    test_mod = ws / "tests" / "test_new_policy.py"
    test_mod.write_text("from src.new_policy import calc\ndef test_calc():\n    assert calc(1) == 2\n", encoding="utf-8")
    res_tested = check_file_gates("src/new_policy.py", workspace=ws)
    assert res_tested["ok"] is True and res_tested["violations"] == [] and res_tested["warnings"] == []

    # 3. Arquivos de teste, __init__.py, não-Python e inexistentes sem content não emitem warning.
    res_test_file = check_file_gates("tests/test_new_policy.py", workspace=ws)
    assert res_test_file["ok"] is True and res_test_file["warnings"] == []
    res_init = check_file_gates("src/__init__.py", content="", is_new_file=True, workspace=ws)
    assert res_init["ok"] is True and res_init["warnings"] == []
    res_ts = check_file_gates("src/app.ts", content="// Role: value\nexport const X = 1;\n", is_new_file=True, workspace=ws)
    assert res_ts["ok"] is True and res_ts["warnings"] == []
    res_missing = check_file_gates("src/missing_mod.py", workspace=ws)
    assert res_missing["warnings"] == []

    # 4. Workspace sem diretório tests/: warnings vazio.
    ws_no_tests = tmp_path / "proj_no_tests"
    (ws_no_tests / "src").mkdir(parents=True)
    (ws_no_tests / "src" / "solo.py").write_text("# Role: policy\ndef s() -> int:\n    return 1\n", encoding="utf-8")
    res_no_tests = check_file_gates("src/solo.py", workspace=ws_no_tests)
    assert res_no_tests["ok"] is True and res_no_tests["warnings"] == []

    # 5. Arquivo fora do workspace informado: fail-safe sem exceção, warnings vazio.
    outside = tmp_path / "outside_mod.py"
    outside.write_text("# Role: policy\ndef o() -> int:\n    return 1\n", encoding="utf-8")
    res_out = check_file_gates(str(outside), workspace=ws)
    assert res_out["ok"] is True and res_out["warnings"] == []

    # 6. Fluxo CLI real em repositório Git (workspace=None resolvido via repo_root).
    ws_git = tmp_path / "proj_git"
    (ws_git / ".git").mkdir(parents=True)
    (ws_git / "src").mkdir()
    (ws_git / "tests").mkdir()
    git_mod = ws_git / "src" / "untested_git.py"
    git_mod.write_text("# Role: policy\ndef g() -> int:\n    return 7\n", encoding="utf-8")
    rc = suite_cli.main(["check-gates", "--workspace", str(ws_git), "--file-path", "src/untested_git.py"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0 and payload["ok"] is True and payload["violations"] == []
    assert payload["warnings"] == ["Módulo de produção 'src/untested_git.py' ainda não possui referência direta em testes (será exigido em verify_full_suite)."]


def test_suite_cli_check_gates_non_git_workspace_emits_untested_warning(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ws_nongit = tmp_path / "proj_nongit"
    (ws_nongit / "src").mkdir(parents=True)
    (ws_nongit / "tests").mkdir()
    mod = ws_nongit / "src" / "untested_nongit.py"
    mod.write_text("# Role: policy\ndef calc_ng() -> int:\n    return 9\n", encoding="utf-8")

    rc = suite_cli.main(["check-gates", "--workspace", str(ws_nongit), "--file-path", "src/untested_nongit.py"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0 and payload["ok"] is True and payload["violations"] == []
    assert payload["warnings"] == [
        "Módulo de produção 'src/untested_nongit.py' ainda não possui referência direta em testes (será exigido em verify_full_suite)."
    ]
