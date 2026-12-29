# Role: policy
"""
Política pura universal Gate U7: cabeçalho Role: nas primeiras 5 linhas,
proibição de utils/helpers, teto de 350 linhas (produção) / 500 linhas (testes), higiene de comentários e AST Guards.
"""

import fnmatch
import re
from collections.abc import Sequence
from typing import Any

from suite.policies.path_identity_policy import extract_stem_and_suffix, is_test_module_path, normalize_posix_path
from suite.policies.polyglot_ast_guard import validate_polyglot_guard
from suite.policies.python_ast_guard import validate_python_ast_guard

VALID_ROLES = frozenset({"entity", "value", "policy", "port", "adapter", "service", "controller"})
CODE_EXTENSIONS = frozenset({".py", ".ts", ".tsx", ".js", ".jsx", ".rs", ".go", ".cs", ".cpp", ".h", ".nvgt", ".int"})
LATIN1_TEXT_EXTENSIONS = frozenset({".int"})
FORBIDDEN_MODULE_STEMS = frozenset({"utils", "util", "helpers", "helper", "common", "shared", "misc"})
EXEMPT_PATH_PARTS = frozenset(
    {"tests", "test", "__tests__", "scratch", "tools", "node_modules", ".git", "__pycache__", "migrations"}
)
ROLE_PATTERN = re.compile(r"^\s*(?://|#|--|/\*+|\*+)\s*Role:\s*([a-zA-Z_]+)", re.IGNORECASE)
CHANGELOG_COMMENT_PATTERN = re.compile(
    r"(?://|#)\s*.*?\b(?:"
    r"antes\s+era|mudou\s+no\s+(?:pr|milestone|commit)|"
    r"removido\s+por\s+causa|adicionado\s+para\s+corrigir|"
    r"changelog\s*:|changed\s+in\s+pr|previously\s+was"
    r")\b",
    re.IGNORECASE,
)
MAX_NEW_FILE_LINES = 350
MAX_TEST_FILE_LINES = 500
_IGNORED_TEST_TREE_PARTS = frozenset({"node_modules", ".git", "__pycache__"})
_JS_TS_TOOLING_SUFFIXES = frozenset({".ts", ".tsx", ".js", ".jsx", ".mts", ".cts", ".mjs", ".cjs"})
IGNORED_GENERATED_DIR_PARTS = frozenset(
    {
        "coverage",
        "lcov-report",
        ".wrangler",
        ".next",
        ".nuxt",
        ".svelte-kit",
        ".turbo",
        ".nyc_output",
        "node_modules",
        "dist",
        "build",
        "target",
    }
)
_IGNORED_GENERATED_DIR_PARTS = IGNORED_GENERATED_DIR_PARTS
_EXEMPT_WILDCARD_CHARS = frozenset("*?[]")
_MAX_EXEMPT_GLOB_LEN = 256


def _normalize_exempt_glob(pattern: Any) -> tuple[list[str], bool] | None:
    """Normaliza glob relativo POSIX seguro para isenção (rejeita traversal e wildcard global)."""
    if not isinstance(pattern, str) or any(ch in pattern for ch in ("\x00", "\r", "\n")):
        return None
    posix = pattern.strip().replace("\\", "/")
    if not posix or len(posix) > _MAX_EXEMPT_GLOB_LEN or posix.startswith("/") or ":" in posix:
        return None
    while posix.startswith("./"):
        posix = posix[2:]
    if posix.endswith("/"):
        posix = posix[:-1]
    parts: list[str] = []
    for part in posix.split("/"):
        if part in ("", ".", ".."):
            return None
        if parts and part == "**" and parts[-1] == "**":
            continue
        parts.append(part.casefold())
    has_wildcard = any(ch in _EXEMPT_WILDCARD_CHARS for ch in posix)
    if has_wildcard and not any(seg and not any(c in _EXEMPT_WILDCARD_CHARS for c in seg) for seg in parts[:-1]):
        return None
    return parts, has_wildcard


