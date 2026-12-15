# Role: adapter
"""Regressões R13 da Spec 0024: controles/whitespace Unicode, allowlists estritas de runners e snapshot paralelo."""

from __future__ import annotations

from pathlib import Path

from suite.adapters.verification_store_adapter import VerificationStoreAdapter
from suite.policies.agent_gate_policy import SAFE_READONLY_PREFIXES, is_safe_readonly_command
from suite.services.lifecycle_service import dispatch_hook_event
from suite.services.review_certification_service import get_tree_gate_status


def test_r13_blq1_controls_and_non_ascii_whitespace_blocked() -> None:
    # Arrange: controles 0x00..0x1f, 0x7f..0x9f, whitespace Unicode não-ASCII e \u201f vs controles positivos.
    unsafe_chars = (
        "\x00", "\x09", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x1f",
        "\x7f", "\x85", "\x9f", "\u1680", "\u2000", "\u2028", "\u2029", "\u202f", "\u205f", "\u3000", "\u201f",
    )
    blocked = [
        f'.\\bin\\suite-cli.cmd project query --workspace . --sql "a{ch}>pwn.txt"' for ch in unsafe_chars
    ] + [
        'npm test "x\x1f)else(mkdir,pwn"',
        'npx vitest "x\x1f)else(mkdir,pwn"',
        '.\\bin\\suite-cli.cmd status "a\x1f)b"',
        "bin/suite-cli status\u2000--json",
    ]
    allowed = (
        "   git   status   ",
        'bin/suite-cli project query --workspace . --sql "SELECT * FROM specs WHERE id > 1"',
        'bin/suite-cli status "ok ~ á"',
    )

    # Act / Assert: rejeição fail-closed de controles/whitespace não-ASCII sem quebrar comandos legítimos.
    for cmd in blocked:
        assert is_safe_readonly_command(cmd) is False, repr(cmd)
    for cmd in allowed:
        assert is_safe_readonly_command(cmd) is True, repr(cmd)


def test_r13_blq2_strict_runner_allowlists_and_prefix_removal() -> None:
    # Arrange: runners de teste fora de SAFE_READONLY_PREFIXES + vetores de escrita/RCE vs controles read-only.
    migrated = ("go test", "cargo check", "cargo test", "dotnet test", "npx vitest", "npm test")
    norm_prefixes = {p.strip().lower() for p in SAFE_READONLY_PREFIXES}
    blocked = (
        "go test -test.cpuprofile=pwn.out ./...",
        "go test -test.memprofile=p.out",
        "go test -test.blockprofile=p.out",
        "go test -test.mutexprofile=p.out",
        "go test -test.coverprofile=p.out",
        "go test -test.trace=t.out",
        "go test -outputdir=pwn_dir ./...",
        "go test -test.outputdir=pwn_dir ./...",
        "go test -mod=vendor ./...",
        "go test -mod ./...",
        "go test -o pwn.exe ./...",
        "go test --o=pwn.exe ./...",
        "go test /abs/pkg",
        "go test ../outside",
        r"go test sub\..\outside",
        "go test -run",
        'go test " ./..."',
        "go test C:evil",
        "go test -run -x",
        "go",
        """cargo check --config 'build.rustc-wrapper="powershell"'""",
        """cargo test --config 'target.x.runner="pwn"'""",
        "cargo check --target-dir=pwn_dir",
        "cargo check -Z unstable-options",
        "cargo test -- --logfile pwn.txt",
        "cargo test foo/bar",
        r"cargo test foo\bar",
        "dotnet test --results-directory=pwn_dir",
        "dotnet test -r pwn_dir",
        'dotnet test --logger "trx;LogFileName=pwn.trx"',
        "dotnet test -l trx",
        "dotnet test -p:OutputPath=pwn",
        "dotnet test /p:OutputPath=pwn",
        "dotnet test @evil.rsp",
        "dotnet test -o pwn",
        "npx vitest --outputFile.json=pwn.json",
        "npx vitest --outputFile.junit=pwn.xml",
        "npx vitest -u",
        "npx vitest --update",
        "npx vitest --config evil.ts",
        "npx vitest --coverage",
        "npx vitest --reporter=./evil.js",
        "npx vitest --reporter=html",
        "npx vitest --reporter=blob",
        "npm test -- --outputFile=pwn.json",
    )
    allowed = (
        "go test ./...",
        "go test -v -race -count=1 -mod=readonly ./pkg/...",
        "cargo check --locked --all-targets",
        "cargo test --locked -q -- --nocapture",
        "cargo test",
        "dotnet test --no-build --nologo --verbosity quiet",
        "npx vitest run --reporter=verbose",
        "npm test -- --run --silent",
        "rg -o foo src/",
        "grep -o foo src/",
    )

    # Act / Assert: nenhum runner em SAFE_READONLY_PREFIXES; allowlist bloqueia escrita/RCE e aceita leitura.
    for prefix in migrated:
        assert prefix not in norm_prefixes, prefix
        assert all(not p.startswith(prefix.split()[0] + " ") for p in norm_prefixes), prefix
    for cmd in blocked:
        assert is_safe_readonly_command(cmd) is False, cmd
    for cmd in allowed:
        assert is_safe_readonly_command(cmd) is True, cmd


