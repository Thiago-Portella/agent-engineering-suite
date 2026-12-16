# Role: adapter
"""Testes de regressão e fronteiras da Spec 0018 (Rodada 2): blast_radius, Anti-ReDoS, JIT cross-ws e resiliência."""

from __future__ import annotations

import io, json, time
from contextlib import closing, redirect_stdout
from pathlib import Path
from typing import Any

import pytest

from suite.adapters import gate_telemetry_adapter as gta
from suite.adapters.code_intel_parser_adapter import parse_code_file
from suite.adapters.jit_notes_state_adapter import JitNotesStateAdapter
from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter
from suite.controllers.mcp_server import dispatch_mcp_tool
from suite.controllers.suite_cli import main as suite_cli_main
from suite.policies.code_intel_policy import compute_blast_radius
from suite.policies.hook_response_policy import extract_injected_messages
from suite.policies.memory_notes_policy import normalize_path_globs, note_matches_path, select_and_format_session_notes
from suite.services.code_intel_service import run_code_intel
from suite.services.lifecycle_service import dispatch_hook_event
from suite.services.project_db_service import project_init, project_upsert_note


def _seed_blast_workspace(ws: Path) -> None:
    files = {
        ws / "src" / "shared.py": "# Role: value\nclass SharedToken:\n    pass\n\ndef compute_score(v: int) -> int:\n    return v + 1\n",
        ws / "src" / "consumer_a.py": "# Role: service\nfrom shared import compute_score\n\ndef run_a() -> int:\n    return compute_score(1)\n",
        ws / "src" / "consumer_b.py": "# Role: service\nfrom shared import SharedToken, compute_score\n\ndef run_b() -> int:\n    _ = SharedToken()\n    return compute_score(2)\n",
        ws / "config" / "routes.xml": "<routes>\n  <route handler=\"compute_score\" />\n</routes>\n",
        ws / "config" / "pipeline.yaml": "pipeline:\n  token: SharedToken\n  extra: compute_score_extra\n",
        ws / "config" / "settings.toml": "[engine]\nentry = \"compute_score\"\n",
    }
    for path, content in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def test_blast_radius_by_file_path_max_refs_configs_and_mcp_cli_parity(tmp_path: Path) -> None:
    """R2: blast_radius por file_path sem symbol, .xml/.yaml/.toml, max_refs=1/0 e paridade MCP/CLI."""
    ws, pdata = tmp_path / "ws_blast", tmp_path / "pdata_blast"
    _seed_blast_workspace(ws)

    full = run_code_intel(str(ws), mode="blast_radius", file_path="src/shared.py", data_dir=str(pdata))
    assert full["ok"] is True and full["file_path"] == "src/shared.py" and full["truncated"] is False
    assert {d["symbol"] for d in full["definitions"]} == {"SharedToken", "compute_score"}
    assert {"src/consumer_a.py", "src/consumer_b.py"}.issubset({r["file"] for r in full["code_references"]})
    cfg_locs = {c["location"] for c in full["config_references"]}
    assert cfg_locs == {"config/routes.xml:2", "config/pipeline.yaml:2", "config/settings.toml:2"}
    full_total = len(full["definitions"]) + len(full["code_references"]) + len(full["config_references"])
    assert full["total_hits"] == full_total

    lim1 = run_code_intel(str(ws), mode="blast_radius", file_path="src/shared.py", max_refs=1, data_dir=str(pdata))
    assert lim1["ok"] is True and lim1["total_hits"] == full_total and lim1["truncated"] is True
    assert len(lim1["code_references"]) == 1 and len(lim1["config_references"]) == 1

    lim0 = run_code_intel(str(ws), mode="blast_radius", file_path="src/shared.py", max_refs=0, data_dir=str(pdata))
    assert lim0["ok"] is True and lim0["total_hits"] == full_total and lim0["truncated"] is True
    assert lim0["code_references"] == [] and lim0["config_references"] == []

    exact_limit = max(len(full["code_references"]), len(full["config_references"]))
    lim_exact = run_code_intel(str(ws), mode="blast_radius", file_path="src/shared.py", max_refs=exact_limit, data_dir=str(pdata))
    assert lim_exact["ok"] is True and lim_exact["truncated"] is False and lim_exact["total_hits"] == full_total
    assert run_code_intel(str(ws), mode="blast_radius", file_path="src/shared.py", max_refs=-1, data_dir=str(pdata))["ok"] is False
    assert run_code_intel(str(ws), mode="blast_radius", file_path="src/shared.py", max_refs=True, data_dir=str(pdata))["ok"] is False

    cfg_fallback = compute_blast_radius(
        "", [{"path": "src/empty.py", "symbols": [], "references": [{"name": "settings", "line": 4}]}],
        [{"path": "config/settings.toml", "content": "name = 'settings'\n"}, {"path": "config/ref.yaml", "content": "src: settings.toml\n"}],
        file_path="./config\\settings.toml", max_refs=-2,
    )
    assert cfg_fallback["file_path"] == "config/settings.toml" and cfg_fallback["total_hits"] == 2 and cfg_fallback["truncated"] is True

    mcp_res = dispatch_mcp_tool("code_intel", {"workspace": str(ws), "mode": "blast_radius", "file_path": "src/shared.py", "max_refs": 1})
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = suite_cli_main(["code-intel", "--workspace", str(ws), "--mode", "blast-radius", "--file-path", "src/shared.py", "--max-refs", "1"])
    cli_res = json.loads(buf.getvalue())
    assert rc == 0 and mcp_res["ok"] is True and cli_res["ok"] is True
    assert cli_res["total_hits"] == mcp_res["total_hits"] == full_total
    assert cli_res["truncated"] is True and mcp_res["truncated"] is True
    assert cli_res["definitions"] == mcp_res["definitions"]
    assert cli_res["code_references"] == mcp_res["code_references"]
    assert cli_res["config_references"] == mcp_res["config_references"]


