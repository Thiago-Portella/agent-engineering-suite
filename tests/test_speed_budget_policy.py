# Role: adapter
"""Testes determinísticos e por propriedades da Política de Velocidade de Suítes (Cenários 12 e 13)."""

from hypothesis import given
from hypothesis import strategies as st

from suite.policies.test_speed_policy import (
    audit_test_speed_antipatterns,
    evaluate_pytest_durations_output,
)


@given(
    sec=st.floats(min_value=0.01, max_value=20.0, allow_nan=False, allow_infinity=False),
    total=st.floats(min_value=0.1, max_value=40.0, allow_nan=False, allow_infinity=False),
)
def test_speed_budget_threshold_property(sec: float, total: float) -> None:
    sample_out = f"=== slowest 5 durations ===\n{sec:.2f}s call tests/test_demo.py::test_fn\n"
    errs = evaluate_pytest_durations_output(
        sample_out,
        max_single_test_sec=4.0,
        max_total_suite_sec=15.0,
        elapsed_sec=total,
    )
    expect_single = sec > 4.0
    expect_total = total > 15.0
    assert (len(errs) > 0) is (expect_single or expect_total)


def test_scenario_12_and_13_audit_antipatterns_and_durations() -> None:
    slow_venv = (
        "import subprocess, sys\n"
        "def test_bad_venv() -> None:\n"
        "    subprocess.run([sys.executable, '-m', 'venv', '.venv'])\n"
    )
    slow_pip = (
        "import subprocess\n"
        "def test_bad_pip() -> None:\n"
        "    subprocess.run(['pip', 'install', 'ruff'])\n"
    )
    slow_sleep = (
        "import time\n"
        "def test_bad_sleep() -> None:\n"
        "    time.sleep(0.5)\n"
    )
    fast_session = (
        "import pytest, time\n"
        "@pytest.fixture(scope='session')\n"
        "def shared_env():\n"
        "    return ['-m', 'venv']\n"
        "def test_fast() -> None:\n"
        "    flags = ['-m', 123, 'pip', 'pytest']\n"
        "    assert len(flags) == 4\n"
        "    time.sleep(0.49)\n"
        "    sleep()\n"
        "    assert 1 == 1\n"
    )

    errs = audit_test_speed_antipatterns({"tests/test_a.py": slow_venv, "tests/test_b.py": slow_pip, "tests/test_c.py": slow_sleep})
    assert len(errs) == 3
    assert audit_test_speed_antipatterns({"tests/test_ok.py": fast_session}) == []

    fast_out = "=== slowest 5 durations ===\n4.00s call tests/test_ok.py::test_fast\n35 passed in 15.00s\n"
    assert evaluate_pytest_durations_output(fast_out, max_single_test_sec=4.0, max_total_suite_sec=15.0, elapsed_sec=18.0) == []

    reported_fast = "=== slowest 5 durations ===\n0.42s call tests/test_ok.py::test_fast\n35 passed in 9.50s\n"
    assert evaluate_pytest_durations_output(reported_fast, max_single_test_sec=4.0, max_total_suite_sec=15.0, elapsed_sec=16.2) == []

    reported_slow = "=== slowest 5 durations ===\n0.42s call tests/test_ok.py::test_fast\n35 passed in 15.50s\n"
    assert len(evaluate_pytest_durations_output(reported_slow, max_single_test_sec=4.0, max_total_suite_sec=15.0, elapsed_sec=0.0)) == 1

    bad_out = "=== slowest 5 durations ===\n4.01s call tests/test_slow.py::test_heavy\n35 passed in 15.01s\n"
    budget_errs = evaluate_pytest_durations_output(bad_out, max_single_test_sec=4.0, max_total_suite_sec=15.0, elapsed_sec=18.2)
    assert len(budget_errs) == 2
    assert any("test_heavy" in e for e in budget_errs)


def test_audit_test_speed_antipatterns_reports_syntax_error_with_lineno() -> None:
    errs_l1 = audit_test_speed_antipatterns({"tests/test_broken.py": "def broken(:\n"})
    assert len(errs_l1) == 1
    assert "test_broken.py:1:" in errs_l1[0] and "sintaxe" in errs_l1[0]

    errs_l2 = audit_test_speed_antipatterns(
        {
            "tests/test_broken2.py": "x = 1\ndef broken(:\n",
            "tests/test_valid_slow.py": "import time\ndef test_s():\n    time.sleep(0.5)\n",
        }
    )
    assert len(errs_l2) == 2
    assert "test_broken2.py:2:" in errs_l2[0] and "sintaxe" in errs_l2[0]
    assert "test_valid_slow.py:3" in errs_l2[1] and "sleep(0.5)" in errs_l2[1]

