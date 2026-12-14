# Role: adapter
"""Testes literais do Exemplo Concreto e do Cenário 6: paridade CLI vs MCP, 5 perfis e segurança de telemetria."""

import json
import os
import subprocess
from pathlib import Path

import pytest

from suite.adapters import plugin_data_paths, telemetry_sqlite_adapter
from suite.controllers.mcp_server import handle_jsonrpc_request
from suite.controllers.suite_cli import main as cli_main
from suite.policies.telemetry_profile_policy import classify_software_profile
from suite.services import runtime_env_service as suite_runtime
from suite.services.telemetry_service import telemetry_register_plugin, telemetry_verify

ROOT_DIR = Path(__file__).resolve().parent.parent


def _run_cli_launcher(args: list[str], env_data_dir: Path) -> dict:
    launcher = ROOT_DIR / ("bin/suite-cli.cmd" if os.name == "nt" else "bin/suite-cli")
    env = dict(os.environ)
    env["SUITE_DATA_DIR"] = str(env_data_dir)
    env["PLUGIN_DATA"] = str(env_data_dir)
    env["SUITE_DISABLE_BG_SPAWN"] = "1"
    proc = subprocess.run([str(launcher), *args], cwd=str(ROOT_DIR), env=env, capture_output=True, text=True, check=False)
    assert proc.returncode in {0, 1}, proc.stderr
    return json.loads(proc.stdout)


def _run_cli_inproc(args: list[str], capsys: pytest.CaptureFixture[str]) -> dict:
    capsys.readouterr()
    rc = cli_main(args)
    assert rc in {0, 1}
    return json.loads(capsys.readouterr().out)


def _call_mcp_tool(name: str, arguments: dict) -> dict:
    resp = handle_jsonrpc_request({"jsonrpc": "2.0", "id": 99, "method": "tools/call", "params": {"name": name, "arguments": arguments}})
    assert resp is not None and resp["result"]["isError"] is False
    return json.loads(resp["result"]["content"][0]["text"])


