# Role: adapter
"""Testes da Spec 0040 (crit-0040-05 e crit-0040-07): code_intel TS moderno e autodescoberta híbrida."""

from __future__ import annotations

from pathlib import Path

import pytest

from suite.adapters.code_intel_parser_adapter import parse_code_file
from suite.adapters.module_scanner_adapter import _iter_safe_subdirs, scan_disk_modules
from suite.services.code_intel_service import run_code_intel
from suite.services.project_db_service import project_init, project_query, project_sync_modules


def test_crit0040_05_ts_type_alias_arrow_and_function_expression_exact_lines() -> None:
    """crit-0040-05: extrai type_alias_declaration, arrow_function e function_expression com linha exata."""
    ts_src = (
        "// Role: controller\n"
        "export type LicenseToken = { id: string; exp: number };\n"
        "type PlanTier = 'free' | 'pro';\n"
        "export type ResultBox<T> = { ok: boolean; data: T };\n"
        "export const handleAsaasWebhook = async (ctx: Context) => {\n"
        "  return parseToken(ctx.body);\n"
        "};\n"
        "const parseToken = function(raw: string): LicenseToken {\n"
        "  return { id: raw.trim(), exp: 99 };\n"
        "};\n"
        "const parseNamed = function innerParse(raw: string): string {\n"
        "  return raw;\n"
        "};\n"
        "const asyncVerify = async function(raw: string): Promise<boolean> {\n"
        "  return raw.length > 0;\n"
        "};\n"
        "export const MAX_RETRIES = 3;\n"
        "let pendingToken: string;\n"
        "const mapped = [1, 2].map((item) => item + 1);\n"
        "const { destructured } = (() => ({ destructured: 1 }))();\n"
        "const { destructuredFn } = () => 1;\n"
        "const x = () => 1;\n"
    )
    parsed = parse_code_file("cloud/api/src/webhook_controller.ts", ts_src)
    assert parsed["language"] == "typescript"

    sym_map = {(s["name"], s["kind"]): s["line"] for s in parsed["symbols"]}
    assert sym_map[("LicenseToken", "class")] == 2
    assert sym_map[("PlanTier", "class")] == 3
    assert sym_map[("ResultBox", "class")] == 4
    assert sym_map[("handleAsaasWebhook", "function")] == 5
    assert sym_map[("parseToken", "function")] == 8
    assert sym_map[("parseNamed", "function")] == 11
    assert sym_map[("asyncVerify", "function")] == 14

    extracted_names = {s["name"] for s in parsed["symbols"]}
    for non_symbol in ("MAX_RETRIES", "pendingToken", "mapped", "destructured", "destructuredFn", "x"):
        assert non_symbol not in extracted_names


