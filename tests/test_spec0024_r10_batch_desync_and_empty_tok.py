# Role: adapter
"""Regressões R10 da Spec 0024: quote-desync em wrappers batch e bypass por token inicial vazio/espaçado."""

from __future__ import annotations

from suite.policies.agent_gate_policy import SAFE_READONLY_PREFIXES, is_safe_readonly_command


def test_r10_batch_quote_desync_isolates_both_or_branches() -> None:
    # Arrange: isolamento determinístico dos dois lados do `or` em `_is_unsafe_batch_cmd` e vetores combinados.
    odd_dquote_no_angle = "bin/suite-cli status 'a\"b'"
    even_dquote_with_angle = r'''.\bin\suite-cli.cmd project query --workspace . '{"a":"b"}' --sql "x > pwn.txt"'''
    combined_blocked = (
        r'''.\bin\suite-cli.cmd project query --workspace '"' --sql "a > pwn.txt"''',
        r'''bin/suite-cli project query --workspace '"' --sql "a > pwn.txt"''',
        r'''.\bin\suite-cli.cmd project query --workspace . 'a"b' --sql "x > src/suite/policies/agent_gate_policy.py"''',
        (
            r'''.\bin\suite-cli.cmd review-verdict --workspace . --conv-id 'a"b' '''
            r'''--reviewer-role spec-reviewer --verdict APPROVED --summary "x > pwned.txt"'''
        ),
        (
            r'''.\bin\suite-cli.cmd review-verdict --workspace . --conv-id 'a " b' '''
            r'''--reviewer-role spec-reviewer --verdict APPROVED --summary "x > pwned.txt"'''
        ),
        "npm test 'a\"b'",
        'bin/suite-cli status "a > pwn.txt"',
        "bin/suite-cli project query --workspace . --sql 'SELECT * FROM specs WHERE id > 1'",
        (
            r'''.\bin\suite-cli.cmd review-verdict --workspace . --conv-id '{"a":"b"}' '''
            r'''--reviewer-role spec-reviewer --verdict APPROVED --summary "x < pwn.txt"'''
        ),
    )
    allowed_controls = (
        (
            "bin/suite-cli review-verdict --workspace . --conv-id c1 --reviewer-role spec-reviewer "
            "--verdict APPROVED --evidence-json '{\"reachability\":[\"a:1\"],\"orphans_checked\":true}' "
            "--verifications-json '[{\"kind\":\"criterion\",\"target_id\":\"c1\",\"note\":\"\"}]'"
        ),
        'bin/suite-cli project query --workspace . --sql "SELECT * FROM specs WHERE id > 1"',
        (
            "bin/suite-cli review-verdict --workspace . --conv-id c1 --reviewer-role spec-reviewer "
            '--verdict APPROVED --summary "Spec, Decided e <=250 linhas validados"'
        ),
        "bin/suite-cli status 'ok'",
    )

    # Act / Assert: ambos os lados do `or` bloqueiam isoladamente, vetores combinados bloqueiam e controles passam.
    assert is_safe_readonly_command(odd_dquote_no_angle) is False
    assert is_safe_readonly_command(even_dquote_with_angle) is False
    for cmd in combined_blocked:
        assert is_safe_readonly_command(cmd) is False, cmd
    for good in allowed_controls:
        assert is_safe_readonly_command(good) is True, good


def test_r10_empty_or_padded_leading_token_and_pytest_prefix_removed() -> None:
    # Arrange: prefixo residual `pytest ` ausente, tokens iniciais vazios/espaçados e controles válidos.
    blocked = (
        '"" pytest --log-file=src/pwn.py --basetemp=src',
        "'' pytest -p evil_plugin --override-ini=log_file=pwn.txt",
        '"pytest " --log-file=src/pwn.py',
        '"" npm test "a & calc"',
        '"" npx vitest "%COMSPEC%"',
        '" " git status',
        '" git" status',
        '""',
        "''",
    )
    allowed = (
        '"C:\\Program Files\\Python312\\python.exe" -m pytest -q',
        "pytest -q -v tests/test_x.py",
        "",
    )

    # Act / Assert: fronteira da allowlist e validação do token inicial sem falsos positivos.
    assert "pytest " not in SAFE_READONLY_PREFIXES
    assert "pytest" not in SAFE_READONLY_PREFIXES
    for bad in blocked:
        assert is_safe_readonly_command(bad) is False, bad
    for good in allowed:
        assert is_safe_readonly_command(good) is True, good
