# Role: service
"""Serviço de orquestração para checkpoints Git isolados, rewind reversível e auto-worktree."""

import re, time
from typing import Any, Iterable

from suite.adapters.git_checkpoint_adapter import AUTO_CHECKPOINT_TIMEOUT_SEC, delete_checkpoint_ref, list_checkpoint_refs, rewind_to_checkpoint_ref, save_checkpoint_ref
from suite.adapters.git_worktree_adapter import ensure_session_worktree, is_path_in_session_worktree, list_managed_worktrees, remove_managed_worktree, resolve_git_repo_root
from suite.adapters.jit_notes_state_adapter import JitNotesStateAdapter
from suite.adapters.plugin_data_paths import append_diagnostic_log
from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.project_scale_config_adapter import load_project_scale_config
from suite.adapters.repo_root_adapter import canonicalize_fs_path, has_git_marker, is_artifact_path, is_existing_regular_file_within_root, resolve_repo_root
from suite.adapters.silent_subprocess_adapter import run_silent
from suite.policies.checkpoint_policy import AUTO_SESSION_LABEL, DEFAULT_MAX_AUTO_CHECKPOINTS, build_checkpoint_ref, plan_auto_checkpoint_cap, plan_checkpoint_and_worktree_cleanup
from suite.policies.path_identity_policy import is_canonical_subpath
from suite.policies.spec_wave_policy import normalize_spec_branch

_AUTO_CHECKPOINT_WRITE_TOOLS: frozenset[str] = frozenset({"write_file", "edit_file", "write_to_file", "create_file", "replace_file_content", "multi_replace_file_content"})
_MIN_PRUNE_BUDGET_SEC = 0.2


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
        raw_br, raw_sp = args.get("branch"), args.get("spec_id")
        try:
            branch_name = raw_br if raw_br not in (None, "") else ("" if raw_sp in (None, "") else normalize_spec_branch(raw_sp))
        except ValueError as exc:
            return {"ok": False, "skipped": False, "error": str(exc)}
        return ensure_session_worktree(workspace, session_id, data_dir=data_dir, runner=runner, branch_name=branch_name)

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


def _extract_write_tool_and_path(payload: dict[str, Any]) -> tuple[str, str]:
    tc = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
    if not tc and isinstance(payload.get("tool_call"), dict):
        tc = payload["tool_call"]
    name = str(tc.get("name") or payload.get("tool_name") or payload.get("toolName") or payload.get("tool") or "").strip().lower()
    args = tc.get("args") if isinstance(tc.get("args"), dict) else (payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {})
    path = str(args.get("Path") or args.get("TargetFile") or args.get("file_path") or args.get("path") or "").strip()
    return name, path


def _is_abs_or_home_path(raw: str) -> bool:
    text = raw.strip()
    return bool(text) and (text.startswith(("/", "\\", "~")) or (len(text) >= 2 and text[0].isalpha() and text[1] == ":"))


def _resolve_checkpoint_repo_and_target(payload: dict[str, Any], target_path: str) -> tuple[str, str]:
    workspaces = [str(w).strip() for w in (payload.get("workspacePaths") or []) if w and str(w).strip()]
    if not _is_abs_or_home_path(target_path) and workspaces:
        ws = workspaces[0]
        ws_canon = canonicalize_fs_path(ws)
        resolved = canonicalize_fs_path(f"{ws.rstrip('/\\\\')}/{target_path}")
        if not ws_canon or not is_canonical_subpath(resolved, ws_canon):
            return "", ""
        repo_root, _ = resolve_repo_root([ws])
        return (repo_root if is_canonical_subpath(resolved, repo_root) else ws_canon), resolved

    resolved = canonicalize_fs_path(target_path)
    if not resolved:
        return "", ""
    matched_ws, best_len = "", -1
    for ws in workspaces:
        ws_canon = canonicalize_fs_path(ws)
        if ws_canon and is_canonical_subpath(resolved, ws_canon) and len(ws_canon) > best_len:
            best_len, matched_ws = len(ws_canon), ws
    if matched_ws:
        ws_canon = canonicalize_fs_path(matched_ws)
        repo_root, _ = resolve_repo_root([matched_ws])
        return (repo_root if is_canonical_subpath(resolved, repo_root) else ws_canon), resolved
    repo_root, _ = resolve_repo_root([resolved])
    return repo_root, resolved


def _sanitize_sid_raw(raw: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "-", str(raw or "")).strip("-")[:48]


