# Role: adapter
"""Regressões R18 da Spec 0024: traversal '..' espaçado cross-layer, separador '--' em npx vitest e pytest -r/flags."""

from __future__ import annotations
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any
import pytest
from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter
from suite.adapters.smoke_probe_adapter import _KNOWN_VALUE_FLAGS, _resolve_workspace_tokens, execute_isolated_smoke_probe
from suite.adapters.verify_command_adapter import resolve_project_smoke_command
from suite.policies.agent_gate_policy import is_safe_readonly_command
from suite.policies.smoke_execution_policy import tokenize_smoke_cmd, validate_smoke_cmd_tokens


def _make_runner() -> tuple[list[list[str]], Any]:
    calls: list[list[str]] = []
    def _rec(argv: list[str], *, cwd: Path, env: dict[str, str], timeout: float) -> Any:
        calls.append(list(argv))
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")
    return calls, _rec


def test_r18_1_padded_dotdot_traversal_blocked_cross_layer(tmp_path: Path) -> None:
    # Arrange: workspace isolado com app.py, bin/cli.js, a..b.js, linha irmã non-clobber e runner in-process.
    app_py, good_js, iso_dir = tmp_path / "app.py", tmp_path / "a..b.js", tmp_path / "_iso"
    (tmp_path / "bin").mkdir(); iso_dir.mkdir()
    app_py.write_text("print('ok')\n", encoding="utf-8"); good_js.write_text("console.log('ok');\n", encoding="utf-8")
    (tmp_path / "bin" / "cli.js").write_text("console.log('cli');\n", encoding="utf-8")
    calls, rec = _make_runner()
    blocked_smoke = (
        'python app.py "--config= ../outside.json"', 'node bin/cli.js "--config= ../outside.json"',
        'python app.py "--out=sub/.. "', 'python app.py "--config=a/ .. /b"', r'python app.py "--config=a\ .. \b"',
    )
    blocked_ro = ('go test "a/ .. /b"', 'dotnet test "a/.. /b"', r'dotnet test "a\.. \b"')
    sql_set = "INSERT OR REPLACE INTO project_meta (key, value, updated_at) VALUES (?, ?, '2026-12-15T00:00:00Z');"

    # Act / Assert (negativos): bloqueio nas 3 camadas + project_meta + _resolve_workspace_tokens sem acionar runner.
    with closing(ProjectDbCoreAdapter.connect_rw(tmp_path)) as conn:
        conn.execute(sql_set, ("sibling_key", "intact")); conn.commit()
        for cmd in blocked_smoke:
            toks = tokenize_smoke_cmd(cmd)
            assert toks is not None, cmd
            ok, reason = validate_smoke_cmd_tokens(toks)
            assert ok is False and len(reason) > 0, cmd
            assert is_safe_readonly_command(f"bin/suite-cli smoke-probe --cmd '{cmd}'") is False, cmd
            conn.execute(sql_set, ("smoke_cmd", cmd)); conn.commit()
            meta_toks, meta_err = resolve_project_smoke_command(tmp_path)
            assert meta_toks is None and meta_err is not None, cmd
            res = execute_isolated_smoke_probe(tmp_path, cmd_override=cmd, runner=rec)
            assert res["ok"] is False and res["executed"] is False and len(res["error"]) > 0, cmd
            with pytest.raises(ValueError):
                _resolve_workspace_tokens(toks, tmp_path, iso_dir)
        for ro_cmd in blocked_ro:
            assert is_safe_readonly_command(ro_cmd) is False, ro_cmd
        assert calls == []

        # Act / Assert (positivos + non-clobber): a..b.js e go test ./... seguem aceitos sem clobber em DB/arquivos.
        ok_cmd, ok_toks = "node a..b.js", ["node", "a..b.js"]
        assert validate_smoke_cmd_tokens(ok_toks) == (True, "")
        assert is_safe_readonly_command('bin/suite-cli smoke-probe --cmd "node a..b.js"') is True
        assert is_safe_readonly_command("go test ./...") is True
        conn.execute(sql_set, ("smoke_cmd", ok_cmd)); conn.commit()
        assert conn.execute("SELECT value FROM project_meta WHERE key = 'sibling_key'").fetchone()[0] == "intact"
    assert ProjectDbCoreAdapter.check_integrity(tmp_path)["ok"] is True
    assert resolve_project_smoke_command(tmp_path) == (ok_toks, None)
    assert Path(_resolve_workspace_tokens(ok_toks, tmp_path, iso_dir)[1]) == good_js.resolve()
    ok_res = execute_isolated_smoke_probe(tmp_path, runner=rec)
    assert ok_res["ok"] is True and ok_res["executed"] is True and len(calls) == 1
    assert Path(calls[0][1]) == good_js.resolve() and app_py.read_text(encoding="utf-8") == "print('ok')\n"


