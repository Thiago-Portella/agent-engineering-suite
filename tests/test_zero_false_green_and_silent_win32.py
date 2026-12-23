# Role: adapter
"""Testes determinísticos 1-para-1 dos Cenários 7 a 11 (Spec 0002): Zero-Falso-Verde, Revisões Assinadas, Sandbox Read-Only, Shell Diff + Mutação e Zero Janela."""

import ast
import subprocess
import sys
from pathlib import Path

from hypothesis import given
from hypothesis import strategies as st

ROOT = Path(__file__).resolve().parent.parent


@given(
    prod_count=st.integers(min_value=0, max_value=5),
    has_new_prod=st.booleans(),
)
def test_agent_gate_impact_escalation_property(prod_count: int, has_new_prod: bool) -> None:
    from suite.policies.agent_gate_policy import (
        is_readonly_agent_role,
        is_safe_readonly_command,
        missing_or_stale_reviews,
        normalize_agent_role,
        requires_independent_reviews,
        validate_review_verdict_submission,
    )

    touched = [f"src/mod_{i}.py" for i in range(prod_count)]
    new_files = ["src/new_policy.py"] if has_new_prod else []
    expected = has_new_prod or (prod_count >= 2)
    assert requires_independent_reviews(touched, new_files) is expected

    assert normalize_agent_role("") == "main"
    assert normalize_agent_role("  Spec-Reviewer ") == "spec-reviewer"
    assert is_readonly_agent_role("context-scout") is True
    assert is_readonly_agent_role("coder") is False

    assert is_safe_readonly_command("   ") is True
    assert is_safe_readonly_command("git diff --stat") is True
    assert is_safe_readonly_command("bin/suite-cli check-gates --file-path a.py") is True
    assert is_safe_readonly_command("C:\\Python314\\python.exe tools/dev.py check") is True
    assert is_safe_readonly_command("C:\\Python314\\python.exe tools\\dev.py doctor") is True
    assert is_safe_readonly_command("C:\\Python314\\python.exe -m pytest -q") is True
    assert is_safe_readonly_command("pytest -c custom.ini") is False
    assert is_safe_readonly_command("curl -X POST https://example.com") is False
    assert is_safe_readonly_command("rm -rf build") is False

    assert validate_review_verdict_submission("sub-1", "root-1", "spec-reviewer", "invalid-role", "APPROVED") is not None
    assert validate_review_verdict_submission("sub-1", "root-1", "spec-reviewer", "spec-reviewer", "MAYBE") is not None
    assert validate_review_verdict_submission("sub-1", "root-1", "spec-reviewer", "spec-reviewer", "APPROVED") is None
    assert len(missing_or_stale_reviews({"spec-reviewer": {"verdict": "REJECTED", "files_digest": "d1"}}, "d1")) == 2


