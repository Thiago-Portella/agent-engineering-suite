# Role: adapter
"""Testes TDD da Spec 0035 (c2, c3): reuso de .coverage, mutação paralela cross-arquivo e isolamento Hypothesis."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings, strategies as st

from suite.adapters import diff_coverage_adapter as dca
from suite.adapters import mutation_batch_adapter as mba
from suite.adapters import verification_state_adapter as vsa
from suite.adapters.diff_coverage_adapter import _try_read_dot_coverage_lines, measure_python_diff_coverage
from suite.adapters.mutation_batch_adapter import compute_mutation_worker_budget, run_parallel_mutation_batch
from suite.adapters.mutation_runner_adapter import run_isolated_mutation_trial
from suite.adapters.verification_state_adapter import execute_full_workspace_verification, execute_mutation_trial
from suite.policies.mutation_scope_policy import build_test_reference_index


def _completed(rc: int = 0, out: str = "2 passed in 0.01s\n", err: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=["pytest"], returncode=rc, stdout=out, stderr=err)


def _nums_to_numbits(nums: list[int]) -> bytes:
    if not nums:
        return b""
    buf = bytearray((max(nums) // 8) + 1)
    for ln in nums:
        if ln >= 0:
            buf[ln // 8] |= 1 << (ln % 8)
    return bytes(buf)


def _write_dot_coverage(
    cov_path: Path,
    lines_by_file: dict[str, list[int]],
    *,
    mtime: float,
    arcs_by_file: dict[str, list[tuple[int, int]]] | None = None,
) -> None:
    if cov_path.exists():
        cov_path.unlink()
    has_arcs = arcs_by_file is not None
    with closing(sqlite3.connect(str(cov_path))) as conn:
        conn.executescript(
            "CREATE TABLE coverage_schema (version integer);"
            "CREATE TABLE meta (key text, value text, unique (key));"
            "CREATE TABLE file (id integer primary key, path text, unique (path));"
            "CREATE TABLE context (id integer primary key, context text, unique (context));"
            "CREATE TABLE line_bits (file_id integer, context_id integer, numbits blob, unique (file_id, context_id));"
            "CREATE TABLE arc (file_id integer, context_id integer, fromno integer, tono integer, unique (file_id, context_id, fromno, tono));"
        )
        conn.execute("INSERT INTO coverage_schema (version) VALUES (7)")
        conn.execute("INSERT INTO meta (key, value) VALUES ('has_arcs', ?)", ("1" if has_arcs else "0",))
        conn.execute("INSERT INTO context (id, context) VALUES (1, '')")
        source_keys = list(arcs_by_file.keys()) if has_arcs and arcs_by_file is not None else list(lines_by_file.keys())
        for fid, fpath in enumerate(source_keys, start=1):
            conn.execute("INSERT INTO file (id, path) VALUES (?, ?)", (fid, fpath))
            if has_arcs and arcs_by_file is not None:
                for fno, tno in arcs_by_file[fpath]:
                    conn.execute("INSERT INTO arc (file_id, context_id, fromno, tono) VALUES (?, 1, ?, ?)", (fid, fno, tno))
            elif lines_by_file[fpath]:
                conn.execute("INSERT INTO line_bits (file_id, context_id, numbits) VALUES (?, 1, ?)", (fid, _nums_to_numbits(lines_by_file[fpath])))
        conn.commit()
    os.utime(cov_path, (mtime, mtime))


def _seed_two_file_ws(base: Path, name: str) -> tuple[Path, Path, Path, Path]:
    ws = base / name
    pkg, tdir = ws / "src" / "pkg", ws / "tests"
    pkg.mkdir(parents=True, exist_ok=True)
    tdir.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    alpha = pkg / "alpha_policy.py"
    beta = pkg / "beta_policy.py"
    test_f = tdir / "test_pkg.py"
    alpha.write_text(
        "# Role: policy\ndef calc_a(x: int) -> int:\n    if x > 0:\n        return x + 1\n    return x - 1\n",
        encoding="utf-8",
    )
    beta.write_text(
        "# Role: policy\ndef calc_b(y: int) -> int:\n    if y >= 2:\n        return y * 2\n    return y + 3\n",
        encoding="utf-8",
    )
    test_f.write_text(
        "# Role: adapter\nfrom pkg.alpha_policy import calc_a\nfrom pkg.beta_policy import calc_b\n"
        "def test_ok():\n    assert calc_a(2) == 3 and calc_b(3) == 6\n",
        encoding="utf-8",
    )
    return ws, alpha, beta, test_f


# --- c0035-02: Reuso de .coverage fresco e degradação fail-closed ---


def test_c0035_02_reuse_fresh_dot_coverage_without_subprocess_and_exact_mtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws, alpha, beta, test_f = _seed_two_file_ws(tmp_path, "cov_fresh")
    tsrc = test_f.read_text(encoding="utf-8")
    rel_src, rel_map = {"tests/test_pkg.py": tsrc}, {"tests/test_pkg.py": test_f}
    diff_map = {"src/pkg/alpha_policy.py": {3, 4}, "src/pkg/beta_policy.py": {3, 4}}
    t0 = 1_700_000_500.0

    # Bloqueia pacote 'coverage' para provar leitura 100% stdlib sqlite3 mesmo no .venv sem coverage instalado.
    monkeypatch.setitem(sys.modules, "coverage", None)

    # Mistura caminho absoluto em maiúsculas/barras invertidas e caminho relativo para validar normalização Windows + bit 0 ignorado.
    alpha_alt = str(alpha.resolve()).upper().replace("/", "\\")
    _write_dot_coverage(ws / ".coverage", {alpha_alt: [0, 2, 3, 4, 17], "src/pkg/beta_policy.py": [2, 3, 4]}, mtime=t0 + 2.0)

    monkeypatch.setattr(dca, "run_silent", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("no subprocess")))
    res = measure_python_diff_coverage(
        ws, diff_map, rel_src, rel_map, py_exe=sys.executable, suite_start_ts=t0
    )
    assert res["ok"] is True and res["available"] is True and res["ratio"] == 1.0
    assert res["source"] == "dot_coverage" and res["covered_lines"] == 4 and res["total_lines"] == 4
    assert res["uncovered_by_file"] == {}
    assert _try_read_dot_coverage_lines(ws, diff_map, t0) == {
        "src/pkg/alpha_policy.py": {2, 3, 4, 17},
        "src/pkg/beta_policy.py": {2, 3, 4},
    }

    # Fronteira exata mtime == suite_start_ts deve aceitar .coverage (mtime >= suite_start_ts).
    os.utime(ws / ".coverage", (t0, t0))
    res_exact = measure_python_diff_coverage(
        ws, diff_map, rel_src, rel_map, py_exe=sys.executable, suite_start_ts=t0
    )
    assert res_exact["ok"] is True and res_exact["source"] == "dot_coverage" and res_exact["covered_lines"] == 4

    # suite_start_ts == 0.0 (falsy float, não-None) também deve habilitar leitura de .coverage.
    res_zero_ts = measure_python_diff_coverage(
        ws, diff_map, rel_src, rel_map, py_exe=sys.executable, suite_start_ts=0.0
    )
    assert res_zero_ts["ok"] is True and res_zero_ts["source"] == "dot_coverage"

    # Modo branch coverage (has_arcs='1' + tabela arc) ignora endpoints <= 0 e coleta linhas positivas.
    _write_dot_coverage(
        ws / ".coverage",
        {},
        mtime=t0 + 3.0,
        arcs_by_file={str(alpha.resolve()): [(-1, 3), (3, 4), (4, -4)], "src/pkg/beta_policy.py": [(-1, 3), (3, 4)]},
    )
    res_arcs = measure_python_diff_coverage(
        ws, diff_map, rel_src, rel_map, py_exe=sys.executable, suite_start_ts=t0
    )
    assert res_arcs["ok"] is True and res_arcs["source"] == "dot_coverage" and res_arcs["covered_lines"] == 4
    assert _try_read_dot_coverage_lines(ws, diff_map, t0) == {
        "src/pkg/alpha_policy.py": {3, 4},
        "src/pkg/beta_policy.py": {3, 4},
    }

    # Cobertura insuficiente registrada em .coverage fresco deve falhar ok=False sem rodar 2º pytest.
    _write_dot_coverage(ws / ".coverage", {str(alpha.resolve()): [3], str(beta.resolve()): []}, mtime=t0 + 5.0)
    res_low = measure_python_diff_coverage(
        ws, diff_map, rel_src, rel_map, py_exe=sys.executable, suite_start_ts=t0
    )
    assert res_low["ok"] is False and res_low["available"] is True and res_low["source"] == "dot_coverage"
    assert res_low["covered_lines"] == 1 and res_low["total_lines"] == 4
    assert res_low["uncovered_by_file"] == {"src/pkg/alpha_policy.py": [4], "src/pkg/beta_policy.py": [3, 4]}


def test_c0035_02_fail_closed_fallback_when_stale_partial_corrupt_no_ts_or_custom_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws, alpha, beta, test_f = _seed_two_file_ws(tmp_path, "cov_fallback")
    tsrc = test_f.read_text(encoding="utf-8")
    rel_src, rel_map = {"tests/test_pkg.py": tsrc}, {"tests/test_pkg.py": test_f}
    diff_map = {"src/pkg/alpha_policy.py": {3, 4}, "src/pkg/beta_policy.py": {3, 4}}
    t0 = 1_700_000_800.0
    subproc_calls: list[list[str]] = []

    def _fallback_runner(argv: list[str], cwd: Path, env: dict[str, str], timeout: float) -> subprocess.CompletedProcess[str]:
        subproc_calls.append(list(argv))
        out_dir = Path(env["PYTHONPATH"].split(os.pathsep)[0]) / "cov_out"
        (out_dir / "diff_cov_1_1.json").write_text(
            '{"src/pkg/alpha_policy.py": [3, 4], "src/pkg/beta_policy.py": [3, 4]}',
            encoding="utf-8",
        )
        return _completed(0)

    monkeypatch.setattr(dca, "run_silent", _fallback_runner)

    # 1. Ausente
    r_missing = measure_python_diff_coverage(ws, diff_map, rel_src, rel_map, py_exe=sys.executable, suite_start_ts=t0)
    assert r_missing["ok"] is True and "source" not in r_missing and len(subproc_calls) == 1

    # 2. Antigo (mtime < suite_start_ts)
    _write_dot_coverage(ws / ".coverage", {str(alpha.resolve()): [3, 4], str(beta.resolve()): [3, 4]}, mtime=t0 - 1.0)
    r_stale = measure_python_diff_coverage(ws, diff_map, rel_src, rel_map, py_exe=sys.executable, suite_start_ts=t0)
    assert r_stale["ok"] is True and "source" not in r_stale and len(subproc_calls) == 2

    # 3. Parcial (falta beta_policy.py)
    _write_dot_coverage(ws / ".coverage", {str(alpha.resolve()): [3, 4]}, mtime=t0 + 1.0)
    r_partial = measure_python_diff_coverage(ws, diff_map, rel_src, rel_map, py_exe=sys.executable, suite_start_ts=t0)
    assert r_partial["ok"] is True and "source" not in r_partial and len(subproc_calls) == 3

    # 4. Corrompido (não-SQLite)
    (ws / ".coverage").write_bytes(b"corrupt-non-sqlite-header")
    os.utime(ws / ".coverage", (t0 + 2.0, t0 + 2.0))
    r_corrupt = measure_python_diff_coverage(ws, diff_map, rel_src, rel_map, py_exe=sys.executable, suite_start_ts=t0)
    assert r_corrupt["ok"] is True and "source" not in r_corrupt and len(subproc_calls) == 4

    # 5. Fresco e completo, mas suite_start_ts=None -> não reutiliza .coverage
    _write_dot_coverage(ws / ".coverage", {str(alpha.resolve()): [3, 4], str(beta.resolve()): [3, 4]}, mtime=t0 + 3.0)
    r_no_ts = measure_python_diff_coverage(ws, diff_map, rel_src, rel_map, py_exe=sys.executable, suite_start_ts=None)
    assert r_no_ts["ok"] is True and "source" not in r_no_ts and len(subproc_calls) == 5

    # 6. Fresco e completo, mas runner explícito fornecido -> deve invocar runner
    explicit_calls: list[int] = []

    def _explicit_runner(argv: list[str], cwd: Path, env: dict[str, str], timeout: float) -> subprocess.CompletedProcess[str]:
        explicit_calls.append(1)
        return _fallback_runner(argv, cwd, env, timeout)

    r_runner = measure_python_diff_coverage(
        ws, diff_map, rel_src, rel_map, py_exe=sys.executable, runner=_explicit_runner, suite_start_ts=t0
    )
    assert r_runner["ok"] is True and "source" not in r_runner and explicit_calls == [1]

    # 7. SQLite sem tabela file e line_bits com numbits inválido (não-blob) -> fail-closed
    cov_path = ws / ".coverage"
    cov_path.unlink()
    with closing(sqlite3.connect(str(cov_path))) as conn:
        conn.execute("CREATE TABLE unrelated (x integer)")
        conn.commit()
    os.utime(cov_path, (t0 + 4.0, t0 + 4.0))
    assert _try_read_dot_coverage_lines(ws, {"src/pkg/alpha_policy.py": {3, 4}}, t0) is None

    _write_dot_coverage(cov_path, {str(alpha.resolve()): [3, 4]}, mtime=t0 + 5.0)
    with closing(sqlite3.connect(str(cov_path))) as conn:
        conn.execute("UPDATE line_bits SET numbits = 'not-a-blob' WHERE file_id = 1")
        conn.commit()
    os.utime(cov_path, (t0 + 5.0, t0 + 5.0))
    assert _try_read_dot_coverage_lines(ws, {"src/pkg/alpha_policy.py": {3, 4}}, t0) is None

    # 8. Helper direto com diff vazio, erro em close() e OSError em stat()
    assert _try_read_dot_coverage_lines(ws, {}, t0) is None
    _write_dot_coverage(cov_path, {str(alpha.resolve()): [3, 4]}, mtime=t0 + 6.0)
    real_connect = sqlite3.connect

    class _CloseErrConn:
        def __init__(self, inner: sqlite3.Connection) -> None:
            self._inner = inner

        def execute(self, *a: Any, **kw: Any) -> sqlite3.Cursor:
            return self._inner.execute(*a, **kw)

        def close(self) -> None:
            self._inner.close()
            raise sqlite3.OperationalError("close failed")

    with monkeypatch.context() as mc:
        mc.setattr(dca.sqlite3, "connect", lambda *a, **kw: _CloseErrConn(real_connect(*a, **kw)))
        assert _try_read_dot_coverage_lines(ws, {"src/pkg/alpha_policy.py": {3, 4}}, t0) == {"src/pkg/alpha_policy.py": {3, 4}}

    orig_stat = Path.stat
    with monkeypatch.context() as mc:
        mc.setattr(Path, "stat", lambda self, *a, **kw: (_ for _ in ()).throw(OSError("stat boom")) if self.name == ".coverage" else orig_stat(self, *a, **kw))
        assert _try_read_dot_coverage_lines(ws, {"src/pkg/alpha_policy.py": {3, 4}}, t0) is None


def test_c0035_02_verify_passes_suite_start_ts_and_reuses_phase1_dot_coverage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws, alpha, _, _ = _seed_two_file_ws(tmp_path, "verify_dotcov_e2e")
    fixed_start = 1_700_100_000.0
    events: list[str] = []

    def _fake_time() -> float:
        events.append("capture_ts")
        return fixed_start

    def _fake_plain_suite(*_a: Any, **_kw: Any) -> subprocess.CompletedProcess[str]:
        events.append("phase1_suite")
        _write_dot_coverage(ws / ".coverage", {str(alpha.resolve()): [2, 3, 4]}, mtime=fixed_start + 1.0)
        return _completed(0, "2 passed in 0.01s\n")

    monkeypatch.setattr(vsa.time, "time", _fake_time)
    monkeypatch.setattr(vsa, "resolve_real_python_executable", lambda: sys.executable)
    monkeypatch.setattr(vsa, "run_repo_static_checks", lambda *_a, **_kw: {"ok": True, "error": ""})
    monkeypatch.setattr(vsa, "execute_isolated_smoke_probe", lambda *_a, **_kw: {"ok": True, "command": "smoke", "exit_code": 0})
    monkeypatch.setattr(vsa, "_run_plain_tests_subproc", _fake_plain_suite)
    monkeypatch.setattr(vsa, "measure_changed_line_numbers_by_file", lambda *_a, **_kw: {"src/pkg/alpha_policy.py": {3, 4}})
    monkeypatch.setattr(vsa, "execute_mutation_trial", lambda *_a, **_kw: {"success": True, "mutants_tested": 1, "killed": 1, "survived": []})
    monkeypatch.setattr(dca, "run_silent", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("2nd pytest must not run")))

    res = execute_full_workspace_verification(str(ws), [str(alpha)], [])
    assert res["ok"] is True and res["diff_coverage"]["source"] == "dot_coverage"
    assert res["diff_coverage"]["ratio"] == 1.0 and res["diff_coverage"]["covered_lines"] == 2
    assert events.index("capture_ts") < events.index("phase1_suite")


# --- c0035-03: Orçamento de workers, paralelismo cross-arquivo, ordem determinística e isolamento Hypothesis ---


@settings(max_examples=25, deadline=None, database=None)
@given(
    file_count=st.integers(min_value=0, max_value=12),
    cpus=st.integers(min_value=1, max_value=16),
)
def test_c0035_03_property_worker_budget_never_oversubscribes(file_count: int, cpus: int) -> None:
    expected_total = min(6, max(2, cpus))
    file_w, per_file_w = compute_mutation_worker_budget(file_count, total_workers=cpus)
    assert 1 <= file_w <= expected_total and 1 <= per_file_w <= 4
    assert file_w * per_file_w <= expected_total
    if file_count <= 1:
        assert file_w == 1 and per_file_w == min(4, expected_total)
    else:
        assert file_w == min(file_count, expected_total) and per_file_w == max(1, expected_total // file_w)


def test_c0035_03_parallel_mutation_batch_barrier_deterministic_order_and_single_file_direct(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws, alpha, beta, test_f = _seed_two_file_ws(tmp_path, "batch_parallel")
    gamma = ws / "src" / "pkg" / "gamma_service.py"
    gamma.write_text("# Role: service\ndef calc_g(z: int) -> int:\n    return z + 5\n", encoding="utf-8")
    skipped_note = ws / "README.md"
    skipped_note.write_text("# readme\n", encoding="utf-8")
    skipped_no_role = ws / "src" / "pkg" / "plain.py"
    skipped_no_role.write_text("def noop() -> int:\n    return 0\n", encoding="utf-8")
    unlisted_test = ws / "tests" / "test_unlisted.py"
    unlisted_test.write_text("# Role: policy\ndef helper_t(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
    tsrc = test_f.read_text(encoding="utf-8")
    rel_src, rel_map = {"tests/test_pkg.py": tsrc}, {"tests/test_pkg.py": test_f}
    ordered_keys = ["tests/test_pkg.py"]
    ref_idx = build_test_reference_index(rel_src)
    diff_cf = {
        "src/pkg/alpha_policy.py": {3, 4},
        "src/pkg/beta_policy.py": {3, 4},
        "src/pkg/gamma_service.py": {3},
        "tests/test_unlisted.py": {3},
    }

    # 1. Paralelismo real com Barrier(3) + atrasos invertidos provando ordem determinística de details
    barrier = threading.Barrier(3, timeout=3.0)
    seen_workers: dict[str, int] = {}
    lock = threading.Lock()

    def _parallel_trial(target: str, _cmd: str, **kw: Any) -> dict[str, Any]:
        name = Path(target).name
        barrier.wait()
        with lock:
            seen_workers[name] = int(kw["max_workers"])
        if name == "alpha_policy.py":
            time.sleep(0.04)
            return {"success": False, "mutants_tested": 3, "killed": 2, "survived": [{"line": 3, "description": "a-surv"}]}
        if name == "beta_policy.py":
            time.sleep(0.02)
            return {"success": False, "mutants_tested": 4, "killed": 2, "survived": [{"line": 3, "description": "b1"}, {"line": 4, "description": "b2"}]}
        return {"success": True, "mutants_tested": 2, "killed": 2, "survived": []}

    batch = run_parallel_mutation_batch(
        ws,
        [str(skipped_note), str(test_f), str(unlisted_test), str(skipped_no_role), str(alpha), str(beta), str(gamma)],
        rel_map,
        rel_src,
        ordered_keys,
        ref_idx,
        diff_cf,
        effective_py=sys.executable,
        trial_fn=_parallel_trial,
        total_workers=6,
    )
    assert batch["ok"] is False and batch["fatal_error"] is None
    assert batch["mutants_tested"] == 9 and batch["mutants_killed"] == 6 and batch["mutants_survived"] == 3
    assert batch["file_workers"] == 3 and batch["per_file_workers"] == 2
    assert seen_workers == {"alpha_policy.py": 2, "beta_policy.py": 2, "gamma_service.py": 2}
    assert [(d["file"], d["description"]) for d in batch["details"]] == [
        ("alpha_policy.py", "a-surv"),
        ("beta_policy.py", "b1"),
        ("beta_policy.py", "b2"),
    ]

    # 2. Erro fatal em múltiplos arquivos preserva o primeiro erro determinístico na ordem de entrada
    def _fatal_trial(target: str, _cmd: str, **_kw: Any) -> dict[str, Any]:
        name = Path(target).name
        if name == "alpha_policy.py":
            time.sleep(0.03)
            return {"success": False, "mutants_tested": 1, "killed": 0, "survived": [], "error": "alpha crash"}
        return {"success": False, "mutants_tested": 1, "killed": 0, "survived": [], "error": "beta crash"}

    fatal_batch = run_parallel_mutation_batch(
        ws, [str(alpha), str(beta)], rel_map, rel_src, ordered_keys, ref_idx, diff_cf,
        effective_py=sys.executable, trial_fn=_fatal_trial, total_workers=4,
    )
    assert fatal_batch["ok"] is False and fatal_batch["fatal_error"] == "Falha na mutação automática de 'alpha_policy.py': alpha crash"
    assert fatal_batch["mutants_tested"] == 2 and fatal_batch["mutants_killed"] == 0

    # 3. Arquivo único (len(touched_files) == 1) roda direto sem ThreadPoolExecutor externo
    with monkeypatch.context() as mc:
        mc.setattr(mba, "ThreadPoolExecutor", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("no outer pool")))
        single_workers: list[int] = []
        single = run_parallel_mutation_batch(
            ws, [str(alpha)], rel_map, rel_src, ordered_keys, ref_idx, diff_cf,
            effective_py=sys.executable,
            trial_fn=lambda *_a, **kw: (single_workers.append(int(kw["max_workers"])), {"success": True, "mutants_tested": 2, "killed": 2, "survived": []})[1],
            total_workers=6,
        )
    assert single["ok"] is True and single["file_workers"] == 1 and single["per_file_workers"] == 4
    assert single_workers == [4] and single["mutants_tested"] == 2 and single["mutants_killed"] == 2

    # 4. Sem arquivos elegíveis ou sem testes candidatos (sem custom_mut_cmd) retorna agregado zerado ok=True
    empty_batch = run_parallel_mutation_batch(
        ws, [str(skipped_note)], rel_map, rel_src, ordered_keys, ref_idx, diff_cf,
        effective_py=sys.executable, trial_fn=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("not called")),
    )
    assert empty_batch["ok"] is True and empty_batch["mutants_tested"] == 0 and empty_batch["details"] == []

    no_cand = run_parallel_mutation_batch(
        ws, [str(alpha)], rel_map, rel_src, [], {}, diff_cf,
        effective_py=sys.executable, custom_mut_cmd="",
        trial_fn=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("no candidate tests")),
    )
    assert no_cand["ok"] is True and no_cand["mutants_tested"] == 0

    custom_no_cand = run_parallel_mutation_batch(
        ws, [str(alpha)], rel_map, rel_src, [], {}, diff_cf,
        effective_py=sys.executable, custom_mut_cmd="pytest -q",
        trial_fn=lambda *_a, **_kw: {"success": True, "mutants_tested": 1, "killed": 1, "survived": []},
    )
    assert custom_no_cand["ok"] is True and custom_no_cand["mutants_tested"] == 1 and custom_no_cand["mutants_killed"] == 1


def test_c0035_03_hypothesis_storage_isolated_per_trial_and_max_workers_enforced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws, alpha, _, _ = _seed_two_file_ws(tmp_path, "hyp_iso")
    alpha.write_text(
        "# Role: policy\ndef calc_a(x: int, y: int) -> bool:\n    return (x > 0 and y < 10) or (x + y == 7)\n",
        encoding="utf-8",
    )
    shared_hyp = str(tmp_path / "shared_global_hyp")
    monkeypatch.setenv("HYPOTHESIS_STORAGE_DIRECTORY", shared_hyp)

    seen_hyp: list[str] = []
    seen_existed: list[bool] = []
    seen_inside_tmp: list[bool] = []
    active, peak = [0], [0]
    lock = threading.Lock()

    def _serial_probe_runner(argv: list[str], cwd: Path, env: dict[str, str], timeout: float) -> subprocess.CompletedProcess[str]:
        hyp_val = env.get("HYPOTHESIS_STORAGE_DIRECTORY", "")
        tmp_root = Path(env["PYTHONPATH"].split(os.pathsep)[0]).resolve()
        hyp_path = Path(hyp_val).resolve()
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
            seen_hyp.append(hyp_val)
            seen_existed.append(hyp_path.is_dir())
            seen_inside_tmp.append(hyp_path.name == "hyp" and hyp_path.parent == tmp_root)
        time.sleep(0.015)
        with lock:
            active[0] -= 1
        return _completed(1, "", "killed")

    res1 = execute_mutation_trial(
        str(alpha), "pytest -q", max_mutants=4, cwd_override=ws, allowed_root=ws,
        stop_on_first_survivor=False, use_cache=False, runner=_serial_probe_runner,
        python_resolver=lambda: sys.executable, max_workers=1,
    )
    assert res1["success"] is True and res1["mutants_tested"] == 4 and res1["killed"] == 4
    assert peak[0] == 1
    assert len(set(seen_hyp)) == 4 and all(seen_existed) and all(seen_inside_tmp)
    assert all("suite_mut_hypothesis" not in p and p != shared_hyp for p in seen_hyp)

    # max_workers=2 permite execução paralela de 2 mutantes simultâneos
    b2 = threading.Barrier(2, timeout=2.0)

    def _parallel_probe_runner(argv: list[str], cwd: Path, env: dict[str, str], timeout: float) -> subprocess.CompletedProcess[str]:
        b2.wait()
        return _completed(1, "", "killed")

    res2 = run_isolated_mutation_trial(
        str(alpha), "pytest -q", max_mutants=2, cwd_override=ws, allowed_root=ws,
        stop_on_first_survivor=False, use_cache=False, runner=_parallel_probe_runner,
        python_resolver=lambda: sys.executable, max_workers=2,
    )
    assert res2["success"] is True and res2["mutants_tested"] == 2 and res2["killed"] == 2

    # max_workers <= 0 faz clamp seguro para 1 sem quebrar ThreadPoolExecutor
    res_zero = run_isolated_mutation_trial(
        str(alpha), "pytest -q", max_mutants=1, cwd_override=ws, allowed_root=ws,
        stop_on_first_survivor=False, use_cache=False, runner=lambda *_a, **_kw: _completed(1, "", "killed"),
        python_resolver=lambda: sys.executable, max_workers=0,
    )
    assert res_zero["success"] is True and res_zero["mutants_tested"] == 1 and res_zero["killed"] == 1
