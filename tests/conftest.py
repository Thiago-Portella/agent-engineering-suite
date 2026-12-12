# Role: adapter
"""Configuração global do pytest com isolamento pré-import, perfil ágil Hypothesis e template Git de sessão."""

import atexit
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path

import pytest
from hypothesis import settings

ROOT_DIR = Path(__file__).resolve().parent.parent
SRC_DIR = ROOT_DIR / "src"

_BOOT_ISOLATION_DIR = tempfile.mkdtemp(prefix="suite_boot_data_")
atexit.register(shutil.rmtree, _BOOT_ISOLATION_DIR, True)

os.environ["SUITE_DATA_DIR"] = _BOOT_ISOLATION_DIR
os.environ["PLUGIN_DATA"] = _BOOT_ISOLATION_DIR
os.environ["PLUGIN_ROOT"] = str(ROOT_DIR)
os.environ["SUITE_DISABLE_BG_SPAWN"] = "1"

# Perfil ágil garante propriedades probabilísticas em milissegundos sem I/O de .hypothesis
settings.register_profile(
    "suite_clean_tree",
    database=None,
    max_examples=20,
    deadline=None,
)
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
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(base), check=True, capture_output=True)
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
    bare = base / "origin.git"
    shutil.copytree(template_git_repo / ".git", bare)
    (bare / "config").write_text((bare / "config").read_text(encoding="utf-8").replace("bare = false", "bare = true"), encoding="utf-8")

    user_clone_tpl = base / "user_clone_v1"
    shutil.copytree(template_git_repo, user_clone_tpl)
    cfg_path = user_clone_tpl / ".git" / "config"
    cfg_path.write_text(
        cfg_path.read_text(encoding="utf-8")
        + f'\n[remote "origin"]\n\turl = {bare.as_posix()}\n\tfetch = +refs/heads/*:refs/remotes/origin/*\n'
        + '[branch "main"]\n\tremote = origin\n\tmerge = refs/heads/main\n',
        encoding="utf-8",
    )

    author_wc = base / "author_wc"
    shutil.copytree(user_clone_tpl, author_wc)
    (author_wc / "v.txt").write_text("v2\n", encoding="utf-8")
    subprocess.run(["git", "add", "v.txt"], cwd=str(author_wc), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "v2"], cwd=str(author_wc), check=True, capture_output=True)
    subprocess.run(["git", "push", "origin", "main"], cwd=str(author_wc), check=True, capture_output=True)
    return bare, user_clone_tpl


_ISO_SEQ = 0
_SHARED_DATA_DIR = (Path(_BOOT_ISOLATION_DIR) / "shared_pdata").resolve()
_SHARED_DATA_DIR.mkdir(parents=True, exist_ok=True)
_SHARED_DB_PATH = _SHARED_DATA_DIR / "presence_mesh.db"
_SHARED_DB_NORM = os.path.normcase(str(_SHARED_DB_PATH))
_SHARED_DB_TABLES: list[str] = []
_SHARED_CONN: sqlite3.Connection | None = None
_SHARED_CONN_DIRTY = False


class _PooledConnectionProxy:
    """Proxy leve sobre conexão SQLite compartilhada nos testes que suprime close() sem alterar semântica SQL."""

    __slots__ = ("_conn",)

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def close(self) -> None:
        if self._conn.in_transaction:
            self._conn.execute("ROLLBACK")

    def __getattr__(self, name: str):
        return getattr(self._conn, name)


def _close_shared_conn() -> None:
    global _SHARED_CONN
    conn = _SHARED_CONN
    _SHARED_CONN = None
    if conn is not None:
        conn.close()


atexit.register(_close_shared_conn)


def _install_shared_presence_pool() -> None:
    """Mantém aberta uma única conexão para o presence_mesh.db compartilhado dos testes, evitando milhares de open/close WAL no Windows."""
    from suite.adapters.presence_store_adapter import PresenceStoreAdapter

    orig_connect = PresenceStoreAdapter.connect

    def _fast_connect(self: PresenceStoreAdapter, *, init_wal: bool = False) -> sqlite3.Connection:
        global _SHARED_CONN, _SHARED_CONN_DIRTY
        if os.path.normcase(os.path.abspath(str(self.db_path))) == _SHARED_DB_NORM:
            if _SHARED_CONN is None:
                _SHARED_CONN = orig_connect(self, init_wal=True)
            _SHARED_CONN_DIRTY = True
            return _PooledConnectionProxy(_SHARED_CONN)  # type: ignore[return-value] -- proxy compatível com sqlite3.Connection nos testes
        return orig_connect(self, init_wal=init_wal)

    PresenceStoreAdapter.connect = _fast_connect  # type: ignore[method-assign] -- aceleração isolada do banco compartilhado de testes


_install_shared_presence_pool()


def _reset_shared_plugin_data() -> None:
    """Limpa tabelas do presence_mesh.db apenas se modificado, mantendo o cache de esquema WAL aquecido."""
    global _SHARED_DB_TABLES, _SHARED_CONN_DIRTY
    from suite.adapters.presence_store_adapter import _mark_presence_db_initialized

    keep = {"presence_mesh.db", "presence_mesh.db-wal", "presence_mesh.db-shm"}
    for entry in os.scandir(_SHARED_DATA_DIR):
        if entry.name not in keep:
            p = Path(entry.path)
            if entry.is_dir():
                shutil.rmtree(p, ignore_errors=True)
            else:
                p.unlink(missing_ok=True)
    if _SHARED_CONN is not None and _SHARED_CONN_DIRTY:
        if _SHARED_CONN.in_transaction:
            _SHARED_CONN.execute("ROLLBACK")
        if not _SHARED_DB_TABLES:
            _SHARED_DB_TABLES = [
                str(r[0])
                for r in _SHARED_CONN.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%';"
                ).fetchall()
            ]
        _SHARED_CONN.execute("BEGIN IMMEDIATE")
        try:
            for tbl in _SHARED_DB_TABLES:
                _SHARED_CONN.execute(f'DELETE FROM "{tbl}";')
            _SHARED_CONN.execute("COMMIT")
        except Exception:
            _SHARED_CONN.execute("ROLLBACK")
            raise
        _mark_presence_db_initialized(_SHARED_DB_PATH)
        _SHARED_CONN_DIRTY = False


@pytest.fixture(autouse=True)
def isolated_plugin_data(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Fornece PLUGIN_DATA isolado por teste sem nunca tocar o diretório real do usuário."""
    global _ISO_SEQ
    explicit_args = getattr(request.node, "_fixtureinfo", None)
    explicit_names = set(getattr(explicit_args, "argnames", ()))
    if "isolated_plugin_data" in explicit_names:
        _ISO_SEQ += 1
        data_dir = Path(_BOOT_ISOLATION_DIR) / f"t_{_ISO_SEQ}"
        data_dir.mkdir(parents=True, exist_ok=True)
    else:
        _reset_shared_plugin_data()
        data_dir = _SHARED_DATA_DIR
    monkeypatch.setenv("SUITE_DATA_DIR", str(data_dir))
    monkeypatch.setenv("PLUGIN_DATA", str(data_dir))
    monkeypatch.setenv("PLUGIN_ROOT", str(ROOT_DIR))
    monkeypatch.setenv("SUITE_DISABLE_BG_SPAWN", "1")
    return data_dir
