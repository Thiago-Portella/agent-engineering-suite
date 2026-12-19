# Role: adapter
"""Testes TDD da Spec 0031: [BLAST-RADIUS-JIT] sem ruído, Auto-Learning, Red-Green Lock e Smoke CLI."""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
from typing import Any

from hypothesis import given, settings, strategies as st

from suite.adapters import code_intel_cache_adapter as cica
from suite.adapters.jit_notes_state_adapter import JitNotesStateAdapter
from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.policies.code_intel_policy import compute_blast_radius
from suite.policies.python_ast_guard import validate_python_ast_guard
from suite.policies.readonly_command_policy import is_safe_readonly_command
from suite.policies.review_learning_policy import (
    AUTO_NOTE_ID_PREFIX,
    distill_rejection_pitfall_note,
    extract_concrete_relative_paths,
)
from suite.policies.smoke_execution_policy import _validate_project_cli_args, validate_smoke_cmd_tokens
from suite.services import jit_memory_service as jms

ROOT = Path(__file__).resolve().parent.parent


def _assert_sqlite_ok(conn: Any) -> None:
    assert [row[0] for row in conn.execute("PRAGMA integrity_check;").fetchall()] == ["ok"]
    assert conn.execute("PRAGMA foreign_key_check;").fetchall() == []


def test_code_intel_compute_blast_radius_filters_private_dunder_and_generic_noise() -> None:
    """0031-c1: exclude_private_symbols filtra dunders/privados/ruído preservando públicos e legado."""
    entries = [
        {
            "path": "src/router.py",
            "symbols": [
                {"name": name, "line": idx * 2, "kind": "function"}
                for idx, name in enumerate(
                    ("__init__", "__repr__", "_helper", "start", "STOP", "close", "run", "to_dict", "calc_route"),
                    start=1,
                )
            ],
            "references": [],
        },
        {
            "path": "src/noise_only.py",
            "symbols": [
                {"name": name, "line": idx, "kind": "function"}
                for idx, name in enumerate(("__init__", "_private_op", "start", "close"), start=1)
            ],
            "references": [],
        },
        {"path": "src/symbolless.py", "symbols": [], "references": []},
        {
            "path": "src/noise_caller.py",
            "symbols": [],
            "references": [
                {"name": name, "line": 10 + idx}
                for idx, name in enumerate(("__init__", "_helper", "_private_op", "start", "STOP", "close", "run", "to_dict"))
            ],
        },
        {"path": "src/real_caller.py", "symbols": [], "references": [{"name": "calc_route", "line": 21}]},
    ]
    configs = [{"path": "cfg/routes.json", "content": '{"fn": "calc_route", "mod": "symbolless", "noise": "start"}\n'}]

    filtered = compute_blast_radius("", entries, configs, file_path="src/router.py", exclude_private_symbols=True)
    assert [d["symbol"] for d in filtered["definitions"]] == ["calc_route"]
    assert [(r["file"], r["symbol"]) for r in filtered["code_references"]] == [("src/real_caller.py", "calc_route")]
    assert [(r["file"], r["line"]) for r in filtered["config_references"]] == [("cfg/routes.json", 1)]

    noise_only = compute_blast_radius("", entries, configs, file_path="src/noise_only.py", exclude_private_symbols=True)
    assert noise_only["definitions"] == [] and noise_only["code_references"] == []
    assert noise_only["config_references"] == [] and noise_only["total_hits"] == 0

    legacy_default = compute_blast_radius("", entries, configs, file_path="src/router.py")
    legacy_false = compute_blast_radius("", entries, configs, file_path="src/router.py", exclude_private_symbols=False)
    assert legacy_default == legacy_false
    assert {d["symbol"] for d in legacy_default["definitions"]} == {
        "__init__", "__repr__", "_helper", "start", "STOP", "close", "run", "to_dict", "calc_route",
    }
    assert any(r["file"] == "src/noise_caller.py" for r in legacy_default["code_references"])
    assert any(r["file"] == "src/real_caller.py" for r in legacy_default["code_references"])

    symbolless = compute_blast_radius("", entries, configs, file_path="src/symbolless.py", exclude_private_symbols=True)
    assert symbolless["definitions"] == []
    assert [(r["file"], r["line"]) for r in symbolless["config_references"]] == [("cfg/routes.json", 1)]


