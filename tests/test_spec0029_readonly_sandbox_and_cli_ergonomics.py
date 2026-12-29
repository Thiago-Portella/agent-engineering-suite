# Role: adapter
"""Testes TDD da Spec 0029: sandbox readonly (git -C/batch), CLI b64:, gate-status auto e patch parcial."""

from __future__ import annotations

import base64
import json
import sqlite3
import time
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from suite.adapters.presence_graph_adapter import PresenceGraphAdapter
from suite.adapters.presence_store_adapter import ACTIVE_HEARTBEAT_TTL_SECONDS, PresenceStoreAdapter
from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter, _build_schema_hint
from suite.adapters.project_db_write_adapter import ProjectDbWriteAdapter
from suite.adapters.repo_root_adapter import resolve_repo_root
from suite.adapters.review_verification_adapter import upsert_criterion_atomic
from suite.adapters.verification_store_adapter import VerificationStoreAdapter
from suite.controllers import suite_cli
from suite.controllers.project_cli_controller import decode_cli_text_arg, dispatch_project_cli
from suite.policies import agent_gate_policy as agp
from suite.policies.markdown_link_policy import audit_prompt_budget
from suite.policies.project_mcp_tools_catalog import PROJECT_TOOLS_CATALOG
from suite.policies.readonly_command_policy import (
    SAFE_GIT_READONLY_SUBCOMMANDS,
    SAFE_SUITE_CLI_SUBCOMMANDS,
    _parse_suite_or_python_head,
    diagnose_readonly_command_block,
    is_safe_readonly_command,
    is_smoke_probe_command,
)
from suite.services.project_db_service import (
    project_init,
    project_query,
    project_upsert_criterion,
    project_upsert_spec,
    project_upsert_vision,
)
from suite.services.review_certification_service import get_tree_gate_status
from suite.services.verification_service import process_pre_tool_gate

ROOT = Path(__file__).resolve().parent.parent

_SEG = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789._", min_size=1, max_size=8).filter(
    lambda s: s not in {".", ".."} and not s.startswith("-")
)
_REL_DIR = st.lists(_SEG, min_size=1, max_size=3).map("/".join)
_WIN_DIR = st.builds(lambda d, parts: f"{d}:\\" + "\\".join(parts), st.sampled_from(["C", "T", "D"]), st.lists(_SEG, min_size=1, max_size=3))
_POSIX_DIR = st.lists(_SEG, min_size=1, max_size=3).map(lambda p: "/" + "/".join(p))
_SAFE_DIR = st.one_of(_REL_DIR, _WIN_DIR, _POSIX_DIR)
_SAFE_GIT_SUB = st.sampled_from(sorted(SAFE_GIT_READONLY_SUBCOMMANDS))


def _b64(text: str, *, urlsafe: bool = False, strip_pad: bool = False) -> str:
    raw = text.encode("utf-8")
    enc = (base64.urlsafe_b64encode(raw) if urlsafe else base64.b64encode(raw)).decode("ascii")
    return "b64:" + (enc.rstrip("=") if strip_pad else enc)


@settings(max_examples=20, deadline=None, database=None)
@given(safe_dir=_SAFE_DIR, sub=_SAFE_GIT_SUB)
def test_property_git_c_safe_dirs_allowed_and_lowercase_c_blocked(safe_dir: str, sub: str) -> None:
    assert is_safe_readonly_command(f"git -C {safe_dir} {sub}") is True
    assert is_safe_readonly_command(f'git -C "{safe_dir}" {sub}') is True
    assert is_safe_readonly_command(f"git.exe -C {safe_dir} {sub}") is True
    assert is_safe_readonly_command(f"git -c {safe_dir}=1 {sub}") is False


