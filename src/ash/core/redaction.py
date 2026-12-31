"""Conservative secret redaction for user-visible exports and diagnostics."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, unquote, urlencode, urlparse, urlunparse


_SECRET_VALUE_ASSIGNMENT = re.compile(
    r"""(?ix)
    (?P<field_quote>(?:\\?["'])?)
    (?P<field>(?:api[_-]?key|access[_-]?token|auth[_-]?token|secret|password|token))\b
    (?P<closing_field_quote>(?:\\?["'])?)
    (?P<separator>\s*[=:]\s*)
    (?:
        (?P<escaped_double>\\"(?:\\.|[^"\\])*?(?<!\\)\\")
        |
        (?P<double>"(?:\\.|[^"\\])*")
        |
        (?P<single>'(?:\\.|[^'\\])*')
        |
        (?P<unquoted>(?!\\?["'])[^\s,;"']+)
    )
    """
)
_UNTERMINATED_SECRET_VALUE_ASSIGNMENT = re.compile(
    r"""(?ix)
    (?P<field_quote>(?:\\?["'])?)
    (?P<field>(?:api[_-]?key|access[_-]?token|auth[_-]?token|secret|password|token))\b
    (?P<closing_field_quote>(?:\\?["'])?)
    (?P<separator>\s*[=:]\s*)
    (?:
        (?P<escaped_double>\\"(?:\\.|[^"\\])*)
        |
        (?P<double>"(?:\\.|[^"\\])*)
        |
        (?P<single>'(?:\\.|[^'\\])*)
    )$
    """
)
_SENSITIVE_HEADER_VALUE = re.compile(
    r"""(?ixm)
    (?P<prefix>
        (?<![a-z0-9_-])
        (?P<field_quote>[\"']?)
        (?P<field>authorization|proxy-authorization|cookie|set-cookie)
        (?P=field_quote)
        [ \t]*:[ \t]*
    )
    (?:(?P<value_quote>[\"'])(?P<quoted_value>[^\"\r\n]*)(?P=value_quote)|(?P<unquoted_value>[^\r\n]*))
    """
)
_PRIVATE_KEY_BEGIN = re.compile(
    r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----"
)
_PRIVATE_KEY_END = re.compile(
    r"-----END (?:[A-Z0-9 ]+ )?PRIVATE KEY-----"
)
_PRIVATE_KEY_BLOCK_OR_TAIL = re.compile(
    r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----.*?"
    r"(?:-----END (?:[A-Z0-9 ]+ )?PRIVATE KEY-----|\Z)",
    re.DOTALL,
)
_PRIVATE_KEY_BEGIN_PREFIX = "-----BEGIN"
_PRIVATE_KEY_STREAM_TAIL = 256
_SECRET_PATTERNS = (
    _SECRET_VALUE_ASSIGNMENT,
    re.compile(r"\b(sk-(?:ant-|proj-)?[A-Za-z0-9_-]{12,})\b"),
    re.compile(r"\b(gsk_[A-Za-z0-9_-]{12,})\b"),
    re.compile(r"\b(xai-[A-Za-z0-9_-]{20,})\b"),
    re.compile(r"\b(csk[-_][A-Za-z0-9_-]{12,})\b"),
    re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{20,}\b"),
    re.compile(r"\bsk_live_[A-Za-z0-9]{16,}\b"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{12,}"),
)
_SECRET_CANDIDATE_PATTERNS = (
    (
        "private key",
        re.compile(r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----"),
    ),
    ("AWS access key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    (
        "GitHub token",
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})\b"),
    ),
    ("Slack token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{20,}\b")),
    ("Stripe live key", re.compile(r"\bsk_live_[A-Za-z0-9]{16,}\b")),
    (
        "provider API key",
        re.compile(
            r"\b(?:sk-(?:ant-|proj-)?[A-Za-z0-9_-]{12,}|"
            r"gsk_[A-Za-z0-9_-]{12,}|xai-[A-Za-z0-9_-]{20,}|"
            r"csk[-_][A-Za-z0-9_-]{12,})\b"
        ),
    ),
)
_SECRET_ASSIGNMENT = re.compile(
    r"""(?ix)
    (?<![a-z0-9])
    (api[_-]?key|access[_-]?token|auth[_-]?token|secret|password)\b
    \s*[=:]\s*
    (?:
        "([^"\r\n]{8,})"
        |
        '([^'\r\n]{8,})'
        |
        ([A-Za-z0-9_./+=-]{12,})
    )
    """
)
LONG_TOKEN_WITHHELD_MARKER = "[long unbroken output token withheld]"

_SENSITIVE_URL_FIELDS = frozenset(
    {
        "access_token",
        "apikey",
        "api_key",
        "auth",
        "authorization",
        "authorization_code",
        "client_secret",
        "code",
        "code_verifier",
        "credential",
        "credentials",
        "id_token",
        "jwt",
        "key",
        "oauth_code",
        "pass",
        "passwd",
        "password",
        "private_key",
        "privatekey",
        "refresh_token",
        "saml_response",
        "secret",
        "session",
        "session_id",
        "sig",
        "signature",
        "state",
        "ticket",
        "token",
    }
)
_URL_IN_TEXT = re.compile(
    r"(?i)(?:(?:https?|wss?)://|(?<!:)//)[^\s<>\"']+"
)
_JSON_ESCAPED_URL_IN_TEXT = re.compile(
    r"(?i)(?:https?|wss?):\\/\\/[^\s<>\"']+"
)
_MALFORMED_URL_FIELD_ASSIGNMENT = re.compile(
    r"(?P<prefix>[?&#;])(?P<name>[^?&#;=\s]+)=(?P<value>[^&#;\s]*)"
)
_MAX_URL_REDACTION_DEPTH = 3
_MAX_URL_DECODE_ROUNDS = 3

_PLACEHOLDER_TERMS = (
    "changeme",
    "dummy",
    "example",
    "placeholder",
    "redacted",
    "sample",
    "test",
    "your_",
    "your-",
)


@dataclass(frozen=True)
class SecretFinding:
    kind: str
    line_number: int


def _redact_text_patterns(value: str) -> str:
    """Apply non-URL secret patterns without recursively scanning URLs."""

    redacted = _PRIVATE_KEY_BLOCK_OR_TAIL.sub("[REDACTED]", value)
    redacted = _SENSITIVE_HEADER_VALUE.sub(_redact_sensitive_header, redacted)
    redacted = _UNTERMINATED_SECRET_VALUE_ASSIGNMENT.sub(
        lambda match: _redact_unterminated_if_incomplete(match, value),
        redacted,
    )
    redacted = _SECRET_PATTERNS[0].sub(
        _redact_secret_assignment,
        redacted,
    )
    for pattern in _SECRET_PATTERNS[1:]:
        redacted = pattern.sub("[REDACTED]", redacted)
    return redacted


def redact_text(value: str) -> str:
    """Apply Ash's complete human-text redaction policy."""

    return redact_urls_in_text(value)


def redact_known_secrets(value: str, *secrets: str) -> str:
    """Redact canonical patterns plus exact secret values known by the caller."""

    redacted = redact_text(value)
    for secret in sorted({secret for secret in secrets if secret}, key=len, reverse=True):
        redacted = redacted.replace(secret, "[REDACTED]")
    return redacted


def _normalize_url_field_name(name: str) -> str:
    normalized = re.sub(
        r"(?<=[a-z0-9])(?=[A-Z])",
        "_",
        unquote(name).replace("+", " "),
    ).casefold().replace("-", "_")
    normalized = "".join(
        character
        for character in normalized
        if not character.isspace()
        and unicodedata.category(character) not in {"Cc", "Cf"}
    )
    normalized = re.sub(r"\[(?:\d*)\]$", "", normalized)
    return re.sub(r"\.v\d+$", "", normalized)


def _is_sensitive_url_field(name: str) -> bool:
    normalized = _normalize_url_field_name(name)
    return (
        normalized in _SENSITIVE_URL_FIELDS
        or normalized.endswith("_token")
        or normalized.endswith("_secret")
        or normalized.endswith("_password")
        or normalized.endswith("_api_key")
        or normalized.endswith("_credential")
        or normalized.endswith("_signature")
    )


def _redact_malformed_url(value: str) -> str:
    redacted = _redact_text_patterns(value)
    scheme_separator = redacted.find("://")
    if scheme_separator >= 0:
        authority_start = scheme_separator + 3
        authority_end = len(redacted)
        for separator in "/?#":
            position = redacted.find(separator, authority_start)
            if position >= 0:
                authority_end = min(authority_end, position)
        userinfo_end = redacted.rfind("@", authority_start, authority_end)
        if userinfo_end >= 0:
            redacted = redacted[:authority_start] + redacted[userinfo_end + 1 :]

    def replace_assignment(match: re.Match[str]) -> str:
        name = match.group("name")
        field_value = match.group("value")
        replacement = (
            "[REDACTED]"
            if _is_sensitive_url_field(name) and field_value
            else _redact_text_patterns(field_value)
        )
        return f"{match.group('prefix')}{name}={replacement}"

    return _MALFORMED_URL_FIELD_ASSIGNMENT.sub(replace_assignment, redacted)


def redact_url(value: str, *, _depth: int = 0) -> str:
    """Redact credentials from one HTTP(S)/WebSocket URL without changing dispatch input."""

    try:
        parsed = urlparse(value)
    except ValueError:
        return _redact_malformed_url(value)
    scheme = parsed.scheme.casefold()
    protocol_relative = not scheme and bool(parsed.netloc) and value.startswith("//")
    if scheme not in {"http", "https", "ws", "wss"} and not protocol_relative:
        return _redact_text_patterns(value)

    def redact_component(component: str) -> str:
        if not component or "=" not in component:
            return _redact_text_patterns(component)
        pairs: list[tuple[str, str]] = []
        for segment in re.split(r"[&;]", component):
            pairs.extend(parse_qsl(segment, keep_blank_values=True))
        redacted_pairs: list[tuple[str, str]] = []
        for name, field_value in pairs:
            redacted_field_value = _redact_text_patterns(field_value)
            if not _is_sensitive_url_field(name):
                candidate = field_value
                for _ in range(_MAX_URL_DECODE_ROUNDS + 1):
                    if _URL_IN_TEXT.search(candidate) or _JSON_ESCAPED_URL_IN_TEXT.search(
                        candidate
                    ):
                        redacted_field_value = (
                            "[REDACTED]"
                            if _depth >= _MAX_URL_REDACTION_DEPTH
                            else redact_urls_in_text(candidate, _depth=_depth + 1)
                        )
                        break
                    decoded = unquote(candidate)
                    if decoded == candidate:
                        break
                    candidate = decoded
            redacted_pairs.append(
                (
                    name,
                    "[REDACTED]"
                    if _is_sensitive_url_field(name) and field_value
                    else redacted_field_value,
                )
            )
        return urlencode(redacted_pairs, safe="[]")

    netloc = parsed.netloc
    if parsed.username is not None or parsed.password is not None:
        host = parsed.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        netloc = host
        try:
            port = parsed.port
        except ValueError:
            port = None
        if port is not None:
            netloc = f"{netloc}:{port}"

    fragment = parsed.fragment
    if "?" in fragment:
        fragment_path, fragment_query = fragment.split("?", 1)
        fragment = (
            f"{_redact_text_patterns(fragment_path)}?"
            f"{redact_component(fragment_query)}"
        )
    else:
        decoded_fragment = fragment
        exhausted_decode_budget = False
        if "=" not in decoded_fragment:
            for _ in range(_MAX_URL_DECODE_ROUNDS):
                decoded = unquote(decoded_fragment)
                if decoded == decoded_fragment:
                    break
                decoded_fragment = decoded
                if "=" in decoded_fragment:
                    break
            else:
                exhausted_decode_budget = unquote(decoded_fragment) != decoded_fragment
        if exhausted_decode_budget:
            fragment = "[REDACTED]"
        elif "=" not in fragment and decoded_fragment != fragment and "=" in decoded_fragment:
            fragment = redact_component(decoded_fragment)
        else:
            fragment = redact_component(fragment)
    return urlunparse(
        parsed._replace(
            netloc=netloc,
            path=_redact_text_patterns(parsed.path),
            params=_redact_text_patterns(parsed.params),
            query=redact_component(parsed.query),
            fragment=fragment,
        )
    )


def redact_urls_in_text(value: str, *, _depth: int = 0) -> str:
    """Redact secret-bearing absolute or protocol-relative URLs inside text."""

    redacted = _redact_text_patterns(value)
    redacted = _URL_IN_TEXT.sub(
        lambda match: redact_url(match.group(0), _depth=_depth),
        redacted,
    )
    return _JSON_ESCAPED_URL_IN_TEXT.sub(
        lambda match: redact_url(
            match.group(0).replace("\\/", "/"),
            _depth=_depth,
        ).replace("/", "\\/"),
        redacted,
    )


def _redact_sensitive_header(match: re.Match[str]) -> str:
    field = match.group("field").casefold()
    raw_value = match.group("quoted_value")
    if raw_value is None:
        raw_value = match.group("unquoted_value") or ""

    if field in {"authorization", "proxy-authorization"}:
        scheme_match = re.match(r"(?is)(basic|bearer)(?:[ \t]+|$)", raw_value)
        replacement = (
            f"{scheme_match.group(1)} [REDACTED]"
            if scheme_match is not None
            else "[REDACTED]"
        )
    else:
        replacement = "[REDACTED]"

    quote = match.group("value_quote") or ""
    return f"{match.group('prefix')}{quote}{replacement}{quote}"


def _redact_unterminated_if_incomplete(
    match: re.Match[str],
    source: str,
) -> str:
    if _SECRET_VALUE_ASSIGNMENT.match(source, match.start()) is not None:
        return match.group(0)
    return _redact_unterminated_secret_assignment(match)


def _redact_secret_assignment(match: re.Match[str]) -> str:
    value = (
        match.group("escaped_double")
        or match.group("double")
        or match.group("single")
        or match.group("unquoted")
        or ""
    )
    field_quote = match.group("field_quote")
    closing_field_quote = match.group("closing_field_quote") or ""
    if field_quote.startswith("\\") or closing_field_quote.startswith("\\"):
        return (
            f"{field_quote}{match.group('field')}{closing_field_quote}"
            f"{match.group('separator')}"
            r'\"[REDACTED]\"'
        )
    if value.startswith('\\"') and value.endswith('\\"'):
        return (
            f"{match.group('field_quote')}{match.group('field')}"
            f"{closing_field_quote}{match.group('separator')}"
            r'\"[REDACTED]\"'
        )
    quote = value[0] if value[:1] in {'"', "'"} else ""
    closing_quote = quote if quote else ""
    return (
        f"{field_quote}{match.group('field')}"
        f"{closing_field_quote}{match.group('separator')}"
        f"{quote}[REDACTED]{closing_quote}"
    )


def _redact_unterminated_secret_assignment(match: re.Match[str]) -> str:
    value = (
        match.group("escaped_double")
        or match.group("double")
        or match.group("single")
        or ""
    )
    quote = value[:1]
    field_quote = match.group("field_quote")
    closing_field_quote = match.group("closing_field_quote") or ""
    if value.startswith("\\"):
        return (
            f"{field_quote}{match.group('field')}{closing_field_quote}"
            f"{match.group('separator')}"
            r'\"[REDACTED]'
        )
    return (
        f"{field_quote}{match.group('field')}"
        f"{closing_field_quote}{match.group('separator')}"
        f"{quote}[REDACTED]"
    )


def find_secret_candidates(value: str) -> tuple[SecretFinding, ...]:
    """Return high-confidence secret candidates without exposing their values."""

    findings: list[SecretFinding] = []
    seen: set[tuple[str, int]] = set()
    for line_number, line in enumerate(value.splitlines(), start=1):
        for kind, pattern in _SECRET_CANDIDATE_PATTERNS:
            if pattern.search(line):
                key = (kind, line_number)
                if key not in seen:
                    findings.append(SecretFinding(kind, line_number))
                    seen.add(key)
        for match in _SECRET_ASSIGNMENT.finditer(line):
            candidate = next(
                (group for group in match.groups()[1:] if group is not None),
                "",
            )
            if _looks_like_placeholder(candidate):
                continue
            key = ("secret assignment", line_number)
            if key not in seen:
                findings.append(SecretFinding(*key))
                seen.add(key)
    return tuple(findings)


class StreamingRedactor:
    """Redact complete tokens while retaining chunk-split secret candidates."""

    def __init__(self, *, max_token_characters: int = 8192) -> None:
        if max_token_characters < 256:
            raise ValueError("max_token_characters must be at least 256")
        self.max_token_characters = max_token_characters
        self._buffer = ""
        self._withholding_long_token = False
        self._withholding_private_key = False
        self._withheld_delimiter: str | None = None
        self._withheld_escaped_quote = False
        self._withheld_slashes = 0

    def _start_structured_withholding(self, before: int) -> str | None:
        """Discard an oversized incomplete value before a nested key marker."""
        last_line_break = max(self._buffer.rfind("\r"), self._buffer.rfind("\n"))
        header = _SENSITIVE_HEADER_PREFIX.search(self._buffer, last_line_break + 1)
        quote = next(
            (
                match
                for match in _SECRET_ASSIGNMENT_START.finditer(self._buffer)
                if _quoted_secret_end(self._buffer, match) is None
            ),
            None,
        )
        if header is not None and (quote is None or header.start() < quote.start()):
            start = header.start()
            delimiter = "\n"
        elif quote is not None:
            start = quote.start()
            delimiter = quote.group("value_quote")
        else:
            return None
        boundary = _last_whitespace_boundary(self._buffer)
        if start >= before or (
            boundary is not None and len(self._buffer) - start <= self.max_token_characters
        ):
            return None
        self._withheld_delimiter = delimiter
        if delimiter != "\n" and quote is not None:
            self._withheld_escaped_quote = bool(quote.group("value_escape"))
            trailing = len(self._buffer) - len(self._buffer.rstrip("\\"))
            self._withheld_slashes = (
                min(trailing, 2) if self._withheld_escaped_quote else trailing % 2
            )
        prefix = self._buffer[:start]
        if boundary is None:
            prefix = ""
        self._buffer = ""
        return redact_text(prefix)

    def _discard_withheld_value(self, value: str) -> str:
        """Retain no value bytes; resume only after the original terminator."""
        for index, character in enumerate(value):
            if self._withheld_delimiter == "\n":
                if character in "\r\n":
                    self._withheld_delimiter = None
                    return value[index:]
                continue
            if character == "\\":
                self._withheld_slashes = (
                    min(self._withheld_slashes + 1, 2)
                    if self._withheld_escaped_quote
                    else 1 - self._withheld_slashes
                )
                continue
            closing = (
                character == self._withheld_delimiter
                and self._withheld_slashes == (1 if self._withheld_escaped_quote else 0)
            )
            self._withheld_slashes = 0
            if closing:
                self._withheld_delimiter = None
                return value[index + 1 :]
        return ""

    def feed(self, value: str) -> str:
        if not value:
            return ""
        if self._withheld_delimiter is not None:
            value = self._discard_withheld_value(value)
            if not value:
                return ""
        self._buffer += value
        emitted = ""

        while True:
            if self._withholding_private_key:
                end = _PRIVATE_KEY_END.search(self._buffer)
                if end is None:
                    if len(self._buffer) > _PRIVATE_KEY_STREAM_TAIL:
                        self._buffer = self._buffer[-_PRIVATE_KEY_STREAM_TAIL:]
                    return emitted
                self._buffer = self._buffer[end.end() :]
                self._withholding_private_key = False
                continue

            begin = _PRIVATE_KEY_BEGIN.search(self._buffer)
            if (
                not self._withholding_long_token
                and len(self._buffer) > self.max_token_characters
                and any(character in self._buffer for character in "\"':")
            ):
                prefix = self._start_structured_withholding(
                    begin.start() if begin is not None else len(self._buffer)
                )
                if prefix is not None:
                    return emitted + prefix + LONG_TOKEN_WITHHELD_MARKER
            if begin is None:
                break
            emitted += redact_text(self._buffer[: begin.start()]) + "[REDACTED]"
            self._buffer = self._buffer[begin.end() :]
            self._withholding_private_key = True

        if self._withholding_long_token:
            boundary = _last_whitespace_boundary(self._buffer)
            if boundary is None:
                self._buffer = self._buffer[-1:]
                return emitted
            self._withholding_long_token = False
            self._buffer = self._buffer[boundary:]
            return emitted

        if (
            len(self._buffer) > self.max_token_characters
            and _last_whitespace_boundary(self._buffer) is None
        ):
            self._buffer = ""
            self._withholding_long_token = True
            return emitted + LONG_TOKEN_WITHHELD_MARKER

        incomplete_start = _incomplete_secret_assignment_start(self._buffer)
        header_start = _incomplete_sensitive_header_start(self._buffer)
        if header_start is not None:
            incomplete_start = (
                header_start
                if incomplete_start is None
                else min(incomplete_start, header_start)
            )
        private_key_start = _incomplete_private_key_begin_start(self._buffer)
        if private_key_start is not None:
            incomplete_start = (
                private_key_start
                if incomplete_start is None
                else min(incomplete_start, private_key_start)
            )
        if incomplete_start is not None:
            if incomplete_start:
                complete = self._buffer[:incomplete_start]
                self._buffer = self._buffer[incomplete_start:]
                return emitted + redact_text(complete)
            if len(self._buffer) > self.max_token_characters:
                self._buffer = ""
                self._withholding_long_token = True
                return emitted + LONG_TOKEN_WITHHELD_MARKER
            return emitted

        boundary = _last_whitespace_boundary(self._buffer)
        if boundary is not None:
            boundary = _boundary_before_quoted_secret(self._buffer, boundary)
        if boundary is not None:
            complete = self._buffer[:boundary]
            self._buffer = self._buffer[boundary:]
            return emitted + redact_text(complete)
        if len(self._buffer) > self.max_token_characters:
            self._buffer = ""
            self._withholding_long_token = True
            return emitted + LONG_TOKEN_WITHHELD_MARKER
        return emitted

    def finish(self) -> str:
        if self._withheld_delimiter is not None:
            self._withheld_delimiter = None
            self._withheld_escaped_quote = False
            self._withheld_slashes = 0
            self._buffer = ""
            return ""
        if self._withholding_private_key:
            self._buffer = ""
            self._withholding_private_key = False
            return ""
        if self._withholding_long_token:
            self._buffer = ""
            self._withholding_long_token = False
            return ""
        remaining = redact_text(self._buffer)
        self._buffer = ""
        return remaining


def _incomplete_private_key_begin_start(value: str) -> int | None:
    """Return a suffix start that might become a private-key BEGIN marker."""

    marker_start = value.rfind(_PRIVATE_KEY_BEGIN_PREFIX)
    if marker_start >= 0:
        tail = value[marker_start:]
        if "\n" not in tail and "\r" not in tail:
            return marker_start
    return None


def _last_whitespace_boundary(value: str) -> int | None:
    for index in range(len(value) - 1, -1, -1):
        if value[index].isspace():
            return index + 1
    return None


_SECRET_ASSIGNMENT_START = re.compile(
    r"""(?ix)
    (?P<field_quote>(?:\\?["'])?)
    (?:api[_-]?key|access[_-]?token|auth[_-]?token|secret|password|token)\b
    (?P<closing_field_quote>(?:\\?["'])?)
    \s*[=:]\s*
    (?P<value_escape>\\?)(?P<value_quote>["'])
    """
)
_SECRET_ASSIGNMENT_PREFIX = re.compile(
    r"""(?ix)
    (?P<field_quote>(?:\\?["'])?)
    (?:api[_-]?key|access[_-]?token|auth[_-]?token|secret|password|token)\b
    (?P<closing_field_quote>(?:\\?["'])?)
    [ \t]*(?:[=:][ \t]*\\?)?
    $
    """
)
_SECRET_FIELD_PREFIX = re.compile(
    r"""(?ix)
    (?P<field_quote>\\?["']?)
    (?P<field>[a-z0-9_-]+)
    $
    """
)
_SECRET_FIELD_COMPONENTS = (
    "apikey",
    "access",
    "authtoken",
    "secret",
    "password",
    "token",
)

_SENSITIVE_HEADER_PREFIX = re.compile(
    r"""(?ixm)
    (?<![a-z0-9_-])
    [\"']?(?:authorization|proxy-authorization|cookie|set-cookie)[\"']?
    [ \t]*:[ \t]*
    """
)


def _incomplete_secret_assignment_start(value: str) -> int | None:
    starts: list[int] = []
    for match in _SECRET_ASSIGNMENT_START.finditer(value):
        if _quoted_secret_end(value, match) is None:
            starts.append(match.start())
    for match in _SECRET_VALUE_ASSIGNMENT.finditer(value):
        if match.group("unquoted") is not None and match.end() == len(value):
            starts.append(match.start())
    prefix = _SECRET_ASSIGNMENT_PREFIX.search(value)
    if prefix is not None:
        starts.append(prefix.start())
    field_prefix = _SECRET_FIELD_PREFIX.search(value)
    if field_prefix is not None:
        field = field_prefix.group("field").replace("_", "").replace("-", "")
        if len(field) >= 3 and any(
            component.startswith(field) or field.endswith(component)
            for component in _SECRET_FIELD_COMPONENTS
        ):
            starts.append(field_prefix.start())
    return min(starts) if starts else None


def _incomplete_sensitive_header_start(value: str) -> int | None:
    """Withhold a sensitive header until its line is complete."""

    starts: list[int] = []
    for match in _SENSITIVE_HEADER_PREFIX.finditer(value):
        remainder = value[match.end() :]
        if "\n" not in remainder and "\r" not in remainder:
            starts.append(match.start())
    return min(starts) if starts else None


def _boundary_before_quoted_secret(value: str, boundary: int) -> int | None:
    for match in _SECRET_ASSIGNMENT_START.finditer(value):
        end = _quoted_secret_end(value, match)
        if end is not None and match.start() < boundary <= end:
            return _last_whitespace_boundary(value[: match.start()])
    return boundary


def _quoted_secret_end(value: str, match: re.Match[str]) -> int | None:
    quote = match.group("value_quote")
    if match.group("value_escape"):
        for offset in range(match.end(), len(value)):
            if value[offset] != quote:
                continue
            slash_count = 0
            preceding = offset - 1
            while preceding >= match.end() - 1 and value[preceding] == "\\":
                slash_count += 1
                preceding -= 1
            if slash_count == 1:
                return offset + 1
        return None
    escaped = False
    for offset, character in enumerate(value[match.end() :], start=match.end()):
        if escaped:
            escaped = False
        elif character == "\\":
            escaped = True
        elif character == quote:
            return offset
    return None


def _looks_like_placeholder(value: str) -> bool:
    normalized = value.strip().casefold()
    if not normalized:
        return True
    if any(term in normalized for term in _PLACEHOLDER_TERMS):
        return True
    if normalized.startswith(("${", "$env", "env.", "os.environ", "process.env")):
        return True
    return value.isidentifier() and value.upper() == value


def redact_value(value: Any) -> Any:
    if isinstance(value, str):
        return redact_urls_in_text(value)
    if isinstance(value, dict):
        return {
            key: "[REDACTED]"
            if _is_secret_field(key, item)
            else redact_value(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact_value(item) for item in value]
    return value


_NON_SECRET_USAGE_FIELDS = frozenset(
    {
        "prompt_tokens",
        "completion_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "estimated_prompt_tokens",
        "estimated_completion_tokens",
        "total_tokens",
        "total_prompt_tokens",
        "total_completion_tokens",
        "max_tokens",
        "max_context_tokens",
        "max_completion_tokens",
        "max_turn_total_tokens",
        "max_tool_result_tokens",
        "max_attachment_tokens",
        "agent_token_budget",
        # Exact numeric-only context accounting keys. Do not exempt string
        # values, which may still contain credentials or untrusted text.
        "system_tokens",
        "history_tokens",
        "repo_map_tokens",
        "memory_tokens",
    }
)
_NUMERIC_ONLY_CONTEXT_FIELDS = frozenset(
    {
        "combined_limit",
        "response_limit",
        "input_limit",
        "message_estimate_tokens",
        "serialized_message_tokens",
        "native_tool_schema_tokens",
        "deferred_catalog_omitted_count",
        "original_tool_schema_tokens",
        "assistant_text_chars",
        "assistant_tool_call_argument_chars",
        "serialized_tool_result_chars",
        "unattributed_tool_call_arguments",
        "non_string_tool_result_messages",
        "image_count",
        "image_estimate_tokens",
        "opaque_transport_estimate_tokens",
        "required_input_tokens",
        "required_total_input_tokens",
        "total_input_limit",
        "requested_completion_limit",
    }
)
_BOOLEAN_ONLY_CONTEXT_FIELDS = frozenset(
    {"opaque_transport_estimate_enabled", "cache_read_tokens_reported"}
)
_USAGE_TOKEN_FIELD = re.compile(
    r"^(?:(?:prompt|completion|input|output|total|estimated|cached|cache|"
    r"context|max|agent|reasoning|turn|attachment|tool|used|added|before|after|"
    r"current|remaining|reserved|original|minimum|candidate|uncached|graph|"
    r"record|marker|usage)(?:_[a-z0-9]+)*)_"
    r"(?:tokens?|token_count|token_budget|token_limit|token_total|token_used|"
    r"tokens_used)$|^token_count$"
)
_ADDITIONAL_SECRET_FIELD_COMPONENTS = frozenset(
    {
        "authorization",
        "cookie",
        "cookies",
    }
)


def _normalize_field_name(key: object) -> str:
    raw = str(key)
    raw = re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", "_", raw)
    raw = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", raw)
    return re.sub(r"[^a-z0-9]+", "_", raw.casefold()).strip("_")


def _is_secret_field(key: object, value: Any) -> bool:
    normalized = _normalize_field_name(key)
    if normalized in _NUMERIC_ONLY_CONTEXT_FIELDS:
        return value is not None and type(value) is not int
    if normalized in _BOOLEAN_ONLY_CONTEXT_FIELDS:
        return value is not None and type(value) is not bool
    is_numeric_usage = (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and (
            normalized in _NON_SECRET_USAGE_FIELDS
            or _USAGE_TOKEN_FIELD.fullmatch(normalized) is not None
        )
    )
    if is_numeric_usage:
        return False

    # Preserve the pre-existing fail-closed structured-field behavior for
    # key/token/secret/password names.  The usage exemption above is deliberately
    # narrow so machine accounting stays typed without opening credential fields.
    if any(
        term in str(key).casefold()
        for term in ("key", "token", "secret", "password")
    ):
        return True

    if _normalize_field_name(key) == "provider_state_credential_binding":
        return True

    components = normalized.split("_")
    if any(
        component in _ADDITIONAL_SECRET_FIELD_COMPONENTS
        for component in components
    ):
        return True
    return normalized in {"credential", "credentials"}
