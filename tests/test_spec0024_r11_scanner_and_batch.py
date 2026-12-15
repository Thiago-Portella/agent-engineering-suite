# Role: adapter
"""Regressões R11 da Spec 0024: scanner de passe único, batch plano, fronteira de prefixo, pytest paths e mutante L151."""

from __future__ import annotations

import re
from pathlib import Path

from suite.policies.agent_gate_policy import is_safe_readonly_command
from suite.policies.smoke_execution_policy import validate_pytest_readonly_args, validate_smoke_cmd_tokens

_REPO_ROOT = Path(__file__).resolve().parents[1]


def test_r11_single_pass_scanner_blocks_quote_desync_and_allows_controls() -> None:
    # Arrange: vetores de quote-desync/mid-token/flag-eq inseguro e controles legítimos.
    blocked = (
        """Get-ChildItem -Path:" " ; [IO.File]::WriteAllText('pwn.txt','hi') # " x\"""",
        """Get-ChildItem -Path:' ' ; [IO.File]::WriteAllText("pwn.txt","hi") # ' x'""",
        """git status x" " ; git clean -fdx # " x\"""",
        """python -B src/suite/controllers/suite_cli.py status x" " ; git clean -fdx # " x\"""",
        'git status "a"b',
        (
            "python -B src/suite/controllers/suite_cli.py review-verdict --workspace . --conv-id c1 "
            '--reviewer-role spec-reviewer --verdict APPROVED --summary="a; Set-Content pwn.txt hi #"'
        ),
        'git status "unclosed',
    )
    allowed = (
        'pytest --tb="short" -q',
        (
            "bin/suite-cli review-verdict --workspace . --conv-id c1 --reviewer-role spec-reviewer "
            "--verdict APPROVED --evidence-json '{\"reachability\":[\"a:1\"]}'"
        ),
        'bin/suite-cli project query --workspace . --sql "SELECT count(*) FROM specs WHERE id > 1"',
    )

    # Act / Assert: scanner de passe único bloqueia desync fail-closed e mantém controles válidos.
    for cmd in blocked:
        assert is_safe_readonly_command(cmd) is False, cmd
    for cmd in allowed:
        assert is_safe_readonly_command(cmd) is True, cmd


def test_r11_batch_spaceless_parens_and_flat_suite_cli_cmd() -> None:
    # Arrange: parênteses batch sem espaço, aspas vazias em .cmd e controles válidos com espaço/sem parênteses.
    blocked = (
        r".\bin\suite-cli.cmd status 'x)else(mkdir,pwned_dir'",
        r'.\bin\suite-cli.cmd status "x)else(mkdir,pwned_dir"',
        r'.\bin\suite-cli.cmd status "a)b"',
        r'.\bin\suite-cli.cmd status "a(b"',
        r'.\bin\suite-cli.cmd status ""',
    )
    allowed = (
        r'.\bin\suite-cli.cmd review-verdict --summary "ok (check)"',
        r'.\bin\suite-cli.cmd status "ok"',
    )

    # Act / Assert 1: política batch rejeita parênteses sem espaço e literais vazios "" sem quebrar controles.
    for cmd in blocked:
        assert is_safe_readonly_command(cmd) is False, cmd
    for cmd in allowed:
        assert is_safe_readonly_command(cmd) is True, cmd

    # Act / Assert 2 (estrutural): nenhum `%*` em bin/suite-cli.cmd reside dentro de bloco parentetizado `if ... (`.
    cmd_path = _REPO_ROOT / "bin" / "suite-cli.cmd"
    lines = cmd_path.read_text(encoding="utf-8").splitlines()
    depth, star_lines = 0, 0
    for lineno, line in enumerate(lines, start=1):
        unquoted = re.sub(r'"[^"]*"', "", line)
        if "%*" in line:
            star_lines += 1
            assert depth == 0, f"bin/suite-cli.cmd:{lineno} tem %* dentro de bloco parentetizado (depth={depth})"
            assert "(" not in unquoted and ")" not in unquoted, f"bin/suite-cli.cmd:{lineno} combina %* com parênteses"
        for ch in unquoted:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                assert depth >= 0, f"bin/suite-cli.cmd:{lineno} desbalanceado"
    assert star_lines >= 3 and depth == 0


def test_r11_readonly_prefix_word_boundary() -> None:
    # Arrange: colisão de prefixo sem fronteira de palavra vs comandos exatos/com argumentos.
    blocked = (
        "dir_evil",
        "lsfoo",
        "git diff-index HEAD",
        "npm test-evil",
        "npx vitest-evil",
    )
    allowed = (
        "dir",
        "ls",
        "git diff",
        "git status",
        "git diff HEAD",
    )

    # Act / Assert
    for cmd in blocked:
        assert is_safe_readonly_command(cmd) is False, cmd
    for cmd in allowed:
        assert is_safe_readonly_command(cmd) is True, cmd


def test_r11_pytest_posix_abs_traversal_and_node_l151_mutant_killer() -> None:
    # Arrange: alvos pytest absolutos/traversal (bloqueados) e nodeids/nomes relativos válidos (aceitos).
    blocked_targets = (
        "/tmp/evil_test.py",
        r"\tmp\evil_test.py",
        "../outside/test_evil.py",
        "tests/../../outside/test_evil.py::test_pwn",
    )
    allowed_targets = (
        "tests/test_x.py::TestCls::test_ok",
        "tests/test_a..b.py",
        "tests/test_x.py::test_range[1..2]",
    )

    # Act / Assert 1: fronteira cross-layer em validate_pytest_readonly_args e is_safe_readonly_command.
    for target in blocked_targets:
        ok, reason = validate_pytest_readonly_args([target])
        assert ok is False and len(reason) > 0, target
        assert is_safe_readonly_command(f"pytest {target}") is False, target
    for target in allowed_targets:
        assert validate_pytest_readonly_args([target]) == (True, ""), target
        assert is_safe_readonly_command(f"pytest {target}") is True, target

    # Act / Assert 2: matador do mutante L151 em smoke_execution_policy._validate_node_smoke_args (idx + 1).
    ok_bad, reason_bad = validate_smoke_cmd_tokens(["node", "app.js", "--inspect", "extra"])
    assert ok_bad is False and len(reason_bad) > 0
    assert validate_smoke_cmd_tokens(["node", "app.js", "--help", "extra"]) == (True, "")