def test_concrete_usage_example_and_cli_mcp_structural_parity(
    tmp_path: Path, isolated_plugin_data: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert plugin_data_paths is not None
    assert telemetry_sqlite_adapter is not None

    # Exemplo concreto literal da Behaviour Spec
    status = suite_runtime.get_suite_status()
    assert status["plugin_name"] == "agent-engineering-suite"
    assert "plugin_data_dir" in status

    # Paridade estrutural CLI vs MCP (launcher real é testado em test_populated_venv_launcher e test_real_mcp_launcher_stdio_roundtrip)
    cli_status = _run_cli_inproc(["status"], capsys)
    mcp_status = _call_mcp_tool("suite_status", {})
    assert set(cli_status.keys()) == set(mcp_status.keys())

    cli_pres = _run_cli_inproc(["presence", "status", "--workspace", str(tmp_path)], capsys)
    mcp_pres = _call_mcp_tool("presence_status", {"workspace": str(tmp_path)})
    assert cli_pres["repo_root"] == mcp_pres["repo_root"]

    sample_py = tmp_path / "calc_policy.py"
    sample_py.write_text("# Role: policy\ndef inc(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
    cli_gate = _run_cli_inproc(["check-gates", "--file-path", str(sample_py)], capsys)
    mcp_gate = _call_mcp_tool("check_code_gates", {"file_path": str(sample_py)})
    assert cli_gate == mcp_gate and cli_gate["ok"] is True


def test_all_5_generalized_telemetry_profiles_and_security_guards(
    tmp_path: Path, isolated_plugin_data: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert classify_software_profile({"has_realtime_or_game": True})["id"] == "REALTIME_ENGINE"
    assert classify_software_profile({"has_desktop_gui": True})["id"] == "DESKTOP_GUI"
    assert classify_software_profile({"has_web_frontend": True})["id"] == "WEB_APP"
    assert classify_software_profile({"has_backend_api": True})["id"] == "BACKEND_API"
    assert classify_software_profile({})["id"] == "CLI_SERVICE"

    proj = tmp_path / "web_proj"
    (proj / "logs").mkdir(parents=True)
    (proj / "mcp" / "telemetry_server").mkdir(parents=True)
    (proj / "package.json").write_text('{"dependencies":{"react":"19.0.0"}}', encoding="utf-8")
    (proj / "logs" / "s1.jsonl").write_text(json.dumps({"category": "USER_BUG_MARKER", "summary": "Bug"}) + "\n", encoding="utf-8")
    srv_file = proj / "mcp" / "telemetry_server" / "server.py"
    srv_file.write_text(
        "# Role: controller\nimport json, sys\nfor ln in sys.stdin:\n    r = json.loads(ln)\n    print(json.dumps({'jsonrpc':'2.0','id':r['id'],'result':{}}), flush=True)\n",
        encoding="utf-8",
    )

    cli_scan = _run_cli_inproc(["telemetry", "scan", str(proj)], capsys)
    mcp_scan = _call_mcp_tool("telemetry_scan", {"project_dir": str(proj)})
    assert cli_scan["detected_profile"]["id"] == mcp_scan["detected_profile"]["id"] == "WEB_APP"

    mig = _call_mcp_tool("telemetry_migrate_jsonl", {"project_dir": str(proj)})
    assert mig["imported_sessions"] == 1

    cli_ver = _run_cli_inproc(["telemetry", "verify", str(proj)], capsys)
    mcp_ver = _call_mcp_tool("telemetry_verify", {"project_dir": str(proj)})
    assert cli_ver == mcp_ver and cli_ver["ok"] is True

    # Bloqueio de path traversal em telemetry_verify e telemetry_register_plugin
    trav = telemetry_verify(str(proj), server_rel="../../outside.py")
    assert trav["ok"] is False
    with pytest.raises(ValueError):
        telemetry_register_plugin("../escape", "Bad", str(srv_file), base_plugins_dir=str(tmp_path / "plugins"))

    reg = telemetry_register_plugin("valid-tel", "Valid Telemetry", str(srv_file), base_plugins_dir=str(tmp_path / "plugins"))
    assert reg["ok"] is True and (tmp_path / "plugins" / "valid-tel" / "plugin.json").is_file()


def test_real_mcp_launcher_stdio_roundtrip(isolated_plugin_data: Path) -> None:
    launcher = ROOT_DIR / ("bin/run-mcp.cmd" if os.name == "nt" else "bin/run-mcp")
    env = dict(os.environ)
    env["SUITE_DATA_DIR"] = str(isolated_plugin_data)
    env["PLUGIN_DATA"] = str(isolated_plugin_data)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["SUITE_DISABLE_BG_SPAWN"] = "1"
    init_req = '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"t","version":"1"}}}\n'
    inited_notif = '{"jsonrpc":"2.0","method":"notifications/initialized","params":{}}\n'
    list_req = '{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}\n'

    with subprocess.Popen(
        [str(launcher), "--fallback-jsonrpc"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=str(ROOT_DIR),
        env=env,
    ) as proc:
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(init_req)
        proc.stdin.flush()
        line1 = proc.stdout.readline()
        proc.stdin.write(inited_notif + list_req)
        proc.stdin.flush()
        line2 = proc.stdout.readline()
        proc.stdin.close()
        proc.wait(timeout=8)

    lines = [json.loads(ln) for ln in (line1, line2) if ln.strip().startswith("{")]
    assert len(lines) >= 2
    tools_msg = next((m for m in lines if "tools" in m.get("result", {})), None)
    assert tools_msg is not None
    listed_names = {t["name"] for t in tools_msg["result"]["tools"]}
    expected_mcp_tools = {
        "suite_status", "suite_update", "presence_status", "check_code_gates",
        "verify_full_suite", "record_review_verdict", "gate_status", "run_mutation_check",
        "telemetry_scan", "telemetry_migrate_jsonl", "telemetry_verify", "telemetry_register_plugin",
        "tasks_status", "tasks_ready", "tasks_complete", "tmp_clean", "workspace_doctor", "session_bundle",
        "code_intel", "workspace_checkpoint",
        "project_init", "project_query", "project_upsert_vision", "project_upsert_spec",
        "project_upsert_criterion", "project_record_decision", "project_upsert_gap",
        "project_sync_modules", "project_upsert_note", "project_migrate_legacy",
    }
    assert len(listed_names) == 30
    assert listed_names == expected_mcp_tools


def test_project_10_tools_cli_mcp_parity(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ws_cli, ws_mcp = tmp_path / "p_cli", tmp_path / "p_mcp"
    for ws in (ws_cli, ws_mcp):
        (ws / "src").mkdir(parents=True)
        (ws / "src" / "app_policy.py").write_text("# Role: policy\ndef ok() -> bool:\n    return True\n", encoding="utf-8")

    pairs = [
        (["project", "init", "--workspace", str(ws_cli), "--name", "demo", "--stack", "python"], "project_init", {"workspace": str(ws_mcp), "name": "demo", "stack": "python"}),
        (["project", "upsert-vision", "--workspace", str(ws_cli), "--id", "V1", "--milestone", "M1", "--domain", "core", "--title", "Visao"], "project_upsert_vision", {"workspace": str(ws_mcp), "id": "V1", "milestone": "M1", "domain": "core", "title": "Visao"}),
        (["project", "upsert-spec", "--workspace", str(ws_cli), "--id", "S1", "--title", "Spec 1", "--status", "active"], "project_upsert_spec", {"workspace": str(ws_mcp), "id": "S1", "title": "Spec 1", "status": "active"}),
        (["project", "upsert-criterion", "--workspace", str(ws_cli), "--id", "C1", "--spec-id", "S1", "--given-when-then", "Given X When Y Then Z"], "project_upsert_criterion", {"workspace": str(ws_mcp), "id": "C1", "spec_id": "S1", "given_when_then": "Given X When Y Then Z"}),
        (["project", "record-decision", "--workspace", str(ws_cli), "--id", "D1", "--title", "Dec 1", "--rationale", "Motivo"], "project_record_decision", {"workspace": str(ws_mcp), "id": "D1", "title": "Dec 1", "rationale": "Motivo"}),
        (["project", "upsert-gap", "--workspace", str(ws_cli), "--id", "G1", "--title", "Gap 1", "--spec-id", "S1", "--blocking", "false"], "project_upsert_gap", {"workspace": str(ws_mcp), "id": "G1", "title": "Gap 1", "spec_id": "S1", "blocking": False}),
        (["project", "sync-modules", "--workspace", str(ws_cli)], "project_sync_modules", {"workspace": str(ws_mcp)}),
        (["project", "upsert-note", "--workspace", str(ws_cli), "--id", "N1", "--kind", "pattern", "--topic", "Padrao", "--body", "Detalhe"], "project_upsert_note", {"workspace": str(ws_mcp), "id": "N1", "kind": "pattern", "topic": "Padrao", "body": "Detalhe"}),
        (["project", "query", "--workspace", str(ws_cli), "--sql", "SELECT id, title FROM specs ORDER BY id"], "project_query", {"workspace": str(ws_mcp), "sql": "SELECT id, title FROM specs ORDER BY id"}),
        (["project", "migrate-legacy", "--workspace", str(ws_cli)], "project_migrate_legacy", {"workspace": str(ws_mcp)}),
    ]
    for cli_args, mcp_name, mcp_args in pairs:
        cli_res = _run_cli_inproc(cli_args, capsys)
        mcp_res = _call_mcp_tool(mcp_name, mcp_args)
        assert cli_res["ok"] is True and mcp_res["ok"] is True
        assert set(cli_res.keys()) == set(mcp_res.keys())


def test_dag_tasks_save_mcp_cli_and_legacy_migration_into_project_db(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sample_tasks = [
        {"id": "01", "title": "Base", "files": ["src/a.py"], "depends_on": [], "status": "pending", "suggested_agent": "coder"},
        {"id": "02", "title": "Final", "files": ["src/b.py"], "depends_on": ["01"], "status": "pending", "suggested_agent": "test-engineer"},
    ]

    # 1) MCP tasks_status(save_tasks=[...]) exige project store (negativo) e persiste após project_init (positivo)
    ws_store = tmp_path / "dag_store"
    ws_store.mkdir()
    no_store = _call_mcp_tool("tasks_status", {"workspace": str(ws_store), "feature": "f-mcp", "save_tasks": sample_tasks})
    assert no_store["ok"] is False and no_store["persisted"] is False
    assert _call_mcp_tool("project_init", {"workspace": str(ws_store), "name": "dag-store"})["ok"] is True
    mcp_saved = _call_mcp_tool("tasks_status", {"workspace": str(ws_store), "feature": "f-mcp", "save_tasks": sample_tasks})
    assert mcp_saved["ok"] is True and mcp_saved["persisted"] is True and mcp_saved["upserted_count"] == 2 and mcp_saved["total"] == 2
    mcp_q = _call_mcp_tool("project_query", {"workspace": str(ws_store), "sql": "SELECT subtask_id FROM tasks WHERE feature='f-mcp' ORDER BY subtask_id"})
    assert [r["subtask_id"] for r in mcp_q["rows"]] == ["01", "02"]
    dep_q = _call_mcp_tool("project_query", {"workspace": str(ws_store), "sql": "SELECT subtask_id, depends_on FROM task_dependencies WHERE feature='f-mcp'"})
    assert dep_q["rows"] == [{"subtask_id": "02", "depends_on": "01"}]

    # 2) CLI suite-cli tasks save --workspace ... --feature ... --tasks-json ... gravando em .agents/project.db
    cli_saved = _run_cli_inproc(["tasks", "save", "--workspace", str(ws_store), "--feature", "f-cli", "--tasks-json", json.dumps(sample_tasks)], capsys)
    assert cli_saved["ok"] is True and cli_saved["persisted"] is True and cli_saved["upserted_count"] == 2
    cli_stat = _run_cli_inproc(["tasks", "status", "--workspace", str(ws_store), "--feature", "f-cli"], capsys)
    assert cli_stat["ok"] is True and cli_stat["total"] == 2
    cli_q = _run_cli_inproc(["project", "query", "--workspace", str(ws_store), "--sql", "SELECT subtask_id FROM tasks WHERE feature='f-cli' ORDER BY subtask_id"], capsys)
    assert [r["subtask_id"] for r in cli_q["rows"]] == ["01", "02"]
    cli_dep = _run_cli_inproc(["project", "query", "--workspace", str(ws_store), "--sql", "SELECT subtask_id, depends_on FROM task_dependencies WHERE feature='f-cli'"], capsys)
    assert cli_dep["rows"] == [{"subtask_id": "02", "depends_on": "01"}]
    bad_cli = _run_cli_inproc(["tasks", "save", "--workspace", str(ws_store), "--feature", "f-cli", "--tasks-json", "{}"], capsys)
    assert bad_cli["ok"] is False

    # 3) project_migrate_legacy importando .tmp/tasks/<feature>/tasks.json para .agents/project.db
    ws_mig = tmp_path / "dag_mig"
    legacy_dir = ws_mig / ".tmp" / "tasks" / "f-leg"
    legacy_dir.mkdir(parents=True)
    (legacy_dir / "tasks.json").write_text(json.dumps({"feature": "f-leg", "subtasks": sample_tasks}), encoding="utf-8")
    mig_res = _call_mcp_tool("project_migrate_legacy", {"workspace": str(ws_mig)})
    assert mig_res["ok"] is True and mig_res["migrated"]["tasks"] == 2
    mig_q = _call_mcp_tool("project_query", {"workspace": str(ws_mig), "sql": "SELECT subtask_id FROM tasks WHERE feature='f-leg' ORDER BY subtask_id"})
    assert [r["subtask_id"] for r in mig_q["rows"]] == ["01", "02"]
    mig_stat = _call_mcp_tool("tasks_status", {"workspace": str(ws_mig), "feature": "f-leg"})
    assert mig_stat["ok"] is True and mig_stat["total"] == 2

