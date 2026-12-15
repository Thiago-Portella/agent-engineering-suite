# Role: adapter
"""Testes TDD da Spec 0024: análise estática/build repo-wide, smoke real no verify_receipt e smoke-probe isolado."""

from __future__ import annotations

import json, os, shutil, sqlite3, subprocess
from contextlib import closing
from pathlib import Path
from typing import Any
import pytest
from hypothesis import given, settings, strategies as st

from suite.adapters.presence_store_adapter import PRESENCE_SCHEMA_VERSION, PresenceStoreAdapter
from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter
from suite.adapters.silent_subprocess_adapter import resolve_real_python_executable, run_silent
from suite.adapters.verification_store_adapter import VerificationStoreAdapter
from suite.controllers import suite_cli
from suite.policies.agent_gate_policy import is_safe_readonly_command
from suite.policies.mcp_tools_catalog import TOOLS_CATALOG
from suite.services.review_certification_service import get_tree_gate_status

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_c1_plan_static_checks_multistack_and_custom_validation() -> None:
    from suite.policies.static_analysis_policy import plan_static_checks
    from suite.policies.verify_command_policy import validate_static_cmd_tokens

    assert plan_static_checks("python", available_tools={"ruff", "mypy", "pyright"}, has_ruff_config=False) == [["ruff", "check", "--no-cache", "--select", "E9,F", "."]]
    py_cmds = plan_static_checks("python", available_tools={"ruff", "mypy", "pyright"}, has_ruff_config=False, has_mypy_config=True, has_pyright_config=True)
    assert py_cmds == [["ruff", "check", "--no-cache", "--select", "E9,F", "."], ["mypy", "."], ["pyright"]]
    assert plan_static_checks("python", available_tools={"ruff"}, has_ruff_config=True) == [["ruff", "check", "--no-cache", "."]]
    assert plan_static_checks("python", available_tools=set(), has_mypy_config=True, has_pyright_config=True) == []
    node_cmds = plan_static_checks("node", available_tools={"tsc", "eslint", "npm"}, has_tsconfig=True, has_eslint_config=True, has_build_script=True)
    assert node_cmds == [["tsc", "--noEmit"], ["eslint", "."], ["npm", "run", "build"]]
    assert plan_static_checks("node", available_tools={"tsc", "eslint", "npm"}) == []
    rust_clippy = plan_static_checks("rust", available_tools={"cargo", "clippy"})
    rust_check = plan_static_checks("rust", available_tools={"cargo"})
    assert len(rust_clippy) == 1 and rust_clippy[0][:2] == ["cargo", "clippy"]
    assert len(rust_check) == 1 and rust_check[0][:2] == ["cargo", "check"]
    assert plan_static_checks("rust", available_tools=set()) == []
    assert plan_static_checks("go", available_tools={"go"}) == [["go", "vet", "./..."]]
    assert plan_static_checks("go", available_tools=set()) == []
    assert plan_static_checks("nvgt", available_tools={"nvgt"}, nvgt_entrypoint="main.nvgt") == [["nvgt", "-c", "main.nvgt"]]
    assert plan_static_checks("nvgt", available_tools={"nvgt"}, nvgt_entrypoint="") == []
    assert plan_static_checks("python", available_tools=set(), custom_argv=["ruff", "check", "--no-cache", "."]) == [["ruff", "check", "--no-cache", "."]]
    with pytest.raises(ValueError):
        plan_static_checks("python", available_tools={"ruff"}, custom_argv=["bash", "-c", "true"])
    assert validate_static_cmd_tokens(["ruff", "check", "--no-cache", "."])[0] is True
    assert validate_static_cmd_tokens(["bash", "-c", "true"])[0] is False
    assert validate_static_cmd_tokens([])[0] is False


@settings(max_examples=20, deadline=None)
@given(codes=st.lists(st.one_of(st.integers(min_value=-5, max_value=5), st.booleans()), min_size=0, max_size=6))
def test_c1_property_evaluate_static_check_results(codes: list[int | bool]) -> None:
    from suite.policies.static_analysis_policy import evaluate_static_check_results

    items = [{"command": f"tool_{i}", "exit_code": c, "stderr": f"err_{i}"} for i, c in enumerate(codes)]
    res = evaluate_static_check_results(items)
    expected_ok = all(type(c) is int and c == 0 for c in codes)
    assert res["ok"] is expected_ok
    if expected_ok:
        assert res.get("failures", []) == []
    else:
        assert len(res.get("failures", [])) >= 1


