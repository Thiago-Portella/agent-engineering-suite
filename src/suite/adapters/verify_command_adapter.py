# Role: adapter
"""Adaptador que resolve e normaliza comandos de project_meta (verify_cmd, static_check_cmd, smoke_cmd)."""

from __future__ import annotations

import inspect, os, re, shlex, shutil, sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any

from suite.adapters.plugin_data_paths import append_diagnostic_log
from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter, SchemaDowngradeError
from suite.adapters.repo_root_adapter import is_secondary_git_worktree, resolve_project_store_root
from suite.adapters.silent_subprocess_adapter import resolve_real_python_executable
from suite.policies.smoke_execution_policy import validate_smoke_cmd_tokens
from suite.policies.verify_command_policy import validate_static_cmd_tokens, validate_verify_cmd_tokens

_ORIG_SHUTIL_WHICH = shutil.which
_PYTHON_NAMES = frozenset({"python", "python3", "py"})
_PY_SIBLING_TOOLS = frozenset({"ruff", "mypy", "pyright", "pytest"})
_WIN_NODE_CMD_NAMES = frozenset({"npm", "npx", "pnpm", "yarn", "eslint", "tsc"})
_WIN_DEFAULT_PATHEXT = (".exe", ".cmd", ".bat", ".com")
_TRUSTED_NODE_BINS = frozenset({"tsc", "eslint"})
_FILE_ATTRIBUTE_REPARSE_POINT = 0x0400
_PYVENV_CFG_MAX_BYTES = 8192
_VENV_ROOT_NAMES, _VENV_BIN_DIRS = (".venv", "venv"), ("Scripts", "bin")
_VENV_PY_NAMES_NT, _VENV_PY_NAMES_POSIX = frozenset({"python.exe"}), frozenset({"python", "python3"})

def is_shutil_which_patched() -> bool:
    """Indica se shutil.which foi substituído em runtime (ex.: monkeypatch de teste)."""
    return shutil.which is not _ORIG_SHUTIL_WHICH

def find_python_sibling_tool(tool_name: str) -> str | None:
    """Resolve executável irmão do Python gerenciado (py_dir, Scripts/ ou bin/)."""
    base = tool_name.strip().lower().removesuffix(".exe")
    py_path = Path(resolve_real_python_executable())
    if not base or not py_path.is_file(): return None
    py_dir = py_path.parent
    cands = (f"{base}.exe", f"{base}.cmd", base) if os.name == "nt" else (base,)
    for base_dir in (py_dir, py_dir / "Scripts", py_dir / "bin"):
        if base_dir.is_dir():
            for cand_name in cands:
                if (cand := base_dir / cand_name).is_file(): return str(cand)
    return None

def split_command_tokens(raw_cmd: str) -> list[str]:
    """Tokeniza comando sem shell preservando argumentos entre aspas no Windows e POSIX."""
    tokens = shlex.split(raw_cmd, posix=(os.name != "nt"))
    if os.name == "nt":
        # No Windows com posix=False, shlex preserva aspas externas nos argumentos.
        return [t[1:-1] if len(t) >= 2 and t[0] == t[-1] and t[0] in {'"', "'"} else t for t in tokens]
    return tokens

def _norm_str(path: str | Path) -> str:
    norm = os.path.normcase(os.path.normpath(os.path.abspath(str(path))))
    return norm.casefold() if os.name == "nt" else norm
def _norm_dir(path: str | Path) -> str:
    try: return _norm_str(Path(path).resolve())
    except OSError as exc: append_diagnostic_log("verify_command", f"Falha ao normalizar diretório '{path}': {exc}"); return _norm_str(path)

def excluded_dir_set(extra_exclude_dirs: tuple[Path, ...] = ()) -> set[str]:
    dirs: list[str | Path] = []
    try: dirs.append(os.getcwd())
    except OSError as exc: append_diagnostic_log("verify_command", f"Falha ao resolver CWD para PATH limpo: {exc}")
    dirs.extend(d for d in extra_exclude_dirs if d is not None and str(d).strip())
    return {v for item in dirs for v in (_norm_dir(item), _norm_str(item))}

