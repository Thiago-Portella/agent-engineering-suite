# Role: adapter
"""Testes TDD da política de session bundles, serviço, paridade CLI/MCP, segurança e tmp_clean."""

import json
import math
import os
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

import suite.adapters.workspace_session_adapter as session_adapter
from suite.adapters.workspace_session_adapter import (
    check_presence_db_integrity, collect_session_entries, has_mvi_context_dir,
    read_session_manifest, write_session_manifest,
)
from suite.controllers.mcp_server import dispatch_mcp_tool
from suite.controllers.suite_cli import main as cli_main
from suite.policies.session_bundle_policy import (
    apply_session_update, build_session_manifest, close_session_manifest,
    plan_session_cleanup, validate_session_id,
)
from suite.services.task_workspace_service import tmp_clean
from suite.services.workspace_doctor_service import session_bundle


def _run_cli_inproc(args: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, Any]]:
    capsys.readouterr()
    rc = cli_main(args)
    assert rc in {0, 1}
    return rc, json.loads(capsys.readouterr().out)


def test_validate_session_id_positive_and_negative_boundaries() -> None:
    assert validate_session_id("sess-2026_01.a") == "sess-2026_01.a"
    assert validate_session_id("  feat08  ") == "feat08"
    for bad in ("", "   ", "..", "../escape", "..\\escape", "a/b", "a\\b", ".hidden", "bad space", "x;rm"):
        with pytest.raises(ValueError):
            validate_session_id(bad)


def test_build_and_apply_session_manifest_updates() -> None:
    m_light = build_session_manifest("sess-01", "Implementar Spec 0008", "2026-12-02T10:00:00Z", mode="light")
    m_full = build_session_manifest("sess-02", "Entrega grande", "2026-12-02T10:00:00Z", mode="full")
    assert m_light["session_id"] == "sess-01"
    assert m_light["goal"] == "Implementar Spec 0008"
    assert m_light["mode"] == "light"
    assert m_full["mode"] == "full"
    assert m_light["status"] == "active"
    assert m_light["phase"] == "init"
    assert m_light["created_at"] == "2026-12-02T10:00:00Z"
    assert m_light["files"] == []
    assert len(m_light["events"]) == 1
    assert m_light["events"][0]["type"] == "init"
    with pytest.raises(ValueError):
        build_session_manifest("sess-bad", "G", "2026-12-02T10:00:00Z", mode="turbo")

    m1 = apply_session_update(
        m_light, now_iso="2026-12-02T10:05:00Z", phase="implementing",
        files=["src/pricing.py", "src/pricing.py", "tests/test_pricing.py"], note="Fase Green",
    )
    assert m_light["files"] == []
    assert len(m_light["events"]) == 1
    assert m1["phase"] == "implementing"
    assert m1["updated_at"] == "2026-12-02T10:05:00Z"
    assert m1["files"] == ["src/pricing.py", "tests/test_pricing.py"]
    assert len(m1["events"]) == 2
    assert m1["events"][1]["note"] == "Fase Green"

    m1_more = apply_session_update(m1, now_iso="2026-12-02T10:06:00Z", files=["src/pricing.py"], note="   ")
    assert m1_more["files"] == ["src/pricing.py", "tests/test_pricing.py"]
    assert m1_more["phase"] == "implementing"
    assert "note" not in m1_more["events"][-1]
    for bad_file in ("", ".", "./", "../outside.txt", "/abs/path.txt", "C:\\Windows\\win.ini"):
        with pytest.raises(ValueError):
            apply_session_update(m1, now_iso="2026-12-02T10:07:00Z", files=[bad_file])

    m_done = close_session_manifest(m1, now_iso="2026-12-02T11:00:00Z", status="completed", summary="Certificado")
    assert m_done["status"] == "completed"
    assert m_done["summary"] == "Certificado"
    assert m_done["closed_at"] == "2026-12-02T11:00:00Z"
    assert "closed_at" not in m1
    assert len(m_done["events"]) == 3
    assert m_done["events"][-1]["type"] == "close"
    m_abort = close_session_manifest(m_full, now_iso="2026-12-02T11:01:00Z", status="aborted", summary="Cancelado")
    assert m_abort["status"] == "aborted"

    with pytest.raises(ValueError):
        close_session_manifest(m1, now_iso="2026-12-02T11:02:00Z", status="unknown")
    for closed in (m_done, m_abort):
        with pytest.raises(ValueError):
            apply_session_update(closed, now_iso="2026-12-02T11:10:00Z", phase="late")
        with pytest.raises(ValueError):
            close_session_manifest(closed, now_iso="2026-12-02T11:10:00Z", status="completed")


