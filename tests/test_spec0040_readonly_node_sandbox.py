# Role: adapter
"""Testes TDD da Spec 0040 (crit-0040-06): sandbox read-only para monorepos Node/TypeScript."""

from __future__ import annotations

import time
from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st

from suite.adapters.presence_graph_adapter import PresenceGraphAdapter
from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.repo_root_adapter import resolve_repo_root
from suite.policies.readonly_command_policy import (
    FORBIDDEN_UNQUOTED_TOKEN_RE,
    SHELL_CHAIN_OR_INLINE_RE,
    is_safe_readonly_command,
)
from suite.policies.readonly_node_policy import validate_readonly_node_runner
from suite.services.verification_service import process_pre_tool_gate

_SEG = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789_-", min_size=1, max_size=8).filter(
    lambda s: not s.startswith("-")
    and not SHELL_CHAIN_OR_INLINE_RE.search(s)
    and not FORBIDDEN_UNQUOTED_TOKEN_RE.search(s)
)
_REL_DIR = st.lists(_SEG, min_size=1, max_size=3).map("/".join)
_PKG_NAME = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789._-", min_size=1, max_size=10).filter(
    lambda s: s[0].isalnum()
    and ".." not in s
    and not SHELL_CHAIN_OR_INLINE_RE.search(s)
    and not FORBIDDEN_UNQUOTED_TOKEN_RE.search(s)
)


def test_validate_readonly_node_runner_returns_none_for_non_node_and_invalid_heads() -> None:
    non_node_cases: tuple[object, ...] = (
        [],
        ["git", "status"],
        ["pytest", "-q"],
        ["cargo", "test"],
        ["go", "test", "./..."],
        ["dotnet", "test"],
        ["rg", "foo", "src"],
        ["node", "app.js"],
        ["bun", "test"],
        ["./npm", "test"],
        ["C:/tools/npm.cmd", "test"],
        [" npm", "test"],
        ["npm ", "test"],
        [123, "test"],
        "npm test",
    )
    for case in non_node_cases:
        assert validate_readonly_node_runner(case) is None, case  # type: ignore[arg-type] -- valida fail-closed para entradas não-lista/não-str


def test_readonly_node_runners_allow_strict_monorepo_commands_cross_layer() -> None:
    allowed_cmds = (
        "npm test",
        "npm.cmd test",
        "npm --prefix cloud/api test",
        "npm.cmd --prefix cloud/api test",
        "npm --prefix=cloud/api test -- --run --silent",
        "npm --prefix ./cloud/api/ test --reporter=dot tests/a.test.ts",
        r"npm --prefix cloud\api test --bail --no-color --passWithNoTests",
        'npm --prefix cloud/api test -t "should sum ~values"',
        "pnpm test",
        "pnpm.cmd test",
        "pnpm --dir cloud/api test",
        "pnpm --dir=cloud/api test --silent",
        "pnpm --filter @exploramapa/api test",
        "pnpm --filter=@exploramapa/api test",
        "pnpm --filter api test --reporter verbose",
        "pnpm --dir cloud --filter api --filter @exploramapa/web test -- --reporter=json",
        "pnpm --filter @org.br/web-v2 --dir ./cloud/web test",
        "yarn test",
        "yarn.cmd test",
        "yarn --cwd cloud/web test",
        "yarn --cwd=cloud/web test --bail --no-color",
        "yarn --cwd ./cloud/web test tests/app.spec.ts",
        "npx vitest run",
        "npx.cmd vitest --run",
        "npx vitest run --reporter=verbose",
        "npx vitest --run --silent --bail --passWithNoTests --no-color",
        "npx vitest run -- --silent",
        'npx vitest run -t "calc sum"',
        "npx vitest run --testNamePattern=sum tests/calc.test.ts",
        "npx tsc --noEmit",
        "npx.cmd tsc --noEmit",
        "npx tsc --noEmit -p cloud/api",
        "npx tsc --noEmit --project cloud/api/tsconfig.json",
        "npx tsc --noEmit -p=cloud/api/tsconfig.json",
        "npx tsc --noEmit --project=cloud/api",
        "npx tsc -p cloud/api --noEmit",
        "npx tsc --noEmit --skipLibCheck -p cloud/api",
        "npx tsc --noEmit -p .",
    )
    for cmd in allowed_cmds:
        assert is_safe_readonly_command(cmd) is True, cmd

    # Pipelines PowerShell somente-leitura após comandos Node seguros.
    assert is_safe_readonly_command("npm --prefix cloud/api test | Select-Object -First 20") is True
    assert is_safe_readonly_command("npx tsc --noEmit -p cloud/api | Measure-Object -Line") is True
    assert is_safe_readonly_command("npm --prefix cloud/api test | Out-File pwn.txt") is False
    assert is_safe_readonly_command("npx tsc --noEmit | tee out.txt") is False

    # Paridade direta em validate_readonly_node_runner (inclusive bordas ASCII/UTF-8 seguras).
    assert validate_readonly_node_runner(["npm", "--prefix", "cloud/api", "test", "-t", "sum ~ok \u00a0x"]) is True
    assert validate_readonly_node_runner(["pnpm.cmd", "--dir", "cloud/api", "test"]) is True
    assert validate_readonly_node_runner(["yarn.cmd", "--cwd", "cloud/web", "test"]) is True
    assert validate_readonly_node_runner(["npx.cmd", "tsc", "--noEmit", "--project", "cloud/api/tsconfig.json"]) is True