def test_crit0040_05_tsx_js_jsx_variants_and_blast_radius_cross_boundary(tmp_path: Path) -> None:
    """crit-0040-05: extrai símbolos em .tsx/.js/.jsx e alimenta repo_map e blast_radius cross-boundary."""
    tsx_src = (
        "// Role: controller\n"
        "export type ButtonProps = { label: string };\n"
        "export const PrimaryButton = ({ label }: ButtonProps) => <button>{label}</button>;\n"
    )
    tsx_parsed = parse_code_file("cloud/web/src/PrimaryButton.tsx", tsx_src)
    assert tsx_parsed["language"] == "tsx"
    assert {(s["name"], s["kind"], s["line"]) for s in tsx_parsed["symbols"]} == {
        ("ButtonProps", "class", 2),
        ("PrimaryButton", "function", 3),
    }

    js_src = (
        "// Role: adapter\n"
        "export const fetchLicenseStatus = async (req) => req.ok;\n"
        "const legacySign = function(payload) { return payload; };\n"
    )
    js_parsed = parse_code_file("cloud/api/src/client.js", js_src)
    assert js_parsed["language"] == "javascript"
    assert {(s["name"], s["kind"], s["line"]) for s in js_parsed["symbols"]} == {
        ("fetchLicenseStatus", "function", 2),
        ("legacySign", "function", 3),
    }

    jsx_src = (
        "// Role: controller\n"
        "export const StatusBadge = (props) => <span>{props.text}</span>;\n"
    )
    jsx_parsed = parse_code_file("cloud/web/src/StatusBadge.jsx", jsx_src)
    assert jsx_parsed["language"] == "javascript"
    assert {(s["name"], s["kind"], s["line"]) for s in jsx_parsed["symbols"]} == {
        ("StatusBadge", "function", 2),
    }

    ws, pdata = tmp_path / "ws_ts_intel", tmp_path / "pdata_ts_intel"
    (ws / "cloud" / "api" / "src").mkdir(parents=True)
    (ws / "cloud" / "web" / "src").mkdir(parents=True)
    (ws / "cloud" / "api" / "src" / "types.ts").write_text(
        "// Role: value\nexport type LicenseToken = { id: string };\n",
        encoding="utf-8",
    )
    (ws / "cloud" / "api" / "src" / "webhook.ts").write_text(
        "// Role: controller\n"
        "import type { LicenseToken } from './types';\n"
        "export const handleAsaasWebhook = async (tok: LicenseToken) => tok.id;\n",
        encoding="utf-8",
    )
    (ws / "cloud" / "api" / "src" / "router.ts").write_text(
        "// Role: controller\n"
        "import { handleAsaasWebhook } from './webhook';\n"
        "export function dispatch(tok: any) { return handleAsaasWebhook(tok); }\n",
        encoding="utf-8",
    )
    (ws / "cloud" / "api" / "wrangler.toml").write_text(
        'name = "explora-api"\nroute_handler = "handleAsaasWebhook"\n',
        encoding="utf-8",
    )

    rmap = run_code_intel(str(ws), mode="repo_map", max_lines=40, data_dir=str(pdata))
    assert rmap["ok"] is True
    assert "LicenseToken:2" in rmap["text"]
    assert "handleAsaasWebhook:3" in rmap["text"]

    blast_fn = run_code_intel(str(ws), mode="blast_radius", symbol="handleAsaasWebhook", data_dir=str(pdata))
    assert blast_fn["ok"] is True
    assert blast_fn["definitions"] == [
        {
            "file": "cloud/api/src/webhook.ts",
            "line": 3,
            "kind": "function",
            "symbol": "handleAsaasWebhook",
            "location": "cloud/api/src/webhook.ts:3",
        }
    ]
    assert any(r["file"] == "cloud/api/src/router.ts" and r["line"] == 3 for r in blast_fn["code_references"])
    assert not any(r["file"] == "cloud/api/src/webhook.ts" and r["line"] == 3 for r in blast_fn["code_references"])
    assert any(c["file"] == "cloud/api/wrangler.toml" and c["line"] == 2 for c in blast_fn["config_references"])

    blast_type = run_code_intel(str(ws), mode="blast_radius", file_path="cloud/api/src/types.ts", data_dir=str(pdata))
    assert blast_type["ok"] is True
    assert any(d["symbol"] == "LicenseToken" and d["line"] == 2 for d in blast_type["definitions"])
    assert any(r["file"] == "cloud/api/src/webhook.ts" and r["symbol"] == "LicenseToken" for r in blast_type["code_references"])


def test_crit0040_07_ts_js_role_inference_by_suffix_directory_and_explicit_header(tmp_path: Path) -> None:
    """crit-0040-07: infere papel U7 em .ts/.tsx/.js/.jsx por sufixo, diretório e prioridade de // Role:."""
    ws = tmp_path / "ws_ts_roles"
    files = {
        "src/license_policy.ts": "export const ok = true;\n",
        "src/asaas_adapter.ts": "export const send = () => true;\n",
        "src/billing_service.ts": "export const charge = () => true;\n",
        "src/webhook_controller.tsx": "export const View = () => null;\n",
        "src/plan_entity.js": "export const plan = {};\n",
        "src/token_value.jsx": "export const tok = {};\n",
        "src/mailer_port.ts": "export interface Mailer {}\n",
        "src/billing.policy.ts": "export const rate = 1;\n",
        "src/cache-adapter.ts": "export const hit = true;\n",
        "src/policies/pricing.ts": "export const price = 10;\n",
        "src/adapters/d1_client.ts": "export const query = () => [];\n",
        "src/controllers/routes.tsx": "export const routes = [];\n",
        "src/entities/account.js": "export const acc = {};\n",
        "src/values/claim.jsx": "export const claim = {};\n",
        "src/ports/storage.ts": "export interface Storage {}\n",
        "src/adapters/override_policy.ts": "// Role: controller\nexport const ctrl = 1;\n",
        "src/index.ts": "export const boot = 1;\n",
    }
    for rel, body in files.items():
        target = ws / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8")

    roles = {m["path"]: m["role"] for m in scan_disk_modules(ws)}
    assert roles == {
        "src/license_policy.ts": "policy",
        "src/asaas_adapter.ts": "adapter",
        "src/billing_service.ts": "service",
        "src/webhook_controller.tsx": "controller",
        "src/plan_entity.js": "entity",
        "src/token_value.jsx": "value",
        "src/mailer_port.ts": "port",
        "src/billing.policy.ts": "policy",
        "src/cache-adapter.ts": "adapter",
        "src/policies/pricing.ts": "policy",
        "src/adapters/d1_client.ts": "adapter",
        "src/controllers/routes.tsx": "controller",
        "src/entities/account.js": "entity",
        "src/values/claim.jsx": "value",
        "src/ports/storage.ts": "port",
        "src/adapters/override_policy.ts": "controller",
        "src/index.ts": "service",
    }