def test_c1_smoke_cmd_validation_and_auto_detection() -> None:
    from suite.policies.smoke_execution_policy import plan_auto_smoke_command, validate_smoke_cmd_tokens

    for valid_cmd in (["python", "cli.py", "--help"], ["nvgt", "-c", "main.nvgt"], ["suite-cli", "status"]):
        ok, reason = validate_smoke_cmd_tokens(valid_cmd)
        assert ok is True and reason == "", valid_cmd
    bad_cmds = (
        [], ["python", "-c", "print(1)"], ["bash", "-c", "ls"], ["ruff", "check", "--fix", "."], ["npm", "install"],
        ["python", "cli.py", ";", "ls"], ["python", "cli.py", "|", "cat"],
        ["python", "cli.py", "&&", "whoami"], ["python", "cli.py", ">", "out.txt"],
    )
    for bad_cmd in bad_cmds:
        ok, reason = validate_smoke_cmd_tokens(bad_cmd)
        assert ok is False and len(reason) > 0, bad_cmd
    suite_cmd = plan_auto_smoke_command("python", has_suite_cli=True)
    py_cli = plan_auto_smoke_command("python", python_cli_script="app.py")
    dev_cmd = plan_auto_smoke_command("python", has_dev_py=True)
    rust_cmd, go_cmd = plan_auto_smoke_command("rust", has_cargo_lock=True), plan_auto_smoke_command("go")
    node_cmd = plan_auto_smoke_command("node", node_cli_script="bin/cli.js")
    assert suite_cmd is not None and "status" in suite_cmd and any("suite" in t for t in suite_cmd)
    assert py_cli == ["python", "app.py", "--help"]
    assert dev_cmd is not None and "doctor" in dev_cmd and any("dev.py" in t for t in dev_cmd)
    assert rust_cmd == ["cargo", "check", "--manifest-path", "Cargo.toml", "--locked"]
    assert go_cmd == ["go", "build", "-C", ".", "-o", "smoke_out", "./..."]
    assert node_cmd == ["node", "bin/cli.js", "--help"]
    assert plan_auto_smoke_command("rust", has_cargo_lock=False) is None and plan_auto_smoke_command("rust") is None
    assert plan_auto_smoke_command("node") is None
    assert plan_auto_smoke_command("python") is None
    for auto_cmd in (suite_cmd, py_cli, dev_cmd, rust_cmd, go_cmd, node_cmd):
        assert validate_smoke_cmd_tokens(auto_cmd)[0] is True


def test_c2_static_analysis_adapter_blocks_verify_and_uses_no_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from suite.adapters import static_analysis_adapter
    from suite.adapters.verification_state_adapter import execute_full_workspace_verification

    ws = tmp_path / "ws_c2"
    (ws / "src").mkdir(parents=True)
    (ws / "tests").mkdir(parents=True)
    (ws / "src" / "mod.py").write_text("# Role: value\nX = 1\n", encoding="utf-8")
    (ws / "tests" / "test_mod.py").write_text("from src import mod\ndef test_ok():\n    assert mod.X == 1\n", encoding="utf-8")
    captured, seen_env = [], {}
    monkeypatch.setenv("PATH", r"C:\Users\u\AppData\Local\Microsoft\WindowsApps" + os.pathsep + os.environ.get("PATH", ""))

    def _ok_runner(argv: list[str], env: dict[str, str] | None = None, **_kw: Any) -> subprocess.CompletedProcess[str]:
        captured.append(list(argv))
        seen_env.update(env or {})
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    ok_res = static_analysis_adapter.run_repo_static_checks(ws, "python", runner=_ok_runner, available_tools={"ruff"})
    path_parts = seen_env["PATH"].split(os.pathsep)
    assert ok_res["ok"] is True and len(captured) == 1 and "--no-cache" in captured[0]
    assert os.path.normcase(os.path.normpath(path_parts[0])) == os.path.normcase(os.path.normpath(str(Path(resolve_real_python_executable()).parent)))
    assert next(i for i, p in enumerate(path_parts) if "windowsapps" in p.lower()) > 0
    assert not (ws / ".ruff_cache").exists()

    def _fail_runner(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 1, stdout="src/mod.py:1:1: F401 unused import", stderr="")

    fail_res = static_analysis_adapter.run_repo_static_checks(ws, "python", runner=_fail_runner, available_tools={"ruff"})
    assert fail_res["ok"] is False and "F401" in str(fail_res.get("error", ""))
    monkeypatch.setattr(static_analysis_adapter, "run_silent", _fail_runner)
    monkeypatch.setattr(shutil, "which", lambda name: name if name == "ruff" else None)
    ver_res = execute_full_workspace_verification(str(ws), [str(ws / "src" / "mod.py")], [])
    assert ver_res["ok"] is False
    assert ver_res.get("static_passed") is False
    assert "F401" in str(ver_res.get("error", ""))


