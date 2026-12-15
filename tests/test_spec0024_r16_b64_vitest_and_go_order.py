# Role: adapter
"""Regressões R16 da Spec 0024: suporte b64:, hardening vitest/npm, flags com caminho colado e ordem go build."""

from __future__ import annotations

import base64
import json
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter
from suite.adapters.smoke_probe_adapter import _resolve_workspace_tokens, execute_isolated_smoke_probe
from suite.controllers import suite_cli
from suite.controllers.project_cli_controller import _MAX_B64_JSON_CHARS, _MAX_JSON_ARG_BYTES, parse_json_arg, parse_str_list_arg
from suite.policies.agent_gate_policy import is_safe_readonly_command
from suite.policies.smoke_execution_policy import validate_smoke_cmd_tokens


def _make_runner() -> tuple[list[tuple[list[str], Path]], Any]:
    calls: list[tuple[list[str], Path]] = []
    def _rec(argv: list[str], *, cwd: Path, env: dict[str, str], timeout: float) -> Any:
        calls.append((list(argv), Path(cwd)))
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")
    return calls, _rec


def test_r16_1_b64_json_arg_readonly_and_cli_e2e(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # Arrange: payload UTF-8 com espaços, aspas e </> cujo Base64 contém '+', '/' e padding '='.
    payload = {"msg": 'ação <tag> "q" \'s\' >>> ??? ✓', "items": ["a > b", "c < d"]}
    raw_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    std_b64, url_b64 = base64.b64encode(raw_bytes).decode("ascii"), base64.urlsafe_b64encode(raw_bytes).decode("ascii")
    assert "+" in std_b64 and "/" in std_b64 and std_b64.endswith("=")
    assert "-" in url_b64 and "_" in url_b64 and url_b64.endswith("=")
    url_nopad = url_b64.rstrip("=")

    # Act / Assert (positivos): padrão e URL-safe, com e sem '=', além de lista via parse_str_list_arg.
    for encoded in (std_b64, std_b64.rstrip("="), url_b64, url_nopad):
        assert parse_json_arg(f"b64:{encoded}", flag="--evidence-json", expected_type=dict) == payload
    list_b64 = base64.urlsafe_b64encode(b'["a", "b < c"]').decode("ascii").rstrip("=")
    assert parse_str_list_arg(f"b64:{list_b64}", flag="--vision-item-ids") == ["a", "b < c"]

    # Act / Assert (negativos/fronteira): vazio, >_MAX_B64_JSON_CHARS, >_MAX_JSON_ARG_BYTES, b64/utf8/json/tipo.
    assert ((_MAX_B64_JSON_CHARS // 4) * 3) == _MAX_JSON_ARG_BYTES + 1
    invalid_cases = (
        "b64:", "b64:" + "A" * (_MAX_B64_JSON_CHARS + 1), "b64:" + "A" * _MAX_B64_JSON_CHARS, "b64:@@@!", "b64:YQ=",
        "b64:" + base64.b64encode(b"\xff\xfe").decode("ascii"), "b64:" + base64.b64encode(b"{not-json").decode("ascii"),
        "b64:" + base64.b64encode(b"[1, 2]").decode("ascii"),
    )
    for bad_raw in invalid_cases:
        with pytest.raises(ValueError):
            parse_json_arg(bad_raw, flag="--evidence-json", expected_type=dict)

    # Act / Assert (sandbox read-only): .\bin\suite-cli.cmd e bin/suite-cli aceitam b64:<urlsafe_no_pad>.
    ver_b64 = base64.urlsafe_b64encode(b'[{"kind":"criterion","target_id":"0024-c1"}]').decode("ascii").rstrip("=")
    tail = f"review-verdict --workspace . --conv-id c1 --reviewer-role spec-reviewer --verdict APPROVED --evidence-json b64:{url_nopad} --verifications-json b64:{ver_b64}"
    assert is_safe_readonly_command(rf".\bin\suite-cli.cmd {tail}") is True
    assert is_safe_readonly_command(f"bin/suite-cli {tail}") is True

    # Act / Assert (E2E in-process via suite_cli.main + non-clobber SQLite + doc agents/spec-reviewer.md).
    with closing(ProjectDbCoreAdapter.connect_rw(tmp_path)) as conn:
        conn.execute("INSERT OR REPLACE INTO project_meta (key, value, updated_at) VALUES ('k_r16', ?, '2026-12-15T00:00:00Z');", ('ação <ok> "v"',))
        conn.execute("INSERT OR REPLACE INTO project_meta (key, value, updated_at) VALUES ('k_sib', 'intact', '2026-12-15T00:00:00Z');")
        conn.commit()
    params_b64 = base64.urlsafe_b64encode(b'["k_r16"]').decode("ascii").rstrip("=")
    rc_ok = suite_cli.main(["project", "query", "--workspace", str(tmp_path), "--sql", "SELECT key, value FROM project_meta WHERE key = ?", "--params-json", f"b64:{params_b64}"])
    out_ok = json.loads(capsys.readouterr().out)
    assert rc_ok == 0 and out_ok["ok"] is True and out_ok["rows"] == [{"key": "k_r16", "value": 'ação <ok> "v"'}]
    rc_err = suite_cli.main(["project", "query", "--workspace", str(tmp_path), "--sql", "SELECT 1", "--params-json", "b64:"])
    out_err = json.loads(capsys.readouterr().out)
    assert rc_err == 1 and out_err["ok"] is False and "vazio" in out_err["error"].lower()
    assert ProjectDbCoreAdapter.check_integrity(tmp_path)["ok"] is True
    with closing(ProjectDbCoreAdapter.connect_rw(tmp_path)) as conn:
        assert conn.execute("SELECT value FROM project_meta WHERE key = 'k_sib'").fetchone()[0] == "intact"
    spec_rev_doc = (Path(__file__).resolve().parents[1] / "agents" / "spec-reviewer.md").read_text(encoding="utf-8")
    assert "b64:" in spec_rev_doc and "--evidence-json" in spec_rev_doc and "--verifications-json" in spec_rev_doc


def test_r16_2_vitest_and_npm_test_readonly_hardening() -> None:
    # Arrange: modos interativos/mutáveis bloqueados vs one-shot somente-leitura aceitos.
    blocked = (
        "npx vitest", "npx vitest init", "npx vitest init browser", "npx vitest watch", "npx vitest dev",
        "npx vitest -t run", "npx vitest run init", "npx vitest run Watch",
        "npm test -- init browser", "npm test -- watch", "npm test -- dev", "npm test -- INIT",
    )
    allowed = ("npx vitest run", "npx vitest run --reporter=verbose", "npx vitest --run --silent", "npm test", "npm test -- --run --silent")
    # Act / Assert: exige one-shot em npx vitest e proíbe init/watch/dev em npx vitest e npm test.
    for cmd in blocked:
        assert is_safe_readonly_command(cmd) is False, cmd
    for cmd in allowed:
        assert is_safe_readonly_command(cmd) is True, cmd


def test_r16_3_cross_layer_attached_path_flags_parity(tmp_path: Path) -> None:
    # Arrange: workspace isolado com app.py, bin/cli.js, a..b.js e runner em memória.
    (tmp_path / "app.py").write_text("print('app')\n", encoding="utf-8")
    (tmp_path / "bin").mkdir()
    cli_js, good_js, iso_dir = tmp_path / "bin" / "cli.js", tmp_path / "a..b.js", tmp_path / "_iso"
    cli_js.write_text("console.log('cli');\n", encoding="utf-8")
    good_js.write_text("console.log('ok');\n", encoding="utf-8")
    iso_dir.mkdir()
    calls, rec = _make_runner()
    blocked = (
        ["python", "app.py", "-f../outside"], ["python", "app.py", "-f/etc/passwd"], ["python", "app.py", r"-f..\outside"],
        ["node", "bin/cli.js", "-f../outside"], ["suite-cli", "status", "-f../outside"], ["python", "app.py", "--foo/bar=1"],
    )
    allowed = (["node", "a..b.js"], ["node", "bin/cli.js", "--config=bin/cli.js"])
    # Act / Assert: paridade nas 3 camadas (policy, agent_gate, smoke_probe_adapter + _resolve_workspace_tokens).
    for toks in blocked:
        ok, reason, cmd_str = *validate_smoke_cmd_tokens(toks), " ".join(toks)
        assert ok is False and len(reason) > 0, toks
        assert is_safe_readonly_command(f'bin/suite-cli smoke-probe --cmd "{cmd_str}"') is False, toks
        res = execute_isolated_smoke_probe(tmp_path, cmd_override=cmd_str, runner=rec)
        assert res["ok"] is False and res["executed"] is False and len(res["error"]) > 0, toks
        with pytest.raises(ValueError):
            _resolve_workspace_tokens(toks, tmp_path, iso_dir)
    assert calls == []
    for toks in allowed:
        cmd_str = " ".join(toks)
        assert validate_smoke_cmd_tokens(toks) == (True, ""), toks
        assert is_safe_readonly_command(f'bin/suite-cli smoke-probe --cmd "{cmd_str}"') is True, toks
        res = execute_isolated_smoke_probe(tmp_path, cmd_override=cmd_str, runner=rec)
        assert res["ok"] is True and res["executed"] is True, toks
    assert len(calls) == 2 and Path(calls[0][0][1]) == good_js.resolve() and calls[1][0][2] == "--config=bin/cli.js"
    assert good_js.read_text(encoding="utf-8") == "console.log('ok');\n" and cli_js.read_text(encoding="utf-8") == "console.log('cli');\n"


def test_r16_4_go_build_post_package_flags_blocked(tmp_path: Path) -> None:
    # Arrange: estrutura Go mínima e runner em memória para policy, agent_gate e smoke_probe_adapter.
    (tmp_path / "cmd" / "app").mkdir(parents=True)
    go_mod, iso_dir = tmp_path / "go.mod", tmp_path / "_iso"
    go_mod.write_text("module demo\n\ngo 1.22\n", encoding="utf-8")
    iso_dir.mkdir()
    calls, rec = _make_runner()
    blocked = (["go", "build", "./cmd/app", "-o", "smoke_out"], ["go", "build", "./cmd/app", "-v"])
    allowed = (["go", "build", "-C", ".", "-o", "smoke_out", "./cmd/app"], ["go", "build", "./..."])
    # Act / Assert: flags pós-pacote bloqueadas em policy e adaptador; ordem canônica aceita sem mutar workspace.
    for toks in blocked:
        ok, reason, cmd_str = *validate_smoke_cmd_tokens(toks), " ".join(toks)
        assert ok is False and "após pacote" in reason, toks
        assert is_safe_readonly_command(f'bin/suite-cli smoke-probe --cmd "{cmd_str}"') is False, toks
        res = execute_isolated_smoke_probe(tmp_path, cmd_override=cmd_str, runner=rec)
        assert res["ok"] is False and res["executed"] is False and len(res["error"]) > 0, toks
        with pytest.raises(ValueError, match="após pacote"):
            _resolve_workspace_tokens(toks, tmp_path, iso_dir)
    assert calls == []
    for toks in allowed:
        cmd_str = " ".join(toks)
        assert validate_smoke_cmd_tokens(toks) == (True, ""), toks
        assert is_safe_readonly_command(f'bin/suite-cli smoke-probe --cmd "{cmd_str}"') is True, toks
        res = execute_isolated_smoke_probe(tmp_path, cmd_override=cmd_str, runner=rec)
        assert res["ok"] is True and res["executed"] is True, toks
    assert len(calls) == 2
    assert calls[0][0][1:5] == ["build", "-C", str(tmp_path.resolve()), "-o"] and calls[0][0][-1] == "./cmd/app"
    assert calls[1][0][1:5] == ["build", "-C", str(tmp_path.resolve()), "-o"] and calls[1][0][-1] == "./..."
    assert go_mod.read_text(encoding="utf-8") == "module demo\n\ngo 1.22\n"
