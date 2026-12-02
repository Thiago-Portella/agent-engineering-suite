# Role: adapter
"""Testes determinísticos da política de grafo de tarefas, limpeza de .tmp, serviço e paridade CLI/MCP."""

import json
import os
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from suite.adapters import tmp_workspace_adapter
from suite.controllers.mcp_server import dispatch_mcp_tool
from suite.controllers.suite_cli import main as cli_main
from suite.policies.task_graph_policy import (
    evaluate_task_graph,
    extract_subtask_files,
    plan_tmp_cleanup,
    select_ready_batch,
)
from suite.services.task_workspace_service import tasks_complete, tasks_ready, tasks_status, tmp_clean


def _run_cli_inproc(args: list[str], capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    capsys.readouterr()
    rc = cli_main(args)
    assert rc in {0, 1}
    return json.loads(capsys.readouterr().out)


def _v2_sub(sub_id: str, status: str, deps: list[str], files: list[str], parallel: bool = True, agent: str = "coder") -> dict[str, Any]:
    return {
        "id": sub_id,
        "status": status,
        "depends_on": deps,
        "files": files,
        "parallel": parallel,
        "suggested_agent": agent,
        "agent_id": None,
        "context_files": [{"path": "docs/ARCHITECTURE.md", "lines": "1-30", "reason": "Mapa"}],
        "reference_files": [{"path": "specs/0007-behaviour.md", "lines": "10-20", "reason": "Spec"}],
    }


def _write_feature_workspace(ws: Path, feature: str, subtasks: list[dict[str, Any]], status: str = "active") -> Path:
    fdir = ws / ".tmp" / "tasks" / feature
    fdir.mkdir(parents=True, exist_ok=True)
    completed = sum(1 for s in subtasks if s.get("status") == "completed")
    task_doc = {"feature": feature, "status": status, "total_subtasks": len(subtasks), "completed_count": completed}
    (fdir / "task.json").write_text(json.dumps(task_doc, indent=2), encoding="utf-8")
    for idx, sub in enumerate(subtasks, start=1):
        (fdir / f"subtask_{idx:02d}.json").write_text(json.dumps(sub, indent=2), encoding="utf-8")
    return fdir


def test_evaluate_task_graph_counts_and_cycle_detection() -> None:
    subtasks = [
        {"id": "01", "status": "completed", "depends_on": [], "files": ["a.py"]},
        {"id": "02", "status": "in_progress", "depends_on": ["01"], "files": ["b.py"]},
        {"id": "03", "status": "pending", "depends_on": ["01"], "files": ["c.py"]},
        {"id": "04", "status": "pending", "depends_on": ["02"], "files": ["d.py"]},
        {"id": "05", "status": "blocked", "depends_on": [], "files": ["e.py"]},
    ]
    report = evaluate_task_graph(subtasks)
    assert report["total"] == 5
    assert report["completed"] == 1
    assert report["in_progress"] == 1
    assert report["pending"] == 2
    assert report["blocked"] == 1
    assert report["percent"] == 20.0
    assert report["has_cycle"] is False
    assert report["cycle_nodes"] == []
    assert report["missing_dependencies"] == []

    missing_rep = evaluate_task_graph([{"id": "01", "status": "pending", "depends_on": ["99"], "files": ["a.py"]}])
    assert missing_rep["missing_dependencies"] == [{"id": "01", "missing_dependency": "99"}]

    cyclic = [
        {"id": "01", "status": "pending", "depends_on": ["02"], "files": ["a.py"]},
        {"id": "02", "status": "pending", "depends_on": ["03"], "files": ["b.py"]},
        {"id": "03", "status": "pending", "depends_on": ["01"], "files": ["c.py"]},
    ]
    cyc_report = evaluate_task_graph(cyclic)
    assert cyc_report["has_cycle"] is True
    assert set(cyc_report["cycle_nodes"]) == {"01", "02", "03"}
    assert evaluate_task_graph([])["total"] == 0


def test_select_ready_batch_disjoint_files_serial_and_limit() -> None:
    subtasks = [
        {"id": "01", "status": "completed", "depends_on": [], "files": ["done.py"], "parallel": True},
        {"id": "02", "status": "pending", "depends_on": ["01"], "files": ["src\\a.py", "src/shared.py"], "parallel": True},
        {"id": "03", "status": "pending", "depends_on": ["01"], "files": ["./src/shared.py", "src/b.py"], "parallel": True},
        {"id": "04", "status": "pending", "depends_on": ["01"], "files": ["src/c.py"], "parallel": True},
        {"id": "05", "status": "pending", "depends_on": ["02"], "files": ["src/d.py"], "parallel": True},
        {"id": "06", "status": "pending", "depends_on": ["01"], "files": ["src/e.py"], "parallel": False},
    ]
    res = select_ready_batch(subtasks, max_parallel=2)
    assert [item["id"] for item in res["batch"]] == ["02", "04"]
    assert len(res["deferred_conflicts"]) == 1
    conflict = res["deferred_conflicts"][0]
    assert conflict["id"] == "03"
    assert conflict["conflicts_with"] == "02"
    assert "src/shared.py" in conflict["files"]

    serial_first = [
        {"id": "10", "status": "pending", "depends_on": [], "files": ["x.py"], "parallel": False},
        {"id": "11", "status": "pending", "depends_on": [], "files": ["y.py"], "parallel": True},
    ]
    assert [item["id"] for item in select_ready_batch(serial_first, max_parallel=4)["batch"]] == ["10"]
    assert select_ready_batch(serial_first, max_parallel=0)["batch"] == []

    # Garante deduplicação e exclusão de caminhos vazios em extract_subtask_files (mata mutante And->Or)
    assert extract_subtask_files({"files": ["", "   ", "src\\a.py", "./src/a.py", "src//b.py/"]}) == [
        "src/a.py",
        "src/b.py",
    ]
    assert extract_subtask_files({"deliverables": ["a.py", "a.py", ""]}) == ["a.py"]
    assert extract_subtask_files({"files": "invalido"}) == []


@settings(max_examples=20, deadline=None)
@given(
    raw_specs=st.lists(
        st.tuples(
            st.lists(st.sampled_from(["src/a.py", "src\\a.py", "./src/b.py", "src/c.py", "src/d.py", "tests/t.py"]), min_size=1, max_size=3),
            st.booleans(),
        ),
        min_size=0,
        max_size=10,
    ),
    max_p=st.integers(min_value=1, max_value=6),
)
def test_property_ready_batch_files_are_strictly_disjoint(raw_specs: list[tuple[list[str], bool]], max_p: int) -> None:
    subtasks = [
        {"id": f"{idx:02d}", "status": "pending", "depends_on": [], "files": files, "parallel": par}
        for idx, (files, par) in enumerate(raw_specs, start=1)
    ]
    batch = select_ready_batch(subtasks, max_parallel=max_p)["batch"]
    assert len(batch) <= max_p
    if any(item.get("parallel") is False for item in batch):
        assert len(batch) == 1
    seen: set[str] = set()
    for item in batch:
        norm_files = {f.replace("\\", "/").lstrip("./") for f in item["files"]}
        assert seen.isdisjoint(norm_files)
        seen.update(norm_files)


def test_plan_tmp_cleanup_boundaries_and_active_protection() -> None:
    day = 86400.0
    now_ts = 100.0 * day
    entries = [
        {"kind": "external_context", "path": ".tmp/external-context/exact7", "mtime": now_ts - 7.0 * day},
        {"kind": "external_context", "path": ".tmp/external-context/old8", "mtime": now_ts - 8.0 * day},
        {"kind": "task", "path": ".tmp/tasks/done_exact30", "mtime": now_ts - 30.0 * day, "status": "completed", "has_in_progress": False},
        {"kind": "task", "path": ".tmp/tasks/done_old31", "mtime": now_ts - 31.0 * day, "status": "completed", "has_in_progress": False},
        {"kind": "task", "path": ".tmp/tasks/active_old", "mtime": now_ts - 90.0 * day, "status": "active", "has_in_progress": False},
        {"kind": "task", "path": ".tmp/tasks/done_inprog", "mtime": now_ts - 90.0 * day, "status": "completed", "has_in_progress": True},
    ]
    plan = plan_tmp_cleanup(entries, now_ts=now_ts, external_days=7, task_days=30)
    remove_paths = {item["path"] for item in plan["remove"]}
    keep_paths = {item["path"] for item in plan["keep"]}
    assert remove_paths == {".tmp/external-context/old8", ".tmp/tasks/done_old31"}
    assert ".tmp/external-context/exact7" in keep_paths
    assert ".tmp/tasks/done_exact30" in keep_paths
    assert ".tmp/tasks/active_old" in keep_paths
    assert ".tmp/tasks/done_inprog" in keep_paths


def test_task_workspace_service_lifecycle_and_path_traversal_guard(tmp_path: Path) -> None:
    _write_feature_workspace(
        tmp_path,
        "wave1",
        [_v2_sub("01", "pending", [], ["a.py"]), _v2_sub("02", "pending", ["01"], ["b.py"])],
    )
    st0 = tasks_status(str(tmp_path), "wave1")
    assert st0["ok"] is True
    assert st0["total"] == 2 and st0["completed"] == 0 and st0["pending"] == 2

    rd0 = tasks_ready(str(tmp_path), "wave1", max_parallel=4)
    assert rd0["ok"] is True
    assert [s["id"] for s in rd0["batch"]] == ["01"]

    c1 = tasks_complete(str(tmp_path), "wave1", "01", "done step 1")
    assert c1["ok"] is True
    assert c1["completed_count"] == 1
    sub1 = json.loads((tmp_path / ".tmp/tasks/wave1/subtask_01.json").read_text(encoding="utf-8"))
    assert sub1["status"] == "completed"
    assert sub1["completion_summary"] == "done step 1"
    assert isinstance(sub1["completed_at"], str) and len(sub1["completed_at"]) > 0

    c2 = tasks_complete(str(tmp_path), "wave1", "02", "done step 2")
    assert c2["ok"] is True
    task_meta = json.loads((tmp_path / ".tmp/tasks/wave1/task.json").read_text(encoding="utf-8"))
    assert task_meta["completed_count"] == 2 and task_meta["status"] == "completed"

    with pytest.raises(ValueError):
        tasks_complete(str(tmp_path), "../escape", "01", "bad")
    with pytest.raises(ValueError):
        tasks_status(str(tmp_path), "..\\escape")
    with pytest.raises(ValueError):
        tmp_workspace_adapter.remove_tmp_entries(str(tmp_path), ["../outside"])
    doc_loaded, subs_loaded = tmp_workspace_adapter.read_feature_workspace(str(tmp_path), "wave1")
    assert doc_loaded["status"] == "completed" and len(subs_loaded) == 2


def test_tmp_clean_dry_run_and_apply_plus_mcp_cli_parity(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    old_ts = 1_000_000.0
    ext_old = tmp_path / ".tmp" / "external-context" / "old_cache.md"
    ext_old.parent.mkdir(parents=True, exist_ok=True)
    ext_old.write_text("stale\n", encoding="utf-8")
    os.utime(ext_old, (old_ts, old_ts))

    done_dir = _write_feature_workspace(
        tmp_path, "old_done", [_v2_sub("01", "completed", [], ["x.py"])], status="completed"
    )
    os.utime(done_dir / "task.json", (old_ts, old_ts))
    os.utime(done_dir, (old_ts, old_ts))

    active_dir = _write_feature_workspace(
        tmp_path, "keep_active", [_v2_sub("01", "pending", [], ["y.py"])]
    )
    os.utime(active_dir / "task.json", (old_ts, old_ts))
    os.utime(active_dir, (old_ts, old_ts))

    dry = tmp_clean(str(tmp_path), external_days=7, task_days=30, dry_run=True)
    assert dry["ok"] is True and dry["dry_run"] is True
    assert len(dry["removed"]) >= 2
    assert ext_old.exists() and done_dir.exists() and active_dir.exists()

    mcp_st = dispatch_mcp_tool("tasks_status", {"workspace": str(tmp_path), "feature": "keep_active"})
    cli_st = _run_cli_inproc(["tasks", "status", "--workspace", str(tmp_path), "--feature", "keep_active"], capsys)
    assert mcp_st == cli_st and mcp_st["total"] == 1

    mcp_rd = dispatch_mcp_tool("tasks_ready", {"workspace": str(tmp_path), "feature": "keep_active", "max_parallel": 2})
    cli_rd = _run_cli_inproc(["tasks", "ready", "--workspace", str(tmp_path), "--feature", "keep_active", "--max-parallel", "2"], capsys)
    assert mcp_rd == cli_rd and [s["id"] for s in mcp_rd["batch"]] == ["01"]

    cli_done = _run_cli_inproc(["tasks", "complete", "--workspace", str(tmp_path), "--feature", "keep_active", "--subtask", "01", "--summary", "ok"], capsys)
    assert cli_done["ok"] is True and cli_done["completed_count"] == 1

    mcp_done = dispatch_mcp_tool("tasks_complete", {"workspace": str(tmp_path), "feature": "keep_active", "subtask_id": "01", "summary": "ok-mcp"})
    assert mcp_done["ok"] is True

    mcp_clean_dry = dispatch_mcp_tool("tmp_clean", {"workspace": str(tmp_path), "external_days": 7, "task_days": 30, "dry_run": True})
    cli_clean_apply = _run_cli_inproc(["tmp", "clean", "--workspace", str(tmp_path), "--external-days", "7", "--task-days", "30"], capsys)
    assert mcp_clean_dry["ok"] is True and cli_clean_apply["ok"] is True
    assert not ext_old.exists() and not done_dir.exists() and active_dir.exists()
