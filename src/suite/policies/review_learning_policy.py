# Role: policy
"""Política pura de redação de segredos, extração de caminhos e destilação de notas pitfall em revisões REJECTED."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Iterable
from typing import Any

AUTO_NOTE_ID_PREFIX = "auto-reject-"
MAX_AUTO_GLOBS = 8
MAX_AUTO_BODY_CHARS = 360
MAX_AUTO_TOPIC_CHARS = 100

_CONTROL_CATEGORIES = frozenset({"Cc", "Cf"})
_DANGEROUS_TAG_RE = re.compile(r"\[(?:system|presence-mesh)\]", re.IGNORECASE)
_TOKEN_SECRET_RE = re.compile(
    r"(?:gh[pousr]_[A-Za-z0-9_]{16,}|github_pat_[A-Za-z0-9_]{16,}|sk-[A-Za-z0-9_-]{16,}|AKIA[0-9A-Z]{16})"
)
_URL_CRED_RE = re.compile(r"(://)[^\s/@?#:\"'<>]*:[^\s/@?#\"'<>]+(@)")
_AUTH_BASIC_RE = re.compile(
    r"\b(Authorization\s*[:=]\s*)Basic\s+(?!\[REDACTED\])(?:<[^\s>]+>|[^\s,;'\")\]}<>]+)",
    re.IGNORECASE,
)
_BASIC_B64_RE = re.compile(
    r"\b(?i:Basic)\s+(?!\[REDACTED\])"
    r"(?:<[^\s>]+>|(?![A-Z]?[a-z]+(?:$|[\s,;:'\")\]}<>]|\.(?:$|\s)))[A-Za-z0-9+/=_-]{4,}(?=$|[\s,;:'\")\]}<>]|\.(?:$|\s)))"
)
_BEARER_RE = re.compile(r"\bBearer\s+(?!\[REDACTED\])(?:<[^\s>]+>|[^\s,;'\")\]}<>]+)", re.IGNORECASE)
_KV_SECRET_RE = re.compile(
    r"\b([A-Za-z0-9_-]{0,40}(?:password|passwd|secret(?:[_-]key)?|token|api[_-]key|private[_-]key))\b"
    r"(\s*[:=]\s*)(?!\[REDACTED\])(?:(?:Bearer|Basic)\s+)?(?:\"[^\"\r\n]*\"|'[^'\r\n]*'|[^\s,;)\]}]+)",
    re.IGNORECASE,
)
_TOKEN_SPLIT_RE = re.compile(r"[\s,;()\[\]{}\"'`<>|]+")
_LINE_SUFFIX_RE = re.compile(r":\d+(?:-\d+)?(?::\d+)?$")
_PYTEST_SYM_SUFFIX_RE = re.compile(r"::[A-Za-z_][A-Za-z0-9_.]*$")
_SUBPATH_FILE_EXT_RE = re.compile(r"^[^/]+\.[A-Za-z][A-Za-z0-9]{0,7}$")

_SENSITIVE_EXACT_NAMES = frozenset({"credentials.json", "secrets.json", "secrets.yaml", "secrets.yml", ".npmrc", ".pypirc"})
_SENSITIVE_SUFFIXES = (".pem", ".key", ".p12", ".pfx")
_SENSITIVE_PREFIXES = ("id_rsa", "id_ed25519")
_IGNORED_ARTIFACT_DIRS: frozenset[str] = frozenset({
    "build", "dist", ".agents", ".tmp", ".venv", "venv", "node_modules",
    "__pycache__", ".git", ".pytest_cache", ".hypothesis", ".ruff_cache",
})
_IGNORED_BINARY_SUFFIXES: frozenset[str] = frozenset({
    ".exe", ".pyz", ".pyc", ".pyo", ".dll", ".so", ".dylib", ".pyd",
    ".sqlite", ".sqlite3", ".db", ".whl", ".zip", ".tar", ".gz",
    ".png", ".jpg", ".jpeg", ".gif", ".ico", ".wav", ".ogg", ".mp3",
    ".pdf", ".bin", ".dat", ".o", ".a", ".lib",
})
_KNOWN_ROOT_EXTENSIONS = frozenset({
    ".py", ".pyi", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".json", ".toml", ".yaml", ".yml",
    ".md", ".sql", ".sh", ".bash", ".cmd", ".bat", ".ps1", ".rs", ".go", ".cs", ".kt", ".kts",
    ".java", ".c", ".h", ".cpp", ".hpp", ".nvgt", ".bgt", ".txt", ".cfg", ".ini", ".xml", ".html",
    ".css", ".scss", ".lock", ".rb", ".php", ".swift", ".dart", ".lua", ".zig", ".vue", ".svelte",
})
_KNOWN_ROOT_NAMES = frozenset({"makefile", "dockerfile", ".gitignore", ".gitattributes", ".editorconfig"})


def _has_control_or_nul(text: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F or unicodedata.category(ch) in _CONTROL_CATEGORIES for ch in text)


def _truncate(text: str, limit: int) -> str:
    safe_limit = max(1, int(limit))
    if len(text) <= safe_limit:
        return text
    if safe_limit <= 3:
        return text[:safe_limit]
    trimmed = text[: safe_limit - 3].rstrip()
    return f"{trimmed}..." if trimmed else text[:safe_limit]


def redact_sensitive_text(text: str) -> str:
    """Remove caracteres de controle, redige tokens/segredos e neutraliza tags de injeção de prompt."""
    raw = "" if text is None else str(text)
    cleaned = "".join(" " if ch in "\r\n\t" else ("" if unicodedata.category(ch) in _CONTROL_CATEGORIES else ch) for ch in raw)
    cleaned = _URL_CRED_RE.sub(r"\1[REDACTED]\2", cleaned)
    cleaned = _KV_SECRET_RE.sub(r"\1\2[REDACTED]", cleaned)
    cleaned = _AUTH_BASIC_RE.sub(r"\1Basic [REDACTED]", cleaned)
    cleaned = _BASIC_B64_RE.sub("Basic [REDACTED]", cleaned)
    cleaned = _BEARER_RE.sub("Bearer [REDACTED]", cleaned)
    cleaned = _TOKEN_SECRET_RE.sub("[REDACTED]", cleaned)
    cleaned = _DANGEROUS_TAG_RE.sub(lambda m: f"({m.group(0)[1:-1]})", cleaned)
    return " ".join(cleaned.replace("<", "(").replace(">", ")").split())


def _is_sensitive_filename(rel_path: str) -> bool:
    name = rel_path.rsplit("/", 1)[-1].lower()
    return (
        name == ".env" or name.startswith(".env.") or name in _SENSITIVE_EXACT_NAMES
        or name.endswith(_SENSITIVE_SUFFIXES) or name.startswith(_SENSITIVE_PREFIXES)
    )


def _strip_edge_delimiters(token: str) -> str:
    cand = token[2:-2] if (len(token) > 4 and token.startswith("**") and token.endswith("**")) else token
    return cand.lstrip(":;!?").rstrip(".,;:!?")


def _normalize_clean_rel_path(raw_candidate: str, *, allow_line_suffix: bool = False) -> str | None:
    if not isinstance(raw_candidate, str) or not raw_candidate:
        return None
    cand = _strip_edge_delimiters(raw_candidate) if allow_line_suffix else raw_candidate.strip()
    if not cand or _has_control_or_nul(cand) or "://" in cand or cand.startswith(("/", "\\", "~")):
        return None
    if len(cand) >= 2 and cand[0].isalpha() and cand[1] == ":":
        return None
    if allow_line_suffix:
        cand = _LINE_SUFFIX_RE.sub("", _PYTEST_SYM_SUFFIX_RE.sub("", cand))
    if not cand or ":" in cand or any(ch in cand for ch in "*?[]"):
        return None
    norm = cand.replace("\\", "/")
    if norm.endswith("/"):
        return None
    raw_segments = norm.split("/")
    if ".." in raw_segments:
        return None
    while len(raw_segments) > 1 and raw_segments[0] == ".":
        raw_segments = raw_segments[1:]
    if not raw_segments or any(seg in ("", ".") or seg.endswith((" ", ".")) for seg in raw_segments):
        return None
    rel_path = "/".join(raw_segments)
    return None if _is_sensitive_filename(rel_path) else rel_path


def _is_artifact_or_binary_path(rel_path: str) -> bool:
    parts = rel_path.split("/")
    if any(seg.lower() in _IGNORED_ARTIFACT_DIRS for seg in parts[:-1]):
        return True
    lower_name = parts[-1].lower()
    return any(lower_name.endswith(suffix) for suffix in _IGNORED_BINARY_SUFFIXES)


def _looks_like_concrete_file_path(rel_path: str) -> bool:
    basename = rel_path.rsplit("/", 1)[-1]
    if "/" in rel_path:
        return bool(_SUBPATH_FILE_EXT_RE.fullmatch(basename))
    lower_name = basename.lower()
    dot_idx = lower_name.rfind(".")
    return lower_name in _KNOWN_ROOT_NAMES or (dot_idx > 0 and lower_name[dot_idx:] in _KNOWN_ROOT_EXTENSIONS)


def extract_concrete_relative_paths(
    texts: Iterable[str],
    *,
    known_workspace_files: Iterable[str] | None = None,
    max_globs: int = MAX_AUTO_GLOBS,
) -> list[str]:
    """Extrai caminhos relativos concretos, validados contra traversal, absolutos e arquivos sensíveis."""
    limit = max(0, int(max_globs))
    if limit == 0:
        return []
    canonical_map: dict[str, str] | None = None
    if known_workspace_files is not None:
        canonical_map = {}
        for raw_known in known_workspace_files:
            if (norm_known := _normalize_clean_rel_path(raw_known, allow_line_suffix=False)) is not None:
                if not _is_artifact_or_binary_path(norm_known):
                    canonical_map.setdefault(norm_known.lower(), norm_known)
        if not canonical_map:
            return []
    found: set[str] = set()
    for raw_text in texts:
        if not isinstance(raw_text, str) or not raw_text:
            continue
        for token in _TOKEN_SPLIT_RE.split(raw_text):
            if not token or (rel := _normalize_clean_rel_path(token, allow_line_suffix=True)) is None:
                continue
            if _is_artifact_or_binary_path(rel):
                continue
            if canonical_map is not None:
                if (matched := canonical_map.get(rel.lower())) is not None:
                    found.add(matched)
            elif _looks_like_concrete_file_path(rel):
                found.add(rel)
    return sorted(found)[:limit]


def distill_rejection_pitfall_note(
    *,
    spec_id: str | None,
    reviewer_role: str,
    summary: str,
    gaps: list[dict[str, Any]] | None,
    known_workspace_files: Iterable[str] | None = None,
    max_globs: int = MAX_AUTO_GLOBS,
    max_body_chars: int = MAX_AUTO_BODY_CHARS,
) -> dict[str, Any] | None:
    """Destila um veredito REJECTED em nota pitfall escopada e determinística, ou None se sem caminhos válidos."""
    raw_texts, gap_snippets, first_title = [], [], ""
    for gap in gaps or []:
        if not isinstance(gap, dict):
            continue
        raw_title, raw_detail = str(gap.get("title") or ""), str(gap.get("detail") or "")
        raw_texts.extend((raw_title, raw_detail))
        clean_title, clean_detail = redact_sensitive_text(raw_title), redact_sensitive_text(raw_detail)
        if clean_title and not first_title:
            first_title = clean_title
        snippet = f"{clean_title}: {clean_detail}" if (clean_title and clean_detail) else (clean_title or clean_detail)
        if snippet and snippet not in gap_snippets:
            gap_snippets.append(snippet)
    raw_summary = str(summary or "")
    raw_texts.append(raw_summary)

    path_globs = extract_concrete_relative_paths(raw_texts, known_workspace_files=known_workspace_files, max_globs=max_globs)
    if not path_globs:
        return None

    clean_spec, clean_role = str(spec_id or "").strip(), str(reviewer_role or "").strip().lower()
    digest = hashlib.sha256(f"{clean_spec}|{clean_role}|{','.join(path_globs)}".encode("utf-8")).hexdigest()[:10]
    spec_slug = re.sub(r"[^a-z0-9]+", "-", clean_spec.lower()).strip("-")[:32].rstrip("-") or "general"
    note_id = f"{AUTO_NOTE_ID_PREFIX}{spec_slug}-{digest}"

    clean_summary, display_role = redact_sensitive_text(raw_summary), (redact_sensitive_text(clean_role) or "reviewer")
    headline = first_title or clean_summary or redact_sensitive_text(path_globs[0])
    topic = _truncate(f"Rejeicao {display_role} ({spec_slug}): {headline}", MAX_AUTO_TOPIC_CHARS)
    body_parts = list(gap_snippets)
    if clean_summary and clean_summary not in body_parts:
        body_parts.append(clean_summary)
    body = _truncate(" | ".join(body_parts) or f"Revisao rejeitada ({display_role}) em {', '.join(path_globs)}", max_body_chars)
    return {"id": note_id, "kind": "pitfall", "priority": "high", "topic": topic, "body": body, "path_globs": path_globs}
