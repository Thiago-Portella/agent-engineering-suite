# Role: policy
"""Política pura de auditoria linha a linha, trava anti-fachada e limite de coesão por Spec."""

import re
from typing import Any

MAX_CRITERIA_PER_SPEC = 8
MIN_TARGET_ID_LEN = 2
MIN_NOTES_LEN = 8
MIN_DOMAIN_SCOPE_LEN = 3

ALLOWED_VERIFICATION_KINDS = frozenset({"criterion", "vision", "promise"})
ALLOWED_VERIFICATION_OUTCOMES = frozenset({"fulfilled_full", "simplified_with_cut", "not_met"})
GENERIC_NOTE_PLACEHOLDERS = frozenset(
    {
        "ok", "n/a", "na", "none", "null", "tudo ok", "tudo certo", "sim", "yes",
        "done", "feito", "checked", "verificado", "validado", "aprovado",
        "pass", "passed", "todo", "tbd", "placeholder", "-", "...",
    }
)
_TEST_DIR_SEGMENTS = frozenset({"tests", "test", "__tests__", "testes"})
_TEST_FILE_RE = re.compile(r"^(?:test_.*|.*(?:_test|\.test|\.spec)\.[^./]+)$", re.IGNORECASE)
_MULTI_DOMAIN_RE = re.compile(r"(?:[,;+/|]|(?:\s+(?:e|and|&)\s+))", re.IGNORECASE)
_CANONICAL_ID_RE = re.compile(r"^(?=.*[\d._:-])[A-Za-z0-9][A-Za-z0-9._:-]*$")
# Exige caminho relativo sem espaços seguido de :linha ou :inicio-fim positivos (sem zero à esquerda).
CODE_REF_RE = re.compile(r"^(?P<path>[^\s:\\/][^\s:]*):(?P<start>[1-9]\d*)(?:-(?P<end>[1-9]\d*))?$")
_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")
_WINDOWS_RESERVED_DEVICES = frozenset(
    {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$", *(f"COM{i}" for i in range(0, 10)), *(f"LPT{i}" for i in range(0, 10))}
)


def _clean_str(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""

def _is_generic_placeholder(text: str) -> bool:
    return " ".join(text.strip().lower().split()) in GENERIC_NOTE_PLACEHOLDERS

def _format_ref(rel_path: str, start_line: int, end_line: int) -> str:
    return f"{rel_path}:{start_line}" if start_line == end_line else f"{rel_path}:{start_line}-{end_line}"

def _has_reserved_device_segment(rel_path: str) -> bool:
    return any(seg.rstrip(" .").split(".", 1)[0].rstrip(" ").upper() in _WINDOWS_RESERVED_DEVICES for seg in rel_path.split("/"))


def parse_code_ref(ref: str) -> tuple[str, int, int]:
    """Valida e normaliza `<caminho_relativo>:<linha>` ou `<caminho>:<inicio>-<fim>`."""
    if not isinstance(ref, str) or not ref:
        raise ValueError("Referência de código ausente ou não-string.")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in ref):
        raise ValueError(f"Referência de código contém caractere de controle inválido: {ref!r}")
    if ref != ref.strip():
        raise ValueError(f"Referência de código contém espaços externos inválidos: {ref!r}")
    normalized = ref.replace("\\", "/")
    if normalized.startswith(("/", "~")) or _DRIVE_PREFIX_RE.match(normalized):
        raise ValueError(f"Caminho absoluto não permitido em referência de código: {ref!r}")
    match = CODE_REF_RE.match(normalized)
    if not match:
        raise ValueError(f"Referência fora do formato `<caminho_relativo>:<linha>` ou `<caminho>:<inicio>-<fim>`: {ref!r}")
    rel_path = match.group("path")
    parts = rel_path.split("/")
    if "//" in rel_path or rel_path.endswith("/") or any(s in {"", ".", ".."} or s.endswith((" ", ".")) for s in parts):
        raise ValueError(f"Traversal ou caminho relativo inválido em referência de código: {ref!r}")
    if _has_reserved_device_segment(rel_path):
        raise ValueError(f"Nome de dispositivo reservado não permitido em referência de código: {ref!r}")
    start_line = int(match.group("start"))
    end_line = int(match.group("end")) if match.group("end") is not None else start_line
    if start_line < 1 or end_line < start_line:
        raise ValueError(f"Intervalo de linhas inválido ({start_line}-{end_line}) em referência: {ref!r}")
    return rel_path, start_line, end_line


def _parse_row_ref(
    raw_row: dict[str, Any], field_name: str, row_label: str, errors: list[str]
) -> tuple[str, int, int] | None:
    raw_val = raw_row.get(field_name)
    if not isinstance(raw_val, str) or not raw_val:
        errors.append(f"{row_label}.{field_name}: referência obrigatória ausente.")
        return None
    try:
        return parse_code_ref(raw_val)
    except ValueError as exc:
        errors.append(f"{row_label}.{field_name}: {exc}")
        return None


def _is_facade_overlap(first: tuple[str, int, int], second: tuple[str, int, int]) -> bool:
    """Interseção simétrica de intervalos fechados com comparação de caminho case-insensitive."""
    f_path, f_start, f_end = first
    s_path, s_start, s_end = second
    return f_path.lower() == s_path.lower() and f_start <= s_end and s_start <= f_end


def is_test_path(rel_path: str) -> bool:
    """Reconhece caminhos reais de teste por diretório dedicado ou convenção de nome de arquivo."""
    parts = [seg.lower() for seg in rel_path.replace("\\", "/").split("/") if seg]
    return bool(parts) and (any(seg in _TEST_DIR_SEGMENTS for seg in parts[:-1]) or bool(_TEST_FILE_RE.match(parts[-1])))


def normalize_and_validate_verification_rows(verifications: object) -> tuple[list[dict[str, str]], list[str]]:
    """Normaliza e valida linhas de verificação com travas anti-fachada e anti-teste-de-produção."""
    if not isinstance(verifications, list) or not verifications:
        return [], ["verifications deve ser uma lista não vazia de objetos de verificação."]
    normalized_rows: list[dict[str, str]] = []
    seen_targets: set[tuple[str, str]] = set()
    errors: list[str] = []
    for idx, raw_row in enumerate(verifications):
        label = f"verifications[{idx}]"
        if not isinstance(raw_row, dict):
            errors.append(f"{label}: esperado dicionário, recebido {type(raw_row).__name__}.")
            continue
        err_before = len(errors)
        kind = _clean_str(raw_row.get("kind")).lower()
        if kind not in ALLOWED_VERIFICATION_KINDS:
            errors.append(f"{label}.kind: valor inválido {raw_row.get('kind')!r}.")
        target_id = _clean_str(raw_row.get("target_id"))
        if len(target_id) < MIN_TARGET_ID_LEN:
            errors.append(f"{label}.target_id: obrigatório com >= {MIN_TARGET_ID_LEN} caracteres.")
        elif kind in ALLOWED_VERIFICATION_KINDS:
            dup_key = (kind, target_id.lower())
            if dup_key in seen_targets:
                errors.append(f"{label}: alvo duplicado para ({kind}, {target_id!r}); informe apenas 1 linha por alvo.")
            else:
                seen_targets.add(dup_key)
        outcome = _clean_str(raw_row.get("outcome")).lower()
        if outcome not in ALLOWED_VERIFICATION_OUTCOMES:
            errors.append(f"{label}.outcome: valor inválido {raw_row.get('outcome')!r}.")
        writer = _parse_row_ref(raw_row, "writer_ref", label, errors)
        consumer = _parse_row_ref(raw_row, "consumer_ref", label, errors)
        test_ref = _parse_row_ref(raw_row, "test_ref", label, errors)
        if writer and is_test_path(writer[0]):
            errors.append(f"{label}: trava anti-fachada — writer_ref ({_format_ref(*writer)}) não pode apontar para arquivo de teste.")
        if consumer and is_test_path(consumer[0]):
            errors.append(f"{label}: trava anti-fachada — consumer_ref ({_format_ref(*consumer)}) não pode apontar para arquivo de teste.")
        if writer and consumer and _is_facade_overlap(writer, consumer):
            errors.append(f"{label}: trava anti-fachada violada — consumer_ref ({_format_ref(*consumer)}) sobrepõe writer_ref ({_format_ref(*writer)}).")
        if test_ref and not is_test_path(test_ref[0]):
            errors.append(f"{label}: trava anti-teste-de-produção — test_ref ({_format_ref(*test_ref)}) não aponta para caminho real de teste.")
        if test_ref and writer and _is_facade_overlap(test_ref, writer):
            errors.append(f"{label}: trava anti-teste-de-produção — test_ref sobrepõe writer_ref.")
        if test_ref and consumer and _is_facade_overlap(test_ref, consumer):
            errors.append(f"{label}: trava anti-teste-de-produção — test_ref sobrepõe consumer_ref.")
        notes = _clean_str(raw_row.get("notes"))
        if not notes or _is_generic_placeholder(notes) or len(notes) < MIN_NOTES_LEN:
            errors.append(f"{label}.notes: nota factual >= {MIN_NOTES_LEN} chars sem placeholder.")
        if len(errors) == err_before and writer and consumer and test_ref:
            normalized_rows.append({"kind": kind, "target_id": target_id, "outcome": outcome, "writer_ref": _format_ref(*writer), "consumer_ref": _format_ref(*consumer), "test_ref": _format_ref(*test_ref), "notes": notes})
    return normalized_rows, errors


def _resolve_target_auth_ids(target_id: str, authorizations: set[str] | dict[str, set[str]]) -> set[str]:
    if not isinstance(authorizations, dict):
        return authorizations
    target_lower = target_id.strip().lower()
    scoped: set[str] = set()
    for key, vals in authorizations.items():
        if isinstance(key, str) and key.strip().lower() == target_lower and isinstance(vals, (set, frozenset, list, tuple)):
            scoped.update(str(v).strip() for v in vals if isinstance(v, str) and v.strip())
    return scoped


def _matches_authorization(target_id: str, notes: str, authorized_ids: set[str] | dict[str, set[str]]) -> bool:
    """Aceita apenas match exato de ID ou ID canônico vinculado ao target_id citado em notes com fronteira de token."""
    resolved = _resolve_target_auth_ids(target_id, authorized_ids)
    clean_ids = {t.strip() for t in resolved if isinstance(t, str) and t.strip()}
    target_lower = target_id.strip().lower()
    for auth_id in clean_ids:
        if auth_id.lower() == target_lower:
            return True
        if _CANONICAL_ID_RE.match(auth_id) and re.search(
            rf"(?<![A-Za-z0-9_-]){re.escape(auth_id)}(?![A-Za-z0-9_-])", notes, re.IGNORECASE
        ):
            return True
    return False


def evaluate_verification_completeness(
    *,
    normalized_rows: list[dict[str, str]],
    required_criteria_ids: set[str],
    linked_vision_ids: set[str],
    open_gap_targets: set[str] | dict[str, set[str]],
    human_approved_cut_ids: set[str] | dict[str, set[str]],
    disk_ref_errors: list[str],
) -> list[str]:
    """Avalia completude matemática da verificação contra critérios, visão vinculada, lacunas e disco."""
    failures = [f"Referência física inválida em disco: {_clean_str(err)}" for err in disk_ref_errors if _clean_str(err)]
    verified_criteria = {r["target_id"] for r in normalized_rows if r.get("kind") == "criterion"}
    verified_visions = {r["target_id"] for r in normalized_rows if r.get("kind") == "vision"}
    missing_criteria = sorted(c for c in required_criteria_ids if _clean_str(c) and c not in verified_criteria)
    if missing_criteria:
        failures.append(f"Critérios obrigatórios sem linha kind='criterion' ({len(missing_criteria)}): {', '.join(missing_criteria)}")
    missing_visions = sorted(v for v in linked_vision_ids if _clean_str(v) and v not in verified_visions)
    if missing_visions:
        failures.append(f"Itens de visão vinculados sem linha kind='vision' ({len(missing_visions)}): {', '.join(missing_visions)}")
    for row in normalized_rows:
        kind, target_id, outcome, notes = row.get("kind", ""), row.get("target_id", ""), row.get("outcome", ""), row.get("notes", "")
        if outcome == "not_met":
            failures.append(f"Alvo '{target_id}' ({kind}) marcado como 'not_met' bloqueia aprovação.")
        elif outcome == "simplified_with_cut" and not (
            _matches_authorization(target_id, notes, open_gap_targets)
            or _matches_authorization(target_id, notes, human_approved_cut_ids)
        ):
            failures.append(
                f"Alvo '{target_id}' ({kind}) com 'simplified_with_cut' sem lacuna aberta "
                "em reachability_gaps nem decisão aprovada por humano."
            )
    return failures


def validate_spec_cohesion_limit(existing_criteria_count: int, is_new_criterion: bool, has_human_override: bool) -> list[str]:
    """Impõe teto de coesão de critérios por Spec, exigindo fatiamento ou override humano explícito."""
    projected = existing_criteria_count + (1 if is_new_criterion else 0)
    if projected > MAX_CRITERIA_PER_SPEC and not has_human_override:
        return [f"Limite de coesão violado: Spec atingiria {projected} critérios (máximo permitido: {MAX_CRITERIA_PER_SPEC}). Fatie em uma Spec menor ou registre decisão com approved_by_human=True."]
    return []


def validate_spec_domain_scope(domain_scope: str, has_human_override: bool = False) -> list[str]:
    """Valida que domain_scope declara 1 domínio coeso único (>= 3 chars), sem múltiplos domínios."""
    clean = _clean_str(domain_scope)
    if not clean:
        return []
    if len(clean) < MIN_DOMAIN_SCOPE_LEN:
        return [f"domain_scope inválido ({clean!r}): informe 1 domínio coeso com >= {MIN_DOMAIN_SCOPE_LEN} caracteres."]
    if _MULTI_DOMAIN_RE.search(clean) and not has_human_override:
        return [f"domain_scope ({clean!r}) agrega múltiplos domínios sem override humano aprovado; fatie em Specs separadas com 1 domínio coeso cada."]
    return []


def check_domain_scope_cohesion(active_specs: list[dict[str, Any]], overrides_by_spec: set[str]) -> list[str]:
    """Valida coesão de specs.domain_scope em todas as specs ativas para consumo no gate de projeto."""
    norm_overrides = {_clean_str(sid).lower() for sid in overrides_by_spec if _clean_str(sid)}
    failures: list[str] = []
    for spec in active_specs:
        if not isinstance(spec, dict) or not _clean_str(spec.get("id")):
            continue
        sid, scope_kind, domain_scope = _clean_str(spec.get("id")), (_clean_str(spec.get("scope_kind")).lower() or "user_facing"), _clean_str(spec.get("domain_scope"))
        has_override = sid.lower() in norm_overrides
        if scope_kind == "user_facing" and not domain_scope:
            if not has_override:
                failures.append(f"Spec '{sid}': domain_scope ausente em spec user_facing ativa; informe 1 domínio coeso.")
            continue
        failures.extend(f"Spec '{sid}': {err}" for err in validate_spec_domain_scope(domain_scope, has_override))
    return failures
