# Role: adapter
"""Regressões R15 da Spec 0024: prefixo Python, _strip_py_init_e citado, paridade Node/suite-cli, Cargo e alias órfão."""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from suite.adapters import verify_command_adapter
from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter
from suite.adapters.smoke_probe_adapter import execute_isolated_smoke_probe
from suite.adapters.verify_command_adapter import resolve_project_smoke_command
from suite.policies.agent_gate_policy import is_safe_readonly_command
from suite.policies.smoke_execution_policy import validate_smoke_cmd_tokens


def _quote_for_cmd(tokens: list[str]) -> str:
    return " ".join(f"'{t}'" if '"' in t else t for t in tokens)


def test_r15_blq1_python_executable_prefix_strict() -> None:
    # Arrange: UNC/relativos/drive-relative bloqueados vs bare e absolutos canônicos aceitos.
    blocked = (
        r"\\attacker.com\share\python.exe -m pytest",
        "//attacker.com/share/python.exe -m suite.controllers.suite_cli status",
        r"\\attacker.com\share\python.exe tools/dev.py check",
        "evil/python.exe -m pytest",
        "./python.exe -m suite.controllers.suite_cli status",
        "sub/python3 tools/dev.py check",
        "C:sub/python.exe -m pytest",
        "C:python.exe -m pytest",
    )
    allowed = (
        "python -m pytest -q",
        "python3 tools/dev.py check",
        "py tools/dev.py doctor",
        r"C:\Python314\python.exe -m pytest -q",
        r'"C:\Program Files\Python312\python.exe" -m pytest -q',
        "/usr/bin/python3 -m pytest -q",
    )

    # Act / Assert: somente nome nu ou absoluto canônico (nunca UNC/relativo/drive-relative) passa.
    for cmd in blocked:
        assert is_safe_readonly_command(cmd) is False, cmd
    for cmd in allowed:
        assert is_safe_readonly_command(cmd) is True, cmd


def test_r15_med2_strip_py_init_e_with_quoted_executable() -> None:
    # Arrange: -E de inicialização antes do script é permitido; -E após o script segue bloqueado.
    allowed_cmd = r'"C:\Program Files\Python312\python.exe" -E src/suite/controllers/suite_cli.py status'
    blocked_cmd = r'"C:\Program Files\Python312\python.exe" -E src/suite/controllers/suite_cli.py status -E'

    # Act / Assert: alinhamento de índice em _strip_py_init_e preserva executável citado com espaço.
    assert is_safe_readonly_command(allowed_cmd) is True
    assert is_safe_readonly_command(blocked_cmd) is False


