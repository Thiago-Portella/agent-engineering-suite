# Role: adapter
"""Adaptador de filesystem para resolver raízes de repositórios, worktrees e stacks."""

import logging
import os
from pathlib import Path

from suite.adapters.plugin_data_paths import append_diagnostic_log
from suite.policies.path_identity_policy import (
    compute_relative_repo_path,
    is_canonical_subpath,
    normalize_posix_path,
)

_LOGGER = logging.getLogger(__name__)


def canonicalize_fs_path(raw_path: str | Path) -> str:
    """Resolve caminho no filesystem e converte para formato canônico POSIX."""
    if not raw_path:
        return ""
    resolved = os.path.abspath(os.path.expanduser(str(raw_path)))
    return normalize_posix_path(resolved, case_fold=(os.name == "nt"))


def has_git_marker(workspace: str | Path) -> bool:
    """Verifica rapidamente em filesystem se workspace ou algum ancestral é um repositório Git."""
    if os.environ.get("GIT_DIR"):
        return True
    cur = Path(os.path.abspath(os.path.expanduser(str(workspace or "."))))
    if cur.is_file():
        cur = cur.parent
    return any((p / ".git").exists() or ((p / "HEAD").is_file() and (p / "objects").is_dir()) for p in (cur, *cur.parents))


def find_git_toplevel_fast(workspace: str | Path) -> str | None:
    """Resolve a raiz do worktree/repositório via .git em memória sem subprocesso."""
    if os.environ.get("GIT_DIR"):
        return None
    cur = Path(os.path.abspath(os.path.expanduser(str(workspace or "."))))
    if cur.is_file():
        cur = cur.parent
    for parent in (cur, *cur.parents):
        if (parent / ".git").exists():
            return str(parent)
    return None


def read_git_ref_fast(repo_root: str | Path, ref_name: str) -> str | None:
    """Lê SHA-1 de 40 hex de HEAD ou ref solta em .git/ sem subprocesso (None se packed/worktree)."""
    if os.environ.get("GIT_DIR"):
        return None
    git_dir = Path(repo_root) / ".git"
    if not git_dir.is_dir():
        return None
    target = ref_name
    if target == "HEAD":
        head_file = git_dir / "HEAD"
        if not head_file.is_file():
            return None
        raw = head_file.read_text(encoding="utf-8", errors="ignore").strip()
        if raw.startswith("ref: "):
            target = raw[5:].strip()
        elif len(raw) == 40 and all(c in "0123456789abcdefABCDEF" for c in raw):
            return raw.lower()
        else:
            return None
    if not target.startswith("refs/") or ".." in target:
        return None
    ref_file = git_dir / Path(*target.split("/"))
    if not ref_file.is_file():
        return None
    sha = ref_file.read_text(encoding="utf-8", errors="ignore").strip()
    return sha if len(sha) == 40 and all(c in "0123456789abcdefABCDEF" for c in sha) else None


def _extract_gitdir_main_root_path(git_file: Path, *, exclude_submodules: bool = False) -> Path | None:
    try:
        content = git_file.read_text(encoding="utf-8", errors="ignore")
    except OSError as exc:
        append_diagnostic_log("repo_root", f"Falha ao ler ponteiro .git {git_file}: {exc}")
        return None
    for line in content.splitlines():
        if not (stripped := line.strip()).lower().startswith("gitdir:"):
            continue
        if not (target := stripped[7:].strip()):
            return None
        gdir = Path(target) if Path(target).is_absolute() else (git_file.parent / target).resolve(strict=False)
        parts = gdir.parts
        for idx in range(len(parts) - 1, 0, -1):
            if parts[idx].lower() == ".git":
                tail = tuple(p.lower() for p in parts[idx + 1 :])
                if exclude_submodules and "modules" in tail:
                    return None
                if len(tail) >= 2 and tail[0] == "worktrees" and "modules" not in tail:
                    return Path(*parts[:idx])
        if not (cfile := gdir / "commondir").is_file():
            return None
        try:
            raw_c = cfile.read_text(encoding="utf-8", errors="ignore").strip()
        except OSError as exc:
            append_diagnostic_log("repo_root", f"Falha ao ler commondir {cfile}: {exc}")
            return None
        cpath = (Path(raw_c) if Path(raw_c).is_absolute() else (gdir / raw_c).resolve(strict=False)) if raw_c else None
        return cpath.parent if (cpath is not None and cpath.name.lower() == ".git" and len(cpath.parts) > 1) else None
    return None


