# Role: adapter
"""Regressões R12 da Spec 0024: batch single-quote/parênteses, flags go/dotnet/vitest, paridade python/nvgt e snapshot paralelo."""

from __future__ import annotations

from pathlib import Path

from suite.adapters.verification_store_adapter import VerificationStoreAdapter
from suite.policies.agent_gate_policy import is_safe_readonly_command
from suite.policies.smoke_execution_policy import validate_smoke_cmd_tokens
from suite.services.lifecycle_service import dispatch_hook_event
from suite.services.review_certification_service import get_tree_gate_status


def test_r12_blq1_batch_single_quote_dquote_parens_and_controls() -> None:
    # Arrange: parênteses em single-quotes com '"' no batch vs controles legítimos.
    blocked = (
        """npm test 'a " )else(mkdir,pwned_dir " b'""",
        """npx vitest 'a " )else(mkdir,pwned_dir " b'""",
        r""".\bin\suite-cli.cmd status 'a " )else(mkdir,pwned_dir " b'""",
        """npm test 'a " ( " b'""",
        """npm test 'a " ) " b'""",
        """bin/suite-cli status 'a " ok " b'""",
    )
    allowed = (
        """bin/suite-cli review-verdict --workspace . --conv-id c1 --reviewer-role spec-reviewer --verdict APPROVED --evidence-json '{"reachability":["a:1"]}'""",
        'bin/suite-cli review-verdict --workspace . --conv-id c1 --reviewer-role spec-reviewer --verdict APPROVED --summary "ok (check)"',
        "bin/suite-cli status 'ok (check)'",
    )

    # Act / Assert: batch com '"' + parênteses em single-quotes falha fechado e controles passam.
    for cmd in blocked:
        assert is_safe_readonly_command(cmd) is False, cmd
    for cmd in allowed:
        assert is_safe_readonly_command(cmd) is True, cmd


def test_r12_blq2_go_dotnet_vitest_rce_and_output_flags_blocked() -> None:
    # Arrange: flags de RCE e escrita em disco em go test, dotnet test e vitest vs controles read-only.
    blocked = (
        "go test -exec=powershell ./...",
        "go test --exec /bin/sh ./...",
        "go test -toolexec=powershell ./...",
        "go test -toolexec powershell ./...",
        "go test -o pwn.exe ./...",
        "go test -o=pwn.exe ./...",
        "go test -coverprofile=pwn.txt ./...",
        "go test -cpuprofile=p.out ./...",
        "go test -memprofile=m.out ./...",
        "go test -trace=t.out ./...",
        "dotnet test -o pwn_dir",
        "dotnet test -o=pwn_dir",
        "npx vitest --outputFile=pwn.json",
        "npx vitest --outputFile pwn.json",
    )
    allowed = ("rg -o foo src/", "grep -o foo src/", "go test ./...", "dotnet test")

    # Act / Assert: flags destrutivas/RCE bloqueadas sem afetar -o em rg/grep nem execuções limpas.
    for cmd in blocked:
        assert is_safe_readonly_command(cmd) is False, cmd
    for cmd in allowed:
        assert is_safe_readonly_command(cmd) is True, cmd


def test_r12_med1_python_nvgt_posix_abs_and_traversal_parity() -> None:
    # Arrange: caminhos absolutos POSIX/Windows e traversal '..' em python/nvgt vs relativos seguros.
    blocked = (
        ["python", "/tmp/evil.py"],
        ["python", "../outside.py"],
        ["nvgt", "-c", "/tmp/evil.nvgt"],
        ["nvgt", "-c", "../outside.nvgt"],
        ["python", r"\tmp\evil.py"],
        ["nvgt", "-c", r"sub\..\outside.nvgt"],
    )
    allowed = (
        ["python", "app.py"],
        ["nvgt", "-c", "main.nvgt"],
        ["python", "a..b.py"],
        ["nvgt", "-c", "a..b.nvgt"],
    )

    # Act / Assert: paridade cross-layer entre validate_smoke_cmd_tokens e is_safe_readonly_command.
    for toks in blocked:
        ok, reason = validate_smoke_cmd_tokens(toks)
        assert ok is False and len(reason) > 0, toks
        joined = " ".join(toks)
        assert is_safe_readonly_command(f'bin/suite-cli smoke-probe --cmd "{joined}"') is False, joined
    for toks in allowed:
        assert validate_smoke_cmd_tokens(toks) == (True, ""), toks
        joined = " ".join(toks)
        assert is_safe_readonly_command(f'bin/suite-cli smoke-probe --cmd "{joined}"') is True, joined