def test_multistack_tree_sitter_extraction_real_languages() -> None:
    """R2: extração multi-stack real via code_intel_parser_adapter em .rs, .go, .cs, .java, .cpp, .ts e .kt."""
    samples = [
        ("src/lib.rs", "rust", "pub struct AudioMix {}\npub fn mix_frame() -> i32 { 1 }\n", {"AudioMix", "mix_frame"}),
        ("cmd/main.go", "go", "package main\ntype Mixer struct{}\nfunc RenderFrame() int { return 1 }\n", {"Mixer", "RenderFrame"}),
        ("app/Audio.cs", "csharp", "public class SynthEngine { public void StartMix() {} }\n", {"SynthEngine", "StartMix"}),
        ("app/Main.java", "java", "public class MidiHost { public void openPort() {} }\n", {"MidiHost", "openPort"}),
        ("native/dsp.cpp", "cpp", "class LowPassFilter {};\nint apply_filter(int x) { return x; }\n", {"LowPassFilter", "apply_filter"}),
        ("web/ui.ts", "typescript", "export class PanelView {}\nexport function renderPanel(): void {}\n", {"PanelView", "renderPanel"}),
        ("android/App.kt", "kotlin", "class MidiBridge { fun syncClock(): Int { return 1 } }\n", {"MidiBridge", "syncClock"}),
    ]
    for rel_path, expected_lang, src, expected_syms in samples:
        parsed = parse_code_file(rel_path, src)
        assert parsed["language"] == expected_lang
        found = {s["name"] for s in parsed["symbols"]}
        assert expected_syms.issubset(found), f"{rel_path}: esperado {expected_syms}, obtido {found}"


