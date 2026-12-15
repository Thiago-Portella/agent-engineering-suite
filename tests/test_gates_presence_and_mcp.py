# Role: adapter
"""Testes determinísticos da Onda 3 compactados <= 250 linhas preservando 100% das asserções."""

import json
import subprocess
import sys
from pathlib import Path

from hypothesis import given
from hypothesis import strategies as st


def test_concrete_usage_example_suite_status() -> None:
    from suite.services import runtime_env_service as suite_runtime

    status = suite_runtime.get_suite_status()
    assert status["plugin_name"] == "agent-engineering-suite"
    assert "plugin_data_dir" in status


@given(stem=st.sampled_from(["utils", "helpers", "common", "shared", "misc"]))
def test_code_hygiene_rejects_forbidden_module_stems_property(stem: str) -> None:
    from suite.policies.code_hygiene_policy import validate_code_hygiene

    code = "# Role: policy\ndef calc(x: int) -> int:\n    return x + 1\n"
    errs = validate_code_hygiene(f"src/app/{stem}.py", code, is_new_file=True)
    assert any("proibido" in e.lower() for e in errs)


def test_scenario_4_pre_tool_gate_catches_python_and_polyglot_violations() -> None:
    from suite.policies.code_hygiene_policy import validate_code_hygiene

    bad_py = "# Role: policy\nimport os\ndef f() -> str:\n    return os.getcwd()\n"
    py_errs = validate_code_hygiene("src/core/calc_policy.py", bad_py, is_new_file=True)
    assert any("os" in e for e in py_errs)

    bad_ts_test = "import { it, expect } from 'vitest';\nit.skip('should work', () => { expect(1).toBe(1); });\n"
    ts_errs = validate_code_hygiene("tests/order.test.ts", bad_ts_test, is_new_file=True)
    assert any("skip" in e.lower() for e in ts_errs)

    bad_ts_prod = "// Role: policy\nimport fs from 'node:fs';\nexport function parse(x: string): number { try { return Number(x); } catch (err) {} }\n"
    ts_prod_errs = validate_code_hygiene("src/domain/price_policy.ts", bad_ts_prod, is_new_file=True)
    assert len(ts_prod_errs) >= 2