def _trusted_python_dirs() -> tuple[Path, ...]:
    """Diretórios confiáveis do Python gerenciado (pai do executável, destino resolvido e Scripts/bin)."""
    py_raw = resolve_real_python_executable()
    if not py_raw or not Path(py_raw).is_absolute(): return ()
    py_p, bases, out, seen = Path(py_raw), [], [], set()
    for fn in (lambda: py_p.parent.resolve(), lambda: py_p.resolve().parent):
        try: bases.append(fn())
        except OSError as exc: append_diagnostic_log("verify_command", f"Falha ao validar Python confiável '{py_raw}': {exc}")
    for base in bases:
        for cand in (base, *(base / s for s in ("Scripts", "bin") if (base / s).is_dir())):
            try: res = cand if cand is base else cand.resolve()
            except OSError as exc: append_diagnostic_log("verify_command", f"Falha ao validar subpasta Python '{cand}': {exc}"); continue
            if (key := _norm_str(res)) not in seen: seen.add(key); out.append(res)
    return tuple(out)
def _is_trusted_py_path(cand: Path, trusted_norm: set[str], *, as_file: bool = False) -> bool:
    if not trusted_norm: return False
    try: res = cand.resolve()
    except OSError as exc: append_diagnostic_log("verify_command", f"Falha ao validar origem Python de '{cand}': {exc}"); return False
    return _norm_str(res.parent if as_file else res) in trusted_norm

def is_in_excluded_dirs(cand_path: Path, excluded: set[str], *, include_subtrees: bool = False) -> bool:
    """Retorna True se cand_path (ou destino resolvido) residir em excluded; fail-closed em OSError."""
    def _hit(d: str) -> bool:
        return d in excluded or (include_subtrees and any(d.startswith(ex if ex.endswith(os.sep) else ex + os.sep) for ex in excluded if ex))
    if _hit(_norm_str(cand_path)) or _hit(_norm_str(cand_path.parent)): return True
    try: res = cand_path.resolve()
    except OSError as exc: append_diagnostic_log("verify_command", f"Falha ao validar origem de '{cand_path}': {exc}"); return True
    return _hit(_norm_str(res)) or _hit(_norm_str(res.parent))

def _build_clean_search_dirs(excluded: set[str], trusted_norm: set[str] | None = None) -> list[str]:
    """Monta diretórios absolutos do PATH fora de subárvores excluídas (preservando Python gerenciado)."""
    trusted = {_norm_str(d) for d in _trusted_python_dirs()} if trusted_norm is None else trusted_norm
    return [e for r in os.environ.get("PATH", "").split(os.pathsep) if (e := r.strip().strip('"').strip()) and (p := Path(e)).is_absolute() and (not is_in_excluded_dirs(p, excluded, include_subtrees=True) or _is_trusted_py_path(p, trusted))]

def sanitize_env_path(ws_root: Path, *, extra_dirs: tuple[Path, ...] = (), prepend_dirs: tuple[str, ...] = ()) -> str:
    """Retorna PATH sanitizado com prepend_dirs e entradas absolutas fora de CWD/ws_root/extra_dirs."""
    out, seen = [], set()
    for raw in (*prepend_dirs, *_build_clean_search_dirs(excluded_dir_set((ws_root, *extra_dirs)))):
        if (clean := str(raw).strip().strip('"').strip()) and (key := _norm_str(clean)) not in seen: seen.add(key); out.append(clean)
    return os.pathsep.join(out)

def _discarded_path_dirs(ws_root: Path, extra_dirs: tuple[Path, ...], excluded: set[str], trusted: set[str]) -> tuple[Path, ...]:
    bases, out = [], []
    try: bases.append(Path.cwd())
    except OSError as exc: append_diagnostic_log("verify_command", f"Falha ao obter CWD para PATH descartado: {exc}")
    bases.extend(d for d in (ws_root, *extra_dirs) if d is not None and str(d).strip())
    for raw in os.environ.get("PATH", "").split(os.pathsep):
        if not (entry := raw.strip().strip('"').strip()): continue
        p = Path(entry)
        if not p.is_absolute(): out.extend(b / p for b in bases)
        elif is_in_excluded_dirs(p, excluded, include_subtrees=True) and not _is_trusted_py_path(p, trusted): out.append(p)
    return tuple(out)
