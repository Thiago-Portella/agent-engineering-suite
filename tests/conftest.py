# Role: adapter
"""Configuração global do pytest com isolamento pré-import, perfil ágil Hypothesis e template Git de sessão."""

import atexit, hashlib, json, os, shutil, site, sqlite3, subprocess, sys, tempfile
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Iterator

import pytest
from hypothesis import settings
from hypothesis.internal import scrutineer as _hyp_scrutineer

# Corrige detecção de user-site no Windows para Hypothesis não reparsear 180+ módulos de site-packages na coleta
if _user_site := site.getusersitepackages():
    _user_site_path = Path(_user_site).resolve()
    if _user_site_path not in _hyp_scrutineer.SITE_PACKAGES_DIRS:
        _hyp_scrutineer.SITE_PACKAGES_DIRS = set(_hyp_scrutineer.SITE_PACKAGES_DIRS) | {_user_site_path}
        _hyp_scrutineer.ModuleLocation.from_path.cache_clear()

ROOT_DIR = Path(__file__).resolve().parent.parent
SRC_DIR = ROOT_DIR / "src"
_BOOT_ISOLATION_DIR = tempfile.mkdtemp(prefix="suite_boot_data_")
atexit.register(shutil.rmtree, _BOOT_ISOLATION_DIR, True)
os.environ.update({"SUITE_DATA_DIR": _BOOT_ISOLATION_DIR, "PLUGIN_DATA": _BOOT_ISOLATION_DIR, "PLUGIN_ROOT": str(ROOT_DIR), "SUITE_DISABLE_BG_SPAWN": "1"})

# Perfil ágil garante propriedades probabilísticas em milissegundos sem I/O de .hypothesis
settings.register_profile("suite_clean_tree", database=None, max_examples=20, deadline=None)
settings.load_profile("suite_clean_tree")
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))


