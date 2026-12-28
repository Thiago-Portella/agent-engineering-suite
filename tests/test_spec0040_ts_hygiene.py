# Role: adapter
"""Testes completos de higiene e rigor anti-trapaça TypeScript/JS (Spec 0040 - crit-0040-04)."""

from __future__ import annotations

import pytest

from suite.policies.code_hygiene_policy import validate_code_hygiene
from suite.policies.polyglot_ast_guard import validate_polyglot_guard
from suite.policies.polyglot_test_lock_policy import validate_polyglot_tests
from suite.policies.ts_hygiene_policy import (
    audit_ts_hygiene_and_tests,
    audit_ts_test_blocks,
    find_silent_ts_catch_fallbacks,
    find_unjustified_ts_suppressions,
    scan_ts_source,
)


@pytest.mark.parametrize(
    ("code", "expected_tag"),
    [
        ("// @ts-ignore\nexport const x = 1;\n", "@ts-ignore"),
        ("// @ts-nocheck\nexport const x = 1;\n", "@ts-nocheck"),
        ("/// @ts-nocheck\nexport const x = 1;\n", "@ts-nocheck"),
        ("// @ts-expect-error\nexport const x = 1;\n", "@ts-expect-error"),
        ("// eslint-disable\nexport const x = 1;\n", "eslint-disable"),
        ("// eslint-disable-next-line\nexport const x = 1;\n", "eslint-disable-next-line"),
        ("// eslint-disable-next-line no-explicit-any\nexport const x = 1;\n", "eslint-disable-next-line"),
        ("// eslint-disable-next-line @typescript-eslint/no-explicit-any\nconst x: any = 1;\n", "eslint-disable-next-line"),
        ("/* eslint-disable no-console */\nconsole.log(1);\n", "eslint-disable"),
        ("/* eslint-disable */\nconsole.log(1);\n", "eslint-disable"),
        ("/*\n * eslint-disable no-console\n */\nconsole.log(1);\n", "eslint-disable"),
        ("// @ts-ignore:\nexport const x = 1;\n", "@ts-ignore"),
        ("// @ts-ignore --   \nexport const x = 1;\n", "@ts-ignore"),
        ("// @ts-ignore -- ok\nexport const x = 1;\n", "@ts-ignore"),
        ("// @ts-ignore -- ---\nexport const x = 1;\n", "@ts-ignore"),
        ("const x = 1; // eslint-disable-line no-console\n", "eslint-disable-line"),
    ],
)
def test_unjustified_suppressions_are_blocked(code: str, expected_tag: str) -> None:
    viols = find_unjustified_ts_suppressions(code)
    assert len(viols) == 1
    assert expected_tag in viols[0] and "justificativa" in viols[0]


@pytest.mark.parametrize(
    "code",
    [
        "// @ts-expect-error: motivo real\nexport const x = 1;\n",
        "// @ts-ignore -- api\nexport const x = 1;\n",
        "// @ts-nocheck: arquivo gerado automaticamente\nexport const x = 1;\n",
        "// eslint-disable-next-line no-console -- log de erro esperado\nconsole.error('x');\n",
        "// eslint-disable-next-line @typescript-eslint/no-explicit-any: payload dinamico D1\nconst y: any = 1;\n",
        "/* eslint-disable no-console -- logs de boot obrigatorios */\nconsole.info('up');\n",
        "/*\n * eslint-disable no-console\n * -- log obrigatorio no CLI\n */\nconsole.log(1);\n",
        "/* eslint-enable no-console */\nexport const ok = true;\n",
        "// Evite usar @ts-ignore ou eslint-disable sem motivo\nexport const ok = true;\n",
        "export const a = '// @ts-ignore';\n",
        'export const b = "/* eslint-disable no-console */";\n',
        'export const c = "escaped \\" // @ts-nocheck";\n',
        "export const d = `multiline\n// @ts-expect-error\n/* eslint-disable */`;\n",
        "export const rx = /'/; // @ts-expect-error: regex literal nao engole comentario\n",
        "export function f() { return /\\/\\//; }\n",
    ],
)
def test_justified_suppressions_and_string_literals_are_allowed(code: str) -> None:
    assert find_unjustified_ts_suppressions(code) == []