def test_plan_session_cleanup_exact_boundaries_and_active_protection() -> None:
    day, now_ts = 86400.0, 100.0 * 86400.0
    entries = [
        {"path": ".tmp/sessions/active_ancient", "status": "active", "mtime": now_ts - 90.0 * day},
        {"path": ".tmp/sessions/completed_exact7", "status": "completed", "mtime": now_ts - 7.0 * day},
        {"path": ".tmp/sessions/completed_over7", "status": "completed", "mtime": now_ts - 10.0 * day},
        {"path": ".tmp/sessions/aborted_over7", "status": "aborted", "mtime": now_ts - 8.0 * day},
        {"path": ".tmp/sessions/completed_fresh", "status": "completed", "mtime": now_ts - 2.0 * day},
        {"path": ".tmp/sessions/nan_mtime", "status": "completed", "mtime": math.nan},
        {"path": ".tmp/sessions/inf_mtime", "status": "completed", "mtime": math.inf},
        {"path": ".tmp/sessions/bad_mtime", "status": "completed", "mtime": "not-a-number"},
    ]
    plan = plan_session_cleanup(entries, now_ts=now_ts, session_days=7)
    assert {item["path"] for item in plan["remove"]} == {".tmp/sessions/completed_over7", ".tmp/sessions/aborted_over7"}
    keep = {item["path"]: item["reason"] for item in plan["keep"]}
    assert keep[".tmp/sessions/active_ancient"] == "active_or_protected"
    assert keep[".tmp/sessions/completed_exact7"] == "within_retention_window"
    assert keep[".tmp/sessions/completed_fresh"] == "within_retention_window"
    assert keep[".tmp/sessions/nan_mtime"] == "invalid_timestamp_preserved"
    assert keep[".tmp/sessions/inf_mtime"] == "invalid_timestamp_preserved"
    assert keep[".tmp/sessions/bad_mtime"] == "invalid_timestamp_preserved"
    plan_nan = plan_session_cleanup([entries[2]], now_ts=math.nan, session_days=7)
    assert plan_nan["remove"] == [] and plan_nan["keep"][0]["reason"] == "invalid_timestamp_preserved"
    assert plan_session_cleanup([], now_ts=now_ts, session_days=7) == {"remove": [], "keep": []}


@settings(max_examples=20, deadline=None)
@given(
    status=st.sampled_from(["active", "completed", "aborted", "closed"]),
    age_days=st.floats(min_value=0.0, max_value=60.0, allow_nan=False, allow_infinity=False),
    limit_days=st.integers(min_value=1, max_value=30),
)
def test_property_plan_session_cleanup_invariants(status: str, age_days: float, limit_days: int) -> None:
    day, now_ts = 86400.0, 1000.0 * 86400.0
    plan = plan_session_cleanup([{"path": ".tmp/sessions/s1", "status": status, "mtime": now_ts - age_days * day}], now_ts=now_ts, session_days=limit_days)
    should_remove = (status in {"completed", "aborted", "closed"}) and (age_days > float(limit_days))
    assert (len(plan["remove"]) == 1) is should_remove
    assert (len(plan["keep"]) == 1) is (not should_remove)