def test_scenario_5_multi_stack_stop_gate_recognizes_full_suites_and_rejects_subsets(
    tmp_path: Path, monkeypatch
) -> None:
    from suite.controllers.mcp_server import dispatch_mcp_tool
    from suite.policies.stack_command_policy import is_full_verification_command, suggest_verification_command
    from suite.services.lifecycle_service import dispatch_hook_event

    assert is_full_verification_command("python tools/dev.py check") is True
    assert is_full_verification_command("pytest") is True
    assert is_full_verification_command("pytest -k login") is False
    assert is_full_verification_command("npm test") is True
    assert is_full_verification_command("npm test -- -t subset") is False
    assert is_full_verification_command("cargo test") is True
    assert is_full_verification_command("cargo test specific_case") is False
    assert is_full_verification_command("go test ./...") is True
    assert is_full_verification_command("dotnet test") is True
    assert suggest_verification_command("rust", has_dev_py=False) == "cargo test"

    rust_ws = tmp_path / "rust_proj"
    (rust_ws / "src").mkdir(parents=True)
    (rust_ws / "tests").mkdir(parents=True)
    (rust_ws / "Cargo.toml").write_text('[package]\nname = "demo"\nversion = "0.1.0"\n', encoding="utf-8")
    rs_file = rust_ws / "src" / "pricing_policy.rs"
    content = "// Role: policy\npub fn add(a: i32, b: i32) -> i32 { a + b }\n"
    (rust_ws / "tests" / "pricing_test.rs").write_text("use demo::pricing_policy::add;\n#[test]\nfn covers_add() { assert_eq!(add(1, 2), 3); }\n", encoding="utf-8")

    res_edit = dispatch_hook_event(
        "pre-tool",
        {"conversationId": "conv-rust-1", "workspacePaths": [str(rust_ws)], "toolCall": {"name": "write_file", "args": {"Path": str(rs_file), "Content": content, "Overwrite": True}}},
    )
    assert res_edit["decision"] == "allow"
    rs_file.write_text(content, encoding="utf-8")

    stop_before = dispatch_hook_event("stop", {"conversationId": "conv-rust-1", "workspacePaths": [str(rust_ws)], "terminationReason": "NO_TOOL_CALL"})
    assert stop_before["decision"] == "continue"
    assert "cargo test" in stop_before["reason"]

    dispatch_hook_event("pre-tool", {"conversationId": "conv-rust-1", "workspacePaths": [str(rust_ws)], "toolCall": {"name": "run_command", "args": {"CommandLine": "cargo test single_fn"}}})
    stop_partial = dispatch_hook_event("stop", {"conversationId": "conv-rust-1", "workspacePaths": [str(rust_ws)], "terminationReason": "NO_TOOL_CALL"})
    assert stop_partial["decision"] == "continue"

    dispatch_hook_event("pre-tool", {"conversationId": "conv-rust-1", "workspacePaths": [str(rust_ws)], "toolCall": {"name": "run_command", "args": {"CommandLine": "cargo test"}}})
    # PreToolUse e PostToolUse de run_command solto não limpam dirty_code (Spec 0012)
    assert dispatch_hook_event("stop", {"conversationId": "conv-rust-1", "workspacePaths": [str(rust_ws)], "terminationReason": "NO_TOOL_CALL"})["decision"] == "continue"
    dispatch_hook_event("post-tool", {"conversationId": "conv-rust-1", "workspacePaths": [str(rust_ws)], "toolCall": {"name": "run_command", "args": {"CommandLine": "cargo test"}}})
    assert dispatch_mcp_tool("gate_status", {"workspace": str(rust_ws), "conv_id": "conv-rust-1"})["dirty_code"] is True
    assert dispatch_hook_event("stop", {"conversationId": "conv-rust-1", "workspacePaths": [str(rust_ws)], "terminationReason": "NO_TOOL_CALL"})["decision"] == "continue"

    # Somente verify_full_suite (ou suite-cli verify) limpa dirty_code e destrava para a etapa de revisões
    monkeypatch.setattr("suite.adapters.verification_state_adapter.resolve_real_python_executable", lambda: sys.executable)
    monkeypatch.setattr(
        "suite.adapters.verification_state_adapter.run_silent",
        lambda argv, **kwargs: subprocess.CompletedProcess(argv, 0, stdout="test result: ok. 1 passed; 0 failed\n", stderr=""),
    )
    ver_res = dispatch_mcp_tool("verify_full_suite", {"workspace": str(rust_ws), "conv_id": "conv-rust-1"})
    assert ver_res["ok"] is True
    assert dispatch_mcp_tool("gate_status", {"workspace": str(rust_ws), "conv_id": "conv-rust-1"})["dirty_code"] is False

    # Como rs_file é novo módulo de produção, exige revisão independente assinada por subagentes revisores antes do allow
    spec_ev = {"reachability": ["src/pricing_policy.rs -> cargo test"], "orphans_checked": True, "vision_alignment": "no_vision_doc", "e2e_evidence": "cargo test full workspace pass"}
    for rev_role, sub_id in (("spec-reviewer", "sub-rust-spec"), ("security-reviewer", "sub-rust-sec")):
        dispatch_hook_event("pre-tool", {"conversationId": "conv-rust-1", "workspacePaths": [str(rust_ws)], "toolCall": {"name": "invoke_subagent", "args": {"TypeName": rev_role}}})
        dispatch_hook_event("session-start", {"conversationId": sub_id, "workspacePaths": [str(rust_ws)], "lastUserInput": ""})
        payload = {"workspace": str(rust_ws), "conv_id": sub_id, "reviewer_role": rev_role, "verdict": "APPROVED", "summary": "Rust OK"}
        if rev_role == "spec-reviewer":
            payload["evidence"] = spec_ev
        assert dispatch_mcp_tool("record_review_verdict", payload)["ok"] is True
    stop_after = dispatch_hook_event("stop", {"conversationId": "conv-rust-1", "workspacePaths": [str(rust_ws)], "terminationReason": "NO_TOOL_CALL"})
    assert stop_after["decision"] == "allow"