def test_c2_repo_ruff_toml_and_zero_errors() -> None:
    ruff_toml = REPO_ROOT / "ruff.toml"
    assert ruff_toml.is_file(), "ruff.toml ausente na raiz do repositório."
    proc = run_silent([shutil.which("ruff") or "ruff", "check", "--no-cache", "."], cwd=REPO_ROOT, timeout=30.0)
    assert proc.returncode == 0, f"ruff check --no-cache . falhou:\n{proc.stdout}\n{proc.stderr}"
    assert not (REPO_ROOT / ".ruff_cache").exists()


def test_c3_project_meta_static_and_smoke_commands(tmp_path: Path) -> None:
    from suite.adapters.verify_command_adapter import resolve_project_smoke_command, resolve_project_static_command

    empty_ws, ws = tmp_path / "ws_empty", tmp_path / "ws_meta"
    empty_ws.mkdir()
    ws.mkdir()
    assert resolve_project_static_command(empty_ws) == (None, None)
    assert resolve_project_smoke_command(empty_ws) == (None, None)
    ProjectDbCoreAdapter.ensure_db(ws)
    db_path = ProjectDbCoreAdapter.project_db_path(ws)
    with closing(sqlite3.connect(str(db_path))) as conn:
        conn.execute("INSERT OR REPLACE INTO project_meta (key, value, updated_at) VALUES ('static_check_cmd', 'ruff check --no-cache .', '2026-12-14T00:00:00Z')")
        conn.execute("INSERT OR REPLACE INTO project_meta (key, value, updated_at) VALUES ('smoke_cmd', 'python app.py --help', '2026-12-14T00:00:00Z')")
        conn.commit()
    st_tokens, st_err = resolve_project_static_command(ws)
    sm_tokens, sm_err = resolve_project_smoke_command(ws)
    assert st_err is None and st_tokens is not None and "--no-cache" in st_tokens
    assert sm_err is None and sm_tokens is not None and sm_tokens[-2:] == ["app.py", "--help"]
    with closing(sqlite3.connect(str(db_path))) as conn:
        conn.execute("INSERT OR REPLACE INTO project_meta (key, value, updated_at) VALUES ('static_check_cmd', 'bash -c true', '2026-12-14T00:00:00Z')")
        conn.execute("INSERT OR REPLACE INTO project_meta (key, value, updated_at) VALUES ('smoke_cmd', 'python -c \"print(1)\"', '2026-12-14T00:00:00Z')")
        conn.commit()
    bad_st, bad_st_err = resolve_project_static_command(ws)
    bad_sm, bad_sm_err = resolve_project_smoke_command(ws)
    assert bad_st is None and bool(bad_st_err)
    assert bad_sm is None and bool(bad_sm_err)


