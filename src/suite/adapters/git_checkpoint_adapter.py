# Role: adapter
"""Adaptador Git para snapshots isolados via GIT_INDEX_FILE temporário e rewind reversível."""

import os
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

from suite.adapters.plugin_data_paths import append_diagnostic_log
from suite.adapters.repo_root_adapter import find_git_toplevel_fast, has_git_marker, read_git_ref_fast
from suite.adapters.silent_subprocess_adapter import run_silent
from suite.policies.checkpoint_policy import CHECKPOINT_REF_PREFIX, build_checkpoint_ref, parse_checkpoint_ref, sanitize_checkpoint_segment

GitRunner = Callable[..., Any]
_DEFAULT_TIMEOUT = 20.0
_GIT_ID_DEFAULTS = (("GIT_AUTHOR_NAME", "Suite Checkpoint"), ("GIT_AUTHOR_EMAIL", "checkpoint@suite.local"), ("GIT_COMMITTER_NAME", "Suite Checkpoint"), ("GIT_COMMITTER_EMAIL", "checkpoint@suite.local"))


def _git_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    for key, val in _GIT_ID_DEFAULTS:
        env.setdefault(key, val)
    if extra:
        env.update(extra)
    return env


def _is_link_or_junction(path: Path) -> bool:
    is_junc = getattr(os.path, "isjunction", None)
    return path.is_symlink() or bool(is_junc is not None and is_junc(path))


def _run_git(argv: list[str], cwd: str | Path, *, env_extra: dict[str, str] | None = None, runner: GitRunner = run_silent) -> Any:
    return runner(["git", *argv], cwd=str(cwd), env=_git_env(env_extra), timeout=_DEFAULT_TIMEOUT)


def _fail(log_msg: str, err_msg: str, **extra: Any) -> dict[str, Any]:
    append_diagnostic_log("git_checkpoint", log_msg)
    return {"ok": False, "error": err_msg, **extra}


def _resolve_git_toplevel(workspace: str, *, runner: GitRunner) -> tuple[str | None, str]:
    if runner is run_silent:
        if not has_git_marker(workspace):
            return None, "Workspace fora de repositório Git."
        if (fast_root := find_git_toplevel_fast(workspace)) is not None:
            return fast_root, ""
    proc = _run_git(["rev-parse", "--show-toplevel"], workspace, runner=runner)
    if proc.returncode != 0 or not proc.stdout.strip():
        err = proc.stderr.strip() or "Workspace fora de repositório Git."
        append_diagnostic_log("git_checkpoint", f"rev-parse --show-toplevel falhou em {workspace}: {err}")
        return None, err
    return proc.stdout.strip(), ""


def _create_temp_index_path() -> Path:
    fd, tmp_name = tempfile.mkstemp(prefix="suite_git_idx_")
    os.close(fd)
    idx_path = Path(tmp_name)
    idx_path.unlink(missing_ok=True)
    return idx_path


def _cleanup_temp_index(idx_path: Path) -> None:
    for candidate in (idx_path, Path(f"{idx_path}.lock")):
        try:
            candidate.unlink(missing_ok=True)
        except OSError as exc:
            append_diagnostic_log("git_checkpoint", f"Falha ao remover índice temporário {candidate}: {exc}")


