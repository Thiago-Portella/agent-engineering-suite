# Role: adapter
"""Adaptador de git worktree isolado em $PLUGIN_DATA/worktrees com validação anti-traversal."""

import hashlib
import os
import shutil
from pathlib import Path
from typing import Any, Callable

from suite.adapters.plugin_data_paths import append_diagnostic_log, worktrees_dir
from suite.adapters.repo_root_adapter import canonicalize_fs_path, find_git_toplevel_fast, has_git_marker, read_git_ref_fast, resolve_repo_root
from suite.adapters.silent_subprocess_adapter import run_silent
from suite.policies.checkpoint_policy import build_worktree_spec, sanitize_checkpoint_segment, validate_worktree_branch_name

GitRunner = Callable[..., Any]
_DEFAULT_TIMEOUT = 20.0


def _run_git(argv: list[str], cwd: str | Path, *, runner: GitRunner = run_silent) -> Any:
    return runner(["git", *argv], cwd=str(cwd), env={**os.environ, "GIT_TERMINAL_PROMPT": "0"}, timeout=_DEFAULT_TIMEOUT)


def _compute_repo_hash(repo_root: str) -> str:
    return hashlib.sha256(canonicalize_fs_path(repo_root).encode("utf-8")).hexdigest()[:12]


def _is_link_or_junction(path: Path) -> bool:
    is_junc = getattr(os.path, "isjunction", None)
    return path.is_symlink() or bool(is_junc is not None and is_junc(path))


def _reject(msg: str, data_dir: Path | str | None = None, **extra: Any) -> dict[str, Any]:
    append_diagnostic_log("git_worktree", msg, data_dir=data_dir)
    return {"ok": False, "error": msg, **extra}


def _validate_managed_path(candidate: Path, wt_root: Path) -> Path | None:
    """Garante que candidate resolve estritamente dentro de wt_root sem symlinks/junctions."""
    root_res = wt_root.resolve(strict=False)
    cand_abs = Path(os.path.abspath(str(candidate)))
    if _is_link_or_junction(wt_root) or _is_link_or_junction(cand_abs):
        return None
    cand_res = cand_abs.resolve(strict=False)
    if cand_res == root_res or not cand_res.is_relative_to(root_res):
        return None
    for ancestor in cand_abs.parents:
        if ancestor.resolve(strict=False) == root_res:
            break
        if _is_link_or_junction(ancestor):
            return None
    return cand_res


def _read_worktree_head_state(wt_path: Path, data_dir: Path | str | None = None) -> tuple[bool, str]:
    git_file = wt_path / ".git"
    if not git_file.is_file():
        return False, ""
    try:
        line = git_file.read_text(encoding="utf-8", errors="ignore").strip()
        if not line.lower().startswith("gitdir:"):
            return False, ""
        gdir = Path(line[7:].strip())
        if not gdir.is_absolute():
            gdir = (wt_path / gdir).resolve(strict=False)
        head_txt = (gdir / "HEAD").read_text(encoding="utf-8", errors="ignore").strip()
        if head_txt.startswith("ref: refs/heads/"):
            return False, head_txt[len("ref: refs/heads/") :]
        return (bool(head_txt) and not head_txt.startswith("ref: ")), ""
    except OSError as exc:
        append_diagnostic_log("git_worktree", f"Falha ao inspecionar HEAD do worktree {wt_path}: {exc}", data_dir=data_dir)
        return False, ""


def _resolve_main_root_from_toplevel(toplevel: str) -> str:
    if (Path(toplevel) / ".git").is_file():
        return resolve_repo_root([toplevel])[0]
    return toplevel


def resolve_git_repo_root(
    workspace: str, *, data_dir: Path | str | None = None, runner: GitRunner = run_silent
) -> tuple[str | None, str]:
    """Resolve a raiz do repositório Git principal de workspace (None se fora de repo Git)."""
    if runner is run_silent:
        if not has_git_marker(workspace):
            return None, "Workspace fora de repositório Git."
        if (fast_top := find_git_toplevel_fast(workspace)) is not None:
            return _resolve_main_root_from_toplevel(fast_top), ""
    top_proc = _run_git(["rev-parse", "--show-toplevel"], workspace, runner=runner)
    if top_proc.returncode != 0 or not top_proc.stdout.strip():
        err = top_proc.stderr.strip() or "Workspace fora de repositório Git."
        append_diagnostic_log("git_worktree", f"Fora de repo Git ({workspace}): {err}", data_dir=data_dir)
        return None, err
    return _resolve_main_root_from_toplevel(top_proc.stdout.strip()), ""


