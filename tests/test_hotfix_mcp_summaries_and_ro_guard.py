# Role: adapter
"""Testes determinísticos e de propriedade para o hotfix fix-0035 (summaries JSON e guarda RO em $PLUGIN_ROOT)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from suite.controllers import mcp_server
from suite.services import code_intel_service as cis
from suite.services import project_db_service as pds


def test_parse_module_summaries_valid_empty_and_coercion() -> None:
    assert pds._parse_module_summaries(None) is None
    assert pds._parse_module_summaries("") is None
    assert pds._parse_module_summaries("   \t\n ") is None
    assert pds._parse_module_summaries({}) == {}
    assert pds._parse_module_summaries("{}") == {}
    assert pds._parse_module_summaries({"src/a.py": "desc", "src/null.py": None, 2: 99}) == {"src/a.py": "desc", "2": "99"}
    assert pds._parse_module_summaries('{"src/a.py": "desc", "src/null.py": null, "src/b.py": 42}') == {
        "src/a.py": "desc",
        "src/b.py": "42",
    }


def test_parse_module_summaries_rejects_invalid_json_strings() -> None:
    for bad_json in ("{bad", "[1,2]", "123", '"txt"', "true", "null"):
        with pytest.raises(ValueError, match=r"objeto JSON \{path: resumo\}"):
            pds._parse_module_summaries(bad_json)


def test_parse_module_summaries_rejects_non_mapping_types() -> None:
    for bad_obj in (["a"], 123, True, 3.14):
        with pytest.raises(ValueError, match=r"objeto \{path: resumo\} ou JSON string"):
            pds._parse_module_summaries(bad_obj)
    for bad_val in (
        {"src/a.py": True}, {"src/a.py": False}, {"src/a.py": {"k": 1}}, {"src/a.py": ["x"]},
        {"src/a.py": ("x",)}, {"src/a.py": {"x"}}, '{"src/a.py": true}', '{"src/a.py": ["x"]}', '{"src/a.py": {"k": 1}}',
    ):
        with pytest.raises(ValueError, match=r"Resumo inválido para 'src/a\.py' em 'summaries'"):
            pds._parse_module_summaries(bad_val)


_SAFE_KEY = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789/_.", min_size=1, max_size=14)
_SAFE_VAL = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789 _-.:", max_size=24)


@given(st.dictionaries(_SAFE_KEY, _SAFE_VAL, max_size=5))
@settings(max_examples=20, deadline=None, database=None)
def test_parse_module_summaries_json_roundtrip_property(mapping: dict[str, str]) -> None:
    serialized = json.dumps(mapping, ensure_ascii=False)
    assert pds._parse_module_summaries(serialized) == mapping
    assert pds._parse_module_summaries(mapping) == mapping


def test_project_sync_modules_and_jsonrpc_summaries_contract(tmp_path: Path) -> None:
    ws = tmp_path / "proj_sync"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "alpha.py").write_text("# Role: policy\ndef calc() -> int:\n    return 1\n", encoding="utf-8")
    (ws / "src" / "beta.py").write_text("# Role: value\nCONST = 2\n", encoding="utf-8")
    assert pds.project_init(str(ws), name="demo", source_roots=["src"])["ok"] is True

    direct = pds.project_sync_modules(str(ws), summaries='{"src/alpha.py": "Politica alfa", "src/beta.py": 42}')
    assert direct["ok"] is True
    rows = {r["path"]: r["summary"] for r in pds.project_query(str(ws), sql="SELECT path, summary FROM modules")["rows"]}
    assert rows["src/alpha.py"] == "Politica alfa" and rows["src/beta.py"] == "42"

    rpc_ok = mcp_server.handle_jsonrpc_request(
        {
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {
                "name": "project_sync_modules",
                "arguments": {"workspace": str(ws), "summaries": '{"src/alpha.py": "Atualizado JSON"}'},
            },
        }
    )
    assert rpc_ok is not None and rpc_ok["result"]["isError"] is False
    assert json.loads(rpc_ok["result"]["content"][0]["text"])["ok"] is True
    rows_after = {r["path"]: r["summary"] for r in pds.project_query(str(ws), sql="SELECT path, summary FROM modules")["rows"]}
    assert rows_after["src/alpha.py"] == "Atualizado JSON" and rows_after["src/beta.py"] == "42"

    rpc_dict = mcp_server.handle_jsonrpc_request(
        {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {
                "name": "project_sync_modules",
                "arguments": {"workspace": str(ws), "summaries": {"src/beta.py": "Atualizado dict"}},
            },
        }
    )
    assert rpc_dict is not None and rpc_dict["result"]["isError"] is False
    assert json.loads(rpc_dict["result"]["content"][0]["text"])["ok"] is True

    assert pds.project_sync_modules(str(ws), summaries='{"src/alpha.py": null}')["ok"] is True
    assert pds.project_sync_modules(str(ws), summaries={"src/beta.py": None})["ok"] is True
    rows_nc = {r["path"]: r["summary"] for r in pds.project_query(str(ws), sql="SELECT path, summary FROM modules")["rows"]}
    assert rows_nc["src/alpha.py"] == "Atualizado JSON" and rows_nc["src/beta.py"] == "Atualizado dict"

    for idx, bad_summaries in enumerate(
        ("{bad", "[1,2]", "123", '"txt"', "true", ["a"], 123, True, '{"src/alpha.py": ["x"]}', {"src/alpha.py": True}),
        start=20,
    ):
        rpc_err = mcp_server.handle_jsonrpc_request(
            {
                "jsonrpc": "2.0",
                "id": idx,
                "method": "tools/call",
                "params": {
                    "name": "project_sync_modules",
                    "arguments": {"workspace": str(ws), "summaries": bad_summaries},
                },
            }
        )
        assert rpc_err is not None and rpc_err["result"]["isError"] is True
        body = json.loads(rpc_err["result"]["content"][0]["text"])
        assert body["ok"] is False and "summaries" in body["error"]
        assert "AttributeError" not in body["error"] and "Internal server error" not in body["error"]


def test_resolve_mcp_workspace_messages_and_code_intel_cli_compat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin_root = Path(mcp_server.__file__).resolve().parents[3]
    monkeypatch.chdir(plugin_root)

    with pytest.raises(ValueError) as exc_mut:
        mcp_server._resolve_mcp_workspace("project_init", {}, mutating=True)
    msg_mut = str(exc_mut.value)
    assert "mutável" in msg_mut and "auto-updater" in msg_mut and "vazaria contexto" not in msg_mut

    with pytest.raises(ValueError) as exc_ro:
        mcp_server._resolve_mcp_workspace("project_query", {"workspace": "."}, mutating=False)
    msg_ro = str(exc_ro.value)
    assert "vazaria contexto do próprio plugin" in msg_ro and "mutável" not in msg_ro and "auto-updater" not in msg_ro

    for dot_variant in (".", "./", ".\\", "./.", ".\\."):
        with pytest.raises(ValueError, match="vazaria contexto do próprio plugin"):
            mcp_server._resolve_mcp_workspace("project_query", {"workspace": dot_variant}, mutating=False)
    with pytest.raises(ValueError, match="exige 'project_dir' explícito"):
        mcp_server._resolve_mcp_workspace("telemetry_scan", {"project_dir": "./."}, key="project_dir", mutating=False)
    assert mcp_server._resolve_mcp_workspace("project_query", {"workspace": f"  {tmp_path}  "}, mutating=False) == str(tmp_path)

    mut_ws_calls: list[str] = []
    monkeypatch.setattr(
        mcp_server,
        "run_incremental_mutation_check",
        lambda tf, tc, max_mutants=12, fast=False, workspace="": (mut_ws_calls.append(workspace), {"success": True})[1],
    )
    for bad_args in (
        {"target_file": "src/a.py", "test_command": "pytest"},
        {"target_file": "src/a.py", "test_command": "pytest", "workspace": None},
        {"target_file": "src/a.py", "test_command": "pytest", "workspace": "   "},
        {"target_file": "src/a.py", "test_command": "pytest", "workspace": "./."},
        {"target_file": "src/a.py", "test_command": "pytest", "workspace": ".\\."},
    ):
        with pytest.raises(ValueError, match="exige 'workspace' explícito"):
            mcp_server.dispatch_mcp_tool("run_mutation_check", bad_args)
    assert mcp_server.dispatch_mcp_tool("run_mutation_check", {"target_file": "src/a.py", "test_command": "pytest", "workspace": str(tmp_path)})["success"] is True
    assert mut_ws_calls == [str(tmp_path)]

    captured_ws: list[str] = []
    monkeypatch.setattr(cis, "run_code_intel", lambda ws, **kw: (captured_ws.append(ws), {"ok": True, "workspace": ws})[1])

    for cli_ws, expected in ((".", "."), (None, "."), ("   ", "."), (f" {tmp_path} ", str(tmp_path))):
        res = mcp_server.dispatch_code_intel({"workspace": cli_ws, "mode": "repo_map"})
        assert res["ok"] is True and captured_ws[-1] == expected

    with pytest.raises(ValueError, match="vazaria contexto do próprio plugin"):
        mcp_server.dispatch_mcp_tool("code_intel", {"workspace": "./.", "mode": "repo_map"})
    assert mcp_server.dispatch_mcp_tool("code_intel", {"workspace": str(tmp_path), "mode": "repo_map"})["ok"] is True
    assert captured_ws[-1] == str(tmp_path)

    monkeypatch.chdir(tmp_path)
    assert mcp_server._resolve_mcp_workspace("project_query", {"workspace": "."}, mutating=False) == "."
    assert mcp_server._resolve_mcp_workspace("project_query", {"workspace": None}, mutating=False) == "."
    assert mcp_server._resolve_mcp_workspace("project_init", {"workspace": "."}, mutating=True) == "."
    assert mcp_server.dispatch_mcp_tool("code_intel", {"workspace": ".", "mode": "repo_map"})["ok"] is True
    assert captured_ws[-1] == "."
    assert mcp_server.dispatch_mcp_tool("run_mutation_check", {"target_file": "src/a.py", "test_command": "pytest", "workspace": None})["success"] is True
    assert mcp_server.dispatch_mcp_tool("run_mutation_check", {"target_file": "src/a.py", "test_command": "pytest", "workspace": "  "})["success"] is True
    assert mut_ws_calls[-2:] == ["", ""]