def test_scenario_1_and_3_presence_mesh_blocks_unaligned_peer_and_keeps_repo_clean(tmp_path: Path) -> None:
    from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter
    from suite.services.lifecycle_service import dispatch_hook_event

    ws = tmp_path / "ws_mesh"
    ProjectDbCoreAdapter.ensure_db(ws)

    start_a = dispatch_hook_event("session-start", {"conversationId": "chat-A", "workspacePaths": [str(ws)], "lastUserInput": "Refatorar"})
    assert start_a == {}

    start_b = dispatch_hook_event("session-start", {"conversationId": "chat-B", "workspacePaths": [str(ws)], "lastUserInput": "Endpoint"})
    assert "injectSteps" in start_b
    assert "chat-A" in json.dumps(start_b)

    blocked = dispatch_hook_event(
        "pre-tool",
        {"conversationId": "chat-B", "workspacePaths": [str(ws)], "toolCall": {"name": "write_file", "args": {"Path": str(ws / "src" / "profile_policy.py"), "Content": "# Role: policy\ndef ok() -> bool:\n    return True\n"}}},
    )
    assert blocked["decision"] == "deny"
    assert "PRESENCE-MESH" in blocked["reason"]

    hs = dispatch_hook_event(
        "pre-tool",
        {"conversationId": "chat-B", "workspacePaths": [str(ws)], "toolCall": {"name": "send_message", "args": {"Recipient": "chat-A", "Message": "Olá! Sou chat-B, vou criar profile_policy.py"}}},
    )
    assert hs["decision"] == "allow"

    allowed = dispatch_hook_event(
        "pre-tool",
        {"conversationId": "chat-B", "workspacePaths": [str(ws)], "toolCall": {"name": "write_file", "args": {"Path": str(ws / "src" / "profile_policy.py"), "Content": "# Role: policy\ndef ok() -> bool:\n    return True\n"}}},
    )
    assert allowed["decision"] == "allow"


def test_scenario_6_parity_between_cli_and_mcp_and_generalized_telemetry(tmp_path: Path) -> None:
    from suite.controllers.mcp_server import handle_jsonrpc_request
    from suite.controllers.suite_cli import main as cli_main

    proj = tmp_path / "web_app"
    (proj / "logs").mkdir(parents=True)
    (proj / "package.json").write_text('{"name":"app","dependencies":{"react":"19.0.0"}}', encoding="utf-8")
    (proj / "logs" / "sess_01.jsonl").write_text(json.dumps({"category": "USER_BUG_MARKER", "summary": "Botão travou", "timestamp_ms": 12345}) + "\n", encoding="utf-8")

    init_resp = handle_jsonrpc_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert init_resp["result"]["serverInfo"]["name"] == "agent-engineering-suite"

    tools_resp = handle_jsonrpc_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
    tool_names = {t["name"] for t in tools_resp["result"]["tools"]}
    assert {"suite_status", "presence_status", "check_code_gates", "run_mutation_check", "telemetry_scan", "telemetry_migrate_jsonl", "telemetry_verify"}.issubset(tool_names)

    scan_mcp = handle_jsonrpc_request({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "telemetry_scan", "arguments": {"project_dir": str(proj)}}})
    scan_payload = json.loads(scan_mcp["result"]["content"][0]["text"])
    assert scan_payload["detected_profile"]["id"] == "WEB_APP"
    assert scan_payload["legacy_jsonl_count"] == 1

    rc = cli_main(["telemetry", "migrate-jsonl", str(proj)])
    assert rc == 0
    assert (proj / "logs" / "telemetry.db").is_file()


def test_mutation_check_kills_mutants_on_sample_module(tmp_path: Path) -> None:
    from suite.services.verification_service import run_incremental_mutation_check

    mod = tmp_path / "discount_policy.py"
    tst = tmp_path / "test_discount_policy.py"
    mod.write_text("# Role: policy\ndef apply_discount(total: int) -> bool:\n    return total >= 100\n", encoding="utf-8")
    tst.write_text(
        "import unittest\nfrom discount_policy import apply_discount\n"
        "class T(unittest.TestCase):\n    def test_bounds(self) -> None:\n"
        "        assert apply_discount(99) is False\n        assert apply_discount(100) is True\n        assert apply_discount(101) is True\n",
        encoding="utf-8",
    )
    res = run_incremental_mutation_check(target_file=str(mod), test_command=f'"{sys.executable}" -m unittest "{tst.name}"', max_mutants=5)
    assert res["success"] is True
    assert res["killed"] >= 1
    assert res["survived"] == []
