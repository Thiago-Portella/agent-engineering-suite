# Role: adapter
"""Testes determinísticos 1-para-1 dos Cenários 14 a 18 (Spec 0004): Escopo, Pausa Assíncrona e AST."""

import json
from pathlib import Path

from hypothesis import given
from hypothesis import strategies as st


def test_scenario_14_readonly_ignores_preexisting_dirty_workspace_and_commit_stability(tmp_path: Path) -> None:
    from suite.controllers.mcp_server import dispatch_mcp_tool
    from suite.services.lifecycle_service import dispatch_hook_event

    # 1) Diretório sem .git com código legado cheio de violações -> sessão somente-leitura encerra limpo
    dirty_ws = tmp_path / "no_git_legacy"
    dirty_ws.mkdir()
    (dirty_ws / "legacy_broken.py").write_text(
        "import sys  # noqa\ndef f():\n    try:\n        return 1\n    except Exception:\n        pass\n",
        encoding="utf-8",
    )
    dispatch_hook_event("session-start", {"conversationId": "ask-only", "workspacePaths": [str(dirty_ws)], "lastUserInput": "Status?"})
    assert dispatch_hook_event("stop", {"conversationId": "ask-only", "workspacePaths": [str(dirty_ws)], "terminationReason": "NO_TOOL_CALL"}) == {"decision": "allow"}

    # 2) Pós-commit não altera files_digest de uma árvore que editou arquivo específico
    ws = tmp_path / "git_stable"
    (ws / ".git").mkdir(parents=True)
    (ws / "src").mkdir(parents=True)
    touched, code = ws / "src" / "clean_policy.py", "# Role: policy\ndef ok(x: int) -> int:\n    return x + 1\n"
    dispatch_hook_event("session-start", {"conversationId": "c14-root", "workspacePaths": [str(ws)], "lastUserInput": "Clean"})
    dispatch_hook_event("pre-tool", {"conversationId": "c14-root", "workspacePaths": [str(ws)], "toolCall": {"name": "write_file", "args": {"Path": str(touched), "Content": code}}})
    touched.write_text(code, encoding="utf-8")
    before = dispatch_mcp_tool("gate_status", {"workspace": str(ws), "conv_id": "c14-root"})["files_digest"]
    (ws / "src" / "unrelated.py").write_text("# Role: policy\ndef u() -> int:\n    return 0\n", encoding="utf-8")
    after = dispatch_mcp_tool("gate_status", {"workspace": str(ws), "conv_id": "c14-root"})["files_digest"]
    assert before == after and len(before) == 64


@given(sep=st.sampled_from(["--", "-", "—"]), code=st.sampled_from(["E402", "F401", "E402, F401"]))
def test_scenario_15_noqa_and_type_ignore_parser_accuracy_property(sep: str, code: str) -> None:
    from suite.policies.python_ast_guard import validate_python_ast_guard

    valid_noqa = f"# Role: adapter\nimport sys  # noqa: {code} {sep} ajuste necessario de path\n"
    assert validate_python_ast_guard("scripts/setup_models.py", valid_noqa) == []
    valid_ti = f"# Role: adapter\nx = fn()  # type: ignore[arg-type] {sep} tipagem dinamica do driver\n"
    assert validate_python_ast_guard("scripts/setup_models.py", valid_ti) == []
    for bare in (
        "# Role: adapter\nimport sys  # noqa\n", "# Role: adapter\nimport sys  # noqa:\n",
        "# Role: adapter\nimport sys  # noqa: E402\n", "# Role: adapter\nx = 1  # type: ignore\n", "# Role: adapter\nx = 1  # type: ignore[arg-type]\n",
    ):
        assert validate_python_ast_guard("scripts/setup_models.py", bare) != []