@settings(max_examples=20, deadline=None, database=None)
@given(cfg=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789._=/", min_size=1, max_size=16))
def test_property_git_c_attacks_and_batch_diagnostics_invariants(cfg: str) -> None:
    assert is_safe_readonly_command(f"git -c {cfg} status") is False
    for blocked in (
        "git -C ../escape status",
        "git -C //unc/share status",
        "git -C -flag status",
        "git -C repo checkout",
        'git "-C" repo status',
        "git -C repo status -c core.fsmonitor=calc",
        "git -C repo diff; whoami",
        'git -C "C:\\repo:ads" status',
        'git -C "foo:bar" status',
        'git -C "" status',
    ):
        assert is_safe_readonly_command(blocked) is False
        assert diagnose_readonly_command_block(blocked) == ""


def test_readonly_policy_reexports_doctor_batch_hint_and_runners() -> None:
    assert agp.is_safe_readonly_command is is_safe_readonly_command
    assert agp.is_smoke_probe_command is is_smoke_probe_command
    assert agp.diagnose_readonly_command_block is diagnose_readonly_command_block
    assert agp.SAFE_SUITE_CLI_SUBCOMMANDS is SAFE_SUITE_CLI_SUBCOMMANDS
    assert agp.SAFE_GIT_READONLY_SUBCOMMANDS is SAFE_GIT_READONLY_SUBCOMMANDS
    assert "doctor" in SAFE_SUITE_CLI_SUBCOMMANDS
    assert is_safe_readonly_command("suite-cli doctor") is True
    assert is_safe_readonly_command("bin/suite-cli.cmd doctor") is True

    sql_arg = "SELECT id FROM knowledge_notes WHERE body LIKE '%x%' AND status != 'resolved'"
    py_cmd = f'python -m suite.controllers.suite_cli project query --workspace . --sql "{sql_arg}"'
    cmd_bat = f'bin/suite-cli.cmd project query --workspace . --sql "{sql_arg}"'
    assert is_safe_readonly_command(py_cmd) is True
    assert is_safe_readonly_command(cmd_bat) is False
    assert is_safe_readonly_command('python -m suite.controllers.suite_cli project query --sql "SELECT 1 --output"') is True
    assert is_safe_readonly_command('python -m suite.controllers.suite_cli project query --output evil.txt --sql "SELECT 1"') is False

    for meta in ("%", "!", "^", "&", "|", "<", ">"):
        blocked_cmd = f'bin/suite-cli.cmd project query --sql "a{meta}b"'
        hint = diagnose_readonly_command_block(blocked_cmd)
        assert "b64:" in hint and "python -m suite.controllers.suite_cli" in hint
    quoted_bat = '"C:\\tools\\suite-cli.bat" review-verdict --summary "a!b"'
    assert "b64:" in diagnose_readonly_command_block(quoted_bat)
    assert "b64:" in diagnose_readonly_command_block('PYTHONPATH=src suite-cli.cmd project query --sql "a%b"')
    assert diagnose_readonly_command_block("") == ""
    assert diagnose_readonly_command_block("bin/suite-cli.cmd doctor") == ""
    assert diagnose_readonly_command_block("bin/suite-cli.cmd verify --workspace .") == ""
    assert diagnose_readonly_command_block("python -m suite.controllers.suite_cli verify --workspace .") == ""
    assert diagnose_readonly_command_block("git checkout main") == ""

    # Exercita parsers/runners/smoke-probe em readonly_command_policy.py (cobertura AST + mutação)
    assert _parse_suite_or_python_head(["PYTHONPATH=src", "python", "-E", "-m", "suite.controllers.suite_cli", "status"])[0] == "suite-cli"
    assert _parse_suite_or_python_head(["python", "src/suite/controllers/suite_cli.py", "doctor"])[0] == "suite-cli"
    assert _parse_suite_or_python_head(["python", "tools/dev.py", "check"])[0] == "dev-py"
    assert _parse_suite_or_python_head(["python", "-m", "pytest", "-q"])[0] == "pytest"
    assert _parse_suite_or_python_head(["../suite-cli", "status"]) == ("", [], 0)
    assert is_smoke_probe_command("bin/suite-cli.cmd smoke-probe --json") is True
    assert is_smoke_probe_command('python -W ignore -m suite.controllers.suite_cli smoke"-"probe') is True
    assert is_smoke_probe_command("python src/suite/controllers/suite_cli.py smoke-probe") is True
    assert is_smoke_probe_command("git status") is False
    for ok_cmd in (
        "",
        "git status --color=never",
        "python -E tools/dev.py check",
        "pytest -q tests/test_ok.py",
        'bin/suite-cli smoke-probe --workspace . --timeout 5 --json --cmd "pytest -q"',
        'bin/suite-cli.cmd project query --sql "SELECT 1 < 2"',
        "bin/suite-cli review-verdict --evidence-json '{\"ok\":true}' --summary 'ok'",
        "go test -v -mod=readonly ./pkg",
        "cargo test --lib --locked",
        "dotnet test --no-build --filter Foo",
        "npx vitest run --reporter=dot",
        "rg foo src",
    ):
        assert is_safe_readonly_command(ok_cmd) is True, ok_cmd
    for bad_cmd in (
        'bin/suite-cli smoke-probe --json=1',
        'bin/suite-cli smoke-probe --workspace ../x',
        'bin/suite-cli smoke-probe --timeout 0',
        'bin/suite-cli smoke-probe --cmd "rm -rf /"',
        'bin/suite-cli.cmd project query --sql ""',
        "bin/suite-cli.cmd project query --sql '(a)'",
        "bin/suite-cli.cmd project query --sql 'a<b'",
        "npx vitest --reporter=dot",
        "go test -mod=vendor ./pkg",
        "npm test init",
        'git status "unclosed',
        'git --flag="a;b" status',
        "git status\nwhoami",
        "git status \u201cquote\u201d",
    ):
        assert is_safe_readonly_command(bad_cmd) is False, bad_cmd


def test_pre_tool_gate_batch_hint_git_c_and_external_mcp(tmp_path: Path) -> None:
    ws = tmp_path / "ws_gate"
    ws.mkdir()
    repo_root, ws_canon = resolve_repo_root([str(ws)])
    store = PresenceStoreAdapter()
    now = time.time()
    store.upsert_session("root-gate", repo_root, ws_canon, "m", "t", "ACTIVE", now, explicit_role="orchestrator")
    PresenceGraphAdapter(store).record_subagent_spawn("root-gate", repo_root, now, agent_role="spec-reviewer")
    store.upsert_session("rev-gate", repo_root, ws_canon, "m", "audit", "ACTIVE", now, explicit_role="spec-reviewer")

    def _pre(name: str, args: dict[str, object]) -> dict[str, object]:
        return process_pre_tool_gate({"conversationId": "rev-gate", "workspacePaths": [str(ws)], "toolCall": {"name": name, "args": args}}, store=store)

    res_batch = _pre("run_command", {"CommandLine": 'bin/suite-cli.cmd project query --sql "SELECT * FROM specs WHERE id LIKE \'%0029%\'"'})
    assert res_batch["decision"] == "deny"
    assert "b64:" in str(res_batch["reason"])
    assert "python -m suite.controllers.suite_cli" in str(res_batch["reason"])

    res_ok = _pre("run_command", {"command": "git -C repo status"})
    assert res_ok.get("decision") != "deny"

    res_git_c = _pre("run_command", {"command": "git -c core.fsmonitor=calc status"})
    assert res_git_c["decision"] == "deny"
    assert "b64:" not in str(res_git_c["reason"])

    res_mcp_deny = _pre("call_mcp_tool", {"ServerName": "sound-intelligence", "ToolName": "get_search_history", "Arguments": {}})
    assert res_mcp_deny["decision"] == "deny"
    assert "externa ou mutável" in str(res_mcp_deny["reason"])
    assert "get_search_history" in str(res_mcp_deny["reason"])

    res_mcp_ok = _pre("call_mcp_tool", {"ServerName": "agent-engineering-suite", "ToolName": "project_query", "Arguments": {}})
    assert res_mcp_ok.get("decision") != "deny"


def test_decode_cli_text_arg_plain_b64_urlsafe_and_fail_closed() -> None:
    assert decode_cli_text_arg("SELECT 1", "--sql") == "SELECT 1"
    sql_special = "SELECT id FROM acceptance_criteria WHERE given_when_then LIKE '%combate%' AND status != 'resolved'"
    summary_special = "!arg0.atkenv && !alvo; ok — ação 🚀"
    assert decode_cli_text_arg(_b64(sql_special, urlsafe=False, strip_pad=False), "--sql") == sql_special
    assert decode_cli_text_arg(_b64(sql_special, urlsafe=True, strip_pad=True), "--sql") == sql_special
    assert decode_cli_text_arg(_b64(summary_special, urlsafe=True, strip_pad=True), "--summary") == summary_special
    # Força caracteres '-' e '_' de URL-safe Base64 sem padding (0xfb -> + -> -, 0xff -> / -> _)
    url_payload = "??>" + "a"
    raw_urlsafe = "b64:" + base64.urlsafe_b64encode(url_payload.encode("utf-8")).decode("ascii").rstrip("=")
    assert decode_cli_text_arg(raw_urlsafe, "--summary") == url_payload

    for bad in ("b64:", "b64:   ", "b64:!!!invalido!!!", "b64:" + base64.b64encode(b"\xff\xfe").decode("ascii")):
        with pytest.raises(ValueError, match="--sql"):
            decode_cli_text_arg(bad, "--sql")


def test_cli_b64_query_review_verdict_and_check_gates_workspace(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ws = tmp_path / "ws_cli"
    (ws / "src").mkdir(parents=True)
    ok_file = ws / "src" / "ok.py"
    ok_file.write_text("# Role: policy\n\"\"\"Ok.\"\"\"\n\ndef f(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
    outside = tmp_path / "outside.py"
    outside.write_text("# Role: policy\n\"\"\"Fora.\"\"\"\n\ndef g(x: int) -> int:\n    return x\n", encoding="utf-8")

    project_init(str(ws), name="cli-demo", stack="python")
    project_upsert_spec(str(ws), spec_id="0029-cli", title="CLI", milestone="m1", domain_scope="cli")
    project_upsert_criterion(
        str(ws), criterion_id="c-comb", spec_id="0029-cli", given_when_then="Given combate When roda Then passa", status="pending"
    )
    sql = "SELECT id, status FROM acceptance_criteria WHERE given_when_then LIKE '%combate%' AND status != 'resolved'"
    rc_q = suite_cli.main(["project", "query", "--workspace", str(ws), "--sql", _b64(sql, urlsafe=True, strip_pad=True)])
    out_q = json.loads(capsys.readouterr().out)
    assert rc_q == 0 and out_q["ok"] is True
    assert out_q["rows"] == [{"id": "c-comb", "status": "pending"}]

    # Exercita dispatch_project_cli diretamente para AST coverage
    ns_q = suite_cli._build_parser().parse_args(["project", "query", "--workspace", str(ws), "--sql", _b64(sql)])
    assert dispatch_project_cli(ns_q)["row_count"] == 1

    repo_root, ws_canon = resolve_repo_root([str(ws)])
    store = PresenceStoreAdapter()
    now = time.time()
    store.upsert_session("root-cli", repo_root, ws_canon, "m", "t", "ACTIVE", now, explicit_role="orchestrator")
    PresenceGraphAdapter(store).record_subagent_spawn("root-cli", repo_root, now, agent_role="security-reviewer")
    store.upsert_session("rev-sec-cli", repo_root, ws_canon, "m", "sec", "ACTIVE", now, explicit_role="security-reviewer")

    summary_txt = "!arg0.atkenv && !alvo; ok"
    rc_rv = suite_cli.main(
        [
            "review-verdict", "--workspace", str(ws), "--conv-id", "rev-sec-cli",
            "--reviewer-role", "security-reviewer", "--verdict", "APPROVED",
            "--summary", _b64(summary_txt, urlsafe=True, strip_pad=True),
        ]
    )
    out_rv = json.loads(capsys.readouterr().out)
    assert rc_rv == 0 and out_rv["ok"] is True
    assert VerificationStoreAdapter(store).get_tree_state("root-cli")["verdicts"]["security-reviewer"]["summary"] == summary_txt

    rc_rv_bad = suite_cli.main(
        [
            "review-verdict", "--workspace", str(ws), "--conv-id", "rev-sec-cli",
            "--reviewer-role", "security-reviewer", "--verdict", "APPROVED", "--summary", "b64:@@@",
        ]
    )
    out_rv_bad = json.loads(capsys.readouterr().out)
    assert rc_rv_bad == 1 and out_rv_bad["ok"] is False and "--summary" in out_rv_bad["error"]

    # check-gates --workspace: relativo válido, anti-traversal, sem --workspace e caminho absoluto
    rc_cg_ok = suite_cli.main(["check-gates", "--workspace", str(ws), "--file-path", "src/ok.py"])
    assert rc_cg_ok == 0 and json.loads(capsys.readouterr().out)["ok"] is True

    rc_cg_trav = suite_cli.main(["check-gates", "--workspace", str(ws), "--file-path", "../outside.py"])
    out_trav = json.loads(capsys.readouterr().out)
    assert rc_cg_trav == 1 and out_trav["ok"] is False and "fora do workspace" in out_trav["error"]

    rc_cg_legacy = suite_cli.main(["check-gates", "--file-path", str(ok_file)])
    assert rc_cg_legacy == 0 and json.loads(capsys.readouterr().out)["ok"] is True

    rc_cg_abs_out = suite_cli.main(["check-gates", "--workspace", str(ws), "--file-path", str(outside)])
    out_abs_out = json.loads(capsys.readouterr().out)
    assert rc_cg_abs_out == 1 and out_abs_out["ok"] is False and "fora do workspace" in out_abs_out["error"]

    rc_cg_abs_in = suite_cli.main(["check-gates", "--workspace", str(ws), "--file-path", str(ok_file)])
    out_abs_in = json.loads(capsys.readouterr().out)
    assert rc_cg_abs_in == 0 and out_abs_in["ok"] is True and out_abs_in["file_path"] == "src/ok.py"


def test_gate_status_auto_resolution_and_store_boundaries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGY_CONVERSATION_ID", raising=False)
    monkeypatch.delenv("AGY_SESSION_ID", raising=False)

    ws1, ws2 = tmp_path / "repo_one", tmp_path / "repo_two"
    (ws1 / "src").mkdir(parents=True)
    (ws2 / "src").mkdir(parents=True)
    f1 = ws1 / "src" / "a.py"
    f1.write_text("# Role: policy\nx = 1\n", encoding="utf-8")
    f2 = ws2 / "src" / "b.py"
    f2.write_text("# Role: policy\ny = 2\n", encoding="utf-8")

    store = PresenceStoreAdapter()
    vstore = VerificationStoreAdapter(store)
    assert vstore.resolve_workspace_root_session("") == ("", "default_fallback")
    assert vstore.resolve_workspace_root_session("   ") == ("", "default_fallback")

    # 1. default_fallback
    st_fb = get_tree_gate_status(str(ws1), conv_id="default")
    assert st_fb["root_session_id"] == "default" and st_fb["resolved_from"] == "default_fallback"
    assert "conv_id_warning" in st_fb and "--conv-id" in st_fb["conv_id_warning"]

    # 2. explicit
    st_exp = get_tree_gate_status(str(ws1), conv_id="sess-explicit")
    assert st_exp["root_session_id"] == "sess-explicit" and st_exp["resolved_from"] == "explicit"
    assert "conv_id_warning" not in st_exp

    # 3. env (AGY_CONVERSATION_ID, AGY_SESSION_ID e ignore de "default")
    monkeypatch.setenv("AGY_CONVERSATION_ID", "sess-env-1")
    st_env1 = get_tree_gate_status(str(ws1), conv_id="")
    assert st_env1["root_session_id"] == "sess-env-1" and st_env1["resolved_from"] == "env"
    assert "conv_id_warning" not in st_env1
    monkeypatch.delenv("AGY_CONVERSATION_ID")
    monkeypatch.setenv("AGY_SESSION_ID", "sess-env-2")
    st_env2 = get_tree_gate_status(str(ws1), conv_id="default")
    assert st_env2["root_session_id"] == "sess-env-2" and st_env2["resolved_from"] == "env"
    monkeypatch.setenv("AGY_SESSION_ID", "default")
    assert get_tree_gate_status(str(ws1), conv_id="default")["resolved_from"] == "default_fallback"
    monkeypatch.delenv("AGY_SESSION_ID")

    # 4. workspace_active_session + fronteira TTL + recibo fresco
    repo1, canon1 = resolve_repo_root([str(ws1)])
    now = time.time()
    store.upsert_session("root-a", repo1, canon1, "m", "task-a", "ACTIVE", now, explicit_role="orchestrator")
    vstore.mark_tree_dirty("root-a", str(f1), is_new_file=False, repo_root=repo1)
    _, dig1 = vstore.compute_candidate_entries_and_digest([str(f1)], workspace=str(ws1))
    vstore.mark_tree_verified("root-a", "pytest -q", dig1, mutants_survived=0, static_passed=True, smoke_passed=True)

    st_act = get_tree_gate_status(str(ws1), conv_id="default")
    assert st_act["root_session_id"] == "root-a" and st_act["resolved_from"] == "workspace_active_session"
    assert st_act["verify_receipt"]["valid"] is True and "conv_id_warning" not in st_act
    assert vstore.resolve_workspace_root_session(repo1, now_ts=now + ACTIVE_HEARTBEAT_TTL_SECONDS) == ("root-a", "workspace_active_session")
    assert vstore.resolve_workspace_root_session(repo1, now_ts=now + ACTIVE_HEARTBEAT_TTL_SECONDS + 1.0) == ("root-a", "workspace_single_tree")

    # 5. ambiguous_active_sessions (2 sessões ativas concorrentes)
    store.upsert_session("root-b", repo1, canon1, "m", "task-b", "ACTIVE", now, explicit_role="orchestrator")
    st_amb = get_tree_gate_status(str(ws1), conv_id="default")
    assert st_amb["root_session_id"] == "default" and st_amb["resolved_from"] == "ambiguous_active_sessions"
    assert "conv_id_warning" in st_amb

    # 6. workspace_single_tree vs 2 árvores sem sessão ativa
    repo2, _ = resolve_repo_root([str(ws2)])
    vstore.mark_tree_dirty("tree-1", str(f2), is_new_file=False, repo_root=repo2)
    st_t1 = get_tree_gate_status(str(ws2), conv_id="")
    assert st_t1["root_session_id"] == "tree-1" and st_t1["resolved_from"] == "workspace_single_tree"
    assert "conv_id_warning" not in st_t1

    vstore.mark_tree_dirty("tree-2", str(f2), is_new_file=False, repo_root=repo2)
    st_t2 = get_tree_gate_status(str(ws2), conv_id="default")
    assert st_t2["root_session_id"] == "default" and st_t2["resolved_from"] == "ambiguous_active_sessions"
    assert "conv_id_warning" in st_t2


def test_upsert_criterion_partial_patch_non_clobber_and_catalog(tmp_path: Path) -> None:
    tool_spec = next(t for t in PROJECT_TOOLS_CATALOG if t["name"] == "project_upsert_criterion")
    req = tool_spec["inputSchema"]["required"]
    assert "given_when_then" not in req and set(req) == {"id", "spec_id"}
    assert "opcional" in tool_spec["inputSchema"]["properties"]["given_when_then"]["description"].lower()

    ws = tmp_path / "ws_crit"
    ws.mkdir()
    project_init(str(ws), name="crit-demo", stack="python")
    project_upsert_vision(str(ws), item_id="v-1", milestone="m1", domain="cli", title="Ergonomia")
    project_upsert_vision(str(ws), item_id="v-2", milestone="m1", domain="cli", title="Ergonomia 2")
    project_upsert_spec(str(ws), spec_id="0029-c", title="Crit", milestone="m1", domain_scope="cli", vision_item_ids=["v-1", "v-2"])

    writer = ProjectDbWriteAdapter(ProjectDbCoreAdapter())
    for cid, fn in (
        ("c-svc", lambda **kw: project_upsert_criterion(str(ws), **kw)),
        ("c-atom", lambda **kw: upsert_criterion_atomic(str(ws), **kw)),
        ("c-adp", lambda **kw: writer.upsert_criterion(str(ws), **kw)),
    ):
        with pytest.raises(ValueError, match="given_when_then"):
            fn(criterion_id=f"{cid}-new", spec_id="0029-c")
        with pytest.raises(ValueError, match="string"):
            fn(criterion_id=f"{cid}-bad", spec_id="0029-c", given_when_then=123)  # type: ignore[arg-type] -- valida rejeição fail-closed de não-string

        fn(criterion_id=cid, spec_id="0029-c", given_when_then="Given A When B Then C", status="pending", entry_point="src/ep.py", vision_item_id="v-1")
        with pytest.raises(ValueError, match="e2e_evidence"):
            fn(criterion_id=cid, spec_id="0029-c", status="verified_e2e")

        fn(criterion_id=cid, spec_id="0029-c", status="verified_e2e", e2e_evidence="pytest tests/ok.py")
        row1 = project_query(str(ws), sql="SELECT given_when_then, status, entry_point, e2e_evidence, vision_item_id FROM acceptance_criteria WHERE id = ?", params=[cid])["rows"][0]
        assert row1 == {
            "given_when_then": "Given A When B Then C",
            "status": "verified_e2e",
            "entry_point": "src/ep.py",
            "e2e_evidence": "pytest tests/ok.py",
            "vision_item_id": "v-1",
        }

        # 2º update com status="verified_e2e" e e2e_evidence="" preserva e2e_evidence existente
        fn(criterion_id=cid, spec_id="0029-c", status="verified_e2e", e2e_evidence="")
        row2 = project_query(str(ws), sql="SELECT e2e_evidence, given_when_then FROM acceptance_criteria WHERE id = ?", params=[cid])["rows"][0]
        assert row2 == {"e2e_evidence": "pytest tests/ok.py", "given_when_then": "Given A When B Then C"}

        # 3º update voltando para pending com e2e_evidence="" não reutiliza evidência anterior
        fn(criterion_id=cid, spec_id="0029-c", status="pending", e2e_evidence="")
        row3 = project_query(str(ws), sql="SELECT status, e2e_evidence, entry_point, vision_item_id FROM acceptance_criteria WHERE id = ?", params=[cid])["rows"][0]
        assert row3 == {"status": "pending", "e2e_evidence": "", "entry_point": "src/ep.py", "vision_item_id": "v-1"}

        # Sobrescrita explícita de given_when_then, entry_point, e2e_evidence e vision_item_id funciona sem regressão
        fn(criterion_id=cid, spec_id="0029-c", given_when_then="Given X When Y Then Z", status="verified_e2e", entry_point="src/new.py", e2e_evidence="pytest new.py", vision_item_id="v-2")
        row4 = project_query(str(ws), sql="SELECT given_when_then, entry_point, e2e_evidence, vision_item_id FROM acceptance_criteria WHERE id = ?", params=[cid])["rows"][0]
        assert row4 == {"given_when_then": "Given X When Y Then Z", "entry_point": "src/new.py", "e2e_evidence": "pytest new.py", "vision_item_id": "v-2"}


def test_project_query_schema_hints_and_edge_cases(tmp_path: Path) -> None:
    ws = tmp_path / "ws_sql"
    ws.mkdir()
    project_init(str(ws), name="sql-hint", stack="python")

    with pytest.raises(ValueError) as exc_tbl:
        project_query(str(ws), sql="SELECT * FROM criteria")
    msg_tbl = str(exc_tbl.value)
    assert "Erro SQL:" in msg_tbl and "Tabelas disponíveis:" in msg_tbl and "acceptance_criteria" in msg_tbl

    with pytest.raises(ValueError) as exc_col:
        project_query(str(ws), sql="SELECT content FROM knowledge_notes")
    msg_col = str(exc_col.value)
    assert "Erro SQL:" in msg_col and "Colunas:" in msg_col and "knowledge_notes(" in msg_col and "body" in msg_col

    # Deduplicação de tabela repetida e teto de 4 tabelas no hint de colunas
    with pytest.raises(ValueError) as exc_dup:
        project_query(str(ws), sql="SELECT a.nope FROM knowledge_notes a JOIN knowledge_notes b")
    assert str(exc_dup.value).count("knowledge_notes(") == 1

    with pytest.raises(ValueError) as exc_cap:
        project_query(str(ws), sql="SELECT nope FROM specs, vision_items, modules, decisions, knowledge_notes")
    col_section = str(exc_cap.value).split("Colunas: ", 1)[1]
    assert len(col_section.split("; ")) == 4 and "knowledge_notes(" not in col_section

    # Coluna inexistente sem tabela mencionada cai no fallback de tabelas disponíveis
    with pytest.raises(ValueError) as exc_notbl:
        project_query(str(ws), sql="SELECT nonexistent_col")
    assert "Tabelas disponíveis:" in str(exc_notbl.value)

    # Erro SQL não relacionado a tabela/coluna não anexa hint de schema
    with pytest.raises(ValueError) as exc_syn:
        project_query(str(ws), sql="SELECT FROM")
    msg_syn = str(exc_syn.value)
    assert "Erro SQL:" in msg_syn and "Tabelas disponíveis:" not in msg_syn and "Colunas:" not in msg_syn

    # Fronteiras diretas em _build_schema_hint: banco sem tabelas e erro de conexão fechada
    mem = sqlite3.connect(":memory:")
    assert _build_schema_hint(mem, "SELECT * FROM x", "no such table: x") == ""
    assert _build_schema_hint(mem, "SELECT y FROM x", "no such column: y") == ""
    mem.close()
    assert _build_schema_hint(mem, "SELECT * FROM x", "no such table: x") == ""


def test_spec0029_prompts_guidance_and_spec0027_budget() -> None:
    spec_rev = (ROOT / "agents" / "spec-reviewer.md").read_text(encoding="utf-8")
    sec_rev = (ROOT / "agents" / "security-reviewer.md").read_text(encoding="utf-8")
    orch = (ROOT / "agents" / "orchestrator.md").read_text(encoding="utf-8")

    for content in (spec_rev, sec_rev):
        assert "git -C" in content and "b64:" in content and "gate-status" in content
        assert len(content.splitlines()) <= 80
    assert "blind_review_gate.py" in orch and "10 tools" in orch
    assert len(orch.splitlines()) <= 120 and len(orch.encode("utf-8")) <= 9216

    prompt_files: dict[str, str] = {"rules/AGENTS.md": (ROOT / "rules" / "AGENTS.md").read_text(encoding="utf-8")}
    for pattern in ("agents/*.md", "skills/*/SKILL.md"):
        for path in sorted(ROOT.glob(pattern)):
            prompt_files[path.relative_to(ROOT).as_posix()] = path.read_text(encoding="utf-8")
    budget = audit_prompt_budget(
        prompt_files,
        {"agents": 80, "agents/orchestrator.md": 120, "skills": 120, "rules": 85},
        max_bytes_map={"rules/AGENTS.md": 8192, "agents/orchestrator.md": 9216},
        max_category_total_bytes_map={"agents": 38000},
    )
    assert budget["ok"] is True and budget["violations"] == []
    assert budget["category_bytes"]["agents"] <= 38000
