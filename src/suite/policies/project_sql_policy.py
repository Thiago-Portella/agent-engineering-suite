# Role: policy
"""Política pura de validação de enums de domínio e SQL somente-leitura para projetos."""

from __future__ import annotations

import re

VALID_VISION_STATUSES: frozenset[str] = frozenset({"planned", "partial", "live", "deferred"})
VALID_SPEC_SCOPES: frozenset[str] = frozenset({"user_facing", "foundation_scope"})
VALID_SPEC_STATUSES: frozenset[str] = frozenset({"draft", "active", "completed", "archived"})
VALID_CRITERION_STATUSES: frozenset[str] = frozenset(
    {"pending", "unit_only", "verified_e2e", "foundation_deferred"}
)
VALID_DECISION_STATUSES: frozenset[str] = frozenset({"decided", "superseded"})
VALID_GAP_STATUSES: frozenset[str] = frozenset({"open", "resolved"})
VALID_MODULE_ROLES: frozenset[str] = frozenset(
    {"entity", "value", "policy", "port", "adapter", "service", "controller"}
)
VALID_NOTE_KINDS: frozenset[str] = frozenset({"intelligence", "pattern", "pitfall", "convention"})
VALID_NOTE_PRIORITIES: frozenset[str] = frozenset({"critical", "high", "medium", "low"})
VALID_TASK_STATUSES: frozenset[str] = frozenset({"pending", "in_progress", "completed", "blocked"})

MAX_READONLY_SQL_LENGTH = 8000

ALLOWED_READONLY_PRAGMAS: frozenset[str] = frozenset(
    {"table_info", "table_list", "foreign_key_list", "index_list", "integrity_check", "foreign_key_check"}
)

FORBIDDEN_SQL_KEYWORDS: frozenset[str] = frozenset(
    {
        "INSERT", "UPDATE", "DELETE", "REPLACE", "DROP", "ALTER", "CREATE", "ATTACH",
        "DETACH", "VACUUM", "REINDEX", "LOAD_EXTENSION", "BEGIN", "COMMIT", "ROLLBACK", "SAVEPOINT",
    }
)

_WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_PRAGMA_TARGET_RE = re.compile(
    r"^PRAGMA\s+(?:[A-Za-z_][A-Za-z0-9_]*\s*\.\s*)?([A-Za-z_][A-Za-z0-9_]*)\s*(?:\([^()]*\))?$",
    re.IGNORECASE,
)


def _strip_comments_and_mask_literals(sql: str) -> tuple[str, str, str | None]:
    """Remove comentários SQL fora de literais e devolve (sql_sem_comentarios, sql_mascarado, erro)."""
    cleaned: list[str] = []
    masked: list[str] = []
    idx = 0
    length = len(sql)

    while idx < length:
        ch = sql[idx]
        nxt = sql[idx + 1] if idx + 1 < length else ""

        if ch in {"'", '"'}:
            # Literais de string e identificadores entre aspas duplas preservam conteúdo, mas são mascarados na inspeção.
            quote = ch
            cleaned.append(quote)
            masked.append(f"{quote}{quote}")
            idx += 1
            closed = False
            while idx < length:
                cur = sql[idx]
                cleaned.append(cur)
                if cur == quote:
                    if idx + 1 < length and sql[idx + 1] == quote:
                        cleaned.append(quote)
                        idx += 2
                        continue
                    closed = True
                    idx += 1
                    break
                idx += 1
            if not closed:
                label = "literal de string SQL" if quote == "'" else "identificador SQL entre aspas duplas"
                return "", "", f"{label} não fechado."
            continue

        if ch == "[":
            # Identificadores entre colchetes preservam conteúdo no SQL normalizado, mas são mascarados na inspeção.
            end = sql.find("]", idx + 1)
            if end == -1:
                return "", "", "identificador SQL entre colchetes não fechado."
            cleaned.append(sql[idx : end + 1])
            masked.append("[]")
            idx = end + 1
            continue

        if ch == "-" and nxt == "-":
            idx += 2
            while idx < length and sql[idx] != "\n":
                idx += 1
            cleaned.append(" ")
            masked.append(" ")
            continue

        if ch == "/" and nxt == "*":
            end = sql.find("*/", idx + 2)
            if end == -1:
                return "", "", "comentário de bloco SQL não fechado."
            idx = end + 2
            cleaned.append(" ")
            masked.append(" ")
            continue

        cleaned.append(ch)
        masked.append(ch)
        idx += 1

    return "".join(cleaned).strip(), "".join(masked).strip(), None