def test_r18_2_npx_vitest_double_dash_separator_hardening() -> None:
    # Arrange / Act / Assert: run/--run após '--' não satisfaz one-shot em npx vitest; controles positivos aceitos.
    for cmd in ("npx vitest -- --run", "npx vitest -- run", "npx vitest -- --run --silent"):
        assert is_safe_readonly_command(cmd) is False, cmd
    for cmd in ("npx vitest run", "npx vitest --run", "npx vitest run --reporter=verbose", "npx vitest run -- --silent", "npm test -- --run --silent"):
        assert is_safe_readonly_command(cmd) is True, cmd


def test_r18_3_pytest_bare_r_and_value_flags_cross_layer_parity(tmp_path: Path) -> None:
    # Arrange: arquivo pytest de controle, _iso e verificação de paridade '-r' ausente em _KNOWN_VALUE_FLAGS.
    test_a, iso_dir = tmp_path / "tests" / "test_a.py", tmp_path / "_iso"
    test_a.parent.mkdir(parents=True); iso_dir.mkdir()
    test_a.write_text("def test_ok(): assert 1 == 1\n", encoding="utf-8")
    calls, rec = _make_runner()
    assert "-r" not in _KNOWN_VALUE_FLAGS
    blocked = (
        "pytest -r tests/test_a.py", "pytest -r a tests/test_a.py", "pytest -k ../../outside",
        "pytest -k= @foo", 'pytest "-k= @foo"', "pytest -m /etc/passwd", "pytest --tb=/etc/passwd",
    )
    for cmd in blocked:
        toks = tokenize_smoke_cmd(cmd)
        assert toks is not None, cmd
        ok, reason = validate_smoke_cmd_tokens(toks)
        assert ok is False and len(reason) > 0, cmd
        assert is_safe_readonly_command(cmd) is False, cmd
        if '"' not in cmd:
            assert is_safe_readonly_command(f'bin/suite-cli smoke-probe --cmd "{cmd}"') is False, cmd
        res = execute_isolated_smoke_probe(tmp_path, cmd_override=cmd, runner=rec)
        assert res["ok"] is False and res["executed"] is False and len(res["error"]) > 0, cmd
        if toks[1] != "-r":
            with pytest.raises(ValueError):
                _resolve_workspace_tokens(toks, tmp_path, iso_dir)
    assert calls == []
    # Act / Assert (positivos + non-clobber): pytest -ra e -k expressão segura seguem aceitos nas 3 camadas.
    for cmd, exp_last in (("pytest -ra tests/test_a.py", str(test_a.resolve())), ('pytest -k "smoke and not slow"', "smoke and not slow")):
        toks = tokenize_smoke_cmd(cmd)
        assert toks is not None and validate_smoke_cmd_tokens(toks) == (True, ""), cmd
        assert is_safe_readonly_command(cmd) is True, cmd
        res = execute_isolated_smoke_probe(tmp_path, cmd_override=cmd, runner=rec)
        assert res["ok"] is True and res["executed"] is True and calls[-1][-1] == exp_last, cmd
    assert is_safe_readonly_command('bin/suite-cli smoke-probe --cmd "pytest -ra tests/test_a.py"') is True
    assert test_a.read_text(encoding="utf-8") == "def test_ok(): assert 1 == 1\n"
