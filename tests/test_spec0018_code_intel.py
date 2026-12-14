# Role: adapter
"""Testes TDD Red da Spec 0018 (Parte 1): code_intel policy, service, cache incremental e paridade MCP/CLI RO."""

from __future__ import annotations

import io, json, os
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

from hypothesis import given, settings, strategies as st

from suite.controllers.mcp_server import dispatch_mcp_tool
from suite.controllers.suite_cli import main as suite_cli_main
from suite.policies.agent_gate_policy import (
    SAFE_READONLY_MCP_TOOLS, SAFE_SUITE_CLI_SUBCOMMANDS, is_safe_readonly_command, is_safe_readonly_mcp_tool,
)
from suite.policies.mcp_tools_catalog import TOOLS_CATALOG

_IDENT_ALPHA = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_"
_CFG_ALPHA = "abcdefghijklmnopqrstuvwxyz0123456789 _-.:/\"'{}[]=\n"


def _seed_multistack_workspace(ws: Path) -> dict[str, Path]:
    """Cria workspace multi-stack sintético (.py, .kt, .ts, .nvgt, .json) 100% em tmp_path."""
    files = {
        "py": ws / "src" / "app.py",
        "kt": ws / "android" / "Bridge.kt",
        "ts": ws / "web" / "client.ts",
        "nvgt": ws / "audio" / "engine.nvgt",
        "json": ws / "config" / "actions.json",
    }
    for path in files.values():
        path.parent.mkdir(parents=True, exist_ok=True)
    files["py"].write_text(
        "# Role: service\nclass HistoryManager:\n    def can_undo(self) -> bool:\n        return True\n\n"
        "def run_action(mgr: HistoryManager) -> bool:\n    return mgr.can_undo()\n",
        encoding="utf-8",
    )
    files["kt"].write_text(
        '// Role: adapter\nclass V31Bridge {\n    fun queryUndo(py: Any): Boolean {\n        return py.callAttr("can_undo") as Boolean\n    }\n}\n',
        encoding="utf-8",
    )
    files["ts"].write_text('// Role: controller\nexport function triggerUndo(): string {\n    return "can_undo";\n}\n', encoding="utf-8")
    files["nvgt"].write_text(
        "// Role: service\nclass SoundController {\n    void play_cue() {\n        trigger_mix();\n    }\n}\nvoid trigger_mix() {}\n",
        encoding="utf-8",
    )
    files["json"].write_text('{\n  "commands": [\n    {"id": "undo", "handler": "can_undo"}\n  ]\n}\n', encoding="utf-8")
    return files


_SYM_ST = st.fixed_dictionaries({"name": st.text(alphabet=_IDENT_ALPHA, min_size=2, max_size=14), "kind": st.sampled_from(["function", "class", "method"]), "line": st.integers(min_value=1, max_value=200)})
_REF_ST = st.fixed_dictionaries({"name": st.text(alphabet=_IDENT_ALPHA, min_size=2, max_size=14), "line": st.integers(min_value=1, max_value=200)})
_FILE_SPEC_ST = st.fixed_dictionaries({"path": st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=1, max_size=8).map(lambda s: f"src/{s}.py"), "symbols": st.lists(_SYM_ST, min_size=1, max_size=6), "references": st.lists(_REF_ST, min_size=0, max_size=4)})


@settings(max_examples=20, deadline=None)
@given(file_specs=st.lists(_FILE_SPEC_ST, min_size=0, max_size=10, unique_by=lambda item: item["path"]), max_lines=st.integers(min_value=0, max_value=60))
def test_property_rank_and_format_repo_map_respects_budget_and_determinism(file_specs: list[dict[str, Any]], max_lines: int) -> None:
    """0018-c1 (propriedade): rank_and_format_repo_map sempre respeita line_count <= max_lines e determinismo."""
    from suite.policies.code_intel_policy import rank_and_format_repo_map

    res_a = rank_and_format_repo_map(file_specs, max_lines=max_lines)
    res_b = rank_and_format_repo_map(list(reversed(file_specs)), max_lines=max_lines)
    assert res_a == res_b
    assert res_a["line_count"] <= max_lines
    assert res_a["line_count"] == len(res_a["text"].splitlines())
    if max_lines == 0 or not file_specs:
        assert res_a["text"] == "" and res_a["line_count"] == 0


@settings(max_examples=20, deadline=None)
@given(symbol=st.text(alphabet=_IDENT_ALPHA, min_size=0, max_size=14), content=st.text(alphabet=_CFG_ALPHA, min_size=0, max_size=200))
def test_property_extract_config_references_real_lines_and_no_empty_false_positives(symbol: str, content: str) -> None:
    """0018-c2 (propriedade): extract_config_references só retorna linhas reais (>= 1) e [] em vazio."""
    from suite.policies.code_intel_policy import extract_config_references

    refs = extract_config_references("config/app.json", content, symbol)
    if not symbol.strip() or not content:
        assert refs == []
        return
    lines = content.splitlines()
    for item in refs:
        assert item["file"] == "config/app.json"
        assert 1 <= item["line"] <= len(lines)
        assert symbol in lines[item["line"] - 1]