def _match_glob_parts(pat_parts: list[str], rel_parts: list[str]) -> bool:
    """Casa segmentos POSIX (incluindo '**') usando fnmatchcase por segmento em tempo O(P * T)."""
    n = len(rel_parts)
    dp = [False] * (n + 1)
    dp[0] = True
    for seg in pat_parts:
        nxt = [False] * (n + 1)
        if seg == "**":
            seen = False
            for j in range(n + 1):
                seen = seen or dp[j]
                nxt[j] = seen
        else:
            for j in range(n):
                if dp[j] and fnmatch.fnmatchcase(rel_parts[j], seg):
                    nxt[j + 1] = True
        dp = nxt
    return dp[n]


def _matches_exempt_glob(rel_posix: str, exempt_globs: Sequence[str] | None) -> bool:
    """Retorna True se rel_posix casa com algum glob relativo seguro em exempt_globs."""
    if not exempt_globs or not rel_posix:
        return False
    norm = normalize_posix_path(rel_posix, case_fold=True)
    while norm.startswith("./"):
        norm = norm[2:]
    if not norm or norm.startswith("/") or ":" in norm:
        return False
    rel_parts = [p for p in norm.split("/") if p not in ("", ".")]
    if not rel_parts or ".." in rel_parts:
        return False
    for raw_glob in exempt_globs:
        parsed = _normalize_exempt_glob(raw_glob)
        if parsed is None:
            continue
        pat_parts, has_wildcard = parsed
        if not has_wildcard and len(rel_parts) >= len(pat_parts) and rel_parts[: len(pat_parts)] == pat_parts:
            return True
        if _match_glob_parts(pat_parts, rel_parts):
            return True
    return False


def is_test_code_file(file_path: str) -> bool:
    """Retorna True se o caminho representa código de teste sujeito ao teto de 500 linhas."""
    _, suffix, parts = extract_stem_and_suffix(file_path)
    if not parts or suffix not in CODE_EXTENSIONS:
        return False
    if {p.lower() for p in parts[:-1]} & IGNORED_GENERATED_DIR_PARTS:
        return False
    if {p.lower() for p in parts} & _IGNORED_TEST_TREE_PARTS:
        return False
    return is_test_module_path(file_path, include_conftest=False)


def is_js_ts_tooling_or_declaration_file(file_path: str) -> bool:
    """Retorna True para configs de tooling (*.config.*, .*rc.*) e declarações (*.d.*) JS/TS."""
    stem, suffix, parts = extract_stem_and_suffix(file_path)
    if not parts or suffix not in _JS_TS_TOOLING_SUFFIXES:
        return False
    low = stem.lower()
    if low.startswith("."):
        return low.endswith("rc") and bool(low[1:-2].strip(". "))
    return (low.endswith(".config") and bool(low[:-7].strip(". "))) or (
        low.endswith(".d") and bool(low[:-2].strip(". "))
    )


def is_production_code_file(file_path: str) -> bool:
    """Retorna True se o caminho representa código de produção sujeito ao Gate U7."""
    stem, suffix, parts = extract_stem_and_suffix(file_path)
    if not parts or suffix not in CODE_EXTENSIONS:
        return False
    if {p.lower() for p in parts[:-1]} & IGNORED_GENERATED_DIR_PARTS:
        return False
    if {p.lower() for p in parts} & EXEMPT_PATH_PARTS:
        return False
    if stem.lower() in {"__init__", "conftest", "setup", "mod", "lib", "index"}:
        return False
    if is_js_ts_tooling_or_declaration_file(file_path):
        return False
    return not is_test_module_path(file_path, include_conftest=True)


def simulate_proposed_edit(existing_text: str, tool_input: dict[str, Any]) -> str:
    """Calcula de forma pura o texto resultante antes da gravação (incluindo ReplacementChunks)."""
    if "Content" in tool_input or "FileContent" in tool_input:
        return str(tool_input.get("Content") or tool_input.get("FileContent") or "")
    chunks = tool_input.get("ReplacementChunks")
    if isinstance(chunks, list) and chunks:
        updated = existing_text
        for chunk in chunks:
            if isinstance(chunk, dict):
                tgt = str(chunk.get("TargetContent") or chunk.get("Target") or "")
                rep = str(chunk.get("ReplacementContent") or chunk.get("Replacement") or "")
                if tgt and tgt in updated:
                    updated = updated.replace(tgt, rep)
        return updated
    target = str(tool_input.get("Target") or tool_input.get("TargetContent") or "")
    replacement = str(tool_input.get("Replacement") or tool_input.get("ReplacementContent") or "")
    if target and target in existing_text:
        return existing_text.replace(target, replacement)
    return existing_text


