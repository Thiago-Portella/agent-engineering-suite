# Role: adapter
"""Regressões de segurança, isolamento cross-repo, guarda RO e paridade MCP/CLI da Spec 0020."""

import argparse, os, subprocess, time
from pathlib import Path
from typing import Any

import pytest

from suite.adapters import git_checkpoint_adapter
from suite.adapters.git_checkpoint_adapter import _remove_post_checkpoint_files, rewind_to_checkpoint_ref
from suite.adapters.git_worktree_adapter import _compute_repo_hash, ensure_session_worktree, list_managed_worktrees, remove_managed_worktree
from suite.adapters.plugin_data_paths import presence_db_path, worktrees_dir
from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.repo_root_adapter import canonicalize_fs_path
from suite.controllers.checkpoint_cli_controller import dispatch_checkpoint_cli, register_checkpoint_subparser
from suite.policies.workspace_mcp_tools_catalog import WORKSPACE_TOOLS_CATALOG
from suite.services import checkpoint_service, presence_service
from suite.services.checkpoint_service import cleanup_expired_checkpoints_and_worktrees, dispatch_checkpoint_tool
from suite.services.presence_service import PresenceCoordService
from suite.services.task_workspace_service import _collect_active_session_ids, tmp_clean


def _make_multi_repo_runner(repo_roots: list[Path], *, fail_branch_add: bool = False) -> tuple[Any, list[list[str]]]:
    calls: list[list[str]] = []
    resolved_roots = [r.resolve() for r in repo_roots]

    def _match_root(cwd: Any) -> Path | None:
        if not cwd:
            return None
        cur = Path(str(cwd)).resolve()
        return next((root for root in resolved_roots if cur == root or cur.is_relative_to(root)), None)

    def _runner(argv: list[str], cwd: Any = None, env: Any = None, timeout: Any = None) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        sub = argv[1] if len(argv) > 1 else ""
        root = _match_root(cwd)
        if root is None:
            return subprocess.CompletedProcess(argv, 128, "", "fatal: not a git repository")
        if sub == "rev-parse":
            return subprocess.CompletedProcess(argv, 0, f"{root}\n" if "--show-toplevel" in argv else ("1" * 40 + "\n"), "")
        if sub == "worktree" and len(argv) > 2 and argv[2] == "add":
            if fail_branch_add and "-B" in argv:
                return subprocess.CompletedProcess(argv, 128, "", "fatal: branch already checked out")
            target = Path(argv[-2] if argv[-1] == "HEAD" else argv[-1])
            target.mkdir(parents=True, exist_ok=True)
            if "--detach" in argv:
                gdir = target.parent / f".fake_gitdir_{target.name}"
                gdir.mkdir(parents=True, exist_ok=True)
                (gdir / "HEAD").write_text("a" * 40 + "\n", encoding="utf-8")
                (target / ".git").write_text(f"gitdir: {gdir}\n", encoding="utf-8")
            else:
                (target / ".git").write_text("gitdir: /fake\n", encoding="utf-8")
        if sub == "show-ref":
            return subprocess.CompletedProcess(argv, 1, "", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    return _runner, calls


def test_mcp_data_dir_injection_blocked_and_str_data_dir_supported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """0020-gap-data-dir-str-typeerror + segurança: args['data_dir'] é ignorado e data_dir: str funciona sem TypeError."""
    monkeypatch.delenv("PRESENCE_MESH_DB", raising=False)
    ws, non_git, safe_dir, evil_dir = tmp_path / "ws", tmp_path / "plain", tmp_path / "safe", tmp_path / "evil"
    for d in (ws, non_git, safe_dir, evil_dir):
        d.mkdir()
    runner, _ = _make_multi_repo_runner([ws])
    repo_hash = _compute_repo_hash(str(ws.resolve()))
    safe_wt, evil_wt = safe_dir / "worktrees" / repo_hash / "s-safe", evil_dir / "worktrees" / repo_hash / "s-evil"
    safe_wt.mkdir(parents=True); evil_wt.mkdir(parents=True)
    (evil_wt / "sentinel.txt").write_text("do-not-touch", encoding="utf-8")

    listed = dispatch_checkpoint_tool({"action": "worktree_list", "workspace": str(ws), "data_dir": str(evil_dir)}, data_dir=safe_dir, runner=runner)
    assert listed["ok"] is True and [w["session_id"] for w in listed["worktrees"]] == ["s-safe"]
    ensured = dispatch_checkpoint_tool({"action": "worktree_ensure", "workspace": str(ws), "session_id": "s-new", "data_dir": str(evil_dir)}, data_dir=safe_dir, runner=runner)
    assert ensured["ok"] is True and Path(ensured["worktree_path"]).resolve().is_relative_to((safe_dir / "worktrees").resolve())
    assert not (evil_dir / "worktrees" / repo_hash / "s-new").exists()
    rm_evil = dispatch_checkpoint_tool({"action": "worktree_remove", "workspace": str(ws), "worktree_path": str(evil_wt), "data_dir": str(evil_dir)}, data_dir=safe_dir, runner=runner)
    assert rm_evil["ok"] is False and (evil_wt / "sentinel.txt").read_text(encoding="utf-8") == "do-not-touch"

    assert worktrees_dir(str(safe_dir)) == safe_dir / "worktrees"
    now_ts, canon_plain = time.time(), canonicalize_fs_path(non_git)
    PresenceStoreAdapter(db_path=presence_db_path(str(safe_dir))).upsert_session("s-active-db", canon_plain, canon_plain, "m", "t", "ACTIVE", now_ts)
    assert "s-active-db" in _collect_active_session_ids(str(non_git), [], now_ts, data_dir=str(safe_dir))
    cleaned = tmp_clean(str(non_git), data_dir=str(safe_dir), dry_run=True)
    assert cleaned["ok"] is True and cleaned["dry_run"] is True


def test_cross_repo_worktree_isolation_and_non_clobber(tmp_path: Path) -> None:
    """0020-gap-cross-repo-worktree-clobber: cleanup/list/remove em repo_A nunca listam nem removem worktrees de repo_B."""
    repo_a, repo_b, pdata = tmp_path / "repo_a", tmp_path / "repo_b", tmp_path / "pdata"
    repo_a.mkdir(); repo_b.mkdir(); pdata.mkdir()
    runner, _ = _make_multi_repo_runner([repo_a, repo_b])

    wt_a = Path(ensure_session_worktree(str(repo_a), "s-shared", data_dir=pdata, runner=runner)["worktree_path"]).resolve()
    wt_b_same = Path(ensure_session_worktree(str(repo_b), "s-shared", data_dir=pdata, runner=runner)["worktree_path"]).resolve()
    wt_b_only = Path(ensure_session_worktree(str(repo_b), "s-only-b", data_dir=pdata, runner=runner)["worktree_path"]).resolve()
    (wt_b_same / "keep_b.txt").write_text("repo-b-intact", encoding="utf-8")
    (wt_b_only / "keep_b.txt").write_text("repo-b-only-intact", encoding="utf-8")
    now_ts, old_ts = 1_700_000_000.0, 1_700_000_000.0 - 10 * 86400.0
    for wt in (wt_a, wt_b_same, wt_b_only):
        os.utime(wt, (old_ts, old_ts))

    listed_a = dispatch_checkpoint_tool({"action": "worktree_list", "workspace": str(repo_a)}, data_dir=pdata, runner=runner)
    assert listed_a["ok"] is True and [Path(w["path"]).resolve() for w in listed_a["worktrees"]] == [wt_a]
    assert len(list_managed_worktrees(data_dir=pdata, repo_root=str(repo_b))) == 2
    rm_by_sid = dispatch_checkpoint_tool({"action": "worktree_remove", "workspace": str(repo_a), "session_id": "s-only-b"}, data_dir=pdata, runner=runner)
    assert rm_by_sid["ok"] is False and wt_b_only.is_dir()
    rm_cross = remove_managed_worktree(str(repo_a), str(wt_b_same), data_dir=pdata, runner=runner)
    assert rm_cross["ok"] is False and (wt_b_same / "keep_b.txt").read_text(encoding="utf-8") == "repo-b-intact"
    cleaned = cleanup_expired_checkpoints_and_worktrees(str(repo_a), active_session_ids=set(), now_ts=now_ts, dry_run=False, data_dir=pdata, runner=runner)
    assert cleaned["ok"] is True and not wt_a.exists()
    assert wt_b_same.is_dir() and (wt_b_same / "keep_b.txt").read_text(encoding="utf-8") == "repo-b-intact"
    assert wt_b_only.is_dir() and (wt_b_only / "keep_b.txt").read_text(encoding="utf-8") == "repo-b-only-intact"


def test_presence_allows_own_worktree_and_blocks_ro_auto_provision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """0020-gap-presence-worktree-write-blocked: s2 edita próprio worktree, segue bloqueada em ws e agente RO nunca provisiona worktree."""
    ws, pdata = tmp_path / "repo", tmp_path / "pdata"
    (ws / ".git").mkdir(parents=True)
    (ws / ".git" / "HEAD").write_text("1" * 40 + "\n", encoding="utf-8")
    mod_ws = ws / "mod.py"
    mod_ws.write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setenv("PLUGIN_DATA", str(pdata)); monkeypatch.setenv("SUITE_DATA_DIR", str(pdata))
    monkeypatch.delenv("PRESENCE_MESH_DB", raising=False)

    repo_hash = _compute_repo_hash(str(ws.resolve()))
    wt_s1, wt_s2 = pdata / "worktrees" / repo_hash / "s1", pdata / "worktrees" / repo_hash / "s2"
    for wt in (wt_s1, wt_s2):
        wt.mkdir(parents=True)
        (wt / ".git").write_text(f"gitdir: {ws / '.git'}\n", encoding="utf-8")
        (wt / "mod.py").write_text("x = 1\n", encoding="utf-8")

    svc = PresenceCoordService(PresenceStoreAdapter(pdata / "presence_mesh.db"))
    assert svc.on_pre_tool_use({"conversationId": "s1", "workspacePaths": [str(ws)], "toolCall": {"name": "write_file", "args": {"Path": str(mod_ws)}}})["decision"] == "allow"
    assert svc.on_pre_tool_use({"conversationId": "s2", "workspacePaths": [str(ws)], "toolCall": {"name": "edit_file", "args": {"Path": str(wt_s2 / "mod.py")}}})["decision"] == "allow"
    deny_ws = svc.on_pre_tool_use({"conversationId": "s2", "workspacePaths": [str(ws)], "toolCall": {"name": "edit_file", "args": {"Path": str(mod_ws)}}})
    assert deny_ws["decision"] == "deny" and "[PRESENCE-WORKTREE]" in deny_ws["reason"]
    assert svc.on_pre_tool_use({"conversationId": "s2", "workspacePaths": [str(ws)], "toolCall": {"name": "edit_file", "args": {"Path": str(wt_s1 / "mod.py")}}})["decision"] == "deny"

    prov_calls: list[tuple[str, str]] = []
    monkeypatch.setattr(presence_service, "auto_provision_worktree_on_collision", lambda w, s, **kw: prov_calls.append((w, s)) or {"ok": True, "worktree_path": str(wt_s2)})
    for ro_role in ("spec-reviewer", "security-reviewer"):
        ro_res = svc.on_pre_tool_use({"conversationId": f"ro-{ro_role}", "agentRole": ro_role, "workspacePaths": [str(ws)], "toolCall": {"name": "write_file", "args": {"Path": str(mod_ws)}}})
        assert ro_res["decision"] == "deny" and "auto_worktree_path" not in ro_res
    assert prov_calls == []


def test_post_checkpoint_utf8_symlink_log_invalid_session_and_detach(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Symlink safety, -c core.quotepath=false -z, log de erro, ValueError tratado e fallback --detach."""
    ws, pdata, outside = tmp_path / "repo", tmp_path / "pdata", tmp_path / "outside"
    ws.mkdir(); pdata.mkdir(); outside.mkdir()
    monkeypatch.setenv("PLUGIN_DATA", str(pdata)); monkeypatch.setenv("SUITE_DATA_DIR", str(pdata))

    utf8_file, keep_file, fake_symlink, link_dir, outside_target = ws / "ação.txt", ws / "keep.txt", ws / "post_link.txt", ws / "link_dir", outside / "target.txt"
    link_dir.mkdir()
    nested_in_link = link_dir / "nested.txt"
    for f, txt in ((utf8_file, "u"), (keep_file, "k"), (fake_symlink, "l"), (nested_in_link, "n"), (outside_target, "safe")):
        f.write_text(txt, encoding="utf-8")

    diff_calls: list[list[str]] = []
    payload = "ação.txt\0post_link.txt\0link_dir/nested.txt\0../outside/target.txt\0.git/config\0"

    def _diff_runner(argv: list[str], cwd: Any = None, env: Any = None, timeout: Any = None) -> subprocess.CompletedProcess[str]:
        diff_calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, payload, "")

    orig_is_symlink = Path.is_symlink
    monkeypatch.setattr(Path, "is_symlink", lambda self: True if self == fake_symlink.resolve() else orig_is_symlink(self))
    monkeypatch.setattr(git_checkpoint_adapter, "_is_link_or_junction", lambda p: p == link_dir.resolve())
    _remove_post_checkpoint_files(str(ws), "refs/suite-checkpoints/s1/safety", "refs/suite-checkpoints/s1/cp", runner=_diff_runner)

    assert diff_calls and "-c" in diff_calls[0] and "core.quotepath=false" in diff_calls[0] and "-z" in diff_calls[0]
    assert not utf8_file.exists() and not fake_symlink.exists()
    assert keep_file.read_text(encoding="utf-8") == "k"
    assert outside_target.read_text(encoding="utf-8") == "safe"
    assert nested_in_link.read_text(encoding="utf-8") == "n"

    logged: list[tuple[str, str]] = []
    monkeypatch.setattr(git_checkpoint_adapter, "append_diagnostic_log", lambda comp, msg, **kw: logged.append((comp, msg)))
    _remove_post_checkpoint_files(str(ws), "refs/suite-checkpoints/s1/safety", "refs/suite-checkpoints/s1/cp", runner=lambda argv, **kw: subprocess.CompletedProcess(argv, 128, "", "bad diff-tree"))
    assert len(logged) == 1 and logged[0][0] == "git_checkpoint" and "bad diff-tree" in logged[0][1]

    ok_runner, _ = _make_multi_repo_runner([ws])
    assert rewind_to_checkpoint_ref(str(ws), "refs/suite-checkpoints/s1/cp", session_id="../bad", runner=ok_runner)["ok"] is False
    assert dispatch_checkpoint_tool({"action": "rewind", "workspace": str(ws), "session_id": "../bad", "label": "x"}, runner=ok_runner)["ok"] is False

    det_runner, det_calls = _make_multi_repo_runner([ws], fail_branch_add=True)
    det = ensure_session_worktree(str(ws), "s-det", data_dir=pdata, runner=det_runner)
    assert det["ok"] is True and det["branch"] == "" and det["detached"] is True and det["reused"] is False
    assert any("--detach" in c for c in det_calls)
    reused = ensure_session_worktree(str(ws), "s-det", data_dir=pdata, runner=det_runner)
    assert reused["ok"] is True and reused["reused"] is True and reused["branch"] == "" and reused["detached"] is True


def test_mcp_cli_parity_ref_session_filter_and_reject_orphan_label(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """0020-gap-mcp-cli-parity-and-orphan-flag: schema MCP com ref e session_id='', CLI rewind --ref, worktree-list --session-id e rejeição de --label."""
    props = WORKSPACE_TOOLS_CATALOG[0]["inputSchema"]["properties"]
    assert "ref" in props and props["ref"]["type"] == "string" and props["ref"]["default"] == ""
    assert props["session_id"]["default"] == ""

    ws, pdata = tmp_path / "repo", tmp_path / "pdata"
    ws.mkdir(); pdata.mkdir()
    runner, _ = _make_multi_repo_runner([ws])
    ensure_session_worktree(str(ws), "s1", data_dir=pdata, runner=runner)
    ensure_session_worktree(str(ws), "s2", data_dir=pdata, runner=runner)

    orig_dispatch = checkpoint_service.dispatch_checkpoint_tool
    monkeypatch.setattr(checkpoint_service, "dispatch_checkpoint_tool", lambda p: orig_dispatch(p, data_dir=pdata, runner=runner))
    parser = argparse.ArgumentParser(prog="suite-cli")
    register_checkpoint_subparser(parser.add_subparsers(dest="cmd", required=True))

    rew_res = dispatch_checkpoint_cli(parser.parse_args(["checkpoint", "rewind", "--workspace", str(ws), "--ref", "refs/suite-checkpoints/s1/safety-1", "--dry-run"]))
    assert rew_res["ok"] is True and rew_res["dry_run"] is True and rew_res["ref"] == "refs/suite-checkpoints/s1/safety-1"
    wl_filtered = dispatch_checkpoint_cli(parser.parse_args(["checkpoint", "worktree-list", "--workspace", str(ws), "--session-id", "s1"]))
    assert wl_filtered["ok"] is True and wl_filtered["count"] == 1 and wl_filtered["worktrees"][0]["session_id"] == "s1"
    wl_all = dispatch_checkpoint_cli(parser.parse_args(["checkpoint", "worktree-list", "--workspace", str(ws)]))
    assert wl_all["ok"] is True and wl_all["count"] == 2
    with pytest.raises(SystemExit):
        parser.parse_args(["checkpoint", "worktree-remove", "--workspace", str(ws), "--label", "orphan-flag"])