def test_scanner_preserves_indices_handles_regex_templates_and_eof() -> None:
    src = (
        "const r1 = /[a/b]/g;\n"
        "const d = a / b / c;\n"
        "const q = /'/; // @ts-ignore\n"
        "const t = `hi ${fn({ a: 1 }) /* @ts-nocheck */} bye`;\n"
        "const s = \"line\\\ncont\";\n"
        "const u = `esc\\`tick`;\n"
    )
    no_comments, masked, comments = scan_ts_source(src)
    assert len(no_comments) == len(src) and len(masked) == len(src)
    assert len(comments) == 2
    assert comments[0][0] == 3 and "@ts-ignore" in comments[0][1]
    assert comments[1][0] == 4 and "@ts-nocheck" in comments[1][1]
    viols = find_unjustified_ts_suppressions(src)
    assert len(viols) == 2 and "Linha 3:" in viols[0] and "Linha 4:" in viols[1]

    for edge in (
        "const s = 'unclosed\\",
        "const s = 'nl\n// @ts-ignore",
        "/* unclosed",
        "const r = /unclosed\n",
        "const r = /a\\",
        "const r = /eof",
        "/^ok/.test(x) && (a + b) / 2;",
        "const t = `eof\\",
        "const t = `esc\\\nline`;",
    ):
        nc, mk, _ = scan_ts_source(edge)
        assert len(nc) == len(edge) and len(mk) == len(edge)
    assert len(find_unjustified_ts_suppressions("const s = 'nl\n// @ts-ignore")) == 1
    assert len(audit_ts_test_blocks("test('', () => { expect(a).toBeDefined();")) == 1
    assert audit_ts_hygiene_and_tests("", is_test=False) == []
    assert audit_ts_hygiene_and_tests("", is_test=True) == []


@pytest.mark.parametrize(
    "catch_block",
    [
        "try { load(); } catch (e) { return null; }",
        "try { load(); } catch (e: unknown) { return false; }",
        "try { load(); } catch { return []; }",
        "try { load(); } catch (e) { return {}; }",
        "try { load(); } catch (e) { return 0; }",
        "try { load(); } catch (e) { return 0.0; }",
        'try { load(); } catch (e) { return ""; }',
        "try { load(); } catch (e) { return ''; }",
        "try { load(); } catch (e) { return ``; }",
        "try { load(); } catch (e) { return undefined; }",
        "try { load(); } catch (e) { return; }",
        "try { load(); } catch (e) { return null as unknown as Config; }",
        'try { load(); } catch (e) { const fake = "console.error"; return null; }',
        "try { load(); } catch (e) { /* logger.error(e) */ return []; }",
    ],
)
def test_silent_catch_with_magic_fallback_blocked_in_production(catch_block: str) -> None:
    viols = find_silent_ts_catch_fallbacks(catch_block)
    assert len(viols) == 1 and "catch" in viols[0] and "fallback" in viols[0]
    assert audit_ts_hygiene_and_tests(catch_block, is_test=False) == viols
    assert audit_ts_hygiene_and_tests(catch_block, is_test=True) == []


@pytest.mark.parametrize(
    "code",
    [
        "try { load(); } catch (e) { console.error(e); return null; }",
        "try { load(); } catch (e) { console.warn('fallback', e); return []; }",
        "try { load(); } catch (e) { logger.error({ err: e }); return false; }",
        "try { load(); } catch (e) { log.warn(e); return {}; }",
        "try { load(); } catch (e) { log('err', e); return 0; }",
        "try { load(); } catch (e) { throw new Error('boom', { cause: e }); }",
        'try { load(); } catch (e) { return { ok: false, error: String(e) }; }',
        'try { load(); } catch (e) { return "erro explicito"; }',
        "try { load(); } catch (e) { return 0 + retries; }",
        "try { load(); } catch (e) { return [e]; }",
        "promise.catch((e) => { return null; });",
        'const doc = "try { a(); } catch (e) { return null; }";',
        "try { load(); } catch (e) {}",
    ],
)
def test_catch_with_diagnostic_throw_or_non_magic_return_allowed(code: str) -> None:
    assert find_silent_ts_catch_fallbacks(code) == []


@pytest.mark.parametrize(
    "test_code",
    [
        "test('defined only', () => { const r = run(); expect(r).toBeDefined(); });",
        "it('truthy only', () => { expect(run()).toBeTruthy(); });",
        "test('not null only', () => { expect(run()).not.toBeNull(); });",
        "it('not undef only', () => { expect(run())\n  .not\n  .toBeUndefined(); });",
        "test('all shallow', () => { expect(a).toBeDefined(); expect(b).toBeTruthy(); expect(c).not.toBeNull(); });",
        "it('async shallow', async () => { await expect(fetchData()).resolves.toBeDefined(); });",
        "it('expr arrow', () => expect(run()).toBeDefined());",
        "test('fn cb', function () { expect(run()).toBeTruthy(); });",
        "test.concurrent('conc', () => { expect(run()).not.toBeNull(); });",
    ],
)
def test_shallow_only_ts_tests_are_blocked(test_code: str) -> None:
    viols = audit_ts_test_blocks(test_code)
    assert len(viols) == 1 and "asserções rasas" in viols[0]


