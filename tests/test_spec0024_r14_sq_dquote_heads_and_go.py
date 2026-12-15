# Role: adapter
"""Regressões R14 da Spec 0024: '"' em single-quotes, paths canônicos, smoke-probe sem FP, go -C e cand.is_dir."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from suite.adapters.smoke_probe_adapter import execute_isolated_smoke_probe
from suite.policies.agent_gate_policy import is_safe_readonly_command, is_smoke_probe_command
from suite.policies.smoke_execution_policy import validate_smoke_cmd_tokens


def test_r14_blq1_single_quote_dquote_global_block_and_python_rest() -> None:
    # Arrange: '"' dentro de single-quotes em qualquer runner/flag vs JSON compacto de review-verdict + rest Python.
    blocked = (
        """go test -run 'TestA " -exec powershell"' ./...""",
        """rg 'foo " --pre=powershell"' src/""",
        """npx vitest -t 'foo " --config evil.ts"'""",
        """npx vitest -t 'foo " --outputFile pwn.json"'""",
        """git diff 'HEAD " --output=src/pwn.py"'""",
        """pytest -k 'foo " --log-file=src/pwn.py"'""",
        """dotnet test --filter 'Foo " -o pwn_dir"'""",
        r""".\bin\suite-cli.cmd smoke-probe --workspace . --cmd 'python app.py " --workspace ../../outside"'""",
        """bin/suite-cli review-verdict --workspace . --conv-id c1 --reviewer-role spec-reviewer --verdict APPROVED --evidence-json '{"a": "b"}'""",
        """bin/suite-cli review-verdict --workspace . --conv-id c1 --reviewer-role spec-reviewer --verdict APPROVED --summary '{"a":"b"}'""",
        """bin/suite-cli review-verdict --workspace . --conv-id c1 --reviewer-role spec-reviewer --verdict APPROVED --evidence-json '{"a":"b'""",
        """python src/suite/controllers/suite_cli.py review-verdict --workspace . --conv-id c1 --reviewer-role spec-reviewer --verdict APPROVED --evidence-json '{"a":"b&c"}'""",
    )
    allowed = (
        """bin/suite-cli review-verdict --workspace . --conv-id c1 --reviewer-role spec-reviewer --verdict APPROVED """
        """--evidence-json '{"reachability":["a:1"],"orphans_checked":true}' --gaps-json '[]' """
        """--verifications-json '[{"kind":"criterion","target_id":"c1"}]'"""
    )
    py_blocked = (
        ["python", "app.py", "--workspace", "../../outside"],
        ["python", "app.py", "--workspace=../../outside"],
        ["python", "app.py", 'bad"arg'],
        ["python", "app.py", "bad'arg"],
        ["python", 'bad"app.py'],
    )

    # Act / Assert: bloqueio global de '"' em '...' mantendo exceção JSON compacta e bloqueio de '..'/aspas em Python.
    for cmd in blocked:
        assert is_safe_readonly_command(cmd) is False, cmd
    assert is_safe_readonly_command(allowed) is True
    for toks in py_blocked:
        assert validate_smoke_cmd_tokens(toks)[0] is False, toks
    assert validate_smoke_cmd_tokens(["python", "app.py", "--workspace", "."]) == (True, "")


def test_r14_blq2_canonical_paths_in_suite_or_python_head() -> None:
    # Arrange: caminhos decoy/traversal para suite-cli/suite_cli.py/dev.py vs caminhos canônicos permitidos.
    blocked = (
        "python ../outside/suite_cli.py status",
        "python C:/attacker/suite_cli.py status",
        "python evil/suite_cli.py status",
        "python ../../outside/tools/dev.py check",
        "python C:/attacker/tools/dev.py doctor",
        "../evil/suite-cli.cmd status",
        "C:/attacker/suite-cli status",
        "evil/suite-cli status",
        "C:/plugins/suite/../evil/bin/suite-cli.cmd status",
        "python C:/plugins/suite/../evil/src/suite/controllers/suite_cli.py status",
        "//evil/share/bin/suite-cli status",
    )
    allowed = (
        "bin/suite-cli status",
        "./bin/suite-cli.cmd status",
        "python src/suite/controllers/suite_cli.py status",
        "python tools/dev.py check",
        "python ./tools/dev.py doctor",
        "C:/plugins/suite/bin/suite-cli.cmd status",
        "python C:/plugins/suite/src/suite/controllers/suite_cli.py status",
    )

    # Act / Assert: somente caminhos canônicos ou absolutos com sufixo canônico sem '..' são aceitos.
    for cmd in blocked:
        assert is_safe_readonly_command(cmd) is False, cmd
    for cmd in allowed:
        assert is_safe_readonly_command(cmd) is True, cmd


def test_r14_med1_is_smoke_probe_command_no_false_positives() -> None:
    # Arrange: comandos que apenas citam "smoke-probe" em argumentos vs invocações reais (inclusive segmentadas).
    non_probes = (
        'rg "smoke-probe" src/',
        'git log --grep "smoke-probe"',
        "bin/suite-cli status",
        "python -m suite.controllers.suite_cli status",
        "python other.py smoke-probe",
        "PYTHONPATH=src",
        "",
    )
    probes = (
        "bin/suite-cli smoke-probe --workspace .",
        '''bin/suite-cli smoke"-"probe --cmd "python app.py"''',
        '''py -3 src/suite/controllers/suite_cli.py smoke"-"probe --cmd "python -m pytest"''',
        """python -W ignore src/suite/controllers/suite_cli.py smoke'-'probe --workspace .""",
        "PYTHONPATH=src python -m suite.controllers.suite_cli smoke-probe --workspace .",
    )

    # Act / Assert: sem falsos-positivos em rg/git/status e detecção integral de smoke-probe (mesmo segmentado).
    for cmd in non_probes:
        assert is_smoke_probe_command(cmd) is False, cmd
    for cmd in probes:
        assert is_smoke_probe_command(cmd) is True, cmd


def test_r14_med2_go_build_c_first_and_auto_injection(tmp_path: Path) -> None:
    # Arrange: runner em memória para capturar argv/cwd de go build sem invocar subprocesso.
    calls: list[tuple[list[str], Path]] = []

    def rec(argv: list[str], *, cwd: Path, env: dict[str, str], timeout: float) -> Any:
        calls.append((list(argv), Path(cwd)))
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    # Act / Assert: -C fora da 1ª posição é bloqueado; quando omitido, -C e -o são injetados nas posições canônicas.
    assert validate_smoke_cmd_tokens(["go", "build", "-v", "-C", ".", "./..."])[0] is False
    assert validate_smoke_cmd_tokens(["go", "build", "-C", ".", "./..."]) == (True, "")
    bad = execute_isolated_smoke_probe(tmp_path, cmd_override="go build -v -C . ./...", runner=rec)
    assert bad["ok"] is False and bad["executed"] is False and calls == []

    res = execute_isolated_smoke_probe(tmp_path, cmd_override="go build ./...", runner=rec)
    assert res["ok"] is True and res["executed"] is True and len(calls) == 1
    argv, iso_cwd = calls[0]
    assert argv[2:4] == ["-C", str(tmp_path.resolve())]
    assert argv[4] == "-o" and Path(argv[5]) == iso_cwd.resolve() / "smoke_out" and argv[6] == "./..."

    calls.clear()
    res_c = execute_isolated_smoke_probe(tmp_path, cmd_override="go build -C . ./...", runner=rec)
    assert res_c["ok"] is True and len(calls) == 1
    assert calls[0][0][2:4] == ["-C", str(tmp_path.resolve())] and calls[0][0][4] == "-o" and calls[0][0][6] == "./..."


def test_r14_med3_dir_rejection_restricted_to_allow_resolve_file(tmp_path: Path) -> None:
    # Arrange: pasta 'project/' + script dummy suite_cli.py no workspace isolado.
    (tmp_path / "project").mkdir()
    cli_py = tmp_path / "src" / "suite" / "controllers" / "suite_cli.py"
    cli_py.parent.mkdir(parents=True)
    cli_py.write_text("# Role: controller\n", encoding="utf-8")
    calls: list[list[str]] = []

    def rec(argv: list[str], *, cwd: Path, env: dict[str, str], timeout: float) -> Any:
        calls.append(list(argv))
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    # Act: subcomando 'project' após suite_cli.py passa; alvos de arquivo/pytest rejeitam diretório.
    ok_res = execute_isolated_smoke_probe(tmp_path, cmd_override="python src/suite/controllers/suite_cli.py project query --workspace .", runner=rec)
    bad_pytest = execute_isolated_smoke_probe(tmp_path, cmd_override="pytest project", runner=rec)
    bad_py = execute_isolated_smoke_probe(tmp_path, cmd_override="python project", runner=rec)

    # Assert: subcomando não é bloqueado por homônimo diretório; pytest/python entry continuam fail-closed; non-clobber.
    assert ok_res["ok"] is True and ok_res["executed"] is True and len(calls) == 1
    assert Path(calls[0][1]) == cli_py.resolve() and calls[0][2:6] == ["project", "query", "--workspace", str(tmp_path.resolve())]
    assert bad_pytest["ok"] is False and bad_pytest["executed"] is False and "diretório" in bad_pytest["error"]
    assert bad_py["ok"] is False and bad_py["executed"] is False and "diretório" in bad_py["error"]
    assert len(calls) == 1 and (tmp_path / "project").is_dir()