def test_code_intel_policy_nvgt_extractor_and_cross_boundary_blast_radius() -> None:
    """0018-c1 & 0018-c2: extrator .nvgt e compute_blast_radius cross-language + config + bordas."""
    from suite.policies.code_intel_policy import compute_blast_radius, extract_config_references, extract_nvgt_symbols_and_refs

    assert extract_nvgt_symbols_and_refs("") == {"symbols": [], "references": []}
    nvgt_src = "class AudioRoom {\n    void update_listener(int x) {\n        apply_hrtf(x);\n    }\n}\nbool apply_hrtf(int x) { return x > 0; }\n"
    nvgt = extract_nvgt_symbols_and_refs(nvgt_src)
    assert {"AudioRoom", "update_listener", "apply_hrtf"}.issubset({s["name"] for s in nvgt["symbols"]})
    assert "apply_hrtf" in {r["name"] for r in nvgt["references"]}
    assert extract_config_references("cfg.json", "", "can_undo") == []
    assert extract_config_references("cfg.json", '{"handler": "can_undo"}', "") == []

    entries = [
        {"path": "src/app.py", "symbols": [{"name": "can_undo", "kind": "function", "line": 3}], "references": [{"name": "can_undo", "line": 3}, {"name": "can_undo", "line": 7}]},
        {"path": "android/Bridge.kt", "symbols": [{"name": "queryUndo", "kind": "function", "line": 2}], "references": [{"name": "can_undo", "line": 4}]},
    ]
    configs = [{"path": "config/actions.json", "content": '{\n  "handler": "can_undo"\n}\n'}]
    blast = compute_blast_radius("can_undo", entries, configs)
    assert any(d["file"] == "src/app.py" and d["line"] == 3 for d in blast["definitions"])
    assert any(r["file"] == "android/Bridge.kt" and r["line"] == 4 for r in blast["code_references"])
    assert not any(r["file"] == "src/app.py" and r["line"] == 3 for r in blast["code_references"])
    assert any(c["file"] == "config/actions.json" and c["line"] == 2 for c in blast["config_references"])

    empty_blast = compute_blast_radius("", entries, configs)
    assert empty_blast["definitions"] == [] and empty_blast["code_references"] == [] and empty_blast["config_references"] == []


def test_code_intel_service_multistack_cache_invalidation_and_blast_radius(tmp_path: Path) -> None:
    """0018-c1, c2, c3: repo_map, cache incremental em plugin_data sem sujar ws, invalidação parcial e blast_radius."""
    from suite.services.code_intel_service import run_code_intel

    ws, plugin_data = tmp_path / "ws_multi", tmp_path / "plugin_data"
    files = _seed_multistack_workspace(ws)
    before_ws_files = sorted(p.relative_to(ws).as_posix() for p in ws.rglob("*") if p.is_file())

    res1 = run_code_intel(str(ws), mode="repo_map", focus_paths=["src/app.py"], max_lines=40, data_dir=str(plugin_data))
    assert res1["ok"] is True
    assert res1["line_count"] <= 40
    assert res1["cache_hit"] is False
    for token in ("HistoryManager", "can_undo", "V31Bridge", "triggerUndo", "SoundController"):
        assert token in res1["text"]
    assert (plugin_data / "code_intel_cache").is_dir()
    assert any((plugin_data / "code_intel_cache").iterdir())
    assert sorted(p.relative_to(ws).as_posix() for p in ws.rglob("*") if p.is_file()) == before_ws_files

    res2 = run_code_intel(str(ws), mode="repo_map", focus_paths=["src/app.py"], max_lines=40, data_dir=str(plugin_data))
    assert res2["ok"] is True
    assert res2["cache_hit"] is True
    assert res2["text"] == res1["text"]

    # Mutação cirúrgica de 1 arquivo invalida somente esse arquivo (non-clobber nos demais)
    files["ts"].write_text(files["ts"].read_text(encoding="utf-8") + "\nexport function freshRedoMarker(): number { return 1; }\n", encoding="utf-8")
    st_ts = files["ts"].stat()
    os.utime(files["ts"], ns=(st_ts.st_atime_ns, st_ts.st_mtime_ns + 5_000_000))

    res3 = run_code_intel(str(ws), mode="repo_map", focus_paths=["web/client.ts"], max_lines=40, data_dir=str(plugin_data))
    assert res3["ok"] is True
    assert "freshRedoMarker" in res3["text"] and "HistoryManager" in res3["text"]
    assert res3.get("parsed_files") == 1

    blast = run_code_intel(str(ws), mode="blast_radius", symbol="can_undo", data_dir=str(plugin_data))
    assert blast["ok"] is True
    assert any(d["file"] == "src/app.py" and d["line"] >= 1 for d in blast["definitions"])
    assert any(r["file"] == "android/Bridge.kt" and r["line"] >= 1 for r in blast["code_references"])
    assert any(c["file"] == "config/actions.json" and c["line"] >= 1 for c in blast["config_references"])

    bad_mode = run_code_intel(str(ws), mode="invalid_mode", data_dir=str(plugin_data))
    assert bad_mode["ok"] is False and str(bad_mode.get("error") or "").strip() != ""
    bad_sym = run_code_intel(str(ws), mode="blast_radius", symbol="", data_dir=str(plugin_data))
    assert bad_sym["ok"] is False and str(bad_sym.get("error") or "").strip() != ""