def save_checkpoint_ref(workspace: str, session_id: str, label: str, *, runner: GitRunner = run_silent) -> dict[str, Any]:
    """Grava snapshot do workspace em refs/suite-checkpoints/<sessao>/<label> sem alterar HEAD/index/stash."""
    try:
        ref_name = build_checkpoint_ref(session_id, label)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    repo_root, err = _resolve_git_toplevel(workspace, runner=runner)
    if repo_root is None:
        return {"ok": False, "skipped": True, "error": err}
    head_sha = read_git_ref_fast(repo_root, "HEAD") if runner is run_silent else None
    if head_sha is None:
        head_proc = _run_git(["rev-parse", "--verify", "HEAD"], repo_root, runner=runner)
        if head_proc.returncode != 0 or not head_proc.stdout.strip():
            msg = head_proc.stderr.strip() or "Repositório sem HEAD válido."
            return _fail(f"rev-parse HEAD falhou em {repo_root}: {msg}", msg, skipped=True)
        head_sha = head_proc.stdout.strip()

    idx_path = _create_temp_index_path()
    idx_extra = {"GIT_INDEX_FILE": str(idx_path)}
    try:
        src_idx = Path(repo_root) / ".git" / "index"
        steps: tuple[list[str], ...] = (["read-tree", "HEAD"], ["add", "-A"])
        if runner is run_silent and src_idx.is_file():
            try:
                shutil.copyfile(src_idx, idx_path)
                steps = (["add", "-A"],)
            except OSError as exc:
                append_diagnostic_log("git_checkpoint", f"Falha ao copiar índice {src_idx}; fallback read-tree HEAD: {exc}")
                _cleanup_temp_index(idx_path)
        for step in steps:
            proc = _run_git(step, repo_root, env_extra=idx_extra, runner=runner)
            if proc.returncode != 0:
                msg = proc.stderr.strip() or f"Falha em git {' '.join(step)}."
                return _fail(f"{step[0]} falhou em {repo_root}: {msg}", msg)
        tree_proc = _run_git(["write-tree"], repo_root, env_extra=idx_extra, runner=runner)
        if tree_proc.returncode != 0 or not tree_proc.stdout.strip():
            msg = tree_proc.stderr.strip() or "Falha em git write-tree."
            return _fail(f"write-tree falhou em {repo_root}: {msg}", msg)
        tree_sha = tree_proc.stdout.strip()
    finally:
        _cleanup_temp_index(idx_path)

    parsed = parse_checkpoint_ref(ref_name)
    if parsed is None:
        return {"ok": False, "error": f"Ref inválida gerada: {ref_name}"}
    commit_proc = _run_git(["commit-tree", tree_sha, "-p", head_sha, "-m", f"suite-checkpoint: {parsed['session_id']}/{parsed['label']}"], repo_root, runner=runner)
    if commit_proc.returncode != 0 or not commit_proc.stdout.strip():
        msg = commit_proc.stderr.strip() or "Falha em git commit-tree."
        return _fail(f"commit-tree falhou em {repo_root}: {msg}", msg)
    commit_sha = commit_proc.stdout.strip()
    upd_proc = _run_git(["update-ref", ref_name, commit_sha], repo_root, runner=runner)
    if upd_proc.returncode != 0:
        msg = upd_proc.stderr.strip() or "Falha em git update-ref."
        return _fail(f"update-ref {ref_name} falhou em {repo_root}: {msg}", msg)
    return {"ok": True, "ref": ref_name, "session_id": parsed["session_id"], "label": parsed["label"], "commit": commit_sha, "tree": tree_sha, "head": head_sha}


def list_checkpoint_refs(workspace: str, session_id: str | None = None, *, runner: GitRunner = run_silent) -> list[dict[str, Any]]:
    """Lista referências sob refs/suite-checkpoints/ ordenadas por data do commit."""
    safe_sess: str | None = None
    ref_scope = CHECKPOINT_REF_PREFIX.rstrip("/")
    if session_id is not None and str(session_id).strip():
        safe_sess = sanitize_checkpoint_segment(session_id)
        ref_scope = f"{CHECKPOINT_REF_PREFIX}{safe_sess}"
    repo_root, _ = _resolve_git_toplevel(workspace, runner=runner)
    if repo_root is None:
        return []
    proc = _run_git(["for-each-ref", "--sort=committerdate", "--format=%(refname)\t%(committerdate:unix)\t%(objectname)", ref_scope], repo_root, runner=runner)
    if proc.returncode != 0:
        append_diagnostic_log("git_checkpoint", f"for-each-ref falhou em {repo_root}: {proc.stderr.strip()}")
        return []
    results: list[dict[str, Any]] = []
    for raw_line in proc.stdout.splitlines():
        parts = raw_line.strip().split("\t")
        if len(parts) < 3 or (parsed := parse_checkpoint_ref(parts[0])) is None or (safe_sess is not None and parsed["session_id"] != safe_sess):
            continue
        try:
            created_ts = float(parts[1])
        except ValueError:
            append_diagnostic_log("git_checkpoint", f"Timestamp inválido em ref {parts[0]}: {parts[1]!r}")
            continue
        results.append({"ref": parts[0], "session_id": parsed["session_id"], "label": parsed["label"], "created_ts": created_ts, "commit": parts[2]})
    return results


def _has_unsafe_ancestor(root_res: Path, rel_parts: tuple[str, ...]) -> bool:
    cur = root_res
    for part in rel_parts[:-1]:
        cur = cur / part
        if _is_link_or_junction(cur):
            return True
    return False


