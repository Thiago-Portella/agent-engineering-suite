# Role: adapter
"""Configuração global do pytest com isolamento pré-import, perfil ágil Hypothesis e template Git de sessão."""

import atexit, functools, hashlib, json, os, shutil, site, sqlite3, subprocess, sys, tempfile, threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator
import pytest
from hypothesis import Phase, settings
from hypothesis.internal import scrutineer as _hyp_scrutineer
if (_user_site := site.getusersitepackages()) and (_user_site_path := Path(_user_site).resolve()) not in _hyp_scrutineer.SITE_PACKAGES_DIRS:
    _hyp_scrutineer.SITE_PACKAGES_DIRS = set(_hyp_scrutineer.SITE_PACKAGES_DIRS) | {_user_site_path}; _hyp_scrutineer.ModuleLocation.from_path.cache_clear()
ROOT_DIR = Path(__file__).resolve().parent.parent; SRC_DIR, _BOOT_ISOLATION_DIR = ROOT_DIR / "src", tempfile.mkdtemp(prefix="suite_boot_data_")
atexit.register(shutil.rmtree, _BOOT_ISOLATION_DIR, True)
os.environ.update({"SUITE_DATA_DIR": _BOOT_ISOLATION_DIR, "PLUGIN_DATA": _BOOT_ISOLATION_DIR, "PLUGIN_ROOT": str(ROOT_DIR), "SUITE_DISABLE_BG_SPAWN": "1"})
settings.register_profile("suite_clean_tree", database=None, max_examples=20, deadline=None, phases=(Phase.explicit, Phase.generate, Phase.shrink)); settings.load_profile("suite_clean_tree")
if str(SRC_DIR) not in sys.path: sys.path.insert(0, str(SRC_DIR))
@pytest.fixture(scope="session")
def template_git_repo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    cache_dir = Path(tempfile.gettempdir()) / "suite_git_template_v2"
    if (cache_dir / ".git" / "HEAD").is_file() and (cache_dir / "README.md").is_file():
        return cache_dir
    base = tmp_path_factory.mktemp("git_template_repo")
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=str(base), check=True, capture_output=True)
    cfg = base / ".git" / "config"; cfg.write_text(cfg.read_text(encoding="utf-8") + "\n[user]\n\temail = t@example.com\n\tname = Tester\n", encoding="utf-8"); (base / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(base), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(base), env={**os.environ, "GIT_AUTHOR_DATE": "2020-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2020-01-01T00:00:00Z"}, check=True, capture_output=True)
    for sub in ("hooks", "info", "logs"): shutil.rmtree(base / ".git" / sub, ignore_errors=True)
    for extra in ("description", "COMMIT_EDITMSG"): (base / ".git" / extra).unlink(missing_ok=True)
    stage = Path(tempfile.gettempdir()) / f"suite_git_tpl_stage_{os.getpid()}"
    try:
        if not (cache_dir / ".git" / "HEAD").is_file():
            shutil.rmtree(stage, ignore_errors=True); shutil.copytree(base, stage); os.replace(stage, cache_dir)
    except OSError:
        shutil.rmtree(stage, ignore_errors=True)
    return base
@pytest.fixture
def fast_git_repo(tmp_path: Path, template_git_repo: Path) -> Path:
    repo = tmp_path / "repo_ws"; repo.mkdir(parents=True, exist_ok=True); shutil.copytree(template_git_repo / ".git", repo / ".git"); shutil.copy2(template_git_repo / "README.md", repo / "README.md"); return repo
