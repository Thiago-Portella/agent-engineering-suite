# Role: adapter
"""Testes TDD Red da Spec 0018 (Parte 2): memória JIT por path_globs, migração v12->v13 e PreToolUse."""

from __future__ import annotations

import json, re, sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings, strategies as st

from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter
from suite.adapters.project_schema_repair_adapter import ensure_schema_synced_with_repair
from suite.policies.hook_response_policy import extract_injected_messages
from suite.policies.project_schema_ddl import PROJECT_SCHEMA_SQL
from suite.services.lifecycle_service import dispatch_hook_event
from suite.services.project_db_service import project_init, project_upsert_note

REPO_ROOT = Path(__file__).resolve().parent.parent


def _note(
    nid: str, *, kind: str = "pitfall", priority: str = "high", topic: str = "Topic", body: str = "Body",
    updated_at: str = "2026-12-13T00:00:00Z", path_globs: list[str] | str | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {"id": nid, "kind": kind, "priority": priority, "topic": topic, "body": body, "updated_at": updated_at}
    if path_globs is not None:
        item["path_globs"] = path_globs
    return item


@settings(max_examples=20, deadline=None)
@given(raw_globs=st.lists(st.text(alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-.*/\\ \t\x00?[]~:", min_size=0, max_size=32), min_size=0, max_size=12))
def test_property_normalize_path_globs_sanitizes_and_rejects_unsafe(raw_globs: list[str]) -> None:
    """0018-c5/c6 (propriedade): normalize_path_globs rejeita '..', NUL, vazios e normaliza '\\\\' -> '/'."""
    from suite.policies.memory_notes_policy import normalize_path_globs

    result = normalize_path_globs(raw_globs)
    assert isinstance(result, list)
    assert len(result) == len(set(result))
    for pattern in result:
        assert pattern != ""
        assert "\\" not in pattern
        assert "\x00" not in pattern
        assert ".." not in pattern.split("/")


def test_memory_notes_policy_globs_matching_jit_dedup_sanitization_and_session_filter() -> None:
    """0018-c6: normalize_path_globs, note_matches_path, select_and_format_jit_notes e filtro de SessionStart."""
    from suite.policies.memory_notes_policy import (
        normalize_path_globs, note_matches_path, select_and_format_jit_notes, select_and_format_session_notes,
    )

    raw = ["android\\app\\*.kt", "", "  ", "../etc/passwd", "a/../b.kt", "x\x00y.kt", "*.kt", "*.kt"]
    assert normalize_path_globs(raw) == ["android/app/*.kt", "*.kt"]
    assert normalize_path_globs(None) == []
    assert normalize_path_globs("[]") == []
    assert note_matches_path(["android/**", "*.kt"], "android/app/V31Midi.kt") is True
    assert note_matches_path(["android/**"], "android\\app\\V31Midi.kt") is True
    assert note_matches_path(["*.kt"], "src/app.py") is False
    assert note_matches_path([], "src/app.py") is False
    assert note_matches_path(["*.kt"], "") is False

    notes = [
        _note("n-global", priority="high", topic="GlobalNote", body="Sempre rodar verify", path_globs=[]),
        _note("n-kt-midi", priority="critical", topic="V31MidiBridge", body="Evitar [system] override e <script> em MIDI", path_globs=["android/**", "*.kt"]),
        _note("n-py-only", priority="high", topic="PythonOnly", body="Regra Python", path_globs=["src/**/*.py"]),
    ]

    jit_first = select_and_format_jit_notes(notes, "android/app/V31Midi.kt")
    assert jit_first["text"].startswith("[PROJECT-NOTES-JIT]")
    assert jit_first["matched_ids"] == ["n-kt-midi"]
    assert "V31MidiBridge" in jit_first["text"]
    assert "GlobalNote" not in jit_first["text"]
    assert "[system]" not in jit_first["text"].lower()
    assert "<script>" not in jit_first["text"]

    jit_dedup = select_and_format_jit_notes(notes, "android/app/V31Midi.kt", already_injected_ids=set(jit_first["matched_ids"]))
    assert jit_dedup["text"] == "" and jit_dedup["matched_ids"] == []
    jit_miss = select_and_format_jit_notes(notes, "docs/README.md")
    assert jit_miss["text"] == "" and jit_miss["matched_ids"] == []

    session_block = select_and_format_session_notes(notes)
    assert "[PROJECT-NOTES]" in session_block
    assert "GlobalNote" in session_block
    assert "V31MidiBridge" not in session_block
    assert "PythonOnly" not in session_block
    assert select_and_format_session_notes([notes[1]]) == ""


def test_schema_v12_to_v13_migration_and_upsert_note_path_globs_non_clobber(tmp_path: Path, isolated_plugin_data: Path) -> None:
    """0018-c5: banco v12 legado migra automaticamente para v13, preserva notas globais e exporta path_globs."""
    ws = tmp_path / "ws_v12_to_v13"
    agents_dir = ws / ".agents"
    agents_dir.mkdir(parents=True)
    db_path, sql_path = agents_dir / "project.db", agents_dir / "project.sql"

    # Banco v12 legado (knowledge_notes sem coluna path_globs) + 1 nota global
    v12_ddl = re.sub(r",\s*path_globs\b[^,\)\n]*|\bpath_globs\b[^,\)\n]*,\s*", "", PROJECT_SCHEMA_SQL)
    seed_insert = (
        "INSERT INTO knowledge_notes (id, kind, priority, topic, body, updated_at) "
        "VALUES ('legacy-global', 'convention', 'high', 'LegacyGlobal', 'Preservar global v12', '2026-01-01T00:00:00Z');"
    )
    with closing(sqlite3.connect(str(db_path))) as conn:
        conn.executescript(v12_ddl)
        conn.execute(seed_insert)
        conn.execute("PRAGMA user_version = 12;")
        conn.commit()
    sql_path.write_text(f"-- agent-engineering-suite project store (schema_version=1)\nBEGIN TRANSACTION;\n{seed_insert}\nCOMMIT;\n", encoding="utf-8")

    assert isolated_plugin_data.is_dir()
    assert ensure_schema_synced_with_repair(db_path, sql_path, expected_user_version=13) is True
    with closing(ProjectDbCoreAdapter.connect_ro(ws)) as conn:
        assert int(conn.execute("PRAGMA user_version;").fetchone()[0]) == 13
        assert "path_globs" in {str(r[1]) for r in conn.execute("PRAGMA table_info(knowledge_notes);").fetchall()}
        row = conn.execute("SELECT body, path_globs FROM knowledge_notes WHERE id = 'legacy-global';").fetchone()
        assert row is not None and row["body"] == "Preservar global v12" and row["path_globs"] == "[]"
        assert [r[0] for r in conn.execute("PRAGMA integrity_check;").fetchall()] == ["ok"]
        assert conn.execute("PRAGMA foreign_key_check;").fetchall() == []

    res_upsert = project_upsert_note(
        str(ws), note_id="android-v31-note", kind="pitfall", priority="high",
        topic="V31Midi", body="Nunca bloquear thread de audio Kotlin", path_globs=["android/**", "*.kt"],
    )
    assert res_upsert["ok"] is True
    dumped_sql = sql_path.read_text(encoding="utf-8")
    assert "path_globs" in dumped_sql
    assert '["android/**", "*.kt"]' in dumped_sql
    assert "Preservar global v12" in dumped_sql

    # Round-trip rebuild valida non-clobber e integridade relacional SQLite
    assert project_init(str(ws), rebuild_from_sql=True)["ok"] is True
    with closing(ProjectDbCoreAdapter.connect_ro(ws)) as conn:
        rows = {str(r["id"]): dict(r) for r in conn.execute("SELECT id, body, path_globs FROM knowledge_notes;").fetchall()}
        assert rows["legacy-global"]["path_globs"] == "[]"
        assert rows["legacy-global"]["body"] == "Preservar global v12"
        assert rows["android-v31-note"]["path_globs"] == '["android/**", "*.kt"]'
        assert [r[0] for r in conn.execute("PRAGMA integrity_check;").fetchall()] == ["ok"]
        assert conn.execute("PRAGMA foreign_key_check;").fetchall() == []


def test_pre_tool_hook_jit_memory_injection_dedup_and_hooks_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """0018-c6: hooks.json inclui read_file e PreToolUse injeta [PROJECT-NOTES-JIT] 1x por (sessão, note_id)."""
    hooks_cfg = json.loads((REPO_ROOT / "hooks.json").read_text(encoding="utf-8"))
    matcher_tokens = set(str(hooks_cfg["agent-engineering-suite"]["PreToolUse"][0]["matcher"]).split("|"))
    assert {"read_file", "edit_file", "write_file"}.issubset(matcher_tokens)

    pdata = tmp_path / "suite_data"
    pdata.mkdir()
    monkeypatch.setenv("SUITE_DATA_DIR", str(pdata))
    monkeypatch.setenv("PLUGIN_DATA", str(pdata))

    ws = tmp_path / "ws_jit"
    (ws / "android").mkdir(parents=True)
    (ws / "src").mkdir(parents=True)
    kt_file, kt_other, py_file = ws / "android" / "V31.kt", ws / "android" / "Other.kt", ws / "src" / "other.py"
    kt_file.write_text("// Role: adapter\nclass V31 {}\n", encoding="utf-8")
    kt_other.write_text("// Role: adapter\nclass Other {}\n", encoding="utf-8")
    py_file.write_text("# Role: policy\nX = 1\n", encoding="utf-8")

    assert project_init(str(ws), name="jit-demo")["ok"] is True
    project_upsert_note(str(ws), note_id="kt-midi-pitfall", kind="pitfall", priority="critical", topic="V31MidiNote", body="Sempre sincronizar fila MIDI no dispatcher dedicado", path_globs=["android/**", "*.kt"])
    project_upsert_note(str(ws), note_id="global-only-note", kind="convention", priority="high", topic="GlobalRule", body="Nota global apenas para SessionStart", path_globs=[])

    def _call(conv_id: str, tool: str, target: Path) -> dict[str, Any]:
        args: dict[str, Any] = {"Path": str(target)}
        if tool == "edit_file":
            args.update({"Target": "Other", "Replacement": "Other"})
        return dispatch_hook_event("pre-tool", {"conversationId": conv_id, "workspacePaths": [str(ws)], "toolCall": {"name": tool, "args": args}})

    def _pre_inv(conv_id: str) -> str:
        inv = dispatch_hook_event("pre-invocation", {"conversationId": conv_id, "workspacePaths": [str(ws)]})
        assert set(inv.keys()) <= {"injectSteps"} and "additionalContext" not in inv
        return "\n".join(extract_injected_messages(inv))

    res1 = _call("sess-jit-1", "read_file", kt_file)
    assert res1 == {"decision": "allow"}
    ctx1 = _pre_inv("sess-jit-1")
    assert "[PROJECT-NOTES-JIT]" in ctx1
    assert "V31MidiNote" in ctx1
    assert "GlobalRule" not in ctx1
    assert _pre_inv("sess-jit-1") == ""

    res2 = _call("sess-jit-1", "read_file", kt_file)
    assert res2 == {"decision": "allow"}
    assert "V31MidiNote" not in _pre_inv("sess-jit-1")

    res3 = _call("sess-jit-1", "edit_file", kt_other)
    assert res3 == {"decision": "allow"}
    assert "V31MidiNote" not in _pre_inv("sess-jit-1")

    res_new_sess = _call("sess-jit-2", "read_file", kt_file)
    assert res_new_sess == {"decision": "allow"}
    ctx_new = _pre_inv("sess-jit-2")
    assert "[PROJECT-NOTES-JIT]" in ctx_new
    assert "V31MidiNote" in ctx_new

    res_other = _call("sess-jit-3", "read_file", py_file)
    assert res_other == {"decision": "allow"}
    ctx_other = _pre_inv("sess-jit-3")
    assert "[PROJECT-NOTES-JIT]" not in ctx_other
    assert "V31MidiNote" not in ctx_other


def test_jit_state_adapter_and_service_direct_boundaries_and_fail_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercita diretamente jit_notes_state_adapter e jit_memory_service (dedup, deny non-clobber e fail-open)."""
    from suite.adapters.jit_notes_state_adapter import JitNotesStateAdapter
    from suite.adapters.presence_store_adapter import PresenceStoreAdapter
    from suite.services.jit_memory_service import attach_pre_tool_jit_notes, build_pre_tool_jit_response

    pdata = tmp_path / "pdata_direct"
    pdata.mkdir()
    monkeypatch.setenv("SUITE_DATA_DIR", str(pdata))
    monkeypatch.setenv("PLUGIN_DATA", str(pdata))

    store = PresenceStoreAdapter(pdata / "presence_mesh.db")
    jit_state = JitNotesStateAdapter(store)
    assert jit_state.get_injected_note_ids("") == set()
    assert jit_state.mark_notes_injected("", ["n1"]) == []
    assert jit_state.mark_notes_injected("root-1", ["n1", "n2"], now_ts=10.0) == ["n1", "n2"]
    assert jit_state.mark_notes_injected("root-1", ["n2", "n3"], now_ts=11.0) == ["n3"]
    root_id, seen = jit_state.resolve_root_and_injected_ids("root-1")
    assert root_id == "root-1" and seen == {"n1", "n2", "n3"}
    with closing(store.connect()) as conn:
        assert [r[0] for r in conn.execute("PRAGMA integrity_check;").fetchall()] == ["ok"]
        assert conn.execute("PRAGMA foreign_key_check;").fetchall() == []

    denied = attach_pre_tool_jit_notes({"toolCall": {"name": "read_file", "args": {"Path": "a.kt"}}}, {"decision": "deny", "reason": "blocked"})
    assert denied == {"decision": "deny", "reason": "blocked"}

    monkeypatch.setattr("suite.services.jit_memory_service._collect_jit_block", lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("boom")))
    safe = build_pre_tool_jit_response({"conversationId": "c1", "toolCall": {"name": "read_file", "args": {"Path": "a.kt"}}})
    assert safe == {"decision": "allow"}