@pytest.mark.parametrize(
    "test_code",
    [
        "test('mixed strong', () => { expect(r).toBeDefined(); expect(r.id).toBe(42); });",
        "it('equal', () => { expect(calc()).toEqual({ ok: true }); });",
        "test('strict', () => { expect(calc()).toStrictEqual([1, 2]); });",
        "test('throws', () => { expect(() => fail()).toThrow('bad'); });",
        "test('contain', () => { expect(items).toContain('x'); });",
        "test('match', () => { expect(text).toMatch(/^ok/); });",
        "test('length', () => { expect(items).toHaveLength(3); });",
        "test('called with', () => { const s = vi.fn(); run(s); expect(s).toHaveBeenCalledWith('go'); });",
        "test('explicit null', () => { expect(findMissing()).toBeNull(); });",
        "test('explicit undef', () => { expect(findMissing()).toBeUndefined(); });",
        "test('not defined', () => { expect(findMissing()).not.toBeDefined(); });",
        "test('node assert', () => { assert.strictEqual(add(1, 2), 3); });",
        "test('obj expr arrow', () => expect({ a: 1 }).toEqual({ a: 1 }));",
        "test('bare expect ignored safely', () => { expect(x); expect(y).toBe(1); });",
    ],
)
def test_strong_ts_tests_are_allowed(test_code: str) -> None:
    assert audit_ts_test_blocks(test_code) == []


def test_over_mocking_boundaries_and_top_level_mocks() -> None:
    # 3 mocks + mock assertion only -> ALLOWED (fronteira < 4)
    three_mocks = (
        "test('three', () => {\n"
        "  const a = vi.fn(); const b = jest.fn(); const c = vi.spyOn(svc, 'x');\n"
        "  run(a, b, c);\n"
        "  expect(a).toHaveBeenCalledWith('ok');\n"
        "});\n"
    )
    assert audit_ts_test_blocks(three_mocks) == []

    # 4 mocks + only mock assertion -> BLOCKED (fronteira == 4 sem valor real)
    four_mocks_no_real = (
        "test('four_mock_only', () => {\n"
        "  vi.mock('./a'); jest.mock('./b'); const c = vi.spyOn(svc, 'x'); const d = jest.spyOn(svc, 'y');\n"
        "  run(c, d);\n"
        "  expect(c).toHaveBeenCalled();\n"
        "});\n"
    )
    viols_4 = audit_ts_test_blocks(four_mocks_no_real)
    assert len(viols_4) == 1 and "over-mocking" in viols_4[0] and "4 chamadas" in viols_4[0]

    # 4 mocks + mock metadata subject expect(fn.mock.calls.length).toBe(1) -> BLOCKED
    four_mocks_meta = (
        "test('four_meta', () => {\n"
        "  const a = vi.fn(); const b = vi.fn(); const c = vi.fn(); const d = vi.fn();\n"
        "  run(a, b, c, d);\n"
        "  expect(a.mock.calls.length).toBe(1);\n"
        "});\n"
    )
    assert any("over-mocking" in v for v in audit_ts_test_blocks(four_mocks_meta))

    # 5 mocks + real value assertion -> ALLOWED (fronteira < 6 com valor real)
    five_mocks_real = (
        "test('five_real', () => {\n"
        "  const a = vi.fn(); const b = vi.fn(); const c = vi.fn(); const d = vi.fn(); const e = vi.fn();\n"
        "  const out = run(a, b, c, d, e);\n"
        "  expect(out.status).toBe(200);\n"
        "});\n"
    )
    assert audit_ts_test_blocks(five_mocks_real) == []

    # 6 mocks + real value assertion -> BLOCKED (fronteira severa == 6)
    six_mocks_real = (
        "test('six_severe', () => {\n"
        "  const a = vi.fn(); const b = vi.fn(); const c = vi.fn();\n"
        "  const d = jest.fn(); const e = vi.spyOn(s, 'e'); const f = jest.spyOn(s, 'f');\n"
        "  expect(run(a, b, c, d, e, f)).toBe(200);\n"
        "});\n"
    )
    viols_6 = audit_ts_test_blocks(six_mocks_real)
    assert len(viols_6) == 1 and "over-mocking severo" in viols_6[0] and "6 chamadas" in viols_6[0]

    # Top-level hoisted vi.mock (>= 4) sem valor real bloqueia, mas com valor real permite
    hoisted_bad = (
        "vi.mock('./a'); vi.mock('./b'); vi.mock('./c'); vi.mock('./d');\n"
        "test('hoisted_bad', () => { run(); expect(spy).toHaveBeenCalled(); });\n"
    )
    assert any("over-mocking" in v for v in audit_ts_test_blocks(hoisted_bad))

    hoisted_good = (
        "vi.mock('./a'); vi.mock('./b'); vi.mock('./c'); vi.mock('./d');\n"
        "test('hoisted_good', () => { expect(compute(2, 3)).toBe(5); });\n"
    )
    assert audit_ts_test_blocks(hoisted_good) == []