def test_r15_med1_cross_layer_node_and_suite_cli_parity(tmp_path: Path) -> None:
    # Arrange: workspace isolado com script legítimo a..b.js, bin/cli.js e project.db para meta.smoke_cmd.
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "cli.js").write_text("console.log('cli');\n", encoding="utf-8")
    good_js = tmp_path / "a..b.js"
    good_js.write_text("console.log('ok');\n", encoding="utf-8")
    calls: list[list[str]] = []

    def rec(argv: list[str], *, cwd: Path, env: dict[str, str], timeout: float) -> Any:
        calls.append(list(argv))
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    blocked = (
        ["node", 'bad"app.js'],
        ["node", "bin/cli.js", "../../outside"],
        ["node", "bin/cli.js", "/etc/passwd"],
        ["node", "bin/cli.js", "--config=../../outside"],
        ["node", "bin/cli.js", 'bad"arg'],
        ["suite-cli", "doctor", "--workspace", "../../outside"],
        ["suite-cli", "check-gates", "--file-path", "/etc/passwd"],
        ["python", "-m", "suite.controllers.suite_cli", "doctor", "--workspace=../../outside"],
        ["suite-cli", "status", 'bad"arg'],
    )

    # Act / Assert: bloqueio consistente nas 4 camadas (policy, agent_gate, project_meta e smoke_probe_adapter).
    sql_set = "INSERT OR REPLACE INTO project_meta (key, value, updated_at) VALUES ('smoke_cmd', ?, '2026-12-15T00:00:00Z');"
    with closing(ProjectDbCoreAdapter.connect_rw(tmp_path)) as conn:
        for toks in blocked:
            ok, reason = validate_smoke_cmd_tokens(toks)
            assert ok is False and len(reason) > 0, toks
            cmd_str = _quote_for_cmd(toks)
            assert is_safe_readonly_command(f'bin/suite-cli smoke-probe --cmd "{cmd_str}"') is False, toks
            conn.execute(sql_set, (cmd_str,))
            conn.commit()
            meta_toks, meta_err = resolve_project_smoke_command(tmp_path)
            assert meta_toks is None and meta_err is not None, toks
            res = execute_isolated_smoke_probe(tmp_path, cmd_override=cmd_str, runner=rec)
            assert res["ok"] is False and res["executed"] is False and len(res["error"]) > 0, toks
        # Controle positivo: 'a..b.js' (pontos internos, sem segmento '..') aceito e executável + integridade SQLite.
        assert validate_smoke_cmd_tokens(["node", "a..b.js"]) == (True, "")
        assert is_safe_readonly_command('bin/suite-cli smoke-probe --cmd "node a..b.js"') is True
        conn.execute(sql_set, ("node a..b.js",))
        conn.commit()
    assert ProjectDbCoreAdapter.check_integrity(tmp_path)["ok"] is True
    assert resolve_project_smoke_command(tmp_path) == (["node", "a..b.js"], None)
    ok_res = execute_isolated_smoke_probe(tmp_path, runner=rec)
    assert ok_res["ok"] is True and ok_res["executed"] is True and len(calls) == 1
    assert Path(calls[0][1]) == good_js.resolve() and good_js.read_text(encoding="utf-8") == "console.log('ok');\n"


def test_r15_cargo_manifest_auto_injection_and_no_orphan_alias(tmp_path: Path) -> None:
    # Arrange: projeto Rust mínimo (Cargo.toml + Cargo.lock) e runner em memória.
    manifest = tmp_path / "Cargo.toml"
    lockfile = tmp_path / "Cargo.lock"
    manifest.write_text('[package]\nname = "demo"\nversion = "0.1.0"\n', encoding="utf-8")
    lockfile.write_text("# lock\n", encoding="utf-8")
    calls: list[tuple[list[str], Path]] = []

    def rec(argv: list[str], *, cwd: Path, env: dict[str, str], timeout: float) -> Any:
        calls.append((list(argv), Path(cwd)))
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    # Act: cargo check sem --manifest-path injeta; com --manifest-path não duplica.
    res_auto = execute_isolated_smoke_probe(tmp_path, cmd_override="cargo check --locked", runner=rec)
    res_explicit = execute_isolated_smoke_probe(tmp_path, cmd_override="cargo check --manifest-path Cargo.toml --locked", runner=rec)

    # Assert: injeção canônica sem duplicação, --target-dir isolado, non-clobber e zero alias privado órfão.
    assert res_auto["ok"] is True and res_auto["executed"] is True
    assert res_explicit["ok"] is True and res_explicit["executed"] is True and len(calls) == 2
    argv_auto, iso_auto = calls[0]
    argv_exp, iso_exp = calls[1]
    assert argv_auto[1:4] == ["check", "--manifest-path", str(manifest.resolve())]
    assert "--locked" in argv_auto and argv_auto[-2:] == ["--target-dir", str(iso_auto.resolve() / "target")]
    assert argv_exp.count("--manifest-path") == 1 and str(manifest.resolve()) in argv_exp
    assert argv_exp[-2:] == ["--target-dir", str(iso_exp.resolve() / "target")]
    assert manifest.read_text(encoding="utf-8").startswith("[package]") and lockfile.read_text(encoding="utf-8") == "# lock\n"
    assert not hasattr(verify_command_adapter, "_which_without_cwd")
    assert callable(verify_command_adapter.which_without_cwd)
