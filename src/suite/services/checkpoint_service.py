# Role: service
"""Serviço de orquestração para checkpoints Git isolados, rewind reversível e auto-worktree."""

import time
from typing import Any, Iterable

from suite.adapters.git_checkpoint_adapter import (
    delete_checkpoint_ref,
    list_checkpoint_refs,
    rewind_to_checkpoint_ref,
    save_checkpoint_ref,
)
from suite.adapters.git_worktree_adapter import (
    ensure_session_worktree,
    is_path_in_session_worktree,
    list_managed_worktrees,
    remove_managed_worktree,
    resolve_git_repo_root,
)
from suite.adapters.silent_subprocess_adapter import run_silent
from suite.policies.checkpoint_policy import build_checkpoint_ref, plan_checkpoint_and_worktree_cleanup


def auto_provision_worktree_on_collision(
    workspace: str,
    session_id: str,
    *,
    data_dir: Any = None,
    runner: Any = run_silent,
) -> dict[str, Any]:
    """Provisiona worktree isolado sob colisão [PRESENCE-MESH] com degradação graciosa fora de Git."""
    return ensure_session_worktree(workspace, session_id, data_dir=data_dir, runner=runner)


def is_target_in_own_worktree(
    target_path: str,
    workspace: str,
    session_id: str,
    *,
    data_dir: Any = None,
) -> bool:
    """Verifica se target_path está contido estritamente no worktree isolado da própria sessão."""
    return is_path_in_session_worktree(target_path, workspace, session_id, data_dir=data_dir)


def cleanup_expired_checkpoints_and_worktrees(
    workspace: str,
    *,
    active_session_ids: Iterable[str],
    now_ts: float | None = None,
    checkpoint_days: int = 7,
    worktree_days: int = 7,
    dry_run: bool = False,
    data_dir: Any = None,
    runner: Any = run_silent,
) -> dict[str, Any]:
    """Expurga refs de checkpoint e worktrees expirados do repositório atual protegendo 100% das ativas."""
    effective_now = time.time() if now_ts is None else now_ts
    refs = list_checkpoint_refs(workspace, runner=runner)
    repo_root, _ = resolve_git_repo_root(workspace, data_dir=data_dir, runner=runner)
    worktrees = list_managed_worktrees(data_dir=data_dir, repo_root=repo_root) if repo_root else []
    plan = plan_checkpoint_and_worktree_cleanup(
        refs,
        worktrees,
        active_session_ids=active_session_ids,
        now_ts=effective_now,
        checkpoint_days=checkpoint_days,
        worktree_days=worktree_days,
    )
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "expired_refs": plan["expired_refs"],
            "expired_worktrees": plan["expired_worktrees"],
            "kept_active": plan["kept_active"],
            "removed_refs": [],
            "removed_worktrees": [],
            "errors": [],
        }

    removed_refs: list[dict[str, Any]] = []
    removed_worktrees: list[dict[str, Any]] = []
    errors: list[str] = []

    for ref_item in plan["expired_refs"]:
        res = delete_checkpoint_ref(workspace, str(ref_item["ref"]), runner=runner)
        if res.get("ok"):
            removed_refs.append(ref_item)
        else:
            errors.append(str(res.get("error") or f"Falha ao remover ref {ref_item['ref']}"))

    for wt_item in plan["expired_worktrees"]:
        res = remove_managed_worktree(workspace, str(wt_item["path"]), data_dir=data_dir, runner=runner)
        if res.get("ok"):
            removed_worktrees.append(wt_item)
        else:
            errors.append(str(res.get("error") or f"Falha ao remover worktree {wt_item['path']}"))

    return {
        "ok": len(errors) == 0,
        "dry_run": False,
        "expired_refs": plan["expired_refs"],
        "expired_worktrees": plan["expired_worktrees"],
        "kept_active": plan["kept_active"],
        "removed_refs": removed_refs,
        "removed_worktrees": removed_worktrees,
        "errors": errors,
    }


