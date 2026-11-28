# Role: adapter
"""Adaptador de filesystem para resolver raízes de repositórios, worktrees e stacks."""

import os
from pathlib import Path

from suite.adapters.plugin_data_paths import append_diagnostic_log
from suite.policies.path_identity_policy import (
    compute_relative_repo_path,
    is_canonical_subpath,
    normalize_posix_path,
)


def canonicalize_fs_path(raw_path: str | Path) -> str:
    """Resolve caminho no filesystem e converte para formato canônico POSIX."""
    if not raw_path:
        return ""
    resolved = str(Path(raw_path).expanduser().resolve(strict=False))
    return normalize_posix_path(resolved, case_fold=(os.name == "nt"))


def _resolve_gitdir_pointer(git_file: Path) -> str:
    try:
        content = git_file.read_text(encoding="utf-8", errors="ignore")
    except OSError as exc:
        append_diagnostic_log("repo_root", f"Falha ao ler ponteiro .git {git_file}: {exc}")
        return ""
    for line in content.splitlines():
        stripped = line.strip()
        if stripped.lower().startswith("gitdir:"):
            target = stripped[7:].strip()
            gitdir_path = Path(target)
            if not gitdir_path.is_absolute():
                gitdir_path = (git_file.parent / gitdir_path).resolve(strict=False)
            parts = list(gitdir_path.parts)
            for idx in range(len(parts) - 1, -1, -1):
                if parts[idx].lower() == ".git" and idx > 0:
                    return canonicalize_fs_path(Path(*parts[:idx]))
            return canonicalize_fs_path(gitdir_path.parent)
    return ""


def _resolve_worktree_marker(marker_file: Path) -> str:
    try:
        raw = marker_file.read_text(encoding="utf-8", errors="ignore").strip()
    except OSError as exc:
        append_diagnostic_log("repo_root", f"Falha ao ler .worktree_root {marker_file}: {exc}")
        return ""
    if not raw:
        return ""
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = (marker_file.parent / candidate).resolve(strict=False)
    return canonicalize_fs_path(candidate)


def resolve_repo_root(workspace_paths: list[str] | None) -> tuple[str, str]:
    """Resolve (repo_root_canon, workspace_canon) considerando .worktree_root e .git."""
    candidates = [p for p in (workspace_paths or []) if p and str(p).strip()]
    base_raw = str(candidates[0]) if candidates else os.getcwd()
    workspace_canon = canonicalize_fs_path(base_raw)
    current = Path(base_raw).expanduser().resolve(strict=False)
    if current.is_file():
        current = current.parent

    for parent in [current, *current.parents]:
        marker = parent / ".worktree_root"
        if marker.is_file():
            root_from_marker = _resolve_worktree_marker(marker)
            if root_from_marker:
                return root_from_marker, workspace_canon
        git_entry = parent / ".git"
        if git_entry.is_dir():
            return canonicalize_fs_path(parent), workspace_canon
        if git_entry.is_file():
            root_from_git = _resolve_gitdir_pointer(git_entry)
            if root_from_git:
                return root_from_git, workspace_canon
    return workspace_canon, workspace_canon


def normalize_rel_path(file_path: str, workspace_path: str, repo_root: str) -> str:
    """Converte o caminho alvo em caminho relativo estável ao repositório."""
    if not file_path:
        return ""
    raw_p = Path(file_path)
    if not raw_p.is_absolute() and workspace_path:
        raw_p = Path(workspace_path) / raw_p
    return compute_relative_repo_path(
        canonicalize_fs_path(raw_p),
        canonicalize_fs_path(workspace_path),
        canonicalize_fs_path(repo_root),
    )


def is_artifact_path(file_path: str, artifact_dir: str) -> bool:
    """Retorna True se file_path pertence ao diretório privado de artefatos."""
    if not file_path or not artifact_dir:
        return False
    return is_canonical_subpath(canonicalize_fs_path(file_path), canonicalize_fs_path(artifact_dir))


def detect_workspace_stack(workspace_paths: list[str], touched_files: list[str]) -> tuple[str, Path | None]:
    """Detecta a stack predominante e se há tools/dev.py na raiz."""
    roots = [Path(ws) for ws in workspace_paths if ws]
    for fpath in touched_files:
        p = Path(fpath).resolve(strict=False)
        for parent in [p.parent, *p.parents]:
            if (parent / "tools" / "dev.py").is_file():
                return "python", parent / "tools" / "dev.py"
            if any((parent / m).exists() for m in ("Cargo.toml", "go.mod", "package.json", "pyproject.toml")):
                roots.insert(0, parent)
                break

    for root in roots:
        if (root / "tools" / "dev.py").is_file():
            return "python", root / "tools" / "dev.py"
        if (root / "Cargo.toml").is_file():
            return "rust", None
        if (root / "go.mod").is_file():
            return "go", None
        if list(root.glob("*.sln")) or list(root.glob("*.csproj")):
            return "dotnet", None
        if (root / "package.json").is_file():
            return "node", None
        if (root / "pyproject.toml").is_file() or (root / "requirements.txt").is_file():
            return "python", None

    for fpath in reversed(touched_files):
        suf = Path(fpath).suffix.lower()
        if suf == ".rs":
            return "rust", None
        if suf == ".go":
            return "go", None
        if suf == ".cs":
            return "dotnet", None
        if suf in {".ts", ".tsx", ".js", ".jsx"}:
            return "node", None
    return "python", None