def test_c3_isolated_smoke_probe_and_verify_receipt_v4(tmp_path: Path, isolated_plugin_data: Path) -> None:
    from suite.adapters.smoke_probe_adapter import execute_isolated_smoke_probe

    assert PRESENCE_SCHEMA_VERSION == 4
    ws = tmp_path / "ws_smoke"
    ws.mkdir()
    app_py, sentinel, seen = ws / "app.py", ws / "sentinel.txt", {}
    app_py.write_text("print('ok')\n", encoding="utf-8")
    sentinel.write_text("intact", encoding="utf-8")

    def _fake_runner(argv: list[str], cwd: Any = None, **_kw: Any) -> subprocess.CompletedProcess[str]:
        seen.update({"argv": list(argv), "cwd": str(cwd), "cwd_existed": Path(cwd).is_dir()})
        return subprocess.CompletedProcess(argv, 0, stdout="usage: app\n", stderr="")

    res = execute_isolated_smoke_probe(ws, cmd_override="python app.py --help", runner=_fake_runner)
    iso_path = Path(seen["cwd"])
    assert res["ok"] is True and res["exit_code"] == 0 and seen["cwd_existed"] is True
    assert iso_path.resolve() != ws.resolve() and iso_path.name.startswith("suite_smoke_probe_")
    assert not iso_path.exists()
    assert any(Path(a).is_absolute() and Path(a).resolve() == app_py.resolve() for a in seen["argv"][1:])
    assert sentinel.read_text(encoding="utf-8") == "intact" and {p.name for p in ws.iterdir()} == {"app.py", "sentinel.txt"}
    assert execute_isolated_smoke_probe(ws, cmd_override="python -c 'print(1)'", runner=_fake_runner)["ok"] is False
    store = PresenceStoreAdapter()
    with closing(store.connect()) as conn:
        assert int(conn.execute("PRAGMA user_version;").fetchone()[0]) == 4
        assert [tuple(r) for r in conn.execute("PRAGMA integrity_check;").fetchall()] == [("ok",)]
        assert conn.execute("PRAGMA foreign_key_check;").fetchall() == []
        conn.execute(
            "INSERT INTO subagent_spawns (parent_id, root_session_id, agent_role, remaining_slots, repo_root, spawned_at) VALUES ('wf-p', 'wf-root', 'run_workflow', 2, ?, 1000.0)",
            (str(ws),),
        )
    assert store.upsert_session("chat-b", str(ws), str(ws), "m", "Tarefa independente", "ACTIVE", 1001.0, explicit_role="") == "chat-b"
    assert store.get_session_identity("chat-b") == ("chat-b", "main")
    assert store.upsert_session("top-orch", str(ws), str(ws), "m", "Nova tarefa", "ACTIVE", 1002.0, explicit_role="orchestrator") == "top-orch"
    vstore = VerificationStoreAdapter(store)
    vstore.mark_tree_dirty("c3-tree", str(app_py), is_new_file=False, repo_root=str(ws))
    _, digest = vstore.compute_candidate_entries_and_digest([str(app_py)], workspace=ws)
    vstore.mark_tree_verified(
        "c3-tree", "tools/dev.py check", digest, mutants_survived=0, static_passed=True, smoke_passed=True, smoke_cmd="python app.py --help",
    )
    receipt = get_tree_gate_status(str(ws), conv_id="c3-tree")["verify_receipt"]
    assert receipt["valid"] is True and receipt["command"] == "tools/dev.py check"
    assert receipt["static_passed"] is True and receipt["smoke_passed"] is True
    assert receipt["smoke_cmd"] == "python app.py --help" and isolated_plugin_data.is_dir()


def test_c4_smoke_probe_cli_sandbox_and_catalog_preserved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    from suite.adapters import smoke_probe_adapter
    from suite.controllers import smoke_cli_controller
    from suite.services.smoke_probe_service import run_smoke_probe

    assert is_safe_readonly_command("bin/suite-cli smoke-probe --workspace . --json") is True
    assert is_safe_readonly_command("bin/suite-cli smoke-probe --workspace . && rm -rf /") is False
    assert is_safe_readonly_command("bin/suite-cli smoke-probe --cmd 'python -c 1'") is False
    assert is_safe_readonly_command("bin/suite-cli smoke-probe --workspace . ; ls") is False
    ws = tmp_path / "ws_cli"
    (ws / "tools").mkdir(parents=True)
    (ws / "tools" / "dev.py").write_text("# Role: controller\n", encoding="utf-8")
    monkeypatch.setattr(smoke_probe_adapter, "run_silent", lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, stdout="[DOCTOR OK]\n", stderr=""))
    svc_res = run_smoke_probe(str(ws))
    assert svc_res["ok"] is True and svc_res["exit_code"] == 0
    assert callable(smoke_cli_controller.register_smoke_subparser) and callable(smoke_cli_controller.dispatch_smoke_cli)
    rc = suite_cli.main(["smoke-probe", "--workspace", str(ws), "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0 and payload["ok"] is True and payload["exit_code"] == 0
    assert "suite_smoke_probe_" in str(payload.get("isolated_cwd", ""))
    ctrl_path = REPO_ROOT / "src" / "suite" / "controllers" / "smoke_cli_controller.py"
    assert ctrl_path.is_file() and "suite.adapters" not in ctrl_path.read_text(encoding="utf-8")
    assert len(TOOLS_CATALOG) == 30
    assert len(list((REPO_ROOT / "agents").glob("*.md"))) == 10
    assert len([p for p in (REPO_ROOT / "skills").iterdir() if p.is_dir()]) == 15