def _prune_excess_auto_checkpoints(
    repo_root: str, jit_state: JitNotesStateAdapter, safe_sid: str, *,
    max_auto_refs: int, runner: Any, timeout_sec: float = AUTO_CHECKPOINT_TIMEOUT_SEC,
) -> int:
    deadline = time.monotonic() + float(timeout_sec)
    if (rem := deadline - time.monotonic()) <= _MIN_PRUNE_BUDGET_SEC:
        return 0
    pruned_count = 0
    try:
        refs = list_checkpoint_refs(repo_root, runner=runner, timeout_sec=rem)
        active_ids = {cid for s in jit_state.list_active_root_session_ids() if (cid := _sanitize_sid_raw(s))} | {safe_sid}
        to_prune = plan_auto_checkpoint_cap(refs, max_auto_refs=max_auto_refs, active_session_ids=active_ids)
    except Exception as exc:
        append_diagnostic_log("auto_checkpoint", f"Falha ao planejar retenção em {repo_root}: {exc}")
        return 0
    for item in to_prune:
        if (rem := deadline - time.monotonic()) <= _MIN_PRUNE_BUDGET_SEC:
            append_diagnostic_log("auto_checkpoint", f"Orçamento de poda esgotado em {repo_root}; interrompendo fail-open.")
            break
        target_ref = str(item.get("ref") or "")
        if not target_ref:
            continue
        try:
            del_res = delete_checkpoint_ref(repo_root, target_ref, runner=runner, timeout_sec=rem)
            if del_res.get("ok"):
                pruned_count += 1
            else:
                append_diagnostic_log("auto_checkpoint", f"Falha ao podar ref {target_ref}: {del_res.get('error') or ''}")
        except Exception as exc:
            append_diagnostic_log("auto_checkpoint", f"Exceção ao podar ref {target_ref}: {exc}")
    return pruned_count


def ensure_session_auto_checkpoint(
    payload: dict[str, Any], *, store: PresenceStoreAdapter | None = None,
    max_auto_refs: int = DEFAULT_MAX_AUTO_CHECKPOINTS, runner: Any = run_silent,
) -> dict[str, Any]:
    """Cria auto-checkpoint silencioso 1x/(sessão, repo) antes da 1ª edição em arquivo existente."""
    try:
        tool_name, target_path = _extract_write_tool_and_path(payload)
        artifact_dir = str(payload.get("artifactDirectoryPath") or "")
        if tool_name not in _AUTO_CHECKPOINT_WRITE_TOOLS or not target_path or is_artifact_path(target_path, artifact_dir):
            return {"ok": True, "skipped": True, "reason": "not_eligible"}
        repo_root, resolved_target = _resolve_checkpoint_repo_and_target(payload, target_path)
        if not repo_root or not resolved_target or is_artifact_path(resolved_target, artifact_dir):
            return {"ok": True, "skipped": True, "reason": "not_eligible"}
        if not has_git_marker(repo_root):
            return {"ok": True, "skipped": True, "reason": "not_git_repo"}
        if not is_canonical_subpath(resolved_target, repo_root):
            return {"ok": True, "skipped": True, "reason": "not_eligible"}
        scale_cfg = load_project_scale_config(repo_root)
        if not scale_cfg.auto_checkpoint:
            return {"ok": True, "skipped": True, "status": "disabled_by_config", "ref": ""}
        conv_id = str(payload.get("conversationId") or payload.get("conversation_id") or "").strip()
        jit_state = JitNotesStateAdapter(store or PresenceStoreAdapter())
        root_id = jit_state.resolve_root_session_id(conv_id)
        repo_key = canonicalize_fs_path(repo_root) or repo_root
        if jit_state.has_auto_checkpoint(root_id, repo_key):
            return {"ok": True, "skipped": True, "reason": "already_taken"}
        if not is_existing_regular_file_within_root(resolved_target, repo_root):
            return {"ok": True, "skipped": True, "reason": "new_file"}
        if not jit_state.claim_auto_checkpoint(root_id, repo_key):
            return {"ok": True, "skipped": True, "reason": "already_taken"}
        safe_sid = _sanitize_sid_raw(root_id) or "default"
        deadline = time.monotonic() + AUTO_CHECKPOINT_TIMEOUT_SEC
        res = save_checkpoint_ref(
            repo_root, safe_sid, AUTO_SESSION_LABEL, runner=runner,
            timeout_sec=AUTO_CHECKPOINT_TIMEOUT_SEC, exclude_large_untracked=True,
            max_untracked_bytes=int(scale_cfg.auto_checkpoint_max_file_mb * 1024 * 1024),
        )
        if res.get("ok"):
            ref_name = str(res.get("ref") or "")
            jit_state.finalize_auto_checkpoint(root_id, repo_key, ref_name=ref_name, status="saved")
            rem = deadline - time.monotonic()
            pruned = _prune_excess_auto_checkpoints(repo_root, jit_state, safe_sid, max_auto_refs=max_auto_refs, runner=runner, timeout_sec=rem) if rem > _MIN_PRUNE_BUDGET_SEC else 0
            return {"ok": True, "created": True, "ref": ref_name, "pruned": pruned}
        status = "skipped" if res.get("skipped") else "failed"
        err_msg = str(res.get("error") or "")
        jit_state.finalize_auto_checkpoint(root_id, repo_key, ref_name="", status=status)
        append_diagnostic_log("auto_checkpoint", f"Auto-checkpoint {status} em {repo_root}: {err_msg}")
        return {"ok": False, "skipped": bool(res.get("skipped")), "error": err_msg}
    except Exception as exc:
        append_diagnostic_log("auto_checkpoint", f"Falha defensiva em ensure_session_auto_checkpoint: {exc}")
        return {"ok": False, "skipped": True, "error": str(exc)}