def ensure_session_worktree(
    workspace: str, session_id: str, *, data_dir: Path | str | None = None, runner: GitRunner = run_silent, branch_name: str = ""
) -> dict[str, Any]:
    """Provisiona ou reutiliza git worktree isolado em $PLUGIN_DATA/worktrees/<repo_hash>/<sessao>."""
    try:
        safe_session = sanitize_checkpoint_segment(session_id)
        if not isinstance(branch_name, str):
            raise ValueError("Nome de branch inválido para worktree.")
        safe_branch = validate_worktree_branch_name(branch_name) if branch_name else ""
    except ValueError as exc:
        return {"ok": False, "skipped": False, "error": str(exc)}
    repo_root, err = resolve_git_repo_root(workspace, data_dir=data_dir, runner=runner)
    if repo_root is None:
        return {"ok": False, "skipped": True, "reason": "not_a_git_repo", "error": err}
    if not (runner is run_silent and read_git_ref_fast(repo_root, "HEAD")):
        head_proc = _run_git(["rev-parse", "--verify", "HEAD"], repo_root, runner=runner)
        if head_proc.returncode != 0 or not head_proc.stdout.strip():
            h_err = head_proc.stderr.strip() or "Repositório Git sem HEAD válido."
            return _reject(f"Repo sem HEAD ({repo_root}): {h_err}", data_dir, skipped=True, reason="missing_head")

    repo_hash = _compute_repo_hash(repo_root)
    spec = build_worktree_spec(repo_hash, safe_session, branch_name=safe_branch)
    wt_root = worktrees_dir(data_dir)
    wt_root.mkdir(parents=True, exist_ok=True)
    target = wt_root / spec["rel_dir"]
    safe_target = _validate_managed_path(target, wt_root)
    if safe_target is None or safe_target.is_relative_to(Path(repo_root).resolve(strict=False)):
        return _reject(f"Destino de worktree inválido ou inseguro: {target}", data_dir, skipped=False)

    if safe_target.is_dir() and (safe_target / ".git").exists():
        detached, actual_branch = _read_worktree_head_state(safe_target, data_dir=data_dir)
        if safe_branch and (detached or actual_branch != safe_branch):
            return _reject(f"Worktree existente em {safe_target} diverge da branch solicitada '{safe_branch}' (atual={actual_branch!r}, detached={detached}).", data_dir, skipped=False)
        return {"ok": True, "reused": True, "worktree_path": str(safe_target), "branch": "" if detached else (actual_branch or spec["branch"]), "detached": detached, "repo_hash": repo_hash, "session_id": spec["session_id"]}

    detached = False
    safe_target.parent.mkdir(parents=True, exist_ok=True)
    if safe_branch:
        def _add_explicit_branch() -> Any:
            if _run_git(["show-ref", "--verify", "--quiet", f"refs/heads/{safe_branch}"], repo_root, runner=runner).returncode == 0:
                return _run_git(["worktree", "add", str(safe_target), safe_branch], repo_root, runner=runner)
            return _run_git(["worktree", "add", "-b", safe_branch, str(safe_target), "HEAD"], repo_root, runner=runner)

        add_proc = _add_explicit_branch()
        if add_proc.returncode != 0:
            _run_git(["worktree", "prune"], repo_root, runner=runner)
            add_proc = _add_explicit_branch()
    else:
        add_proc = _run_git(["worktree", "add", "-B", spec["branch"], str(safe_target), "HEAD"], repo_root, runner=runner)
        if add_proc.returncode != 0:
            _run_git(["worktree", "prune"], repo_root, runner=runner)
            add_proc = _run_git(["worktree", "add", "--detach", str(safe_target), "HEAD"], repo_root, runner=runner)
            detached = add_proc.returncode == 0
    if add_proc.returncode != 0:
        msg = add_proc.stderr.strip() or "Falha ao provisionar git worktree."
        return _reject(f"worktree add falhou em {repo_root}: {msg}", data_dir, skipped=False)

    return {"ok": True, "reused": False, "worktree_path": str(safe_target), "branch": "" if detached else spec["branch"], "detached": detached, "repo_hash": repo_hash, "session_id": spec["session_id"]}


def list_managed_worktrees(*, data_dir: Path | str | None = None, repo_root: str | None = None) -> list[dict[str, Any]]:
    """Lista worktrees gerenciados sob $PLUGIN_DATA/worktrees/<repo_hash>/<sessao>."""
    wt_root = worktrees_dir(data_dir)
    if not wt_root.is_dir() or _is_link_or_junction(wt_root):
        return []
    expected_hash = _compute_repo_hash(repo_root) if repo_root else None
    items: list[dict[str, Any]] = []
    try:
        hash_dirs = sorted(wt_root.iterdir(), key=lambda p: p.name)
    except OSError as exc:
        append_diagnostic_log("git_worktree", f"Falha ao listar {wt_root}: {exc}", data_dir=data_dir)
        return []
    for hash_dir in hash_dirs:
        if not hash_dir.is_dir() or _is_link_or_junction(hash_dir) or (expected_hash is not None and hash_dir.name != expected_hash):
            continue
        try:
            sess_dirs = sorted(hash_dir.iterdir(), key=lambda p: p.name)
        except OSError as exc:
            append_diagnostic_log("git_worktree", f"Falha ao listar {hash_dir}: {exc}", data_dir=data_dir)
            continue
        for sess_dir in sess_dirs:
            if not sess_dir.is_dir() or _is_link_or_junction(sess_dir):
                continue
            if (safe_sess := _validate_managed_path(sess_dir, wt_root)) is None:
                continue
            try:
                st = safe_sess.stat()
            except OSError as exc:
                append_diagnostic_log("git_worktree", f"Falha ao ler stat de {safe_sess}: {exc}", data_dir=data_dir)
                continue
            items.append({"path": str(safe_sess), "repo_hash": hash_dir.name, "session_id": sess_dir.name, "mtime": float(st.st_mtime)})
    return items