def test_readonly_node_runners_block_adversarial_flags_paths_and_mutations() -> None:
    blocked_cmds = (
        # Runner sem subcomando ou subcomandos mutáveis
        "npm",
        "npx",
        "pnpm",
        "yarn",
        "npm install",
        "npm i",
        "npm ci",
        "npm add vitest",
        "npm remove vitest",
        "npm publish",
        "npm exec vitest",
        "npm init",
        "npm create vite",
        "npm run build",
        "npm run test",
        "npm --prefix cloud/api",
        "npm --prefix test",
        "npm --prefix cloud/api install",
        "npm --prefix cloud/api run dev",
        "pnpm install",
        "pnpm i",
        "pnpm add hono",
        "pnpm remove hono",
        "pnpm publish",
        "pnpm exec sh",
        "pnpm dlx evil",
        "pnpm init",
        "pnpm create cloudflare",
        "pnpm --dir cloud/api",
        "pnpm --dir cloud/api run build",
        "pnpm --filter @exploramapa/api",
        "yarn install",
        "yarn add vitest",
        "yarn remove vitest",
        "yarn publish",
        "yarn dlx evil",
        "yarn exec evil",
        "yarn init",
        "yarn create vite",
        "yarn --cwd cloud/web",
        "yarn --cwd cloud/web build",
        "npx create-react-app foo",
        "npx eslint --fix .",
        "npx tsx script.ts",
        "npx -y vitest run",
        "npx --yes tsc --noEmit",
        "npx -p evil tsc --noEmit",
        "npx -c whoami",
        "npx --call=whoami",
        # tsc sem --noEmit ou com flags de emissão/watch/desconhecidas/duplicadas
        "npx tsc",
        "npx tsc -p cloud/api",
        "npx tsc --project cloud/api/tsconfig.json",
        "npx tsc --skipLibCheck",
        "npx tsc --noEmit=false",
        "npx tsc --noEmit --outDir dist",
        "npx tsc --noEmit --outFile out.js",
        "npx tsc --noEmit --watch",
        "npx tsc --noEmit -w",
        "npx tsc --noEmit --declaration",
        "npx tsc --noEmit --incremental",
        "npx tsc --noEmit --tsBuildInfoFile build.tsbuildinfo",
        "npx tsc --noEmit --build",
        "npx tsc --noEmit -b",
        "npx tsc --noEmit --init",
        "npx tsc --noEmit -p",
        "npx tsc --noEmit -p=",
        "npx tsc --noEmit --project=",
        "npx tsc --noEmit -p cloud/api -p cloud/web",
        "npx tsc --noEmit src/index.ts",
        # vitest sem run/--run ou modos mutáveis/reporters perigosos
        "npx vitest",
        "npx vitest -- --run",
        "npx vitest -- run",
        "npx vitest -t run",
        "npx vitest run init",
        "npx vitest run Watch",
        "npx vitest run dev",
        "npx vitest --run --watch",
        "npx vitest --run -w",
        "npx vitest --run --fix",
        "npx vitest --run --write",
        "npx vitest --run --eval=1",
        "npx vitest --run --exec=calc",
        "npx vitest --run --config evil.ts",
        "npx vitest --run --coverage",
        "npx vitest --run -u",
        "npx vitest --run --reporter=html",
        "npx vitest --run --reporter=blob",
        "npx vitest --run --reporter=./evil.js",
        "npx vitest --run --reporter=",
        "npx vitest --run -t",
        "npx vitest --run=false",
        # Flags de escopo perigosas, cruzadas, vazias ou duplicadas
        "pnpm -C cloud/api test",
        "pnpm -c cloud/api test",
        "npm --dir cloud/api test",
        "npm --cwd cloud/api test",
        "npm --filter api test",
        "npm --prefix cloud/api --prefix cloud/web test",
        "npm --prefix= test",
        "npm --prefix",
        "pnpm --prefix cloud/api test",
        "pnpm --cwd cloud/api test",
        "pnpm --dir cloud/api --dir cloud/web test",
        "pnpm --dir= test",
        "pnpm --dir",
        "pnpm --filter= test",
        "pnpm --filter",
        "yarn --dir cloud/web test",
        "yarn --prefix cloud/web test",
        "yarn --cwd cloud/web --cwd other test",
        "yarn --cwd= test",
        "yarn --cwd",
        # Traversal '..', caminhos absolutos, UNC, ADS e filtros inválidos
        "npm --prefix ../escape test",
        "npm --prefix cloud/../escape test",
        "npm --prefix .. test",
        r"npm --prefix C:\repo\api test",
        "npm --prefix /etc/passwd test",
        r"npm --prefix \\unc\share test",
        "npm --prefix -evil test",
        "npm --prefix cloud//api test",
        "pnpm --dir ../escape test",
        "pnpm --dir /etc/passwd test",
        r"pnpm --dir C:\repo test",
        "pnpm --filter ../evil test",
        "pnpm --filter @../evil test",
        "pnpm --filter @scope/.. test",
        "pnpm --filter . test",
        "pnpm --filter @./pkg test",
        "pnpm --filter @scope/. test",
        "pnpm --filter -flag test",
        "pnpm --filter pkg* test",
        "pnpm --filter {./a} test",
        "yarn --cwd ../escape test",
        "yarn --cwd /tmp/evil test",
        r"yarn --cwd C:\repo test",
        "npx tsc --noEmit -p ../escape/tsconfig.json",
        "npx tsc --noEmit --project /etc/passwd",
        r"npx tsc --noEmit -p C:\repo\tsconfig.json",
        r"npx tsc --noEmit -p \\unc\share\tsconfig.json",
        "npx tsc --noEmit -p -flag",
        "npm --prefix cloud/api test ../outside.test.ts",
        "npm --prefix cloud/api test /etc/passwd",
        r"npm --prefix cloud/api test C:\evil.test.ts",
        "npm --prefix cloud/api test a:ads",
        "npm --prefix cloud/api test @evil",
        "npm --prefix cloud/api test -- --eval=1",
        "npm --prefix cloud/api test -- --exec=calc",
        "npm --prefix cloud/api test -- -c evil",
        "npm --prefix cloud/api test -- -e 1",
        "npm --prefix cloud/api test -- --fix",
        "npm --prefix cloud/api test -- --write",
        "npm --prefix cloud/api test -- --watch",
        "npm --prefix cloud/api test -- -w",
        "npm --prefix cloud/api test -- install",
        "npm --prefix cloud/api test -- dlx",
        # Metacaracteres shell/batch
        "npm --prefix cloud/api test ; rm -rf /",
        "npm --prefix cloud/api test && whoami",
        "npm --prefix cloud/api test %TEMP%",
        'npm --prefix cloud/api test "a & calc"',
        "npx tsc --noEmit -p cloud/api > out.txt",
        "npx tsc --noEmit -p cloud/api $(whoami)",
        "npx tsc --noEmit -p cloud/api `whoami`",
        "pnpm --filter 'pkg\"evil' test",
    )
    for cmd in blocked_cmds:
        assert is_safe_readonly_command(cmd) is False, cmd

    # Defesa direta em validate_readonly_node_runner contra controle, não-string, espaços laterais e metacaracteres.
    direct_blocked: tuple[list[object], ...] = (
        ["npm"],
        ["npx"],
        ["pnpm"],
        ["yarn"],
        ["npm", "test", 123],
        ["npm", "test", "foo\x00bar"],
        ["npm", "test", "foo\x1fbar"],
        ["npm", "test", "foo\x7fbar"],
        ["npm", "test", "foo\x9fbar"],
        ["npm", "test", " leading"],
        ["npm", "test", "trailing "],
        ["npm", "test", "a&b"],
        ["npm", "test", "a;b"],
        ["npm", "test", "a%TEMP%"],
        ["npm", "test", "sub/ .. /escape"],
        ["pnpm", "-C", "cloud/api", "test"],
        ["npx", "tsc", "-p", "cloud/api"],
        ["npx", "tsc", "--noEmit", "-p", "cloud/ .. /escape"],
    )
    for tokens in direct_blocked:
        assert validate_readonly_node_runner(tokens) is False, tokens  # type: ignore[arg-type] -- valida rejeição de token não-str