@pytest.fixture(scope="session")
def prepared_remote_pair(tmp_path_factory: pytest.TempPathFactory, template_git_repo: Path) -> tuple[Path, Path]:
    base = tmp_path_factory.mktemp("git_remote_pair"); bare, user_clone_tpl, author_wc = base / "origin.git", base / "user_clone_v1", base / "author_wc"
    shutil.copytree(template_git_repo / ".git", bare); (bare / "config").write_text((bare / "config").read_text(encoding="utf-8").replace("bare = false", "bare = true"), encoding="utf-8")
    shutil.copytree(template_git_repo, user_clone_tpl); cfg_path = user_clone_tpl / ".git" / "config"
    cfg_path.write_text(cfg_path.read_text(encoding="utf-8") + f'\n[remote "origin"]\n\turl = {bare.as_posix()}\n\tfetch = +refs/heads/*:refs/remotes/origin/*\n[branch "main"]\n\tremote = origin\n\tmerge = refs/heads/main\n', encoding="utf-8")
    shutil.copytree(user_clone_tpl, author_wc); (author_wc / "v.txt").write_text("v2\n", encoding="utf-8")
    for cmd in (["git", "add", "v.txt"], ["git", "commit", "-m", "v2"], ["git", "push", "origin", "main"]): subprocess.run(cmd, cwd=str(author_wc), check=True, capture_output=True)
    return bare, user_clone_tpl
_ISO_SEQ, _SHARED_CONN, _SHARED_CONN_DIRTY = 0, None, False
_SHARED_DATA_DIR = (Path(_BOOT_ISOLATION_DIR) / "shared_pdata").resolve(); _SHARED_DATA_DIR.mkdir(parents=True, exist_ok=True)
_SHARED_DATA_NORM, _SHARED_DB_PATH = os.path.normcase(str(_SHARED_DATA_DIR)), _SHARED_DATA_DIR / "presence_mesh.db"
_SHARED_DB_NORM, _SHARED_DB_TABLES, _SHARED_SQL_SHA, _SHARED_SHA_MEMO = os.path.normcase(str(_SHARED_DB_PATH)), [], {}, {}
def _using_shared_pdata() -> bool: return os.path.normcase(os.path.abspath(os.environ.get("PLUGIN_DATA", ""))) == _SHARED_DATA_NORM
class _PooledConnectionProxy:
    __slots__ = ("_conn",)
    def __init__(self, conn: sqlite3.Connection) -> None: self._conn = conn
    def execute(self, sql: str, *args: object, **kwargs: object):
        global _SHARED_CONN_DIRTY
        if not sql.lstrip().upper().startswith(("SELECT", "PRAGMA", "EXPLAIN")): _SHARED_CONN_DIRTY = True
        return self._conn.execute(sql, *args, **kwargs)
    def executescript(self, sql: str): global _SHARED_CONN_DIRTY; _SHARED_CONN_DIRTY = True; return self._conn.executescript(sql)
    def executemany(self, sql: str, seq: object): global _SHARED_CONN_DIRTY; _SHARED_CONN_DIRTY = True; return self._conn.executemany(sql, seq)  # type: ignore[arg-type] -- repassa iterável ao sqlite3.Connection
    def close(self) -> None:
        if self._conn.in_transaction: self._conn.execute("ROLLBACK")
    def __getattr__(self, name: str): return getattr(self._conn, name)
def _close_shared_conn() -> None:
    global _SHARED_CONN; conn, _SHARED_CONN = _SHARED_CONN, None
    if conn is not None: conn.close()
