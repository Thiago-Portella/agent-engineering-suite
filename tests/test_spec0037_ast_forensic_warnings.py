# Role: adapter
"""Testes TDD da Spec 0037 (t37-01): warnings AST não-bloqueantes em check_file_gates (UI sem foco e clamp NaN)."""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

from suite.controllers import suite_cli
from suite.policies.python_ast_guard import validate_python_ast_guard
from suite.policies.test_rigor_policy import (
    audit_python_test_rigor,
    collect_python_file_warnings,
    collect_python_prod_warnings,
    collect_python_test_warnings,
)
from suite.services.verification_service import check_file_gates


def test_gui_private_handler_without_focus_emits_warning_across_gui_packages() -> None:
    wx_src = (
        "import wx\n"
        "\n"
        "def test_delete_item(dlg, evt):\n"
        "    res = dlg._on_delete(evt)\n"
        "    assert res == 'deleted'\n"
    )
    tree = ast.parse(wx_src)
    warnings = collect_python_test_warnings(tree)
    assert len(warnings) == 1
    assert "Linha 4:" in warnings[0]
    assert "._on_delete()" in warnings[0]
    assert "Show()" in warnings[0] and "FindFocus()" in warnings[0] and "1->0" in warnings[0]
    assert collect_python_file_warnings(wx_src, is_test_file=True) == warnings
    assert audit_python_test_rigor(tree) == []
    assert validate_python_ast_guard("tests/test_ui_dialog.py", wx_src) == []

    # Cobre todos os pacotes GUI suportados via Import (incluindo submódulo) e ImportFrom.
    gui_imports = (
        "import wx.lib.dialogs\n",
        "import PyQt5\n",
        "from PyQt6.QtWidgets import QDialog\n",
        "import PySide2.QtWidgets\n",
        "from PySide6 import QtCore\n",
        "from tkinter import ttk\n",
    )
    for imp_line in gui_imports:
        src = f"{imp_line}def test_btn(view, ev):\n    assert view._on_click(ev) == 1\n"
        got = collect_python_test_warnings(ast.parse(src))
        assert len(got) == 1, imp_line
        assert "._on_click()" in got[0]

    # Garante escolha determinística da menor linha quando há múltiplas chamadas ._on_* em níveis distintos.
    multi_src = (
        "import wx\n"
        "def test_multi(dlg, evt):\n"
        "    assert dlg._on_first(evt) == 1\n"
        "dlg._on_late(evt)\n"
    )
    multi_w = collect_python_test_warnings(ast.parse(multi_src))
    assert len(multi_w) == 1 and "Linha 3:" in multi_w[0] and "._on_first()" in multi_w[0]


def test_gui_focus_symbols_and_non_gui_tests_produce_zero_false_positives() -> None:
    # (b) Presença de qualquer símbolo de foco/exibição real (como Attribute ou Name) zera o warning.
    focus_attr_cases = (
        "dlg.Show()",
        "dlg.ShowModal()",
        "wx.Window.FindFocus()",
        "panel.GetFocus()",
        "root.focus_get()",
    )
    for focus_call in focus_attr_cases:
        src = (
            "import wx\n"
            "def test_focus(dlg, panel, root, evt):\n"
            f"    {focus_call}\n"
            "    assert dlg._on_delete(evt) == 0\n"
        )
        assert collect_python_test_warnings(ast.parse(src)) == [], focus_call

    focus_name_cases = (
        "FindFocus()",
        "GetFocus()",
        "simulate_key(13)",
        "simulate_key_down(13)",
    )
    for focus_call in focus_name_cases:
        src = (
            "from tkinter import Tk\n"
            "def test_keys(dlg, evt):\n"
            f"    {focus_call}\n"
            "    assert dlg._on_key(evt) == 1\n"
        )
        assert collect_python_test_warnings(ast.parse(src)) == [], focus_call

    # (c) Teste NÃO-GUI com ._on_message / ._on_tick e imports não-GUI -> zero falso positivo.
    non_gui_src = (
        "from . import helper\n"
        "from asyncio import sleep\n"
        "import asyncio\n"
        "def test_protocol(conn, pkt):\n"
        "    assert conn._on_message(pkt) == 'ack'\n"
        "    assert conn._on_tick(0.016) == 1\n"
    )
    assert collect_python_test_warnings(ast.parse(non_gui_src)) == []

    # Teste GUI sem nenhuma chamada a ._on_* (apenas público ou função solta _on_*) -> zero falso positivo.
    gui_no_private = (
        "import wx\n"
        "def test_public(dlg, evt):\n"
        "    assert dlg.on_delete(evt) == 1\n"
        "    assert _on_delete(evt) == 1\n"
    )
    assert collect_python_test_warnings(ast.parse(gui_no_private)) == []