def test_memory_notes_policy_anti_redos_and_exact_boundaries() -> None:
    """R2: Anti-ReDoS (< 50ms) e fronteiras exatas de normalize_path_globs e note_matches_path."""
    pathological_glob, pathological_seg = "**/**/**/**/**/**/**/**/**/**/**/**/**/**/**/x.py", "a*a*a*a*a*a*a*a*a*a*a*a*a*b"
    t0 = time.perf_counter()
    assert note_matches_path([pathological_glob], "a/" * 40 + "y.py") is False
    assert note_matches_path([pathological_glob], "a/" * 40 + "x.py") is True
    assert note_matches_path([pathological_seg], "a" * 60 + "c") is False
    assert note_matches_path([pathological_seg], "a" * 60 + "b") is True
    assert (time.perf_counter() - t0) < 0.05

    g256, g257 = "a" * 256, "a" * 257
    assert normalize_path_globs([g256, g257]) == [g256]
    globs_33 = [f"dir/f{i}.py" for i in range(33)]
    assert normalize_path_globs(globs_33[:32]) == globs_33[:32]
    assert normalize_path_globs(globs_33) == globs_33[:32]
    assert normalize_path_globs("src/*.py, ./android//**/*.kt") == ["src/*.py", "android/**/*.kt"]
    assert normalize_path_globs(["**/**/a.py", ".", "/", 123]) == ["**/a.py"]  # type: ignore[list-item] -- teste negativo de tipo
    with pytest.raises(ValueError, match="JSON inválido"):
        normalize_path_globs("[quebrado")

    assert note_matches_path(["a?c"], "abc") is True
    assert note_matches_path(["a?c"], "abbc") is False
    assert note_matches_path(["a?c"], "ac") is False
    assert note_matches_path(["foo*bar"], "foobar") is True
    assert note_matches_path(["foo*bar"], "foo123bar") is True
    assert note_matches_path(["foo*bar"], "foobaz") is False
    assert note_matches_path(["foo*"], "foo") is True
    assert note_matches_path(["foo*"], "foobar") is True
    assert note_matches_path(["foo***"], "foo") is True
    assert note_matches_path(["foo"], "foo") is True
    assert note_matches_path(["foo"], "foobar") is False
    assert note_matches_path(["a*b*c"], "axxxbxxxbxc") is True
    assert note_matches_path(["a*b*c"], "axxxbxxxd") is False
    assert note_matches_path(["**"], "any/nested/file.py") is True
    assert note_matches_path(["src/**/mod.py"], "src/mod.py") is True
    assert note_matches_path(["src/**/mod.py"], "src/a/b/mod.py") is True
    assert note_matches_path(["SRC/*.PY"], "src/App.py") is True
    exact_blk = select_and_format_session_notes([{"id": "n", "priority": "", "kind": "", "topic": "T", "body": "12345"}], max_body_chars=5)
    assert "- [medium/note] T: 12345" in exact_blk
    tiny_blk = select_and_format_session_notes([{"id": "n", "priority": "high", "kind": "pitfall", "topic": "T", "body": "abcdef"}], max_body_chars=3)
    assert "- [high/pitfall] T: abc" in tiny_blk