atexit.register(_close_shared_conn)
def _install_shared_presence_pool() -> None:
    from suite.adapters import repo_root_adapter as rra
    orig_resolve_root, orig_has_git, orig_find_sec, temp_stop = rra.resolve_repo_root, rra.has_git_marker, rra._find_secondary_worktree_main_root, os.path.normcase(os.path.abspath(tempfile.gettempdir()))
    extra_stops = tuple(dict.fromkeys(p for p in (temp_stop, os.path.normcase(os.path.abspath(os.getcwd()))) if p and os.path.basename(p).startswith("shard_")))
    fast_stops = tuple(dict.fromkeys((temp_stop, *extra_stops)))
    def _in_fast_stop(nc_path: str) -> str:
        for stp in fast_stops:
            if nc_path.startswith(stp): return stp
        return ""
    def _is_pytest_root(nc_path: str) -> bool:
        b = os.path.basename(nc_path)
        return b.startswith(("pytest_tmp", "pytest-of-")) or (b.startswith("pytest-") and b[7:].isdigit())
    def _fast_resolve_root(workspace_paths: list[str] | None) -> tuple[str, str]:
        if not _using_shared_pdata(): return orig_resolve_root(workspace_paths)
        abs_base = os.path.abspath(os.path.expanduser(str(cands[0]) if (cands := [p for p in (workspace_paths or []) if p and str(p).strip()]) else os.getcwd()))
        if not (stp := _in_fast_stop(os.path.normcase(abs_base))): return orig_resolve_root(workspace_paths)
        ws_canon = rra.canonicalize_fs_path(abs_base)
        cur = os.path.dirname(abs_base) if os.path.isfile(abs_base) else abs_base
        while (nc := os.path.normcase(cur)).startswith(stp) and nc != stp:
            if _is_pytest_root(nc): break
            if os.path.isfile(m := os.path.join(cur, ".worktree_root")) and (rm := rra._resolve_worktree_marker(Path(m))): return rm, ws_canon
            if os.path.exists(g := os.path.join(cur, ".git")):
                if os.path.isdir(g): return rra.canonicalize_fs_path(cur), ws_canon
                return (rra._resolve_gitdir_pointer(Path(g)) or rra.canonicalize_fs_path(cur)), ws_canon
            nxt = os.path.dirname(cur)
            if nxt == cur: break
            cur = nxt
        return ws_canon, ws_canon
    def _fast_has_git(workspace: str | Path) -> bool:
        if os.environ.get("GIT_DIR"): return True
        abs_base = os.path.abspath(os.path.expanduser(str(workspace or ".")))
        if not (stp := _in_fast_stop(os.path.normcase(abs_base))): return orig_has_git(workspace)
        cur = os.path.dirname(abs_base) if os.path.isfile(abs_base) else abs_base
        while (nc := os.path.normcase(cur)).startswith(stp) and nc != stp:
            if _is_pytest_root(nc): break
            if os.path.exists(os.path.join(cur, ".git")) or (os.path.isfile(os.path.join(cur, "HEAD")) and os.path.isdir(os.path.join(cur, "objects"))): return True
            nxt = os.path.dirname(cur)
            if nxt == cur: break
            cur = nxt
        return False
    def _fast_find_sec(workspace: str | Path) -> Path | None:
        if not _using_shared_pdata(): return orig_find_sec(workspace)
        raw = str(workspace or "").strip()
        if not raw: return None
        cur = os.path.abspath(os.path.expanduser(raw))
        if not (stp := _in_fast_stop(os.path.normcase(cur))): return orig_find_sec(workspace)
        if os.path.isfile(cur): cur = os.path.dirname(cur)
        while (nc := os.path.normcase(cur)).startswith(stp) and nc != stp:
            if _is_pytest_root(nc): break
            if os.path.isfile(m := os.path.join(cur, ".worktree_root")):
                mr = rra._extract_worktree_marker_path(Path(m))
                return Path(os.path.abspath(str(mr))) if (mr is not None and rra.canonicalize_fs_path(mr) != rra.canonicalize_fs_path(cur)) else None
            if os.path.exists(g := os.path.join(cur, ".git")):
                if os.path.isdir(g): return None
                mr = rra._extract_gitdir_main_root_path(Path(g), exclude_submodules=True) if os.path.isfile(g) else None
                return Path(os.path.abspath(str(mr))) if (mr is not None and rra.canonicalize_fs_path(mr) != rra.canonicalize_fs_path(cur)) else None
            nxt = os.path.dirname(cur)
            if nxt == cur: break
            cur = nxt
        return None
    rra.resolve_repo_root, rra.has_git_marker, rra._find_secondary_worktree_main_root = _fast_resolve_root, _fast_has_git, _fast_find_sec
    from suite.adapters import presence_store_adapter as psa, session_runtime_state_adapter as srsa, verify_command_adapter as vca
    from suite.controllers import suite_cli
    suite_cli._build_parser = functools.lru_cache(maxsize=1)(suite_cli._build_parser)  # type: ignore[assignment] -- parser CLI é estático entre parse_args nos testes
    orig_connect, orig_p_init, orig_p_mark, orig_f_ensure, orig_norm_dir, orig_is_excl, orig_trusted_py, orig_resolve = psa.PresenceStoreAdapter.connect, psa._is_presence_db_initialized, psa._mark_presence_db_initialized, srsa.SessionRuntimeStateAdapter._ensure_schema, vca._norm_dir, vca.is_in_excluded_dirs, vca._trusted_python_dirs, Path.resolve
    shared_ready, sys_norm_cache, sys_res_cache, py_dirs_cache, orig_cwd = False, {}, {}, {}, os.path.normcase(os.path.abspath(os.getcwd()))
    dyn_prefixes = tuple(os.path.normcase(os.path.abspath(str(p))) for p in (ROOT_DIR, tempfile.gettempdir(), _BOOT_ISOLATION_DIR))
    def _is_shared(db_path: Path) -> bool: return os.path.normcase(os.path.abspath(str(db_path))) == _SHARED_DB_NORM
    def _shared_ok(db_path: Path) -> bool: return shared_ready and _SHARED_CONN is not None and _is_shared(db_path) and _SHARED_DB_PATH.is_file()
    def _fast_connect(self: psa.PresenceStoreAdapter, *, init_wal: bool = False) -> sqlite3.Connection:
        global _SHARED_CONN
        if _is_shared(self.db_path):
            if _SHARED_CONN is None: _SHARED_DB_PATH.touch(exist_ok=True); _SHARED_CONN = sqlite3.connect(":memory:", timeout=5.0, isolation_level=None, check_same_thread=False); _SHARED_CONN.row_factory = sqlite3.Row; _SHARED_CONN.execute("PRAGMA foreign_keys=ON;")
            return _PooledConnectionProxy(_SHARED_CONN)  # type: ignore[return-value] -- proxy compatível com sqlite3.Connection nos testes
        return orig_connect(self, init_wal=init_wal)
    def _fast_p_mark(db_path: Path) -> None:
        nonlocal shared_ready
        if _SHARED_CONN is not None and _is_shared(db_path): shared_ready = True; return
        orig_p_mark(db_path)
    def _fast_norm_dir(path: str | Path) -> str:
        raw = str(path)
        if Path.resolve is orig_resolve and (hit := sys_norm_cache.get(raw)) is not None: return hit
        res, norm_raw = orig_norm_dir(path), os.path.normcase(os.path.abspath(raw))
        if Path.resolve is orig_resolve and (norm_raw == orig_cwd or not norm_raw.startswith(dyn_prefixes)) and len(sys_norm_cache) < 256: sys_norm_cache[raw] = res
        return res
    def _fast_is_excl(cand_path: Path, excluded: set[str], *, include_subtrees: bool = False) -> bool:
        raw = str(cand_path)
        if os.path.normcase(os.path.abspath(raw)).startswith(dyn_prefixes): return orig_is_excl(cand_path, excluded, include_subtrees=include_subtrees)
        if (vals := sys_res_cache.get(raw)) is None:
            try: res = cand_path.resolve()
            except OSError: return orig_is_excl(cand_path, excluded, include_subtrees=include_subtrees)
            vals = (vca._norm_str(cand_path), vca._norm_str(cand_path.parent), vca._norm_str(res), vca._norm_str(res.parent))
            if len(sys_res_cache) < 256: sys_res_cache[raw] = vals
        return any(d in excluded or (include_subtrees and any(d.startswith(ex if ex.endswith(os.sep) else ex + os.sep) for ex in excluded if ex)) for d in vals)
    def _fast_trusted_py() -> tuple[Path, ...]:
        if not (py_raw := vca.resolve_real_python_executable()) or os.path.normcase(os.path.abspath(py_raw)).startswith(dyn_prefixes): return orig_trusted_py()
        return py_dirs_cache[py_raw] if py_raw in py_dirs_cache else py_dirs_cache.setdefault(py_raw, orig_trusted_py())
    psa.PresenceStoreAdapter.connect, psa._mark_presence_db_initialized, vca._norm_dir, vca.is_in_excluded_dirs, vca._trusted_python_dirs = _fast_connect, _fast_p_mark, _fast_norm_dir, _fast_is_excl, _fast_trusted_py  # type: ignore[method-assign] -- aceleração isolada de testes
    psa._is_presence_db_initialized = lambda p: True if _shared_ok(p) else orig_p_init(p)
    srsa.SessionRuntimeStateAdapter._ensure_schema = lambda self: None if _shared_ok(self.store.db_path) else orig_f_ensure(self)  # type: ignore[method-assign] -- aceleração isolada do banco compartilhado de testes
