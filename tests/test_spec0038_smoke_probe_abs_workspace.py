# Role: adapter
"""Testes TDD da Spec 0038 (c0038-02): path absoluto contido no workspace no --cmd de smoke-probe."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import time
from contextlib import closing
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from suite.adapters.presence_graph_adapter import PresenceGraphAdapter
from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.repo_root_adapter import resolve_repo_root
from suite.adapters.smoke_probe_adapter import (
    _resolve_workspace_tokens,
    _validate_flag_value,
    execute_isolated_smoke_probe,
)
from suite.policies.readonly_command_policy import is_safe_readonly_command
from suite.policies.smoke_execution_policy import validate_smoke_cmd_tokens
from suite.policies.workspace_path_scope_policy import (
    has_invalid_colon_or_ads,
    has_path_traversal,
    is_abs_path_candidate,
    is_path_within_allowed_workspaces,
    is_safe_smoke_workspace,
    normalize_abs_workspace_path,
    resolve_smoke_cmd_scope,
)
from suite.services.verification_service import process_pre_tool_gate


def _make_dir_link(link_path: Path, target_dir: Path) -> None:
    try:
        os.symlink(str(target_dir), str(link_path), target_is_directory=True)
    except OSError:
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link_path), str(target_dir)], check=True, capture_output=True)


def _try_make_file_symlink(link_path: Path, target_file: Path) -> bool:
    try:
        os.symlink(str(target_file), str(link_path))
        return True
    except OSError:
        return False


def test_workspace_path_scope_policy_normalization_and_fail_closed_boundaries() -> None:
    # Normalização Windows (case-insensitive) vs POSIX (case-sensitive).
    assert normalize_abs_workspace_path(r"T:\Codigos\Repo\Data\Map.sqlite") == "t:/codigos/repo/data/map.sqlite"
    assert normalize_abs_workspace_path("t:/repo/") == "t:/repo"
    assert normalize_abs_workspace_path("/tmp/Repo/Data/") == "/tmp/Repo/Data"
    assert normalize_abs_workspace_path("/tmp/repo/") == "/tmp/repo"

    for bad_norm in (
        "", "   ", "rel/path", "/", "C:/", "C:\\", "//evil/share/a.db", r"\\evil\share\a.db",
        "t:/repo/../secret.db", "t:/repo/./a.db", "/repo/ .. /a.db", "/repo/ . /a.db",
        "t:/repo/a.txt:ads", "/repo/a.txt:ads", "t:rel.db", "t:/repo/%TEMP%",
        "t:/repo/*.db", "t:/repo/?.db", "t:/repo/$HOME", "t:/repo/a\x00.db",
        "t:/repo/a;b", "t:/repo/a|b", "t:/repo/a>b", "-t:/repo/a",
    ):
        assert normalize_abs_workspace_path(bad_norm) == "", bad_norm

    assert is_abs_path_candidate("t:/repo/a.db") is True
    assert is_abs_path_candidate(r"T:\repo\a.db") is True
    assert is_abs_path_candidate("/repo/a.db") is True
    assert is_abs_path_candidate(r"\\evil\share") is True
    assert is_abs_path_candidate("data/a.db") is False
    assert has_invalid_colon_or_ads("t:/repo/a.db") is False
    assert has_invalid_colon_or_ads("t:/repo/a.txt:ads") is True
    assert has_invalid_colon_or_ads("a:b") is True
    assert has_invalid_colon_or_ads("t:rel.db") is True
    assert has_path_traversal("a/../b") is True
    assert has_path_traversal("a/b") is False

    # Contenção positiva.
    assert is_path_within_allowed_workspaces("t:/repo/data/map.sqlite", ("t:/repo",)) is True
    assert is_path_within_allowed_workspaces(r"T:\REPO\Data\Map.sqlite", ("t:/repo",)) is True
    assert is_path_within_allowed_workspaces("t:/repo", ("t:/repo",)) is True
    assert is_path_within_allowed_workspaces("/repo/data/map.sqlite", ("/repo",)) is True
    assert is_path_within_allowed_workspaces("/Repo/data/map.sqlite", ("/Repo",)) is True
    assert is_safe_smoke_workspace(".", ()) is True
    assert is_safe_smoke_workspace("t:/repo/sub", ("t:/repo",)) is True
    assert resolve_smoke_cmd_scope("", ("/repo",)) == ("/repo",)
    assert resolve_smoke_cmd_scope(".", ("/repo",)) == ("/repo",)
    assert resolve_smoke_cmd_scope("./.", ("/repo",)) == ("/repo",)
    assert resolve_smoke_cmd_scope("/repo_a", ("/repo_a", "/repo_b")) == ("/repo_a",)
    assert resolve_smoke_cmd_scope("sub", ("/repo",)) == ("/repo/sub",)
    assert resolve_smoke_cmd_scope("./sub", ("/repo",)) == ("/repo/sub",)
    assert resolve_smoke_cmd_scope("sub", ()) == ()
    assert normalize_abs_workspace_path(None) == ""  # type: ignore[arg-type] -- valida borda fail-closed não-string
    assert is_abs_path_candidate(None) is False  # type: ignore[arg-type] -- valida borda fail-closed não-string
    assert is_path_within_allowed_workspaces("t:/repo/a.db", (None, "t:/repo")) is True  # type: ignore[arg-type] -- ignora entrada não-string

    # Rejeições fail-closed.
    for raw, allow in (
        ("", ("t:/repo",)),
        ("t:/repo/a.db", ()),
        (" t:/repo/a.db", ("t:/repo",)),
        ("t:/repo/a.db ", ("t:/repo",)),
        ("t:/repo2/a.db", ("t:/repo",)),
        ("/repo2/a.db", ("/repo",)),
        ("/Repo/a.db", ("/repo",)),
        ("/repo/a.db", ("/Repo",)),
        ("/etc/passwd", ("/repo",)),
        (r"C:\Windows\win.ini", ("t:/repo",)),
        ("t:/outro/a.db", ("t:/repo",)),
        ("t:/repo/../outro/a.db", ("t:/repo",)),
        ("t:/repo/./a.db", ("t:/repo",)),
        (r"\\evil\share\a.db", ("t:/repo", "//evil/share")),
        ("//evil/share/a.db", ("/repo", "//evil/share")),
        ("t:/repo/a.txt:ads", ("t:/repo",)),
        ("t:/repo/%TEMP%/a.db", ("t:/repo",)),
        ("t:/repo/*.sqlite", ("t:/repo",)),
        ("t:/repo/?.sqlite", ("t:/repo",)),
        ("t:/repo/$HOME/a.db", ("t:/repo",)),
        ("t:/repo/a\x00.db", ("t:/repo",)),
        ("t:/repo/a>out.txt", ("t:/repo",)),
        ("/etc/passwd", ("/",)),
        (r"C:\Windows\win.ini", ("C:\\",)),
    ):
        assert is_path_within_allowed_workspaces(raw, allow) is False, (raw, allow)


def test_smoke_execution_policy_abs_paths_scoped_to_allowed_workspaces() -> None:
    win_ws = ("t:/repo",)
    posix_ws = ("/repo",)
    posix_c_ws = ("/code/repo",)

    allowed_cases = (
        (["dist/app/app.exe", "inspect", "t:/repo/data/map.sqlite"], win_ws),
        (["dist/app/app.exe", "inspect", r"T:\Repo\data\map.sqlite"], win_ws),
        (["dist/app/app.exe", "inspect", "--db=t:/repo/data/map.sqlite"], win_ws),
        (["dist/app/app.exe", "inspect", "--db", "t:/repo/data/map.sqlite"], win_ws),
        (["python", "-m", "exploramapa.cli", "inspect", "t:/repo/data/map.sqlite"], win_ws),
        (["python", "-m", "exploramapa.cli", "inspect", "--db=t:/repo/data/map.sqlite"], win_ws),
        (["python", "-m", "exploramapa.cli", "inspect", "--db", "t:/repo/data/map.sqlite"], win_ws),
        (["python", "app.py", "t:/repo/data/map.sqlite"], win_ws),
        (["python", "app.py", "--db=t:/repo/data/map.sqlite"], win_ws),
        (["dist/app/app", "inspect", "/repo/data/map.sqlite"], posix_ws),
        (["python", "-m", "exploramapa.cli", "inspect", "--db=/repo/data/map.sqlite"], posix_ws),
        (["dist/app/app", "inspect", "/code/repo/data/map.sqlite"], posix_c_ws),
        (["python", "-m", "exploramapa.cli", "inspect", "/code/repo/data/map.sqlite"], posix_c_ws),
    )
    for toks, allow in allowed_cases:
        assert validate_smoke_cmd_tokens(toks, allowed_workspaces=allow) == (True, ""), (toks, allow)
        # Sem allowed_workspaces (padrão ()), todo caminho absoluto continua bloqueado!
        ok_default, reason_default = validate_smoke_cmd_tokens(toks)
        assert ok_default is False and reason_default, (toks, ok_default, reason_default)

    blocked_cases = (
        (["dist/app/app.exe", "inspect", "/etc/passwd"], win_ws),
        (["dist/app/app.exe", "inspect", r"C:\Windows\win.ini"], win_ws),
        (["dist/app/app.exe", "inspect", "t:/outro/a.db"], win_ws),
        (["dist/app/app.exe", "inspect", "t:/repo2/a.db"], win_ws),
        (["dist/app/app.exe", "inspect", "--db=t:/repo2/a.db"], win_ws),
        (["dist/app/app", "inspect", "/repo2/a.db"], posix_ws),
        (["dist/app/app", "inspect", "/Repo/a.db"], posix_ws),
        (["python", "-m", "exploramapa.cli", "inspect", "/Repo/a.db"], posix_ws),
        (["dist/app/app.exe", "inspect", "t:/repo/../outro/a.db"], win_ws),
        (["dist/app/app.exe", "inspect", r"\\evil\share\a.db"], win_ws),
        (["dist/app/app.exe", "inspect", "//evil/share/a.db"], posix_ws),
        (["dist/app/app.exe", "inspect", "t:/repo/a.txt:ads"], win_ws),
        (["dist/app/app.exe", "inspect", "--db=t:/repo/a.txt:ads"], win_ws),
        (["dist/app/app.exe", "inspect", "t:/repo/*.sqlite"], win_ws),
        (["dist/app/app.exe", "inspect", "t:/repo/?.sqlite"], win_ws),
        (["dist/app/app.exe", "inspect", "t:/repo/%TEMP%/a.db"], win_ws),
        (["dist/app/app.exe", "inspect", "t:/repo/$HOME/a.db"], win_ws),
        (["dist/app/app.exe", "--output", "t:/repo/out.txt"], win_ws),
        (["dist/app/app.exe", "--output=t:/repo/out.txt"], win_ws),
        (["dist/app/app.exe", "-o", "t:/repo/out.txt"], win_ws),
        (["dist/app/app.exe", "-w", "t:/repo/out.txt"], win_ws),
        (["python", "-m", "exploramapa.cli", "--output", "t:/repo/out.txt"], win_ws),
        (["python", "-m", "exploramapa.cli", "--output=t:/repo/out.txt"], win_ws),
        (["python", "-m", "exploramapa.cli", "-o", "t:/repo/out.txt"], win_ws),
        (["python", "-m", "exploramapa.cli", "-w", "t:/repo/out.txt"], win_ws),
        (["python", "app.py", "--output", "t:/repo/out.txt"], win_ws),
        (["python", "app.py", "-w", "t:/repo/out.txt"], win_ws),
        (["python", "app.py", "--db=t:/other/a.db"], win_ws),
        (["python", "app.py", "cfg=/etc/passwd"], win_ws),
        (["python", "app.py", "--../bad=1"], win_ws),
        (["python", "t:/repo/app.py", "--help"], win_ws),
        (["python", "-m", "pytest", "/repo/tests/test_a.py"], posix_ws),
        (["dist/app/app.exe", "cfg=/etc/passwd"], win_ws),
        (["dist/app/app.exe", "cfg=../secret"], win_ws),
        (["dist/app/app.exe", "--bad:flag=1"], win_ws),
        (["dist/app/app.exe", "--../flag=1"], win_ws),
        (["dist/app/app.exe", "--db=a:b"], win_ws),
        (["dist/app/app", "/c", "whoami"], posix_ws),
    )
    for toks, allow in blocked_cases:
        ok, reason = validate_smoke_cmd_tokens(toks, allowed_workspaces=allow)
        assert ok is False and reason, (toks, allow, ok, reason)


def test_readonly_policy_and_pre_tool_gate_smoke_probe_abs_scoping(tmp_path: Path) -> None:
    win_allow = ("t:/repo",)
    posix_allow = ("/repo",)
    dual_allow = ("/repo_a", "/repo_b")

    allowed_cmds = (
        ('suite-cli smoke-probe --workspace t:/repo --cmd "dist/app/app.exe inspect t:/repo/data/map.sqlite" --json', win_allow),
        ('suite-cli smoke-probe --workspace t:/repo --cmd "dist/app/app.exe inspect --db=t:/repo/data/map.sqlite" --json', win_allow),
        ('suite-cli smoke-probe --workspace t:/repo --cmd "dist/app/app.exe inspect --db t:/repo/data/map.sqlite" --json', win_allow),
        ('suite-cli smoke-probe --workspace t:/repo --cmd "python -m exploramapa.cli inspect t:/repo/data/map.sqlite" --json', win_allow),
        ('suite-cli smoke-probe --workspace t:/repo --cmd "python -m exploramapa.cli inspect --db=t:/repo/data/map.sqlite" --json', win_allow),
        ('suite-cli smoke-probe --workspace . --cmd "dist/app/app.exe inspect t:/repo/data/map.sqlite" --json', win_allow),
        ('suite-cli smoke-probe --cmd "dist/app/app.exe inspect t:/repo/data/map.sqlite" --json', win_allow),
        ('bin/suite-cli smoke-probe --workspace /repo --cmd "dist/app/app inspect /repo/data/map.sqlite" --json', posix_allow),
        ('bin/suite-cli smoke-probe --workspace /repo --cmd "python -m exploramapa.cli inspect --db /repo/data/map.sqlite" --json', posix_allow),
        ('bin/suite-cli smoke-probe --workspace sub --cmd "dist/app/app inspect /repo/sub/data.sqlite" --json', posix_allow),
        ('bin/suite-cli smoke-probe --cmd "dist/app/app inspect /repo_a/data.sqlite" --workspace /repo_a --json', dual_allow),
    )
    for cmd, allow in allowed_cmds:
        assert is_safe_readonly_command(cmd, allowed_workspaces=allow) is True, (cmd, allow)
        assert is_safe_readonly_command(cmd) is False, cmd

    rejected_cmds = (
        ('suite-cli smoke-probe --workspace t:/repo --cmd "dist/app/app.exe inspect /etc/passwd" --json', win_allow),
        (r'suite-cli smoke-probe --workspace t:/repo --cmd "dist/app/app.exe inspect C:\Windows\win.ini" --json', win_allow),
        ('suite-cli smoke-probe --workspace t:/repo --cmd "dist/app/app.exe inspect t:/outro/a.db" --json', win_allow),
        ('suite-cli smoke-probe --workspace t:/repo --cmd "dist/app/app.exe inspect t:/repo2/a.db" --json', win_allow),
        ('bin/suite-cli smoke-probe --workspace /repo --cmd "dist/app/app inspect /repo2/a.db" --json', posix_allow),
        # Cross-workspace bloqueado em ambas ordens de flags!
        ('bin/suite-cli smoke-probe --workspace /repo_a --cmd "dist/app/app inspect /repo_b/a.db" --json', dual_allow),
        ('bin/suite-cli smoke-probe --cmd "dist/app/app inspect /repo_b/a.db" --workspace /repo_a --json', dual_allow),
        # Sub-workspace relativo não pode ler fora de sub!
        ('bin/suite-cli smoke-probe --workspace sub --cmd "dist/app/app inspect /repo/secret.db" --json', posix_allow),
        # --workspace duplicado rejeitado fail-closed!
        ('bin/suite-cli smoke-probe --workspace /repo_a --workspace /repo_b --cmd "dist/app/app inspect /repo_a/a.db" --json', dual_allow),
        # POSIX case mismatch.
        ('bin/suite-cli smoke-probe --workspace /repo --cmd "dist/app/app inspect /Repo/a.db" --json', posix_allow),
        # Traversal, UNC, ADS, wildcards, env var, flags mutáveis.
        ('suite-cli smoke-probe --workspace t:/repo --cmd "dist/app/app.exe inspect t:/repo/../a.db" --json', win_allow),
        ('suite-cli smoke-probe --workspace t:/repo --cmd "dist/app/app.exe inspect //evil/share/a.db" --json', win_allow),
        (r'suite-cli smoke-probe --workspace t:/repo --cmd "dist/app/app.exe inspect \\evil\share\a.db" --json', win_allow),
        ('suite-cli smoke-probe --workspace t:/repo --cmd "dist/app/app.exe inspect t:/repo/a.txt:ads" --json', win_allow),
        ('suite-cli smoke-probe --workspace t:/repo --cmd "dist/app/app.exe inspect t:/repo/*.sqlite" --json', win_allow),
        ('suite-cli smoke-probe --workspace t:/repo --cmd "dist/app/app.exe inspect t:/repo/?.sqlite" --json', win_allow),
        ('suite-cli smoke-probe --workspace t:/repo --cmd "dist/app/app.exe inspect t:/repo/%TEMP%" --json', win_allow),
        ('suite-cli smoke-probe --workspace t:/repo --cmd "dist/app/app.exe --output t:/repo/out.txt" --json', win_allow),
        ('suite-cli smoke-probe --workspace t:/repo --cmd "dist/app/app.exe --output=t:/repo/out.txt" --json', win_allow),
        ('suite-cli smoke-probe --workspace t:/repo --cmd "python -m exploramapa.cli -o t:/repo/out.txt" --json', win_allow),
        ('suite-cli smoke-probe --workspace t:/repo --cmd "python -m exploramapa.cli -w t:/repo/out.txt" --json', win_allow),
        # Valor ausente ou engolindo flag seguinte (--workspace --json) rejeitado fail-closed.
        ('suite-cli smoke-probe --workspace --json', win_allow),
        ('suite-cli smoke-probe --workspace --cmd "python --version" --json', win_allow),
        ('suite-cli smoke-probe --workspace', win_allow),
    )
    for cmd, allow in rejected_cmds:
        assert is_safe_readonly_command(cmd, allowed_workspaces=allow) is False, (cmd, allow)

    # Fluxo real PreToolUse do spec-reviewer.
    ws_a = tmp_path / "repo_a"
    ws_b = tmp_path / "repo_b"
    ws_a.mkdir()
    ws_b.mkdir()
    ws_a_posix = ws_a.as_posix()
    ws_b_posix = ws_b.as_posix()
    repo_root, ws_canon = resolve_repo_root([str(ws_a)])
    store = PresenceStoreAdapter()
    now = time.time()
    store.upsert_session("root-38", repo_root, ws_canon, "m", "t", "ACTIVE", now, explicit_role="orchestrator")
    PresenceGraphAdapter(store).record_subagent_spawn("root-38", repo_root, now, agent_role="spec-reviewer")
    store.upsert_session("rev-38", repo_root, ws_canon, "m", "audit", "ACTIVE", now, explicit_role="spec-reviewer")

    ok_cmd = f'suite-cli smoke-probe --workspace "{ws_a_posix}" --cmd "dist/app/app.exe inspect {ws_a_posix}/data/map.sqlite" --json'
    cross_cmd = f'suite-cli smoke-probe --workspace "{ws_a_posix}" --cmd "dist/app/app.exe inspect {ws_b_posix}/data/secret.sqlite" --json'
    mut_cmd = f'suite-cli smoke-probe --workspace "{ws_a_posix}" --cmd "dist/app/app.exe --output {ws_a_posix}/out.txt" --json'

    res_ok = process_pre_tool_gate(
        {"conversationId": "rev-38", "workspacePaths": [str(ws_a), str(ws_b)], "toolCall": {"name": "run_command", "args": {"CommandLine": ok_cmd}}},
        store=store,
    )
    assert res_ok.get("decision") != "deny", res_ok

    for denied_cmd in (cross_cmd, mut_cmd):
        res_deny = process_pre_tool_gate(
            {"conversationId": "rev-38", "workspacePaths": [str(ws_a), str(ws_b)], "toolCall": {"name": "run_command", "args": {"CommandLine": denied_cmd}}},
            store=store,
        )
        assert res_deny["decision"] == "deny", (denied_cmd, res_deny)


def test_execute_isolated_smoke_probe_e2e_abs_file_and_symlink_escape_block(tmp_path: Path) -> None:
    ws = tmp_path / "ws_e2e"
    outside = tmp_path / "outside_secret"
    pkg_dir = ws / "src" / "demo_probe"
    data_dir = ws / "data"
    for d in (pkg_dir, data_dir, outside):
        d.mkdir(parents=True)

    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "cli.py").write_text(
        "import os, sqlite3, sys\n"
        "args = sys.argv[1:]\n"
        "db_path = ''\n"
        "for i, a in enumerate(args):\n"
        "    if a.startswith('--db='): db_path = a.split('=', 1)[1]\n"
        "    elif a == '--db' and i + 1 < len(args): db_path = args[i + 1]\n"
        "if not db_path: db_path = args[-1]\n"
        "conn = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True)\n"
        "val = conn.execute('SELECT v FROM kv WHERE k = \"tag\"').fetchone()[0]\n"
        "conn.close()\n"
        "print(f'READ_OK:{val}|CWD:{os.getcwd()}')\n",
        encoding="utf-8",
    )
    (ws / "app.py").write_text(
        "import pathlib, sys\nprint('APP_READ:' + pathlib.Path(sys.argv[-1]).read_text(encoding='utf-8').strip())\n",
        encoding="utf-8",
    )

    db_file = data_dir / "map.sqlite"
    with closing(sqlite3.connect(str(db_file))) as conn:
        conn.execute("CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT)")
        conn.execute("INSERT INTO kv VALUES ('tag', 'exploramapa-real-42')")
        conn.commit()
    txt_file = data_dir / "info.txt"
    txt_file.write_text("payload-inside-ws\n", encoding="utf-8")

    secret_file = outside / "secret.sqlite"
    with closing(sqlite3.connect(str(secret_file))) as conn:
        conn.execute("CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT)")
        conn.execute("INSERT INTO kv VALUES ('tag', 'LEAKED_SECRET')")
        conn.commit()

    db_posix = db_file.resolve().as_posix()
    txt_posix = txt_file.resolve().as_posix()
    secret_posix = secret_file.resolve().as_posix()

    # Execução E2E real (runner=None) em isolated_cwd: posicional, --db=abs, --db abs e python app.py abs.
    for cmd_str in (
        f"python -m demo_probe.cli inspect {db_posix}",
        f"python -m demo_probe.cli inspect --db={db_posix}",
        f"python -m demo_probe.cli inspect --db {db_posix}",
    ):
        res = execute_isolated_smoke_probe(ws, cmd_override=cmd_str, timeout_sec=10.0)
        assert res["ok"] is True and res["executed"] is True and res["exit_code"] == 0, (cmd_str, res)
        assert "READ_OK:exploramapa-real-42" in res["stdout_excerpt"], res
        assert "suite_smoke_probe_" in res["isolated_cwd"]
        assert Path(res["isolated_cwd"]).resolve() != ws.resolve()

    res_script = execute_isolated_smoke_probe(ws, cmd_override=f"python app.py {txt_posix}", timeout_sec=10.0)
    assert res_script["ok"] is True and res_script["executed"] is True
    assert "APP_READ:payload-inside-ws" in res_script["stdout_excerpt"]

    # Negativos: arquivo fora de tmp_path/ws, flag mutável, ADS e traversal.
    for bad_cmd in (
        f"python -m demo_probe.cli inspect {secret_posix}",
        f"python -m demo_probe.cli inspect --db={secret_posix}",
        f"python -m demo_probe.cli --output {db_posix}",
        f"python -m demo_probe.cli --output={db_posix}",
        f"python -m demo_probe.cli inspect {db_posix}:ads",
        f"python -m demo_probe.cli inspect {ws.resolve().as_posix()}/../outside_secret/secret.sqlite",
    ):
        res_bad = execute_isolated_smoke_probe(ws, cmd_override=bad_cmd, timeout_sec=10.0)
        assert res_bad["ok"] is False and res_bad["executed"] is False and res_bad["error"], (bad_cmd, res_bad)

    # Negativo crítico: symlink/junction apontando para fora do workspace DEVE ser bloqueado!
    dir_escape = data_dir / "escape_dir"
    _make_dir_link(dir_escape, outside)
    escaped_via_dir = (dir_escape / "secret.sqlite").as_posix()
    for bad_link_cmd in (
        f"python -m demo_probe.cli inspect {escaped_via_dir}",
        f"python -m demo_probe.cli inspect --db={escaped_via_dir}",
        f"python -m demo_probe.cli inspect --db {escaped_via_dir}",
    ):
        res_esc = execute_isolated_smoke_probe(ws, cmd_override=bad_link_cmd, timeout_sec=10.0)
        assert res_esc["ok"] is False and res_esc["executed"] is False, (bad_link_cmd, res_esc)
        assert "fora do workspace" in res_esc["error"].lower() or "symlink" in res_esc["error"].lower(), res_esc

    file_escape = data_dir / "escape_file.sqlite"
    if _try_make_file_symlink(file_escape, secret_file):
        res_fesc = execute_isolated_smoke_probe(ws, cmd_override=f"python -m demo_probe.cli inspect {file_escape.as_posix()}", timeout_sec=10.0)
        assert res_fesc["ok"] is False and res_fesc["executed"] is False, res_fesc

    # Proteção direta em _resolve_workspace_tokens (mesmo sem passar por validate_smoke_cmd_tokens).
    iso_direct = tmp_path / "iso_direct"
    iso_direct.mkdir()
    (ws / "dist" / "app").mkdir(parents=True)
    demo_dist = ws / "dist" / "app" / "demo.exe"
    demo_dist.write_bytes(b"MZ")
    res_dist_toks = _resolve_workspace_tokens(["dist/app/demo.exe", "inspect", "--sql", db_posix, f"--db={db_posix}"], ws, iso_direct)
    assert Path(res_dist_toks[3]) == db_file.resolve()
    assert res_dist_toks[4] == f"--db={db_file.resolve()}"
    for bad_direct in (
        ["python", "-m", "demo_probe.cli", "--output", str(db_file)],
        ["python", "-m", "demo_probe.cli", f"--output={db_file}"],
        ["python", "-m", "demo_probe.cli", str(secret_file)],
        ["python", "-m", "demo_probe.cli", f"--db={secret_file}"],
        ["python", "-m", "demo_probe.cli", "--sql", str(secret_file)],
        ["python", "-m", "demo_probe.cli", escaped_via_dir],
        ["python", "-m", "demo_probe.cli", f"--db={escaped_via_dir}"],
        ["python", "-m", "demo_probe.cli", f"{db_posix}:ads"],
        ["python", "-m", "demo_probe.cli", "//evil/share/a.db"],
        ["python", "-m", "pytest", db_posix],
        ["python", "-m", "pytest", f"--rootdir={db_posix}"],
        ["python", "-m", "pytest", f"--basetemp={ws.resolve().as_posix()}"],
        ["dist/app/demo.exe", "--output", db_posix],
        ["dist/app/demo.exe", f"--output={db_posix}"],
        ["dist/app/demo.exe", escaped_via_dir],
    ):
        with pytest.raises(ValueError):
            _resolve_workspace_tokens(bad_direct, ws, iso_direct)

    # Ambas as metades de `if not allow_contained_abs or root is None` em _validate_flag_value.
    with pytest.raises(ValueError):
        _validate_flag_value(db_posix, tok_for_err=f"--db={db_posix}", root=ws.resolve(), allow_contained_abs=False)
    with pytest.raises(ValueError):
        _validate_flag_value(db_posix, tok_for_err=f"--db={db_posix}", root=None, allow_contained_abs=True)


_SEG = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789_-", min_size=1, max_size=8)


@settings(max_examples=20, deadline=None, database=None)
@given(sub=_SEG, fname=_SEG, mode=st.sampled_from(["pos", "eq", "sep"]))
def test_property_abs_scope_parity_policy_and_readonly(sub: str, fname: str, mode: str) -> None:
    ws = "/repo_prop"
    inside = f"{ws}/{sub}/{fname}.sqlite"
    outside = f"/repo_prop2/{sub}/{fname}.sqlite"
    if mode == "pos":
        toks_in = ["dist/app/app", "inspect", inside]
        toks_out = ["dist/app/app", "inspect", outside]
    elif mode == "eq":
        toks_in = ["dist/app/app", "inspect", f"--db={inside}"]
        toks_out = ["dist/app/app", "inspect", f"--db={outside}"]
    else:
        toks_in = ["dist/app/app", "inspect", "--db", inside]
        toks_out = ["dist/app/app", "inspect", "--db", outside]

    assert is_path_within_allowed_workspaces(inside, (ws,)) is True
    assert is_path_within_allowed_workspaces(outside, (ws,)) is False
    assert validate_smoke_cmd_tokens(toks_in, allowed_workspaces=(ws,)) == (True, "")
    assert validate_smoke_cmd_tokens(toks_in)[0] is False
    assert validate_smoke_cmd_tokens(toks_out, allowed_workspaces=(ws,))[0] is False
    assert is_safe_readonly_command(f'bin/suite-cli smoke-probe --workspace {ws} --cmd "{" ".join(toks_in)}" --json', allowed_workspaces=(ws,)) is True
    assert is_safe_readonly_command(f'bin/suite-cli smoke-probe --workspace {ws} --cmd "{" ".join(toks_out)}" --json', allowed_workspaces=(ws,)) is False