def test_scenario_16_async_reactive_wait_preserves_dirty_code_and_blocks_after_wakeup(tmp_path: Path) -> None:
    from suite.services.lifecycle_service import dispatch_hook_event

    ws = tmp_path / "async_ws"
    (ws / "src").mkdir(parents=True)
    mod = ws / "src" / "worker_policy.py"
    body = "# Role: policy\ndef calc(v: int) -> int:\n    return v + 1\n"

    dispatch_hook_event("session-start", {"conversationId": "orch-16", "workspacePaths": [str(ws)], "lastUserInput": "Async task"})
    dispatch_hook_event("pre-tool", {"conversationId": "orch-16", "workspacePaths": [str(ws)], "toolCall": {"name": "write_file", "args": {"Path": str(mod), "Content": body}}})
    mod.write_text(body, encoding="utf-8")

    # Coordenador agenda timer / subagente para aguardar retorno sem fazer polling -> pausa reativa permitida uma vez
    dispatch_hook_event("pre-tool", {"conversationId": "orch-16", "workspacePaths": [str(ws)], "toolCall": {"name": "schedule", "args": {"DurationSeconds": 60, "Prompt": "Aguardar"}}})
    assert dispatch_hook_event("stop", {"conversationId": "orch-16", "workspacePaths": [str(ws)], "terminationReason": "NO_TOOL_CALL"})["decision"] == "allow"

    # Quando wakeup acorda o coordenador (pre-invocation), dirty_code permanece ativo e Stop volta a bloquear!
    dispatch_hook_event("pre-invocation", {"conversationId": "orch-16", "workspacePaths": [str(ws)], "lastUserInput": ""})
    blocked = dispatch_hook_event("stop", {"conversationId": "orch-16", "workspacePaths": [str(ws)], "terminationReason": "NO_TOOL_CALL"})
    assert blocked["decision"] == "continue"

    # Fluxo com invoke_subagent: espera permitida enquanto ativo, mas cobrada no retorno após pre-invocation
    dispatch_hook_event("pre-tool", {"conversationId": "orch-16", "workspacePaths": [str(ws)], "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "coder"}}})
    assert dispatch_hook_event("stop", {"conversationId": "orch-16", "workspacePaths": [str(ws)], "terminationReason": "NO_TOOL_CALL"})["decision"] == "allow"
    dispatch_hook_event("pre-invocation", {"conversationId": "orch-16", "workspacePaths": [str(ws)], "lastUserInput": ""})
    assert dispatch_hook_event("stop", {"conversationId": "orch-16", "workspacePaths": [str(ws)], "terminationReason": "NO_TOOL_CALL"})["decision"] == "continue"

    # Subagente filho chamando schedule/send_message NÃO pode armar async_wait_ts para o raiz; spec-reviewer é bloqueado em schedule
    dispatch_hook_event("session-start", {"conversationId": "child-16", "workspacePaths": [str(ws)], "lastUserInput": ""})
    dispatch_hook_event("pre-tool", {"conversationId": "child-16", "workspacePaths": [str(ws)], "toolCall": {"name": "schedule", "args": {"DurationSeconds": 30, "Prompt": "wait"}}})
    assert dispatch_hook_event("stop", {"conversationId": "orch-16", "workspacePaths": [str(ws)], "terminationReason": "NO_TOOL_CALL"})["decision"] == "continue"
    dispatch_hook_event("pre-tool", {"conversationId": "orch-16", "workspacePaths": [str(ws)], "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "spec-reviewer"}}})
    dispatch_hook_event("session-start", {"conversationId": "rev-16", "workspacePaths": [str(ws)], "lastUserInput": ""})
    assert dispatch_hook_event("pre-tool", {"conversationId": "rev-16", "workspacePaths": [str(ws)], "toolCall": {"name": "schedule", "args": {"DurationSeconds": 10, "Prompt": "x"}}})["decision"] == "deny"


def test_scenario_17_child_coder_validates_ast_allows_clean_return_and_groups_all_files(tmp_path: Path) -> None:
    from suite.services.lifecycle_service import dispatch_hook_event

    ws = tmp_path / "multi_files_ws"
    (ws / "src").mkdir(parents=True)
    fa = ws / "src" / "alpha_policy.py"
    fb = ws / "src" / "beta_policy.py"
    bad_a = "# Role: policy\ndef a():\n    try:\n        return 1\n    except ValueError:\n        pass\n"
    bad_b = "# Role: policy\nimport sys  # noqa\ndef b():\n    return 2\n"

    dispatch_hook_event("session-start", {"conversationId": "orch-17", "workspacePaths": [str(ws)], "lastUserInput": "Sub"})
    dispatch_hook_event("pre-tool", {"conversationId": "orch-17", "workspacePaths": [str(ws)], "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "coder"}}})
    dispatch_hook_event("session-start", {"conversationId": "sub-coder-17", "workspacePaths": [str(ws)], "lastUserInput": ""})

    # Simula registros de dois arquivos sujos no disco (como legado ou edição shell)
    for fp, content in ((fa, bad_a), (fb, bad_b)):
        dispatch_hook_event("pre-tool", {"conversationId": "sub-coder-17", "workspacePaths": [str(ws)], "toolCall": {"name": "run_command", "args": {"CommandLine": "echo gen"}}})
        fp.write_text(content, encoding="utf-8")
        dispatch_hook_event("post-tool", {"conversationId": "sub-coder-17", "workspacePaths": [str(ws)], "toolCall": {"name": "run_command", "args": {"CommandLine": "echo gen"}}})

    grouped = dispatch_hook_event("stop", {"conversationId": "sub-coder-17", "workspacePaths": [str(ws)], "terminationReason": "NO_TOOL_CALL"})
    assert grouped["decision"] == "continue"
    assert "alpha_policy.py" in grouped["reason"] and "beta_policy.py" in grouped["reason"]

    # Após corrigir os dois arquivos, subagente coder encerra limpo sem ficar preso na suíte global,
    # mas o coordenador raiz ainda exige suíte completa quando retoma o turno!
    clean = "# Role: policy\ndef ok() -> int:\n    return 1\n"
    fa.write_text(clean, encoding="utf-8")
    fb.write_text(clean, encoding="utf-8")
    assert dispatch_hook_event("stop", {"conversationId": "sub-coder-17", "workspacePaths": [str(ws)], "terminationReason": "NO_TOOL_CALL"}) == {"decision": "allow"}
    dispatch_hook_event("pre-invocation", {"conversationId": "orch-17", "workspacePaths": [str(ws)], "lastUserInput": ""})
    root_stop = dispatch_hook_event("stop", {"conversationId": "orch-17", "workspacePaths": [str(ws)], "terminationReason": "NO_TOOL_CALL"})
    assert root_stop["decision"] == "continue"


def test_scenario_18_overwrite_existing_file_and_quoted_readonly_executables(tmp_path: Path) -> None:
    from suite.policies.agent_gate_policy import is_safe_readonly_command
    from suite.services.lifecycle_service import dispatch_hook_event

    # 1) Arquivo legado pré-existente com 360 linhas: Overwrite reduzindo para 355 passa, inflando para 365 nega
    ws = tmp_path / "legacy_360"
    (ws / "src").mkdir(parents=True)
    legacy = ws / "src" / "big_adapter.py"
    legacy.write_text("# Role: adapter\n" + "\n".join(f"V_{i} = {i}" for i in range(359)) + "\n", encoding="utf-8")
    dispatch_hook_event("session-start", {"conversationId": "c18", "workspacePaths": [str(ws)], "lastUserInput": "Trim"})
    smaller = "# Role: adapter\n" + "\n".join(f"V_{i} = {i}" for i in range(354)) + "\n"
    larger = "# Role: adapter\n" + "\n".join(f"V_{i} = {i}" for i in range(364)) + "\n"
    assert dispatch_hook_event("pre-tool", {"conversationId": "c18", "workspacePaths": [str(ws)], "toolCall": {"name": "write_file", "args": {"Path": str(legacy), "Content": smaller, "Overwrite": True}}})["decision"] == "allow"
    assert dispatch_hook_event("pre-tool", {"conversationId": "c18", "workspacePaths": [str(ws)], "toolCall": {"name": "write_file", "args": {"Path": str(legacy), "Content": larger, "Overwrite": True}}})["decision"] == "deny"

    # 2) Executáveis entre aspas no sandbox somente-leitura + bloqueio de flags/tokens cotados maliciosos
    assert is_safe_readonly_command(r'"C:\Users\usuario\.gemini\config\plugins\agent-engineering-suite\bin\suite-cli.cmd" review-verdict --workspace "t:\codigos\proj" --reviewer-role spec-reviewer --verdict APPROVED --summary "Zero rm ou curl"') is True
    assert is_safe_readonly_command(r'"C:\Python314\python.exe" "tools\dev.py" check') is True
    assert is_safe_readonly_command(r'"/usr/bin/python3" -m pytest -q') is True
    assert is_safe_readonly_command(r'"C:\Python314\python.exe" tools/dev.py check && rm -rf /') is False
    assert is_safe_readonly_command('pytest "-c" evil.ini') is False
    assert is_safe_readonly_command('git status "-c" core.fsmonitor="calc.exe"') is False
    assert is_safe_readonly_command('rg "--pre" "sh" pattern') is False
    assert is_safe_readonly_command('find . -exec "rm" {} +') is False
    assert is_safe_readonly_command("find . -name '*.py'") is False
    assert is_safe_readonly_command("echo hello") is False
    hooks_data = json.loads((Path(__file__).resolve().parent.parent / "hooks.json").read_text(encoding="utf-8"))
    matcher = hooks_data["agent-engineering-suite"]["PreToolUse"][0]["matcher"]
    assert "schedule" in matcher and "ask_question" in matcher

    from suite.policies.code_hygiene_policy import is_production_code_file, simulate_proposed_edit, validate_code_hygiene
    from suite.policies.python_ast_guard import validate_python_ast_guard

    assert validate_python_ast_guard("test_isolated.py", "def test_empty():\n    x = 1\n") != []
    assert validate_python_ast_guard("test_isolated.py", "def test_eq(self):\n    self.assertEqual(1, 1)\n") == []
    assert validate_python_ast_guard("unit_test.py", "def test_r():\n    with pytest.raises(ValueError):\n        raise ValueError()\n") == []
    assert validate_python_ast_guard("src/p.py", "# Role: policy\ndef f():\n    try:\n        return 1\n    except ValueError:\n        _ = 1\n") != []
    assert validate_python_ast_guard("src/p.py", "# Role: policy\ndef f():\n    return 1\n") == []
    assert is_production_code_file("docs/README.md") is False and is_production_code_file("") is False
    assert simulate_proposed_edit("old", {"Content": "n1"}) == "n1" and simulate_proposed_edit("old", {"FileContent": "n2"}) == "n2"
    assert simulate_proposed_edit("hello", {"ReplacementChunks": [{"TargetContent": "", "ReplacementContent": "X"}, {"TargetContent": "missing", "ReplacementContent": "Y"}]}) == "hello"
    assert validate_code_hygiene("src/small.py", "# Role: policy\nX = 1\n", is_new_file=True) == []


def test_scenarios_19_20_21_real_antigravity_lifecycle_fully_idle_active_children_and_batch_reset(tmp_path: Path, monkeypatch) -> None:
    import suite.services.review_certification_service as rcs, suite.services.verification_service as vs
    from suite.adapters.verification_store_adapter import VerificationStoreAdapter
    from suite.services.lifecycle_service import dispatch_hook_event
    from suite.services.review_certification_service import get_tree_gate_status

    repo = tmp_path / "ws_r19"
    repo.mkdir()
    (repo / "pyproject.toml").write_text("[project]\nname='r19'\n", encoding="utf-8")
    ws, ws_l = str(repo), [str(repo)]
    (repo / "src").mkdir(exist_ok=True)
    m1, m2 = repo / "src" / "m1_policy.py", repo / "src" / "m2_policy.py"
    body, dirty_paths = "# Role: policy\ndef calc(v: int) -> int:\n    return v + 1\n", []
    monkeypatch.setattr(vs, "inspect_git_modified_code_files", lambda _r: list(dirty_paths))
    monkeypatch.setattr(rcs, "inspect_git_modified_code_files", lambda _r: list(dirty_paths))
    dispatch_hook_event("session-start", {"conversationId": "r19", "workspacePaths": ws_l, "lastUserInput": "Wave1"})
    for mp in (m1, m2):
        assert dispatch_hook_event("pre-tool", {"conversationId": "r19", "workspacePaths": ws_l, "toolCall": {"name": "write_file", "args": {"Path": str(mp), "Content": body}}})["decision"] == "allow"
        mp.write_text(body, encoding="utf-8")
        dirty_paths.append(mp)

    # Cenário 19: PreInvocation(invocationNum > 1) preserva espera armada por schedule/ask_question/send_message no mesmo turno
    for tool_c in ({"name": "schedule", "args": {"DurationSeconds": 30}}, {"name": "ask_question", "args": {"questions": []}}):
        dispatch_hook_event("pre-tool", {"conversationId": "r19", "workspacePaths": ws_l, "toolCall": tool_c})
        dispatch_hook_event("pre-invocation", {"conversationId": "r19", "workspacePaths": ws_l, "invocationNum": 2})
        assert dispatch_hook_event("stop", {"conversationId": "r19", "workspacePaths": ws_l, "terminationReason": "NO_TOOL_CALL", "fullyIdle": True}) == {"decision": "allow"}
    dispatch_hook_event("pre-tool", {"conversationId": "r19", "workspacePaths": ws_l, "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "spec-reviewer"}}})
    dispatch_hook_event("session-start", {"conversationId": "rev-19", "workspacePaths": ws_l, "lastUserInput": ""})
    dispatch_hook_event("pre-invocation", {"conversationId": "r19", "workspacePaths": ws_l, "invocationNum": 1})
    assert dispatch_hook_event("stop", {"conversationId": "r19", "workspacePaths": ws_l, "terminationReason": "NO_TOOL_CALL", "fullyIdle": True})["decision"] == "continue"
    dispatch_hook_event("pre-tool", {"conversationId": "r19", "workspacePaths": ws_l, "toolCall": {"name": "send_message", "args": {"Recipient": "rev-19", "Message": "Audite"}}})
    dispatch_hook_event("pre-invocation", {"conversationId": "r19", "workspacePaths": ws_l, "invocationNum": 3})
    assert dispatch_hook_event("stop", {"conversationId": "r19", "workspacePaths": ws_l, "terminationReason": "NO_TOOL_CALL", "fullyIdle": True}) == {"decision": "allow"}
    dispatch_hook_event("pre-invocation", {"conversationId": "r19", "workspacePaths": ws_l, "invocationNum": 1})

    # Cenário 20: fullyIdle=False libera background + isolamento anti-contaminação de run_command paralelo
    assert dispatch_hook_event("stop", {"conversationId": "r19", "workspacePaths": ws_l, "terminationReason": "NO_TOOL_CALL", "fullyIdle": False}) == {"decision": "allow"}
    assert dispatch_hook_event("stop", {"conversationId": "r19", "workspacePaths": ws_l, "terminationReason": "NO_TOOL_CALL", "fullyIdle": True})["decision"] == "continue"
    dispatch_hook_event("session-start", {"conversationId": "peer-top", "workspacePaths": ws_l, "lastUserInput": "Peer"})
    peer_py = repo / "src" / "peer_mod_policy.py"
    dispatch_hook_event("pre-tool", {"conversationId": "r19", "workspacePaths": ws_l, "toolCall": {"name": "run_command", "args": {"CommandLine": "pytest -q"}}})
    peer_py.write_text(body, encoding="utf-8")
    dirty_paths.append(peer_py)
    dispatch_hook_event("post-tool", {"conversationId": "r19", "workspacePaths": ws_l, "toolCall": {"name": "run_command", "args": {"CommandLine": "pytest -q"}}})
    vstore = VerificationStoreAdapter()
    assert not any("peer_mod_policy" in p for p in get_tree_gate_status(ws, "r19")["touched_files"])
    dispatch_hook_event("pre-tool", {"conversationId": "peer-top", "workspacePaths": ws_l, "toolCall": {"name": "send_message", "args": {"Recipient": "r19", "Message": "Oi r19, sou peer-top"}}})
    assert dispatch_hook_event("pre-tool", {"conversationId": "peer-top", "workspacePaths": ws_l, "toolCall": {"name": "write_file", "args": {"Path": str(peer_py), "Content": body}}})["decision"] == "allow"
    assert vstore.is_recent_peer_write("r19", ws, str(peer_py)) is True
    dispatch_hook_event("pre-tool", {"conversationId": "r19", "workspacePaths": ws_l, "toolCall": {"name": "run_command", "args": {"CommandLine": "echo local"}}})
    peer_py.write_text(body + "# peer\n", encoding="utf-8")
    dispatch_hook_event("post-tool", {"conversationId": "r19", "workspacePaths": ws_l, "toolCall": {"name": "run_command", "args": {"CommandLine": "echo local"}}})
    assert not any("peer_mod_policy" in p for p in get_tree_gate_status(ws, "r19")["touched_files"])

    # Cenário 21: Árvore verificada + working tree limpo pós-commit preserva arquivos e reinicia próximo lote (PreToolUse + PostToolUse)
    st_before = get_tree_gate_status(ws, "r19")
    assert len(st_before["touched_files"]) == 2
    vstore.mark_tree_verified("r19", "pytest", st_before["files_digest"])
    dirty_paths.clear()
    assert dirty_paths == []
    assert m1.exists() and m2.exists()
    tfile, t_body = repo / "tests" / "test_only.py", "def test_one():\n    x = 2\n    assert x == 2\n"
    tfile.parent.mkdir(exist_ok=True)
    dispatch_hook_event("pre-tool", {"conversationId": "r19", "workspacePaths": ws_l, "toolCall": {"name": "send_message", "args": {"Recipient": "peer-top", "Message": "Oi peer-top, alinhado"}}})
    assert dispatch_hook_event("pre-tool", {"conversationId": "r19", "workspacePaths": ws_l, "toolCall": {"name": "write_file", "args": {"Path": str(tfile), "Content": t_body}}})["decision"] == "allow"
    tfile.write_text(t_body, encoding="utf-8")
    dirty_paths.append(tfile)
    st_after = get_tree_gate_status(ws, "r19")
    assert len(st_after["touched_files"]) == 1 and "test_only.py" in st_after["touched_files"][0] and st_after["requires_reviews"] is False
    dispatch_hook_event("pre-tool", {"conversationId": "r19", "workspacePaths": ws_l, "toolCall": {"name": "schedule", "args": {"DurationSeconds": 10}}})
    dispatch_hook_event("pre-invocation", {"conversationId": "r19", "workspacePaths": ws_l, "invocationNum": "invalid"})
    assert dispatch_hook_event("stop", {"conversationId": "r19", "workspacePaths": ws_l, "terminationReason": "NO_TOOL_CALL", "fullyIdle": True})["decision"] == "continue"
    vstore.mark_tree_verified("r19", "pytest", get_tree_gate_status(ws, "r19")["files_digest"])
    dirty_paths.clear()
    assert dirty_paths == [] and tfile.exists()
    sh_file = repo / "tests" / "test_shell_wave2.py"
    dispatch_hook_event("pre-tool", {"conversationId": "r19", "workspacePaths": ws_l, "toolCall": {"name": "run_command", "args": {"CommandLine": "echo w2"}}})
    sh_file.write_text("def test_w2():\n    y = 2\n    assert y == 2\n", encoding="utf-8")
    dirty_paths.append(sh_file)
    dispatch_hook_event("post-tool", {"conversationId": "r19", "workspacePaths": ws_l, "toolCall": {"name": "run_command", "args": {"CommandLine": "echo w2"}}})
    st_shell = get_tree_gate_status(ws, "r19")
    assert len(st_shell["touched_files"]) == 1 and "test_shell_wave2.py" in st_shell["touched_files"][0] and sh_file.exists()
