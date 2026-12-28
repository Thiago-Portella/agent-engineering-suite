# Role: policy
"""Política pura fail-closed de comandos read-only para runners Node/TypeScript em monorepos."""

from __future__ import annotations

import re

from suite.policies.workspace_path_scope_policy import has_path_traversal

_NODE_RUNNER_MAP: dict[str, str] = {
    "npm": "npm",
    "npm.cmd": "npm",
    "npx": "npx",
    "npx.cmd": "npx",
    "pnpm": "pnpm",
    "pnpm.cmd": "pnpm",
    "yarn": "yarn",
    "yarn.cmd": "yarn",
}
_DIR_FLAG_BY_RUNNER: dict[str, str] = {"npm": "--prefix", "pnpm": "--dir", "yarn": "--cwd"}
_SAFE_REL_PATH_RE = re.compile(r"^(?:\.|[A-Za-z0-9._][A-Za-z0-9._-]*(?:[/\\][A-Za-z0-9._-]+)*[/\\]?)$")
_SAFE_PNPM_FILTER_RE = re.compile(r"^(?:@[A-Za-z0-9][A-Za-z0-9._-]*/)?[A-Za-z0-9][A-Za-z0-9._-]*$")
_UNSAFE_ARG_META_RE = re.compile(r"""[;|&<>(){}$`"'%!^]""")

_JS_TEST_BOOL_FLAGS = frozenset({"run", "--run", "--silent", "--bail", "--passWithNoTests", "--no-color", "--"})
_JS_TEST_VAL_FLAGS = frozenset({"--reporter", "-t", "--testNamePattern"})
_SAFE_REPORTERS = frozenset(
    {"default", "basic", "verbose", "dot", "json", "junit", "tap", "tap-flat", "tree", "summary", "spec"}
)
_FORBIDDEN_JS_POS_ARGS = frozenset(
    {"init", "watch", "dev", "install", "i", "add", "remove", "publish", "exec", "dlx", "create"}
)
_TSC_BOOL_FLAGS = frozenset({"--noEmit", "--skipLibCheck"})
_TSC_PROJECT_FLAGS = frozenset({"-p", "--project"})


def _has_ctrl_chars(tok: str) -> bool:
    return any(ord(c) < 0x20 or 0x7F <= ord(c) <= 0x9F for c in tok)


def _is_safe_rel_path(val: str) -> bool:
    return bool(_SAFE_REL_PATH_RE.fullmatch(val)) and not has_path_traversal(val)


def _is_safe_pnpm_filter(val: str) -> bool:
    return bool(_SAFE_PNPM_FILTER_RE.fullmatch(val))


def _is_safe_test_arg(tok: str) -> bool:
    if not tok or tok != tok.strip() or tok.startswith(("-", "/", "\\", "@")) or ":" in tok:
        return False
    return not _UNSAFE_ARG_META_RE.search(tok) and not has_path_traversal(tok)


def _validate_js_test_args(rest: list[str], *, require_run: bool) -> bool:
    it = iter(rest)
    has_run, after_sep = False, False
    for tok in it:
        if tok == "--":
            after_sep = True
            continue
        if tok in _JS_TEST_BOOL_FLAGS:
            has_run = has_run or (not after_sep and tok in {"run", "--run"})
            continue
        if tok.startswith("-"):
            flag, eq, inline_val = tok.partition("=")
            if flag not in _JS_TEST_VAL_FLAGS:
                return False
            val = inline_val if eq else next(it, "")
            if not _is_safe_test_arg(val):
                return False
            if flag == "--reporter" and val not in _SAFE_REPORTERS:
                return False
        elif tok.lower() in _FORBIDDEN_JS_POS_ARGS or not _is_safe_test_arg(tok):
            return False
    return (not require_run) or has_run


def _validate_tsc_args(rest: list[str]) -> bool:
    has_no_emit, seen_project = False, False
    it = iter(rest)
    for tok in it:
        if tok in _TSC_BOOL_FLAGS:
            if tok == "--noEmit":
                has_no_emit = True
            continue
        if tok.startswith("-"):
            flag, eq, inline_val = tok.partition("=")
            if flag not in _TSC_PROJECT_FLAGS or seen_project:
                return False
            val = inline_val if eq else next(it, "")
            if not _is_safe_rel_path(val):
                return False
            seen_project = True
            continue
        return False
    return has_no_emit


def _validate_pkg_manager_test(runner: str, args: list[str]) -> bool:
    dir_flag = _DIR_FLAG_BY_RUNNER[runner]
    seen_dir, idx, n = False, 0, len(args)
    while idx < n:
        tok = args[idx]
        if tok == "test":
            return _validate_js_test_args(args[idx + 1 :], require_run=False)
        if not tok.startswith("-"):
            return False
        flag, eq, inline_val = tok.partition("=")
        if flag == dir_flag:
            if seen_dir:
                return False
            val = inline_val if eq else (args[idx + 1] if idx + 1 < n else "")
            if not _is_safe_rel_path(val):
                return False
            seen_dir = True
            idx += 1 if eq else 2
            continue
        if runner == "pnpm" and flag == "--filter":
            val = inline_val if eq else (args[idx + 1] if idx + 1 < n else "")
            if not _is_safe_pnpm_filter(val):
                return False
            idx += 1 if eq else 2
            continue
        return False
    return False


def validate_readonly_node_runner(tokens: list[str]) -> bool | None:
    """Valida comandos read-only para npm/npx/pnpm/yarn; retorna None para runners não-Node."""
    if not isinstance(tokens, (list, tuple)) or not tokens or not isinstance(tokens[0], str):
        return None
    runner = _NODE_RUNNER_MAP.get(tokens[0].lower())
    if runner is None:
        return None
    if len(tokens) < 2 or any(not isinstance(t, str) or _has_ctrl_chars(t) for t in tokens[1:]):
        return False
    args = list(tokens[1:])
    if runner == "npx":
        sub = args[0]
        if sub == "vitest":
            return _validate_js_test_args(args[1:], require_run=True)
        if sub == "tsc":
            return _validate_tsc_args(args[1:])
        return False
    return _validate_pkg_manager_test(runner, args)
