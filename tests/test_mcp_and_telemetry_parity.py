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

    # Paridade estrutural CLI (launcher real em status + in-process nos demais subcomandos) vs MCP
    cli_status = _run_cli_launcher(["status"], isolated_plugin_data)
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
        [str(launcher)],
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
        "suite_status",
        "suite_update",
        "presence_status",
        "check_code_gates",
        "verify_full_suite",
        "record_review_verdict",
        "gate_status",
        "run_mutation_check",
        "telemetry_scan",
        "telemetry_migrate_jsonl",
        "telemetry_verify",
        "telemetry_register_plugin",
        "tasks_status",
        "tasks_ready",
        "tasks_complete",
        "tmp_clean",
        "workspace_doctor",
        "session_bundle",
    }
    assert len(listed_names) == 18
    assert listed_names == expected_mcp_tools