def _resolve_gitdir_pointer(git_file: Path) -> str:
    root = _extract_gitdir_main_root_path(git_file)
    return canonicalize_fs_path(root) if root is not None else ""


def _extract_worktree_marker_path(marker_file: Path) -> Path | None:
    try:
        raw = marker_file.read_text(encoding="utf-8", errors="ignore").strip()
    except OSError as exc:
        append_diagnostic_log("repo_root", f"Falha ao ler .worktree_root {marker_file}: {exc}")
        return None
    if not raw:
        return None
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = (marker_file.parent / candidate).resolve(strict=False)
    return candidate


def _resolve_worktree_marker(marker_file: Path) -> str:
    candidate = _extract_worktree_marker_path(marker_file)
    return canonicalize_fs_path(candidate) if candidate is not None else ""


def _find_secondary_worktree_main_root(workspace: str | Path) -> Path | None:
    """Retorna a raiz do repositório principal quando workspace pertence a um worktree Git secundário."""
    raw = str(workspace or "").strip()
    if not raw:
        return None
    cur = os.path.abspath(os.path.expanduser(raw))
    if os.path.isfile(cur):
        cur = os.path.dirname(cur)
    while True:
        marker = os.path.join(cur, ".worktree_root")
        if os.path.isfile(marker):
            main_root = _extract_worktree_marker_path(Path(marker))
            if main_root is not None and canonicalize_fs_path(main_root) != canonicalize_fs_path(cur):
                return Path(os.path.abspath(str(main_root)))
            return None
        git_entry = os.path.join(cur, ".git")
        if os.path.exists(git_entry):
            if os.path.isdir(git_entry):
                return None
            if os.path.isfile(git_entry):
                main_root = _extract_gitdir_main_root_path(Path(git_entry), exclude_submodules=True)
                if main_root is not None and canonicalize_fs_path(main_root) != canonicalize_fs_path(cur):
                    return Path(os.path.abspath(str(main_root)))
                return None
        parent = os.path.dirname(cur)
        if parent == cur:
            return None
        cur = parent


def is_secondary_git_worktree(workspace: str | Path) -> bool:
    """Retorna True quando workspace pertence a um worktree Git secundário com raiz principal válida."""
    main_root = _find_secondary_worktree_main_root(workspace)
    return main_root is not None and main_root.is_dir()


def resolve_project_store_root(workspace: str | Path, *, prefer_canonical: bool = False) -> str:
    """Resolve a raiz do store .agents/project.{db,sql}, centralizando na raiz principal em worktrees secundários."""
    ws_abs = os.path.abspath(os.path.expanduser(str(workspace or ".")))
    main_root = _find_secondary_worktree_main_root(ws_abs)
    if main_root is not None and main_root.is_dir():
        if prefer_canonical or (main_root / ".agents" / "project.db").is_file() or (main_root / ".agents" / "project.sql").is_file():
            return str(main_root)
    return ws_abs


def resolve_repo_root(workspace_paths: list[str] | None) -> tuple[str, str]:
    """Resolve (repo_root_canon, workspace_canon) considerando .worktree_root e .git."""
    candidates = [p for p in (workspace_paths or []) if p and str(p).strip()]
    base_raw = str(candidates[0]) if candidates else os.getcwd()
    workspace_canon = canonicalize_fs_path(base_raw)
    current = Path(os.path.abspath(os.path.expanduser(base_raw)))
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
            return (_resolve_gitdir_pointer(git_entry) or canonicalize_fs_path(parent)), workspace_canon
    return workspace_canon, workspace_canon


def _detect_path_project_root(abs_path: str) -> str | None:
    """Resolve a raiz real (.git/.worktree_root ou, fora de Git, .agents/project.{db,sql}) de um caminho absoluto."""
    parents = (cur := Path(abs_path), *cur.parents)
    for parent in parents:
        if (parent / ".worktree_root").is_file():
            return resolve_repo_root([abs_path])[0]
        if (parent / ".git").exists():
            return canonicalize_fs_path(parent)
    for parent in parents:
        if (parent / ".agents" / "project.db").is_file() or (parent / ".agents" / "project.sql").is_file():
            return canonicalize_fs_path(parent)
    return None


