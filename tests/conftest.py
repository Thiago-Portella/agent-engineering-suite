# Role: adapter
"""Configuração global do pytest com isolamento pré-import, perfil ágil Hypothesis e template Git de sessão."""

import atexit
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
from hypothesis import settings
from hypothesis.database import DirectoryBasedExampleDatabase

ROOT_DIR = Path(__file__).resolve().parent.parent
SRC_DIR = ROOT_DIR / "src"

_BOOT_ISOLATION_DIR = tempfile.mkdtemp(prefix="suite_boot_data_")
atexit.register(shutil.rmtree, _BOOT_ISOLATION_DIR, True)

os.environ["SUITE_DATA_DIR"] = _BOOT_ISOLATION_DIR
os.environ["PLUGIN_DATA"] = _BOOT_ISOLATION_DIR
os.environ["PLUGIN_ROOT"] = str(ROOT_DIR)
os.environ["SUITE_DISABLE_BG_SPAWN"] = "1"

# Perfil ágil garante propriedades probabilísticas em milissegundos sem gerar .hypothesis no repo
_HYP_DB_DIR = Path(_BOOT_ISOLATION_DIR) / "hypothesis_db"
settings.register_profile(
    "suite_clean_tree",
    database=DirectoryBasedExampleDatabase(str(_HYP_DB_DIR)),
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
    subprocess.run(["git", "init", "-b", "main"], cwd=str(base), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(base), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=str(base), check=True, capture_output=True)
    (base / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(base), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(base), check=True, capture_output=True)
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
def prepared_remote_pair(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    """Prepara uma única vez na sessão (origin.git com v2, clone_no_v1) para fast-forward instantâneo."""
    base = tmp_path_factory.mktemp("git_remote_pair")
    bare = base / "origin.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
    author_wc = base / "author_wc"
    subprocess.run(["git", "init", "-b", "main", str(author_wc)], check=True, capture_output=True)
    subprocess.run(["git", "remote", "add", "origin", str(bare)], cwd=str(author_wc), check=True, capture_output=True)
    (author_wc / "v.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(author_wc), check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.name=Author", "-c", "user.email=a@example.com", "commit", "-m", "v1"],
        cwd=str(author_wc),
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "push", "-u", "origin", "main"], cwd=str(author_wc), check=True, capture_output=True)

    user_clone_tpl = base / "user_clone_v1"
    shutil.copytree(author_wc, user_clone_tpl)

    (author_wc / "v.txt").write_text("v2\n", encoding="utf-8")
    subprocess.run(
        ["git", "-c", "user.name=Author", "-c", "user.email=a@example.com", "commit", "-am", "v2"],
        cwd=str(author_wc),
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "push"], cwd=str(author_wc), check=True, capture_output=True)
    return bare, user_clone_tpl


@pytest.fixture(autouse=True)
def isolated_plugin_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Fornece um PLUGIN_DATA virgem por teste sem nunca tocar o diretório real do usuário."""
    data_dir = tmp_path / "plugin_data"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SUITE_DATA_DIR", str(data_dir))
    monkeypatch.setenv("PLUGIN_DATA", str(data_dir))
    monkeypatch.setenv("PLUGIN_ROOT", str(ROOT_DIR))
    monkeypatch.setenv("SUITE_DISABLE_BG_SPAWN", "1")
    return data_dir