def test_session_bundle_service_lifecycle_and_traversal_guards(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        session_bundle(str(tmp_path), "update", "ghost-1", phase="coding")
    with pytest.raises(FileNotFoundError):
        session_bundle(str(tmp_path), "close", "ghost-1", status="completed")
    assert not (tmp_path / ".tmp" / "sessions" / "ghost-1").exists()

    init_res = session_bundle(str(tmp_path), "init", "spec0008", goal="Ajustar regra", mode="full")
    manifest_file = tmp_path / ".tmp" / "sessions" / "spec0008" / ".manifest.json"
    assert init_res["ok"] is True
    assert manifest_file.is_file()
    upd_res = session_bundle(str(tmp_path), "update", "spec0008", phase="implementing", files=["src/pricing.py"], note="Ok")
    assert upd_res["ok"] is True
    close_res = session_bundle(str(tmp_path), "close", "spec0008", status="completed", summary="Done")
    assert close_res["ok"] is True
    raw_closed = json.loads(manifest_file.read_text(encoding="utf-8"))
    assert raw_closed["status"] == "completed"
    assert raw_closed["files"] == ["src/pricing.py"]

    closed_snapshot = manifest_file.read_text(encoding="utf-8")
    with pytest.raises(ValueError):
        session_bundle(str(tmp_path), "update", "spec0008", phase="after")
    with pytest.raises(ValueError):
        session_bundle(str(tmp_path), "close", "spec0008", status="aborted")
    assert manifest_file.read_text(encoding="utf-8") == closed_snapshot

    for bad_id in ("../escape", "a/b", "..\\win"):
        with pytest.raises(ValueError):
            session_bundle(str(tmp_path), "init", bad_id, goal="malicious")
    session_bundle(str(tmp_path), "init", "active-trav", goal="G")
    for bad_file in ("../outside.txt", "/abs/path.txt", "C:\\Windows\\win.ini"):
        with pytest.raises(ValueError):
            session_bundle(str(tmp_path), "update", "active-trav", files=[bad_file])


def test_session_bundle_cli_mcp_parity_and_tmp_clean_integration(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ws_cli, ws_mcp = tmp_path / "ws_cli", tmp_path / "ws_mcp"
    ws_cli.mkdir()
    ws_mcp.mkdir()

    rc_i, c_init = _run_cli_inproc(["session", "init", "--workspace", str(ws_cli), "--session-id", "s1", "--goal", "G1", "--mode", "light"], capsys)
    m_init = dispatch_mcp_tool("session_bundle", {"workspace": str(ws_mcp), "action": "init", "session_id": "s1", "goal": "G1", "mode": "light"})
    assert rc_i == 0 and set(c_init.keys()) == set(m_init.keys()) and c_init["manifest"]["mode"] == "light"
    rc_u, c_upd = _run_cli_inproc(["session", "update", "--workspace", str(ws_cli), "--session-id", "s1", "--phase", "implementing", "--files", "src/pricing.py"], capsys)
    m_upd = dispatch_mcp_tool("session_bundle", {"workspace": str(ws_mcp), "action": "update", "session_id": "s1", "phase": "implementing", "files": ["src/pricing.py"]})
    assert rc_u == 0 and set(c_upd.keys()) == set(m_upd.keys()) and c_upd["manifest"]["files"] == ["src/pricing.py"]
    rc_c, c_cls = _run_cli_inproc(["session", "close", "--workspace", str(ws_cli), "--session-id", "s1", "--status", "completed", "--summary", "Done"], capsys)
    m_cls = dispatch_mcp_tool("session_bundle", {"workspace": str(ws_mcp), "action": "close", "session_id": "s1", "status": "completed", "summary": "Done"})
    assert rc_c == 0 and set(c_cls.keys()) == set(m_cls.keys()) and c_cls["manifest"]["status"] == "completed"

    rc_err, err_out = _run_cli_inproc(["session", "update", "--workspace", str(ws_cli), "--session-id", "s1", "--phase", "late"], capsys)
    assert rc_err == 1 and err_out["ok"] is False
    rc_miss, miss_out = _run_cli_inproc(["session", "close", "--workspace", str(ws_cli), "--session-id", "missing-id"], capsys)
    assert rc_miss == 1 and miss_out["ok"] is False and not (ws_cli / ".tmp" / "sessions" / "missing-id").exists()
    _run_cli_inproc(["session", "init", "--workspace", str(ws_cli), "--session-id", "s2", "--goal", "G2"], capsys)
    rc_ab, ab_out = _run_cli_inproc(["session", "close", "--workspace", str(ws_cli), "--session-id", "s2", "--status", "aborted", "--summary", "Stop"], capsys)
    assert rc_ab == 0 and ab_out["manifest"]["status"] == "aborted"

    ws_clean = tmp_path / "ws_clean"
    ws_clean.mkdir()
    for sid, close_it in (("active_30d", False), ("completed_10d", True), ("completed_2d", True)):
        session_bundle(str(ws_clean), "init", sid, goal=sid)
        if close_it:
            session_bundle(str(ws_clean), "close", sid, status="completed", summary="Done")
    now = os.path.getmtime(ws_clean / ".tmp" / "sessions" / "completed_2d" / ".manifest.json")
    for sid, age_d in (("active_30d", 30), ("completed_10d", 10), ("completed_2d", 2)):
        sdir = ws_clean / ".tmp" / "sessions" / sid
        os.utime(sdir / ".manifest.json", (now - age_d * 86400.0, now - age_d * 86400.0))
        os.utime(sdir, (now - age_d * 86400.0, now - age_d * 86400.0))

    dry_res = tmp_clean(str(ws_clean), external_days=7, task_days=30, session_days=7, dry_run=True)
    assert dry_res["ok"] is True and [i["session_id"] for i in dry_res["removed"]] == ["completed_10d"]
    assert {i["session_id"] for i in dry_res["kept"]} == {"active_30d", "completed_2d"}
    assert (ws_clean / ".tmp" / "sessions" / "completed_10d").is_dir()
    real_res = tmp_clean(str(ws_clean), external_days=7, task_days=30, session_days=7, dry_run=False)
    assert real_res["ok"] is True
    assert (ws_clean / ".tmp" / "sessions" / "active_30d").is_dir() and (ws_clean / ".tmp" / "sessions" / "completed_2d").is_dir()
    assert not (ws_clean / ".tmp" / "sessions" / "completed_10d").exists()


def test_workspace_session_adapter_direct_io_and_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert has_mvi_context_dir(str(tmp_path)) is False
    (tmp_path / ".oac.json").write_text("{}\n", encoding="utf-8")
    assert has_mvi_context_dir(str(tmp_path)) is True
    manifest = build_session_manifest("direct-01", "Teste direto", "2026-12-02T12:00:00Z")
    assert write_session_manifest(str(tmp_path), "direct-01", manifest).is_file()
    assert read_session_manifest(str(tmp_path), "direct-01")["goal"] == "Teste direto"
    entries, _ = collect_session_entries(str(tmp_path))
    assert any(e["session_id"] == "direct-01" for e in entries)
    with pytest.raises(FileNotFoundError):
        read_session_manifest(str(tmp_path), "nao-existe")

    monkeypatch.setattr(session_adapter, "presence_db_path", lambda: tmp_path / "missing.db")
    assert check_presence_db_integrity()["ok"] is True
    valid_db = tmp_path / "valid.db"
    conn = sqlite3.connect(valid_db)
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
    conn.commit()
    conn.close()
    monkeypatch.setattr(session_adapter, "presence_db_path", lambda: valid_db)
    valid_check = check_presence_db_integrity()
    assert valid_check["exists"] is True and valid_check["ok"] is True and valid_check["integrity"].lower() == "ok"
    corrupt_db = tmp_path / "corrupt.db"
    corrupt_db.write_bytes(b"corrupted-sqlite-content")
    monkeypatch.setattr(session_adapter, "presence_db_path", lambda: corrupt_db)
    corrupt_check = check_presence_db_integrity()
    assert corrupt_check["exists"] is True and corrupt_check["ok"] is False and corrupt_check["error"] != ""
