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
    touched = ws / "src" / "clean_policy.py"
    code = "# Role: policy\ndef ok(x: int) -> int:\n    return x + 1\n"
    dispatch_hook_event("session-start", {"conversationId": "c14-root", "workspacePaths": [str(ws)], "lastUserInput": "Clean"})
    dispatch_hook_event("pre-tool", {"conversationId": "c14-root", "workspacePaths": [str(ws)], "toolCall": {"name": "write_file", "args": {"Path": str(touched), "Content": code}}})
    touched.write_text(code, encoding="utf-8")
    before = dispatch_mcp_tool("gate_status", {"workspace": str(ws), "conv_id": "c14-root"})["files_digest"]

    # Outro arquivo qualquer no diretório não altera digest nem candidatos de gate_status
    (ws / "src" / "unrelated.py").write_text("# Role: policy\ndef u() -> int:\n    return 0\n", encoding="utf-8")
    after = dispatch_mcp_tool("gate_status", {"workspace": str(ws), "conv_id": "c14-root"})["files_digest"]
    assert before == after and len(before) == 64


@given(
    sep=st.sampled_from(["--", "-", "—"]),
    code=st.sampled_from(["E402", "F401", "E402, F401"]),
)
def test_scenario_15_noqa_and_type_ignore_parser_accuracy_property(sep: str, code: str) -> None:
    from suite.policies.python_ast_guard import validate_python_ast_guard

    valid_noqa = f"# Role: adapter\nimport sys  # noqa: {code} {sep} ajuste necessario de path\n"
    assert validate_python_ast_guard("scripts/setup_models.py", valid_noqa) == []

    valid_ti = f"# Role: adapter\nx = fn()  # type: ignore[arg-type] {sep} tipagem dinamica do driver\n"
    assert validate_python_ast_guard("scripts/setup_models.py", valid_ti) == []

    for bare in (
        "# Role: adapter\nimport sys  # noqa\n",
        "# Role: adapter\nimport sys  # noqa:\n",
        "# Role: adapter\nimport sys  # noqa: E402\n",
        "# Role: adapter\nx = 1  # type: ignore\n",
        "# Role: adapter\nx = 1  # type: ignore[arg-type]\n",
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

    # 1) Arquivo legado pré-existente com 260 linhas: Overwrite reduzindo para 255 passa, inflando para 265 nega
    ws = tmp_path / "legacy_260"
    (ws / "src").mkdir(parents=True)
    legacy = ws / "src" / "big_adapter.py"
    old_body = "# Role: adapter\n" + "\n".join(f"V_{i} = {i}" for i in range(259)) + "\n"
    legacy.write_text(old_body, encoding="utf-8")

    dispatch_hook_event("session-start", {"conversationId": "c18", "workspacePaths": [str(ws)], "lastUserInput": "Trim"})
    smaller = "# Role: adapter\n" + "\n".join(f"V_{i} = {i}" for i in range(254)) + "\n"
    larger = "# Role: adapter\n" + "\n".join(f"V_{i} = {i}" for i in range(264)) + "\n"

    ok_res = dispatch_hook_event("pre-tool", {"conversationId": "c18", "workspacePaths": [str(ws)], "toolCall": {"name": "write_file", "args": {"Path": str(legacy), "Content": smaller, "Overwrite": True}}})
    assert ok_res["decision"] == "allow"

    bad_res = dispatch_hook_event("pre-tool", {"conversationId": "c18", "workspacePaths": [str(ws)], "toolCall": {"name": "write_file", "args": {"Path": str(legacy), "Content": larger, "Overwrite": True}}})
    assert bad_res["decision"] == "deny"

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
    assert "schedule" in hooks_data["agent-engineering-suite"]["PreToolUse"][0]["matcher"]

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