def test_jit_cross_workspace_isolation_and_write_file_injection(tmp_path: Path) -> None:
    """R2: read_file fora do workspace não vaza nem consome dedup; write_file no workspace injeta JIT."""
    ws, ext_repo = tmp_path / "ws_primary", tmp_path / "external_repo"
    (ws / "android").mkdir(parents=True)
    ext_repo.mkdir(parents=True)
    ws_kt, ext_kt = ws / "android" / "App.kt", ext_repo / "App.kt"
    ws_kt.write_text("// Role: adapter\nclass App {}\n", encoding="utf-8")
    ext_kt.write_text("// Role: adapter\nclass ExternalApp {}\n", encoding="utf-8")

    assert project_init(str(ws), name="ws-primary")["ok"] is True
    project_upsert_note(str(ws), note_id="kt-only-note", kind="pitfall", priority="critical", topic="AndroidAudioLock", body="Nunca bloquear audio", path_globs=["android/**", "*.kt"])

    def _hook(cid: str, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        return dispatch_hook_event("pre-tool", {"conversationId": cid, "workspacePaths": [str(ws)], "toolCall": {"name": tool, "args": args}})

    res_ext = _hook("sess-cross-ws", "read_file", {"Path": str(ext_kt)})
    assert res_ext == {"decision": "allow"}
    assert "additionalContext" not in res_ext
    jit_state = JitNotesStateAdapter(PresenceStoreAdapter())
    assert jit_state.get_injected_note_ids("sess-cross-ws") == set()
    assert jit_state.drain_pending_jit_context("sess-cross-ws") == []

    res_in = _hook("sess-cross-ws", "read_file", {"Path": str(ws_kt)})
    assert res_in == {"decision": "allow"}
    assert jit_state.get_injected_note_ids("sess-cross-ws") == {"kt-only-note"}

    res_write = _hook("sess-write-jit", "write_file", {"Path": str(ws / "android" / "NewBridge.kt"), "Content": "// Role: adapter\nclass NewBridge {}\n", "Overwrite": True})
    assert res_write == {"decision": "allow"}

    inv_in = dispatch_hook_event("pre-invocation", {"conversationId": "sess-cross-ws", "workspacePaths": [str(ws)]})
    ctx_in = "\n".join(extract_injected_messages(inv_in))
    assert set(inv_in.keys()) == {"injectSteps"}
    assert "[PROJECT-NOTES-JIT]" in ctx_in
    assert "AndroidAudioLock" in ctx_in

    inv_write = dispatch_hook_event("pre-invocation", {"conversationId": "sess-write-jit", "workspacePaths": [str(ws)]})
    ctx_write = "\n".join(extract_injected_messages(inv_write))
    assert set(inv_write.keys()) == {"injectSteps"}
    assert "[PROJECT-NOTES-JIT]" in ctx_write
    assert "AndroidAudioLock" in ctx_write


def test_corrupted_path_globs_isolation_cache_non_poisoning_and_upsert_non_clobber(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """R2: path_globs corrompido isolado, cache sem envenenamento e upsert_note(path_globs=None) non-clobber."""
    ws = tmp_path / "ws_notes_resilience"
    assert project_init(str(ws), name="notes-resilience")["ok"] is True
    project_upsert_note(str(ws), note_id="n-global", kind="convention", priority="high", topic="GlobalOk", body="Valida", path_globs=[])
    project_upsert_note(str(ws), note_id="n-scoped", kind="pitfall", priority="critical", topic="ScopedOk", body="Android", path_globs=["android/**"])

    with closing(ProjectDbCoreAdapter.connect_rw(ws)) as conn:
        conn.execute("INSERT INTO knowledge_notes (id, kind, priority, topic, body, path_globs, updated_at) VALUES ('n-broken', 'pitfall', 'high', 'Broken', 'Corrompida', '[quebrado', '2026-12-13T00:00:00Z');")
        conn.commit()

    gta._SCOPED_NOTES_CACHE.clear()
    assert [n["id"] for n in gta.read_top_knowledge_notes(ws)] == ["n-global"]
    assert [n["id"] for n in gta.read_scoped_knowledge_notes(ws)] == ["n-scoped"]

    gta._SCOPED_NOTES_CACHE.clear()
    orig_fetch, calls = gta._fetch_knowledge_notes_ro, {"n": 0}

    def _flaky_fetch(workspace: str | Path, *, scoped_only: bool = False) -> list[dict[str, Any]] | None:
        calls["n"] += 1
        return None if calls["n"] == 1 else orig_fetch(workspace, scoped_only=scoped_only)

    monkeypatch.setattr(gta, "_fetch_knowledge_notes_ro", _flaky_fetch)
    assert gta.read_scoped_knowledge_notes(ws) == []
    assert [n["id"] for n in gta.read_scoped_knowledge_notes(ws)] == ["n-scoped"]

    up1 = project_upsert_note(str(ws), note_id="n1", kind="pitfall", priority="high", topic="KeepGlob", body="V1", path_globs=["android/**"])
    assert up1["ok"] is True and up1["path_globs"] == ["android/**"]
    up2 = project_upsert_note(str(ws), note_id="n1", kind="pitfall", priority="high", topic="KeepGlob", body="V2", path_globs=None)
    assert up2["ok"] is True and up2["path_globs"] == ["android/**"]
    with closing(ProjectDbCoreAdapter.connect_ro(ws)) as conn:
        row = conn.execute("SELECT body, path_globs FROM knowledge_notes WHERE id = 'n1';").fetchone()
        assert row is not None and row["body"] == "V2" and row["path_globs"] == '["android/**"]'
        assert [r[0] for r in conn.execute("PRAGMA integrity_check;").fetchall()] == ["ok"]
        assert conn.execute("PRAGMA foreign_key_check;").fetchall() == []


def test_code_intel_cache_write_permission_error_resilience(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """R2: PermissionError ao gravar cache (lock Windows) não derruba leitura de run_code_intel."""
    ws, pdata = tmp_path / "ws_perm", tmp_path / "pdata_perm"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "demo.py").write_text("# Role: policy\ndef ping_ok() -> int:\n    return 1\n", encoding="utf-8")

    def _deny_write(*_args: Any, **_kwargs: Any) -> None:
        raise PermissionError("simulated Windows AV lock")

    monkeypatch.setattr("suite.adapters.code_intel_cache_adapter.atomic_write_json_text", _deny_write)
    res = run_code_intel(str(ws), mode="repo_map", data_dir=str(pdata))
    assert res["ok"] is True
    assert "ping_ok" in res["text"]