def validate_code_hygiene(
    file_path: str,
    content: str,
    is_new_file: bool = True,
    existing_content: str = "",
    syntax_summary: dict[str, Any] | None = None,
    existing_syntax_summary: dict[str, Any] | None = None,
    exempt_globs: Sequence[str] | None = None,
) -> list[str]:
    """Valida Gate U7 + AST Python + AST Poliglota sem realizar nenhum I/O."""
    stem, _, parts = extract_stem_and_suffix(file_path)
    if parts and ({p.lower() for p in parts[:-1]} & IGNORED_GENERATED_DIR_PARTS):
        return []
    violations: list[str] = []
    violations.extend(validate_python_ast_guard(file_path, content, existing_content=existing_content))
    violations.extend(
        validate_polyglot_guard(
            file_path,
            content,
            syntax_summary=syntax_summary,
            existing_content=existing_content,
            existing_syntax_summary=existing_syntax_summary,
        )
    )

    file_name = parts[-1] if parts else file_path
    lines = content.splitlines()
    is_exempt = _matches_exempt_glob(file_path, exempt_globs)

    if not is_production_code_file(file_path):
        if is_test_code_file(file_path) and not is_exempt:
            if is_new_file and len(lines) > MAX_TEST_FILE_LINES:
                violations.append(
                    f"Arquivo de teste novo '{file_name}' possui {len(lines)} linhas, excedendo o teto de {MAX_TEST_FILE_LINES}."
                )
            elif not is_new_file and existing_content:
                old_line_count = len(existing_content.splitlines())
                if len(lines) > MAX_TEST_FILE_LINES and len(lines) > old_line_count:
                    violations.append(
                        f"Arquivo de teste '{file_name}' excedeu o limite de {MAX_TEST_FILE_LINES} linhas ({old_line_count} -> {len(lines)})."
                    )
        return violations

    if stem.lower() in FORBIDDEN_MODULE_STEMS:
        violations.append(
            f"Nome de módulo proibido ('{file_name}'). Gavetas semânticas "
            "(utils, helpers, common, shared, misc) são proibidas."
        )

    if not is_exempt:
        if is_new_file and len(lines) > MAX_NEW_FILE_LINES:
            violations.append(
                f"Arquivo novo '{file_name}' possui {len(lines)} linhas, excedendo o teto de {MAX_NEW_FILE_LINES}."
            )
        elif not is_new_file and existing_content:
            old_line_count = len(existing_content.splitlines())
            if len(lines) > MAX_NEW_FILE_LINES and len(lines) > old_line_count:
                violations.append(
                    f"Arquivo '{file_name}' excedeu o limite de {MAX_NEW_FILE_LINES} linhas ({old_line_count} -> {len(lines)})."
                )

        found_role = None
        for line in lines[:5]:
            match = ROLE_PATTERN.search(line)
            if match:
                found_role = match.group(1).lower()
                break

        if found_role is None:
            violations.append(
                f"Arquivo '{file_name}' não declara '// Role: <papel>' ou '# Role: <papel>' nas primeiras 5 linhas."
            )
        elif found_role not in VALID_ROLES:
            violations.append(
                f"Papel inválido ('{found_role}') em '{file_name}'. Use: {', '.join(sorted(VALID_ROLES))}."
            )

    for idx, line in enumerate(lines, start=1):
        if CHANGELOG_COMMENT_PATTERN.search(line):
            violations.append(
                f"Violação de higiene de comentários na linha {idx} de '{file_name}': proibido histórico de diff/PR."
            )
            break

    return violations
