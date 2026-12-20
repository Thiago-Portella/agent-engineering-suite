# Role: adapter
"""Testes 1-para-1 dos Cenários 1 e 3: launchers reais, árvore Git limpa, presença, colisão e subagentes."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from suite.adapters import presence_graph_adapter, presence_store_adapter, repo_root_adapter
from suite.services.lifecycle_service import dispatch_hook_event

ROOT_DIR = Path(__file__).resolve().parent.parent


def test_scenario_1_real_hook_launcher_keeps_plugin_root_git_clean(tmp_path: Path, fast_git_repo: Path) -> None:
    assert repo_root_adapter is not None
    assert presence_store_adapter is not None
    assert presence_graph_adapter is not None

    from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter

    pdata = tmp_path / "ext_pdata"
    ws = fast_git_repo
    ProjectDbCoreAdapter.ensure_db(ws)

    launcher = ROOT_DIR / ("bin/run-hook.cmd" if os.name == "nt" else "bin/run-hook")
    env = dict(os.environ)
    env["SUITE_DATA_DIR"] = str(pdata)
    env["PLUGIN_DATA"] = str(pdata)
    env["SUITE_DISABLE_BG_SPAWN"] = "1"

    payload = json.dumps({"conversationId": "real-hook-1", "workspacePaths": [str(ws)], "lastUserInput": "Init"})
    proc = subprocess.run(
        [str(launcher), "session-start"],
        input=payload,
        text=True,
        capture_output=True,
        cwd=str(ROOT_DIR),
        env=env,
        check=True,
    )
    assert json.loads(proc.stdout.strip()) == {}
    assert (pdata / "presence_mesh.db").is_file()
    assert not (ROOT_DIR / "presence_mesh.db").exists()


def test_populated_venv_launcher_selects_venv_only_when_sha256_matches(tmp_path: Path) -> None:
    from suite.policies.update_schedule_policy import compute_requirements_digest

    pdata = tmp_path / "venv_pdata"
    venv_dir = pdata / ".venv"
    venv_py = venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    venv_py.parent.mkdir(parents=True, exist_ok=True)
    base_home = Path(sys.base_prefix).resolve()
    stub_launcher = base_home / "Lib" / "venv" / "scripts" / "nt" / "venvlauncher.exe"
    src_bin = stub_launcher if (os.name == "nt" and stub_launcher.is_file()) else Path(getattr(sys, "_base_executable", sys.executable))
    shutil.copy2(src_bin, venv_py)
    (venv_dir / "pyvenv.cfg").write_text(
        f"home = {base_home}\ninclude-system-site-packages = true\n", encoding="utf-8"
    )
    assert venv_py.is_file()

    cli_launcher = ROOT_DIR / ("bin/suite-cli.cmd" if os.name == "nt" else "bin/suite-cli")
    env = dict(os.environ)
    env["SUITE_DATA_DIR"] = str(pdata)
    env["PLUGIN_DATA"] = str(pdata)
    env["SUITE_DISABLE_BG_SPAWN"] = "1"

    # 1) SHA-256 divergente -> deve ignorar a .venv defasada e usar o Python do sistema
    (venv_dir / ".ready_sha256").write_text("deadbeef0000", encoding="utf-8")
    mismatch_proc = subprocess.run([str(cli_launcher), "status"], cwd=str(ROOT_DIR), env=env, capture_output=True, text=True, check=True)
    mismatch_data = json.loads(mismatch_proc.stdout)
    assert Path(mismatch_data["active_python"]).resolve() != venv_py.resolve()

    # 2) SHA-256 idêntico ao requirements.txt -> deve selecionar exatamente o Python da .venv
    req_sha = compute_requirements_digest((ROOT_DIR / "requirements.txt").read_text(encoding="utf-8"))
    (venv_dir / ".ready_sha256").write_text(req_sha, encoding="utf-8")
    match_proc = subprocess.run([str(cli_launcher), "status"], cwd=str(ROOT_DIR), env=env, capture_output=True, text=True, check=True)
    match_data = json.loads(match_proc.stdout)
    assert os.path.normcase(str(Path(match_data["active_python"]))) == os.path.normcase(str(venv_py))


def test_scenario_3_peer_handshake_file_collision_subagent_tree_and_stop_notice(
    tmp_path: Path, monkeypatch
) -> None:
    from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter

    ws = tmp_path / "ws_peer"
    ProjectDbCoreAdapter.ensure_db(ws)

    # Chat A inicia e edita order_policy.py
    assert dispatch_hook_event("session-start", {"conversationId": "chat-A", "workspacePaths": [str(ws)], "lastUserInput": "Order"}) == {}
    edit_a = dispatch_hook_event(
        "pre-tool",
        {
            "conversationId": "chat-A",
            "workspacePaths": [str(ws)],
            "toolCall": {
                "name": "write_file",
                "args": {"Path": str(ws / "src" / "order_policy.py"), "Content": "# Role: policy\ndef a() -> int:\n    return 1\n"},
            },
        },
    )
    assert edit_a["decision"] == "allow"

    # Chat A lança subagente -> subagente herda árvore do pai e não sofre bloqueio contra Chat A
    dispatch_hook_event(
        "pre-tool",
        {"conversationId": "chat-A", "workspacePaths": [str(ws)], "toolCall": {"name": "invoke_subagent", "args": {}}},
    )
    assert dispatch_hook_event("session-start", {"conversationId": "sub-A1", "workspacePaths": [str(ws)], "lastUserInput": ""}) == {}
    sub_edit = dispatch_hook_event(
        "pre-tool",
        {
            "conversationId": "sub-A1",
            "workspacePaths": [str(ws)],
            "toolCall": {
                "name": "write_file",
                "args": {"Path": str(ws / "src" / "order_policy.py"), "Content": "# Role: policy\ndef a() -> int:\n    return 2\n"},
            },
        },
    )
    assert sub_edit["decision"] == "allow"

    # Chat B entra sem alinhar -> bloqueado no 1º edit
    start_b = dispatch_hook_event("session-start", {"conversationId": "chat-B", "workspacePaths": [str(ws)], "lastUserInput": "Tax"})
    assert "injectSteps" in start_b
    deny_unaligned = dispatch_hook_event(
        "pre-tool",
        {
            "conversationId": "chat-B",
            "workspacePaths": [str(ws)],
            "toolCall": {
                "name": "write_file",
                "args": {"Path": str(ws / "src" / "tax_policy.py"), "Content": "# Role: policy\ndef t() -> int:\n    return 1\n"},
            },
        },
    )
    assert deny_unaligned["decision"] == "deny"

    # Chat A conclui verificação + revisores do arquivo novo e tenta encerrar (Stop) após Chat B ter entrado -> Stop pede aviso a Chat B primeiro
    (ws / "src").mkdir(parents=True, exist_ok=True)
    (ws / "tests").mkdir(parents=True, exist_ok=True)
    (ws / "src" / "order_policy.py").write_text("# Role: policy\ndef a() -> int:\n    return 2\n", encoding="utf-8")
    (ws / "tests" / "test_order_policy.py").write_text("from src.order_policy import a\ndef test_order_policy() -> None:\n    assert a() == 2\n", encoding="utf-8")
    dispatch_hook_event(
        "post-tool",
        {"conversationId": "chat-A", "workspacePaths": [str(ws)], "toolCall": {"name": "run_command", "args": {"CommandLine": "pytest"}}},
    )
    from suite.controllers.mcp_server import dispatch_mcp_tool
    assert dispatch_mcp_tool("project_sync_modules", {"workspace": str(ws)})["ok"] is True
    # PostToolUse de pytest solto mantém dirty_code=True; somente verify_full_suite limpa
    assert dispatch_mcp_tool("gate_status", {"workspace": str(ws), "conv_id": "chat-A"})["dirty_code"] is True
    monkeypatch.setattr("suite.adapters.verification_state_adapter.resolve_real_python_executable", lambda: sys.executable)
    monkeypatch.setattr(
        "suite.adapters.verification_state_adapter.run_silent",
        lambda argv, **kwargs: subprocess.CompletedProcess(argv, 0, stdout="1 passed in 0.01s\n", stderr=""),
    )
    monkeypatch.setattr("suite.adapters.verification_state_adapter.run_repo_static_checks", lambda *_a, **_kw: {"ok": True, "error": ""})
    assert dispatch_mcp_tool("verify_full_suite", {"workspace": str(ws), "conv_id": "chat-A"})["ok"] is True
    assert dispatch_mcp_tool("gate_status", {"workspace": str(ws), "conv_id": "chat-A"})["dirty_code"] is False
    spec_ev = {"reachability": ["src/order_policy.py -> pytest"], "orphans_checked": True, "vision_alignment": "no_vision_doc", "e2e_evidence": "pytest full workspace pass"}
    for rev_role, sub_rev in (("spec-reviewer", "sub-A-spec"), ("security-reviewer", "sub-A-sec")):
        dispatch_hook_event("pre-tool", {"conversationId": "chat-A", "workspacePaths": [str(ws)], "toolCall": {"name": "invoke_subagent", "args": {"TypeName": rev_role}}})
        dispatch_hook_event("session-start", {"conversationId": sub_rev, "workspacePaths": [str(ws)], "lastUserInput": ""})
        pl = {"workspace": str(ws), "conv_id": sub_rev, "reviewer_role": rev_role, "verdict": "APPROVED", "summary": "OK"}
        if rev_role == "spec-reviewer":
            pl["evidence"] = spec_ev
        assert dispatch_mcp_tool("record_review_verdict", pl)["ok"] is True
    stop_a_blocked = dispatch_hook_event(
        "stop", {"conversationId": "chat-A", "workspacePaths": [str(ws)], "terminationReason": "NO_TOOL_CALL"}
    )
    assert stop_a_blocked["decision"] == "continue"
    assert "chat-B" in stop_a_blocked["reason"]

    # Chat B alinha apenas tax_policy.py -> tax_policy.py liberado, mas order_policy.py (de Chat A) exige alinhamento do arquivo
    dispatch_hook_event(
        "pre-tool",
        {
            "conversationId": "chat-B",
            "workspacePaths": [str(ws)],
            "toolCall": {"name": "send_message", "args": {"Recipient": "chat-A", "Message": "Vou criar tax_policy.py"}},
        },
    )
    allow_tax = dispatch_hook_event(
        "pre-tool",
        {
            "conversationId": "chat-B",
            "workspacePaths": [str(ws)],
            "toolCall": {
                "name": "write_file",
                "args": {"Path": str(ws / "src" / "tax_policy.py"), "Content": "# Role: policy\ndef t() -> int:\n    return 1\n"},
            },
        },
    )
    assert allow_tax["decision"] == "allow"

    collision = dispatch_hook_event(
        "pre-tool",
        {
            "conversationId": "chat-B",
            "workspacePaths": [str(ws)],
            "toolCall": {
                "name": "write_file",
                "args": {"Path": str(ws / "src" / "order_policy.py"), "Content": "# Role: policy\ndef a() -> int:\n    return 3\n"},
            },
        },
    )
    assert collision["decision"] == "deny"
    assert "COLISÃO DE ARQUIVO" in collision["reason"]

    # Após alinhar citando order_policy.py, edição conjunta é liberada
    dispatch_hook_event(
        "pre-tool",
        {
            "conversationId": "chat-B",
            "workspacePaths": [str(ws)],
            "toolCall": {"name": "send_message", "args": {"Recipient": "chat-A", "Message": "Posso ajustar order_policy.py?"}},
        },
    )
    collision_resolved = dispatch_hook_event(
        "pre-tool",
        {
            "conversationId": "chat-B",
            "workspacePaths": [str(ws)],
            "toolCall": {
                "name": "write_file",
                "args": {"Path": str(ws / "src" / "order_policy.py"), "Content": "# Role: policy\ndef a() -> int:\n    return 3\n"},
            },
        },
    )
    assert collision_resolved["decision"] == "allow"
