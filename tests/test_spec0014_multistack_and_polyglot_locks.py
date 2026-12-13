# Role: adapter
"""Testes TDD da Spec 0014: multi-stack determinístico (source_roots/test_roots), NVGT e guards polyglot."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from suite.controllers.suite_cli import _build_parser
from suite.controllers.project_cli_controller import dispatch_project_cli
from suite.policies.code_hygiene_policy import CODE_EXTENSIONS, validate_code_hygiene
from suite.policies.mcp_tools_catalog import TOOLS_CATALOG
from suite.policies.project_mcp_tools_catalog import PROJECT_TOOLS_CATALOG
from suite.policies.stack_command_policy import is_full_verification_command, suggest_verification_command
from suite.adapters.repo_root_adapter import detect_workspace_stack
from suite.services.project_db_service import dispatch_project_tool, project_init, project_query
from suite.services.verification_service import check_file_gates


def test_c1_project_init_roots_persistence_validation_and_catalog_parity(tmp_path: Path) -> None:
    ws = tmp_path / "poly_ws"
    ws.mkdir()

    # Positivo: project_init persiste source_roots e test_roots normalizados em project_meta
    res = project_init(
        str(ws),
        name="poly-app",
        source_roots=["./apps/api/src/", "core\\"],
        test_roots=["apps/api/tests/"],
    )
    assert res["ok"] is True

    rows = project_query(
        str(ws),
        sql="SELECT key, value FROM project_meta WHERE key IN ('source_roots', 'test_roots') ORDER BY key;",
    )["rows"]
    meta_map = {r["key"]: json.loads(r["value"]) for r in rows}
    assert meta_map == {
        "source_roots": ["apps/api/src", "core"],
        "test_roots": ["apps/api/tests"],
    }

    # Integridade relacional SQLite
    with sqlite3.connect(ws / ".agents" / "project.db") as conn:
        assert conn.execute("PRAGMA integrity_check;").fetchone()[0] == "ok"
        assert conn.execute("PRAGMA foreign_key_check;").fetchall() == []

    # Paridade MCP dispatch e CLI espelho (--source-roots / --test-roots)
    mcp_res = dispatch_project_tool(
        "project_init",
        {"workspace": str(ws), "source_roots": ["packages/domain"], "test_roots": ["packages/tests"]},
    )
    assert mcp_res["ok"] is True

    parser = _build_parser()
    parsed = parser.parse_args(
        ["project", "init", "--workspace", str(ws), "--source-roots", "apps/web/src,core", "--test-roots", "apps/web/tests"]
    )
    cli_res = dispatch_project_cli(parsed)
    assert cli_res["ok"] is True
    cli_rows = project_query(str(ws), sql="SELECT key, value FROM project_meta WHERE key IN ('source_roots', 'test_roots');")["rows"]
    cli_map = {r["key"]: json.loads(r["value"]) for r in cli_rows}
    assert cli_map["source_roots"] == ["apps/web/src", "core"]
    assert cli_map["test_roots"] == ["apps/web/tests"]

    # Negativos / fronteira: path traversal e caminhos absolutos devem falhar com ValueError
    for bad_root in ("../fora", "apps/../../etc", "/etc/passwd", "C:/abs/path", "D:\\abs\\win"):
        with pytest.raises(ValueError):
            project_init(str(ws), source_roots=[bad_root])
        with pytest.raises(ValueError):
            project_init(str(ws), test_roots=[bad_root])

    # Schema MCP e contagem exata de 29 ferramentas
    assert len(TOOLS_CATALOG) == 29
    init_schema = next(item["inputSchema"]["properties"] for item in PROJECT_TOOLS_CATALOG if item["name"] == "project_init")
    assert "source_roots" in init_schema
    assert "test_roots" in init_schema


def test_c2_scan_disk_modules_deterministic_without_hardcoded_mud(tmp_path: Path) -> None:
    from suite.adapters.module_scanner_adapter import normalize_project_roots, scan_disk_modules

    assert normalize_project_roots(["./apps/api/src/", "core", "core"], "source_roots") == ["apps/api/src", "core"]
    assert normalize_project_roots([], "test_roots") == []
    with pytest.raises(ValueError):
        normalize_project_roots(["../escape"], "source_roots")

    ws = tmp_path / "multi_ws"
    (ws / "apps" / "api" / "src" / "tests").mkdir(parents=True)
    (ws / "core").mkdir(parents=True)
    (ws / "mud" / "aiye").mkdir(parents=True)

    (ws / "apps" / "api" / "src" / "orders.ts").write_text("// Role: service\nexport const ok = 1;\n", encoding="utf-8")
    (ws / "core" / "physics.nvgt").write_text("// Role: policy\nint step() { return 1; }\n", encoding="utf-8")
    (ws / "apps" / "api" / "src" / "tests" / "orders.test.ts").write_text("test('x', () => expect(1).toBe(1));\n", encoding="utf-8")
    (ws / "mud" / "aiye" / "combat.int").write_text("// Role: service\nfunc hit()\n", encoding="utf-8")

    project_init(str(ws), source_roots=["apps/api/src", "core"], test_roots=["apps/api/src/tests"])
    found = scan_disk_modules(ws)
    assert [(m["path"], m["role"]) for m in found] == [
        ("apps/api/src/orders.ts", "service"),
        ("core/physics.nvgt", "policy"),
    ]

    # Workspace com mud/ sem source_roots configurado nao deve mais escanear mud/ hardcoded
    legacy_ws = tmp_path / "mud_only_ws"
    (legacy_ws / "mud" / "aiye").mkdir(parents=True)
    (legacy_ws / "mud" / "aiye" / "combat.int").write_text("// Role: service\nfunc hit()\n", encoding="utf-8")
    assert scan_disk_modules(legacy_ws) == []


def test_c3_nvgt_first_class_hygiene_stack_detection_and_verify_commands(tmp_path: Path) -> None:
    assert ".nvgt" in CODE_EXTENSIONS

    # Sem // Role: bloqueia; com // Role: policy aprova
    missing_role = validate_code_hygiene("core/combat.nvgt", "void run() {}\n", is_new_file=True)
    assert missing_role and any("Role:" in msg for msg in missing_role)
    assert validate_code_hygiene("core/combat.nvgt", "// Role: policy\nvoid run() {}\n", is_new_file=True) == []

    # Deteccao de stack nvgt sem manifestos Python/Node/Rust/Go/.NET
    nvgt_ws = tmp_path / "nvgt_game"
    (nvgt_ws / "core").mkdir(parents=True)
    (nvgt_ws / "core" / "combat.nvgt").write_text("// Role: policy\nvoid run() {}\n", encoding="utf-8")
    assert detect_workspace_stack([str(nvgt_ws)], []) == ("nvgt", None)

    # Reconhecimento e sugestao de comando completo NVGT headless
    assert is_full_verification_command("nvgt tests/run_all_tests.nvgt --headless") is True
    assert is_full_verification_command("nvgt tests/run_all_tests.nvgt") is False
    suggested = suggest_verification_command("nvgt")
    assert "nvgt" in suggested.lower() and "--headless" in suggested.lower()


@pytest.mark.parametrize(
    ("file_path", "empty_body", "tautology_body", "valid_body"),
    [
        (
            "tests/calc.test.ts",
            "test('empty', () => {\n  const x = 1 + 1;\n});\n",
            "test('taut', () => {\n  expect(true).toBe(true);\n});\n",
            "test('ok', () => {\n  const total = 40 + 2;\n  expect(total).toBe(42);\n});\n",
        ),
        (
            "tests/calc_test.rs",
            "#[test]\nfn empty_case() {\n    let x = 1 + 1;\n}\n",
            "#[test]\nfn taut_case() {\n    assert!(true);\n}\n",
            "#[test]\nfn ok_case() {\n    let res = 40 + 2;\n    assert_eq!(res, 42);\n}\n",
        ),
        (
            "pkg/calc_test.go",
            "package pkg\nimport \"testing\"\nfunc TestEmpty(t *testing.T) {\n\tx := 1 + 1\n\t_ = x\n}\n",
            "package pkg\nimport \"testing\"\nfunc TestTaut(t *testing.T) {\n\tif true != true {\n\t\tt.Fatalf(\"bad\")\n\t}\n}\n",
            "package pkg\nimport \"testing\"\nfunc TestOk(t *testing.T) {\n\tgot := 40 + 2\n\tif got != 42 {\n\t\tt.Fatalf(\"got %d\", got)\n\t}\n}\n",
        ),
        (
            "Tests/CalcTests.cs",
            "public class CalcTests {\n  [Fact]\n  public void EmptyCase() { var x = 1 + 1; }\n}\n",
            "public class CalcTests {\n  [Fact]\n  public void TautCase() { Assert.True(true); }\n}\n",
            "public class CalcTests {\n  [Fact]\n  public void OkCase() { var res = 40 + 2; Assert.Equal(42, res); }\n}\n",
        ),
    ],
)
def test_c4_polyglot_empty_test_and_tautology_guards(
    file_path: str, empty_body: str, tautology_body: str, valid_body: str
) -> None:
    empty_violations = validate_code_hygiene(file_path, empty_body, is_new_file=True)
    assert empty_violations, f"Esperava bloqueio para teste sem assercao em {file_path}"

    taut_violations = validate_code_hygiene(file_path, tautology_body, is_new_file=True)
    assert taut_violations, f"Esperava bloqueio para tautologia em {file_path}"

    assert validate_code_hygiene(file_path, valid_body, is_new_file=True) == []


@pytest.mark.parametrize(
    ("rel_path", "base_two_tests", "removed_test", "reduced_assert", "added_assert"),
    [
        (
            "tests/orders.test.ts",
            "test('a', () => { expect(x).toBe(1); expect(y).toBe(2); });\ntest('b', () => { expect(z).toBe(3); });\n",
            "test('a', () => { expect(x).toBe(1); expect(y).toBe(2); });\n",
            "test('a', () => { expect(x).toBe(1); });\ntest('b', () => { expect(z).toBe(3); });\n",
            "test('a', () => { expect(x).toBe(1); expect(y).toBe(2); expect(w).toBe(4); });\ntest('b', () => { expect(z).toBe(3); });\n",
        ),
        (
            "tests/orders_test.rs",
            "#[test]\nfn a() { assert_eq!(x, 1); assert_eq!(y, 2); }\n#[test]\nfn b() { assert_eq!(z, 3); }\n",
            "#[test]\nfn a() { assert_eq!(x, 1); assert_eq!(y, 2); }\n",
            "#[test]\nfn a() { assert_eq!(x, 1); }\n#[test]\nfn b() { assert_eq!(z, 3); }\n",
            "#[test]\nfn a() { assert_eq!(x, 1); assert_eq!(y, 2); assert_eq!(w, 4); }\n#[test]\nfn b() { assert_eq!(z, 3); }\n",
        ),
        (
            "pkg/orders_test.go",
            "package p\nfunc TestA(t *testing.T) { if x != 1 { t.Fatalf(\"1\") }; if y != 2 { t.Errorf(\"2\") } }\nfunc TestB(t *testing.T) { if z != 3 { t.Fatal(\"3\") } }\n",
            "package p\nfunc TestA(t *testing.T) { if x != 1 { t.Fatalf(\"1\") }; if y != 2 { t.Errorf(\"2\") } }\n",
            "package p\nfunc TestA(t *testing.T) { if x != 1 { t.Fatalf(\"1\") } }\nfunc TestB(t *testing.T) { if z != 3 { t.Fatal(\"3\") } }\n",
            "package p\nfunc TestA(t *testing.T) { if x != 1 { t.Fatalf(\"1\") }; if y != 2 { t.Errorf(\"2\") }; if w != 4 { t.Fatalf(\"4\") } }\nfunc TestB(t *testing.T) { if z != 3 { t.Fatal(\"3\") } }\n",
        ),
        (
            "Tests/OrderTests.cs",
            "public class OrderTests {\n  [Fact]\n  public void A() { Assert.Equal(1, x); Assert.Equal(2, y); }\n  [Fact]\n  public void B() { Assert.Equal(3, z); }\n}\n",
            "public class OrderTests {\n  [Fact]\n  public void A() { Assert.Equal(1, x); Assert.Equal(2, y); }\n}\n",
            "public class OrderTests {\n  [Fact]\n  public void A() { Assert.Equal(1, x); }\n  [Fact]\n  public void B() { Assert.Equal(3, z); }\n}\n",
            "public class OrderTests {\n  [Fact]\n  public void A() { Assert.Equal(1, x); Assert.Equal(2, y); Assert.Equal(4, w); }\n  [Fact]\n  public void B() { Assert.Equal(3, z); }\n}\n",
        ),
    ],
)
def test_c5_polyglot_red_green_lock_blocks_removal_or_reduction(
    tmp_path: Path, rel_path: str, base_two_tests: str, removed_test: str, reduced_assert: str, added_assert: str
) -> None:
    target = tmp_path / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(base_two_tests, encoding="utf-8")

    removed_res = check_file_gates(str(target), content=removed_test, is_new_file=False)
    assert removed_res["ok"] is False and any("Red-Green Lock" in v for v in removed_res["violations"])

    reduced_res = check_file_gates(str(target), content=reduced_assert, is_new_file=False)
    assert reduced_res["ok"] is False and any("Red-Green Lock" in v for v in reduced_res["violations"])

    added_res = check_file_gates(str(target), content=added_assert, is_new_file=False)
    assert added_res["ok"] is True and added_res["violations"] == []


@given(base_n=st.integers(min_value=1, max_value=4), extra_n=st.integers(min_value=0, max_value=4))
def test_c5_property_polyglot_red_green_lock_monotonic_assertions(base_n: int, extra_n: int) -> None:
    from suite.policies.polyglot_test_lock_policy import validate_polyglot_tests

    base_asserts = "\n".join(f"  expect(v_{i}).toBe({i});" for i in range(base_n))
    grown_asserts = "\n".join(f"  expect(v_{i}).toBe({i});" for i in range(base_n + extra_n))
    existing = f"test('prop_case', () => {{\n{base_asserts}\n}});\n"
    grown = f"test('prop_case', () => {{\n{grown_asserts}\n}});\n"

    res1 = validate_polyglot_tests("tests/prop.test.ts", grown, "js_ts", existing_content=existing)
    res2 = validate_polyglot_tests("tests/prop.test.ts", grown, "js_ts", existing_content=existing)
    assert res1 == res2 == []

    if extra_n > 0:
        shrunk = validate_polyglot_tests("tests/prop.test.ts", existing, "js_ts", existing_content=grown)
        assert shrunk and any("Red-Green Lock" in v for v in shrunk)