def test_blast_radius_jit_skips_test_files_without_dedup_and_filters_noise_in_prod(
    tmp_path: Path, isolated_plugin_data: Path,
) -> None:
    """0031-c1: _collect_blast_radius_jit_block pula testes sem gravar dedup e filtra ruído em produção."""
    assert isolated_plugin_data.is_dir()
    ws = tmp_path / "ws_spec0031_jit"
    (ws / "src").mkdir(parents=True)
    (ws / "tests").mkdir(parents=True)

    test_a, test_b = ws / "tests" / "test_routes.py", ws / "src" / "routes_test.py"
    noise_only, mixed = ws / "src" / "noise_only.py", ws / "src" / "mixed_route.py"
    noise_caller, real_caller = ws / "src" / "noise_caller.py", ws / "src" / "real_caller.py"

    test_a.write_text("# Role: adapter\ndef test_calc():\n    assert 1 == 1\n", encoding="utf-8")
    test_b.write_text("# Role: adapter\ndef helper_test_case():\n    return 1\n", encoding="utf-8")
    noise_only.write_text(
        "# Role: service\nclass Worker:\n    def __init__(self): pass\n"
        "    def _helper(self): pass\n    def start(self): pass\n    def close(self): pass\n",
        encoding="utf-8",
    )
    mixed.write_text(
        "# Role: policy\ndef __init__(): return None\ndef _internal(): return 1\n"
        "def start(): return 2\ndef compute_route(x): return x + 1\n",
        encoding="utf-8",
    )
    noise_caller.write_text(
        "# Role: service\nfrom mixed_route import _internal, start\nfrom test_routes import test_calc\n"
        "A = _internal()\nB = start()\nC = test_calc()\n",
        encoding="utf-8",
    )
    real_caller.write_text(
        "# Role: service\nfrom mixed_route import compute_route\nOUT = compute_route(7)\n",
        encoding="utf-8",
    )
    cica.load_or_update_index(str(ws))

    store = PresenceStoreAdapter(tmp_path / "blast_spec0031.db")
    JitNotesStateAdapter(store).resolve_root_and_injected_ids("sess-0031-c1")
    for test_target in (test_a, test_b):
        payload = {
            "conversationId": "sess-0031-c1",
            "workspacePaths": [str(ws)],
            "toolCall": {"name": "edit_file", "args": {"Path": str(test_target), "Target": "1", "Replacement": "2"}},
        }
        assert jms._collect_blast_radius_jit_block(payload, store=store) == ""

    with closing(store.connect()) as conn:
        assert int(conn.execute("SELECT COUNT(*) FROM session_injected_blast_radius;").fetchone()[0]) == 0
        _assert_sqlite_ok(conn)

    noise_payload = {
        "conversationId": "sess-0031-c1",
        "workspacePaths": [str(ws)],
        "toolCall": {"name": "edit_file", "args": {"Path": str(noise_only), "Target": "pass", "Replacement": "return"}},
    }
    assert jms._collect_blast_radius_jit_block(noise_payload, store=store) == ""

    prod_payload = {
        "conversationId": "sess-0031-c1",
        "workspacePaths": [str(ws)],
        "toolCall": {"name": "edit_file", "args": {"Path": str(mixed), "Target": "x + 1", "Replacement": "x + 2"}},
    }
    block = jms._collect_blast_radius_jit_block(prod_payload, store=store)
    assert "[BLAST-RADIUS-JIT]" in block
    assert "src/real_caller.py" in block and "compute_route" in block
    assert "src/noise_caller.py" not in block and "_internal" not in block and "start" not in block

    with closing(store.connect()) as conn:
        rows = conn.execute("SELECT rel_path FROM session_injected_blast_radius ORDER BY rel_path;").fetchall()
        assert [r[0] for r in rows] == ["src/mixed_route.py", "src/noise_only.py"]
        _assert_sqlite_ok(conn)


