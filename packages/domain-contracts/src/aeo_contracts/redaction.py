"""Best-effort secret/PII redaction shared by ingestion and log boundaries.

This is not a DLP guarantee. Callers still need field allowlists, access control,
and an independent egress gate before sending material to an external model.
"""

import re
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from urllib.parse import unquote, urlsplit, urlunsplit
from uuid import UUID

MARKER = "[REDACTED]"
_SECRET_NAME = (
    r"(?:api[_-]?key|(?:access|refresh|auth|github|session)[_-]?token|token|"
    r"(?:client|api|aws)[_-]?secret|aws[_-]?secret[_-]?access[_-]?key|secret|"
    r"password|passwd|authorization|proxy[_-]?authorization|cookie|set[_-]?cookie|"
    r"private[_-]?key|credential)"
)
_SECRET_KEY = re.compile(rf"^{_SECRET_NAME}$", re.IGNORECASE)
_AUTH = re.compile(
    r"(?i)\b(?:Bearer|Basic)\s+(?!\[REDACTED\])[^\s,;\"'<>]+"
)
_COOKIE_HEADER = re.compile(r"(?im)^(\s*(?:set-cookie|cookie)\s*:\s*)[^\r\n]+")
_ASSIGNMENT = re.compile(
    rf"(?i)(?<![\w-])({_SECRET_NAME}[\"']?\s*[:=]\s*)"
    r"(\[REDACTED\]|\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|[^\s,;\]\}}<>]+)"
)
_PEM = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)",
    re.DOTALL,
)
_URI_USERINFO = re.compile(r"(?i)(\b[a-z][a-z0-9+.-]*://)[^\s/@:]*:[^\s/@]+@")
_TOKEN = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
    r"sk-[A-Za-z0-9_-]{20,}|AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9-]{10,}|"
    r"AIza[0-9A-Za-z_-]{35}|eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)\b"
)
_EMAIL = re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.IGNORECASE)


def _replace_assignment(match: re.Match[str]) -> str:
    value = match.group(2)
    quote = value[0] if value.startswith(("\"", "'")) else ""
    return f"{match.group(1)}{quote}{MARKER}{quote}"


@dataclass(frozen=True)
class Redactor:
    """Redact known literal values and common credential representations."""

    known_values: tuple[str, ...] = field(default=(), repr=False)

    def text(self, value: str) -> str:
        result = value
        # Longest first prevents partial masking of a longer configured value.
        for secret in sorted(set(self.known_values), key=len, reverse=True):
            if secret:
                result = result.replace(secret, MARKER)
        result = _PEM.sub(MARKER, result)
        result = _URI_USERINFO.sub(r"\1[REDACTED]@", result)
        result = _AUTH.sub(MARKER, result)
        result = _COOKIE_HEADER.sub(r"\1[REDACTED]", result)
        result = _ASSIGNMENT.sub(_replace_assignment, result)
        result = _TOKEN.sub(MARKER, result)
        return _EMAIL.sub("[REDACTED_EMAIL]", result)

    def document(self, value: Any, *, depth: int = 0) -> Any:
        """Redact JSON-like values without changing safe scalar data types.

        Unexpected types or ambiguous redacted keys are rejected rather than
        serialized using arbitrary repr methods. Callers must fail closed.
        """
        if depth > 40:
            raise ValueError("Redaction nesting limit exceeded")
        if isinstance(value, str):
            return self.text(value)
        if value is None or isinstance(value, (bool, int, float)):
            return value
        if isinstance(value, (datetime, date, UUID, Decimal)):
            return self.text(str(value))
        if isinstance(value, (list, tuple)):
            return [self.document(item, depth=depth + 1) for item in value]
        if isinstance(value, dict):
            result = {}
            for key, item in value.items():
                if not isinstance(key, str):
                    raise ValueError("Redaction requires string document keys")
                clean_key = self.text(key)
                if clean_key in result:
                    raise ValueError("Redaction produced ambiguous document keys")
                result[clean_key] = (
                    MARKER
                    if _SECRET_KEY.fullmatch(key)
                    else self.document(item, depth=depth + 1)
                )
            return result
        raise ValueError("Unsupported document value for redaction")


DEFAULT_REDACTOR = Redactor()


def safe_github_evidence_url(
    value: str | None, redactor: Redactor = DEFAULT_REDACTOR
) -> str | None:
    """Retain only a safe GitHub evidence path, never URL credentials or queries."""
    if not value:
        return None
    try:
        parsed = urlsplit(value)
        path = unquote(parsed.path)
        if (
            parsed.scheme != "https"
            or parsed.netloc.lower() != "github.com"
            or len(parsed.path) > 980
            or "\\" in path
            or any(ord(char) < 32 for char in value + path)
            or redactor.text(path) != path
        ):
            return None
    except (TypeError, ValueError):
        return None
    return urlunsplit(("https", "github.com", parsed.path, "", ""))
