# Role: adapter
"""Testes de regressão de segurança e fronteiras da Spec 0012 (Rodada 1 + mutação AST)."""

from __future__ import annotations

import subprocess
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, strategies as st

from suite.adapters.mutation_runner_adapter import parse_safe_test_argv, run_isolated_mutation_trial
from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter
from suite.adapters.project_db_write_adapter import ProjectDbWriteAdapter
from suite.adapters.review_verification_adapter import upsert_spec_with_vision_links
from suite.adapters.verification_state_adapter import execute_full_workspace_verification
from suite.adapters.verification_store_adapter import VerificationStoreAdapter
from suite.policies.verify_command_policy import (
    _normalize_runner_basename,
    detect_zero_test_pass,
    validate_verify_cmd_tokens,
)
from suite.services.project_db_service import project_init, project_upsert_vision
from suite.services.review_certification_service import verify_workspace_suite


def _ok_proc(stdout: str = "5 passed in 0.05s\n", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=["cmd"], returncode=0, stdout=stdout, stderr=stderr)


def _seed_minimal_ws(tmp_path: Path, name: str, *, with_policy_file: bool = False) -> tuple[Path, Path | None]:
    ws = tmp_path / name
    (ws / "src").mkdir(parents=True, exist_ok=True)
    (ws / "tests").mkdir(parents=True, exist_ok=True)
    (ws / "tests" / "test_demo.py").write_text(
        "# Role: adapter\nimport pytest\n\ndef test_ok() -> None:\n    assert 1 == 1\n",
        encoding="utf-8",
    )
    policy_file: Path | None = None
    if with_policy_file:
        policy_file = ws / "src" / "sample_policy.py"
        policy_file.write_text("# Role: policy\ndef check_val(x: int) -> bool:\n    return x > 0\n", encoding="utf-8")
    return ws, policy_file


@pytest.mark.parametrize(
    "blocked_cmd",
    [
        ["sh", "-c", "echo ok"], ["bash", "script.sh"], ["cmd", "/c", "dir"], ["cmd.exe", "/k", "echo ok"],
        ["powershell", "-NoProfile", "test"], ["pwsh", "run.ps1"], ["true"], ["echo", "10 passed"],
        ["python", "--version"], ["python", "-v"], ["python"], ["node", "-v"], ["node", "--version"], ["node"],
        ["C:\\Windows\\System32\\cmd.exe", "test"], ["/usr/bin/bash", "test.sh"], ["unknown-runner", "test"],
        ["-c", "test"], ["--eval=runner", "check"], ["-command=runner", "check"],
    ],
)
def test_validate_verify_cmd_blocks_shells_noops_and_unlisted_runners(blocked_cmd: list[str]) -> None:
    ok, msg = validate_verify_cmd_tokens(blocked_cmd)
    assert ok is False, f"Esperava bloqueio para {blocked_cmd!r}"
    assert isinstance(msg, str) and len(msg.strip()) > 0


@pytest.mark.parametrize(
    "inline_cmd",
    [
        ["python", '-c"print(1)"'], ["python", '-Bc"1"'], ["python", '-Ic"1"'], ["python", "-Bc", "print(1)"],
        ["python", "-Ic", "print(1)"], ["python", "-ep", "1"], ["python", "-c=1"], ["node", '-e"1"'],
        ["node", "-p", "1"], ["node", "--print=1"], ["node", "-pe", "1"], ["node", "-e=1"], ["node", "-p=1"],
        ["powershell", "-ec", "QQ=="], ["cmd", "/k", "echo ok"], ["pytest", "/c", "echo ok"], ["pytest", "/kfoo"],
        ["pytest", "-cfoo"], ["pytest", "-efoo"], ["pytest", "-ec", "QQ=="], ["pytest", "-ep", "Bypass"],
        ["pytest", "-enc=QQ=="], ["pytest", "-encodedcommand=QQ=="],
    ],
)
def test_validate_verify_cmd_blocks_combined_and_glued_inline_flags(inline_cmd: list[str]) -> None:
    ok, msg = validate_verify_cmd_tokens(inline_cmd)
    assert ok is False, f"Esperava bloqueio de flag inline para {inline_cmd!r}"
    assert isinstance(msg, str) and len(msg.strip()) > 0


@pytest.mark.parametrize(
    "meta_cmd",
    [
        ["pytest", "foo&bar"], ["pytest", "a^b"], ["pytest", "%PATH%"], ["pytest", "!VAR!"],
        ["pytest", "a\x00b"], ["pytest", "a\nb"], ["pytest", "a\rb"], ["pytest", "a>b"],
        ["pytest", "a<b"], ["pytest", "&"], ["pytest", "2>&1"],
    ],
)
def test_validate_verify_cmd_blocks_cmd_and_shell_metacharacters(meta_cmd: list[str]) -> None:
    ok, msg = validate_verify_cmd_tokens(meta_cmd)
    assert ok is False, f"Esperava bloqueio de metacaractere para {meta_cmd!r}"
    assert isinstance(msg, str) and len(msg.strip()) > 0