def test_code_intel_mcp_cli_parity_and_readonly_sandbox(tmp_path: Path) -> None:
    """0018-c4: 29a tool MCP code_intel, allowlists RO, dispatch_mcp_tool e paridade CLI code-intel."""
    tool_names = [t["name"] for t in TOOLS_CATALOG]
    assert "code_intel" in tool_names
    assert len(TOOLS_CATALOG) == 30
    assert "code_intel" in SAFE_READONLY_MCP_TOOLS
    assert is_safe_readonly_mcp_tool("code_intel") is True
    assert "code-intel" in SAFE_SUITE_CLI_SUBCOMMANDS
    assert is_safe_readonly_command("bin/suite-cli code-intel --workspace . --mode repo_map") is True
    assert is_safe_readonly_command("bin/suite-cli code-intel --workspace . && rm -rf /") is False

    ws = tmp_path / "ws_parity"
    _seed_multistack_workspace(ws)
    mcp_res = dispatch_mcp_tool("code_intel", {"workspace": str(ws), "mode": "repo_map", "max_lines": 40})
    assert mcp_res["ok"] is True and mcp_res["line_count"] <= 40

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = suite_cli_main(["code-intel", "--workspace", str(ws), "--mode", "repo_map", "--max-lines", "40"])
    cli_res = json.loads(buf.getvalue())
    assert rc == 0 and cli_res["ok"] is True and cli_res["text"] == mcp_res["text"]


def test_code_intel_parser_and_cache_adapters_direct_boundaries(tmp_path: Path) -> None:
    """Exercita diretamente code_intel_parser_adapter e code_intel_cache_adapter (bordas, corrupção e remoção)."""
    from suite.adapters.code_intel_cache_adapter import (
        load_or_update_index, read_config_files, workspace_cache_path, workspace_exists,
    )
    from suite.adapters.code_intel_parser_adapter import is_code_file, is_config_file, parse_code_file

    assert is_code_file("src/a.py") is True and is_code_file("audio/x.nvgt") is True and is_code_file("cfg/a.json") is False
    assert is_config_file("cfg/a.json") is True and is_config_file("cfg/a.toml") is True and is_config_file("src/a.py") is False
    assert parse_code_file("README.md", "# title")["language"] == "unknown"
    broken_py = parse_code_file("src/broken.py", "def broken_fn(:\n    pass\n")
    assert broken_py["language"] == "python" and any(s["name"] == "broken_fn" for s in broken_py["symbols"])

    ws, pdata = tmp_path / "ws_direct", tmp_path / "pdata_direct"
    assert workspace_exists("") is False and workspace_exists(str(ws)) is False
    files = _seed_multistack_workspace(ws)
    assert workspace_exists(str(ws)) is True

    idx1 = load_or_update_index(str(ws), data_dir=str(pdata))
    assert idx1["cache_hit"] is False and idx1["parsed_files"] == 4 and len(idx1["config_metas"]) == 1
    cfgs = read_config_files(idx1["config_metas"], data_dir=str(pdata))
    assert len(cfgs) == 1 and cfgs[0]["path"] == "config/actions.json"

    cache_file = workspace_cache_path(str(ws), data_dir=str(pdata))
    cache_file.write_text("{corrupted-json", encoding="utf-8")
    idx_recovered = load_or_update_index(str(ws), data_dir=str(pdata))
    assert idx_recovered["cache_hit"] is False and idx_recovered["parsed_files"] == 4

    files["nvgt"].unlink()
    idx_removed = load_or_update_index(str(ws), data_dir=str(pdata))
    assert idx_removed["cache_hit"] is False and idx_removed["parsed_files"] == 0 and len(idx_removed["entries"]) == 3