def _resolve_target_ref(args: dict[str, Any]) -> tuple[str | None, str]:
    raw_ref = str(args.get("ref") or "").strip()
    if raw_ref:
        return raw_ref, ""
    session_id = str(args.get("session_id") or "").strip()
    label = str(args.get("label") or "").strip()
    if not session_id or not label:
        return None, "Informe 'ref' ou o par ('session_id', 'label')."
    try:
        return build_checkpoint_ref(session_id, label), ""
    except ValueError as exc:
        return None, str(exc)


def dispatch_checkpoint_tool(
    args: dict[str, Any],
    *,
    data_dir: Any = None,
    runner: Any = run_silent,
) -> dict[str, Any]:
    """Despacha ações de workspace_checkpoint (save, list, rewind, worktree_ensure/list/remove, delete)."""
    action = str(args.get("action") or "").strip().lower()
    workspace = str(args.get("workspace") or ".").strip() or "."

    if action == "save":
        session_id = str(args.get("session_id") or "default").strip() or "default"
        label = str(args.get("label") or f"cp-{int(time.time() * 1000)}").strip()
        return save_checkpoint_ref(workspace, session_id, label, runner=runner)

    if action == "list":
        raw_session = args.get("session_id")
        session_id = str(raw_session).strip() if raw_session is not None and str(raw_session).strip() else None
        try:
            checkpoints = list_checkpoint_refs(workspace, session_id=session_id, runner=runner)
        except ValueError as exc:
            return {"ok": False, "workspace": workspace, "checkpoints": [], "count": 0, "error": str(exc)}
        return {
            "ok": True,
            "workspace": workspace,
            "session_id": session_id or "",
            "checkpoints": checkpoints,
            "count": len(checkpoints),
        }

    if action == "rewind":
        ref_name, err = _resolve_target_ref(args)
        if ref_name is None:
            return {"ok": False, "error": err}
        raw_session = args.get("session_id")
        session_id = str(raw_session).strip() if raw_session is not None and str(raw_session).strip() else None
        return rewind_to_checkpoint_ref(
            workspace,
            ref_name,
            dry_run=bool(args.get("dry_run", False)),
            session_id=session_id,
            runner=runner,
        )

    if action in {"worktree_ensure", "worktree"}:
        session_id = str(args.get("session_id") or "default").strip() or "default"
        return ensure_session_worktree(workspace, session_id, data_dir=data_dir, runner=runner)

    if action == "worktree_list":
        raw_session = str(args.get("session_id") or "").strip()
        repo_root, _ = resolve_git_repo_root(workspace, data_dir=data_dir, runner=runner)
        worktrees = list_managed_worktrees(data_dir=data_dir, repo_root=repo_root) if repo_root else []
        if raw_session:
            worktrees = [wt for wt in worktrees if wt.get("session_id") in {raw_session, raw_session[:48]}]
        return {"ok": True, "workspace": workspace, "worktrees": worktrees, "count": len(worktrees)}

    if action == "worktree_remove":
        wt_path = str(args.get("worktree_path") or "").strip()
        if not wt_path:
            session_id = str(args.get("session_id") or "").strip()
            if not session_id:
                return {"ok": False, "error": "Informe 'worktree_path' ou 'session_id' para worktree_remove."}
            repo_root, _ = resolve_git_repo_root(workspace, data_dir=data_dir, runner=runner)
            if repo_root is None:
                return {"ok": False, "error": "Workspace fora de repositório Git."}
            matches = [
                wt
                for wt in list_managed_worktrees(data_dir=data_dir, repo_root=repo_root)
                if wt.get("session_id") in {session_id, session_id[:48]}
            ]
            if not matches:
                return {"ok": False, "error": f"Nenhum worktree gerenciado encontrado para session_id={session_id!r}."}
            wt_path = str(matches[0]["path"])
        return remove_managed_worktree(workspace, wt_path, data_dir=data_dir, runner=runner)

    if action == "delete":
        ref_name, err = _resolve_target_ref(args)
        if ref_name is None:
            return {"ok": False, "error": err}
        return delete_checkpoint_ref(workspace, ref_name, runner=runner)

    return {
        "ok": False,
        "error": (
            f"Ação inválida para workspace_checkpoint: {action!r}. "
            "Use save, list, rewind, worktree_ensure, worktree_list, worktree_remove ou delete."
        ),
    }
