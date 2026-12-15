# Role: adapter
"""Testes de fronteira da Spec 0014: critério 0014-c6, scanner determinístico e mutantes da política polyglot."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from suite.adapters.module_scanner_adapter import normalize_project_roots, scan_disk_modules
from suite.policies.polyglot_test_lock_policy import (
    analyze_polyglot_test_body,
    extract_polyglot_test_metrics,
    validate_polyglot_tests,
)
from suite.services.project_db_service import project_init, project_query


def test_c6_repo_project_meta_roots_and_scan_excludes_tests() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    rows = project_query(
        str(repo_root),
        sql="SELECT key, value FROM project_meta WHERE key IN ('source_roots', 'test_roots') ORDER BY key;",
    )["rows"]
    meta = {str(r["key"]): json.loads(str(r["value"])) for r in rows}
    assert meta == {"source_roots": ["src", "tools"], "test_roots": ["tests"]}

    scanned = scan_disk_modules(repo_root)
    paths = [m["path"] for m in scanned]
    assert paths and all(p.startswith(("src/", "tools/")) for p in paths)
    assert not any(p.startswith("tests/") for p in paths)
    assert "src/suite/adapters/module_scanner_adapter.py" in paths
    assert "src/suite/policies/polyglot_test_lock_policy.py" in paths


def test_module_scanner_adapter_smoke_and_boundaries(tmp_path: Path) -> None:
    assert normalize_project_roots(None) == []
    assert normalize_project_roots("   ") == []
    assert normalize_project_roots("src, tools , ./src/") == ["src", "tools"]
    assert normalize_project_roots('["core", "apps/api/src/"]') == ["core", "apps/api/src"]
    assert normalize_project_roots(("pkg/a", "pkg/b")) == ["pkg/a", "pkg/b"]

    for bad in (123, [" "], ["a\x00b"], ["\\\\server\\share"], ["C:/abs"], ["/etc"], ["a/../b"], ["./."], "[bad", '{"a":1}'):
        with pytest.raises(ValueError):
            normalize_project_roots(bad, "source_roots")
    with pytest.raises(ValueError):
        normalize_project_roots([42], "source_roots")

    assert scan_disk_modules(tmp_path / "does_not_exist") == []

    ws = tmp_path / "scan_ws"
    (ws / "pkg" / "policies").mkdir(parents=True)
    (ws / "pkg" / "node_modules").mkdir(parents=True)
    (ws / "pkg" / "tests").mkdir(parents=True)
    (ws / "pkg" / "policies" / "pricing.py").write_bytes(b"# coment\xe1rio latin1\ndef ok():\n    return 1\n")
    (ws / "pkg" / "order_adapter.py").write_text("def adapt():\n    return 2\n", encoding="utf-8")
    (ws / "pkg" / "node_modules" / "skip.ts").write_text("// Role: service\nexport const s = 1;\n", encoding="utf-8")
    (ws / "pkg" / "tests" / "skip_test.py").write_text("def test_x():\n    assert True\n", encoding="utf-8")
    single_file = ws / "standalone.nvgt"
    single_file.write_text("// Role: entity\nclass Hero {}\n", encoding="utf-8")

    project_init(str(ws), source_roots=["pkg", "standalone.nvgt", "missing_dir"], test_roots=[])
    mods = {m["path"]: m for m in scan_disk_modules(ws)}
    assert set(mods) == {"pkg/policies/pricing.py", "pkg/order_adapter.py", "standalone.nvgt"}
    assert mods["pkg/policies/pricing.py"]["role"] == "policy"
    assert mods["pkg/order_adapter.py"]["role"] == "adapter"
    assert mods["standalone.nvgt"]["role"] == "entity"
    assert mods["standalone.nvgt"]["line_count"] == 2


def test_polyglot_policy_comments_strings_lifetimes_and_duplicates() -> None:
    js_src = (
        "// test('commented', () => {});\n"
        "/* block comment\n"
        "   test('blocked', () => {}); */\n"
        "test('dup', () => {\n"
        "  const s = \"escaped \\\" quote } )\";\n"
        "  const t = `backtick \\\\ line\n"
        "    expect(true).toBe(true)`;\n"
        "  expect(s.length).toBeGreaterThan(0);\n"
        "  expect(t.length).toBeGreaterThan(0);\n"
        "});\n"
        "it(\"dup\", () => expect(1).toBe(2));\n"
        "test(`dup`, () => { if (true) { expect(a).toBe(b); } });\n"
        "test('', () => { expect(x).toBe(1); });\n"
    )
    counts, tauts = extract_polyglot_test_metrics(js_src, "js_ts")
    assert counts == {"dup": 2, "dup#2": 1, "dup#3": 1, "anonymous": 1}
    assert tauts == []

    # Bloco de comentário não fechado no EOF (inclusive terminando em '*') e preservação exata de índices
    from suite.policies.polyglot_test_lock_policy import _find_matching_delimiter, _strip_comments_and_mask_strings

    assert _find_matching_delimiter("{a{b}c}", 0, "{", "}") == 6
    assert _find_matching_delimiter("{unclosed", 0, "{", "}") == len("{unclosed") - 1

    unclosed_js = "test('eof', () => { expect(a).toBe(1); /* unclosed *"
    clean_eof, masked_eof = _strip_comments_and_mask_strings(unclosed_js, "js_ts")
    assert len(clean_eof) == len(unclosed_js) and len(masked_eof) == len(unclosed_js)
    eof_counts, _ = extract_polyglot_test_metrics(unclosed_js, "js_ts")
    assert eof_counts == {"eof": 1}

    # Barra invertida no último caractere de string não fechada não pode estourar índice nem inflar tamanho
    trailing_bs = 'test("bs", () => { const s = "\\'
    clean_bs, masked_bs = _strip_comments_and_mask_strings(trailing_bs, "js_ts")
    assert len(clean_bs) == len(trailing_bs) and len(masked_bs) == len(trailing_bs)

    # Rust lifetimes ('a), char literals ('}', '\'', '\\') e strings nao quebram balanceamento
    rust_src = (
        "#[tokio::test]\n"
        "pub async fn lifetime_fn<'a>(x: &'a str) -> Result<(), ()> {\n"
        "    let c = '}';\n"
        "    let q = '\\'';\n"
        "    let b = '\\\\';\n"
        "    let s = \"}\";\n"
        "    assert_eq!(x.len(), 1);\n"
        "    assert_ne!(c, q);\n"
        "    assert_ne!(b, q);\n"
        "    assert!(s.len() == 1);\n"
        "    Ok(())\n"
        "}\n"
        "#[test]\n"
        "fn escaped_brace_char() { let nl = '\\n'; assert!(nl == '\\n'); }\n"
        "#[test]\n"
        "fn single_escaped_only() { let nl = '\\n'; let extra = \"}\"; assert!(extra.len() == 1); }\n"
        "#[test]\n"
        "fn lifetime_before_assert<'a>(x: &'a str) { assert!(!x.is_empty()); }\n"
    )
    r_counts, r_tauts = extract_polyglot_test_metrics(rust_src, "rust")
    assert r_counts == {"lifetime_fn": 4, "escaped_brace_char": 1, "single_escaped_only": 1, "lifetime_before_assert": 1}
    assert r_tauts == []
    # Fronteiras de EOF para lifetimes/escapes em Rust (mata Add->Sub e Eq->NotEq em i+1 / i+2 / i+3)
    for eof_rust in ("fn a() { let x = '", "fn a() { let x = '\\", "fn a() { let x = '\\n"):
        c_r, m_r = _strip_comments_and_mask_strings(eof_rust, "rust")
        assert len(c_r) == len(eof_rust) and len(m_r) == len(eof_rust)
    _, m_lt = _strip_comments_and_mask_strings("fn f<'a, 'b>(s: &'a str) { let c = '\\n'; assert!(s.len() > 0); }", "rust")
    assert "'a, 'b" in m_lt and "\\n" not in m_lt and "assert!" in m_lt
    _, m_ml = _strip_comments_and_mask_strings('const s = "ab\ncd";', "js_ts")
    assert m_ml == 'const s = "  \n  ";'


def test_polyglot_policy_analyze_tautologies_and_syntax_summary() -> None:
    assert analyze_polyglot_test_body("expect(x).toBe(1); expect(true).toBe(true);", "js_ts") == (
        2,
        ["expect(true).toBe(true)"],
    )
    assert analyze_polyglot_test_body("assert!(true); assert_eq!(a, 2);", "rust") == (2, ["assert!(true)"])
    assert analyze_polyglot_test_body("assert.True(t, true); require.Equal(t, x, y);", "go") == (
        2,
        ["assert.True(t, true)"],
    )
    assert analyze_polyglot_test_body("Assert.Equal(5, 5); value.Should();", "csharp") == (2, ["Assert.Equal(5, 5)"])
    assert analyze_polyglot_test_body("anything()", "unknown") == (0, [])

    # Resumo AST tem prioridade sobre extração textual
    summary = {"tests": {"from_ast": 2, "zero_ast": 0}, "tautologies": ["assert!(true)", "Asserção tautológica já formatada"]}
    s_counts, s_tauts = extract_polyglot_test_metrics("ignored", "rust", syntax_summary=summary)
    assert s_counts == {"from_ast": 2, "zero_ast": 0}
    assert len(s_tauts) == 2

    viols = validate_polyglot_tests(
        "dir\\sub\\suite_test.rs",
        "ignored",
        "rust",
        existing_content="old",
        syntax_summary=summary,
        existing_syntax_summary={"tests": {"from_ast": 3, "removed_ast": 1}, "tautologies": []},
    )
    assert any("Asserção tautológica detectada em 'suite_test.rs': assert!(true)" == v for v in viols)
    assert any(v == "Asserção tautológica já formatada" for v in viols)
    assert any("Teste 'zero_ast' sem nenhuma asserção real em 'suite_test.rs'." == v for v in viols)
    assert any("Red-Green Lock: teste 'removed_ast' foi removido de 'suite_test.rs'." == v for v in viols)
    assert any(
        "Red-Green Lock: teste 'from_ast' teve asserções reduzidas de 3 para 2 em 'suite_test.rs'." == v for v in viols
    )


def test_polyglot_policy_unsupported_empty_and_boundary_counts() -> None:
    assert validate_polyglot_tests("tests/a.py", "def test_x(): pass", "python") == []
    assert extract_polyglot_test_metrics("fn x() {}", "unknown") == ({}, [])
    assert validate_polyglot_tests("tests/helper.ts", "export const x = 1;\n", "js_ts", existing_content="   \n") == []

    base = "test('same', () => { expect(a).toBe(1); expect(b).toBe(2); });\n"
    same_res = validate_polyglot_tests("tests/same.test.ts", base, "js_ts", existing_content=base)
    assert same_res == []

    # Redução exata de fronteira (2 -> 1) bloqueia; (2 -> 2) permite; conteúdo antigo vazio de testes não bloqueia
    reduced = "test('same', () => { expect(a).toBe(1); });\n"
    red_res = validate_polyglot_tests("tests/same.test.ts", reduced, "js_ts", existing_content=base)
    assert len(red_res) == 1 and "reduzidas de 2 para 1" in red_res[0]

    # Tautologia detectada diretamente por validate_polyglot_tests (sem syntax_summary) preserva texto formatado
    taut_js = "test('bad', () => { expect(1).toBe(1); });\n"
    taut_res = validate_polyglot_tests("tests/bad.test.ts", taut_js, "js_ts")
    assert taut_res == ["Asserção tautológica detectada em 'bad': expect(1).toBe(1)"]

    # Remoção total de todos os testes quando existia teste anterior dispara Red-Green Lock
    cleared_res = validate_polyglot_tests("tests/same.test.ts", "export const empty = 0;\n", "js_ts", existing_content=base)
    assert cleared_res == ["Red-Green Lock: teste 'same' foi removido de 'same.test.ts'."]

    # C# e Go com comentários de bloco e strings com chaves balanceadas
    go_src = 'package p\nfunc TestBrace(t *testing.T) {\n\ts := "}"\n\t/* } */\n\tif s != "}" { t.Fatalf("x") }\n}\n'
    cs_src = 'public class T {\n  [Theory]\n  public async Task Check() { var s = "}"; Assert.Equal("}", s); }\n}\n'
    assert validate_polyglot_tests("pkg/brace_test.go", go_src, "go") == []
    assert validate_polyglot_tests("Tests/CheckTests.cs", cs_src, "csharp") == []

    # Guarda AST polyglot: skipped_tests, famílias, catch vazio, erro de sintaxe e pureza de I/O
    from suite.policies.polyglot_ast_guard import validate_polyglot_guard

    assert validate_polyglot_guard("src/plain.py", "def f(): pass\n") == []
    ast_skip_viols = validate_polyglot_guard(
        "tests/ast_skip.test.ts",
        "test('clean', () => { expect(1).toBe(2); });\n",
        syntax_summary={"skipped_tests": ["it.skip"]},
    )
    assert any("it.skip" in v and "AST anti-reward-hacking" in v for v in ast_skip_viols)
    assert validate_polyglot_guard(
        "tests/ast_none.test.ts",
        "test('clean', () => { expect(1).toBe(2); });\n",
        syntax_summary={"tests": {"clean": 1}},
    ) == []
    assert any("Erro de sintaxe" in v for v in validate_polyglot_guard("src/a.rs", "fn a() {}", syntax_summary={"has_syntax_error": True, "error_line": 2}))
    assert any("catch" in v for v in validate_polyglot_guard("src/a.ts", "try { x(); } catch (e) {}"))
    assert any("t.Skip" in v for v in validate_polyglot_guard("pkg/a_test.go", "package p\nfunc TestX(t *testing.T){ t.Skip(\"s\") }"))
    assert any("ignore" in v for v in validate_polyglot_guard("tests/a_test.rs", "#[test]\n#[ignore]\nfn a(){ assert_eq!(1, 2); }"))
    assert any("Skip" in v for v in validate_polyglot_guard("Tests/ATests.cs", "[Fact(Skip=\"x\")]\npublic void A(){ Assert.Equal(1, x); }"))
    assert any("política pura" in v.lower() or "proib" in v.lower() for v in validate_polyglot_guard("src/a.rs", "// Role: policy\nuse std::fs;\n"))
    assert any("política pura" in v.lower() or "proib" in v.lower() for v in validate_polyglot_guard("src/a.go", "// Role: policy\nimport \"net/http\"\n"))
    assert any("política pura" in v.lower() or "proib" in v.lower() for v in validate_polyglot_guard("src/a.cs", "// Role: policy\nusing System.IO;\n"))
    assert any("política pura" in v.lower() or "proib" in v.lower() for v in validate_polyglot_guard("src/a.ts", "// Role: policy\n", syntax_summary={"imports": ["node:fs"]}))
    assert validate_polyglot_guard("src/a.go", "// Role: policy\npackage p\n") == []


def test_intmud_latin1_scan_disk_modules_and_code_ref_verification(tmp_path: Path) -> None:
    from suite.adapters.code_ref_disk_adapter import verify_code_refs_on_disk
    from suite.policies.code_hygiene_policy import CODE_EXTENSIONS
    assert ".int" in CODE_EXTENSIONS
    (ws := tmp_path / "intmud_ws").joinpath("mud", "aiye").mkdir(parents=True)
    (ws / "mud" / "aiye" / "economia.int").write_bytes("# Role: service\r\n\t# módulo econômico\r\n".encode("latin-1"))
    (ws / "mud" / "test_suite.INT").write_bytes("# Role: adapter\n# asserção de início\n".encode("latin-1"))
    (ws / "mud" / "fora.int").write_bytes(b"# Role: entity\n# fora\n")
    project_init(str(ws), source_roots=["mud/aiye", "mud/test_suite.INT"], test_roots=[])
    mods = {m["path"]: (m["role"], m["line_count"]) for m in scan_disk_modules(ws)}
    assert mods == {"mud/aiye/economia.int": ("service", 2), "mud/test_suite.INT": ("adapter", 2)}
    assert verify_code_refs_on_disk(ws, [("v[0].writer_ref", "mud/aiye/economia.int", 1, 2), ("v[0].test_ref", "mud/test_suite.INT", 1, 2)]) == []
    for rel, raw in (("mud/aiye/ctrl.int", b"# ok\n\xff\x01\n"), ("mud/aiye/del.int", b"# ok\n\xff\x7f\n"), ("mud/aiye/bad.py", b"# ok\n\xff\n")):
        (ws / rel).write_bytes(raw)
        assert (errs := verify_code_refs_on_disk(ws, [("v[0].writer_ref", rel, 1, 2)])) and "UTF-8" in errs[0]