def validate_readonly_sql(sql: str) -> tuple[bool, str]:
    """Valida se a consulta SQL é estritamente somente-leitura e contém uma única instrução."""
    if not isinstance(sql, str):
        return False, "SQL deve ser uma string."
    if not sql.strip():
        return False, "SQL não pode ser vazio."
    if len(sql) > MAX_READONLY_SQL_LENGTH:
        return False, f"SQL excede o limite máximo de {MAX_READONLY_SQL_LENGTH} caracteres."

    cleaned, masked, err = _strip_comments_and_mask_literals(sql)
    if err is not None:
        return False, err
    if not cleaned:
        return False, "SQL vazio após remoção de comentários."

    if masked.endswith(";"):
        masked = masked[:-1].rstrip()
        cleaned = cleaned[:-1].rstrip()

    if ";" in masked:
        return False, "Múltiplas instruções SQL (';' interno) não são permitidas."
    if not cleaned:
        return False, "SQL vazio após normalização."

    tokens = [tok.upper() for tok in _WORD_RE.findall(masked)]
    if not tokens:
        return False, "SQL não contém nenhuma palavra-chave válida."

    for token in tokens:
        if token in FORBIDDEN_SQL_KEYWORDS:
            return False, f"Palavra-chave SQL proibida em modo somente-leitura: {token}."

    head = tokens[0]
    if head in {"SELECT", "WITH"}:
        return True, cleaned

    if head == "EXPLAIN":
        if len(tokens) >= 4 and tokens[1] == "QUERY" and tokens[2] == "PLAN" and tokens[3] in {"SELECT", "WITH"}:
            return True, cleaned
        return False, "EXPLAIN só é permitido na forma 'EXPLAIN QUERY PLAN SELECT/WITH ...'."

    if head == "PRAGMA":
        if "=" in masked:
            return False, "Atribuição mutável ('=') em PRAGMA não é permitida."
        match = _PRAGMA_TARGET_RE.match(masked)
        if not match:
            return False, "Sintaxe de PRAGMA inválida em modo somente-leitura."
        pragma_name = match.group(1).lower()
        if pragma_name not in ALLOWED_READONLY_PRAGMAS:
            return False, f"PRAGMA não permitido em modo somente-leitura: {pragma_name}."
        return True, cleaned

    return False, f"Instrução SQL inicial não permitida: {head}."


def validate_enum(value: str, allowed: frozenset[str], field_name: str) -> str:
    """Valida e normaliza um valor contra o conjunto permitido, levantando ValueError se inválido."""
    if not isinstance(value, str):
        raise ValueError(f"Campo '{field_name}' deve ser string.")
    normalized = value.strip()
    if normalized not in allowed:
        valid_list = ", ".join(sorted(allowed))
        raise ValueError(f"Valor inválido para '{field_name}': {value!r}. Esperado um de: {valid_list}.")
    return normalized


def validate_non_empty(value: str, field_name: str) -> str:
    """Garante que o campo seja string não vazia e devolve o valor sem espaços nas bordas."""
    if not isinstance(value, str):
        raise ValueError(f"Campo '{field_name}' deve ser string.")
    normalized = value.strip()
    if not normalized:
        raise ValueError(f"Campo '{field_name}' não pode ser vazio.")
    return normalized


def validate_decision_mutation(
    existing_status: str | None,
    approved_by_human: bool,
) -> tuple[bool, str]:
    """Impede alteração silenciosa de decisões congeladas ('decided') sem aprovação humana."""
    if existing_status == "decided" and not approved_by_human:
        return (
            False,
            "Decisão com status 'decided' exige aprovação humana explícita (approved_by_human=True) para ser alterada.",
        )
    return True, "ok"