def test_prod_nan_clamp_warnings_and_guards_without_false_positives() -> None:
    # (d) Produção com min(1.0, max(0.0, a)) e max(0.0, a) / max(a, 0.0) sem isfinite/isnan -> emite warning.
    clamp_nested = (
        "# Role: policy\n"
        "def clamp_unit(a: float) -> float:\n"
        "    return min(1.0, max(0.0, a))\n"
    )
    w_nested = collect_python_prod_warnings(ast.parse(clamp_nested))
    assert len(w_nested) == 1
    assert "Linha 3:" in w_nested[0]
    assert "max(0.0, nan)" in w_nested[0] and "0.0" in w_nested[0] and "math.isfinite" in w_nested[0]
    assert collect_python_file_warnings(clamp_nested, is_test_file=False) == w_nested
    assert validate_python_ast_guard("src/audio_clamp_policy.py", clamp_nested) == []

    clamp_rev = "# Role: policy\ndef floor_zero(a: float) -> float:\n    return max(a, 0.0)\n"
    w_rev = collect_python_prod_warnings(ast.parse(clamp_rev))
    assert len(w_rev) == 1 and "Linha 3:" in w_rev[0]

    # (e) Com math.isfinite / math.isnan (Attribute) ou isfinite / isnan (Name) -> warnings == [].
    guarded_cases = (
        "# Role: policy\nimport math\ndef f(a: float) -> float:\n    return 0.0 if not math.isfinite(a) else min(1.0, max(0.0, a))\n",
        "# Role: policy\nimport math\ndef f(a: float) -> float:\n    return 0.0 if math.isnan(a) else max(0.0, a)\n",
        "# Role: policy\nfrom math import isfinite\ndef f(a: float) -> float:\n    return 0.0 if not isfinite(a) else max(0.0, a)\n",
        "# Role: policy\nfrom math import isnan\ndef f(a: float) -> float:\n    return 0.0 if isnan(a) else max(0.0, a)\n",
    )
    for src in guarded_cases:
        assert collect_python_prod_warnings(ast.parse(src)) == [], src

    # Inteiro 0, float != 0.0, ambos literais constantes, min/obj.max/1-arg e SyntaxError -> warnings == [].
    safe_cases = (
        "# Role: policy\ndef clamp_int(n: int) -> int:\n    return max(0, n)\n",
        "# Role: policy\ndef clamp_one(a: float) -> float:\n    return max(1.0, a)\n",
        "# Role: policy\ndef const_only() -> float:\n    return max(0.0, 1.0)\n",
        "# Role: policy\ndef lower_cap(a: float) -> float:\n    return min(0.0, a)\n",
        "# Role: policy\ndef method_max(obj, a: float) -> float:\n    return obj.max(0.0, a)\n",
        "# Role: policy\ndef max_iter(vals: list[float]) -> float:\n    return max(vals)\n",
    )
    for src in safe_cases:
        assert collect_python_prod_warnings(ast.parse(src)) == [], src

    neg_const_tree = ast.Module(
        body=[ast.Expr(value=ast.Call(func=ast.Name(id="max", ctx=ast.Load()), args=[ast.Constant(value=-1.0), ast.Name(id="a", ctx=ast.Load())], keywords=[]))],
        type_ignores=[],
    )
    assert collect_python_prod_warnings(neg_const_tree) == []

    assert collect_python_file_warnings("def broken(:\n", is_test_file=True) == []
    assert collect_python_file_warnings("def broken(:\n", is_test_file=False) == []


def test_check_file_gates_emits_forensic_warnings_non_blocking_and_cli_e2e(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ws = tmp_path / "proj_forensic"
    (ws / "src").mkdir(parents=True)
    (ws / "tests").mkdir()

    # 1. Arquivo de teste GUI sem foco em disco e em memória: ok=True, violations=[], warnings presente.
    gui_test_src = (
        "import wx\n"
        "def test_dialog_delete(dlg, evt):\n"
        "    assert dlg._on_delete(evt) == 'ok'\n"
    )
    gui_test_path = ws / "tests" / "test_dialog_ui.py"
    gui_test_path.write_text(gui_test_src, encoding="utf-8")

    res_gui_disk = check_file_gates("tests/test_dialog_ui.py", workspace=ws)
    assert res_gui_disk["ok"] is True and res_gui_disk["violations"] == []
    assert len(res_gui_disk["warnings"]) == 1
    assert "._on_delete()" in res_gui_disk["warnings"][0] and "FindFocus()" in res_gui_disk["warnings"][0]

    # Teste GUI com Show() + FindFocus() -> warnings == [].
    gui_safe_src = (
        "import wx\n"
        "def test_dialog_focus(dlg, evt):\n"
        "    dlg.Show()\n"
        "    assert wx.Window.FindFocus() is not None or dlg._on_delete(evt) == 'ok'\n"
    )
    res_gui_safe = check_file_gates("tests/test_dialog_safe.py", content=gui_safe_src, is_new_file=True, workspace=ws)
    assert res_gui_safe["ok"] is True and res_gui_safe["violations"] == [] and res_gui_safe["warnings"] == []

    # 2. Arquivo de produção com clamp NaN e teste correspondente -> apenas warning de clamp NaN, ok=True.
    clamp_src = (
        "# Role: policy\n"
        "def gain_ratio(a: float) -> float:\n"
        "    return min(1.0, max(0.0, a))\n"
    )
    (ws / "src" / "gain_policy.py").write_text(clamp_src, encoding="utf-8")
    (ws / "tests" / "test_gain_policy.py").write_text(
        "from src.gain_policy import gain_ratio\ndef test_gain():\n    assert gain_ratio(0.5) == 0.5\n",
        encoding="utf-8",
    )
    res_prod = check_file_gates("src/gain_policy.py", workspace=ws)
    assert res_prod["ok"] is True and res_prod["violations"] == []
    assert len(res_prod["warnings"]) == 1
    assert "max(0.0, nan)" in res_prod["warnings"][0] and "math.isfinite" in res_prod["warnings"][0]

    # 3. Arquivo não-Python com texto parecido com max(0.0, a) NÃO aciona coletor Python.
    res_js = check_file_gates("src/clamp.js", content="// Role: value\nconst x = max(0.0, a);\n", is_new_file=True, workspace=ws)
    assert res_js["ok"] is True and res_js["violations"] == [] and res_js["warnings"] == []

    # 4. Fluxo CLI real `suite-cli check-gates`: exit 0, ok=True, violations=[], warning presente no JSON.
    rc = suite_cli.main(["check-gates", "--workspace", str(ws), "--file-path", "src/gain_policy.py"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0 and payload["ok"] is True and payload["violations"] == []
    assert len(payload["warnings"]) == 1 and "math.isfinite" in payload["warnings"][0]
