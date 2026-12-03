"""Detect credential-shaped text without retaining or logging the values.

These rules are original, based on public credential formats; no third-party
rule set is bundled. Detection is a safety net, not a guarantee of secrecy.
"""
from __future__ import annotations

import math
import os
import re
from collections import Counter
from typing import Any

# Python's \b treats accented letters as word characters but JavaScript's does
# not; spell out an ASCII boundary so the generated detectors agree.
_B = r"(?:(?<=[A-Za-z0-9_])(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])(?=[A-Za-z0-9_]))"


def _compile(pattern: str, flags: int = 0) -> re.Pattern[str]:
    return re.compile(pattern.replace(r"\b", _B), flags)


# Order specific formats before broad contextual and entropy rules.
_RULES = tuple((name, _compile(pattern, flags)) for name, pattern, flags in (
    # A truncated block (no END line) is redacted through the end of the text.
    ("private_key", r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----(?:[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----|[\s\S]*)", 0),
    ("url_credentials", r"\b[a-z][a-z0-9+.-]*://[^\s/@:]*:[^\s/@]+@[^\s]+", re.I),
    ("slack_webhook", r"https://hooks\.slack\.com/services/[A-Za-z0-9/_-]+", 0),
    ("google", r"\bAIza[A-Za-z0-9_-]{20,}\b", 0),
    ("github", r"\b(?:gh[pousr]_[A-Za-z0-9_]{10,}|github_pat_[A-Za-z0-9_]{10,})\b", 0),
    ("gitlab", r"\bglpat-[A-Za-z0-9_-]{10,}\b", 0),
    ("huggingface", r"\bhf_[A-Za-z0-9]{10,}\b", 0),
    ("sendgrid", r"\bSG\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b", 0),
    ("twilio", r"\bSK[0-9a-fA-F]{32}\b", 0),
    ("telegram", r"\b[0-9]{7,12}:[A-Za-z0-9_-]{30,}\b", 0),
    ("aws_access", r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b", 0),
    ("slack", r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b", 0),
    ("npm", r"\bnpm_[A-Za-z0-9]{20,}\b", 0),
    ("notion", r"\b(?:ntn_|secret_)[A-Za-z0-9]{12,}\b", 0),
    ("api_key", r"\bsk[-_][A-Za-z0-9_-]{8,}\b", 0),
    ("jwt", r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b", 0),
    # Case-sensitive scheme and a token-like value: a digit, base64 symbol or
    # inner capital, or 16+ characters (longer than ordinary words).
    ("authorization", r"\b(?:Bearer|bearer|BEARER|Basic|BASIC)\s+(?:(?=[A-Za-z0-9._~+/=-]*(?:[0-9+/=]|[a-z][A-Z]))[A-Za-z0-9._~+/=-]{8,}|[A-Za-z0-9._~+/=-]{16,})", 0),
    ("credential", r'''(\b(?:[A-Za-z0-9_-]*(?:api[_-]?key|access[_-]?key|client[_-]?key|private[_-]?key|token|secret|password|passphrase|credential|pwd)[A-Za-z0-9_-]*)["']?\s*(?:[:=]|\bis\b)\s*)(?!["']?\[redacted\])("[^"\n]*"|'[^'\n]*'|[^\s"'`,;}{\[\]]+)''', re.I),
))
_TOKEN = re.compile(r"(?<![A-Za-z0-9_+/=-])[A-Za-z0-9_+/=-]{20,}(?![A-Za-z0-9_+/=-])")
# Digit runs inside identifiers (such as UUIDs) are not card numbers.
_CARD = re.compile(r"(?<![0-9A-Za-z-])(?:[0-9][ -]?){13,19}(?![0-9A-Za-z])")
_HASH_CONTEXT = _compile(r"\b(?:commit|sha(?:1|256|384|512)?|hash|checksum|digest|integrity)\b", re.I)
_SECRET_CONTEXT = re.compile(r"(?:token|secret|password|api[_-]?key|credential)", re.I)
_PROSE_VALUE = re.compile(r"^(?:important|required|necessary|needed|missing|unknown|known|correct|wrong|valid|invalid|secure|strong|weak|safe|unsafe|enabled|disabled|stored|set|empty|optional|public|private|protected|available|unavailable|configured|provided|supplied|managed|defined|saved|used|generated|expired|rotated|compromised|encrypted|hidden|exposed|not)$", re.I)
_STRUCTURAL = re.compile(r"(?:^id$|_id$|_ids$|_hash$|_checksum$|(?:^|_)path$|^cwd$)", re.I)
_METRIC = re.compile(r"^(?:(?:(?:input|output|prompt|completion|total|max|min|cached|reasoning)[_-]?)?tokens(?:[_-]?(?:used|count|usage|limit|remaining|total))?|tokens?[_-]?(?:count|usage|limit|used|remaining))$", re.I)
_SENSITIVE = re.compile(r"(?:token|secret|password|api[_-]?key|(?:^|[_-])auth(?:[_-]|$)|authorization|cookie|credential|private[_-]?key|access[_-]?key|client[_-]?key)", re.I)
# Unquoted values that read as code: comparisons, numbers, identifiers, member access, calls.
_CODE_VALUE = re.compile(r"^(?:=.*|[-+]?[0-9]+(?:\.[0-9]+)?|[A-Za-z_$][A-Za-z_$]*(?:\.[A-Za-z_$][A-Za-z0-9_$]*)*(?:\(.*)?)$")
_ENV_NAME = re.compile(r"^[A-Z0-9_]*[A-Z][A-Z0-9_]*$")
_UUID_HEX = re.compile(r"^[0-9a-f]{12}[1-8][0-9a-f]{3}[89ab][0-9a-f]{15}$", re.I)
_AWS_SECRET = re.compile(r"^(?=.*[A-Z])(?=.*[a-z])(?=.*[0-9])[A-Za-z0-9/+]{40}$")
_WORD_PREFIX = re.compile(r"[^\s\"'`()<>\[\]{}]*$")


def _entropy(value: str) -> float:
    counts = Counter(value)
    return -sum((n / len(value)) * math.log2(n / len(value)) for n in counts.values())


def _luhn(number: str) -> bool:
    digits = [int(c) for c in number if c.isdigit()]
    if not 13 <= len(digits) <= 19 or len(set(digits)) == 1:
        return False
    total = 0
    for i, digit in enumerate(reversed(digits)):
        if i % 2:
            digit *= 2
            if digit > 9:
                digit -= 9
        total += digit
    return total % 10 == 0


def _benign_credential(label: str, value: str) -> bool:
    name = re.match(r"[A-Za-z0-9_-]*", label).group()
    if _METRIC.fullmatch(name):
        return True
    if re.search(r"(?<![A-Za-z0-9_])is\s*$", label, re.I):
        return bool(_PROSE_VALUE.fullmatch(value.strip("\"'.,!?")) or _CODE_VALUE.fullmatch(value))
    if value[:1] in ("\"", "'") or _ENV_NAME.fullmatch(name):
        return False
    return bool(_CODE_VALUE.fullmatch(value))


def _benign_token(value: str, text: str, start: int) -> bool:
    prefix = text[max(0, start - 40):start]
    word = _WORD_PREFIX.search(text[max(0, start - 200):start]).group()
    if (value.startswith("/") or re.search(r"(?:^|=)(?:/|\./|\.\./)", value)
            or value.lower() in "abcdefghijklmnopqrstuvwxyz" or _HASH_CONTEXT.search(prefix)):
        return True
    # URLs, domains, paths, data URIs and SRI hashes; bare AWS-style secrets still count.
    if (word.endswith((".", "/")) or "://" in word or ";base64," in word
            or re.match(r"sha(?:256|384|512)-", value, re.I)
            or ("/" in value and not _AWS_SECRET.fullmatch(value))):
        return True
    if re.fullmatch(r"[0-9a-fA-F]{40}", value):  # git object id
        return True
    return bool(_UUID_HEX.fullmatch(value)) and not _SECRET_CONTEXT.search(prefix)


def redact_text(text: str, *, check_entropy: bool = True) -> tuple[str, Counter[str]]:
    """Return redacted text and counts by type, never the matched values."""
    counts: Counter[str] = Counter()
    for kind, pattern in _RULES:
        def replace(match: re.Match[str]) -> str:
            if kind == "credential" and _benign_credential(match.group(1), match.group(2)):
                return match.group(0)
            counts[kind] += 1
            return (match.group(1) if kind == "credential" else "") + "[redacted]"
        text = pattern.sub(replace, text)
    def card(match: re.Match[str]) -> str:
        if not _luhn(match.group()):
            return match.group()
        counts["card"] += 1
        return "[redacted]"
    text = _CARD.sub(card, text)
    def entropy(match: re.Match[str]) -> str:
        value = match.group()
        if _benign_token(value, text, match.start()):
            return value
        is_hex = bool(re.fullmatch(r"[0-9a-fA-F]+", value))
        if ((is_hex and len(value) >= 32 and _entropy(value.lower()) >= 3.0)
                or (not is_hex and len(value) >= 20 and _entropy(value) >= 4.0)):
            counts["entropy"] += 1
            return "[redacted]"
        return value
    if check_entropy:
        text = _TOKEN.sub(entropy, text)
    return text, counts


def sanitize(value: Any) -> tuple[Any, Counter[str]]:
    """Recursively sanitize an object and return aggregate counts."""
    counts: Counter[str] = Counter()
    def visit(item: Any, key_hint: str = "") -> Any:
        if isinstance(item, dict):
            result = {}
            for key, child in item.items():
                if not _METRIC.fullmatch(str(key)) and (str(key).lower() == "key" or _SENSITIVE.search(str(key))) and child not in (None, "", "[redacted]", "[REDACTED]", "[credential blocked]"):
                    counts["credential_field"] += 1
                    result[key] = "[redacted]"
                else:
                    result[key] = visit(child, str(key))
            return result
        if isinstance(item, (list, tuple)):
            return [visit(child, key_hint) for child in item]
        if isinstance(item, str):
            cleaned, found = redact_text(item, check_entropy=not bool(_STRUCTURAL.search(key_hint)))
            counts.update(found)
            return cleaned
        return item
    return visit(value), counts


def strict_mode() -> bool:
    return os.environ.get("TITAN_SECRET_MODE", "").strip().lower() == "strict"
