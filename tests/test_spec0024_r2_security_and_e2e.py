# Role: adapter
"""Regressões R2 da Spec 0024: bloqueio RCE, blindagem smoke-probe, isolamento Presence, auto-smoke e E2E real."""

from __future__ import annotations

import json, shutil, sqlite3, subprocess
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any
import pytest

from suite.adapters import verification_state_adapter
from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter
from suite.adapters.smoke_probe_adapter import execute_isolated_smoke_probe
from suite.adapters.static_analysis_adapter import run_repo_static_checks
from suite.adapters.verification_store_adapter import VerificationStoreAdapter
from suite.controllers import suite_cli
from suite.policies.agent_gate_policy import is_safe_readonly_command
from suite.policies.smoke_execution_policy import tokenize_smoke_cmd, validate_smoke_cmd_tokens
from suite.policies.verify_command_policy import validate_static_cmd_tokens, validate_verify_cmd_tokens
from suite.services.lifecycle_service import dispatch_hook_event
from suite.services.review_certification_service import get_tree_gate_status, verify_workspace_suite
from suite.services.verification_service import evaluate_stop_gate


def test_r2_inline_rce_flags_blocked_and_safe_exceptions_preserved() -> None:
    blocked_cmds = (
        ["npx", "-c", "whoami"], ["npm", "exec", "-c", "whoami"], ["npx", "--call", "whoami"],
        ["npx", "--call=whoami"], ["npm", "--call=whoami"], ["bun", "-e", "1+1"],
        ["bun", "-p", "1+1"], ["bun", "-pe", "1"], ["bun", "--eval=1"], ["go", "-c", "./..."],
    )
    for cmd in blocked_cmds:
        for fn in (validate_verify_cmd_tokens, validate_static_cmd_tokens, validate_smoke_cmd_tokens):
            ok, reason = fn(cmd)
            assert ok is False and len(reason) > 0, (fn.__name__, cmd)
        joined = " ".join(cmd)
        assert is_safe_readonly_command(joined) is False, joined
        assert is_safe_readonly_command(f"bin/suite-cli smoke-probe --cmd '{joined}'") is False, joined

    for allowed in (["nvgt", "-c", "main.nvgt"], ["go", "build", "-C", ".", "-o", "smoke_out", "./..."]):
        for fn in (validate_verify_cmd_tokens, validate_static_cmd_tokens, validate_smoke_cmd_tokens):
            assert fn(allowed) == (True, ""), (fn.__name__, allowed)
        assert is_safe_readonly_command(f"bin/suite-cli smoke-probe --cmd '{' '.join(allowed)}'") is True
    assert validate_verify_cmd_tokens(["pytest", "-p", "no:cacheprovider"]) == (True, "")
    assert validate_smoke_cmd_tokens(["pytest", "-p", "no:cacheprovider"]) == (True, "")
    for bad_o in (["node", "-p", "1"], ["go", "build", "-C", ".", "-o"], ["go", "build", "-C", ".", "-o", "evil", "./..."], ["python", "app.py", "-o", "smoke_out"], ["python", "app.py", "--write"], ["python", "app.py", "--output=out.txt"]):
        assert validate_smoke_cmd_tokens(bad_o)[0] is False and (bad_o[0] != "node" or validate_verify_cmd_tokens(bad_o)[0] is False)


