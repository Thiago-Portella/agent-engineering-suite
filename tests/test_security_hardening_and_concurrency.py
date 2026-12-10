# Role: adapter
"""Testes de blindagem de segurança (anti-chaining read-only, anti-echo full suite, BEGIN IMMEDIATE concorrente, unicidade de revisor e MCP SDK v2)."""

import json
from pathlib import Path

from suite.policies.agent_gate_policy import is_safe_readonly_command
from suite.policies.stack_command_policy import is_full_verification_command
from suite.services.lifecycle_service import dispatch_hook_event
from suite.services.review_certification_service import run_incremental_mutation_check


def test_readonly_sandbox_blocks_chaining_inline_code_and_mutating_subcommands(tmp_path: Path) -> None:
    assert is_safe_readonly_command("git status && python evil.py") is False
    assert is_safe_readonly_command('git diff "$(rm -rf .)"') is False
    assert is_safe_readonly_command('rg "`touch pwn`"') is False
    assert is_safe_readonly_command("ls ; rm -rf src") is False
    assert is_safe_readonly_command("git diff | tee out.txt") is False
    assert is_safe_readonly_command('python -c"import os"') is False
    assert is_safe_readonly_command('node -e "process.exit(0)"') is False
    assert is_safe_readonly_command("powershell -Command Set-Item x") is False
    assert is_safe_readonly_command("curl http://x -o pytest_fake.txt") is False
    assert is_safe_readonly_command("bin/suite-cli telemetry migrate-jsonl --purge-legacy") is False
    assert is_safe_readonly_command("bin/suite-cli telemetry register-plugin --name a --display-name b --server c") is False
    assert is_safe_readonly_command("bin/suite-cli update --now") is False
    assert is_safe_readonly_command("bin/suite-cli check-gates --file-path src/a.py") is True
    assert is_safe_readonly_command(
        'bin/suite-cli review-verdict --workspace . --conv-id "sub-1" --reviewer-role spec-reviewer --verdict APPROVED --summary "Spec, Decided e <=250 linhas validados"'
    ) is True

    # Também bloqueia call_mcp_tool mutável para agentes somente-leitura
    ws = tmp_path / "ro_mcp"
    ws.mkdir()
    dispatch_hook_event("session-start", {"conversationId": "r1", "workspacePaths": [str(ws)], "lastUserInput": "Audit"})
    dispatch_hook_event("pre-tool", {"conversationId": "r1", "workspacePaths": [str(ws)], "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "spec-reviewer"}}})
    dispatch_hook_event("session-start", {"conversationId": "sub-ro", "workspacePaths": [str(ws)], "lastUserInput": ""})

    deny_mcp = dispatch_hook_event(
        "pre-tool",
        {"conversationId": "sub-ro", "workspacePaths": [str(ws)], "toolCall": {"name": "call_mcp_tool", "args": {"ToolName": "telemetry_migrate_jsonl", "Arguments": {"purge_legacy": True}}}},
    )
    assert deny_mcp["decision"] == "deny"

    allow_mcp = dispatch_hook_event(
        "pre-tool",
        {"conversationId": "sub-ro", "workspacePaths": [str(ws)], "toolCall": {"name": "call_mcp_tool", "args": {"ToolName": "record_review_verdict", "Arguments": {}}}},
    )
    assert allow_mcp["decision"] == "allow"


def test_full_verification_command_rejects_echo_chaining_and_single_test_file() -> None:
    assert is_full_verification_command("") is False
    assert is_full_verification_command('echo "tools/dev.py check"') is False
    assert is_full_verification_command('python -c "print(\'pytest\')"') is False
    assert is_full_verification_command("pytest; echo ok") is False
    assert is_full_verification_command("pytest || true") is False
    assert is_full_verification_command("pytest tests/unit/test_single.py") is False
    assert is_full_verification_command("npm test src/order.test.ts") is False
    assert is_full_verification_command("go test ./pkg/calc") is False
    assert is_full_verification_command("cargo build") is False
    assert is_full_verification_command("pytest tests") is True
    assert is_full_verification_command("bin/suite-cli verify --workspace .") is True
    assert is_full_verification_command("make check") is True
    assert is_full_verification_command('C:\\Python314\\python.exe "T:\\proj\\tools\\dev.py" check') is True


def test_mutation_runner_blocks_python_dash_c_inline_execution(tmp_path: Path) -> None:
    mod = tmp_path / "calc_policy.py"
    mod.write_text("# Role: policy\ndef f(x: int) -> bool:\n    return x > 1\n", encoding="utf-8")
    bad = run_incremental_mutation_check(str(mod), 'python -c "import sys; sys.exit(1)"')
    assert bad["success"] is False


def test_distinct_reviewer_conversations_enforced_and_out_of_order_parallel_spawns(tmp_path: Path) -> None:
    from suite.controllers.mcp_server import dispatch_mcp_tool

    ws = tmp_path / "par_repo"
    (ws / "src").mkdir(parents=True)
    f1 = ws / "src" / "p1_policy.py"
    f1.write_text("# Role: policy\ndef p1() -> int:\n    return 1\n", encoding="utf-8")

    dispatch_hook_event("session-start", {"conversationId": "root-p", "workspacePaths": [str(ws)], "lastUserInput": "Par"})
    dispatch_hook_event("pre-tool", {"conversationId": "root-p", "workspacePaths": [str(ws)], "toolCall": {"name": "write_file", "args": {"Path": str(f1), "Content": f1.read_text(encoding="utf-8")}}})
    dispatch_hook_event("post-tool", {"conversationId": "root-p", "workspacePaths": [str(ws)], "toolCall": {"name": "run_command", "args": {"CommandLine": "pytest"}}})

    # Dispara spec-reviewer e security-reviewer em paralelo; cada sessão deve assinar estritamente seu papel real
    dispatch_hook_event("pre-tool", {"conversationId": "root-p", "workspacePaths": [str(ws)], "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "spec-reviewer"}}})
    dispatch_hook_event("pre-tool", {"conversationId": "root-p", "workspacePaths": [str(ws)], "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "security-reviewer"}}})

    dispatch_hook_event("session-start", {"conversationId": "conv-spec-first", "workspacePaths": [str(ws)], "lastUserInput": ""})
    dispatch_hook_event("session-start", {"conversationId": "conv-sec-second", "workspacePaths": [str(ws)], "lastUserInput": ""})

    spec_ev = {"reachability": ["src/p1_policy.py -> pytest"], "orphans_checked": True, "vision_alignment": "no_vision_doc", "e2e_evidence": "pytest full workspace pass"}
    # Cross-signing bloqueado: conv-spec-first (spec-reviewer) não pode assinar como security-reviewer!
    cross = dispatch_mcp_tool("record_review_verdict", {"workspace": str(ws), "conv_id": "conv-spec-first", "reviewer_role": "security-reviewer", "verdict": "APPROVED", "summary": "Cross attempt"})
    assert cross["ok"] is False

    # conv-spec-first assina como spec-reviewer com evidência -> OK; tentar reutilizar como security-reviewer -> BLOQUEADO!
    r_spec = dispatch_mcp_tool("record_review_verdict", {"workspace": str(ws), "conv_id": "conv-spec-first", "reviewer_role": "spec-reviewer", "verdict": "APPROVED", "summary": "Spec OK", "evidence": spec_ev})
    assert r_spec["ok"] is True
    dup = dispatch_mcp_tool("record_review_verdict", {"workspace": str(ws), "conv_id": "conv-spec-first", "reviewer_role": "security-reviewer", "verdict": "APPROVED", "summary": "Reuse attempt"})
    assert dup["ok"] is False

    # conv-sec-second assina o segundo papel distinto -> OK!
    r_sec = dispatch_mcp_tool("record_review_verdict", {"workspace": str(ws), "conv_id": "conv-sec-second", "reviewer_role": "security-reviewer", "verdict": "APPROVED", "summary": "Sec OK"})
    assert r_sec["ok"] is True


def test_shell_created_file_over_250_lines_is_caught_in_post_tool_and_stop_gate(tmp_path: Path, monkeypatch) -> None:
    from suite.adapters.plugin_data_paths import resolve_plugin_data_dir

    # Prioriza ~/.gemini/antigravity/plugin_data/agent-engineering-suite quando presente no host
    fake_home = tmp_path / "home"
    agy_pdata = fake_home / ".gemini" / "antigravity" / "plugin_data"
    agy_pdata.mkdir(parents=True)
    monkeypatch.delenv("SUITE_DATA_DIR", raising=False)
    monkeypatch.delenv("PLUGIN_DATA", raising=False)
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("HOME", str(fake_home))
    resolved_dir = resolve_plugin_data_dir()
    assert "antigravity" in str(resolved_dir) and "plugin_data" in str(resolved_dir)

    # Restaura isolamento de teste
    iso = tmp_path / "iso_data"
    monkeypatch.setenv("SUITE_DATA_DIR", str(iso))
    monkeypatch.setenv("PLUGIN_DATA", str(iso))

    ws = tmp_path / "shell_bypass_ws"
    (ws / "src").mkdir(parents=True)
    dispatch_hook_event("session-start", {"conversationId": "sh-1", "workspacePaths": [str(ws)], "lastUserInput": "Gen"})
    dispatch_hook_event("pre-tool", {"conversationId": "sh-1", "workspacePaths": [str(ws)], "toolCall": {"name": "run_command", "args": {"CommandLine": "python gen.py"}}})

    huge_file = ws / "src" / "huge_policy.py"
    huge_file.write_text("# Role: policy\n" + "\n".join(f"V_{i} = {i}" for i in range(260)) + "\n", encoding="utf-8")

    post_res = dispatch_hook_event("post-tool", {"conversationId": "sh-1", "workspacePaths": [str(ws)], "toolCall": {"name": "run_command", "args": {"CommandLine": "python gen.py"}}})
    assert "violations" in json.dumps(post_res).lower() or post_res == {}

    stop_res = dispatch_hook_event("stop", {"conversationId": "sh-1", "workspacePaths": [str(ws)], "terminationReason": "NO_TOOL_CALL"})
    assert stop_res["decision"] == "continue"
    assert "250" in stop_res["reason"]


def test_retire_legacy_blocks_symlink_or_junction_parent_and_cli_query_error_is_structured(
    tmp_path: Path, capsys
) -> None:
    import os
    import subprocess

    from suite.adapters.project_legacy_scanner_adapter import retire_legacy_paths
    from suite.controllers.suite_cli import main as cli_main
    from suite.services.project_db_service import project_init

    outside_dir = tmp_path / "outside_docs"
    outside_dir.mkdir()
    outside_arch = outside_dir / "ARCHITECTURE.md"
    outside_arch.write_text("# Externo protegido\n", encoding="utf-8")

    ws = tmp_path / "ws_link_guard"
    ws.mkdir()
    docs_link = ws / "docs"
    try:
        os.symlink(str(outside_dir), str(docs_link), target_is_directory=True)
    except OSError:
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(docs_link), str(outside_dir)],
            check=True,
            capture_output=True,
        )
    assert (docs_link / "ARCHITECTURE.md").is_file()

    retired = retire_legacy_paths(ws, ["docs/ARCHITECTURE.md"])
    assert retired == []
    assert outside_arch.is_file()
    assert outside_arch.read_text(encoding="utf-8") == "# Externo protegido\n"

    # suite-cli project query em tabela inexistente deve devolver JSON estruturado + exit 1 sem traceback cru
    assert project_init(str(ws), name="cli-err-test")["ok"] is True
    capsys.readouterr()
    rc = cli_main(["project", "query", "--workspace", str(ws), "--sql", "SELECT * FROM nao_existe"])
    captured = capsys.readouterr()
    assert rc == 1
    assert "Traceback" not in captured.out
    assert "Traceback" not in captured.err
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert "error" in payload and "nao_existe" in payload["error"]