def _remove_post_checkpoint_files(repo_root: str, safety_ref: str, target_ref: str, *, runner: GitRunner) -> None:
    diff_proc = _run_git(["-c", "core.quotepath=false", "diff-tree", "-r", "--name-only", "-z", "--diff-filter=D", safety_ref, target_ref], repo_root, runner=runner)
    if diff_proc.returncode != 0:
        append_diagnostic_log("git_checkpoint", f"diff-tree pós-checkpoint falhou em {repo_root}: {diff_proc.stderr.strip()}")
        return
    if not diff_proc.stdout:
        return
    root_res = Path(repo_root).resolve()
    for rel in diff_proc.stdout.split("\0"):
        if not rel:
            continue
        rel_path = Path(rel)
        if rel_path.is_absolute() or ".." in rel_path.parts or not rel_path.parts or rel_path.parts[0] == ".git":
            continue
        raw_cand = root_res / rel_path
        if not Path(os.path.abspath(str(raw_cand))).is_relative_to(root_res):
            continue
        if _has_unsafe_ancestor(root_res, rel_path.parts) or not raw_cand.parent.resolve(strict=False).is_relative_to(root_res):
            continue
        if raw_cand.is_symlink() or raw_cand.is_file():
            try:
                raw_cand.unlink()
            except OSError as exc:
                append_diagnostic_log("git_checkpoint", f"Falha ao remover arquivo pós-checkpoint {raw_cand}: {exc}")


def rewind_to_checkpoint_ref(
    workspace: str, ref_name: str, *, dry_run: bool = False, session_id: str | None = None, runner: GitRunner = run_silent
) -> dict[str, Any]:
    """Restaura a árvore de trabalho criando safety-pre-rewind antes (ou só prévia em dry_run)."""
    if (parsed := parse_checkpoint_ref(ref_name)) is None:
        return {"ok": False, "error": f"Ref fora de {CHECKPOINT_REF_PREFIX}: {ref_name}"}
    repo_root, err = _resolve_git_toplevel(workspace, runner=runner)
    if repo_root is None:
        return {"ok": False, "skipped": True, "error": err}
    if not (runner is run_silent and read_git_ref_fast(repo_root, ref_name)):
        verify_proc = _run_git(["rev-parse", "--verify", ref_name], repo_root, runner=runner)
        if verify_proc.returncode != 0:
            msg = verify_proc.stderr.strip() or f"Checkpoint não encontrado: {ref_name}"
            return _fail(f"rev-parse {ref_name} falhou em {repo_root}: {msg}", msg)
    try:
        target_session = sanitize_checkpoint_segment(session_id) if session_id else parsed["session_id"]
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    if dry_run:
        diff_proc = _run_git(["diff", "--stat", ref_name], repo_root, runner=runner)
        if diff_proc.returncode != 0:
            append_diagnostic_log("git_checkpoint", f"diff --stat {ref_name} falhou em {repo_root}: {diff_proc.stderr.strip()}")
        diff_stat = diff_proc.stdout.strip() if diff_proc.returncode == 0 else ""
        return {"ok": True, "dry_run": True, "ref": ref_name, "session_id": target_session, "label": parsed["label"], "diff_stat": diff_stat, "safety_ref": ""}

    safety = save_checkpoint_ref(repo_root, target_session, f"safety-pre-rewind-{int(time.time() * 1000)}", runner=runner)
    if not safety.get("ok"):
        return {"ok": False, "error": f"Falha ao criar safety-checkpoint pré-rewind: {safety.get('error', '')}"}
    idx_path = _create_temp_index_path()
    try:
        for step in (["read-tree", ref_name], ["checkout-index", "-a", "-f"]):
            proc = _run_git(step, repo_root, env_extra={"GIT_INDEX_FILE": str(idx_path)}, runner=runner)
            if proc.returncode != 0:
                msg = proc.stderr.strip() or f"Falha em git {' '.join(step)}."
                return _fail(f"{step[0]} falhou em {repo_root}: {msg}", msg, safety_ref=str(safety["ref"]))
    finally:
        _cleanup_temp_index(idx_path)
    _remove_post_checkpoint_files(repo_root, str(safety["ref"]), ref_name, runner=runner)
    return {"ok": True, "dry_run": False, "ref": ref_name, "session_id": target_session, "label": parsed["label"], "safety_ref": str(safety["ref"]), "diff_stat": ""}


def delete_checkpoint_ref(workspace: str, ref_name: str, *, runner: GitRunner = run_silent) -> dict[str, Any]:
    """Remove estritamente uma ref sob refs/suite-checkpoints/, rejeitando qualquer outro caminho."""
    if (parsed := parse_checkpoint_ref(ref_name)) is None:
        return {"ok": False, "error": f"Ref rejeitada por segurança (fora de {CHECKPOINT_REF_PREFIX}): {ref_name}"}
    repo_root, err = _resolve_git_toplevel(workspace, runner=runner)
    if repo_root is None:
        return {"ok": False, "skipped": True, "error": err}
    proc = _run_git(["update-ref", "-d", ref_name], repo_root, runner=runner)
    if proc.returncode != 0:
        msg = proc.stderr.strip() or f"Falha ao remover ref {ref_name}."
        return _fail(f"update-ref -d {ref_name} falhou em {repo_root}: {msg}", msg, ref=ref_name)
    return {"ok": True, "deleted": True, "ref": ref_name, "session_id": parsed["session_id"], "label": parsed["label"]}