def test_review_learning_filters_artifacts_and_binaries_and_normalizes_long_slug() -> None:
    """0031-c2: filtra artefatos/binários mantendo bin/, limpa slug <=32 sem '-' final e mantém idempotência."""
    noisy_texts = [
        "Artefatos: build/app.py dist/bundle.js .agents/project.sql .tmp/scratch.py .venv/lib/site.py",
        "Dirs: venv/mod.py node_modules/pkg/index.js __pycache__/a.pyc .git/hooks/pre.sh BUILD/nested/x.py",
        "Bins: release/tool.exe cli.pyz mod.pyc data/store.sqlite db/app.db lib/a.dll lib/b.so pkg.whl raw/x.bin img/logo.PNG",
        "Reais: src/routes/planner.py:42 pyproject.toml bin/suite-cli bin/suite-cli.cmd",
    ]
    known_files = [
        "build/app.py", "dist/bundle.js", ".agents/project.sql", ".tmp/scratch.py",
        ".venv/lib/site.py", "venv/mod.py", "node_modules/pkg/index.js", "__pycache__/a.pyc",
        ".git/hooks/pre.sh", "release/tool.exe", "cli.pyz", "data/store.sqlite", "db/app.db",
        "lib/a.dll", "lib/b.so", "pkg.whl", "raw/x.bin", "img/logo.PNG",
        "bin/suite-cli", "bin/suite-cli.cmd", "src/routes/planner.py", "pyproject.toml",
    ]

    assert extract_concrete_relative_paths(noisy_texts, known_workspace_files=known_files) == [
        "bin/suite-cli", "bin/suite-cli.cmd", "pyproject.toml", "src/routes/planner.py",
    ]
    assert extract_concrete_relative_paths(noisy_texts) == [
        "bin/suite-cli.cmd", "pyproject.toml", "src/routes/planner.py",
    ]
    assert extract_concrete_relative_paths(["build/app.exe dist/a.pyz .agents/project.db"], known_workspace_files=known_files) == []
    assert distill_rejection_pitfall_note(
        spec_id="0031-only-artifacts",
        reviewer_role="spec-reviewer",
        summary="Falha apenas em build/app.exe e .agents/project.db",
        gaps=[{"title": "Artefato", "detail": "dist/out.pyz"}],
        known_workspace_files=known_files,
    ) is None

    # Posição 32 (índice 31) cai no hífen após '12345' -> rstrip('-') remove o hífen pendente.
    spec_hyphen_32 = "spec-phase4-routes-brasil-12345-extra-long"
    note_a = distill_rejection_pitfall_note(
        spec_id=spec_hyphen_32,
        reviewer_role="security-reviewer",
        summary="Bug em src/routes/planner.py:12 e build/app.exe",
        gaps=[{"title": "Gap em bin/suite-cli", "detail": "Ignorar .agents/project.db"}],
        known_workspace_files=known_files,
    )
    note_b = distill_rejection_pitfall_note(
        spec_id=spec_hyphen_32,
        reviewer_role="SECURITY-REVIEWER",
        summary="Outro texto citando bin/suite-cli e src/routes/planner.py mais dist/pkg.whl",
        gaps=[{"title": "Resumo diferente", "detail": "Sem alterar tripla determinística"}],
        known_workspace_files=known_files,
    )
    assert note_a is not None and note_b is not None
    assert note_a["path_globs"] == ["bin/suite-cli", "src/routes/planner.py"]
    assert note_a["id"] == note_b["id"]
    slug_a = note_a["id"][len(AUTO_NOTE_ID_PREFIX) :].rsplit("-", 1)[0]
    assert slug_a == "spec-phase4-routes-brasil-12345"
    assert len(slug_a) <= 32 and not slug_a.endswith("-") and "--" not in note_a["id"]

    # Preserva exatamente 32 chars quando o 32º caractere é alfanumérico.
    note_32 = distill_rejection_pitfall_note(
        spec_id="spec-phase4-routes-brasil-123456-extra",
        reviewer_role="spec-reviewer",
        summary="Erro em src/routes/planner.py",
        gaps=[],
        known_workspace_files=known_files,
    )
    assert note_32 is not None
    slug_32 = note_32["id"][len(AUTO_NOTE_ID_PREFIX) :].rsplit("-", 1)[0]
    assert slug_32 == "spec-phase4-routes-brasil-123456" and len(slug_32) == 32

    note_empty = distill_rejection_pitfall_note(
        spec_id="---",
        reviewer_role="spec-reviewer",
        summary="Erro em src/routes/planner.py",
        gaps=[],
        known_workspace_files=known_files,
    )
    assert note_empty is not None and note_empty["id"].startswith(f"{AUTO_NOTE_ID_PREFIX}general-")


