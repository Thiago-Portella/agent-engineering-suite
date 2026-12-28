# Role: policy
"""Política pura de higiene e rigor anti-trapaça para TypeScript/JavaScript (.ts/.tsx/.js/.jsx)."""

from __future__ import annotations

import re

__all__ = [
    "audit_ts_hygiene_and_tests",
    "audit_ts_test_blocks",
    "find_silent_ts_catch_fallbacks",
    "find_unjustified_ts_suppressions",
    "scan_ts_source",
]

_DIRECTIVE_START_RE = re.compile(
    r"^\s*/*\s*(@ts-(?:ignore|nocheck|expect-error)|eslint-disable(?:-(?:next-)?line)?)(?=$|[\s:,;-])(.*)$",
    re.IGNORECASE | re.DOTALL,
)
_JUSTIFICATION_SEP_RE = re.compile(r"(?:--|:)\s*(.+)$")
_BLOCK_STAR_PREFIX_RE = re.compile(r"(?m)^\s*\*+\s?")
_CATCH_HEAD_RE = re.compile(r"(?<!\.)\bcatch\s*(?:\([^)]*\))?\s*\{")
_CATCH_DIAGNOSTIC_RE = re.compile(
    r"\bthrow\b|\bconsole\s*\.\s*(?:error|warn|info|debug|log)\s*\(|\blogger\b|\blog\s*(?:\.\s*[A-Za-z_]\w*)?\s*\("
)
_MAGIC_RETURN_RE = re.compile(
    r"\breturn\s*(?:;|(?:null|undefined|false|0(?:\.0+)?|\[\s*\]|\{\s*\}|\"\"|''|``)"
    r"(?:\s+as\s+[A-Za-z0-9_<>\[\].,\s|&?]+)?\s*(?:;|$|\n|\}))"
)
_JS_TEST_HEAD_RE = re.compile(
    r"\b(?:test|it)(?:\.(?:only|concurrent|sequential))?\s*\(\s*(?:'([^']*)'|\"([^\"]*)\"|`([^`]*)`)\s*,"
)
_EXPECT_CALL_RE = re.compile(r"(?<!\.)\bexpect\s*\(")
_EXPECT_CHAIN_RE = re.compile(r"\s*(?:\.\s*(?:resolves|rejects))?(?:\s*\.\s*(not))?\s*\.\s*([A-Za-z_]\w*)\s*\(")
_OTHER_ASSERT_RE = re.compile(r"\bassert\s*\(|\bassert\.[A-Za-z_]\w*\s*\(|\bshould\.[A-Za-z_]\w*\s*\(")
_MOCK_CALL_RE = re.compile(r"\b(?:vi|jest)\s*\.\s*(?:mock|doMock|spyOn|fn)\s*\(")
_MODULE_MOCK_RE = re.compile(r"\b(?:vi|jest)\s*\.\s*(?:mock|doMock)\s*\(")
_MOCK_META_SUBJECT_RE = re.compile(r"\.mock\.(?:calls|results|instances|contexts|lastCall)\b")

_SHALLOW_POS_MATCHERS = frozenset({"toBeDefined", "toBeTruthy"})
_SHALLOW_NEG_MATCHERS = frozenset({"toBeNull", "toBeUndefined"})
_MOCK_CALL_MATCHERS = frozenset({
    "toHaveBeenCalled", "toHaveBeenCalledTimes", "toHaveBeenCalledWith",
    "toHaveBeenLastCalledWith", "toHaveBeenNthCalledWith", "toHaveReturned",
    "toHaveReturnedTimes", "toHaveReturnedWith", "toHaveLastReturnedWith",
    "toHaveNthReturnedWith", "toBeCalled", "toBeCalledTimes", "toBeCalledWith",
    "lastCalledWith", "nthCalledWith",
})
_REGEX_PREV_CHARS = frozenset({"", "=", "(", "[", ",", ":", ";", "!", "&", "|", "?", "{", "}", "+", "-", "*", "%", "^", "~", "<", ">"})
_REGEX_PREV_WORDS = frozenset({"return", "throw", "case", "typeof", "void", "delete", "in", "instanceof", "new", "of", "await", "yield"})
_MOCK_WITHOUT_REAL_ASSERT_LIMIT = 4
_SEVERE_MOCK_LIMIT = 6
_MIN_JUSTIFICATION_LEN = 3