_install_shared_presence_pool()
def _install_shared_sql_state_cache() -> None:
    from suite.adapters import project_db_core_adapter as pdca, project_schema_repair_adapter as psra
    orig_compute, orig_record, orig_read = psra.compute_sql_sha256, psra.record_applied_sql_sha256, psra.read_applied_sql_sha256
    orig_lock, orig_open_rw, orig_open_mem_ro, orig_open_file_ro, orig_write_sql, orig_mark_init, orig_cfg_rw = pdca._project_store_lock, pdca._open_initialized_rw, pdca._open_memory_ro, pdca._open_file_ro, pdca._write_sql_payload, pdca._mark_db_initialized, pdca._configure_rw_connection
    orig_ws_key, orig_is_div, orig_probe_sql, orig_probe_db = psra.workspace_state_key, psra.is_db_divergent_from_sql, psra._probe_sql_user_version, psra._probe_db_user_version
    tpl_project_db, tpl_bytes, v14_inos, v14_sigs, ro_cache = Path(_BOOT_ISOLATION_DIR) / "template_project_v14.db", b"", set(), {}, {}; atexit.register(lambda: [c.close() for _, c in ro_cache.values()])
    def _stat_or_none(p: Path):
        try: return p.stat()
        except OSError: return None
    def _fast_ws_key(db_path: Path) -> str: return hashlib.sha256(os.path.normcase(os.path.abspath(str(db_path.parent.parent))).encode("utf-8")).hexdigest()[:16] if _using_shared_pdata() else orig_ws_key(db_path)
    def _fast_compute(sql_path: Path) -> str:
        if not _using_shared_pdata() or (st := _stat_or_none(sql_path)) is None: return orig_compute(sql_path) if not _using_shared_pdata() else ""
        key = (str(sql_path), st.st_size, st.st_mtime_ns)
        if (hit := _SHARED_SHA_MEMO.get(key)) is not None: return hit
        cached = pdca._LAST_SQL_EXPORT.get(os.path.normcase(os.path.abspath(str(sql_path))))
        val = hashlib.sha256(cached[2].encode("utf-8")).hexdigest() if (cached is not None and cached[0] == st.st_size and cached[1] == st.st_mtime_ns) else orig_compute(sql_path)
        if len(_SHARED_SHA_MEMO) >= 512: _SHARED_SHA_MEMO.clear()
        _SHARED_SHA_MEMO[key] = val; return val
    def _fast_probe_sql(sql_path: Path) -> int | None:
        if not _using_shared_pdata() or (st := _stat_or_none(sql_path)) is None: return orig_probe_sql(sql_path)
        cached = pdca._LAST_SQL_EXPORT.get(os.path.normcase(os.path.abspath(str(sql_path))))
        return psra.parse_project_sql_versions(cached[2][:512])[1] if (cached is not None and cached[0] == st.st_size and cached[1] == st.st_mtime_ns) else orig_probe_sql(sql_path)
    def _remember_v14(db_path: Path) -> None:
        if (st := _stat_or_none(db_path)) is not None and st.st_ino:
            if len(v14_inos) >= 512: v14_inos.clear(); v14_sigs.clear()
            v14_inos.add((st.st_dev, st.st_ino)); v14_sigs[(st.st_dev, st.st_ino)] = (st.st_size, st.st_mtime_ns)
    def _fast_probe_db(db_path: Path) -> int | None:
        if _using_shared_pdata() and (st := _stat_or_none(db_path)) is not None and st.st_ino and v14_sigs.get((st.st_dev, st.st_ino)) == (st.st_size, st.st_mtime_ns): return pdca._PROJECT_DB_USER_VERSION
        ver = orig_probe_db(db_path); (_remember_v14(db_path) if ver == pdca._PROJECT_DB_USER_VERSION and _using_shared_pdata() else None); return ver
    def _fast_record(db_path: Path, sql_path: Path) -> None:
        if not _using_shared_pdata(): orig_record(db_path, sql_path); return
        if not sql_path.is_file() or not (digest := _fast_compute(sql_path)): return
        _SHARED_SQL_SHA[_fast_ws_key(db_path)] = digest; psra.clear_deferred_sql_pending(db_path)
        if (st := _stat_or_none(db_path)) is not None and (st.st_dev, st.st_ino) in v14_inos: v14_sigs[(st.st_dev, st.st_ino)] = (st.st_size, st.st_mtime_ns)
    def _fast_read(db_path: Path) -> str: return _SHARED_SQL_SHA.get(_fast_ws_key(db_path), "") if _using_shared_pdata() else orig_read(db_path)
    def _fast_is_div(db_path: Path, sql_path: Path, expected_user_version: int = 14) -> bool:
        if _using_shared_pdata() and expected_user_version == pdca._PROJECT_DB_USER_VERSION and sql_path.is_file() and (st := _stat_or_none(db_path)) is not None and (st.st_dev, st.st_ino) in v14_inos:
            applied = _fast_read(db_path)
            if not applied or applied == _fast_compute(sql_path): return False
        res = orig_is_div(db_path, sql_path, expected_user_version)
        if not res and _using_shared_pdata() and expected_user_version == pdca._PROJECT_DB_USER_VERSION and sql_path.is_file() and db_path.is_file(): _remember_v14(db_path)
        return res
    @contextmanager
    def _fast_lock(store_dir: Path) -> Iterator[None]:
        if not _using_shared_pdata():
            with orig_lock(store_dir): yield
            return
        store_dir.mkdir(parents=True, exist_ok=True); yield
    def _fast_cfg_rw(conn: sqlite3.Connection, *, init_wal: bool = False) -> sqlite3.Connection:
        orig_cfg_rw(conn, init_wal=init_wal)
        if not init_wal and _using_shared_pdata(): conn.execute("PRAGMA journal_mode = MEMORY;"); conn.execute("PRAGMA temp_store = MEMORY;")
        return conn
    def _open_mem_rw(db_path: Path) -> sqlite3.Connection:
        conn = sqlite3.connect(str(db_path))
        try: return _fast_cfg_rw(conn)
        except Exception: conn.close(); raise
    def _fast_mark_init(db_path: Path) -> None:
        if _using_shared_pdata() and (st := _stat_or_none(db_path)) is not None and (st.st_dev, st.st_ino) in v14_inos: return
        orig_mark_init(db_path)
    def _ensure_tpl() -> bytes:
        nonlocal tpl_bytes
        if not tpl_bytes:
            from suite.policies.project_schema_ddl import PROJECT_SCHEMA_SQL
            stag = hashlib.sha256(PROJECT_SCHEMA_SQL.encode("utf-8")).hexdigest()[:8]
            cache_tpl = Path(tempfile.gettempdir()) / f"suite_tpl_project_512_v{pdca._PROJECT_DB_USER_VERSION}_{stag}.db"
            if cache_tpl.is_file() and cache_tpl.stat().st_size >= 2048:
                tpl_bytes = cache_tpl.read_bytes()
            else:
                c0 = sqlite3.connect(str(tpl_project_db)); c0.execute("PRAGMA page_size = 512;"); c0.execute("VACUUM;"); c0.close()
                c = orig_open_rw(tpl_project_db); c.execute("PRAGMA journal_mode = DELETE;"); c.close(); pdca._remove_sidecars(tpl_project_db); tpl_bytes = tpl_project_db.read_bytes()
                try:
                    st_f = Path(tempfile.gettempdir()) / f"suite_tpl_proj_{os.getpid()}.db"
                    st_f.write_bytes(tpl_bytes); os.replace(st_f, cache_tpl)
                except OSError: pass
        return tpl_bytes
    def _fast_open_rw(db_path: Path) -> sqlite3.Connection:
        if (old := ro_cache.pop(os.path.normcase(os.path.abspath(str(db_path))), None)) is not None: old[1].close()
        if _using_shared_pdata() and not db_path.is_file(): db_path.parent.mkdir(parents=True, exist_ok=True); db_path.write_bytes(_ensure_tpl()); orig_mark_init(db_path); _remember_v14(db_path); return _open_mem_rw(db_path)
        if _using_shared_pdata() and (st := _stat_or_none(db_path)) is not None and (st.st_dev, st.st_ino) in v14_inos: return _open_mem_rw(db_path)
        return orig_open_rw(db_path)
    def _fast_open_file_ro(db_path: Path) -> sqlite3.Connection:
        if threading.current_thread() is not threading.main_thread() or not _using_shared_pdata() or (st := _stat_or_none(db_path)) is None or (db_path.parent / (db_path.name + "-wal")).exists(): return orig_open_file_ro(db_path)
        norm_p, sig = os.path.normcase(os.path.abspath(str(db_path))), (st.st_size, st.st_mtime_ns)
        if (hit := ro_cache.get(norm_p)) is not None and hit[0] == sig: return _PooledConnectionProxy(hit[1])  # type: ignore[return-value] -- proxy RO em memória nos testes
        try: raw = db_path.read_bytes()
        except OSError: return orig_open_file_ro(db_path)
        if len(raw) < 100 or raw[18] not in (1, 2) or raw[19] not in (1, 2): return orig_open_file_ro(db_path)
        if raw[18] == 2 or raw[19] == 2: buf = bytearray(raw); buf[18] = 1; buf[19] = 1; raw = bytes(buf)
        c = sqlite3.connect(":memory:")
        try:
            c.deserialize(raw); c.row_factory = sqlite3.Row; c.execute("PRAGMA query_only = ON;")
            if len(ro_cache) >= 32: [v[1].close() for v in ro_cache.values()]; ro_cache.clear()
            elif hit is not None: hit[1].close()
            ro_cache[norm_p] = (sig, c); return _PooledConnectionProxy(c)  # type: ignore[return-value] -- proxy RO em memória nos testes
        except (OSError, sqlite3.Error): c.close(); return orig_open_file_ro(db_path)
    def _fast_open_mem_ro(sql_path: Path | None) -> sqlite3.Connection:
        if not _using_shared_pdata(): return orig_open_mem_ro(sql_path)
        conn = sqlite3.connect(":memory:")
        try:
            conn.deserialize(_ensure_tpl()); conn.row_factory = sqlite3.Row; conn.execute("PRAGMA foreign_keys = OFF;")
            if sql_path is not None and sql_path.is_file() and (body := sql_path.read_text(encoding="utf-8")).strip(): conn.executescript(body)
            conn.execute("PRAGMA foreign_keys = ON;")
            if fk := conn.execute("PRAGMA foreign_key_check;").fetchall(): raise sqlite3.IntegrityError(f"Violações de chave estrangeira: {len(fk)}")
            conn.execute("PRAGMA query_only = ON;"); return conn
        except Exception: conn.close(); raise
    def _fast_write_sql(sql_path: Path, payload: str) -> None:
        if not _using_shared_pdata(): orig_write_sql(sql_path, payload); return
        sql_path.parent.mkdir(parents=True, exist_ok=True); sql_path.write_text(payload, encoding="utf-8", newline="\n")
    psra.workspace_state_key, psra.is_db_divergent_from_sql, psra._probe_sql_user_version, psra._probe_db_user_version, psra._open_probe_ro = _fast_ws_key, _fast_is_div, _fast_probe_sql, _fast_probe_db, _fast_open_file_ro
    psra.compute_sql_sha256, psra.record_applied_sql_sha256, psra.read_applied_sql_sha256 = _fast_compute, _fast_record, _fast_read
    pdca._configure_rw_connection, pdca.record_applied_sql_sha256, pdca.is_db_divergent_from_sql, pdca._project_store_lock, pdca._mark_db_initialized, pdca._open_initialized_rw, pdca._open_file_ro, pdca._open_memory_ro, pdca._write_sql_payload = _fast_cfg_rw, _fast_record, _fast_is_div, _fast_lock, _fast_mark_init, _fast_open_rw, _fast_open_file_ro, _fast_open_mem_ro, _fast_write_sql
    from suite.adapters import workspace_session_adapter as wsa; from suite.services import workspace_doctor_service as wds
    orig_check, orig_write_manifest = wsa.check_presence_db_integrity, wsa.write_session_manifest
    wsa.check_presence_db_integrity = wds.check_presence_db_integrity = lambda: {"exists": True, "ok": True, "path": str(_SHARED_DB_PATH), "integrity": "ok", "foreign_key_errors": 0, "error": ""} if (_SHARED_CONN is not None and os.path.normcase(os.path.abspath(str(wsa.presence_db_path()))) == _SHARED_DB_NORM) else orig_check()
    def _fast_write_manifest(workspace: str, session_id: str, manifest: dict[str, object]) -> Path:
        if not _using_shared_pdata(): return orig_write_manifest(workspace, session_id, manifest)
        sdir = wsa._resolve_session_dir(workspace, session_id); sdir.mkdir(parents=True, exist_ok=True); target = wsa._assert_safe_within(sdir / ".manifest.json", sdir, ".manifest.json"); target.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"); return target
    wsa.write_session_manifest = wds.write_session_manifest = _fast_write_manifest