@settings(max_examples=20, deadline=None, database=None)
@given(
    spec_id=st.text(alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_ /:", max_size=60),
    artifact_paths=st.lists(
        st.sampled_from([
            "build/out.py", "dist/pkg.js", ".agents/project.db", ".tmp/run.py", ".venv/lib/mod.py",
            "venv/x.py", "node_modules/a/b.js", "__pycache__/m.pyc", ".git/config.txt",
            "bin/app.exe", "pkg/mod.pyz", "data/a.sqlite", "lib/x.dll", "lib/y.so", "dist.whl",
        ]),
        min_size=1,
        max_size=5,
    ),
    real_paths=st.lists(
        st.sampled_from(["src/a.py", "src/sub/b.py", "bin/suite-cli", "bin/suite-cli.cmd", "pyproject.toml"]),
        min_size=1,
        max_size=3,
        unique=True,
    ),
)
def test_property_review_learning_filters_artifacts_and_cleans_slug(
    spec_id: str, artifact_paths: list[str], real_paths: list[str],
) -> None:
    """0031-c2 (propriedade): nenhum artefato/binário vaza em path_globs e nenhum slug termina em '-'."""
    known = sorted(set(artifact_paths) | set(real_paths))
    note = distill_rejection_pitfall_note(
        spec_id=spec_id,
        reviewer_role="spec-reviewer",
        summary=" ".join(artifact_paths + real_paths),
        gaps=[],
        known_workspace_files=known,
    )
    assert note is not None
    assert set(note["path_globs"]) == set(real_paths)
    assert not (set(note["path_globs"]) & set(artifact_paths))
    slug, digest = note["id"][len(AUTO_NOTE_ID_PREFIX) :].rsplit("-", 1)
    assert len(digest) == 10 and 1 <= len(slug) <= 32
    assert not slug.startswith("-") and not slug.endswith("-")


def test_red_green_lock_allows_net_growing_refactor_and_blocks_shrinking_boundaries() -> None:
    """0031-c3: permite refatoração com len>=old e sum>old limpa; bloqueia encolhimento/estagnação/tautologia."""
    old_one = "def test_old_orphan():\n    x = 2\n    assert x == 2\n    assert x > 1\n"
    new_split = (
        "def test_new_a():\n    x = 2\n    assert x == 2\n    assert x > 1\n"
        "def test_new_b():\n    y = 3\n    assert y == 3\n"
    )
    assert validate_python_ast_guard("tests/test_ref.py", new_split, existing_content=old_one) == []

    # Fronteira exata len(new) == len(old) (1 == 1) com sum(new) > sum(old) (3 > 2): permitido (mata GtE -> Gt).
    new_exact_len = "def test_renamed():\n    x = 2\n    assert x == 2\n    assert x > 1\n    assert x < 5\n"
    assert validate_python_ast_guard("tests/test_ref.py", new_exact_len, existing_content=old_one) == []

    # Ajuste em teste existente (3 -> 2 asserts) compensado por crescimento líquido (3 -> 4, 1 -> 2 testes).
    old_three = "def test_keep():\n    v = 10\n    assert v == 10\n    assert v > 5\n    assert v < 20\n"
    new_rebalanced = (
        "def test_keep():\n    v = 10\n    assert v == 10\n    assert v > 5\n"
        "def test_extra():\n    w = 4\n    assert w == 4\n    assert w > 0\n"
    )
    assert validate_python_ast_guard("tests/test_ref.py", new_rebalanced, existing_content=old_three) == []

    # Bloqueio (a): total de testes encolhe (2 -> 1), mesmo com soma crescendo (2 -> 4).
    old_two = "def test_first():\n    a = 1\n    assert a == 1\ndef test_second():\n    b = 2\n    assert b == 2\n"
    new_fewer = "def test_first():\n    a = 1\n    assert a == 1\n    assert a > 0\n    assert a < 3\n    assert a != 9\n"
    v_fewer = validate_python_ast_guard("tests/test_ref.py", new_fewer, existing_content=old_two)
    assert any("proibido remover teste existente 'test_second'" in m for m in v_fewer)
    assert not any("test_first" in m for m in v_fewer)

    # Fronteira exata (b): sum(new) == sum(old) (2 == 2) com remoção -> bloqueado (mata Gt -> GtE).
    new_eq_rm = "def test_renamed():\n    x = 2\n    assert x == 2\n    assert x > 1\n"
    v_eq_rm = validate_python_ast_guard("tests/test_ref.py", new_eq_rm, existing_content=old_one)
    assert any("proibido remover teste existente 'test_old_orphan'" in m for m in v_eq_rm)

    # Fronteira exata (b2): sum(new) == sum(old) (3 == 3) com redução (3 -> 2) + novo (1) -> bloqueado.
    new_eq_red = (
        "def test_keep():\n    v = 10\n    assert v == 10\n    assert v > 5\n"
        "def test_extra():\n    w = 4\n    assert w == 4\n"
    )
    v_eq_red = validate_python_ast_guard("tests/test_ref.py", new_eq_red, existing_content=old_three)
    assert any("'test_keep' reduziu asserções de 3 para 2" in m for m in v_eq_red)

    # Manter teste com mesma contagem não dispara falso positivo (mata Lt -> LtE).
    assert validate_python_ast_guard("tests/test_ref.py", old_two, existing_content=old_two) == []

    # Bloqueio (c): novo teste com 0 asserções junto de crescimento líquido.
    new_zero = new_exact_len + "def test_empty():\n    return 1\n"
    v_zero = validate_python_ast_guard("tests/test_ref.py", new_zero, existing_content=old_one)
    assert any("test_empty" in m and "nenhuma asserção" in m for m in v_zero)
    assert any("proibido remover teste existente 'test_old_orphan'" in m for m in v_zero)

    # Bloqueio (d): tautologia junto de crescimento líquido mantém bloqueio rigoroso (mata Not -> identity).
    new_taut = "def test_renamed():\n    x = 2\n    assert x == 2\n    assert x > 1\n    assert True\n"
    v_taut = validate_python_ast_guard("tests/test_ref.py", new_taut, existing_content=old_one)
    assert any("Red-Green Lock: proibido remover teste existente 'test_old_orphan'" in m for m in v_taut)


def test_smoke_execution_policy_allows_safe_project_cli_and_blocks_unsafe_modules_and_flags() -> None:
    """0031-c4: libera python -m <pkg>.<entrypoint> seguro e bloqueia stdlib, flags mutáveis e traversal."""
    allowed_cmds = [
        ["python", "-m", "exploramapa.cli", "--help"],
        ["python", "-m", "exploramapa.cli", "walk", "--headless", "--json"],
        ["python3", "-m", "my_app.main", "--version"],
        ["py", "-m", "my_app.__main__", "status"],
        ["python", "-m", "pkg.sub.app", "data/map.json"],
        ["python", "-m", "pkg.smoke", "--dry-run"],
        ["python", "-m", "pkg.doctor"],
        ["python", "-m", "pkg.check", "--limit=10"],
        ["python", "-B", "-m", "exploramapa.cli", "--help"],
        ["python", "-O", "-I", "-m", "exploramapa.cli"],
        ["python", "-m", "pytest", "-q"],
        ["python", "-m", "suite.controllers.suite_cli", "status"],
    ]
    for tokens in allowed_cmds:
        ok, reason = validate_smoke_cmd_tokens(tokens)
        assert ok is True and reason == "", f"Comando seguro rejeitado: {tokens} -> {reason}"

    assert is_safe_readonly_command('bin/suite-cli smoke-probe --workspace . --cmd "python -m exploramapa.cli --help" --json') is True
    assert is_safe_readonly_command('bin/suite-cli smoke-probe --workspace . --cmd "python -m exploramapa.cli walk --headless --json" --json') is True
    assert is_safe_readonly_command('bin/suite-cli smoke-probe --workspace . --cmd "python -m pip install foo" --json') is False
    assert is_safe_readonly_command('bin/suite-cli smoke-probe --workspace . --cmd "python -m exploramapa.cli --out=x" --json') is False

    blocked_modules = (
        "pip", "pip.main", "py_compile", "json.tool", "http.server", "venv", "ensurepip",
        "pdb", "code", "os", "os.cli", "sys", "subprocess", "shutil", "socket", "ctypes",
        "importlib", "runpy", "site", "webbrowser", "zipapp", "compileall", "doctest",
        "unittest", "suite.cli", "exploramapa", "cli", "exploramapa.db_migrator",
        "exploramapa.bad-seg.cli", "1bad.cli", "exploramapa..cli",
    )
    for mod in blocked_modules:
        ok, reason = validate_smoke_cmd_tokens(["python", "-m", mod, "--help"])
        assert ok is False and mod.lower() in reason.lower(), f"Módulo inseguro aceito: {mod}"

    ok_empty_mod, reason_empty_mod = validate_smoke_cmd_tokens(["python", "-m"])
    assert ok_empty_mod is False and "(vazio)" in reason_empty_mod

    blocked_cli_args = (
        ["-o", "out.txt"], ["--output", "out.txt"], ["--output=out.txt"], ["--out", "out.txt"], ["--out=out.txt"],
        ["--write"], ["-w"], ["--save"], ["--delete"], ["--rm"], ["--remove"], ["--in-place"], ["-i"],
        ["--fix"], ["--install"], ["--force"], ["-f"], ["--exec", "x"], ["--eval", "x"], ["--config", "a.toml"],
        ["-c", "print(1)"], ["--cache-dir", ".cache"], ["--basetemp=tmp"], ["../secret.json"],
        ["--cfg=../secret.json"], ["dir\\..\\secret.json"], ["/etc/passwd"], ["--cfg=/etc/passwd"],
        ["\\\\server\\share"], ["@respfile"], ["a:b"], ["a;b"], [" --help "],
    )
    for extra in blocked_cli_args:
        ok, reason = validate_smoke_cmd_tokens(["python", "-m", "exploramapa.cli", *extra])
        assert ok is False and reason, f"Argumento perigoso aceito: {extra}"

    assert validate_smoke_cmd_tokens(["python", "-B", "-m", "exploramapa.cli", "--out", "a", "b"])[0] is False
    assert validate_smoke_cmd_tokens(["python", "-B", "-m", "pytest", "--basetemp", "tmp", "tests/test_a.py"])[0] is False
    assert _validate_project_cli_args(["--help", "data/map.json"]) == (True, "")
    assert _validate_project_cli_args([""])[0] is False
    assert _validate_project_cli_args([" --help "])[0] is False
    assert _validate_project_cli_args(["@args"])[0] is False


@settings(max_examples=20, deadline=None, database=None)
@given(
    root_pkg=st.sampled_from(["exploramapa", "game_cli", "my_tool", "pip", "os", "http", "json", "subprocess", "suite"]),
    submod=st.sampled_from(["cli", "main", "__main__", "app", "smoke", "doctor", "check", "db_migrator", "tool", "server"]),
    arg=st.sampled_from([
        "--help", "--json", "walk", "data/map.json", "--out=x", "-o", "--write", "--delete",
        "--cfg=../x", "/etc/passwd", "@resp", "a;b", " --help ",
    ]),
)
def test_property_smoke_project_cli_module_and_args_boundaries(root_pkg: str, submod: str, arg: str) -> None:
    """0031-c4 (propriedade): valida fronteira exata de módulo e argumento em validate_smoke_cmd_tokens."""
    safe_roots = {"exploramapa", "game_cli", "my_tool"}
    safe_subs = {"cli", "main", "__main__", "app", "smoke", "doctor", "check"}
    safe_args = {"--help", "--json", "walk", "data/map.json"}
    expected_ok = root_pkg in safe_roots and submod in safe_subs and arg in safe_args
    ok, reason = validate_smoke_cmd_tokens(["python", "-m", f"{root_pkg}.{submod}", arg])
    assert ok is expected_ok, f"Divergência para {root_pkg}.{submod} {arg!r}: ok={ok}, reason={reason}"


def test_orchestrator_prompt_spec0031_review_conv_id_and_budget_contract() -> None:
    """0031-c4/c5: agents/orchestrator.md reforça nunca passar conv_id raiz, cita blind_review_gate.py e respeita tetos."""
    raw = (ROOT / "agents" / "orchestrator.md").read_text(encoding="utf-8")
    byte_len, line_count, lower = len(raw.encode("utf-8")), len(raw.splitlines()), raw.lower()
    assert byte_len <= 9216, f"agents/orchestrator.md excedeu 9216B: {byte_len}B"
    assert line_count <= 120, f"agents/orchestrator.md excedeu 120L: {line_count}L"
    assert "nunca passe" in lower and "conv_id" in lower and "record_review_verdict" in raw
    assert "blind_review_gate.py" in raw
    assert "context-manager" not in raw and "`research`" not in raw