def _can_start_regex(masked: list[str], nxt: str) -> bool:
    idx = len(masked) - 1
    while idx >= 0 and masked[idx] in {" ", "\t", "\r", "\n"}:
        idx -= 1
    prev = masked[idx] if idx >= 0 else ""
    if prev in _REGEX_PREV_CHARS:
        return not (nxt == ">" and prev in {"}", ">"})
    if nxt != ">" and (prev.isalnum() or prev in {"_", "$"}):
        end = idx + 1
        while idx >= 0 and (masked[idx].isalnum() or masked[idx] in {"_", "$"}):
            idx -= 1
        return "".join(masked[idx + 1 : end]) in _REGEX_PREV_WORDS
    return False


def _find_regex_end(code: str, start: int) -> int | None:
    n, j, in_class = len(code), start + 1, False
    while j < n:
        c = code[j]
        if c in {"\n", "\r"}:
            return None
        if c == "\\":
            if j + 1 >= n or code[j + 1] in {"\n", "\r"}:
                return None
            j += 2
            continue
        if c == "[":
            in_class = True
        elif c == "]" and in_class:
            in_class = False
        elif c == "/" and not in_class:
            return j
        j += 1
    return None


def _scan_template_chunk(
    code: str, start: int, no_comments: list[str], masked: list[str], template_depths: list[int], line_no: int
) -> tuple[int, int]:
    n, i = len(code), start
    while i < n:
        cur = code[i]
        no_comments.append(cur)
        line_no += int(cur == "\n")
        if cur == "\\" and i + 1 < n:
            nxt_c = code[i + 1]
            no_comments.append(nxt_c)
            line_no += int(nxt_c == "\n")
            masked.extend((" ", "\n" if nxt_c == "\n" else " "))
            i += 2
            continue
        if cur == "$" and i + 1 < n and code[i + 1] == "{":
            no_comments.append("{")
            masked.extend(("$", "{"))
            template_depths.append(0)
            return i + 2, line_no
        if cur == "`":
            masked.append("`")
            return i + 1, line_no
        masked.append("\n" if cur == "\n" else " ")
        i += 1
    return i, line_no


def _scan_quoted_string(
    code: str, start: int, quote: str, no_comments: list[str], masked: list[str], line_no: int
) -> tuple[int, int]:
    n, i = len(code), start + 1
    no_comments.append(quote)
    masked.append(quote)
    while i < n:
        cur = code[i]
        no_comments.append(cur)
        if cur == "\n":
            masked.append("\n")
            return i + 1, line_no + 1
        if cur == "\\" and i + 1 < n:
            esc = code[i + 1]
            no_comments.append(esc)
            line_no += int(esc == "\n")
            masked.extend((" ", "\n" if esc == "\n" else " "))
            i += 2
            continue
        if cur == quote:
            masked.append(quote)
            return i + 1, line_no
        masked.append(" ")
        i += 1
    return i, line_no


def scan_ts_source(content: str) -> tuple[str, str, list[tuple[int, str, bool]]]:
    """Separa comentários reais de código TS/JS preservando índices e mascarando literais."""
    no_comments: list[str] = []
    masked: list[str] = []
    comments: list[tuple[int, str, bool]] = []
    template_depths: list[int] = []
    n, i, line_no = len(content), 0, 1
    while i < n:
        ch, nxt = content[i], content[i + 1] if i + 1 < n else ""
        if ch == "/" and nxt == "/":
            nl = content.find("\n", i)
            end = n if nl == -1 else nl
            pad = " " * (end - i)
            no_comments.extend(pad)
            masked.extend(pad)
            comments.append((line_no, content[i + 2 : end], False))
            i = end
            continue
        if ch == "/" and nxt == "*":
            close = content.find("*/", i + 2)
            end = n if close == -1 else close + 2
            raw = content[i:end]
            pad = ["\n" if c == "\n" else " " for c in raw]
            no_comments.extend(pad)
            masked.extend(pad)
            comments.append((line_no, content[i + 2 : n if close == -1 else close], True))
            line_no += raw.count("\n")
            i = end
            continue
        if ch == "/" and not (masked and masked[-1] == "<") and _can_start_regex(masked, nxt):
            rx_end = _find_regex_end(content, i)
            if rx_end is not None:
                no_comments.extend(content[i : rx_end + 1])
                masked.extend(["/", *(" " for _ in range(i + 1, rx_end)), "/"])
                i = rx_end + 1
                continue
        if ch in {"'", '"'}:
            i, line_no = _scan_quoted_string(content, i, ch, no_comments, masked, line_no)
            continue
        if ch == "`":
            no_comments.append("`")
            masked.append("`")
            i, line_no = _scan_template_chunk(content, i + 1, no_comments, masked, template_depths, line_no)
            continue
        if ch == "{" and template_depths:
            template_depths[-1] += 1
        elif ch == "}" and template_depths:
            if template_depths[-1] == 0:
                template_depths.pop()
                no_comments.append("}")
                masked.append("}")
                i, line_no = _scan_template_chunk(content, i + 1, no_comments, masked, template_depths, line_no)
                continue
            template_depths[-1] -= 1
        line_no += int(ch == "\n")
        no_comments.append(ch)
        masked.append(ch)
        i += 1
    return "".join(no_comments), "".join(masked), comments