def test_r12_med2_parallel_reviewers_preserve_pre_cmd_snapshot(tmp_path: Path) -> None:
    # Arrange: workspace isolado e dois revisores paralelos sob o mesmo root_session_id.
    ws = tmp_path / "ws_r12_parallel"
    ws.mkdir()
    app_py, keep_py = ws / "app.py", ws / "keep.py"
    app_py.write_text("# Role: controller\nX = 1\n", encoding="utf-8")
    keep_py.write_text("# Role: value\nKEEP = 1\n", encoding="utf-8")

    root_id, rev1, rev2, ws_paths = "orch-r12-med2", "sub-spec-r12", "sub-sec-r12", [str(ws)]
    dispatch_hook_event("session-start", {"conversationId": root_id, "workspacePaths": ws_paths, "lastUserInput": "review"})
    for role, sub_id in (("spec-reviewer", rev1), ("security-reviewer", rev2)):
        spawn_pl = {"conversationId": root_id, "workspacePaths": ws_paths, "toolCall": {"name": "invoke_subagent", "args": {"TypeName": role}}}
        assert dispatch_hook_event("pre-tool", spawn_pl)["decision"] == "allow"
        dispatch_hook_event("session-start", {"conversationId": sub_id, "workspacePaths": ws_paths, "lastUserInput": ""})

    vstore = VerificationStoreAdapter()
    assert vstore.resolve_tree_identity(rev1) == (root_id, "spec-reviewer")
    assert vstore.resolve_tree_identity(rev2) == (root_id, "security-reviewer")
    smoke_pl = {"conversationId": rev1, "workspacePaths": ws_paths, "toolCall": {"name": "run_command", "args": {"CommandLine": 'bin/suite-cli smoke-probe --workspace . --cmd "python app.py"'}}}
    git_pl = {"conversationId": rev2, "workspacePaths": ws_paths, "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}}}

    # Act: Revisor 1 arma snapshot, Revisor 2 executa git status (pre+post), app.py sofre mutação e Revisor 1 conclui.
    assert get_tree_gate_status(str(ws), conv_id=root_id)["dirty_code"] is False
    assert dispatch_hook_event("pre-tool", smoke_pl)["decision"] == "allow"
    snap_before = vstore.get_tree_state(root_id)["pre_cmd_snapshot"]
    assert any(k == "__armed__" for k, _ in snap_before)

    assert dispatch_hook_event("pre-tool", git_pl)["decision"] == "allow"
    assert vstore.get_tree_state(root_id)["pre_cmd_snapshot"] == snap_before
    dispatch_hook_event("post-tool", git_pl)
    assert vstore.get_tree_state(root_id)["pre_cmd_snapshot"] == snap_before

    app_py.write_text("# Role: controller\nX = 2\n", encoding="utf-8")
    dispatch_hook_event("post-tool", smoke_pl)

    # Assert: mutação detectada com dirty_code=True, snapshot desarmado pós-consumo e irmão intocado.
    assert get_tree_gate_status(str(ws), conv_id=root_id)["dirty_code"] is True
    assert get_tree_gate_status(str(ws), conv_id=rev1)["dirty_code"] is True
    assert vstore.get_tree_state(root_id)["pre_cmd_snapshot"] == []
    assert keep_py.read_text(encoding="utf-8") == "# Role: value\nKEEP = 1\n"
