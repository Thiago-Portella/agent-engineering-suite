# Role: adapter
"""Testes E2E da Rodada 2 da Spec 0014: verificação NVGT, Red-Green Lock polyglot e regressões de raízes."""

from __future__ import annotations

import json
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path

import pytest

from suite.adapters import verification_state_adapter
from suite.adapters.module_scanner_adapter import scan_disk_modules
from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.verification_state_adapter import execute_full_workspace_verification
from suite.controllers.project_cli_controller import dispatch_project_cli
from suite.controllers.suite_cli import _build_parser, main as cli_main
from suite.services.project_db_service import project_init
from suite.services.verification_service import process_pre_tool_gate


def test_c3_e2e_nvgt_workspace_verification_positive_and_negative(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Caso positivo: workspace NVGT com core/combat.nvgt + tests/run_all_tests.nvgt executa nvgt --headless sem pytest
    ws_ok = tmp_path / "nvgt_ok"
    (ws_ok / "core").mkdir(parents=True)
    (ws_ok / "tests").mkdir(parents=True)
    combat_file = ws_ok / "core" / "combat.nvgt"
    combat_file.write_text("// Role: policy\nint calc_damage(int base) { return base + 1; }\n", encoding="utf-8")
    (ws_ok / "tests" / "run_all_tests.nvgt").write_text(
        '#include "../core/combat.nvgt"\nvoid main() { if (calc_damage(1) != 2) exit(1); exit(0); }\n',
        encoding="utf-8",
    )

    captured: list[list[str]] = []

    def fake_run_silent(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        captured.append(list(argv))
        return subprocess.CompletedProcess(args=argv, returncode=0, stdout="1 passed\n", stderr="")

    monkeypatch.setattr(verification_state_adapter, "run_silent", fake_run_silent)

    res_ok = execute_full_workspace_verification(
        str(ws_ok),
        touched_files=[str(combat_file)],
        new_prod_files=[str(combat_file)],
    )
    assert res_ok["ok"] is True
    assert res_ok["mutants_survived"] == 0
    assert len(captured) == 1 and Path(captured[0][0]).stem.lower() == "nvgt" and captured[0][1:] == ["tests/run_all_tests.nvgt", "--headless"]
    assert "pytest" not in res_ok["command"].lower()
    assert res_ok["command"] == "nvgt tests/run_all_tests.nvgt --headless"

    # Caso negativo: workspace NVGT sem verify_cmd e sem tests/run_all_tests.nvgt ou tests/test_suite.nvgt
    ws_missing = tmp_path / "nvgt_missing_suite"
    (ws_missing / "core").mkdir(parents=True)
    missing_combat = ws_missing / "core" / "combat.nvgt"
    missing_combat.write_text("// Role: policy\nint hit() { return 1; }\n", encoding="utf-8")

    captured.clear()
    res_err = execute_full_workspace_verification(
        str(ws_missing),
        touched_files=[str(missing_combat)],
        new_prod_files=[],
    )
    assert res_err["ok"] is False
    assert captured == []
    assert "project_meta.verify_cmd" in res_err["error"]


def test_c5_e2e_pre_tool_gate_polyglot_red_green_lock_ts_and_rust(tmp_path: Path) -> None:
    store = PresenceStoreAdapter(db_path=tmp_path / "presence_mesh.db")
    ws = tmp_path / "polyglot_ws"
    (ws / "tests").mkdir(parents=True)

    ts_test = ws / "tests" / "orders.test.ts"
    original_ts = (
        "test('calculates order total', () => {\n"
        "  expect(total(10, 5)).toBe(15);\n"
        "  expect(total(0, 0)).toBe(0);\n"
        "});\n"
    )
    ts_test.write_text(original_ts, encoding="utf-8")

    # Negativo 1: edit_file reduzindo asserções (2 -> 1) dispara Red-Green Lock
    res_reduced = process_pre_tool_gate(
        {
            "conversationId": "conv-c5-ts",
            "workspacePaths": [str(ws)],
            "toolCall": {
                "name": "edit_file",
                "args": {
                    "Path": str(ts_test),
                    "Target": "  expect(total(0, 0)).toBe(0);\n",
                    "Replacement": "",
                },
            },
        },
        store=store,
    )
    assert res_reduced["decision"] == "deny"
    assert "Red-Green Lock" in res_reduced["reason"]
    assert "reduzidas de 2 para 1" in res_reduced["reason"]

    # Negativo 2: replace_file_content removendo o teste existente dispara Red-Green Lock
    res_removed = process_pre_tool_gate(
        {
            "conversationId": "conv-c5-ts",
            "workspacePaths": [str(ws)],
            "toolCall": {
                "name": "replace_file_content",
                "args": {
                    "TargetFile": str(ts_test),
                    "TargetContent": original_ts,
                    "ReplacementContent": "export const placeholder = 1;\n",
                },
            },
        },
        store=store,
    )
    assert res_removed["decision"] == "deny"
    assert "Red-Green Lock" in res_removed["reason"]
    assert "foi removido" in res_removed["reason"]

    # Positivo: edit_file adicionando uma terceira asserção é permitido
    res_added = process_pre_tool_gate(
        {
            "conversationId": "conv-c5-ts",
            "workspacePaths": [str(ws)],
            "toolCall": {
                "name": "edit_file",
                "args": {
                    "Path": str(ts_test),
                    "Target": "  expect(total(0, 0)).toBe(0);\n",
                    "Replacement": "  expect(total(0, 0)).toBe(0);\n  expect(total(2, 3)).toBe(5);\n",
                },
            },
        },
        store=store,
    )
    assert res_added["decision"] == "allow"


def test_regression_explicit_empty_source_roots_disables_legacy_fallback(tmp_path: Path) -> None:
    ws = tmp_path / "empty_roots_ws"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "a.py").write_text("# Role: policy\ndef calc(x: int) -> int:\n    return x + 1\n", encoding="utf-8")

    # Sem project.db configurado, fallback legado encontra src/a.py
    assert [m["path"] for m in scan_disk_modules(ws)] == ["src/a.py"]

    # Com source_roots=[] salvo explicitamente em project_meta, scanner retorna [] sem cair no fallback
    init_res = project_init(str(ws), name="empty-roots", source_roots=[], test_roots=["tests"])
    assert init_res["ok"] is True
    assert scan_disk_modules(ws) == []

    # Integridade relacional SQLite garantida
    with closing(sqlite3.connect(ws / ".agents" / "project.db")) as conn:
        assert conn.execute("PRAGMA integrity_check;").fetchone()[0] == "ok"
        assert conn.execute("PRAGMA foreign_key_check;").fetchall() == []


def test_regression_cli_project_init_source_roots_whitespace_parity(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ws_bad = tmp_path / "cli_bad_roots"
    ws_bad.mkdir()

    # Camada controller direta lança ValueError em paridade estrita com MCP
    bad_args = _build_parser().parse_args(
        ["project", "init", "--workspace", str(ws_bad), "--source-roots", '["src", " "]']
    )
    with pytest.raises(ValueError):
        dispatch_project_cli(bad_args)

    # Entrada principal CLI retorna exit code != 0 com JSON ok=False
    rc_bad = cli_main(["project", "init", "--workspace", str(ws_bad), "--source-roots", '["src", " "]'])
    assert rc_bad != 0
    err_payload = json.loads(capsys.readouterr().out)
    assert err_payload["ok"] is False
    assert "source_roots" in err_payload["error"]

    # Caso positivo de fronteira: lista JSON válida e lista explícita vazia passam na CLI
    ws_ok = tmp_path / "cli_ok_roots"
    ws_ok.mkdir()
    rc_ok = cli_main(["project", "init", "--workspace", str(ws_ok), "--source-roots", "[]"])
    assert rc_ok == 0
    ok_payload = json.loads(capsys.readouterr().out)
    assert ok_payload["ok"] is True
    assert scan_disk_modules(ws_ok) == []