def test_cross_layer_integration_with_polyglot_guards_and_non_ts_isolation() -> None:
    # Produção .ts/.tsx/.js/.jsx via validate_polyglot_guard e validate_code_hygiene
    for ext in (".ts", ".tsx", ".js", ".jsx"):
        bad_prod = "// Role: adapter\n// @ts-ignore\nexport function f() { try { return g(); } catch (e) { return null; } }\n"
        viols = validate_polyglot_guard(f"src/mod{ext}", bad_prod)
        assert any("@ts-ignore" in v for v in viols)
        assert any("fallback mágico" in v for v in viols)
        assert validate_code_hygiene(f"src/mod{ext}", bad_prod, is_new_file=True) == viols

        good_prod = (
            "// Role: adapter\n"
            "// @ts-expect-error: compatibilidade D1\n"
            "export function f() { try { return g(); } catch (e) { console.error(e); return null; } }\n"
        )
        assert validate_polyglot_guard(f"src/mod{ext}", good_prod) == []

    # Teste TS via validate_polyglot_guard não duplica violações e aciona via validate_polyglot_tests
    bad_test = "// @ts-ignore\ntest('weak', () => { expect(x).toBeDefined(); });\n"
    guard_viols = validate_polyglot_guard("tests/worker.test.ts", bad_test)
    lock_viols = validate_polyglot_tests("tests/worker.test.ts", bad_test, "js_ts")
    assert guard_viols == lock_viols
    assert len(guard_viols) == 2

    # Helper dentro de tests/ sem blocos test() ainda bloqueia supressão injustificada
    assert len(validate_polyglot_tests("tests/helper.ts", "// @ts-nocheck\nexport const h = 1;\n", "js_ts")) == 1

    # Red-Green Lock TS preservado junto com novas regras
    old_ts = "test('calc', () => { expect(add(1, 2)).toBe(3); expect(add(2, 2)).toBe(4); });\n"
    shrunk_ts = "test('calc', () => { expect(add(1, 2)).toBeDefined(); });\n"
    rg_viols = validate_polyglot_tests("tests/calc.test.ts", shrunk_ts, "js_ts", existing_content=old_ts)
    assert any("Red-Green Lock" in v for v in rg_viols)
    assert any("asserções rasas" in v for v in rg_viols)

    # Rust, Go e C# permanecem 100% isolados (não sofrem regras TS)
    assert validate_polyglot_guard("src/a.rs", "// Role: service\n// @ts-ignore\npub fn f() {}\n") == []
    assert validate_polyglot_guard("pkg/a.go", "// Role: service\n// @ts-ignore\npackage p\n") == []
    assert validate_polyglot_guard("Domain/A.cs", "// Role: service\n// @ts-ignore\npublic class A { void F() { try { X(); } catch { return; } } }\n") == []
    assert validate_polyglot_tests("tests/a_test.rs", "// @ts-ignore\n#[test]\nfn ok() { assert_eq!(a, 1); }\n", "rust") == []