def _find_matching_delimiter(masked: str, open_idx: int, open_ch: str, close_ch: str) -> int:
    depth = 0
    for idx in range(open_idx, len(masked)):
        if masked[idx] == open_ch:
            depth += 1
        elif masked[idx] == close_ch:
            depth -= 1
            if depth == 0:
                return idx
    return len(masked) - 1


def _has_explicit_justification(tail: str) -> bool:
    match = _JUSTIFICATION_SEP_RE.search(tail.strip())
    if not match:
        return False
    reason = match.group(1).strip()
    return len(reason) >= _MIN_JUSTIFICATION_LEN and any(ch.isalnum() for ch in reason)


def find_unjustified_ts_suppressions(
    content: str, *, comments: list[tuple[int, str, bool]] | None = None
) -> list[str]:
    """Bloqueia @ts-ignore/@ts-nocheck/@ts-expect-error/eslint-disable sem '-- motivo' ou ': motivo'."""
    extracted = comments if comments is not None else scan_ts_source(content)[2]
    violations: list[str] = []
    for line_no, raw_body, is_block in extracted:
        normalized = _BLOCK_STAR_PREFIX_RE.sub("", raw_body).replace("\n", " ") if is_block else raw_body
        match = _DIRECTIVE_START_RE.match(normalized)
        if match and not _has_explicit_justification(match.group(2)):
            violations.append(
                f"Linha {line_no}: supressão '{match.group(1)}' sem justificativa explícita ('-- motivo' ou ': motivo')."
            )
    return violations


def find_silent_ts_catch_fallbacks(
    content: str, *, no_comments: str | None = None, masked: str | None = None
) -> list[str]:
    """Bloqueia catch em produção retornando fallback mágico sem log/diagnóstico ou throw."""
    if no_comments is None or masked is None:
        no_comments, masked, _ = scan_ts_source(content)
    violations: list[str] = []
    for match in _CATCH_HEAD_RE.finditer(masked):
        open_brace = match.end() - 1
        close_brace = _find_matching_delimiter(masked, open_brace, "{", "}")
        masked_body = masked[open_brace + 1 : close_brace]
        if not masked_body.strip() or _CATCH_DIAGNOSTIC_RE.search(masked_body):
            continue
        if _MAGIC_RETURN_RE.search(no_comments[open_brace + 1 : close_brace]):
            line_no = content.count("\n", 0, match.start()) + 1
            violations.append(
                f"Linha {line_no}: bloco 'catch' silencioso com fallback mágico sem log/diagnóstico ou 'throw'."
            )
    return violations