def test_crit0040_07_hybrid_monorepo_autodiscovery_exclusions_and_project_sync(tmp_path: Path) -> None:
    """crit-0040-07: monorepo híbrido Python+TS sem source_roots descobre até 2 níveis, exclui testes/skip dirs e sincroniza no DB."""
    ws = tmp_path / "ws_hybrid"
    expected_prod = {
        "src/desktop_policy.py": ("def score() -> int:\n    return 1\n", "policy"),
        "src/test_runner_service.ts": ("export const run = () => true;\n", "service"),
        "tools/dev_adapter.py": ("def check() -> int:\n    return 0\n", "adapter"),
        "api/src/health_controller.ts": ("export const ok = () => 'ok';\n", "controller"),
        "cloud/api/src/webhook_controller.ts": ("export const handle = () => 200;\n", "controller"),
        "cloud/api/src/policies/license.ts": ("export const valid = () => true;\n", "policy"),
        "cloud/api/src/d1_adapter.ts": ("export const exec = () => [];\n", "adapter"),
        "cloud/web/src/App.tsx": ("// Role: controller\nexport const App = () => <main />;\n", "controller"),
        "cloud/web/src/token_value.jsx": ("export const tok = 1;\n", "value"),
        "packages/core/src/plan_entity.js": ("export const plan = {};\n", "entity"),
    }
    excluded_files = (
        "root_loose.ts",
        "mud/aiye/combat.int",
        "a/b/c/src/too_deep_policy.ts",
        "cloud/api/src/webhook.test.ts",
        "cloud/api/src/webhook.spec.ts",
        "cloud/web/src/App.test.tsx",
        "cloud/api/src/__tests__/mock_d1.ts",
        "cloud/api/src/tests/helpers.ts",
        "tests/fixtures/src/fixture_policy.ts",
        "node_modules/pkg/src/dep_service.ts",
        ".venv/lib/src/site_policy.py",
        ".tmp/scratch/src/temp_adapter.ts",
        "dist/api/src/compiled.js",
        "build/web/src/bundle.js",
        ".hidden/app/src/secret.ts",
        "cloud/node_modules/src/nested_dep.ts",
        "cloud/dist/src/nested_dist.js",
        "cloud/api/src/node_modules/inner_dep.ts",
    )
    for rel, (body, _) in expected_prod.items():
        p = ws / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")
    for rel in excluded_files:
        p = ws / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("// Role: service\nexport const ignored = 1;\n", encoding="utf-8")

    # Sem project.db configurado: autodescoberta encontra somente os módulos de produção esperados
    scanned = {m["path"]: m["role"] for m in scan_disk_modules(ws)}
    assert scanned == {rel: role for rel, (_, role) in expected_prod.items()}

    # Com project_init sem source_roots explícito: project_sync_modules persiste Python + TS no project.db
    init_res = project_init(str(ws), name="hybrid-monorepo", stack="hybrid")
    assert init_res["ok"] is True
    sync_res = project_sync_modules(str(ws))
    assert sync_res["ok"] is True

    db_rows = project_query(str(ws), sql="SELECT path, role FROM modules ORDER BY path;")["rows"]
    db_map = {str(r["path"]): str(r["role"]) for r in db_rows}
    assert db_map == {rel: role for rel, (_, role) in expected_prod.items()}

    # Com source_roots=[] explícito, autodescoberta permanece desabilitada (retrocompatibilidade)
    project_init(str(ws), name="hybrid-monorepo", source_roots=[])
    assert scan_disk_modules(ws) == []


def test_iter_safe_subdirs_skips_regular_files_and_symlinks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Garante descarte de arquivos regulares e symlinks ao descobrir subdiretórios seguros."""
    (tmp_path / "README.md").write_text("doc\n", encoding="utf-8")
    real_dir = tmp_path / "cloud"
    real_dir.mkdir()
    link_dir = tmp_path / "linked"
    link_dir.mkdir()

    monkeypatch.setattr(Path, "is_symlink", lambda self: self == link_dir)

    assert _iter_safe_subdirs(tmp_path) == [real_dir]