@pytest.mark.parametrize(
    "valid_cmd",
    [
        ["python", "tools/dev.py", "check"], ["pytest", "-q", "--cov=src", "--color=yes"], ["npm", "test"],
        ["cargo", "test"], ["python", "-m", "unittest"], ["python.exe", "-B", "-m", "pytest", "-q"],
        ["C:\\Python314\\python.exe", "tools/dev.py", "check"], ["npm.cmd", "test"], ["gradlew.bat", "test"],
        ["pytest", "-q", "-x", "-s", "-v"], ["go", "test", "./..."], ["python", "-m", "pytest", "-p", "no:cacheprovider"], ["node", "--test", "tests/a.test.js"],
    ],
)
def test_validate_verify_cmd_allows_legitimate_runners_and_flags(valid_cmd: list[str]) -> None:
    ok, msg = validate_verify_cmd_tokens(valid_cmd)
    assert ok is True, f"Esperava comando válido para {valid_cmd!r}, obteve: {msg}"
    assert msg == ""


def test_validate_verify_cmd_boundaries_and_non_str_inputs() -> None:
    assert validate_verify_cmd_tokens("pytest")[0] is False  # type: ignore[arg-type] -- fronteira de tipo
    assert validate_verify_cmd_tokens(["pytest", 123])[0] is False  # type: ignore[list-item] -- token não-string
    assert validate_verify_cmd_tokens([".exe", "test"])[0] is False
    assert _normalize_runner_basename(".exe") == ".exe"
    assert _normalize_runner_basename("C:\\bin\\pytest.EXE") == "pytest"
    ok_zero_go, msg_go = detect_zero_test_pass("testing: warning: no tests to run\n"), "go"
    assert ok_zero_go is not None and msg_go == "go"
    assert detect_zero_test_pass("ok\tgithub.com/acme/pkg\t0.01s\n?   \tgithub.com/acme/empty\t[no test files]\n") is None


@given(
    runner=st.sampled_from(["python", "pytest", "npm", "cargo", "go", "dotnet"]),
    arg=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789._/-=", min_size=1, max_size=24),
)
def test_property_validate_verify_cmd_tokens_is_deterministic_and_pure(runner: str, arg: str) -> None:
    first = validate_verify_cmd_tokens([runner, arg])
    second = validate_verify_cmd_tokens([runner, arg])
    assert first == second
    assert isinstance(first[0], bool) and isinstance(first[1], str)