def _which_accepts_path(fn: Any) -> bool:
    try: params = inspect.signature(fn).parameters
    except (TypeError, ValueError): return True
    return "path" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())

def which_without_cwd(tool_name: str, extra_exclude_dirs: tuple[Path, ...] = ()) -> str | None:
    """Resolve ferramenta via shutil.which usando PATH absoluto sem subárvores de CWD/extra_exclude_dirs."""
    name = (tool_name or "").strip()
    if not name or any(sep in name for sep in ("/", "\\", ":")): return None
    excluded, trusted = excluded_dir_set(extra_exclude_dirs), {_norm_str(d) for d in _trusted_python_dirs()}
    clean_dirs = _build_clean_search_dirs(excluded, trusted)
    clean_path = os.pathsep.join(clean_dirs)
    if is_shutil_which_patched():
        return shutil.which(name, path=clean_path) if _which_accepts_path(shutil.which) else shutil.which(name)
    def _allowed(cand_str: str | None) -> bool:
        if not cand_str or not (cp := Path(cand_str)).is_absolute(): return False
        return not is_in_excluded_dirs(cp, excluded, include_subtrees=True) or _is_trusted_py_path(cp, trusted, as_file=True)
    found = shutil.which(name, path=clean_path) if clean_path else None
    if not found: return None
    if _allowed(found): return found
    # No Windows, shutil.which injeta os.curdir mesmo com path explícito; rebusca qualificada ignora CWD/excluídos.
    for entry in clean_dirs:
        if _allowed(cand := shutil.which(os.path.join(os.path.abspath(entry), name))): return cand
    return None

def has_cwd_or_root_decoy(head: str, extra_dirs: tuple[Path, ...] = ()) -> bool:
    """Retorna True se head (nome nu) tiver arquivo/executável homônimo em Path.cwd() ou extra_dirs."""
    raw = (head or "").strip()
    if not raw or raw in {".", ".."} or Path(raw).is_absolute() or any(sep in raw for sep in ("/", "\\", ":")): return False
    raw_base = raw.rstrip(". ") if os.name == "nt" else raw
    cand_names = [raw] if (not raw_base or raw_base == raw) else [raw, raw_base]
    if os.name == "nt" and raw_base:
        exts = [e.strip().lower() for e in os.environ.get("PATHEXT", "").split(os.pathsep) if e.strip().startswith(".")]
        exts.extend(ext for ext in _WIN_DEFAULT_PATHEXT if ext not in exts)
        cand_names.extend(f"{raw_base}{ext}" for ext in dict.fromkeys(exts))
    search_dirs: list[Path] = []
    try: search_dirs.append(Path.cwd())
    except OSError as exc: append_diagnostic_log("verify_command", f"Falha ao obter CWD para detecção de decoy '{raw}': {exc}")
    search_dirs.extend(Path(d) for d in extra_dirs if d is not None and str(d).strip())
    for base_dir in search_dirs:
        for name in cand_names:
            try:
                if (base_dir / name).is_file(): return True
            except OSError as exc: append_diagnostic_log("verify_command", f"Falha ao inspecionar decoy '{base_dir / name}': {exc}")
    return False