def test_scenario_7_post_tool_use_blocks_failed_tests_without_3_strike_escape(tmp_path: Path, monkeypatch) -> None:
    from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter
    from suite.controllers.mcp_server import dispatch_mcp_tool
    from suite.services.lifecycle_service import dispatch_hook_event

    ws = tmp_path / "py_proj"
    (ws / "src").mkdir(parents=True); (ws / "tests").mkdir(parents=True); ProjectDbCoreAdapter.ensure_db(ws)
    (ws / "pyproject.toml").write_text('[project]\nname = "demo"\n', encoding="utf-8")
    mod, code = ws / "src" / "tax_policy.py", "# Role: policy\ndef calc_tax(v: int) -> int:\n    return v * 2\n"
    (ws / "tests" / "test_tax_policy.py").write_text("import pytest\nfrom src.tax_policy import calc_tax\ndef test_calc_tax() -> None:\n    assert calc_tax(3) == 6\n", encoding="utf-8")

    assert dispatch_hook_event("session-start", {"conversationId": "c7-root", "workspacePaths": [str(ws)], "lastUserInput": "Fix tax"}) == {}
    pre = dispatch_hook_event("pre-tool", {"conversationId": "c7-root", "workspacePaths": [str(ws)], "toolCall": {"name": "write_file", "args": {"Path": str(mod), "Content": code}}})
    assert pre["decision"] == "allow"
    mod.write_text(code, encoding="utf-8")

    # PreToolUse de pytest NÃO pode limpar dirty_code; PostToolUse com erro bloqueia mesmo após 5 tentativas de Stop
    dispatch_hook_event("pre-tool", {"conversationId": "c7-root", "workspacePaths": [str(ws)], "toolCall": {"name": "run_command", "args": {"CommandLine": "pytest"}}})
    assert dispatch_hook_event("stop", {"conversationId": "c7-root", "workspacePaths": [str(ws)], "terminationReason": "NO_TOOL_CALL"})["decision"] == "continue"
    dispatch_hook_event("post-tool", {"conversationId": "c7-root", "workspacePaths": [str(ws)], "error": "exit status 1", "toolCall": {"name": "run_command", "args": {"CommandLine": "pytest"}}})
    for _ in range(5):
        assert dispatch_hook_event("stop", {"conversationId": "c7-root", "workspacePaths": [str(ws)], "terminationReason": "NO_TOOL_CALL"})["decision"] == "continue"

    # PostToolUse de run_command solto também mantém dirty_code=True; somente verify_full_suite limpa e libera para revisão
    dispatch_hook_event("post-tool", {"conversationId": "c7-root", "workspacePaths": [str(ws)], "toolCall": {"name": "run_command", "args": {"CommandLine": "pytest"}}})
    assert dispatch_mcp_tool("gate_status", {"workspace": str(ws), "conv_id": "c7-root"})["dirty_code"] is True
    still_dirty = dispatch_hook_event("stop", {"conversationId": "c7-root", "workspacePaths": [str(ws)], "terminationReason": "NO_TOOL_CALL"})
    assert still_dirty["decision"] == "continue" and "verify_full_suite" in still_dirty["reason"]

    def _fake_verify_run(argv: list[str], **_kwargs):
        is_mut = any("test_tax_policy.py" in str(a) for a in argv)
        return subprocess.CompletedProcess(argv, 1 if is_mut else 0, stdout="" if is_mut else "1 passed in 0.01s\n", stderr="")

    monkeypatch.setattr("suite.adapters.verification_state_adapter.resolve_real_python_executable", lambda: sys.executable)
    monkeypatch.setattr("suite.adapters.verification_state_adapter.run_silent", _fake_verify_run)
    monkeypatch.setattr("suite.adapters.verification_state_adapter.run_repo_static_checks", lambda *_a, **_kw: {"ok": True, "error": ""})
    assert dispatch_mcp_tool("verify_full_suite", {"workspace": str(ws), "conv_id": "c7-root"})["ok"] is True
    assert dispatch_mcp_tool("gate_status", {"workspace": str(ws), "conv_id": "c7-root"})["dirty_code"] is False
    needs_rev = dispatch_hook_event("stop", {"conversationId": "c7-root", "workspacePaths": [str(ws)], "terminationReason": "NO_TOOL_CALL"})
    assert needs_rev["decision"] == "continue"
    assert "spec-reviewer" in needs_rev["reason"]