def test_r2_smoke_probe_sandbox_and_lifecycle_post_tool(tmp_path: Path) -> None:
    rejected_ro = (
        'bin/suite-cli smoke-probe --cm "python -c 1"',
        """bin/suite-cli smoke-probe --cmd 'python "-c" "1"'""",
        'bin/suite-cli smoke-probe --cmd "npx -c whoami"',
        'bin/suite-cli smoke-probe --cmd "bun -e 1"',
        """bin/suite-cli smoke-probe --cmd 'ruff check "--fix" .'""",
        'bin/suite-cli smoke-probe --cmd "suite-cli project upsert-spec --id s1"',
        'bin/suite-cli smoke-probe --cmd "python src/suite/controllers/suite_cli.py verify"',
        'bin/suite-cli smoke-probe --cmd "python -m compileall src"',
        'bin/suite-cli smoke-probe --cmd "make test"',
        "bin/suite-cli smoke-probe --json=1",
    )
    for cmd_line in rejected_ro:
        assert is_safe_readonly_command(cmd_line) is False, cmd_line
    assert is_safe_readonly_command('bin/suite-cli smoke-probe --cmd "suite-cli status"') is True
    assert is_safe_readonly_command('bin/suite-cli smoke-probe --cmd "python src/suite/controllers/suite_cli.py status"') is True
    assert tokenize_smoke_cmd('python "-c" "1"') == ["python", "-c", "1"]
    assert tokenize_smoke_cmd("""python "'nested'" """) is None and tokenize_smoke_cmd('python "unclosed') is None
    assert tokenize_smoke_cmd("python app.py --help") == ["python", "app.py", "--help"]

    with pytest.raises(SystemExit) as exc_info:
        suite_cli.main(["smoke-probe", "--cm", "python app.py"])
    assert exc_info.value.code == 2

    ws = tmp_path / "ws_sbx"; (ws / "src").mkdir(parents=True)
    app_py = ws / "app.py"; app_py.write_text("# Role: controller\nX = 1\n", encoding="utf-8")
    calls: list[list[str]] = []

    def _never_run(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    for bad_override in ("python app.py --file=../../etc/passwd", "suite-cli status --workspace=..", f"python {ws}", "python src", "python ."):
        res = execute_isolated_smoke_probe(ws, cmd_override=bad_override, runner=_never_run)
        assert res["ok"] is False and res["executed"] is False and len(res["error"]) > 0, bad_override
    assert calls == []

    payload = {
        "conversationId": "conv-smoke-dirty", "workspacePaths": [str(ws)],
        "toolCall": {"name": "run_command", "args": {"CommandLine": 'bin/suite-cli smoke-probe --cmd "python app.py --help"'}},
    }
    assert get_tree_gate_status(str(ws), conv_id="conv-smoke-dirty")["dirty_code"] is False
    assert dispatch_hook_event("pre-tool", payload)["decision"] == "allow"
    app_py.write_text("# Role: controller\nX = 2\n", encoding="utf-8")
    dispatch_hook_event("post-tool", payload)
    assert get_tree_gate_status(str(ws), conv_id="conv-smoke-dirty")["dirty_code"] is True


def test_r2_top_level_main_chat_isolation_and_stop_gate(tmp_path: Path) -> None:
    ws = tmp_path / "ws_presence_iso"
    (ws / "src").mkdir(parents=True)
    mod_py = ws / "src" / "mod.py"
    mod_py.write_text("# Role: value\nV = 1\n", encoding="utf-8")
    store = PresenceStoreAdapter()
    assert store.upsert_session("chat-a", str(ws), str(ws), "m", "Tarefa A", "ACTIVE", 1000.0, explicit_role="") == "chat-a"
    with closing(store.connect()) as conn:
        conn.execute(
            "INSERT INTO subagent_spawns (parent_id, root_session_id, agent_role, remaining_slots, repo_root, spawned_at) VALUES "
            "('chat-a', 'chat-a', 'spec-reviewer', 1, ?, 1000.0), ('chat-a', 'chat-a', 'run_workflow', 32, ?, 1000.0)",
            (str(ws), str(ws)),
        )
    assert store.upsert_session("chat-b", str(ws), str(ws), "m", "Tarefa B", "ACTIVE", 1001.0, explicit_role="") == "chat-b"
    assert store.get_session_identity("chat-b") == ("chat-b", "main")
    with closing(store.connect()) as conn:
        spawns = [(r["agent_role"], r["remaining_slots"]) for r in conn.execute("SELECT agent_role, remaining_slots FROM subagent_spawns ORDER BY agent_role").fetchall()]
        assert spawns == [("run_workflow", 32), ("spec-reviewer", 1)]
        assert [tuple(r) for r in conn.execute("PRAGMA integrity_check;").fetchall()] == [("ok",)]
        assert conn.execute("PRAGMA foreign_key_check;").fetchall() == []
    assert store.upsert_session("rev-sub", str(ws), str(ws), "m", "", "ACTIVE", 1002.0, explicit_role="") == "chat-a"
    assert store.get_session_identity("rev-sub") == ("chat-a", "spec-reviewer")
    VerificationStoreAdapter(store).mark_tree_dirty("chat-b", str(mod_py), is_new_file=False, repo_root=str(ws))
    stop_res = evaluate_stop_gate({"conversationId": "chat-b", "workspacePaths": [str(ws)], "terminationReason": "NO_TOOL_CALL"}, store=store)
    assert stop_res["decision"] == "continue"


def test_r2_auto_smoke_rust_go_node_and_real_e2e(tmp_path: Path) -> None:
    seen: list[dict[str, Any]] = []

    def _rec_runner(argv: list[str], cwd: Any = None, env: dict[str, str] | None = None, **_kw: Any) -> subprocess.CompletedProcess[str]:
        seen.append({"argv": list(argv), "cwd": Path(cwd), "env": dict(env or {})})
        return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")

    ws_rust, ws_go, ws_node_no, ws_node_bin = tmp_path / "r", tmp_path / "g", tmp_path / "n0", tmp_path / "n1"
    ws_rust.mkdir(); (ws_rust / "Cargo.toml").write_text('[package]\nname="r"\nversion="0.1.0"\n', encoding="utf-8")
    ws_go.mkdir(); (ws_go / "go.mod").write_text("module example.com/g\n", encoding="utf-8")
    ws_node_no.mkdir(); (ws_node_no / "package.json").write_text(json.dumps({"scripts": {"build": "tsc"}}), encoding="utf-8")
    (ws_node_bin / "bin").mkdir(parents=True)
    (ws_node_bin / "package.json").write_text(json.dumps({"bin": {"cli": "bin/cli.js"}, "scripts": {"build": "tsc"}}), encoding="utf-8")
    (ws_node_bin / "bin" / "cli.js").write_text("console.log('ok');\n", encoding="utf-8")

    r_no_lock = execute_isolated_smoke_probe(ws_rust, runner=_rec_runner, stack_id="rust")
    assert r_no_lock["ok"] is True and r_no_lock["executed"] is False and r_no_lock["command"] == "" and seen == []
    (ws_rust / "Cargo.lock").write_text("version = 3\n", encoding="utf-8")
    r_res = execute_isolated_smoke_probe(ws_rust, runner=_rec_runner, stack_id="rust")
    r_call = seen[-1]
    assert r_res["ok"] is True and r_res["executed"] is True and not r_call["cwd"].exists()
    assert r_call["argv"][1:] == ["check", "--manifest-path", str((ws_rust / "Cargo.toml").resolve()), "--locked", "--target-dir", str(r_call["cwd"].resolve() / "target")]
    assert r_call["env"]["CARGO_TARGET_DIR"] == str(r_call["cwd"].resolve() / "target")

    g_res = execute_isolated_smoke_probe(ws_go, runner=_rec_runner, stack_id="go")
    g_call = seen[-1]
    assert g_res["ok"] is True and g_res["executed"] is True and not g_call["cwd"].exists()
    assert g_call["argv"][1:] == ["build", "-C", str(ws_go.resolve()), "-o", str(g_call["cwd"].resolve() / "smoke_out"), "./..."]
    assert g_call["env"]["GOCACHE"] == str(g_call["cwd"].resolve() / "gocache")

    n0_before = len(seen)
    n0_res = execute_isolated_smoke_probe(ws_node_no, runner=_rec_runner, stack_id="node")
    assert n0_res["ok"] is True and n0_res["executed"] is False and n0_res["command"] == "" and len(seen) == n0_before
    n1_res = execute_isolated_smoke_probe(ws_node_bin, runner=_rec_runner, stack_id="node")
    assert n1_res["ok"] is True and n1_res["executed"] is True and n1_res["command"] == "node bin/cli.js --help"
    assert seen[-1]["argv"][1:] == [str((ws_node_bin / "bin" / "cli.js").resolve()), "--help"]

    ws_e2e = tmp_path / "ws_e2e"
    (ws_e2e / "tests").mkdir(parents=True)
    app_py = ws_e2e / "app.py"
    ok_src = '# Role: controller\nVERSION = "1.0"\nif __name__ == "__main__":\n    print("usage: app")\n'
    bad_src = '# Role: controller\nimport sys\nVERSION = "1.0"\nif __name__ == "__main__":\n    print("broken cli", file=sys.stderr)\n    raise SystemExit(1)\n'
    app_py.write_text(ok_src, encoding="utf-8")
    (ws_e2e / "tests" / "test_app.py").write_text('import app\ndef test_ver():\n    assert app.VERSION == "1.0"\n', encoding="utf-8")

    real = execute_isolated_smoke_probe(ws_e2e, cmd_override="python app.py --help")
    assert real["ok"] is True and real["executed"] is True and real["exit_code"] == 0
    assert "usage: app" in real["stdout_excerpt"] and real["command"] == "python app.py --help"
    assert str(ws_e2e) not in real["command"] and real["isolated_cwd"] and not Path(real["isolated_cwd"]).exists()
    assert {p.name for p in ws_e2e.iterdir()} == {"app.py", "tests"}

    ProjectDbCoreAdapter.ensure_db(ws_e2e)
    with closing(sqlite3.connect(str(ProjectDbCoreAdapter.project_db_path(ws_e2e)))) as conn:
        conn.execute("INSERT OR REPLACE INTO project_meta (key, value, updated_at) VALUES ('smoke_cmd', 'python app.py --help', '2026-12-14T00:00:00Z')")
        conn.commit()
    VerificationStoreAdapter().mark_tree_dirty("e2e-conv", str(app_py), is_new_file=False, repo_root=str(ws_e2e))
    app_py.write_text(bad_src, encoding="utf-8")
    fail_v = verify_workspace_suite(workspace=str(ws_e2e), conv_id="e2e-conv")
    assert fail_v["ok"] is False and fail_v["static_passed"] is True and fail_v["smoke_passed"] is False and "broken cli" in fail_v["error"]
    assert get_tree_gate_status(str(ws_e2e), conv_id="e2e-conv")["dirty_code"] is True

    app_py.write_text(ok_src, encoding="utf-8")
    pass_v = verify_workspace_suite(workspace=str(ws_e2e), conv_id="e2e-conv")
    gate = get_tree_gate_status(str(ws_e2e), conv_id="e2e-conv")
    assert pass_v["ok"] is True and pass_v["static_passed"] is True and pass_v["smoke_passed"] is True
    assert gate["dirty_code"] is False and gate["verify_receipt"]["valid"] is True
    assert gate["verify_receipt"]["static_passed"] is True and gate["verify_receipt"]["smoke_passed"] is True


def test_r2_fail_open_edges_and_eff_stack_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    missing = tmp_path / "missing_ws"
    assert run_repo_static_checks(missing, "python")["ok"] is False
    miss_sm = execute_isolated_smoke_probe(missing)
    assert miss_sm["ok"] is False and miss_sm["exit_code"] == 1

    ws = tmp_path / "ws_edges"
    (ws / "src").mkdir(parents=True); (ws / "tests").mkdir(parents=True)
    (ws / "pyproject.toml").write_text("[project]\nname='edge'\n", encoding="utf-8")
    mod_py = ws / "src" / "m.py"
    mod_py.write_text("# Role: adapter\nX = 1\n", encoding="utf-8")
    (ws / "tests" / "test_m.py").write_text("from src import m\ndef test_ok():\n    assert m.X == 1\n", encoding="utf-8")

    for bad_rc in (None, True):
        def _bad_runner(argv: list[str], _rc: Any = bad_rc, **_kw: Any) -> Any:
            return SimpleNamespace(returncode=_rc, stdout="", stderr="")
        st = run_repo_static_checks(ws, "python", runner=_bad_runner, available_tools={"ruff"})
        sm = execute_isolated_smoke_probe(ws, cmd_override="python src/m.py --help", runner=_bad_runner)
        assert st["ok"] is False and st["checks"][0]["exit_code"] == 1
        assert sm["ok"] is False and sm["exit_code"] == 1

    rec_new = get_tree_gate_status(str(ws), conv_id="never-ver")["verify_receipt"]
    assert rec_new["static_passed"] is False and rec_new["smoke_passed"] is False and rec_new["valid"] is False
    vstore = VerificationStoreAdapter()
    vstore.mark_tree_dirty("def-dirty", str(mod_py), is_new_file=False, repo_root=str(ws))
    st_dirty = vstore.get_tree_state("def-dirty")
    assert st_dirty["last_verified_static_passed"] is False and st_dirty["last_verified_smoke_passed"] is False
    _, dig = vstore.compute_candidate_entries_and_digest([str(mod_py)], workspace=ws)
    for cid, s_ok, m_ok in (("bad-st", False, True), ("bad-sm", True, False)):
        vstore.mark_tree_dirty(cid, str(mod_py), is_new_file=False, repo_root=str(ws))
        vstore.mark_tree_verified(cid, "cmd", dig, static_passed=s_ok, smoke_passed=m_ok)
        rec = get_tree_gate_status(str(ws), conv_id=cid)["verify_receipt"]
        assert rec["static_passed"] is s_ok and rec["smoke_passed"] is m_ok and rec["valid"] is False

    assert verification_state_adapter._resolve_effective_stack(ws, [str(mod_py)], "custom", ["make", "test"]) == "python"
    assert verification_state_adapter._resolve_effective_stack(ws, [], "custom", ["python3.14.exe", "-m", "pytest"]) == "python"
    ProjectDbCoreAdapter.ensure_db(ws)
    with closing(sqlite3.connect(str(ProjectDbCoreAdapter.project_db_path(ws)))) as conn:
        conn.execute("INSERT OR REPLACE INTO project_meta (key, value, updated_at) VALUES ('verify_cmd', 'make test', '2026-12-14T00:00:00Z')")
        conn.commit()
    ran: list[list[str]] = []
    monkeypatch.setattr(verification_state_adapter, "run_silent", lambda argv, **_kw: (ran.append(list(argv)) or subprocess.CompletedProcess(argv, 0, stdout="1 passed\n", stderr="")))
    monkeypatch.setattr(shutil, "which", lambda name: name if name == "ruff" else None)
    ver = verification_state_adapter.execute_full_workspace_verification(str(ws), [str(mod_py)], [])
    assert ver["ok"] is True and ver["static_passed"] is True
    assert any("ruff" in Path(c[0]).stem.lower() for c in ran) and any(c[:2] == ["make", "test"] for c in ran)
