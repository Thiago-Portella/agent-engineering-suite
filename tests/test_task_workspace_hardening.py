# Role: adapter
"""Testes determinísticos de regressão e hardening do grafo de tarefas, limpeza .tmp e CLI."""

import json
import os
from pathlib import Path
from typing import Any

import pytest

from suite.controllers.mcp_server import dispatch_mcp_tool
from suite.controllers.suite_cli import main as cli_main
from suite.policies.task_graph_policy import (
    extract_subtask_files,
    normalize_target_path,
    select_ready_batch,
)
from suite.services.task_workspace_service import tasks_complete, tasks_ready, tasks_status, tmp_clean


def _v2_sub(sub_id: str, status: str, deps: list[str], files: list[str], agent: str = "coder") -> dict[str, Any]:
    return {
        "id": sub_id,
        "status": status,
        "depends_on": deps,
        "files": files,
        "parallel": True,
        "suggested_agent": agent,
        "agent_id": None,
        "context_files": [{"path": "docs/ARCHITECTURE.md", "lines": "1-20", "reason": "Guia"}],
        "reference_files": [],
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


def test_case_normalized_and_normpath_disjointness() -> None:
    assert normalize_target_path(".") == ""
    assert normalize_target_path("./src/sub/../App.py/") == "src/App.py"
    assert normalize_target_path("   ") == ""

    subtasks = [
        {"id": "01", "status": "pending", "depends_on": [], "files": ["src/App.py"], "parallel": True},
        {"id": "02", "status": "pending", "depends_on": [], "files": ["src/sub/../app.py"], "parallel": True},
        {"id": "03", "status": "pending", "depends_on": [], "files": ["src/other.py"], "parallel": True},
    ]
    res = select_ready_batch(subtasks, max_parallel=4)
    assert [item["id"] for item in res["batch"]] == ["01", "03"]
    assert len(res["deferred_conflicts"]) == 1
    conflict = res["deferred_conflicts"][0]
    assert conflict["id"] == "02"
    assert conflict["conflicts_with"] == "01"
    assert conflict["files"] == ["src/app.py"]


def test_extract_and_conflict_across_files_deliverables_and_target_files() -> None:
    subtask_mixed = {
        "files": [],
        "deliverables": ["src/a.py"],
        "target_files": ["src/A.py", "src/b.py"],
    }
    assert extract_subtask_files(subtask_mixed) == ["src/a.py", "src/b.py"]

    subtasks = [
        {"id": "01", "status": "pending", "depends_on": [], "files": [], "deliverables": ["src/a.py"], "parallel": True},
        {"id": "02", "status": "pending", "depends_on": [], "files": ["src/a.py"], "parallel": True},
        {"id": "03", "status": "pending", "depends_on": [], "target_files": ["src/c.py"], "parallel": True},
    ]
    res = select_ready_batch(subtasks, max_parallel=4)
    assert [item["id"] for item in res["batch"]] == ["01", "03"]
    assert len(res["deferred_conflicts"]) == 1
    assert res["deferred_conflicts"][0] == {
        "id": "02",
        "conflicts_with": "01",
        "files": ["src/a.py"],
    }


def test_in_progress_conflict_and_serial_isolation() -> None:
    subtasks = [
        {"id": "01", "status": "in_progress", "depends_on": [], "files": ["src/Core.py"], "parallel": True},
        {"id": "02", "status": "pending", "depends_on": [], "files": ["src/core.py"], "parallel": True},
        {"id": "03", "status": "pending", "depends_on": [], "files": ["src/serial.py"], "parallel": False},
        {"id": "04", "status": "pending", "depends_on": [], "files": ["src/free.py"], "parallel": True},
    ]
    res = select_ready_batch(subtasks, max_parallel=4)
    assert [item["id"] for item in res["batch"]] == ["04"]
    assert res["deferred_conflicts"] == [
        {"id": "02", "conflicts_with": "01", "files": ["src/core.py"]},
    ]

    # Com subtask 'active' em execução, subtask serial também fica bloqueada
    active_serial = [
        {"id": "01", "status": "active", "depends_on": [], "files": ["src/a.py"], "parallel": True},
        {"id": "02", "status": "pending", "depends_on": [], "files": ["src/b.py"], "parallel": False},
    ]
    res_active = select_ready_batch(active_serial, max_parallel=2)
    assert res_active["batch"] == []
    assert res_active["deferred_conflicts"] == []


def test_tmp_clean_protects_active_subtask_inside_old_completed_task(tmp_path: Path) -> None:
    old_ts = 1_000_000.0
    protected_dir = _write_feature_workspace(
        tmp_path,
        "completed_with_active_sub",
        [_v2_sub("01", "completed", [], ["a.py"]), _v2_sub("02", "active", ["01"], ["b.py"])],
        status="completed",
    )
    for target in (
        protected_dir / "task.json",
        protected_dir / "subtask_01.json",
        protected_dir / "subtask_02.json",
        protected_dir,
    ):
        os.utime(target, (old_ts, old_ts))

    dry_res = tmp_clean(str(tmp_path), external_days=7, task_days=30, dry_run=True)
    assert dry_res["ok"] is True
    assert dry_res["removed"] == []
    assert any(item["path"] == ".tmp/tasks/completed_with_active_sub" for item in dry_res["kept"])

    apply_res = tmp_clean(str(tmp_path), external_days=7, task_days=30, dry_run=False)
    assert apply_res["ok"] is True
    assert apply_res["removed_count"] == 0
    assert protected_dir.exists()


def test_cli_structured_error_handling_for_traversal_and_missing_feature(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()
    rc_traversal = cli_main(["tasks", "status", "--workspace", str(tmp_path), "--feature", "../escape"])
    out_traversal = json.loads(capsys.readouterr().out)
    assert rc_traversal == 1
    assert out_traversal["ok"] is False
    assert isinstance(out_traversal["error"], str) and len(out_traversal["error"]) > 0

    rc_missing = cli_main(["tasks", "status", "--workspace", str(tmp_path), "--feature", "nao_existe"])
    out_missing = json.loads(capsys.readouterr().out)
    assert rc_missing == 1
    assert out_missing["ok"] is False
    assert isinstance(out_missing["error"], str) and len(out_missing["error"]) > 0

    rc_ready_missing = cli_main(["tasks", "ready", "--workspace", str(tmp_path), "--feature", "../escape"])
    out_ready_missing = json.loads(capsys.readouterr().out)
    assert rc_ready_missing == 1
    assert out_ready_missing["ok"] is False
    assert isinstance(out_ready_missing["error"], str) and len(out_ready_missing["error"]) > 0


def test_schema_v2_rejection_and_agent_id_persistence_across_service_cli_mcp(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_feature_workspace(
        tmp_path,
        "bad_schema",
        [
            {"id": "01", "status": "pending", "depends_on": [], "files": ["a.py"]},
            {
                "id": "02",
                "status": "pending",
                "depends_on": [],
                "files": ["b.py"],
                "suggested_agent": "coder",
                "context_files": ["docs/ARCHITECTURE.md"],
            },
        ],
    )
    st_bad = tasks_status(str(tmp_path), "bad_schema")
    assert st_bad["ok"] is False
    assert len(st_bad["schema_errors"]) == 2

    rd_bad = tasks_ready(str(tmp_path), "bad_schema", max_parallel=2)
    assert rd_bad["ok"] is False
    assert len(rd_bad["schema_errors"]) == 2
    assert rd_bad["batch"] == []

    _write_feature_workspace(
        tmp_path,
        "agent_track",
        [
            _v2_sub("01", "pending", [], ["a.py"], agent="coder"),
            _v2_sub("02", "pending", [], ["b.py"], agent="test-engineer"),
            _v2_sub("03", "pending", [], ["c.py"], agent="doc-writer"),
        ],
    )
    svc_res = tasks_complete(str(tmp_path), "agent_track", "01", "via service", agent_id="coder-wave1")
    assert svc_res["ok"] is True
    sub1 = json.loads((tmp_path / ".tmp/tasks/agent_track/subtask_01.json").read_text(encoding="utf-8"))
    assert sub1["agent_id"] == "coder-wave1"
    assert sub1["suggested_agent"] == "coder"

    capsys.readouterr()
    rc_cli = cli_main(
        [
            "tasks",
            "complete",
            "--workspace",
            str(tmp_path),
            "--feature",
            "agent_track",
            "--subtask",
            "02",
            "--summary",
            "via cli",
            "--agent-id",
            "coder-wave1",
        ]
    )
    out_cli = json.loads(capsys.readouterr().out)
    assert rc_cli == 0 and out_cli["ok"] is True
    sub2 = json.loads((tmp_path / ".tmp/tasks/agent_track/subtask_02.json").read_text(encoding="utf-8"))
    assert sub2["agent_id"] == "coder-wave1"
    assert sub2["suggested_agent"] == "test-engineer"

    mcp_res = dispatch_mcp_tool(
        "tasks_complete",
        {
            "workspace": str(tmp_path),
            "feature": "agent_track",
            "subtask_id": "03",
            "summary": "via mcp",
            "agent_id": "coder-wave1",
        },
    )
    assert mcp_res["ok"] is True
    sub3 = json.loads((tmp_path / ".tmp/tasks/agent_track/subtask_03.json").read_text(encoding="utf-8"))
    assert sub3["agent_id"] == "coder-wave1"
    assert sub3["suggested_agent"] == "doc-writer"