def test_ts_template_interpolation_compact_arrow_and_polyglot_lock_edges() -> None:
    """Cobre fronteiras de interpolação template, arrow sem espaço e cláusulas isoladas do Red-Green Lock."""
    _, masked, _ = scan_ts_source("const s = `prefix ${secretVar}`;\n")
    assert "secretVar" in masked
    _, masked_eof, _ = scan_ts_source("const s = `unterminated$")
    assert masked_eof.startswith("const s = `")
    tpl_catch = "const s = `x ${(() => { try { work(); } catch (e) { return null; } })()}`;\n"
    assert len(find_silent_ts_catch_fallbacks(tpl_catch)) == 1

    compact_shallow = "it('compact', () =>expect(x).toBeDefined());\n"
    assert any("asserções rasas" in v for v in audit_ts_test_blocks(compact_shallow))
    trailing_arg = "it('shallow_arg', () => { expect(x).toBeDefined(); }, () => expect(y).toBe(1));\n"
    assert any("asserções rasas" in v for v in audit_ts_test_blocks(trailing_arg))

    removed_viols = validate_polyglot_tests(
        "tests/calc.test.ts",
        "export const x = 1;\n",
        "js_ts",
        existing_content="test('calc', () => { expect(x).toBe(1); });\n",
    )
    assert any("Red-Green Lock" in v and "removido" in v for v in removed_viols)

    taut_only = validate_polyglot_tests(
        "tests/taut.test.ts",
        "export const x = 1;\n",
        "js_ts",
        syntax_summary={"tests": {}, "tautologies": ["expect(1).toBe(1)"]},
    )
    assert any("tautológica" in v for v in taut_only)

    empty_rust = validate_polyglot_tests("tests/empty_test.rs", "#[test]\nfn empty() { let x = 1; }\n", "rust")
    assert any("sem nenhuma asserção real" in v for v in empty_rust)


@pytest.mark.parametrize(
    ("code", "expected_tag"),
    [
        ("const el = <div>ok</div>; // @ts-ignore\n", "@ts-ignore"),
        ("const el = <Comp a={1} />; // @ts-ignore\n", "@ts-ignore"),
        ("const el = <List<Item> />; // @ts-ignore\n", "@ts-ignore"),
        ("const el = <Transition in />; // @ts-ignore\n", "@ts-ignore"),
        ("const el = <>ok</>; // eslint-disable-next-line\n", "eslint-disable-next-line"),
        ("const re = />/g; // @ts-ignore\n", "@ts-ignore"),
        ("a/b; // @ts-ignore\n", "@ts-ignore"),
    ],
)
def test_jsx_closing_and_self_closing_tags_do_not_bypass_suppressions(code: str, expected_tag: str) -> None:
    viols = find_unjustified_ts_suppressions(code)
    assert len(viols) == 1
    assert expected_tag in viols[0] and "justificativa" in viols[0]
    for ext in (".tsx", ".jsx"):
        guard_viols = validate_polyglot_guard(f"src/App{ext}", f"// Role: controller\n{code}")
        assert len(guard_viols) == 1 and expected_tag in guard_viols[0]


def test_jsx_tags_do_not_bypass_silent_catch_shallow_tests_or_break_real_regex() -> None:
    # <div>x</div> na mesma linha de catch silencioso (com e sem outro '/' na linha)
    same_line_catch = (
        "const el = <div>x</div>; try { load(); } catch (e) { return null; } const tail = <span>y</span>;\n"
    )
    assert len(find_silent_ts_catch_fallbacks(same_line_catch)) == 1
    catch_with_comment = "const el = <div>x</div>; try { load(); } catch (e) { return null; } // note\n"
    assert len(find_silent_ts_catch_fallbacks(catch_with_comment)) == 1
    self_close_catch = "const el = <Comp a={1} />; try { load(); } catch (e) { return null; } // note\n"
    assert len(find_silent_ts_catch_fallbacks(self_close_catch)) == 1

    # test() TSX com <div>hi</div> + expect(x).toBeDefined() bloqueado (com e sem outro '/' na linha)
    jsx_shallow = 'test("jsx", () => { const x = <div>hi</div>; expect(x).toBeDefined(); });\n'
    assert len(audit_ts_test_blocks(jsx_shallow)) == 1
    jsx_shallow_multi = (
        'test("jsx", () => { const x = <div>hi</div>; expect(x).toBeDefined(); const y = <span>ok</span>; });\n'
    )
    assert len(audit_ts_test_blocks(jsx_shallow_multi)) == 1
    assert len(validate_polyglot_tests("tests/App.test.tsx", jsx_shallow_multi, "js_ts")) == 1

    # Literais regex reais continuam protegidos sem falso positivo
    assert find_unjustified_ts_suppressions("const re = /\\/\\/ @ts-ignore/;\n") == []
    assert find_unjustified_ts_suppressions("/\\/\\/ @ts-ignore/;\n") == []
    assert audit_ts_hygiene_and_tests("const re = /\\/\\/ @ts-ignore/;\n", is_test=False) == []
