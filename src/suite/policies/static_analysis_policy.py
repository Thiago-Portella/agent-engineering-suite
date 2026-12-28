# Role: policy
"""Política pura para planejar análises estáticas/build repo-wide multi-stack e avaliar resultados."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from typing import Any

from suite.policies.verify_command_policy import validate_static_cmd_tokens

TS_JS_SUFFIXES: frozenset[str] = frozenset({".ts", ".tsx", ".js", ".jsx"})


def is_ts_js_source_path(path: str) -> bool:
    """Retorna True se o caminho possuir extensão TypeScript/JavaScript suportada."""
    raw = path.strip().replace("\\", "/") if isinstance(path, str) else ""
    if not raw or raw.endswith("/"):
        return False
    name = raw.rsplit("/", 1)[-1]
    dot = name.rfind(".")
    return dot > 0 and name[dot:].lower() in TS_JS_SUFFIXES


def normalize_subproject_rel_paths(rel_paths: Collection[str]) -> list[str]:
    """Deduplica e ordena caminhos relativos POSIX de subprojetos de forma determinística."""
    cleaned = {
        norm
        for raw in rel_paths
        if isinstance(raw, str) and (norm := raw.strip().replace("\\", "/").strip("/")) and norm != "."
    }
    return sorted(cleaned)


def format_subproject_check_label(subproject_rel: str, cmd: Sequence[str]) -> str:
    """Formata rótulo determinístico '<subproj_posix>:<cmd>' (ou '<cmd>' na raiz)."""
    rel = subproject_rel.strip().replace("\\", "/").strip("/") if isinstance(subproject_rel, str) else ""
    joined = " ".join(cmd)
    return f"{rel}:{joined}" if rel else joined


def plan_subproject_node_checks(
    available_tools: Collection[str],
    has_tsconfig: bool = False,
    has_eslint_config: bool = False,
) -> list[list[str]]:
    """Planeja checks estáticos puros (tsc --noEmit / eslint .) para subprojeto TS/JS sem npm run build."""
    return plan_static_checks(
        "node",
        available_tools=available_tools,
        has_tsconfig=has_tsconfig,
        has_eslint_config=has_eslint_config,
        has_build_script=False,
    )


def plan_static_checks(
    stack_id: str,
    *,
    available_tools: Collection[str],
    has_ruff_config: bool = False,
    has_mypy_config: bool = False,
    has_pyright_config: bool = False,
    has_tsconfig: bool = False,
    has_eslint_config: bool = False,
    has_build_script: bool = False,
    nvgt_entrypoint: str = "",
    custom_argv: list[str] | None = None,
) -> list[list[str]]:
    """Planeja a lista determinística de comandos de análise estática/build para 100% do repositório."""
    if custom_argv is not None:
        ok, reason = validate_static_cmd_tokens(custom_argv)
        if not ok:
            raise ValueError(reason)
        return [list(custom_argv)]

    tools = {t.strip().lower() for t in available_tools if t}
    stack = stack_id.strip().lower() if isinstance(stack_id, str) else ""

    if stack == "python":
        cmds: list[list[str]] = []
        if "ruff" in tools:
            if has_ruff_config:
                cmds.append(["ruff", "check", "--no-cache", "."])
            else:
                cmds.append(["ruff", "check", "--no-cache", "--select", "E9,F", "."])
        if has_mypy_config and "mypy" in tools:
            cmds.append(["mypy", "."])
        if has_pyright_config and "pyright" in tools:
            cmds.append(["pyright"])
        return cmds

    if stack == "node":
        cmds = []
        if has_tsconfig and "tsc" in tools:
            cmds.append(["tsc", "--noEmit"])
        if has_eslint_config and "eslint" in tools:
            cmds.append(["eslint", "."])
        if has_build_script and "npm" in tools:
            cmds.append(["npm", "run", "build"])
        return cmds

    if stack == "rust":
        if "clippy" in tools and "cargo" in tools:
            return [["cargo", "clippy", "--all-targets"]]
        if "cargo" in tools:
            return [["cargo", "check", "--all-targets"]]
        return []

    if stack == "go":
        if "go" in tools:
            return [["go", "vet", "./..."]]
        return []

    if stack == "nvgt":
        entry = nvgt_entrypoint.strip() if isinstance(nvgt_entrypoint, str) else ""
        if "nvgt" in tools and entry:
            return [["nvgt", "-c", entry]]
        return []

    return []


def evaluate_static_check_results(items: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Avalia resultados de comandos estáticos aceitando apenas exit_code inteiro igual a 0."""
    failures: list[dict[str, Any]] = []
    for item in items:
        code = item.get("exit_code")
        if type(code) is int and code == 0:
            continue
        raw_stdout = item.get("stdout")
        raw_stderr = item.get("stderr")
        failures.append(
            {
                "command": item.get("command", ""),
                "exit_code": code,
                "stdout": str(raw_stdout) if raw_stdout is not None else "",
                "stderr": str(raw_stderr) if raw_stderr is not None else "",
            }
        )
    return {"ok": len(failures) == 0, "failures": failures}
