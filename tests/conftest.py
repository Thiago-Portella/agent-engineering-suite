# Role: adapter
"""Configuração global do pytest com isolamento pré-import, limpeza atexit e Hypothesis fora do repo."""

import atexit
import os
import shutil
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

# Garante que o Hypothesis nunca crie .hypothesis dentro da árvore Git do plugin
_HYP_DB_DIR = Path(_BOOT_ISOLATION_DIR) / "hypothesis_db"
settings.register_profile(
    "suite_clean_tree",
    database=DirectoryBasedExampleDatabase(str(_HYP_DB_DIR)),
)
settings.load_profile("suite_clean_tree")

if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))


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