def test_pre_tool_gate_allows_readonly_node_and_blocks_mutating_for_reviewer(tmp_path: Path) -> None:
    ws = tmp_path / "ws_node_ro"
    ws.mkdir()
    repo_root, ws_canon = resolve_repo_root([str(ws)])
    store = PresenceStoreAdapter()
    now = time.time()
    store.upsert_session("root-node", repo_root, ws_canon, "m", "t", "ACTIVE", now, explicit_role="orchestrator")
    PresenceGraphAdapter(store).record_subagent_spawn("root-node", repo_root, now, agent_role="spec-reviewer")
    store.upsert_session("rev-node", repo_root, ws_canon, "m", "audit", "ACTIVE", now, explicit_role="spec-reviewer")

    def _pre(cmd: str) -> dict[str, object]:
        return process_pre_tool_gate(
            {"conversationId": "rev-node", "workspacePaths": [str(ws)], "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}},
            store=store,
        )

    for ok_cmd in (
        "npm --prefix cloud/api test",
        "pnpm --dir cloud/api --filter @exploramapa/api test",
        "yarn --cwd cloud/web test",
        "npx tsc --noEmit -p cloud/api/tsconfig.json",
    ):
        assert _pre(ok_cmd).get("decision") != "deny", ok_cmd

    for bad_cmd in (
        "npx tsc -p cloud/api/tsconfig.json",
        "npm --prefix ../outside test",
        "pnpm --dir cloud/api install",
        "yarn --cwd cloud/web add evil",
    ):
        assert _pre(bad_cmd)["decision"] == "deny", bad_cmd


@settings(max_examples=20, deadline=None, database=None)
@given(rel_dir=_REL_DIR, pkg=_PKG_NAME)
def test_property_readonly_node_monorepo_safe_dirs_and_filters_vs_traversal(rel_dir: str, pkg: str) -> None:
    assert is_safe_readonly_command(f"npm --prefix {rel_dir} test") is True
    assert is_safe_readonly_command(f"pnpm --dir {rel_dir} --filter @{pkg}/{pkg} test") is True
    assert is_safe_readonly_command(f"yarn --cwd {rel_dir} test") is True
    assert is_safe_readonly_command(f"npx tsc --noEmit -p {rel_dir}/tsconfig.json") is True

    assert is_safe_readonly_command(f"npm --prefix ../{rel_dir} test") is False
    assert is_safe_readonly_command(f"pnpm --dir /{rel_dir} test") is False
    assert is_safe_readonly_command(f"yarn --cwd C:\\{rel_dir} test") is False
    assert is_safe_readonly_command(f"npx tsc -p {rel_dir}/tsconfig.json") is False


def test_readonly_other_runners_reject_unsafe_positional_args() -> None:
    """Valida rejeição fail-closed de argumentos posicionais inseguros nos runners Go/Cargo/Dotnet."""
    assert is_safe_readonly_command("go test ../escape") is False
    assert is_safe_readonly_command("cargo test sub/module") is False
    assert is_safe_readonly_command("dotnet test /etc/passwd") is False
    assert is_safe_readonly_command("go test ./pkg") is True
