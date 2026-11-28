# Role: adapter
"""Testes determinísticos da Onda 2: PLUGIN_DATA, agendamento 24h, auto-update Git e bootstrap .venv."""

import json
import subprocess
from pathlib import Path

from hypothesis import given
from hypothesis import strategies as st


@given(
    last_ts=st.floats(min_value=0.0, max_value=2_000_000_000.0, allow_nan=False, allow_infinity=False),
    delta=st.floats(min_value=0.0, max_value=200_000.0, allow_nan=False, allow_infinity=False),
)
def test_update_schedule_policy_24h_window_property(last_ts: float, delta: float) -> None:
    from suite.policies.update_schedule_policy import UPDATE_INTERVAL_SECONDS, is_update_due

    now_ts = last_ts + delta
    expected = (last_ts <= 0.0) or (delta >= UPDATE_INTERVAL_SECONDS)
    assert is_update_due(last_ts, now_ts) is expected


def test_requirements_digest_is_deterministic_and_ignores_comments() -> None:
    from suite.policies.update_schedule_policy import compute_requirements_digest

    req_a = "# comment\nmcp>=1.2.0\nruff>=0.9.0\n"
    req_b = "mcp>=1.2.0\n\n# another comment\nruff>=0.9.0\n"
    req_c = "mcp>=2.0.0\nruff>=0.9.0\n"
    assert len(compute_requirements_digest(req_a)) == 64
    assert compute_requirements_digest(req_a) == compute_requirements_digest(req_b)
    assert compute_requirements_digest(req_a) != compute_requirements_digest(req_c)


def test_plugin_data_paths_never_point_inside_plugin_root(tmp_path: Path, monkeypatch) -> None:
    from suite.adapters.plugin_data_paths import resolve_plugin_data_dir, resolve_plugin_root

    fake_root = tmp_path / "repo_plugin"
    fake_root.mkdir()
    ext_data = tmp_path / "external_data"
    monkeypatch.setenv("PLUGIN_ROOT", str(fake_root))
    monkeypatch.setenv("SUITE_DATA_DIR", str(ext_data))

    root = resolve_plugin_root()
    data = resolve_plugin_data_dir()
    assert root == fake_root.resolve()
    assert data == ext_data.resolve()
    assert not str(data).startswith(str(root))


def test_scenario_2_git_auto_updater_skips_when_under_24h_and_logs_offline_cleanly(tmp_path: Path) -> None:
    from suite.adapters.git_auto_updater_adapter import run_auto_update_sync

    repo_dir = tmp_path / "cloned_plugin"
    repo_dir.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=str(repo_dir), check=True)
    (repo_dir / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo_dir), check=True, capture_output=True)

    data_dir = tmp_path / "pdata"
    state_file = data_dir / "updater_state.json"
    data_dir.mkdir()
    state_file.write_text(json.dumps({"last_check_ts": 1000.0}), encoding="utf-8")

    skipped = run_auto_update_sync(plugin_root=repo_dir, data_dir=data_dir, now_ts=1500.0, force=False)
    assert skipped["status"] == "skipped_not_due"

    # Sem remote configurado (simulando falha/offline), registra apenas em log sem sujar repo nem erguer erro
    failed_clean = run_auto_update_sync(plugin_root=repo_dir, data_dir=data_dir, now_ts=200_000.0, force=False)
    assert failed_clean["status"] in {"no_remote", "fetch_failed"}
    assert (data_dir / "logs" / "updater.log").is_file()
    status_proc = subprocess.run(
        ["git", "status", "--porcelain"], cwd=str(repo_dir), check=True, capture_output=True, text=True
    )
    assert status_proc.stdout.strip() == ""


def test_git_auto_updater_fast_forwards_clean_clone(tmp_path: Path) -> None:
    from suite.adapters.git_auto_updater_adapter import run_auto_update_sync

    bare = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)

    author_wc = tmp_path / "author_wc"
    subprocess.run(["git", "clone", str(bare), str(author_wc)], check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "a@example.com"], cwd=str(author_wc), check=True)
    subprocess.run(["git", "config", "user.name", "Author"], cwd=str(author_wc), check=True)
    (author_wc / "v.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(author_wc), check=True)
    subprocess.run(["git", "commit", "-m", "v1"], cwd=str(author_wc), check=True, capture_output=True)
    subprocess.run(["git", "push", "-u", "origin", "main"], cwd=str(author_wc), check=True, capture_output=True)

    user_clone = tmp_path / "user_clone"
    subprocess.run(["git", "clone", str(bare), str(user_clone)], check=True, capture_output=True)

    # Novo commit publicado no origin
    (author_wc / "v.txt").write_text("v2\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(author_wc), check=True)
    subprocess.run(["git", "commit", "-m", "v2"], cwd=str(author_wc), check=True, capture_output=True)
    subprocess.run(["git", "push"], cwd=str(author_wc), check=True, capture_output=True)

    data_dir = tmp_path / "user_pdata"
    res = run_auto_update_sync(plugin_root=user_clone, data_dir=data_dir, force=True)
    assert res["status"] == "updated"
    assert res["old_head"] != res["new_head"]
    assert (user_clone / "v.txt").read_text(encoding="utf-8") == "v2\n"


def test_venv_bootstrap_detects_missing_and_synced_states(tmp_path: Path) -> None:
    from suite.adapters.venv_bootstrap_adapter import inspect_venv_health
    from suite.policies.update_schedule_policy import compute_requirements_digest

    plugin_root = tmp_path / "plug"
    plugin_root.mkdir()
    req_text = "mcp>=1.2.0\n"
    (plugin_root / "requirements.txt").write_text(req_text, encoding="utf-8")
    data_dir = tmp_path / "pdata"
    data_dir.mkdir()

    initial = inspect_venv_health(plugin_root=plugin_root, data_dir=data_dir)
    assert initial["ready"] is False
    assert initial["needs_sync"] is True

    # Simula .venv pronta com hash correspondente
    venv_dir = data_dir / ".venv"
    py_bin = venv_dir / ("Scripts/python.exe" if subprocess.os.name == "nt" else "bin/python")
    py_bin.parent.mkdir(parents=True, exist_ok=True)
    py_bin.write_text("", encoding="utf-8")
    (venv_dir / ".ready_sha256").write_text(compute_requirements_digest(req_text), encoding="utf-8")

    synced = inspect_venv_health(plugin_root=plugin_root, data_dir=data_dir)
    assert synced["ready"] is True
    assert synced["needs_sync"] is False
