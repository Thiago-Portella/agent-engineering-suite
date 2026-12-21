# Role: adapter
"""Testes TDD da Spec 0035 (t35-04): readonly_command_policy (rg/Get-Item/pipes RO/git -C) e smoke-probe dist/."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from suite.adapters.presence_graph_adapter import PresenceGraphAdapter
from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.repo_root_adapter import resolve_repo_root
from suite.adapters.silent_subprocess_adapter import resolve_real_python_executable
from suite.adapters.smoke_probe_adapter import _resolve_workspace_tokens, execute_isolated_smoke_probe
from suite.policies.readonly_command_policy import (
    SAFE_PS_PIPE_STAGES,
    SAFE_READONLY_PREFIXES,
    _has_forbidden_unquoted_token,
    _is_safe_ps_pipe_stage,
    _is_safe_smoke_workspace,
    _norm_abs_workspace,
    _split_unquoted_pipe_stages,
    diagnose_readonly_command_block,
    is_safe_readonly_command,
)
from suite.policies.smoke_execution_policy import is_safe_dist_executable_token, validate_smoke_cmd_tokens
from suite.services.verification_service import process_pre_tool_gate


def _make_recorder() -> tuple[list[dict[str, Any]], Any]:
    calls: list[dict[str, Any]] = []

    def _rec(argv: list[str], cwd: Any = None, env: dict[str, str] | None = None, **_kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append({"argv": list(argv), "cwd": Path(cwd), "env": dict(env or {})})
        return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")

    return calls, _rec


def _make_dir_link(link_path: Path, target_dir: Path) -> None:
    try:
        os.symlink(str(target_dir), str(link_path), target_is_directory=True)
    except OSError:
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link_path), str(target_dir)], check=True, capture_output=True)


def test_readonly_quoted_rg_regex_and_mutating_words_vs_adversarial() -> None:
    allowed = (
        'rg -n "foo|bar"',
        'rg -n "foo|bar" src/',
        'rg "foo|bar" src/',
        'rg --regexp="foo|bar"',
        'rg --regexp="a|b" src/',
        'rg --regexp="(foo|bar)" src/',
        'rg --glob="*.py" "foo|bar" src/',
        'rg "rm"',
        'rg "rm" src/',
        'rg "curl" src/',
        'grep "rm" pyproject.toml',
        'Select-String "set-content" src/',
    )
    for cmd in allowed:
        assert is_safe_readonly_command(cmd) is True, cmd

    blocked = (
        'rg "a" ; rm -rf /',
        'rg "a" && rm -rf /',
        'rg "a" || rm -rf /',
        'rg "a" > out.txt',
        'rg "a" < in.txt',
        'rg "$(rm -rf /)"',
        'rg "`touch pwn`"',
        'rg "@(whoami)"',
        "rg rm src/",
        '"rm" -rf /',
        'rg --pre="sh" pattern',
        'rg "--pre" "sh" pattern',
        'rg --regexp="a;rm" src/',
        'rg --regexp="a$(id)" src/',
        'rg --regexp="a&b" src/',
        'rg --regexp="a>b" src/',
        'rg --regexp="a{b}" src/',
        'rg --unknown="a|b" src/',
        'rg "unclosed',
    )
    for cmd in blocked:
        assert is_safe_readonly_command(cmd) is False, cmd

    # Fronteiras diretas de _has_forbidden_unquoted_token (preserva is_quoted vs flags/head).
    assert _has_forbidden_unquoted_token([("rg", False), ("rm", True)], allow_quoted_literals=True) is False
    assert _has_forbidden_unquoted_token([("rg", False), ("rm", True)], allow_quoted_literals=False) is True
    assert _has_forbidden_unquoted_token([("rg", False), ("rm", False)], allow_quoted_literals=True) is True
    assert _has_forbidden_unquoted_token([("rm", True), ("foo", False)], allow_quoted_literals=True) is True
    assert _has_forbidden_unquoted_token([("rg", False), ("--pre", True)], allow_quoted_literals=True) is True
    assert _has_forbidden_unquoted_token([("rg", False), ("-color", False)]) is False
    assert _has_forbidden_unquoted_token([("rg", False), ("-cfoo", False)]) is True
    assert _has_forbidden_unquoted_token(["rg", "rm"]) is True


def test_readonly_git_c_subcommand_flags_and_strict_lowercase_c_block() -> None:
    allowed = (
        'git -C repo log -n 5 --format="%H %s"',
        "git -C repo log -n 5 --format='%H %s'",
        'git -C repo log -n 5 --pretty="%h (%an) %s"',
        "git -C repo show --stat",
        "git -C repo show --stat HEAD",
        "git -C repo diff --stat --color=never",
        'git -C repo log --grep="foo|bar"',
        'git -C repo log -S "rm"',
        r'git -C "C:\my repo" log -n 5 --format="%H %s"',
        'git log -n 5 --format="%H %s"',
    )
    for cmd in allowed:
        assert is_safe_readonly_command(cmd) is True, cmd

    blocked = (
        "git -c core.sshCommand=evil log",
        "git -c core.fsmonitor=calc status",
        "git -C repo status -c core.fsmonitor=calc",
        'git -C repo status "-c" core.fsmonitor=calc',
        "git -C repo diff --output=pwn.txt",
        "git -C repo log --exec=calc",
        'git -C repo log -n 5 --format="a; rm -rf /"',
        'git -C repo log -n 5 --format="a$(whoami)"',
        "git -C repo checkout main",
        "git -C ../escape log -n 5",
    )
    for cmd in blocked:
        assert is_safe_readonly_command(cmd) is False, cmd


def test_readonly_get_item_and_strict_powershell_pipelines() -> None:
    assert "get-item" in SAFE_READONLY_PREFIXES
    assert SAFE_PS_PIPE_STAGES == frozenset({"select-object", "format-table", "measure-object", "sort-object"})

    allowed = (
        "Get-Item pyproject.toml",
        "get-item src/suite",
        "Get-Item pyproject.toml | Select-Object Name, Length",
        "Get-ChildItem src | Select-Object Name, Length",
        "Get-ChildItem src | Select-Object -First 10 -Property Name, Length",
        "Get-ChildItem src | Measure-Object",
        "Get-ChildItem src | Measure-Object -Line -Word -Character",
        "Get-ChildItem src | Format-Table Name, Length -AutoSize",
        "Get-ChildItem src | Sort-Object Length -Descending | Select-Object -First 5",
        'rg -n "foo|bar" src | Measure-Object -Line',
        'git -C repo log -n 5 --format="%H %s" | Select-Object -First 3',
        "Get-ChildItem src|Select-Object Name",
    )
    for cmd in allowed:
        assert is_safe_readonly_command(cmd) is True, cmd

    blocked = (
        "Get-ItemProperty pyproject.toml",
        "git diff | tee out.txt",
        "Get-ChildItem | ForEach-Object { rm $_ }",
        "Get-ChildItem | Where-Object { $_.Length -gt 0 }",
        "Get-ChildItem | Out-File out.txt",
        "Get-ChildItem | Set-Content out.txt",
        "Get-ChildItem | Select-Object @{N='X';E={ rm -rf / }}",
        "Get-ChildItem | Sort-Object { Remove-Item $_ }",
        "Get-ChildItem | Select-Object $(whoami)",
        "Get-ChildItem | Select-Object @(1,2)",
        "Get-ChildItem | Select-Object Name > out.txt",
        "Get-ChildItem | Select-Object Name ; rm -rf /",
        "Get-ChildItem | Select-Object -OutVariable pwn",
        'Get-ChildItem | "Select-Object" Name',
        'Get-ChildItem | Select-Object "-First" 5',
        "Get-ChildItem | Select-Object rm",
        """Get-ChildItem | Select-Object 'a"b'""",
        'Get-ChildItem | Select-Object ""',
        "Get-ChildItem || Select-Object Name",
        "Get-ChildItem |",
        "| Select-Object Name",
        "rm -rf / | Select-Object Name",
        "Get-ChildItem src | Sort-Object Length | tee out.txt",
    )
    for cmd in blocked:
        assert is_safe_readonly_command(cmd) is False, cmd

    assert _split_unquoted_pipe_stages('rg "a|b" | Measure-Object') == ['rg "a|b"', "Measure-Object"]
    assert _split_unquoted_pipe_stages('rg "unclosed') is None
    assert _split_unquoted_pipe_stages("ls || dir") is None
    assert _split_unquoted_pipe_stages("ls |") is None
    assert _is_safe_ps_pipe_stage("") is False
    assert _is_safe_ps_pipe_stage('Select-Object "unclosed') is False


def test_smoke_dist_policy_validation_and_bare_runner_preservation() -> None:
    allowed_cmds = (
        ["dist/ExploraMapa/ExploraMapa.exe", "--help"],
        ["./dist/app/app.exe", "--version"],
        [r"dist\app\demo.exe", "--headless", "--json"],
        [r".\dist\app\demo.exe", "status"],
        ["dist/app/demo", "--help"],
        ["dist/app/tool.bin", "--version"],
        ["dist/app/demo.exe"],
    )
    for tokens in allowed_cmds:
        assert is_safe_dist_executable_token(tokens[0]) is True, tokens
        assert validate_smoke_cmd_tokens(tokens) == (True, ""), tokens
        joined = " ".join(tokens)
        assert is_safe_readonly_command(f'bin/suite-cli smoke-probe --workspace . --cmd "{joined}" --json') is True, joined
        assert is_safe_readonly_command(joined) is False, joined

    bad_dist_exes: tuple[Any, ...] = (
        123,
        "",
        "dist",
        "dist/",
        "dist/../../evil.exe",
        "./dist/../../evil.exe",
        "dist/../dist/app.exe",
        "dist/./app.exe",
        "dist//app.exe",
        "dist/app/demo.exe.",
        "dist/app/.exe",
        "dist/app/cmd.exe",
        "dist/app/powershell.exe",
        "dist/app/evil.bat",
        "dist/app/evil.ps1",
        "dist/app/demo.exe:$DATA",
        "dist/app/demo;rm.exe",
        "C:/dir/go.exe",
        "/tmp/evil/python",
        "../../cargo",
        " dist/app/demo.exe",
    )
    for raw_exe in bad_dist_exes:
        assert is_safe_dist_executable_token(raw_exe) is False, raw_exe

    for bare_violation in (["C:/dir/go.exe", "version"], ["/tmp/evil/python", "app.py"], ["../../cargo", "--help"]):
        ok, reason = validate_smoke_cmd_tokens(bare_violation)
        assert ok is False and "nome nu" in reason, (bare_violation, reason)

    bad_dist_cmds: tuple[list[Any], ...] = (
        ["dist/../../evil.exe", "--help"],
        ["dist/app/demo.exe", 123],
        ["dist/app/demo.exe", ""],
        ["dist/app/demo.exe", " --help "],
        ["dist/app/demo.exe", "--write"],
        ["dist/app/demo.exe", "--output=out.txt"],
        ["dist/app/demo.exe", "-o", "out.txt"],
        ["dist/app/demo.exe", "-c", "evil"],
        ["dist/app/demo.exe", "-e", "1+1"],
        ["dist/app/demo.exe", "rm"],
        ["dist/app/demo.exe", "install"],
        ["dist/app/demo.exe", ";", "rm"],
        ["dist/app/demo.exe", "a^b"],
        ["dist/app/demo.exe", "../secret.txt"],
        ["dist/app/demo.exe", "/etc/passwd"],
        ["dist/app/demo.exe", "%TEMP%"],
        ["dist/app/demo.exe", "$(whoami)"],
        ["dist/app/demo.exe", "a:b"],
    )
    for tokens in bad_dist_cmds:
        ok, reason = validate_smoke_cmd_tokens(tokens)  # type: ignore[arg-type] -- valida rejeição fail-closed de entradas inválidas
        assert ok is False and len(reason) > 0, tokens


def test_smoke_probe_dist_adapter_physical_containment_and_real_execution(tmp_path: Path) -> None:
    ws = tmp_path / "ws_dist"
    iso_direct = tmp_path / "iso_direct"
    outside_dir = tmp_path / "outside_bin"
    for d in (ws / "dist" / "app", ws / "other_inside", iso_direct, outside_dir):
        d.mkdir(parents=True)
    demo_exe = ws / "dist" / "app" / "demo.exe"
    demo_exe.write_bytes(b"MZ")
    py_named_exe = ws / "dist" / "app" / "python.exe"
    py_named_exe.write_bytes(b"MZ")
    outside_exe = outside_dir / "evil.exe"
    outside_exe.write_bytes(b"MZ")
    inside_other_exe = ws / "other_inside" / "local.exe"
    inside_other_exe.write_bytes(b"MZ")

    calls, rec = _make_recorder()
    for cmd_str, exp_arg in (("dist/app/demo.exe --help", "--help"), ("./dist/app/demo.exe --version", "--version")):
        res = execute_isolated_smoke_probe(ws, cmd_override=cmd_str, runner=rec)
        assert res["ok"] is True and res["executed"] is True, res
        assert calls[-1]["argv"] == [str(demo_exe.resolve()), exp_arg]
        assert calls[-1]["cwd"].name.startswith("suite_smoke_probe_")

    # Binário dist chamado python.exe não deve ser reclassificado como interpretador Python do sistema.
    res_py_name = execute_isolated_smoke_probe(ws, cmd_override="dist/app/python.exe --help", runner=rec)
    assert res_py_name["ok"] is True and calls[-1]["argv"] == [str(py_named_exe.resolve()), "--help"]

    # Execução real (runner=None) com executável válido copiado dentro de tmp_path/dist/ (usa base exe fora de stub venv).
    base_py_raw = getattr(sys, "_base_executable", "") or resolve_real_python_executable()
    real_py = Path(base_py_raw) if Path(base_py_raw).is_file() else Path(resolve_real_python_executable())
    real_bin_name = "real_demo.exe" if os.name == "nt" else "real_demo"
    real_bin = ws / "dist" / "app" / real_bin_name
    shutil.copy2(real_py, real_bin)
    if os.name == "nt":
        for dll in real_py.parent.glob("python*.dll"):
            shutil.copy2(dll, real_bin.parent / dll.name)
    real_res = execute_isolated_smoke_probe(ws, cmd_override=f"dist/app/{real_bin_name} --version", timeout_sec=10.0)
    assert real_res["ok"] is True and real_res["executed"] is True and real_res["exit_code"] == 0, real_res
    assert "python" in f"{real_res['stdout_excerpt']} {real_res['stderr_excerpt']}".lower()

    # Rejeições de contenção física: inexistente, diretório, escape fora de ws e escape fora de dist/.
    for bad_cmd in ("dist/app/missing.exe --help", "dist/app --help", "dist/../../evil.exe --help"):
        res_bad = execute_isolated_smoke_probe(ws, cmd_override=bad_cmd, runner=rec)
        assert res_bad["ok"] is False and res_bad["executed"] is False, (bad_cmd, res_bad)

    link_out = ws / "dist" / "escape_out"
    _make_dir_link(link_out, outside_dir)
    res_esc_out = execute_isolated_smoke_probe(ws, cmd_override="dist/escape_out/evil.exe --help", runner=rec)
    assert res_esc_out["ok"] is False and res_esc_out["executed"] is False and "escapa" in res_esc_out["error"]

    link_inside = ws / "dist" / "escape_inside"
    _make_dir_link(link_inside, ws / "other_inside")
    res_esc_in = execute_isolated_smoke_probe(ws, cmd_override="dist/escape_inside/local.exe --help", runner=rec)
    assert res_esc_in["ok"] is False and res_esc_in["executed"] is False and "escapa" in res_esc_in["error"]

    # dist/ ausente, dist como arquivo regular e dist como symlink/junction.
    ws_nodist = tmp_path / "ws_nodist"
    ws_nodist.mkdir()
    assert execute_isolated_smoke_probe(ws_nodist, cmd_override="dist/app/demo.exe --help", runner=rec)["ok"] is False

    ws_filedist = tmp_path / "ws_filedist"
    ws_filedist.mkdir()
    (ws_filedist / "dist").write_text("not a dir", encoding="utf-8")
    assert execute_isolated_smoke_probe(ws_filedist, cmd_override="dist/app/demo.exe --help", runner=rec)["ok"] is False

    ws_linkdist = tmp_path / "ws_linkdist"
    (ws_linkdist / "real_other").mkdir(parents=True)
    (ws_linkdist / "real_other" / "demo.exe").write_bytes(b"MZ")
    _make_dir_link(ws_linkdist / "dist", ws_linkdist / "real_other")
    assert execute_isolated_smoke_probe(ws_linkdist, cmd_override="dist/demo.exe --help", runner=rec)["ok"] is False

    # Contrato R4 preservado: executáveis com caminho fora de dist/ falham com "nome nu".
    for bad_tokens in (["C:/dir/go.exe", "version"], ["/tmp/evil/python", "app.py"], ["../../cargo", "--help"], ["dist/../../evil.exe", "--help"]):
        with pytest.raises(ValueError, match="nome nu"):
            _resolve_workspace_tokens(bad_tokens, ws, iso_direct)


_SAFE_SEG = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789_-", min_size=1, max_size=10)


def test_smoke_probe_absolute_workspace_containment_and_pre_tool_gate(tmp_path: Path) -> None:
    allowed_win = (r"t:\codigos\exploramapa",)
    allowed_posix = ("/tmp/repo",)

    for cmd, ws_allow in (
        (r'suite-cli.cmd smoke-probe --workspace "t:\codigos\exploramapa" --cmd "python -m exploramapa.cli --help" --json', allowed_win),
        (r'bin/suite-cli.cmd smoke-probe --workspace="T:/codigos/ExploraMapa/" --cmd "python -m exploramapa.cli --help" --json', allowed_win),
        (r'suite-cli.cmd smoke-probe --workspace "t:\codigos\exploramapa\sub" --cmd "python -m exploramapa.cli --help" --json', allowed_win),
        ('bin/suite-cli smoke-probe --workspace /tmp/repo --cmd "python -m app.cli --help" --json', allowed_posix),
        ('bin/suite-cli smoke-probe --workspace /tmp/repo/sub --cmd "python -m app.cli --help" --json', allowed_posix),
    ):
        assert is_safe_readonly_command(cmd, allowed_workspaces=ws_allow) is True, cmd
        assert diagnose_readonly_command_block(cmd, allowed_workspaces=ws_allow) == "", cmd
        # Sem allowed_workspaces explícito, caminhos absolutos continuam bloqueados (preserva contrato R3).
        assert is_safe_readonly_command(cmd) is False, cmd

    rejected = (
        r'suite-cli.cmd smoke-probe --workspace "\\evil\share" --cmd "python -m exploramapa.cli --help" --json',
        r'suite-cli.cmd smoke-probe --workspace "//evil/share" --cmd "python -m exploramapa.cli --help" --json',
        r'suite-cli.cmd smoke-probe --workspace "../escape" --cmd "python -m exploramapa.cli --help" --json',
        r'suite-cli.cmd smoke-probe --workspace "t:\repo;rm -rf /" --cmd "python -m exploramapa.cli --help" --json',
        r'suite-cli.cmd smoke-probe --workspace "t:\codigos\exploramapa2" --cmd "python -m exploramapa.cli --help" --json',
        r'suite-cli.cmd smoke-probe --workspace "t:\codigos\exploramapa\..\outro" --cmd "python -m exploramapa.cli --help" --json',
        r'suite-cli.cmd smoke-probe --workspace "t:\codigos\exploramapa\.\sub" --cmd "python -m exploramapa.cli --help" --json',
        r'suite-cli.cmd smoke-probe --workspace "t:\codigos\exploramapa:ads" --cmd "python -m exploramapa.cli --help" --json',
        r'bin/suite-cli smoke-probe --workspace "t:\codigos\exploramapa\%TEMP%" --cmd "python -m exploramapa.cli --help" --json',
        r'bin/suite-cli smoke-probe --workspace "t:\codigos\exploramapa\*" --cmd "python -m exploramapa.cli --help" --json',
        r'bin/suite-cli smoke-probe --workspace "t:\codigos\exploramapa\?" --cmd "python -m exploramapa.cli --help" --json',
        r'bin/suite-cli smoke-probe --workspace "/outro/dir" --cmd "python -m exploramapa.cli --help" --json',
    )
    for cmd in rejected:
        assert is_safe_readonly_command(cmd, allowed_workspaces=allowed_win) is False, cmd

    assert _norm_abs_workspace(r"\\evil\share") == ""
    assert _norm_abs_workspace("/") == ""
    assert _norm_abs_workspace("C:\\") == ""
    assert _norm_abs_workspace("rel/dir") == ""
    assert _norm_abs_workspace(r"T:\Codigos\ExploraMapa/") == "t:/codigos/exploramapa"
    assert _norm_abs_workspace("/tmp/repo/") == "/tmp/repo"
    assert _is_safe_smoke_workspace("C:\\Windows", ("C:\\",)) is False
    assert _is_safe_smoke_workspace("/tmp/repo", ("/",)) is False
    assert _is_safe_smoke_workspace("rel/dir", allowed_win) is True

    # Fluxo real PreToolUse do spec-reviewer com workspacePaths absoluto (aceita próprio workspace, bloqueia externo/vazio).
    ws = tmp_path / "exploramapa"
    outside = tmp_path / "outro_repo"
    ws.mkdir()
    outside.mkdir()
    repo_root, ws_canon = resolve_repo_root([str(ws)])
    store = PresenceStoreAdapter()
    now = time.time()
    store.upsert_session("root-sp", repo_root, ws_canon, "m", "t", "ACTIVE", now, explicit_role="orchestrator")
    PresenceGraphAdapter(store).record_subagent_spawn("root-sp", repo_root, now, agent_role="spec-reviewer")
    store.upsert_session("rev-sp", repo_root, ws_canon, "m", "audit", "ACTIVE", now, explicit_role="spec-reviewer")

    ok_cmd = f'suite-cli.cmd smoke-probe --workspace "{ws}" --cmd "python -m exploramapa.cli --help" --json'
    out_cmd = f'suite-cli.cmd smoke-probe --workspace "{outside}" --cmd "python -m exploramapa.cli --help" --json'
    res_allow = process_pre_tool_gate(
        {"conversationId": "rev-sp", "workspacePaths": [str(ws)], "toolCall": {"name": "run_command", "args": {"CommandLine": ok_cmd}}},
        store=store,
    )
    assert res_allow.get("decision") != "deny", res_allow

    res_deny_out = process_pre_tool_gate(
        {"conversationId": "rev-sp", "workspacePaths": [str(ws)], "toolCall": {"name": "run_command", "args": {"CommandLine": out_cmd}}},
        store=store,
    )
    assert res_deny_out["decision"] == "deny"

    res_deny_empty = process_pre_tool_gate(
        {"conversationId": "rev-sp", "workspacePaths": [], "toolCall": {"name": "run_command", "args": {"CommandLine": ok_cmd}}},
        store=store,
    )
    assert res_deny_empty["decision"] == "deny"


@settings(max_examples=20, deadline=None, database=None)
@given(
    sub=_SAFE_SEG,
    name=_SAFE_SEG.filter(lambda s: s not in {"sh", "bash", "zsh", "fish", "dash", "ksh", "cmd", "powershell", "pwsh", "wscript", "cscript", "true", "false", "echo", "printf"}),
    ext=st.sampled_from(["", ".exe", ".bin"]),
    prefix=st.sampled_from(["dist", "./dist"]),
    arg=st.sampled_from(["--help", "--version", "--json", "status"]),
)
def test_property_dist_smoke_tokens_parity(sub: str, name: str, ext: str, prefix: str, arg: str) -> None:
    exe = f"{prefix}/{sub}/{name}{ext}"
    assert is_safe_dist_executable_token(exe) is True
    assert validate_smoke_cmd_tokens([exe, arg]) == (True, "")
    assert is_safe_readonly_command(f'bin/suite-cli smoke-probe --workspace . --cmd "{exe} {arg}" --json') is True
    assert is_safe_readonly_command(f"{exe} {arg}") is False