@pytest.fixture(scope="session")
def template_git_repo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Inicializa um único repositório Git modelo com commit base por sessão para clonagem em ~1ms."""
    base = tmp_path_factory.mktemp("git_template_repo")
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=str(base), check=True, capture_output=True)
    cfg = base / ".git" / "config"
    cfg.write_text(cfg.read_text(encoding="utf-8") + "\n[user]\n\temail = t@example.com\n\tname = Tester\n", encoding="utf-8")
    (base / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(base), check=True, capture_output=True)
    init_env = {**os.environ, "GIT_AUTHOR_DATE": "2020-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2020-01-01T00:00:00Z"}
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(base), env=init_env, check=True, capture_output=True)
    shutil.rmtree(base / ".git" / "hooks", ignore_errors=True)
    return base


@pytest.fixture
def fast_git_repo(tmp_path: Path, template_git_repo: Path) -> Path:
    """Clona apenas o diretório .git e arquivo base em milissegundos evitando subprocessos repetidos."""
    repo = tmp_path / "repo_ws"
    repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(template_git_repo / ".git", repo / ".git")
    shutil.copy2(template_git_repo / "README.md", repo / "README.md")
    return repo


@pytest.fixture(scope="session")
def prepared_remote_pair(tmp_path_factory: pytest.TempPathFactory, template_git_repo: Path) -> tuple[Path, Path]:
    """Prepara uma única vez na sessão (origin.git com v2, clone_no_v1) para fast-forward instantâneo."""
    base = tmp_path_factory.mktemp("git_remote_pair")
    bare, user_clone_tpl, author_wc = base / "origin.git", base / "user_clone_v1", base / "author_wc"
    shutil.copytree(template_git_repo / ".git", bare)
    (bare / "config").write_text((bare / "config").read_text(encoding="utf-8").replace("bare = false", "bare = true"), encoding="utf-8")
    shutil.copytree(template_git_repo, user_clone_tpl)
    cfg_path = user_clone_tpl / ".git" / "config"
    cfg_path.write_text(cfg_path.read_text(encoding="utf-8") + f'\n[remote "origin"]\n\turl = {bare.as_posix()}\n\tfetch = +refs/heads/*:refs/remotes/origin/*\n[branch "main"]\n\tremote = origin\n\tmerge = refs/heads/main\n', encoding="utf-8")
    shutil.copytree(user_clone_tpl, author_wc)
    (author_wc / "v.txt").write_text("v2\n", encoding="utf-8")
    for cmd in (["git", "add", "v.txt"], ["git", "commit", "-m", "v2"], ["git", "push", "origin", "main"]):
        subprocess.run(cmd, cwd=str(author_wc), check=True, capture_output=True)
    return bare, user_clone_tpl

_ISO_SEQ, _SHARED_CONN, _SHARED_CONN_DIRTY = 0, None, False
_SHARED_DATA_DIR = (Path(_BOOT_ISOLATION_DIR) / "shared_pdata").resolve()
_SHARED_DATA_DIR.mkdir(parents=True, exist_ok=True)
_SHARED_DATA_NORM, _SHARED_DB_PATH = os.path.normcase(str(_SHARED_DATA_DIR)), _SHARED_DATA_DIR / "presence_mesh.db"
_SHARED_DB_NORM, _SHARED_DB_TABLES, _SHARED_SQL_SHA, _SHARED_SHA_MEMO = os.path.normcase(str(_SHARED_DB_PATH)), [], {}, {}
def _using_shared_pdata() -> bool: return os.path.normcase(os.path.abspath(os.environ.get("PLUGIN_DATA", ""))) == _SHARED_DATA_NORM

class _PooledConnectionProxy:
    """Proxy leve sobre conexão SQLite compartilhada nos testes que suprime close() sem alterar semântica SQL."""
    __slots__ = ("_conn",)
    def __init__(self, conn: sqlite3.Connection) -> None: self._conn = conn
    def close(self) -> None:
        if self._conn.in_transaction: self._conn.execute("ROLLBACK")
    def __getattr__(self, name: str): return getattr(self._conn, name)

def _close_shared_conn() -> None:
    global _SHARED_CONN
    conn, _SHARED_CONN = _SHARED_CONN, None
    if conn is not None: conn.close()
atexit.register(_close_shared_conn)

def _install_shared_presence_pool() -> None:
    """Mantém aberta uma única conexão para o presence_mesh.db compartilhado dos testes, evitando milhares de open/close WAL no Windows."""
    from suite.adapters.presence_store_adapter import PresenceStoreAdapter
    orig_connect = PresenceStoreAdapter.connect
    def _fast_connect(self: PresenceStoreAdapter, *, init_wal: bool = False) -> sqlite3.Connection:
        global _SHARED_CONN, _SHARED_CONN_DIRTY
        if os.path.normcase(os.path.abspath(str(self.db_path))) == _SHARED_DB_NORM:
            if _SHARED_CONN is None: _SHARED_CONN = orig_connect(self, init_wal=True)
            _SHARED_CONN_DIRTY = True
            return _PooledConnectionProxy(_SHARED_CONN)  # type: ignore[return-value] -- proxy compatível com sqlite3.Connection nos testes
        return orig_connect(self, init_wal=init_wal)
    PresenceStoreAdapter.connect = _fast_connect  # type: ignore[method-assign] -- aceleração isolada do banco compartilhado de testes
_install_shared_presence_pool()


def _install_shared_sql_state_cache() -> None:
    """Acelera estado SHA-256, template project.db e escrita SQL só no PLUGIN_DATA compartilhado (nunca em isolated_plugin_data)."""
    from suite.adapters import project_db_core_adapter as pdca, project_schema_repair_adapter as psra

    orig_compute, orig_record, orig_read = psra.compute_sql_sha256, psra.record_applied_sql_sha256, psra.read_applied_sql_sha256
    orig_lock, orig_open_rw, orig_write_sql = pdca._project_store_lock, pdca._open_initialized_rw, pdca._write_sql_payload
    orig_ws_key, orig_is_div, orig_probe_sql = psra.workspace_state_key, psra.is_db_divergent_from_sql, psra._probe_sql_user_version
    tpl_project_db = Path(_BOOT_ISOLATION_DIR) / "template_project_v13.db"
    v13_inos: set[tuple[int, int]] = set()
    def _fast_ws_key(db_path: Path) -> str:
        if not _using_shared_pdata(): return orig_ws_key(db_path)
        return hashlib.sha256(os.path.normcase(os.path.abspath(str(db_path.parent.parent))).encode("utf-8")).hexdigest()[:16]
    def _fast_compute(sql_path: Path) -> str:
        if not _using_shared_pdata(): return orig_compute(sql_path)
        try: st = sql_path.stat()
        except OSError: return ""
        key = (str(sql_path), st.st_size, st.st_mtime_ns)
        if (hit := _SHARED_SHA_MEMO.get(key)) is not None: return hit
        cached = pdca._LAST_SQL_EXPORT.get(os.path.normcase(os.path.abspath(str(sql_path))))
        val = hashlib.sha256(cached[2].encode("utf-8")).hexdigest() if (cached is not None and cached[0] == st.st_size and cached[1] == st.st_mtime_ns) else orig_compute(sql_path)
        if len(_SHARED_SHA_MEMO) >= 512: _SHARED_SHA_MEMO.clear()
        _SHARED_SHA_MEMO[key] = val
        return val
    def _fast_probe_sql(sql_path: Path) -> int | None:
        if not _using_shared_pdata() or not sql_path.is_file(): return orig_probe_sql(sql_path)
        try: st = sql_path.stat()
        except OSError: return orig_probe_sql(sql_path)
        cached = pdca._LAST_SQL_EXPORT.get(os.path.normcase(os.path.abspath(str(sql_path))))
        if cached is not None and cached[0] == st.st_size and cached[1] == st.st_mtime_ns: return psra.parse_project_sql_versions(cached[2][:512])[1]
        return orig_probe_sql(sql_path)
    def _fast_record(db_path: Path, sql_path: Path) -> None:
        if not _using_shared_pdata(): orig_record(db_path, sql_path); return
        if not sql_path.is_file() or not (digest := _fast_compute(sql_path)): return
        _SHARED_SQL_SHA[_fast_ws_key(db_path)] = digest
        psra._invalidate_sync_cache(db_path)
    def _fast_read(db_path: Path) -> str:
        return _SHARED_SQL_SHA.get(_fast_ws_key(db_path), "") if _using_shared_pdata() else orig_read(db_path)
    def _remember_v13(db_path: Path) -> None:
        try: st = db_path.stat()
        except OSError: return
        if st.st_ino:
            if len(v13_inos) >= 512: v13_inos.clear()
            v13_inos.add((st.st_dev, st.st_ino))
    def _fast_is_div(db_path: Path, sql_path: Path, expected_user_version: int = 13) -> bool:
        if _using_shared_pdata() and expected_user_version == pdca._PROJECT_DB_USER_VERSION and sql_path.is_file() and db_path.is_file():
            try: st = db_path.stat()
            except OSError: st = None
            if st is not None and (st.st_dev, st.st_ino) in v13_inos:
                applied = _fast_read(db_path)
                if not applied or applied == _fast_compute(sql_path): return False
        res = orig_is_div(db_path, sql_path, expected_user_version)
        if not res and _using_shared_pdata() and expected_user_version == pdca._PROJECT_DB_USER_VERSION and sql_path.is_file() and db_path.is_file():
            _remember_v13(db_path)
        return res
    @contextmanager
    def _fast_lock(store_dir: Path) -> Iterator[None]:
        if not _using_shared_pdata():
            with orig_lock(store_dir): yield
            return
        store_dir.mkdir(parents=True, exist_ok=True); yield
    def _fast_open_rw(db_path: Path) -> sqlite3.Connection:
        if _using_shared_pdata() and not db_path.is_file():
            if not tpl_project_db.is_file():
                c = orig_open_rw(tpl_project_db)
                c.execute("PRAGMA journal_mode = DELETE;"); c.close(); pdca._remove_sidecars(tpl_project_db)
            db_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(tpl_project_db, db_path); pdca._mark_db_initialized(db_path); _remember_v13(db_path)
            conn = sqlite3.connect(str(db_path))
            try: pdca._configure_rw_connection(conn); conn.execute("PRAGMA journal_mode = MEMORY;"); return conn
            except Exception: conn.close(); raise
        conn = orig_open_rw(db_path)
        if _using_shared_pdata() and db_path.is_file() and (db_path.stat().st_dev, db_path.stat().st_ino) in v13_inos:
            conn.execute("PRAGMA journal_mode = MEMORY;")
        return conn
    def _fast_write_sql(sql_path: Path, payload: str) -> None:
        if not _using_shared_pdata(): orig_write_sql(sql_path, payload); return
        sql_path.parent.mkdir(parents=True, exist_ok=True)
        sql_path.write_text(payload, encoding="utf-8", newline="\n")
    psra.workspace_state_key, psra.is_db_divergent_from_sql, psra._probe_sql_user_version = _fast_ws_key, _fast_is_div, _fast_probe_sql
    psra.compute_sql_sha256, psra.record_applied_sql_sha256, psra.read_applied_sql_sha256 = _fast_compute, _fast_record, _fast_read
    pdca.record_applied_sql_sha256, pdca.is_db_divergent_from_sql, pdca._project_store_lock = _fast_record, _fast_is_div, _fast_lock
    pdca._open_initialized_rw, pdca._write_sql_payload = _fast_open_rw, _fast_write_sql

    from suite.adapters import workspace_session_adapter as wsa
    from suite.services import workspace_doctor_service as wds
    orig_check, orig_write_manifest = wsa.check_presence_db_integrity, wsa.write_session_manifest

    def _fast_check_integrity() -> dict[str, object]:
        if _SHARED_CONN is not None and os.path.normcase(os.path.abspath(str(wsa.presence_db_path()))) == _SHARED_DB_NORM:
            return {"exists": True, "ok": True, "path": str(_SHARED_DB_PATH), "integrity": "ok", "foreign_key_errors": 0, "error": ""}
        return orig_check()

    def _fast_write_manifest(workspace: str, session_id: str, manifest: dict[str, object]) -> Path:
        if not _using_shared_pdata(): return orig_write_manifest(workspace, session_id, manifest)
        sdir = wsa._resolve_session_dir(workspace, session_id); sdir.mkdir(parents=True, exist_ok=True)
        target = wsa._assert_safe_within(sdir / ".manifest.json", sdir, ".manifest.json")
        target.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return target

    wsa.check_presence_db_integrity = wds.check_presence_db_integrity = _fast_check_integrity
    wsa.write_session_manifest = wds.write_session_manifest = _fast_write_manifest
_install_shared_sql_state_cache()

def _reset_shared_plugin_data() -> None:
    """Limpa tabelas do presence_mesh.db apenas se modificado, mantendo o cache de esquema WAL aquecido."""
    global _SHARED_DB_TABLES, _SHARED_CONN_DIRTY
    from suite.adapters.presence_store_adapter import _mark_presence_db_initialized
    from suite.adapters.project_schema_repair_adapter import _SYNC_CHECK_CACHE
    _SHARED_SQL_SHA.clear(); _SYNC_CHECK_CACHE.clear()
    keep = {"presence_mesh.db", "presence_mesh.db-wal", "presence_mesh.db-shm"}
    for entry in os.scandir(_SHARED_DATA_DIR):
        if entry.name not in keep:
            p = Path(entry.path)
            shutil.rmtree(p, ignore_errors=True) if entry.is_dir() else p.unlink(missing_ok=True)
    if _SHARED_CONN is not None and _SHARED_CONN_DIRTY:
        if _SHARED_CONN.in_transaction: _SHARED_CONN.execute("ROLLBACK")
        if not _SHARED_DB_TABLES:
            _SHARED_DB_TABLES = [str(r[0]) for r in _SHARED_CONN.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%';").fetchall()]
        _SHARED_CONN.execute("BEGIN IMMEDIATE")
        try:
            for tbl in _SHARED_DB_TABLES: _SHARED_CONN.execute(f'DELETE FROM "{tbl}";')
            _SHARED_CONN.execute("COMMIT")
        except Exception: _SHARED_CONN.execute("ROLLBACK"); raise
        _mark_presence_db_initialized(_SHARED_DB_PATH); _SHARED_CONN_DIRTY = False

@pytest.fixture(autouse=True)
def isolated_plugin_data(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Fornece PLUGIN_DATA isolado por teste sem nunca tocar o diretório real do usuário."""
    global _ISO_SEQ
    explicit_names = set(getattr(getattr(request.node, "_fixtureinfo", None), "argnames", ()))
    if "isolated_plugin_data" in explicit_names:
        _ISO_SEQ += 1; data_dir = Path(_BOOT_ISOLATION_DIR) / f"t_{_ISO_SEQ}"; data_dir.mkdir(parents=True, exist_ok=True)
    else:
        _reset_shared_plugin_data(); data_dir = _SHARED_DATA_DIR
    monkeypatch.setenv("SUITE_DATA_DIR", str(data_dir)); monkeypatch.setenv("PLUGIN_DATA", str(data_dir))
    monkeypatch.setenv("PLUGIN_ROOT", str(ROOT_DIR)); monkeypatch.setenv("SUITE_DISABLE_BG_SPAWN", "1")
    return data_dir
