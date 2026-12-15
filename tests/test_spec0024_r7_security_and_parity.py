# Role: adapter
"""Regressões R7 da Spec 0024: PowerShell/BatBadBut, smoke\"-\"probe hooks, --pastebin, -I/-O, _KNOWN_VALUE_FLAGS e decoys."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from suite.adapters import smoke_probe_adapter, static_analysis_adapter, verify_command_adapter
from suite.adapters.silent_subprocess_adapter import resolve_real_python_executable
from suite.adapters.smoke_probe_adapter import execute_isolated_smoke_probe
from suite.adapters.static_analysis_adapter import _detect_available_tools, run_repo_static_checks
from suite.adapters.verification_store_adapter import VerificationStoreAdapter
from suite.adapters.verify_command_adapter import _normalize_executable, has_cwd_or_root_decoy
from suite.policies.agent_gate_policy import is_safe_readonly_command, is_smoke_probe_command
from suite.policies.smoke_execution_policy import validate_smoke_cmd_tokens
from suite.services.lifecycle_service import dispatch_hook_event
from suite.services.review_certification_service import get_tree_gate_status


def _make_recorder() -> tuple[list[dict[str, Any]], Any]:
    calls: list[dict[str, Any]] = []

    def _rec(argv: list[str], cwd: Any = None, env: dict[str, str] | None = None, **_kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append({"argv": list(argv), "cwd": Path(cwd), "env": dict(env or {})})
        return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")

    return calls, _rec


def test_r7_powershell_parens_braces_aliases_and_batbadbut_single_quotes() -> None:
    # Arrange / Act / Assert: PowerShell (...)/{...} fora de aspas e aliases destrutivos rejeitados.
    ps_blocked = (
        r".\bin\suite-cli.cmd status ([IO.File]::WriteAllText('pwn.txt','x'))",
        r".\bin\suite-cli.cmd status ([Diagnostics.Process]::Start('calc.exe'))",
        r".\bin\suite-cli.cmd status (iex 'rm README.md')",
        "git status (ni pwn.txt)",
        "git status (ri README.md)",
        r'.\bin\suite-cli.cmd smoke-probe --cmd "python app.py "(start-process)',
        "git status {iex 'id'}",
        r".\bin\suite-cli.cmd status {ni pwn.txt}",
        "git status iex",
        "git status saps",
        "git status iwr",
        "git status irm",
        "git status clc",
    )
    for bad in ps_blocked:
        assert is_safe_readonly_command(bad) is False, bad

    # BatBadBut: wrappers .cmd/.bat com metacaracteres batch em aspas simples rejeitados.
    for bad in (
        r".\bin\suite-cli.cmd status 'a&echo>pwn.txt'",
        r""".\bin\suite-cli.cmd status 'x"&echo pwned>pwn.txt&"'""",
        r".\bin\suite-cli.cmd. status 'a|b'",
        r".\bin\suite-cli.cmd status 'a%PATH%'",
    ):
        assert is_safe_readonly_command(bad) is False, bad

    # Controles positivos: SQL/resumos entre aspas e .cmd sem metacaracteres batch aceitos.
    for good in (
        'bin/suite-cli project query --workspace . --sql "SELECT count(*) FROM specs"',
        'bin/suite-cli review-verdict --summary "ok (check)"',
        'bin/suite-cli review-verdict --summary "ok {check}"',
        r".\bin\suite-cli.cmd status",
        r".\bin\suite-cli.cmd project query --workspace . --sql 'SELECT id FROM specs'",
    ):
        assert is_safe_readonly_command(good) is True, good


def test_r7_smoke_probe_segmented_quotes_and_hook_dirty_tracking(tmp_path: Path) -> None:
    # Arrange: detecção de parser differential em is_smoke_probe_command.
    cmd_dq = 'bin/suite-cli smoke"-"probe --cmd "python app.py --help"'
    cmd_sq = "bin/suite-cli smoke'-'probe --workspace ."
    assert is_smoke_probe_command('bin/suite-cli smoke"-"probe --cmd "python app.py"') is True
    assert is_smoke_probe_command(cmd_sq) is True
    assert is_smoke_probe_command("bin/suite-cli status") is False
    assert is_smoke_probe_command("") is False
    assert is_smoke_probe_command('bin/suite-cli "unclosed') is False

    ws = tmp_path / "ws_hook_r7"
    ws.mkdir()
    app_py, sibling_py = ws / "app.py", ws / "keep.py"
    sibling_py.write_text("# Role: value\nKEEP = 1\n", encoding="utf-8")

    # Act / Assert: no fluxo de hooks, smoke"-"probe e smoke'-'probe NÃO usam fast-path read-only e detectam mutação.
    for idx, cmd_line in enumerate((cmd_dq, cmd_sq)):
        conv_id = f"conv-r7-seg-{idx}"
        app_py.write_text(f"# Role: controller\nX = {idx}\n", encoding="utf-8")
        assert is_safe_readonly_command(cmd_line) is False, cmd_line
        payload = {"conversationId": conv_id, "workspacePaths": [str(ws)], "toolCall": {"name": "run_command", "args": {"CommandLine": cmd_line}}}
        assert get_tree_gate_status(str(ws), conv_id=conv_id)["dirty_code"] is False
        assert dispatch_hook_event("pre-tool", payload)["decision"] == "allow"
        assert any(k == "__armed__" for k, _ in VerificationStoreAdapter().get_tree_state(conv_id)["pre_cmd_snapshot"]), cmd_line
        app_py.write_text(f"# Role: controller\nX = {idx + 100}\n", encoding="utf-8")
        dispatch_hook_event("post-tool", payload)
        assert get_tree_gate_status(str(ws), conv_id=conv_id)["dirty_code"] is True, cmd_line

    # Controle positivo read-only comum dispara fast-path sem armar snapshot e preserva irmão (non-clobber).
    ro_payload = {"conversationId": "conv-r7-ro-status", "workspacePaths": [str(ws)], "toolCall": {"name": "run_command", "args": {"CommandLine": "bin/suite-cli status"}}}
    assert dispatch_hook_event("pre-tool", ro_payload)["decision"] == "allow"
    assert VerificationStoreAdapter().get_tree_state("conv-r7-ro-status")["pre_cmd_snapshot"] == []
    dispatch_hook_event("post-tool", ro_payload)
    assert get_tree_gate_status(str(ws), conv_id="conv-r7-ro-status")["dirty_code"] is False
    assert sibling_py.read_text(encoding="utf-8") == "# Role: value\nKEEP = 1\n"


def test_r7_pytest_pastebin_and_safe_py_init_flags() -> None:
    # Arrange / Act / Assert: pytest --pastebin bloqueado em smoke_execution_policy e agent_gate_policy.
    for toks in (
        ["pytest", "--pastebin=all"],
        ["pytest", "--pastebin=failed"],
        ["pytest", "--pastebin", "all"],
        ["pytest", "--pastebin=all", "tests/test_x.py"],
        ["python", "-m", "pytest", "--pastebin=failed"],
    ):
        ok, reason = validate_smoke_cmd_tokens(toks)
        assert ok is False and len(reason) > 0, toks
        joined = " ".join(toks)
        assert is_safe_readonly_command(joined) is False, joined
        assert is_safe_readonly_command(f'bin/suite-cli smoke-probe --cmd "{joined}"') is False, joined
    assert validate_smoke_cmd_tokens(["pytest", "-q", "tests/test_x.py"]) == (True, "")
    assert is_safe_readonly_command("pytest -q tests/test_x.py") is True

    # SAFE_PY_INIT_FLAGS: -I e -O aceitos antes do script/módulo sem contradição.
    for good_py in (["python", "-I", "app.py"], ["python", "-O", "app.py"], ["python3", "-I", "-O", "app.py"]):
        assert validate_smoke_cmd_tokens(good_py) == (True, ""), good_py
    assert is_safe_readonly_command('bin/suite-cli smoke-probe --cmd "python -I src/suite/controllers/suite_cli.py status"') is True
    assert is_safe_readonly_command('bin/suite-cli smoke-probe --cmd "python -O app.py"') is True

    # Rejeição estrita de -i/-o minúsculos, -I/-O pós-script e -O/-o em pytest.
    for bad_toks in (
        ["python", "-i", "app.py"],
        ["python", "-o", "app.py"],
        ["python", "app.py", "-I"],
        ["python", "app.py", "-O"],
        ["pytest", "-O", "tests/test_x.py"],
        ["pytest", "-o", "x=1", "tests/test_x.py"],
    ):
        ok, reason = validate_smoke_cmd_tokens(bad_toks)
        assert ok is False and len(reason) > 0, bad_toks
        joined_bad = " ".join(bad_toks)
        assert is_safe_readonly_command(f'bin/suite-cli smoke-probe --cmd "{joined_bad}"') is False, joined_bad


def test_r7_smoke_probe_known_value_flags_inversion_and_dir_containment(tmp_path: Path) -> None:
    # Arrange
    ws = tmp_path / "ws_flags"
    (ws / "tests").mkdir(parents=True)
    (ws / "subdir").mkdir()
    app_js, test_x = ws / "app.js", ws / "tests" / "test_x.py"
    app_js.write_text("console.log('ok');\n", encoding="utf-8")
    test_x.write_text("def test_ok():\n    assert 1 == 1\n", encoding="utf-8")
    calls, rec = _make_recorder()

    # Act / Assert: flags booleanas não engolem o argumento posicional seguinte; caminho vira absoluto dentro de ws.
    for cmd_override, expected_tail in (
        ("node --enable-source-maps app.js", ["--enable-source-maps", str(app_js.resolve())]),
        ("pytest --verbose tests/test_x.py", ["--verbose", str(test_x.resolve())]),
        ("pytest --quiet tests/test_x.py", ["--quiet", str(test_x.resolve())]),
        ("pytest --exitfirst tests/test_x.py", ["--exitfirst", str(test_x.resolve())]),
        ("pytest -k test_ok tests/test_x.py", ["-k", "test_ok", str(test_x.resolve())]),
    ):
        res = execute_isolated_smoke_probe(ws, cmd_override=cmd_override, runner=rec)
        assert res["ok"] is True and res["executed"] is True, (cmd_override, res)
        got_tail = calls[-1]["argv"][1:]
        assert got_tail == expected_tail, (cmd_override, got_tail)
        resolved_target = Path(got_tail[-1])
        assert resolved_target.is_absolute() and resolved_target.is_relative_to(ws.resolve())

    # Contenção de diretório preservada após flag booleana.
    count_before = len(calls)
    for bad_dir_cmd in ("node --enable-source-maps subdir", "pytest --verbose subdir"):
        res_bad = execute_isolated_smoke_probe(ws, cmd_override=bad_dir_cmd, runner=rec)
        assert res_bad["ok"] is False and res_bad["executed"] is False and "diretório" in res_bad["error"].lower(), bad_dir_cmd
    assert len(calls) == count_before


def test_r7_cwd_and_ws_root_shadowing_neutralization_and_fail_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Arrange: decoys em ws_root + outro CWD separado.
    ws, other_cwd = tmp_path / "ws_decoy", tmp_path / "other_cwd"
    ws.mkdir(); other_cwd.mkdir()
    decoy_mypy, decoy_tsc, decoy_go = ws / "mypy.exe", ws / "tsc.cmd", ws / "go.exe"
    decoy_mypy.write_text("decoy-mypy", encoding="utf-8")
    decoy_tsc.write_text("decoy-tsc", encoding="utf-8")
    decoy_go.write_text("decoy-go", encoding="utf-8")
    (ws / "mypy.ini").write_text("[mypy]\n", encoding="utf-8")
    (ws / "tsconfig.json").write_text("{}\n", encoding="utf-8")
    (ws / "go.mod").write_text("module example.com/r7\n", encoding="utf-8")

    # _normalize_executable resolve python3.exe para o Python real sem clobber dos argumentos.
    real_py = resolve_real_python_executable()
    assert _normalize_executable(["python3.exe", "-V"]) == [real_py, "-V"]
    assert _normalize_executable(["python.exe", "-V"]) == [real_py, "-V"]

    # Envenena PATH apenas com CWD e ws_root e desabilita sibling Python.
    monkeypatch.setenv("PATH", os.pathsep.join(["", ".", str(ws)]))
    monkeypatch.setattr(verify_command_adapter, "find_python_sibling_tool", lambda _name: None)
    monkeypatch.setattr(static_analysis_adapter, "find_python_sibling_tool", lambda _name: None)

    # Act / Assert 1: _detect_available_tools ignora decoys tanto com CWD == ws quanto com CWD != ws.
    for cwd_target in (ws, other_cwd):
        monkeypatch.chdir(cwd_target)
        assert "mypy" not in _detect_available_tools(ws, "python")
        assert "tsc" not in _detect_available_tools(ws, "node")
        assert "go" not in _detect_available_tools(ws, "go")

    # Act / Assert 2: has_cwd_or_root_decoy detecta decoys locais e retorna False para ausência.
    monkeypatch.chdir(other_cwd)
    assert has_cwd_or_root_decoy("mypy", (ws,)) is True
    assert has_cwd_or_root_decoy("tsc", (ws,)) is True
    assert has_cwd_or_root_decoy("go", (ws,)) is True
    assert has_cwd_or_root_decoy("ruff", (ws,)) is False

    # Act / Assert 3: static_analysis_adapter e smoke_probe_adapter falham fechado sem disparar run_silent real.
    triggered: list[list[str]] = []

    def _forbid_run_silent(argv: list[str], **_kw: Any) -> Any:
        triggered.append(list(argv))
        raise AssertionError(f"run_silent não deveria ser chamado para decoy: {argv}")

    monkeypatch.setattr(static_analysis_adapter, "run_silent", _forbid_run_silent)
    monkeypatch.setattr(smoke_probe_adapter, "run_silent", _forbid_run_silent)

    for stack_id, tool_name in (("go", "go"), ("python", "mypy"), ("node", "tsc")):
        st_res = run_repo_static_checks(ws, stack_id, available_tools={tool_name})
        assert st_res["ok"] is False and "decoy" in st_res["error"].lower(), (stack_id, st_res)

    sm_res = execute_isolated_smoke_probe(ws, cmd_override="go version")
    assert sm_res["ok"] is False and sm_res["executed"] is False and "decoy" in sm_res["error"].lower(), sm_res
    assert triggered == []

    # Non-clobber: arquivos decoys permanecem intactos.
    assert decoy_mypy.read_text(encoding="utf-8") == "decoy-mypy"
    assert decoy_tsc.read_text(encoding="utf-8") == "decoy-tsc"
    assert decoy_go.read_text(encoding="utf-8") == "decoy-go"