def _extract_ts_test_blocks(content: str, no_comments: str, masked: str) -> list[tuple[str, int, int, str, int]]:
    blocks: list[tuple[str, int, int, str, int]] = []
    for match in _JS_TEST_HEAD_RE.finditer(no_comments):
        name = (match.group(1) or match.group(2) or match.group(3) or "anonymous").strip() or "anonymous"
        open_paren = masked.find("(", match.start())
        if open_paren == -1:
            continue
        close_paren = _find_matching_delimiter(masked, open_paren, "(", ")")
        callback_slice = masked[match.end() : close_paren]
        body, arrow_rel = callback_slice, callback_slice.find("=>")
        if arrow_rel != -1:
            after_arrow = match.end() + arrow_rel + 2
            while after_arrow < close_paren and masked[after_arrow] in {" ", "\t", "\r", "\n"}:
                after_arrow += 1
            if after_arrow < close_paren and masked[after_arrow] == "{":
                body = masked[after_arrow + 1 : _find_matching_delimiter(masked, after_arrow, "{", "}")]
            else:
                body = masked[after_arrow:close_paren]
        elif (open_brace := masked.find("{", match.end(), close_paren)) != -1:
            body = masked[open_brace + 1 : _find_matching_delimiter(masked, open_brace, "{", "}")]
        blocks.append((name, match.start(), close_paren, body, content.count("\n", 0, match.start()) + 1))
    return blocks


def _classify_test_assertions(body: str) -> tuple[int, int, int, int]:
    total = shallow = strong = real_value = 0
    for exp in _EXPECT_CALL_RE.finditer(body):
        open_p = exp.end() - 1
        close_p = _find_matching_delimiter(body, open_p, "(", ")")
        if not (chain := _EXPECT_CHAIN_RE.match(body, close_p + 1)):
            continue
        negated, matcher = chain.group(1) is not None, chain.group(2)
        total += 1
        if (not negated and matcher in _SHALLOW_POS_MATCHERS) or (negated and matcher in _SHALLOW_NEG_MATCHERS):
            shallow += 1
        else:
            strong += 1
            if matcher not in _MOCK_CALL_MATCHERS and not _MOCK_META_SUBJECT_RE.search(body[open_p + 1 : close_p]):
                real_value += 1
    other = len(_OTHER_ASSERT_RE.findall(body))
    return total + other, shallow, strong + other, real_value + other


def audit_ts_test_blocks(
    content: str, *, no_comments: str | None = None, masked: str | None = None
) -> list[str]:
    """Audita asserções rasas isoladas e over-mocking em blocos test()/it() de TS/JS."""
    if no_comments is None or masked is None:
        no_comments, masked, _ = scan_ts_source(content)
    blocks = _extract_ts_test_blocks(content, no_comments, masked)
    if not blocks:
        return []
    spans = [(start, end) for _, start, end, _, _ in blocks]
    top_level_mocks = sum(1 for m in _MODULE_MOCK_RE.finditer(masked) if not any(s <= m.start() <= e for s, e in spans))
    violations: list[str] = []
    for name, _, _, body, line_no in blocks:
        total, shallow, strong, real_value = _classify_test_assertions(body)
        if total > 0 and strong == 0 and shallow == total:
            violations.append(
                f"Linha {line_no}: teste '{name}' possui apenas asserções rasas "
                "(toBeDefined/toBeTruthy/not.toBeNull/not.toBeUndefined) sem asserção forte."
            )
        block_mocks = len(_MOCK_CALL_RE.findall(body))
        effective_mocks = block_mocks + top_level_mocks
        if block_mocks >= _SEVERE_MOCK_LIMIT:
            violations.append(f"Linha {line_no}: over-mocking severo em '{name}' ({block_mocks} chamadas de mock >= {_SEVERE_MOCK_LIMIT}).")
        elif effective_mocks >= _MOCK_WITHOUT_REAL_ASSERT_LIMIT and real_value == 0:
            violations.append(
                f"Linha {line_no}: over-mocking em '{name}' ({effective_mocks} chamadas de mock >= "
                f"{_MOCK_WITHOUT_REAL_ASSERT_LIMIT} sem asserção de valor/estado real)."
            )
    return violations


def audit_ts_hygiene_and_tests(content: str, is_test: bool) -> list[str]:
    """Audita higiene e rigor anti-trapaça para código TS/JS de produção ou teste."""
    if not content:
        return []
    no_comments, masked, comments = scan_ts_source(content)
    violations = find_unjustified_ts_suppressions(content, comments=comments)
    if is_test:
        violations.extend(audit_ts_test_blocks(content, no_comments=no_comments, masked=masked))
    else:
        violations.extend(find_silent_ts_catch_fallbacks(content, no_comments=no_comments, masked=masked))
    return violations