_install_shared_sql_state_cache()
from suite.adapters.project_schema_repair_adapter import _SYNC_CHECK_CACHE as _PSRA_SYNC_CACHE
_BASE_ENV = (("SUITE_DATA_DIR", str(_SHARED_DATA_DIR)), ("PLUGIN_DATA", str(_SHARED_DATA_DIR)), ("PLUGIN_ROOT", str(ROOT_DIR)), ("SUITE_DISABLE_BG_SPAWN", "1"))
def _reset_shared_plugin_data() -> None:
    global _SHARED_DB_TABLES, _SHARED_CONN_DIRTY; _SHARED_SQL_SHA.clear(); _PSRA_SYNC_CACHE.clear()
    for entry in os.scandir(_SHARED_DATA_DIR):
        if entry.name not in {"presence_mesh.db", "presence_mesh.db-wal", "presence_mesh.db-shm"}: p = Path(entry.path); shutil.rmtree(p, ignore_errors=True) if entry.is_dir() else p.unlink(missing_ok=True)
    if _SHARED_CONN is not None and _SHARED_CONN_DIRTY:
        if _SHARED_CONN.in_transaction: _SHARED_CONN.execute("ROLLBACK")
        if not _SHARED_DB_TABLES: _SHARED_DB_TABLES = [str(r[0]) for r in _SHARED_CONN.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%';").fetchall()]
        _SHARED_CONN.execute("BEGIN IMMEDIATE")
        try:
            for tbl in _SHARED_DB_TABLES: _SHARED_CONN.execute(f'DELETE FROM "{tbl}";')
            _SHARED_CONN.execute("COMMIT")
        except Exception: _SHARED_CONN.execute("ROLLBACK"); raise
        _SHARED_CONN_DIRTY = False
@pytest.fixture(autouse=True)
def isolated_plugin_data(request: pytest.FixtureRequest) -> Path:
    global _ISO_SEQ
    if "isolated_plugin_data" in set(getattr(getattr(request.node, "_fixtureinfo", None), "argnames", ())):
        _ISO_SEQ += 1; data_dir = Path(_BOOT_ISOLATION_DIR) / f"t_{_ISO_SEQ}"; data_dir.mkdir(parents=True, exist_ok=True)
        for k, v in (("SUITE_DATA_DIR", str(data_dir)), ("PLUGIN_DATA", str(data_dir)), ("PLUGIN_ROOT", str(ROOT_DIR)), ("SUITE_DISABLE_BG_SPAWN", "1")): os.environ[k] = v
        return data_dir
    _reset_shared_plugin_data(); os.environ.update(_BASE_ENV); return _SHARED_DATA_DIR