def remove_managed_worktree(
    workspace: str, worktree_path: str, *, data_dir: Path | str | None = None, runner: GitRunner = run_silent
) -> dict[str, Any]:
    """Remove um worktree gerenciado validando contenção e pertencimento ao mesmo repositório."""
    wt_root = worktrees_dir(data_dir)
    safe_target = _validate_managed_path(Path(worktree_path), wt_root)
    if safe_target is None:
        return _reject(f"Remoção bloqueada: caminho fora de worktrees gerenciados ({worktree_path}).", data_dir)
    rel_parts = safe_target.relative_to(wt_root.resolve(strict=False)).parts
    if len(rel_parts) != 2:
        return _reject(f"Remoção bloqueada: profundidade inválida em worktrees gerenciados ({worktree_path}).", data_dir)
    repo_root, repo_err = resolve_git_repo_root(workspace, data_dir=data_dir, runner=runner)
    if repo_root is None:
        return _reject(f"Remoção bloqueada: {repo_err}", data_dir)
    expected_hash = _compute_repo_hash(repo_root)
    if rel_parts[0] != expected_hash:
        return _reject(f"Remoção bloqueada: worktree pertence a outro repositório ({rel_parts[0]} != {expected_hash}).", data_dir)

    rm_proc = _run_git(["worktree", "remove", "--force", str(safe_target)], repo_root, runner=runner)
    if rm_proc.returncode != 0:
        append_diagnostic_log("git_worktree", f"git worktree remove falhou ({safe_target}): {rm_proc.stderr.strip()}", data_dir=data_dir)
    if safe_target.exists():
        try:
            shutil.rmtree(safe_target)
        except OSError as exc:
            return _reject(f"Falha ao remover diretório de worktree {safe_target}: {exc}", data_dir)
    if rm_proc.returncode != 0:
        _run_git(["worktree", "prune"], repo_root, runner=runner)
    try:
        branch_name = build_worktree_spec(rel_parts[0], rel_parts[1])["branch"]
    except ValueError as exc:
        append_diagnostic_log("git_worktree", f"Branch temporária ignorada para {rel_parts}: {exc}", data_dir=data_dir)
        branch_name = ""
    if branch_name and _run_git(["show-ref", "--verify", "--quiet", f"refs/heads/{branch_name}"], repo_root, runner=runner).returncode == 0:
        br_proc = _run_git(["branch", "-D", branch_name], repo_root, runner=runner)
        if br_proc.returncode != 0:
            append_diagnostic_log("git_worktree", f"Falha ao remover branch {branch_name}: {br_proc.stderr.strip()}", data_dir=data_dir)
    parent_hash_dir = safe_target.parent
    try:
        if parent_hash_dir.is_dir() and not any(parent_hash_dir.iterdir()):
            parent_hash_dir.rmdir()
    except OSError as exc:
        append_diagnostic_log("git_worktree", f"Falha ao limpar diretório vazio {parent_hash_dir}: {exc}", data_dir=data_dir)
    return {"ok": True, "removed": True, "worktree_path": str(safe_target)}


def is_path_in_session_worktree(
    target_path: str, workspace: str, session_id: str, *, data_dir: Path | str | None = None
) -> bool:
    """Retorna True se target_path estiver estritamente dentro do worktree isolado da própria sessão."""
    if not target_path or not session_id:
        return False
    try:
        safe_session = sanitize_checkpoint_segment(session_id)
    except ValueError as exc:
        append_diagnostic_log("git_worktree", f"session_id inválido em is_path_in_session_worktree: {exc}", data_dir=data_dir)
        return False
    repo_root, _ = resolve_git_repo_root(workspace, data_dir=data_dir)
    if repo_root is None:
        return False
    spec = build_worktree_spec(_compute_repo_hash(repo_root), safe_session)
    wt_root = worktrees_dir(data_dir)
    expected_wt = _validate_managed_path(wt_root / spec["rel_dir"], wt_root)
    if expected_wt is None or not expected_wt.is_dir():
        return False
    raw_target = Path(target_path)
    if not raw_target.is_absolute():
        raw_target = Path(workspace) / raw_target
    cand_abs = Path(os.path.abspath(str(raw_target)))
    cand_res = cand_abs.resolve(strict=False)
    if cand_res == expected_wt or not cand_res.is_relative_to(expected_wt) or _is_link_or_junction(cand_abs):
        return False
    for ancestor in cand_abs.parents:
        anc_res = ancestor.resolve(strict=False)
        if anc_res == expected_wt:
            return True
        if not anc_res.is_relative_to(expected_wt) or _is_link_or_junction(ancestor):
            return False
    return False
