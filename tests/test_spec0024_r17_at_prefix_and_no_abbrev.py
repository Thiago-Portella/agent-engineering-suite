# Role: adapter
"""Regressões R17 da Spec 0024: bloqueio cross-layer do prefixo '@' e allow_abbrev=False recursivo na CLI."""

from __future__ import annotations

import argparse
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter
from suite.adapters.smoke_probe_adapter import _resolve_workspace_tokens, execute_isolated_smoke_probe
from suite.adapters.verify_command_adapter import resolve_project_smoke_command
from suite.controllers import suite_cli
from suite.policies.agent_gate_policy import is_safe_readonly_command
from suite.policies.smoke_execution_policy import tokenize_smoke_cmd, validate_smoke_cmd_tokens


def _collect_parsers(parser: argparse.ArgumentParser, prefix: str = "suite-cli") -> dict[str, argparse.ArgumentParser]:
    found: dict[str, argparse.ArgumentParser] = {prefix: parser}
    for action in getattr(parser, "_actions", ()):
        if isinstance(action, argparse._SubParsersAction):
            for name, subparser in action.choices.items():
                found.update(_collect_parsers(subparser, f"{prefix} {name}"))
    return found


def test_r17_1_at_prefix_blocked_cross_layer_and_controls_preserved(tmp_path: Path) -> None:
    # Arrange: workspace isolado com app.py, linha irmã non-clobber em project_meta e runner em memória.
    app_py, iso_dir, calls = tmp_path / "app.py", tmp_path / "_iso", []
    app_py.write_text("print('ok')\n", encoding="utf-8")
    iso_dir.mkdir()

    def rec(argv: list[str], *, cwd: Path, env: dict[str, str], timeout: float) -> Any:
        calls.append(list(argv))
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    blocked_cmds = (
        "suite-cli project query --params-json @../outside.json",
        "suite-cli project query --params-json=@../outside.json",
        "suite-cli code-intel --focus-paths @/etc/passwd",
        r"suite-cli code-intel --focus-paths=@\Windows\win.ini",
        "nvgt -c @../evil.nvgt", "python @../evil.py", "node @../evil.js", "pytest @../evil.py",
        "python app.py --params-json=@local.json", "python app.py --foo@bar=1",
    )
    sql_set = "INSERT OR REPLACE INTO project_meta (key, value, updated_at) VALUES (?, ?, '2026-12-15T00:00:00Z');"

    # Act / Assert (negativos): paridade cross-layer nas 4 camadas sem disparar o runner nem mutar irmãos.
    with closing(ProjectDbCoreAdapter.connect_rw(tmp_path)) as conn:
        conn.execute(sql_set, ("sibling_key", "intact"))
        conn.commit()
        for cmd in blocked_cmds:
            toks = tokenize_smoke_cmd(cmd)
            assert toks is not None, cmd
            ok, reason = validate_smoke_cmd_tokens(toks)
            assert ok is False and len(reason) > 0, cmd
            assert is_safe_readonly_command(f'bin/suite-cli smoke-probe --cmd "{cmd}"') is False, cmd
            conn.execute(sql_set, ("smoke_cmd", cmd))
            conn.commit()
            meta_toks, meta_err = resolve_project_smoke_command(tmp_path)
            assert meta_toks is None and meta_err is not None, cmd
            res = execute_isolated_smoke_probe(tmp_path, cmd_override=cmd, runner=rec)
            assert res["ok"] is False and res["executed"] is False and len(res["error"]) > 0, cmd
            with pytest.raises(ValueError):
                _resolve_workspace_tokens(toks, tmp_path, iso_dir)
        assert calls == []
        assert is_safe_readonly_command("cargo test --package @../outside") is False
        assert is_safe_readonly_command("go test -run @evil") is False

        # Act / Assert (positivos + non-clobber): b64: em suite-cli e '@' não-inicial em python seguem aceitos.
        assert is_safe_readonly_command("suite-cli project query --params-json b64:W10") is True
        ok_cmd, ok_toks = "python app.py --user=alice@example.com", ["python", "app.py", "--user=alice@example.com"]
        assert validate_smoke_cmd_tokens(ok_toks) == (True, "")
        assert is_safe_readonly_command(f'bin/suite-cli smoke-probe --cmd "{ok_cmd}"') is True
        conn.execute(sql_set, ("smoke_cmd", ok_cmd))
        conn.commit()
        assert conn.execute("SELECT value FROM project_meta WHERE key = 'sibling_key'").fetchone()[0] == "intact"
    assert ProjectDbCoreAdapter.check_integrity(tmp_path)["ok"] is True
    assert resolve_project_smoke_command(tmp_path) == (ok_toks, None)
    ok_res = execute_isolated_smoke_probe(tmp_path, runner=rec)
    assert ok_res["ok"] is True and ok_res["executed"] is True and len(calls) == 1
    assert Path(calls[0][1]) == app_py.resolve() and calls[0][2] == "--user=alice@example.com"
    assert app_py.read_text(encoding="utf-8") == "print('ok')\n"


def test_r17_2_cli_allow_abbrev_false_recursive_and_rejects_prefixes() -> None:
    # Arrange: coleta recursiva de toda a árvore de parsers em suite_cli._build_parser().
    root = suite_cli._build_parser()
    parsers = _collect_parsers(root)
    expected_nodes = (
        "suite-cli", "suite-cli doctor", "suite-cli project query", "suite-cli code-intel",
        "suite-cli review-verdict", "suite-cli smoke-probe", "suite-cli checkpoint save",
        "suite-cli checkpoint list", "suite-cli checkpoint rewind", "suite-cli checkpoint worktree-ensure",
        "suite-cli checkpoint worktree-list", "suite-cli checkpoint worktree-remove",
    )
    abbrev_argvs = (
        ["doctor", "--work", "sub"], ["project", "query", "--w", ".", "--s", "SELECT"],
        ["project", "query", "--work", ".", "--sql", "SELECT 1"], ["code-intel", "--work", "."],
        ["review-verdict", "--work", ".", "--conv-id", "c1", "--reviewer-role", "spec-reviewer", "--verdict", "APPROVED"],
        ["smoke-probe", "--cm", "python app.py"], ["checkpoint", "list", "--work", "."],
    )

    # Act / Assert: 100% dos parsers com allow_abbrev=False, abreviações falham com exit 2 e flags exatas passam.
    assert len(parsers) >= 45
    assert all(node in parsers for node in expected_nodes)
    assert [name for name, p in parsers.items() if p.allow_abbrev is not False] == []
    for argv in abbrev_argvs:
        with pytest.raises(SystemExit) as exc_info:
            root.parse_args(argv)
        assert exc_info.value.code == 2, argv
    parsed_q = root.parse_args(["project", "query", "--workspace", ".", "--sql", "SELECT 1", "--params-json", "b64:W10"])
    parsed_s = root.parse_args(["smoke-probe", "--cmd", "python app.py"])
    assert parsed_q.params_json == "b64:W10"
    assert parsed_s.smoke_cmd == "python app.py"