def test_r13_med1_parallel_test_runners_preserve_pre_cmd_snapshot(tmp_path: Path) -> None:
    # Arrange: workspace isolado e dois revisores paralelos sob o mesmo root_session_id.
    ws = tmp_path / "ws_r13_parallel"
    ws.mkdir()
    app_py, keep_py = ws / "app.py", ws / "keep.py"
    app_py.write_text("# Role: controller\nX = 1\n", encoding="utf-8")
    keep_py.write_text("# Role: value\nKEEP = 1\n", encoding="utf-8")

    root_id, rev1, rev2, ws_paths = "orch-r13-med1", "sub-spec-r13", "sub-sec-r13", [str(ws)]
    dispatch_hook_event("session-start", {"conversationId": root_id, "workspacePaths": ws_paths, "lastUserInput": "review"})
    for role, sub_id in (("spec-reviewer", rev1), ("security-reviewer", rev2)):
        spawn_pl = {"conversationId": root_id, "workspacePaths": ws_paths, "toolCall": {"name": "invoke_subagent", "args": {"TypeName": role}}}
        assert dispatch_hook_event("pre-tool", spawn_pl)["decision"] == "allow"
        dispatch_hook_event("session-start", {"conversationId": sub_id, "workspacePaths": ws_paths, "lastUserInput": ""})

    vstore = VerificationStoreAdapter()
    assert vstore.resolve_tree_identity(rev1) == (root_id, "spec-reviewer")
    assert vstore.resolve_tree_identity(rev2) == (root_id, "security-reviewer")
    smoke_pl = {"conversationId": rev1, "workspacePaths": ws_paths, "toolCall": {"name": "run_command", "args": {"CommandLine": 'bin/suite-cli smoke-probe --workspace . --cmd "python app.py"'}}}
    parallel_cmds = ("pytest -q", "python tools/dev.py check", "go test ./...", "cargo test")

    # Act: Revisor 1 arma snapshot, Revisor 2 executa runners (pre+post), app.py muta e Revisor 1 conclui smoke-probe.
    assert get_tree_gate_status(str(ws), conv_id=root_id)["dirty_code"] is False
    assert dispatch_hook_event("pre-tool", smoke_pl)["decision"] == "allow"
    snap_before = vstore.get_tree_state(root_id)["pre_cmd_snapshot"]
    assert any(k == "__armed__" for k, _ in snap_before)

    for cmd in parallel_cmds:
        runner_pl = {"conversationId": rev2, "workspacePaths": ws_paths, "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}}
        assert dispatch_hook_event("pre-tool", runner_pl)["decision"] == "allow", cmd
        assert vstore.get_tree_state(root_id)["pre_cmd_snapshot"] == snap_before, cmd
        assert dispatch_hook_event("post-tool", runner_pl) == {}, cmd
        assert vstore.get_tree_state(root_id)["pre_cmd_snapshot"] == snap_before, cmd

    app_py.write_text("# Role: controller\nX = 2\n", encoding="utf-8")
    dispatch_hook_event("post-tool", smoke_pl)

    # Assert: mutação detectada (dirty_code=True), snapshot limpo após consumo e arquivo irmão intacto.
    assert get_tree_gate_status(str(ws), conv_id=root_id)["dirty_code"] is True
    assert get_tree_gate_status(str(ws), conv_id=rev1)["dirty_code"] is True
    assert vstore.get_tree_state(root_id)["pre_cmd_snapshot"] == []
    assert keep_py.read_text(encoding="utf-8") == "# Role: value\nKEEP = 1\n"