def resolve_touched_repo_root(touched: list[str], ws_canon: str = "", repo_root: str = "") -> str | None:
    """Retorna a raiz real comum quando todos os arquivos tocados absolutos pertencem a outro repositório ou worktree."""
    roots: set[str] = set()
    for raw in touched:
        if not (text := str(raw or "").strip()):
            continue
        if not Path(text).is_absolute() or not (root := _detect_path_project_root(text)) or (ws_canon and is_canonical_subpath(ws_canon, root)):
            return None
        canon_p = canonicalize_fs_path(text)
        in_ws = (ws_canon and is_canonical_subpath(canon_p, ws_canon)) or (repo_root and is_canonical_subpath(canon_p, repo_root))
        if in_ws and not (is_secondary_git_worktree(root) and root != ws_canon and root != repo_root):
            return None
        roots.add(root)
        if len(roots) > 1:
            return None
    return next(iter(roots)) if len(roots) == 1 else None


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


def is_existing_regular_file_within_root(target_path: str | Path, repo_root: str | Path) -> bool:
    """Verifica via stat (0 bytes lidos) se target_path é arquivo regular existente em repo_root sem symlinks/junctions."""
    raw_target = str(target_path or "").strip()
    raw_root = str(repo_root or "").strip()
    if not raw_target or not raw_root:
        return False
    try:
        root_abs = Path(os.path.abspath(os.path.expanduser(raw_root)))
        root_res = root_abs.resolve(strict=True)
        if not root_res.is_dir():
            return False
        raw_cand = Path(os.path.expanduser(raw_target))
        target_raw = raw_cand if raw_cand.is_absolute() else (root_abs / raw_cand)
        target_abs = Path(os.path.abspath(str(target_raw)))
        rel_parts = target_abs.relative_to(root_abs).parts
        is_junc = getattr(os.path, "isjunction", lambda _x: False)
        cur = root_abs
        for part in rel_parts:
            cur = cur / part
            if cur.is_symlink() or bool(is_junc(cur)):
                return False
        resolved = target_raw.resolve(strict=True)
        return resolved.is_relative_to(root_res) and resolved.is_file()
    except (OSError, ValueError) as exc:
        _LOGGER.debug("Arquivo alvo fora/ausente/inválido em '%s': %s", raw_root, exc)
        return False


_NVGT_SKIP_DIRS = frozenset({".git", ".venv", "venv", ".tmp", "node_modules", "__pycache__", ".pytest_cache", ".mypy_cache"})
_NVGT_PRIORITY_DIRS = frozenset({"core", "src", "audio", "sim", "tests"})


def _has_nvgt_source_files(roots: list[Path], max_dirs: int = 128) -> bool:
    """Verifica rapidamente se há arquivos .nvgt no workspace respeitando teto de diretórios."""
    visited = 0
    for root in roots:
        if not root.is_dir():
            continue
        for _, dirnames, filenames in os.walk(root):
            visited += 1
            if any(name.lower().endswith(".nvgt") for name in filenames):
                return True
            if visited >= max_dirs:
                return False
            dirnames[:] = sorted(
                (d for d in dirnames if d not in _NVGT_SKIP_DIRS),
                key=lambda d: (0 if d.lower() in _NVGT_PRIORITY_DIRS else 1, d.lower()),
            )
    return False


def detect_workspace_stack(workspace_paths: list[str], touched_files: list[str]) -> tuple[str, Path | None]:
    """Detecta a stack predominante e se há tools/dev.py na raiz."""
    roots = [Path(ws) for ws in workspace_paths if ws]
    base_root = roots[0] if roots else None
    for fpath in touched_files:
        raw_p = Path(fpath)
        p = (base_root / raw_p if (base_root is not None and not raw_p.is_absolute()) else raw_p).resolve(strict=False)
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
        if suf == ".nvgt":
            return "nvgt", None

    if _has_nvgt_source_files(roots):
        return "nvgt", None
    return "python", None
