# Role: adapter
"""Regressões R4 da Spec 0024: allowlist Go/Cargo, runner nu, ADS/samefile, pytest -ra, dirty_code, node --run, NVGT .zip e race v3->v4."""

from __future__ import annotations

import os, sqlite3, subprocess, threading
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.smoke_probe_adapter import _is_suite_cli_file, _resolve_workspace_tokens, execute_isolated_smoke_probe
from suite.adapters.static_analysis_adapter import run_repo_static_checks
from suite.policies.agent_gate_policy import is_safe_readonly_command
from suite.policies.smoke_execution_policy import validate_smoke_cmd_tokens
from suite.policies.stack_command_policy import is_full_verification_command
from suite.policies.verify_command_policy import validate_static_cmd_tokens, validate_verify_cmd_tokens
from suite.services.lifecycle_service import dispatch_hook_event
from suite.services.review_certification_service import get_tree_gate_status


def _make_recorder() -> tuple[list[dict[str, Any]], Any]:
    calls: list[dict[str, Any]] = []
    def _rec(argv: list[str], cwd: Any = None, env: dict[str, str] | None = None, **_kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append({"argv": list(argv), "cwd": Path(cwd), "env": dict(env or {})})
        return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")
    return calls, _rec


def test_r4_go_build_cargo_check_allowlists_and_bare_runner(tmp_path: Path) -> None:
    ws_go, ws_rs, iso_direct = tmp_path / "ws_go", tmp_path / "ws_rs", tmp_path / "iso_direct"
    for d in (ws_go, ws_rs, iso_direct): d.mkdir()
    (ws_go / "go.mod").write_text("module example.com/r4\n", encoding="utf-8"); (ws_go / "main.go").write_text("package main\nfunc main() {}\n", encoding="utf-8")
    (ws_rs / "Cargo.toml").write_text("[package]\nname='r4'\nversion='0.1.0'\n", encoding="utf-8"); (ws_rs / "Cargo.lock").write_text("# lock\n", encoding="utf-8")
    keep_rs = ws_rs / "keep.txt"; keep_rs.write_text("intact", encoding="utf-8")
    calls, rec = _make_recorder()

    go_blocked = (
        ["go", "build", "-C", ".", "--o", "README.md", "./..."], ["go", "build", "-C", ".", "--o=hooks.json", "./..."],
        ["go", "build", "-C", ".", "-toolexec", "cmd", "./..."], ["go", "build", "-C", ".", "-pkgdir=pwn", "./..."],
        ["go", "build", "-C", ".", "-mod=mod", "./..."], ["go", "build", "-C", ".", "-gcflags=-cpuprofile=README.md", "./..."],
    )
    for cmd in go_blocked:
        ok, reason = validate_smoke_cmd_tokens(cmd); joined = " ".join(cmd)
        assert ok is False and len(reason) > 0, cmd; assert is_safe_readonly_command(f'bin/suite-cli smoke-probe --cmd "{joined}"') is False, joined
        assert execute_isolated_smoke_probe(ws_go, cmd_override=joined, runner=rec)["ok"] is False
    assert calls == []

    go_ok = "go build -C . -o smoke_out -mod=readonly -trimpath ./..."
    assert validate_smoke_cmd_tokens(go_ok.split()) == (True, ""); assert is_safe_readonly_command(f'bin/suite-cli smoke-probe --cmd "{go_ok}"') is True
    assert execute_isolated_smoke_probe(ws_go, cmd_override=go_ok, runner=rec)["ok"] is True
    go_argv, go_cwd = calls[-1]["argv"], calls[-1]["cwd"].resolve()
    assert go_argv[1:4] == ["build", "-C", str(ws_go.resolve())]; assert Path(go_argv[go_argv.index("-o") + 1]).resolve().is_relative_to(go_cwd)
    assert "-mod=readonly" in go_argv and "-trimpath" in go_argv and go_argv[-1] == "./..."

    n_before = len(calls)
    cargo_blocked = (
        ["cargo", "check", "--manifest-path", "Cargo.toml", "--locked", "--config", "build.rustc=powershell"],
        ["cargo", "check", "--manifest-path", "Cargo.toml", "--locked", "--target-dir", "/tmp/x"],
        ["cargo", "check", "--manifest-path", "Cargo.toml", "--locked", "-Z", "unstable-options"],
    )
    for cmd in cargo_blocked:
        ok, reason = validate_smoke_cmd_tokens(cmd); joined = " ".join(cmd)
        assert ok is False and len(reason) > 0, cmd; assert is_safe_readonly_command(f'bin/suite-cli smoke-probe --cmd "{joined}"') is False, joined
        assert execute_isolated_smoke_probe(ws_rs, cmd_override=joined, runner=rec)["ok"] is False
    assert len(calls) == n_before
    with pytest.raises(ValueError, match="--target-dir"):
        _resolve_workspace_tokens(["cargo", "check", "--manifest-path", "Cargo.toml", "--locked", "--target-dir", "out"], ws_rs, iso_direct)
    with pytest.raises(ValueError, match="'--'"):
        _resolve_workspace_tokens(["go", "build", "-C", ".", "--o", "README.md", "./..."], ws_go, iso_direct)

    cargo_ok = "cargo check --manifest-path Cargo.toml --locked --offline --all-targets"
    assert validate_smoke_cmd_tokens(cargo_ok.split()) == (True, ""); assert is_safe_readonly_command(f'bin/suite-cli smoke-probe --cmd "{cargo_ok}"') is True
    assert execute_isolated_smoke_probe(ws_rs, cmd_override=cargo_ok, runner=rec)["ok"] is True
    rs_argv, rs_cwd = calls[-1]["argv"], calls[-1]["cwd"].resolve()
    assert rs_argv[rs_argv.index("--manifest-path") + 1] == str((ws_rs / "Cargo.toml").resolve()); assert rs_argv[rs_argv.index("--target-dir") + 1] == str(rs_cwd / "target")
    assert "--offline" in rs_argv and "--all-targets" in rs_argv and keep_rs.read_text(encoding="utf-8") == "intact"

    for cmd in (["C:/dir/go.exe", "version"], ["/tmp/evil/python", "app.py"], ["../../cargo", "--help"]):
        ok, reason = validate_smoke_cmd_tokens(cmd); joined = " ".join(cmd)
        assert ok is False and len(reason) > 0, cmd; assert is_safe_readonly_command(joined) is False
        assert is_safe_readonly_command(f'bin/suite-cli smoke-probe --cmd "{joined}"') is False
        assert execute_isolated_smoke_probe(ws_go, cmd_override=joined, runner=rec)["ok"] is False
        with pytest.raises(ValueError, match="nome nu"):
            _resolve_workspace_tokens(cmd, ws_go, iso_direct)


def test_r4_ntfs_ads_and_samefile_suite_cli_guard(tmp_path: Path) -> None:
    ws, iso_dir = tmp_path / "ws_ads", tmp_path / "iso_ads"
    cli_path, other_py = ws / "src" / "suite" / "controllers" / "suite_cli.py", ws / "other.py"
    cli_path.parent.mkdir(parents=True); iso_dir.mkdir()
    cli_path.write_text("# Role: controller\n", encoding="utf-8"); other_py.write_text("# Role: controller\n", encoding="utf-8")
    calls, rec = _make_recorder()

    ads_tokens = ["python", "src/suite/controllers/suite_cli.py::$DATA", "verify"]; ads_cmd = " ".join(ads_tokens)
    assert validate_smoke_cmd_tokens(ads_tokens)[0] is False; assert validate_smoke_cmd_tokens(["python", "src/suite/controllers/suite_cli.py:alt", "verify"])[0] is False
    assert is_safe_readonly_command(ads_cmd) is False; assert is_safe_readonly_command(f'bin/suite-cli smoke-probe --cmd "{ads_cmd}"') is False
    res_ads = execute_isolated_smoke_probe(ws, cmd_override=ads_cmd, runner=rec)
    assert res_ads["ok"] is False and res_ads["executed"] is False; assert calls == []
    with pytest.raises(ValueError, match="NTFS ADS"):
        _resolve_workspace_tokens(ads_tokens, ws, iso_dir)

    alias_py = ws / "alias_entry.py"; os.link(cli_path, alias_py)
    assert _is_suite_cli_file(alias_py, cli_path) is True; assert _is_suite_cli_file(Path("suite_cli.py::$DATA"), cli_path) is True
    assert _is_suite_cli_file(other_py, cli_path) is False
    assert execute_isolated_smoke_probe(ws, cmd_override="python alias_entry.py verify", runner=rec)["ok"] is False; assert calls == []
    assert execute_isolated_smoke_probe(ws, cmd_override="python alias_entry.py status", runner=rec)["ok"] is True
    assert execute_isolated_smoke_probe(ws, cmd_override="python other.py verify", runner=rec)["ok"] is True


def test_r4_pytest_ra_nodeid_and_dirty_code_precedence(tmp_path: Path) -> None:
    ws = tmp_path / "ws_pytest_r4"; (ws / "tests").mkdir(parents=True)
    test_x, app_py = ws / "tests" / "test_x.py", ws / "app.py"
    test_x.write_text("# Role: adapter\ndef test_ok(): assert 2 + 2 == 4\n", encoding="utf-8")
    app_py.write_text("# Role: controller\nVAL = 0\n", encoding="utf-8")
    calls, rec = _make_recorder()

    for cmd, exp_last in (
        ("pytest -ra tests/test_x.py", str(test_x.resolve())), ("python -m pytest -ra tests/test_x.py", str(test_x.resolve())),
        ("pytest tests/test_x.py::test_ok", f"{test_x.resolve()}::test_ok"),
    ):
        res = execute_isolated_smoke_probe(ws, cmd_override=cmd, runner=rec)
        assert res["ok"] is True and res["executed"] is True and calls[-1]["argv"][-1] == exp_last
    for bad_cmd in ("pytest -r a tests/test_x.py", "pytest tests/test_x.py::$DATA"):
        res_bad = execute_isolated_smoke_probe(ws, cmd_override=bad_cmd, runner=rec)
        assert res_bad["ok"] is False and res_bad["executed"] is False

    assert is_full_verification_command('bin/suite-cli smoke-probe --cmd "python -m pytest -q"') is True
    assert is_full_verification_command('bin/suite-cli smoke-probe --cmd "python tools/dev.py check --fast"') is True
    dispatch_hook_event("pre-tool", {"conversationId": "conv-r4-sib", "workspacePaths": [str(ws)], "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}}})
    for idx, (cid, cmd_line) in enumerate((
        ("conv-r4-pytest", 'bin/suite-cli smoke-probe --cmd "python -m pytest -q"'),
        ("conv-r4-devchk", 'bin/suite-cli smoke-probe --cmd "python tools/dev.py check"'),
        ("conv-r4-devfast", 'bin/suite-cli smoke-probe --cmd "python tools/dev.py check --fast"'),
    ), start=1):
        payload = {"conversationId": cid, "workspacePaths": [str(ws)], "toolCall": {"name": "run_command", "args": {"CommandLine": cmd_line}}}
        assert dispatch_hook_event("pre-tool", payload)["decision"] == "allow"; dispatch_hook_event("post-tool", payload)
        assert get_tree_gate_status(str(ws), conv_id=cid)["dirty_code"] is False
        assert dispatch_hook_event("pre-tool", payload)["decision"] == "allow"; app_py.write_text(f"# Role: controller\nVAL = {idx}\n", encoding="utf-8")
        dispatch_hook_event("post-tool", payload); assert get_tree_gate_status(str(ws), conv_id=cid)["dirty_code"] is True
    assert get_tree_gate_status(str(ws), conv_id="conv-r4-sib")["dirty_code"] is False


def test_r4_node_run_nvgt_zip_cleanup_and_presence_v3_to_v4_race(tmp_path: Path) -> None:
    for cmd in (["node", "--run", "build"], ["node", "--run=build"], ["bun", "--run", "build"]):
        for validator in (validate_verify_cmd_tokens, validate_static_cmd_tokens, validate_smoke_cmd_tokens):
            ok, reason = validator(cmd); assert ok is False and len(reason) > 0, (validator.__name__, cmd)
        assert is_safe_readonly_command(f'bin/suite-cli smoke-probe --cmd "{" ".join(cmd)}"') is False
    assert validate_static_cmd_tokens(["npm", "run", "build"]) == (True, ""); assert validate_smoke_cmd_tokens(["npm", "run", "build"])[0] is False

    ws_nvgt = tmp_path / "ws_nvgt"; ws_nvgt.mkdir(); (ws_nvgt / "main.nvgt").write_text("void main() {}\n", encoding="utf-8")
    zip_path = ws_nvgt / "main.zip"
    def _nvgt_ok(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        zip_path.write_bytes(b"ephemeral"); return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")
    def _nvgt_err(_argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        zip_path.write_bytes(b"ephemeral"); raise OSError("nvgt crash")

    assert execute_isolated_smoke_probe(ws_nvgt, cmd_override="nvgt -c main.nvgt", runner=_nvgt_ok)["ok"] is True and not zip_path.exists()
    assert execute_isolated_smoke_probe(ws_nvgt, cmd_override="nvgt -c main.nvgt", runner=_nvgt_err)["ok"] is False and not zip_path.exists()
    assert run_repo_static_checks(ws_nvgt, "nvgt", runner=_nvgt_ok, available_tools={"nvgt"})["ok"] is True and not zip_path.exists()
    assert run_repo_static_checks(ws_nvgt, "nvgt", runner=_nvgt_err, available_tools={"nvgt"})["ok"] is False and not zip_path.exists()
    zip_path.write_bytes(b"preexisting-zip"); _, noop_rec = _make_recorder()
    assert execute_isolated_smoke_probe(ws_nvgt, cmd_override="nvgt -c main.nvgt", runner=noop_rec)["ok"] is True and zip_path.read_bytes() == b"preexisting-zip"
    assert run_repo_static_checks(ws_nvgt, "nvgt", runner=noop_rec, available_tools={"nvgt"})["ok"] is True and zip_path.read_bytes() == b"preexisting-zip"

    db_path = tmp_path / "presence_v3_race.db"
    with closing(sqlite3.connect(str(db_path))) as conn:
        conn.execute("CREATE TABLE verification_trees (root_session_id TEXT PRIMARY KEY, repo_root TEXT NOT NULL DEFAULT '', dirty_code INTEGER NOT NULL DEFAULT 0, new_prod_files_json TEXT NOT NULL DEFAULT '[]', touched_files_json TEXT NOT NULL DEFAULT '[]', pre_cmd_snapshot_json TEXT NOT NULL DEFAULT '[]', last_edit_ts REAL NOT NULL DEFAULT 0.0, last_verified_ts REAL NOT NULL DEFAULT 0.0, last_verified_cmd TEXT NOT NULL DEFAULT '', last_verified_digest TEXT NOT NULL DEFAULT '', async_wait_ts REAL NOT NULL DEFAULT 0.0, last_verified_mutants_survived INTEGER NOT NULL DEFAULT 0, active_spec_id TEXT NOT NULL DEFAULT '');")
        conn.execute("INSERT INTO verification_trees (root_session_id, repo_root, last_verified_cmd) VALUES ('v3-root', 'ws', 'tools/dev.py check');")
        conn.execute("PRAGMA user_version = 3;"); conn.commit()
    barrier, errors = threading.Barrier(4), []
    def _worker() -> None:
        try: barrier.wait(); PresenceStoreAdapter(db_path=db_path)
        except Exception as exc: errors.append(exc)
    threads = [threading.Thread(target=_worker) for _ in range(4)]
    for t in threads: t.start()
    for t in threads: t.join()
    assert errors == []
    with closing(sqlite3.connect(str(db_path))) as conn:
        assert int(conn.execute("PRAGMA user_version;").fetchone()[0]) == 5
        assert conn.execute("PRAGMA integrity_check;").fetchall() == [("ok",)]; assert conn.execute("PRAGMA foreign_key_check;").fetchall() == []
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(verification_trees);").fetchall()}
        assert {"last_verified_static_passed", "last_verified_smoke_passed", "last_verified_smoke_cmd"}.issubset(cols)
        assert conn.execute("SELECT last_verified_cmd, last_verified_static_passed, last_verified_smoke_passed, last_verified_smoke_cmd FROM verification_trees WHERE root_session_id='v3-root';").fetchone() == ("tools/dev.py check", 0, 0, "")