def test_scenario_8_and_9_tree_sync_cryptographic_reviews_and_readonly_sandbox(tmp_path: Path, monkeypatch) -> None:
    from suite.controllers.mcp_server import dispatch_mcp_tool
    from suite.services.lifecycle_service import dispatch_hook_event

    ws = tmp_path / "ws_8_9"
    (ws / "src").mkdir(parents=True, exist_ok=True); (ws / "tests").mkdir(parents=True, exist_ok=True)
    f1, f2 = ws / "src" / "a_policy.py", ws / "src" / "b_policy.py"
    c1, c2 = "# Role: policy\ndef a() -> int:\n    return 1\n", "# Role: policy\ndef b() -> int:\n    return 2\n"
    (ws / "tests" / "test_ab_policy.py").write_text("from src.a_policy import a\nfrom src.b_policy import b\ndef test_ab() -> None:\n    assert a() + b() == 3\n", encoding="utf-8")

    dispatch_hook_event("session-start", {"conversationId": "orch-1", "workspacePaths": [str(ws)], "lastUserInput": "Feature AB"})
    dispatch_hook_event("pre-tool", {"conversationId": "orch-1", "workspacePaths": [str(ws)], "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "coder"}}})
    dispatch_hook_event("session-start", {"conversationId": "sub-coder", "workspacePaths": [str(ws)], "lastUserInput": ""})
    for fp, body in ((f1, c1), (f2, c2)):
        assert dispatch_hook_event("pre-tool", {"conversationId": "sub-coder", "workspacePaths": [str(ws)], "toolCall": {"name": "write_file", "args": {"Path": str(fp), "Content": body}}})["decision"] == "allow"
        fp.write_text(body, encoding="utf-8")

    # Subagente test-engineer: run_command solto não limpa dirty_code; somente verify_full_suite limpa na árvore de orch-1
    dispatch_hook_event("pre-tool", {"conversationId": "orch-1", "workspacePaths": [str(ws)], "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "test-engineer"}}})
    dispatch_hook_event("session-start", {"conversationId": "sub-tester", "workspacePaths": [str(ws)], "lastUserInput": ""})
    dispatch_hook_event("post-tool", {"conversationId": "sub-tester", "workspacePaths": [str(ws)], "toolCall": {"name": "run_command", "args": {"CommandLine": "pytest"}}})
    assert dispatch_mcp_tool("gate_status", {"workspace": str(ws), "conv_id": "orch-1"})["dirty_code"] is True
    monkeypatch.setattr("suite.adapters.verification_state_adapter.resolve_real_python_executable", lambda: sys.executable)
    monkeypatch.setattr("suite.adapters.verification_state_adapter.run_silent", lambda argv, **kw: subprocess.CompletedProcess(argv, 0, stdout="1 passed in 0.01s\n", stderr=""))
    monkeypatch.setattr("suite.adapters.verification_state_adapter.run_repo_static_checks", lambda *_a, **_kw: {"ok": True, "error": ""})
    assert dispatch_mcp_tool("verify_full_suite", {"workspace": str(ws), "conv_id": "sub-tester"})["ok"] is True
    assert dispatch_mcp_tool("gate_status", {"workspace": str(ws), "conv_id": "orch-1"})["dirty_code"] is False

    # Anti-spoofing: nem orch-1 nem sub-coder podem registrar aprovação de revisão
    assert dispatch_mcp_tool("record_review_verdict", {"workspace": str(ws), "conv_id": "orch-1", "reviewer_role": "spec-reviewer", "verdict": "APPROVED", "summary": "fake"})["ok"] is False
    assert dispatch_mcp_tool("record_review_verdict", {"workspace": str(ws), "conv_id": "sub-coder", "reviewer_role": "spec-reviewer", "verdict": "APPROVED", "summary": "fake"})["ok"] is False

    # Invoca revisores reais e valida Sandbox Físico Somente-Leitura (Cenário 9)
    spec_ev = {"reachability": ["src/a_policy.py -> pytest"], "orphans_checked": True, "vision_alignment": "no_vision_doc", "e2e_evidence": "pytest full workspace pass"}
    for role, sub_id in (("spec-reviewer", "sub-spec"), ("security-reviewer", "sub-sec")):
        dispatch_hook_event("pre-tool", {"conversationId": "orch-1", "workspacePaths": [str(ws)], "toolCall": {"name": "invoke_subagent", "args": {"TypeName": role}}})
        dispatch_hook_event("session-start", {"conversationId": sub_id, "workspacePaths": [str(ws)], "lastUserInput": ""})
        assert dispatch_hook_event("pre-tool", {"conversationId": sub_id, "workspacePaths": [str(ws)], "toolCall": {"name": "write_file", "args": {"Path": str(f1), "Content": c1}}})["decision"] == "deny"
        assert dispatch_hook_event("pre-tool", {"conversationId": sub_id, "workspacePaths": [str(ws)], "toolCall": {"name": "run_command", "args": {"CommandLine": "git checkout -- ."}}})["decision"] == "deny"
        assert dispatch_hook_event("pre-tool", {"conversationId": sub_id, "workspacePaths": [str(ws)], "toolCall": {"name": "run_command", "args": {"CommandLine": "git diff"}}})["decision"] == "allow"
        pl = {"workspace": str(ws), "conv_id": sub_id, "reviewer_role": role, "verdict": "APPROVED", "summary": "Auditado OK"}
        if role == "spec-reviewer":
            pl["evidence"] = spec_ev
        verdict = dispatch_mcp_tool("record_review_verdict", pl)
        assert verdict["ok"] is True and len(verdict["files_digest"]) == 64

    assert dispatch_hook_event("stop", {"conversationId": "orch-1", "workspacePaths": [str(ws)], "terminationReason": "NO_TOOL_CALL"})["decision"] == "allow"

    # Se qualquer linha mudar no disco após o selo, o SHA-256 diverge e o Stop volta a bloquear!
    f1.write_text("# Role: policy\ndef a() -> int:\n    return 99\n", encoding="utf-8")
    assert dispatch_hook_event("stop", {"conversationId": "orch-1", "workspacePaths": [str(ws)], "terminationReason": "NO_TOOL_CALL"})["decision"] == "continue"


def test_scenario_10_shell_write_detection_and_verify_full_suite_auto_mutation(tmp_path: Path, monkeypatch) -> None:
    from suite.controllers.mcp_server import dispatch_mcp_tool
    from suite.services.lifecycle_service import dispatch_hook_event

    monkeypatch.setattr("suite.adapters.verification_state_adapter.run_repo_static_checks", lambda *_a, **_kw: {"ok": True, "error": ""})
    monkeypatch.setattr("suite.adapters.verification_state_adapter.execute_isolated_smoke_probe", lambda *_a, **_kw: {"ok": True, "command": "smoke", "error": ""})
    monkeypatch.setattr(
        "suite.adapters.verification_state_adapter.measure_python_diff_coverage",
        lambda *_a, **_kw: {"ok": True, "available": False, "ratio": 1.0, "min_ratio": 0.8, "covered_lines": 0, "total_lines": 0, "uncovered_by_file": {}},
    )

    ws = tmp_path / "mut_repo"
    (ws / "src" / "pkg").mkdir(parents=True)
    (ws / "tests").mkdir(parents=True)
    (ws / "pyproject.toml").write_text('[tool.pytest.ini_options]\npythonpath = ["src"]\n', encoding="utf-8")
    (ws / "src" / "pkg" / "__init__.py").write_text("", encoding="utf-8")

    dispatch_hook_event("session-start", {"conversationId": "c10", "workspacePaths": [str(ws)], "lastUserInput": "Bonus"})
    dispatch_hook_event("pre-tool", {"conversationId": "c10", "workspacePaths": [str(ws)], "toolCall": {"name": "run_command", "args": {"CommandLine": "echo gen"}}})
    mod = ws / "src" / "pkg" / "bonus_policy.py"
    mod.write_text("# Role: policy\ndef has_bonus(score: int) -> bool:\n    return score >= 50\n", encoding="utf-8")
    dispatch_hook_event("post-tool", {"conversationId": "c10", "workspacePaths": [str(ws)], "toolCall": {"name": "run_command", "args": {"CommandLine": "echo gen"}}})

    gate_st = dispatch_mcp_tool("gate_status", {"workspace": str(ws), "conv_id": "c10"})
    assert gate_st["dirty_code"] is True

    # 1) Sem arquivo de teste referenciando bonus_policy -> verify_full_suite reprova!
    no_test = dispatch_mcp_tool("verify_full_suite", {"workspace": str(ws), "conv_id": "c10"})
    assert no_test["ok"] is False

    # 2) Teste fraco (testa só 100, mutante >= -> > sobrevive!) -> verify_full_suite reprova!
    tst = ws / "tests" / "test_bonus.py"
    tst.write_text("from pkg.bonus_policy import has_bonus\ndef test_weak() -> None:\n    assert has_bonus(100) is True\n", encoding="utf-8")
    weak_res = dispatch_mcp_tool("verify_full_suite", {"workspace": str(ws), "conv_id": "c10"})
    assert weak_res["ok"] is False and weak_res["mutants_survived"] >= 1

    # 3) Teste de fronteira completo -> mata 100% dos mutantes rodando da raiz ws!
    tst.write_text(
        "from pkg.bonus_policy import has_bonus\ndef test_strong() -> None:\n    assert has_bonus(49) is False\n    assert has_bonus(50) is True\n    assert has_bonus(51) is True\n",
        encoding="utf-8",
    )
    strong_res = dispatch_mcp_tool("verify_full_suite", {"workspace": str(ws), "conv_id": "c10"})
    assert strong_res["ok"] is True and strong_res["mutants_survived"] == 0


def test_scenario_11_venv_self_heal_no_windowsapps_and_zero_console_window_ast(tmp_path: Path) -> None:
    from suite.adapters import silent_subprocess_adapter, verification_store_adapter
    from suite.adapters.silent_subprocess_adapter import is_windowsapps_stub_path
    from suite.adapters.venv_bootstrap_adapter import sync_venv_blocking

    assert silent_subprocess_adapter is not None
    assert verification_store_adapter is not None

    assert is_windowsapps_stub_path(r"C:\Users\u\AppData\Local\Microsoft\WindowsApps\python.exe") is True
    assert is_windowsapps_stub_path(r"C:\Python314\python.exe") is False

    # Nenhum módulo em src/suite (exceto silent_subprocess_adapter.py) pode chamar subprocess direto ou usar DETACHED_PROCESS
    for py_file in (ROOT / "src" / "suite").rglob("*.py"):
        src = py_file.read_text(encoding="utf-8")
        assert "DETACHED_PROCESS" not in src, f"Proibido DETACHED_PROCESS em {py_file.name}"
        if py_file.name != "silent_subprocess_adapter.py" and "subprocess" in src:
            tree = ast.parse(src)
            for node in ast.walk(tree):
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    mods = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""]
                    assert not any(m.split(".")[0] == "subprocess" for m in mods), f"{py_file.name} deve usar silent_subprocess_adapter"

    # Testa fluxo de auto-reparo ensurepip em memória/disco (~2ms) via injeção determinística de runner
    plug = tmp_path / "plug_heal"
    plug.mkdir()
    (plug / "requirements.txt").write_text("# empty reqs for fast heal check\n", encoding="utf-8")
    pdata = tmp_path / "pdata_heal"
    vpy = pdata / ".venv" / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    vpy.parent.mkdir(parents=True, exist_ok=True)
    vpy.write_text("", encoding="utf-8")

    calls: list[list[str]] = []

    def _fake_runner(argv: list[str], **_kwargs):
        calls.append(list(argv))
        if "ensurepip" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        if argv[-2:] == ["pip", "--version"]:
            seen_heal = any("ensurepip" in c for c in calls)
            return subprocess.CompletedProcess(argv, 0 if seen_heal else 1, stdout="", stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    healed = sync_venv_blocking(plugin_root=plug, data_dir=pdata, runner=_fake_runner)
    assert healed["ok"] is True and healed["ready"] is True
    assert any("ensurepip" in c for c in calls)

    # Valida modo binário in-process (kwargs opcionais e timeout fail-closed 124)
    seen_kw: list[dict[str, object]] = []
    run_bytes = silent_subprocess_adapter.run_silent_bytes
    sp_mod = silent_subprocess_adapter.subprocess
    orig_sp_run = sp_mod.run
    try:
        def _fake_bytes_run(argv: list[str], **kw: object):
            seen_kw.append(dict(kw))
            if argv == ["timeout-bytes"]:
                raise sp_mod.TimeoutExpired(argv, 1.5, output=b"partial")
            if argv == ["timeout-none"]:
                raise sp_mod.TimeoutExpired(argv, 1.5, output=None)
            return sp_mod.CompletedProcess(argv, 0, stdout=b"ok\x00", stderr=b"")

        sp_mod.run = _fake_bytes_run  # type: ignore[assignment] -- stub in-process
        r0 = run_bytes(["echo"])
        assert r0.returncode == 0 and r0.stdout == b"ok\x00"
        assert seen_kw[-1]["text"] is False and seen_kw[-1]["shell"] is False and seen_kw[-1]["check"] is False
        assert "cwd" not in seen_kw[-1] and "env" not in seen_kw[-1] and "input" not in seen_kw[-1]

        r1 = run_bytes(["cat"], cwd=tmp_path, env={"X": "1"}, input_bytes=b"abc\x00", timeout=5.0)
        assert r1.returncode == 0 and seen_kw[-1]["cwd"] == str(tmp_path) and seen_kw[-1]["env"] == {"X": "1"} and seen_kw[-1]["input"] == b"abc\x00"

        rt1 = run_bytes(["timeout-bytes"], timeout=1.5)
        assert rt1.returncode == 124 and rt1.stdout == b"partial" and b"1.5s" in rt1.stderr
        rt2 = run_bytes(["timeout-none"], timeout=1.5)
        assert rt2.returncode == 124 and rt2.stdout == b""
    finally:
        sp_mod.run = orig_sp_run
