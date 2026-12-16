# Role: adapter
"""Testes TDD da Spec 0020: checkpointing/rewind transacional, auto-worktree e paridade 30a tool MCP."""

import argparse, os, re, subprocess, time
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings, strategies as st

from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.controllers.checkpoint_cli_controller import dispatch_checkpoint_cli, register_checkpoint_subparser
from suite.controllers.mcp_server import dispatch_mcp_tool
from suite.policies.agent_gate_policy import SAFE_READONLY_MCP_TOOLS
from suite.policies.mcp_tools_catalog import TOOLS_CATALOG
from suite.policies.orchestrator_guard_policy import ORCHESTRATOR_ALLOWED_SUITE_MCP_TOOLS
from suite.policies.workspace_mcp_tools_catalog import WORKSPACE_TOOLS_CATALOG
from suite.services.presence_service import PresenceCoordService
from suite.services.task_workspace_service import tmp_clean

SAFE_SEG_RE = re.compile(r"^[A-Za-z0-9_-]{1,48}$")
SAFE_ALPHA = st.text(alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-", min_size=1, max_size=70)
HEX_HASH = st.text(alphabet="0123456789abcdef", min_size=8, max_size=16)


def _make_fake_git_runner(ws: Path, *, is_git: bool = True, listed_refs: str = "") -> tuple[Any, list[list[str]]]:
    calls: list[list[str]] = []

    def _runner(argv: list[str], cwd: Any = None, env: Any = None, timeout: Any = None) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        sub = argv[1] if len(argv) > 1 else ""
        if not is_git:
            return subprocess.CompletedProcess(argv, 128, "", "fatal: not a git repository")
        if sub == "rev-parse":
            return subprocess.CompletedProcess(argv, 0, f"{ws}\n" if "--show-toplevel" in argv else ("1" * 40 + "\n"), "")
        if sub in {"write-tree", "commit-tree"}:
            return subprocess.CompletedProcess(argv, 0, ("2" if sub == "write-tree" else "3") * 40 + "\n", "")
        if sub == "for-each-ref":
            return subprocess.CompletedProcess(argv, 0, listed_refs, "")
        if sub == "worktree" and len(argv) > 2 and argv[2] == "add":
            Path(argv[-2] if argv[-1].startswith("HEAD") else argv[-1]).mkdir(parents=True, exist_ok=True)
        return subprocess.CompletedProcess(argv, 0, "", "")

    return _runner, calls


def test_checkpoint_policy_sanitize_refs_and_worktree_spec() -> None:
    """0020-c1/c3: sanitização estrita, fronteira 48 chars, prefixo de ref e spec de worktree."""
    from suite.policies.checkpoint_policy import build_checkpoint_ref, build_worktree_spec, parse_checkpoint_ref, sanitize_checkpoint_segment

    assert sanitize_checkpoint_segment("sess_01-AZ") == "sess_01-AZ"
    assert sanitize_checkpoint_segment("a" * 48) == "a" * 48
    truncated = sanitize_checkpoint_segment("b" * 64)
    assert len(truncated) == 48 and SAFE_SEG_RE.fullmatch(truncated)
    for bad in ("", "   ", "..", "a..b", "a/b", "a\\b", "a\x00b", "a@{0}", "bad space", ".hidden"):
        with pytest.raises(ValueError):
            sanitize_checkpoint_segment(bad)
    ref = build_checkpoint_ref("sess_1", "pre-wave")
    assert ref == "refs/suite-checkpoints/sess_1/pre-wave"
    assert parse_checkpoint_ref(ref) == {"session_id": "sess_1", "label": "pre-wave"}
    for outside in ("", "refs/heads/main", "refs/stash", "refs/suite-checkpoints/only", "refs/suite-checkpoints/a/b/c", "refs/suite-checkpoints/../x"):
        assert parse_checkpoint_ref(outside) is None
    wt = build_worktree_spec("a1b2c3d4", "sess-01")
    assert wt["rel_dir"] == "a1b2c3d4/sess-01"
    assert wt["branch"].startswith("suite/wt-") and ".." not in wt["branch"]
    with pytest.raises(ValueError):
        build_worktree_spec("../escape", "sess-01")


@settings(max_examples=20, deadline=None)
@given(session_id=SAFE_ALPHA, label=SAFE_ALPHA, repo_hash=HEX_HASH)
def test_checkpoint_policy_roundtrip_and_invariants_property(session_id: str, label: str, repo_hash: str) -> None:
    """0020-c6: propriedades @given de sanitização, round-trip de refs e worktree spec sem traversal."""
    from suite.policies.checkpoint_policy import build_checkpoint_ref, build_worktree_spec, parse_checkpoint_ref, sanitize_checkpoint_segment

    safe_s, safe_l = sanitize_checkpoint_segment(session_id), sanitize_checkpoint_segment(label)
    assert SAFE_SEG_RE.fullmatch(safe_s) and sanitize_checkpoint_segment(safe_s) == safe_s
    assert SAFE_SEG_RE.fullmatch(safe_l) and sanitize_checkpoint_segment(safe_l) == safe_l
    ref = build_checkpoint_ref(session_id, label)
    assert ref == f"refs/suite-checkpoints/{safe_s}/{safe_l}"
    assert parse_checkpoint_ref(ref) == {"session_id": safe_s, "label": safe_l}
    wt = build_worktree_spec(repo_hash, session_id)
    assert wt["rel_dir"] == f"{repo_hash}/{safe_s}"
    assert wt["branch"].startswith("suite/wt-") and ".." not in wt["rel_dir"] and "\\" not in wt["rel_dir"]


def test_plan_checkpoint_and_worktree_cleanup_boundaries_and_non_finite() -> None:
    """0020-c4: fronteira exata age >= days*86400 vs <, proteção de ativos e NaN/+-Inf/negativos."""
    from suite.policies.checkpoint_policy import plan_checkpoint_and_worktree_cleanup

    now, day = 1_700_000_000.0, 86400.0
    cases = [("s-act", now - 10 * day), ("s-exp", now - 7 * day), ("s-fresh", now - 7 * day + 1.0),
             ("s-nan", float("nan")), ("s-inf", float("inf")), ("s-ninf", float("-inf")), ("s-neg", -5.0)]
    refs = [{"ref": f"refs/suite-checkpoints/{sid}/cp", "session_id": sid, "label": "cp", "created_ts": ts} for sid, ts in cases]
    wts = [{"path": f"/pdata/worktrees/h/{sid}", "session_id": sid, "mtime": ts} for sid, ts in cases[:4]]
    plan = plan_checkpoint_and_worktree_cleanup(refs, wts, active_session_ids={"s-act"}, now_ts=now, checkpoint_days=7, worktree_days=7)
    assert [r["session_id"] for r in plan["expired_refs"]] == ["s-exp"]
    assert [w["session_id"] for w in plan["expired_worktrees"]] == ["s-exp"]
    assert len(plan["kept_active"]) == 2 and all(item["session_id"] == "s-act" for item in plan["kept_active"])
    for bad_now in (float("nan"), float("inf"), float("-inf"), -1.0):
        safe_plan = plan_checkpoint_and_worktree_cleanup(refs, wts, active_session_ids={"s-act"}, now_ts=bad_now)
        assert safe_plan["expired_refs"] == [] and safe_plan["expired_worktrees"] == []
    neg_days = plan_checkpoint_and_worktree_cleanup(refs[:2], wts[:2], active_session_ids={"s-act"}, now_ts=now, checkpoint_days=-3, worktree_days=-3)
    assert all(item["session_id"] != "s-act" for item in neg_days["expired_refs"] + neg_days["expired_worktrees"])


@settings(max_examples=20, deadline=None)
@given(active_ids=st.sets(st.sampled_from(["s1", "s2", "s3", "s4"]), max_size=4), age_days=st.integers(0, 30), ttl_days=st.integers(0, 14))
def test_plan_cleanup_never_expires_active_sessions_property(active_ids: set[str], age_days: int, ttl_days: int) -> None:
    """0020-c4/c6: invariante @given — nenhuma sessão ativa jamais entra em expired_refs/expired_worktrees."""
    from suite.policies.checkpoint_policy import plan_checkpoint_and_worktree_cleanup

    now = 1_700_000_000.0
    ts = now - age_days * 86400.0
    refs = [{"ref": f"refs/suite-checkpoints/{sid}/cp", "session_id": sid, "label": "cp", "created_ts": ts} for sid in ("s1", "s2", "s3", "s4")]
    wts = [{"path": f"/pdata/worktrees/h/{sid}", "session_id": sid, "mtime": ts} for sid in ("s1", "s2", "s3", "s4")]
    plan = plan_checkpoint_and_worktree_cleanup(refs, wts, active_session_ids=active_ids, now_ts=now, checkpoint_days=ttl_days, worktree_days=ttl_days)
    assert not ({r["session_id"] for r in plan["expired_refs"]} & active_ids)
    assert not ({w["session_id"] for w in plan["expired_worktrees"]} & active_ids)
    assert len(plan["kept_active"]) == 2 * len(active_ids)


def test_git_checkpoint_adapter_and_service_inprocess_runner(tmp_path: Path) -> None:
    """0020-c1/c2: adapters in-process via runner fake — sem stash/commit/reset, dry_run e safety-pre-rewind."""
    from suite.adapters.git_checkpoint_adapter import delete_checkpoint_ref, list_checkpoint_refs, rewind_to_checkpoint_ref, save_checkpoint_ref

    ws = tmp_path / "repo"
    ws.mkdir()
    runner, calls = _make_fake_git_runner(ws, is_git=True, listed_refs="refs/suite-checkpoints/s1/snap1\t1700000000\t" + ("3" * 40) + "\n")
    saved = save_checkpoint_ref(str(ws), "s1", "snap1", runner=runner)
    assert saved["ok"] is True and saved["ref"] == "refs/suite-checkpoints/s1/snap1"
    assert not any(len(c) > 1 and c[1] in {"stash", "commit", "reset"} for c in calls)
    assert any(len(c) > 2 and c[1] == "update-ref" and "refs/suite-checkpoints/s1/snap1" in c for c in calls)
    refs = list_checkpoint_refs(str(ws), session_id="s1", runner=runner)
    assert len(refs) == 1 and refs[0]["label"] == "snap1"
    calls.clear()
    dry = rewind_to_checkpoint_ref(str(ws), "refs/suite-checkpoints/s1/snap1", dry_run=True, session_id="s1", runner=runner)
    assert dry["ok"] is True and dry["dry_run"] is True
    assert not any(len(c) > 1 and c[1] in {"checkout", "update-ref", "reset"} for c in calls)
    calls.clear()
    rew = rewind_to_checkpoint_ref(str(ws), "refs/suite-checkpoints/s1/snap1", dry_run=False, session_id="s1", runner=runner)
    assert rew["ok"] is True and "safety-pre-rewind-" in str(rew.get("safety_ref", ""))
    safety_idx = next(i for i, c in enumerate(calls) if len(c) > 1 and c[1] == "update-ref" and any("safety-pre-rewind-" in a for a in c))
    restore_idx = next(i for i, c in enumerate(calls) if len(c) > 1 and c[1] in {"checkout", "read-tree"} and i > safety_idx)
    assert safety_idx < restore_idx
    calls.clear()
    for bad_ref in ("refs/heads/main", "refs/stash", "HEAD", "refs/suite-checkpoints/../heads/main"):
        assert delete_checkpoint_ref(str(ws), bad_ref, runner=runner)["ok"] is False
    assert not any(len(c) > 1 and c[1] == "update-ref" for c in calls)
    assert delete_checkpoint_ref(str(ws), "refs/suite-checkpoints/s1/snap1", runner=runner)["ok"] is True


def test_git_worktree_adapter_and_service_inprocess_runner(tmp_path: Path) -> None:
    """0020-c3/c4: worktree degrada fora de Git, respeita anti-traversal, non-clobber e service helpers."""
    from suite.adapters.git_worktree_adapter import ensure_session_worktree, list_managed_worktrees, remove_managed_worktree
    from suite.services.checkpoint_service import auto_provision_worktree_on_collision, cleanup_expired_checkpoints_and_worktrees

    ws, pdata, outside = tmp_path / "ws", tmp_path / "pdata", tmp_path / "outside_keep"
    ws.mkdir(); pdata.mkdir(); outside.mkdir()
    (outside / "keep.txt").write_text("intact", encoding="utf-8")
    non_git_runner, non_git_calls = _make_fake_git_runner(ws, is_git=False)
    degraded = ensure_session_worktree(str(ws), "s1", data_dir=pdata, runner=non_git_runner)
    assert degraded["ok"] is False and degraded.get("skipped") is True
    assert not any(len(c) > 1 and c[1] == "worktree" for c in non_git_calls)
    assert auto_provision_worktree_on_collision(str(ws), "s1", data_dir=pdata, runner=non_git_runner)["skipped"] is True
    git_runner, git_calls = _make_fake_git_runner(ws, is_git=True)
    prov = auto_provision_worktree_on_collision(str(ws), "s1", data_dir=pdata, runner=git_runner)
    assert prov["ok"] is True
    wt_path = Path(prov["worktree_path"]).resolve()
    assert wt_path.is_relative_to((pdata / "worktrees").resolve()) and not wt_path.is_relative_to(ws.resolve())
    assert any(Path(item["path"]).resolve() == wt_path for item in list_managed_worktrees(data_dir=pdata))
    assert ensure_session_worktree(str(ws), "../../escape", data_dir=pdata, runner=git_runner)["ok"] is False
    git_calls.clear()
    blocked_rm = remove_managed_worktree(str(ws), str(outside), data_dir=pdata, runner=git_runner)
    assert blocked_rm["ok"] is False and (outside / "keep.txt").read_text(encoding="utf-8") == "intact"
    assert not any(len(c) > 1 and c[1] == "worktree" for c in git_calls)
    clean_dry = cleanup_expired_checkpoints_and_worktrees(str(ws), active_session_ids={"s1"}, now_ts=1_700_000_000.0, dry_run=True, data_dir=pdata, runner=git_runner)
    assert clean_dry["ok"] is True and clean_dry["dry_run"] is True and wt_path.exists()


def test_e2e_checkpoint_rewind_presence_worktree_and_tmp_clean(tmp_path: Path, fast_git_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """0020-c1..c4 E2E consolidado em 1 único repo Git fast_git_repo (< 0.3s)."""
    from suite.adapters.git_worktree_adapter import ensure_session_worktree
    from suite.adapters.repo_root_adapter import read_git_ref_fast
    from suite.services.checkpoint_service import dispatch_checkpoint_tool

    ws, pdata, readme = fast_git_repo, tmp_path / "plugin_data", fast_git_repo / "README.md"
    monkeypatch.setenv("PLUGIN_DATA", str(pdata)); monkeypatch.setenv("SUITE_DATA_DIR", str(pdata))
    head_before = read_git_ref_fast(ws, "HEAD")
    assert head_before and dispatch_checkpoint_tool({"action": "save", "workspace": str(ws), "session_id": "s1", "label": "pre-wave"})["ok"] is True
    assert read_git_ref_fast(ws, "HEAD") == head_before and read_git_ref_fast(ws, "refs/stash") is None and not (ws / ".git" / "refs" / "stash").exists()
    assert any(cp["label"] == "pre-wave" for cp in dispatch_checkpoint_tool({"action": "list", "workspace": str(ws), "session_id": "s1"})["checkpoints"])
    readme.write_text("edited-v2\n", encoding="utf-8")
    dry = dispatch_checkpoint_tool({"action": "rewind", "workspace": str(ws), "session_id": "s1", "label": "pre-wave", "dry_run": True})
    assert dry["ok"] is True and dry["dry_run"] is True and readme.read_text(encoding="utf-8") == "edited-v2\n"
    rew = dispatch_checkpoint_tool({"action": "rewind", "workspace": str(ws), "session_id": "s1", "label": "pre-wave", "dry_run": False})
    assert rew["ok"] is True and readme.read_text(encoding="utf-8") == "hello\n"
    safety_ref = str(rew.get("safety_ref", ""))
    assert safety_ref.startswith("refs/suite-checkpoints/s1/safety-pre-rewind-") and read_git_ref_fast(ws, safety_ref)
    assert dispatch_checkpoint_tool({"action": "rewind", "workspace": str(ws), "session_id": "s1", "ref": safety_ref, "dry_run": False})["ok"] is True
    assert readme.read_text(encoding="utf-8") == "edited-v2\n"
    svc = PresenceCoordService(PresenceStoreAdapter(pdata / "presence_mesh.db"))
    assert svc.on_pre_tool_use({"conversationId": "s1", "workspacePaths": [str(ws)], "toolCall": {"name": "write_file", "args": {"Path": str(readme)}}})["decision"] == "allow"
    hit = svc.on_pre_tool_use({"conversationId": "s2", "workspacePaths": [str(ws)], "toolCall": {"name": "write_file", "args": {"Path": str(readme)}}})
    assert hit["decision"] == "deny" and "[PRESENCE-WORKTREE]" in hit["reason"] and "auto_worktree_path" not in hit
    assert "BLOQUEIO DE COORDENAÇÃO" in hit["reason"] or "COLISÃO DE ARQUIVO" in hit["reason"]
    wt_match = re.search(r"provisionado automaticamente em '([^']+)'", hit["reason"])
    assert wt_match is not None, hit["reason"]
    wt_s2 = Path(wt_match.group(1)).resolve()
    assert wt_s2.is_dir() and wt_s2.is_relative_to((pdata / "worktrees").resolve()) and not wt_s2.is_relative_to(ws.resolve())
    wt_old = Path(ensure_session_worktree(str(ws), "s-old", data_dir=pdata)["worktree_path"]).resolve()
    old_ts = time.time() - 10 * 86400.0
    os.utime(wt_s2, (old_ts, old_ts)); os.utime(wt_old, (old_ts, old_ts))
    exp_ref = ws / ".git" / "refs" / "suite-checkpoints" / "s-old" / "expired-cp"
    exp_ref.parent.mkdir(parents=True, exist_ok=True); exp_ref.write_text(head_before + "\n", encoding="utf-8")
    assert tmp_clean(str(ws), dry_run=True)["ok"] is True and wt_old.exists()
    assert read_git_ref_fast(ws, "refs/suite-checkpoints/s-old/expired-cp") == head_before
    assert tmp_clean(str(ws), dry_run=False)["ok"] is True and not wt_old.exists() and wt_s2.exists()
    assert read_git_ref_fast(ws, "refs/suite-checkpoints/s-old/expired-cp") is None and read_git_ref_fast(ws, "refs/suite-checkpoints/s1/pre-wave") is not None


def test_mcp_catalog_parity_and_readonly_sandbox_for_30th_tool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """0020-c5: CLI checkpoint_cli_controller (6 subcomandos), catálogo 30 tools (29/30 orchestrator) e bloqueio RO."""
    from suite.services import checkpoint_service

    ws, pdata = tmp_path / "repo", tmp_path / "pdata"; ws.mkdir(); pdata.mkdir()
    runner, _ = _make_fake_git_runner(ws, is_git=True, listed_refs="refs/suite-checkpoints/s1/snap1\t1700000000\t" + ("3" * 40) + "\n")
    orig_dispatch = checkpoint_service.dispatch_checkpoint_tool
    monkeypatch.setattr(checkpoint_service, "dispatch_checkpoint_tool", lambda p: orig_dispatch(p, data_dir=pdata, runner=runner))
    parser = argparse.ArgumentParser(prog="suite-cli"); register_checkpoint_subparser(parser.add_subparsers(dest="cmd", required=True))
    assert dispatch_checkpoint_cli(parser.parse_args(["checkpoint", "save", "--workspace", str(ws), "--session-id", "s1", "--label", "snap1"]))["ok"] is True
    assert dispatch_checkpoint_cli(parser.parse_args(["checkpoint", "list", "--workspace", str(ws), "--session-id", "s1"]))["count"] == 1
    assert dispatch_checkpoint_cli(parser.parse_args(["checkpoint", "rewind", "--workspace", str(ws), "--session-id", "s1", "--label", "snap1", "--dry-run"]))["dry_run"] is True
    ensured = dispatch_checkpoint_cli(parser.parse_args(["checkpoint", "worktree-ensure", "--workspace", str(ws), "--session-id", "s1"]))
    assert ensured["ok"] is True and ensured["worktree_path"]
    assert dispatch_checkpoint_cli(parser.parse_args(["checkpoint", "worktree-list", "--workspace", str(ws)]))["count"] == 1
    assert dispatch_checkpoint_cli(parser.parse_args(["checkpoint", "worktree-remove", "--workspace", str(ws), "--worktree-path", ensured["worktree_path"]]))["ok"] is True
    with pytest.raises(ValueError):
        dispatch_checkpoint_cli(argparse.Namespace(checkpoint_cmd="unknown-subcmd"))
    assert len(WORKSPACE_TOOLS_CATALOG) == 1 and WORKSPACE_TOOLS_CATALOG[0]["name"] == "workspace_checkpoint"
    names = [str(item["name"]) for item in TOOLS_CATALOG]
    assert len(TOOLS_CATALOG) == 30 and "workspace_checkpoint" in names
    assert len(ORCHESTRATOR_ALLOWED_SUITE_MCP_TOOLS) == 29 and "workspace_checkpoint" in ORCHESTRATOR_ALLOWED_SUITE_MCP_TOOLS
    assert "workspace_checkpoint" not in SAFE_READONLY_MCP_TOOLS
    res = dispatch_mcp_tool("workspace_checkpoint", {"action": "list", "workspace": str(tmp_path)})
    assert isinstance(res, dict) and "ok" in res