def test_execute_full_workspace_verification_handles_oserror_mutation_error_and_drops_dead_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws, policy_file = _seed_minimal_ws(tmp_path, "verify_err_ws", with_policy_file=True)
    assert policy_file is not None
    monkeypatch.setattr("suite.adapters.verification_state_adapter.resolve_real_python_executable", lambda: "python")

    def _raise_not_found(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError("runner ausente no PATH")

    monkeypatch.setattr("suite.adapters.verification_state_adapter.run_silent", _raise_not_found)
    res_os = execute_full_workspace_verification(str(ws), [], [])
    assert res_os["ok"] is False
    assert "runner ausente no PATH" in str(res_os.get("error") or "")
    assert "zero_test_blocked" not in res_os

    monkeypatch.setattr("suite.adapters.verification_state_adapter.run_silent", lambda argv, **kw: _ok_proc())
    monkeypatch.setattr(
        "suite.adapters.verification_state_adapter.execute_mutation_trial",
        lambda *a, **kw: {"success": False, "error": "falha interna na mutação"},
    )
    res_mut = execute_full_workspace_verification(str(ws), [str(policy_file)], [])
    assert res_mut["ok"] is False
    assert "falha interna na mutação" in str(res_mut.get("error") or "")
    assert "zero_test_blocked" not in res_mut

    store = PresenceStoreAdapter()
    store.upsert_session("r-sec-0012", str(ws), str(ws), "m", "spec0012", "ACTIVE", 10.0)
    vstore = VerificationStoreAdapter(store)
    vstore.mark_tree_dirty("r-sec-0012", str(ws / "tests" / "test_demo.py"), is_new_file=False, repo_root=str(ws))
    res_suite = verify_workspace_suite(str(ws), conv_id="r-sec-0012")
    assert res_suite["ok"] is True
    assert "zero_test_blocked" not in res_suite


def test_serialize_json_list_sanitizes_blanks_and_rejects_non_string_items(tmp_path: Path) -> None:
    ws = tmp_path / "json_list_ws"
    ws.mkdir()
    assert project_init(str(ws), name="json_list_ws", stack="python")["ok"] is True
    project_upsert_vision(str(ws), item_id="v-1", milestone="M1", domain="rigor", title="Visao", status="partial")

    writer = ProjectDbWriteAdapter()
    assert writer.upsert_spec(
        ws,
        spec_id="sp-write",
        title="Spec Write Adapter",
        rejected_alternatives='["", "  ", "Alt válida"]',
        status="draft",
    )["ok"] is True
    assert upsert_spec_with_vision_links(
        ws,
        spec_id="sp-atomic",
        title="Spec Atomic Adapter",
        domain_scope="verify-rigor",
        vision_item_ids=["v-1"],
        rejected_alternatives='["", "  ", "Alt válida"]',
        status="draft",
    )["ok"] is True

    with closing(ProjectDbCoreAdapter().connect_ro(ws)) as conn:
        for sid in ("sp-write", "sp-atomic"):
            row = conn.execute("SELECT rejected_alternatives FROM specs WHERE id = ?;", (sid,)).fetchone()
            assert row is not None and row["rejected_alternatives"] == '["Alt válida"]'
        assert conn.execute("PRAGMA integrity_check;").fetchone()[0] == "ok"
        assert conn.execute("PRAGMA foreign_key_check;").fetchall() == []

    for bad_input in ("[123]", [123]):
        with pytest.raises(ValueError, match="strings"):
            writer.upsert_spec(ws, spec_id="sp-bad1", title="Bad 1", rejected_alternatives=bad_input)  # type: ignore[arg-type] -- teste de rejeição de tipo
        with pytest.raises(ValueError, match="strings"):
            upsert_spec_with_vision_links(ws, spec_id="sp-bad2", title="Bad 2", rejected_alternatives=bad_input)  # type: ignore[arg-type] -- teste de rejeição de tipo


def test_execute_full_workspace_verification_triggers_mutation_for_relative_touched_policy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws, _ = _seed_minimal_ws(tmp_path, "rel_touched_ws", with_policy_file=False)
    mod = ws / "src" / "mod_policy.py"
    mod.write_text("# Role: policy\ndef positive(n: int) -> bool:\n    return n > 0\n", encoding="utf-8")
    (tmp_path / "outside_policy.py").write_text("# Role: policy\ndef leak(n: int) -> bool:\n    return n > 0\n", encoding="utf-8")
    mutated_targets: list[str] = []
    monkeypatch.setattr("suite.adapters.verification_state_adapter.resolve_real_python_executable", lambda: "python")
    monkeypatch.setattr("suite.adapters.verification_state_adapter.run_silent", lambda argv, **kw: _ok_proc())
    monkeypatch.setattr(
        "suite.adapters.verification_state_adapter.execute_mutation_trial",
        lambda target_file, test_command, **kw: (mutated_targets.append(target_file) or {"success": True, "mutants_tested": 1, "killed": 1, "survived": []}),
    )
    res = execute_full_workspace_verification(str(ws), ["src/mod_policy.py", "../outside_policy.py", "src/missing_policy.py"], [])
    assert res["ok"] is True
    assert res["mutants_survived"] == 0
    assert mutated_targets == [str(mod.resolve())]


def test_parse_safe_test_argv_strips_paired_single_quotes_on_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("suite.adapters.mutation_runner_adapter.os.name", "nt")
    expected = ["C:/Program Files/Python/python.exe", "-m", "pytest", "tests/test_a.py"]
    argv = parse_safe_test_argv("'C:/Program Files/Python/python.exe' -m pytest 'tests/test_a.py'", python_resolver=lambda: expected[0])
    assert argv == expected
    assert all(not (tok.startswith("'") or tok.endswith("'")) for tok in argv)
    argv_double = parse_safe_test_argv('"C:/Program Files/Python/python.exe" -m pytest "tests/test_a.py"', python_resolver=lambda: expected[0])
    assert argv_double == expected
    with pytest.raises(ValueError):
        parse_safe_test_argv("'C:/Program Files/Python/python.exe' -c 'print(1)'", python_resolver=lambda: "python")
    with pytest.raises(ValueError):
        parse_safe_test_argv("'unclosed.exe -m pytest", python_resolver=lambda: "python")


def test_mutation_trial_injects_no_cacheprovider_and_policy_keeps_node_p_blocked(tmp_path: Path) -> None:
    assert validate_verify_cmd_tokens(["python", "-m", "pytest", "-p", "no:cacheprovider"]) == (True, "")
    assert all(validate_verify_cmd_tokens(b)[0] is False for b in (["node", "-p", "1"], ["node", "-p=1"], ["node", "-p1"]))
    ws, policy_file = _seed_minimal_ws(tmp_path, "no_cache_ws", with_policy_file=True)
    assert policy_file is not None
    seen: list[list[str]] = []
    res = run_isolated_mutation_trial(str(policy_file), "pytest", max_mutants=2, cwd_override=ws, use_cache=False, runner=lambda argv, **kw: (seen.append(list(argv)) or subprocess.CompletedProcess(argv, 1, "", "failed")))
    assert res["success"] is True and seen
    assert all("-p" in a and "no:cacheprovider" in a and a[a.index("-p") + 1] == "no:cacheprovider" for a in seen)
    assert not (ws / ".pytest_cache").exists()