def _is_symlink_or_reparse(path: Path) -> bool:
    """Retorna True se path for symlink ou reparse point/junction (fail-closed em OSError)."""
    try:
        if path.is_symlink(): return True
        st = os.lstat(path)
    except OSError as exc:
        append_diagnostic_log("verify_command", f"Falha ao inspecionar symlink/reparse '{path}': {exc}")
        return True
    return bool(getattr(st, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT)

def _read_valid_pyvenv_home(venv_root: Path) -> tuple[bool, Path | None]:
    """Valida pyvenv.cfg PEP 405 e extrai diretório home absoluto não-UNC/não-symlink quando válido."""
    cfg = venv_root / "pyvenv.cfg"
    if not cfg.is_file() or _is_symlink_or_reparse(cfg): return False, None
    try:
        with cfg.open("rb") as fh: raw = fh.read(_PYVENV_CFG_MAX_BYTES + 1)
    except OSError as exc: append_diagnostic_log("verify_command", f"Falha ao ler pyvenv.cfg '{cfg}': {exc}"); return False, None
    if not raw or len(raw) > _PYVENV_CFG_MAX_BYTES: return False, None
    has_meta, home_raw = False, ""
    for line in raw.decode("utf-8", errors="ignore").splitlines():
        if "=" not in line: continue
        k, v = (part.strip() for part in line.split("=", 1))
        if k.lower() in {"home", "version"} and v: has_meta = True
        if k.lower() == "home" and v and not home_raw: home_raw = v
    if not has_meta: return False, None
    home_dir: Path | None = None
    if home_raw and not home_raw.startswith(("\\\\", "//")):
        try:
            cand = Path(home_raw)
            if cand.is_absolute() and cand.is_dir() and not _is_symlink_or_reparse(cand): home_dir = cand
        except OSError as exc: append_diagnostic_log("verify_command", f"Falha ao validar home em '{cfg}': {exc}")
    return True, home_dir

def _has_valid_pyvenv_cfg(venv_root: Path) -> bool:
    return _read_valid_pyvenv_home(venv_root)[0]

def _is_valid_external_python_target(target: Path, ws_res: Path, pyvenv_home: Path | None) -> bool:
    """Valida alvo externo de symlink .venv: não-UNC, arquivo regular, python canônico e origem confiável."""
    if str(target).startswith(("\\\\", "//")) or not target.is_file(): return False
    pat = r"python(?:3(?:\.\d+)*)?\.exe" if os.name == "nt" else r"python(?:3(?:\.\d+)*)?"
    if not re.fullmatch(pat, target.name.lower() if os.name == "nt" else target.name): return False
    if any(target.is_relative_to(d) for d in _trusted_python_dirs()): return True
    if pyvenv_home is None: return False
    try: home_res = pyvenv_home.resolve()
    except OSError as exc: append_diagnostic_log("verify_command", f"Falha ao resolver pyvenv_home '{pyvenv_home}': {exc}"); return False
    return not home_res.is_relative_to(ws_res) and target.is_relative_to(home_res)

def is_trusted_project_venv_python(exe_path: Path, ws_root: Path) -> bool:
    """Valida interpretador Python canônico de .venv/venv PEP-405 contido em ws_root."""
    if not exe_path.is_absolute() or ".." in exe_path.parts or not exe_path.is_file(): return False
    allowed_names = _VENV_PY_NAMES_NT if os.name == "nt" else _VENV_PY_NAMES_POSIX
    exe_name = exe_path.name.lower() if os.name == "nt" else exe_path.name
    if exe_name not in allowed_names: return False
    try:
        ws_res, bin_raw, venv_raw = ws_root.resolve(), exe_path.parent, exe_path.parent.parent
        if _is_symlink_or_reparse(venv_raw) or _is_symlink_or_reparse(bin_raw): return False
        bin_raw_res, venv_raw_res = bin_raw.resolve(), venv_raw.resolve()
        matched = next(
            ((ws_res / v, ws_res / v / b) for v in _VENV_ROOT_NAMES for b in _VENV_BIN_DIRS
             if _norm_str(bin_raw_res) == _norm_str(ws_res / v / b) and _norm_str(venv_raw_res) == _norm_str(ws_res / v)),
            None,
        )
        if matched is None: return False
        venv_dir, bin_path = matched
        if _is_symlink_or_reparse(venv_dir) or _is_symlink_or_reparse(bin_path): return False
        if not bin_path.resolve().is_relative_to(ws_res): return False
        cfg_ok, pyvenv_home = _read_valid_pyvenv_home(venv_dir)
        if not cfg_ok: return False
        if _is_symlink_or_reparse(exe_path):
            target = exe_path.resolve(strict=True)
            if target.is_relative_to(ws_res):
                t_name = target.name.lower() if os.name == "nt" else target.name
                return target.is_file() and _norm_str(target.parent) == _norm_str(bin_path) and t_name in allowed_names
            return _is_valid_external_python_target(target, ws_res, pyvenv_home)
        return True
    except OSError as exc:
        append_diagnostic_log("verify_command", f"Falha ao validar Python .venv '{exe_path}': {exc}")
        return False

def _venv_search_roots(ws_res: Path) -> tuple[Path, ...]:
    """Retorna ws_res e, em worktree Git secundário, a raiz do repositório principal."""
    if not is_secondary_git_worktree(ws_res): return (ws_res,)
    main_res = Path(resolve_project_store_root(ws_res, prefer_canonical=True)).resolve()
    return (ws_res, main_res) if main_res != ws_res else (ws_res,)

def is_trusted_workspace_venv_python(exe_path: Path, ws_root: Path) -> bool:
    """Valida Python PEP-405 confiável em .venv/venv do workspace (ou repo principal em worktree)."""
    try: roots = _venv_search_roots(Path(ws_root).resolve())
    except OSError as exc: append_diagnostic_log("verify_command", f"Falha ao resolver ws_root '{ws_root}' para .venv: {exc}"); roots = ()
    return any(is_trusted_project_venv_python(exe_path, root) for root in roots)

def resolve_project_venv_python(ws_root: Path) -> str | None:
    """Resolve o primeiro interpretador Python PEP-405 confiável em .venv ou venv do projeto."""
    try: roots = _venv_search_roots(Path(ws_root).resolve())
    except OSError as exc: append_diagnostic_log("verify_command", f"Falha ao resolver ws_root '{ws_root}' para .venv: {exc}"); return None
    rel_cands = (("Scripts", "python.exe"),) if os.name == "nt" else (("bin", "python"), ("bin", "python3"))
    for root in roots:
        for venv_name in _VENV_ROOT_NAMES:
            for bin_dir, exe_name in rel_cands:
                if is_trusted_project_venv_python(cand := root / venv_name / bin_dir / exe_name, root): return str(cand)
    return None

def _is_trusted_abs_exe(exe_path: Path, ws_root: Path, *, allow_node_bin: bool, allow_project_venv: bool = False) -> bool:
    """Libera somente o Python confiável (symlink e destino), .venv PEP-405 opcional e node_modules/.bin contido."""
    if allow_project_venv and is_trusted_workspace_venv_python(exe_path, ws_root): return True
    try: exe_res = exe_path.resolve()
    except OSError as exc: append_diagnostic_log("verify_command", f"Falha ao resolver executável '{exe_path}': {exc}"); return False
    if any(exe_res.is_relative_to(d) for d in _trusted_python_dirs()): return True
    low_name = exe_path.name.lower()
    node_name = low_name[:-4] if low_name.endswith((".cmd", ".exe")) else low_name
    if allow_node_bin and node_name in _TRUSTED_NODE_BINS:
        try:
            node_mod, node_bin = (ws_root / "node_modules").resolve(), (ws_root / "node_modules" / ".bin").resolve()
            return exe_path.parent.resolve() == node_bin and exe_res.is_relative_to(node_mod) and node_mod.is_relative_to(ws_root.resolve())
        except OSError as exc: append_diagnostic_log("verify_command", f"Falha ao validar node_modules/.bin em '{ws_root}': {exc}")
    return False

def guard_executable_not_in_workspace(
    exe: str, ws_root: Path, *, extra_dirs: tuple[Path, ...] = (), allow_node_bin: bool = False, allow_project_venv: bool = False,
) -> str | None:
    """Bloqueia fail-closed executável relativo, decoy local ou binário em subárvore de ws_root/CWD/extra_dirs."""
    raw = (exe or "").strip()
    if not raw: return "Executável bloqueado: comando vazio."
    exe_path, excluded = Path(raw), excluded_dir_set((ws_root, *extra_dirs))
    if not exe_path.is_absolute():
        if any(sep in raw for sep in ("/", "\\", ":")) or raw in {".", ".."}:
            return f"Executável bloqueado: caminho relativo não permitido ('{raw}')."
        trusted = {_norm_str(d) for d in _trusted_python_dirs()}
        decoy_dirs = (ws_root, *extra_dirs, *_discarded_path_dirs(ws_root, extra_dirs, excluded, trusted))
        if has_cwd_or_root_decoy(raw, decoy_dirs):
            return f"Executável bloqueado: decoy local em workspace/CWD para '{raw}' sem binário confiável no PATH."
        return None
    if not is_in_excluded_dirs(exe_path, excluded, include_subtrees=True): return None
    if _is_trusted_abs_exe(exe_path, ws_root, allow_node_bin=allow_node_bin, allow_project_venv=allow_project_venv): return None
    return f"Executável bloqueado: binário absoluto em workspace/CWD não permitido ('{raw}')."

def _normalize_executable(argv: list[str], ws_root: Path | None = None, *, prefer_project_venv: bool = False) -> list[str]:
    """Normaliza executáveis (Python real, ferramentas .venv, wrappers .cmd e qualquer executável relativo nu)."""
    if not argv: return argv
    normalized, head = list(argv), argv[0]
    head_path = Path(head)
    if head_path.is_absolute() and head_path.is_file(): return normalized
    head_low = (head.rstrip(". ") if os.name == "nt" else head).lower()
    head_base = head_low[:-4] if head_low.endswith(".exe") else head_low
    is_bare = not head_path.is_absolute() and not any(sep in head for sep in ("/", "\\", ":"))
    extra_excl = (ws_root,) if ws_root is not None else ()
    if head_base in _PYTHON_NAMES: normalized[0] = (resolve_project_venv_python(ws_root) if (prefer_project_venv and ws_root is not None) else None) or resolve_real_python_executable()
    elif head_base in _PY_SIBLING_TOOLS:
        if found := ((None if is_shutil_which_patched() else find_python_sibling_tool(head_base)) or which_without_cwd(head_base, extra_exclude_dirs=extra_excl)):
            normalized[0] = found
    elif os.name == "nt" and head_low in _WIN_NODE_CMD_NAMES and not head_low.endswith(".cmd"):
        found = which_without_cwd(head, extra_exclude_dirs=extra_excl) if is_shutil_which_patched() else (which_without_cwd(f"{head}.cmd", extra_exclude_dirs=extra_excl) or which_without_cwd(head, extra_exclude_dirs=extra_excl))
        normalized[0] = found or f"{head}.cmd"
    elif is_bare and (found := which_without_cwd(head, extra_exclude_dirs=extra_excl)):
        normalized[0] = found
    return normalized

def resolve_project_meta_command(
    ws_root: Path, key: str, *, validator: Callable[[list[str]], tuple[bool, str]] = validate_verify_cmd_tokens,
    normalize_executable: bool = True, prefer_project_venv: bool = False,
) -> tuple[list[str] | None, str | None]:
    """Lê chave em project_meta (RO), valida tokens e opcionalmente normaliza o executável sem shell=True."""
    root = Path(ws_root).resolve()
    if not ProjectDbCoreAdapter.has_project_store(root): return None, None
    raw_cmd = ""
    try:
        with closing(ProjectDbCoreAdapter.connect_ro(root)) as conn:
            row = conn.execute("SELECT value FROM project_meta WHERE key = ?;", (key,)).fetchone()
            if row is not None and row[0] is not None: raw_cmd = str(row[0]).strip()
    except (sqlite3.Error, SchemaDowngradeError) as exc: return None, f"Falha ao ler project_meta.{key}: {exc}"
    if not raw_cmd: return None, None
    try: tokens = split_command_tokens(raw_cmd)
    except ValueError as exc: return None, f"{key} inválido (erro de aspas/sintaxe): {exc}"
    ok, reason = validator(tokens)
    if not ok: return None, reason
    return (_normalize_executable(tokens, ws_root=root, prefer_project_venv=prefer_project_venv) if normalize_executable else tokens), None
def resolve_project_verify_command(ws_root: Path) -> tuple[list[str] | None, str | None]:
    return resolve_project_meta_command(ws_root, "verify_cmd", validator=validate_verify_cmd_tokens, normalize_executable=True, prefer_project_venv=True)
def resolve_project_static_command(ws_root: Path) -> tuple[list[str] | None, str | None]:
    return resolve_project_meta_command(ws_root, "static_check_cmd", validator=validate_static_cmd_tokens, normalize_executable=False)
def resolve_project_smoke_command(ws_root: Path) -> tuple[list[str] | None, str | None]:
    return resolve_project_meta_command(ws_root, "smoke_cmd", validator=validate_smoke_cmd_tokens, normalize_executable=False)
