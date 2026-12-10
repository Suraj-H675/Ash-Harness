"""Versioned, atomic, project-scoped permission rules."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import stat
import time
from collections.abc import Callable, Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from ash.json_utils import strict_json_loads
from ash.safety.anchored_fs import AnchoredDirectory, AnchoredFilesystemError
from ash.safety.guard import SafetyGuard, SafetyViolation
from ash.safety.trust import canonical_workspace
from ash.safe_io import (
    read_bounded_open_file,
    validate_unlinked_path,
)


CURRENT_PERMISSION_RULE_VERSION = 3
MAX_RULE_FILE_BYTES = 1_000_000
MAX_MANAGED_RULE_FILES = 16
MAX_EXACT_VALUE_BYTES = 8192
MAX_RULE_MATCHERS = 64
MAX_RULE_BYTES = 64 * 1024
_IDENTIFIER = re.compile(r"^[A-Za-z0-9_.:-]+$")
_ENV_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$", re.DOTALL)
_BULK_ARGUMENTS = frozenset(
    {
        "content",
        "edits",
        "patch",
        "replacement_content",
        "target_content",
    }
)


class PermissionGrantError(ValueError):
    """Raised when persisted permission policy cannot be trusted."""


def _permission_state_error(prefix: str, exc: BaseException) -> PermissionGrantError:
    detail = str(exc)
    lowered = detail.casefold()
    if "link" in lowered or "reparse" in lowered:
        detail = f"symlink or junction in permission rule state: {detail}"
    return PermissionGrantError(f"{prefix}: {detail}")


class RuleEffect(StrEnum):
    ALLOW = "allow"
    ASK = "ask"
    DENY = "deny"


class MatchOperator(StrEnum):
    EXACT = "exact"
    CONTAINS = "contains"
    MAX = "max"
    IN_SET = "in"
    PREFIX = "prefix"
    COMMAND_PREFIX = "command_prefix"
    PATH_PREFIX = "path_prefix"
    PATH_GLOB = "path_glob"
    OUTSIDE_FILES = "outside_files"
    SUFFIX = "suffix"
    DOMAIN = "domain"


_PATH_ARGUMENTS = frozenset({"file_path", "path", "cwd", "directory_path"})
_SUFFIX_ARGUMENTS = frozenset(
    {
        "file_path",
        "path",
        "directory_path",
        "target_path",
        "source_path",
        "destination_path",
    }
)
_DOMAIN_ARGUMENTS = frozenset({"url", "domain"})


def _validate_identifier(value: str, *, label: str) -> str:
    if not value or not _IDENTIFIER.fullmatch(value):
        raise PermissionGrantError(
            f"{label} must contain only letters, numbers, '.', '_', ':', or '-'"
        )
    return value


def _json_size(value: Any) -> int:
    try:
        serialized = json.dumps(
            value,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
            allow_nan=False,
        )
        return len(serialized.encode("utf-8"))
    except (TypeError, ValueError, UnicodeEncodeError) as exc:
        raise PermissionGrantError("exact matcher value must be valid JSON") from exc


def _safe_command_tokens(command_line: str) -> tuple[str, ...] | None:
    """Tokenize one simple command; ambiguous shell programs never match."""

    if not command_line.strip():
        return None
    # Command substitution and process substitution can hide unrelated commands.
    if (
        "$(" in command_line
        or "`" in command_line
        or "<(" in command_line
        or ">(" in command_line
    ):
        return None
    try:
        detector = shlex.shlex(
            command_line,
            posix=True,
            punctuation_chars=";&|<>\n",
        )
        detector.whitespace_split = True
        detector.commenters = ""
        detected = list(detector)
    except ValueError:
        return None
    shell_punctuation = frozenset(";&|<>\n")
    if any(token and set(token) <= shell_punctuation for token in detected):
        return None
    try:
        tokens = shlex.split(command_line, posix=os.name != "nt")
    except ValueError:
        return None
    normalized = [
        token[1:-1]
        if len(token) >= 2 and token[0] == token[-1] and token[0] in {"'", '"'}
        else token
        for token in tokens
    ]
    while normalized and _ENV_ASSIGNMENT.fullmatch(normalized[0]):
        normalized.pop(0)
    return tuple(normalized) if normalized else None


def _hostname_from_candidate(candidate: str) -> str | None:
    """Extract a lowercase hostname from a URL or bare hostname safely."""

    from urllib.parse import urlsplit

    value = candidate.strip()
    if not value:
        return None
    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname or ""
        if parsed.scheme and not hostname:
            return None
        if not parsed.scheme:
            candidate_host = value.split("/", 1)[0]
            if "@" in candidate_host or ":" in candidate_host or not candidate_host:
                return None
            hostname = candidate_host
        return hostname.casefold().rstrip(".")
    except ValueError:
        return None


def _normalize_lexical_workspace_path(candidate: str) -> str | None:
    """Normalize a workspace path lexically without following filesystem links."""

    normalized = candidate.replace("\\", "/").strip("/")
    if not normalized:
        return None
    parts: list[str] = []
    for part in normalized.split("/"):
        if part in {"", "."}:
            continue
        if part == "..":
            if not parts:
                return None
            parts.pop()
            continue
        parts.append(part)
    return "/".join(parts) or None


def _lexical_path_prefix_matches(candidate: str, expected_prefix: str) -> bool:
    """Match a workspace-relative path without following links or allowing traversal."""

    workspace_path = _normalize_lexical_workspace_path(candidate)
    return workspace_path is not None and f"{workspace_path}/".startswith(expected_prefix)


def _simple_path_glob_matches(candidate: str, pattern: str) -> bool:
    """Whole-value wildcard matching where '*' spans '/' and '?' matches one character."""

    value = _normalize_lexical_workspace_path(candidate)
    if value is None:
        return False
    if os.name == "nt":
        value = value.casefold()
        pattern = pattern.casefold()
    value_index = pattern_index = 0
    star_index = -1
    star_value_index = 0
    while value_index < len(value):
        if pattern_index < len(pattern) and (
            pattern[pattern_index] == "?" or pattern[pattern_index] == value[value_index]
        ):
            value_index += 1
            pattern_index += 1
            continue
        if pattern_index < len(pattern) and pattern[pattern_index] == "*":
            star_index = pattern_index
            pattern_index += 1
            star_value_index = value_index
            continue
        if star_index >= 0:
            star_value_index += 1
            value_index = star_value_index
            pattern_index = star_index + 1
            continue
        return False
    while pattern_index < len(pattern) and pattern[pattern_index] == "*":
        pattern_index += 1
    return pattern_index == len(pattern)


def _literal_workspace_file(value: object) -> bool:
    """Use exact portable spelling, never shell expansion, globs or path folding."""
    if not isinstance(value, str) or not 0 < len(value) <= 512 or value.startswith("~"):
        return False
    if any(ord(char) < 32 or char in '\\:*?"<>|' for char in value):
        return False
    return all(
        part and part not in {".", ".."} and not part.endswith((".", " "))
        for part in value.split("/")
    )


@dataclass(frozen=True)
class ArgumentMatcher:
    """One argument condition in a permission rule."""

    argument: str
    operator: MatchOperator
    value: Any

    def __post_init__(self) -> None:
        _validate_identifier(self.argument, label="argument name")
        if self.operator == MatchOperator.OUTSIDE_FILES:
            paths = self.value
            if (
                self.argument != "file_path"
                or not isinstance(paths, (list, tuple))
                or not 1 <= len(paths) <= 32
                or any(not _literal_workspace_file(path) for path in paths)
            ):
                raise PermissionGrantError(
                    "except-files requires 1 to 32 literal workspace-relative files"
                )
            object.__setattr__(self, "value", tuple(sorted(set(paths))))
            return
        if self.operator == MatchOperator.EXACT:
            if _json_size(self.value) > MAX_EXACT_VALUE_BYTES:
                raise PermissionGrantError("exact matcher value exceeds 8 KiB")
            return
        if self.operator == MatchOperator.CONTAINS:
            self._validated_text("contains")
            return
        if self.operator == MatchOperator.MAX:
            if (
                not isinstance(self.value, (int, float))
                or isinstance(self.value, bool)
                or not isinstance(self.value, int)
            ):
                raise PermissionGrantError("max requires an integer threshold")
            if self.value < 1:
                raise PermissionGrantError("max requires a positive integer")
            return
        if self.operator == MatchOperator.IN_SET:
            if (
                not isinstance(self.value, (list, tuple))
                or not 1 <= len(self.value) <= 32
                or any(
                    not isinstance(choice, str)
                    or not choice.strip()
                    or len(choice) > 512
                    for choice in self.value
                )
            ):
                raise PermissionGrantError(
                    "in requires 1 to 32 non-empty string choices"
                )
            object.__setattr__(
                self, "value", tuple(choice.strip() for choice in self.value)
            )
        if self.operator == MatchOperator.PREFIX:
            if (
                not isinstance(self.value, str)
                or not self.value
                or len(self.value) > 2048
            ):
                raise PermissionGrantError(
                    "prefix matcher value must be a non-empty string up to 2048 characters"
                )
            return
        if self.operator == MatchOperator.COMMAND_PREFIX:
            if self.argument != "command_line":
                raise PermissionGrantError(
                    "command_prefix can only match the command_line argument"
                )
            if (
                not isinstance(self.value, (list, tuple))
                or not 1 <= len(self.value) <= 16
                or any(
                    not isinstance(token, str) or not token or len(token) > 512
                    for token in self.value
                )
            ):
                raise PermissionGrantError(
                    "command_prefix requires 1 to 16 non-empty argv tokens"
                )
            object.__setattr__(self, "value", tuple(self.value))
        if self.operator == MatchOperator.PATH_PREFIX:
            if self.argument not in _PATH_ARGUMENTS:
                allowed = ", ".join(sorted(_PATH_ARGUMENTS))
                raise PermissionGrantError(
                    f"path_prefix can only match workspace path arguments: {allowed}"
                )
            value = self._validated_text("path_prefix")
            if "\\" in value or "\x00" in value:
                raise PermissionGrantError(
                    "path_prefix must use POSIX-style workspace paths"
                )
            normalized = value.strip("/")
            if not normalized or ".." in normalized.split("/"):
                raise PermissionGrantError(
                    "path_prefix must be a relative workspace path without traversal"
                )
            object.__setattr__(self, "value", normalized + "/")
        if self.operator == MatchOperator.PATH_GLOB:
            if self.argument not in (_PATH_ARGUMENTS | _SUFFIX_ARGUMENTS):
                allowed = ", ".join(sorted(_PATH_ARGUMENTS | _SUFFIX_ARGUMENTS))
                raise PermissionGrantError(
                    f"path_glob can only match workspace path arguments: {allowed}"
                )
            value = self._validated_text("path_glob")
            if "\\" in value or "\x00" in value or value.startswith("/"):
                raise PermissionGrantError(
                    "path_glob must use a relative POSIX-style workspace pattern"
                )
            parts = [part for part in value.split("/") if part not in {"", "."}]
            if not parts or ".." in parts:
                raise PermissionGrantError(
                    "path_glob must be a relative workspace pattern without traversal"
                )
            normalized = "/".join(parts)
            object.__setattr__(self, "value", normalized)
        if self.operator == MatchOperator.SUFFIX:
            if self.argument not in _SUFFIX_ARGUMENTS:
                raise PermissionGrantError(
                    "suffix can only match path-like string arguments"
                )
            suffix = self._validated_text("suffix")
            if (
                "\\" in suffix
                or "\x00" in suffix
                or "/" in suffix
                or not suffix.startswith(".")
                or "." in suffix[1:]
                or not suffix[1:]
            ):
                raise PermissionGrantError(
                    "suffix must be one POSIX filename extension, such as '.md'"
                )
            object.__setattr__(self, "value", suffix.casefold())
        if self.operator == MatchOperator.DOMAIN:
            if self.argument not in _DOMAIN_ARGUMENTS:
                allowed = ", ".join(sorted(_DOMAIN_ARGUMENTS))
                raise PermissionGrantError(
                    f"domain can only match URL or domain arguments: {allowed}"
                )
            domain = self._validated_text("domain").strip(".").casefold()
            if (
                "/" in domain
                or ":" in domain
                or "@" in domain
                or "*" in domain.replace("*.", "")
                or not domain
            ):
                raise PermissionGrantError(
                    "domain must be a hostname, optionally starting with '*.'"
                )
            labels = domain.split(".")
            if len(labels) < 2 or any(not label for label in labels):
                raise PermissionGrantError("domain must include at least two labels")
            object.__setattr__(self, "value", domain)

    def _validated_text(self, operator: str) -> str:
        if (
            not isinstance(self.value, str)
            or not self.value.strip()
            or len(self.value) > 2048
        ):
            raise PermissionGrantError(
                f"{operator} requires a non-empty string up to 2048 characters"
            )
        return self.value.strip()

    def matches(
        self, arguments: Mapping[str, Any], *, read_guard: SafetyGuard | None = None
    ) -> bool:
        if self.operator == MatchOperator.OUTSIDE_FILES:
            # This matcher is legal only as a standalone read_file denial.
            # No guard or no verified regular file means the denial matches.
            path = arguments.get("file_path")
            if not isinstance(path, str) or path not in self.value or read_guard is None:
                return True
            try:
                target = read_guard.validate_mutation_path(path)
                observed = target.lstat()
                return not stat.S_ISREG(observed.st_mode) or observed.st_nlink != 1
            except (SafetyViolation, OSError, RuntimeError, ValueError):
                return True
        if self.argument not in arguments:
            return False
        candidate = arguments[self.argument]
        if self.operator == MatchOperator.EXACT:
            return candidate == self.value
        if self.operator == MatchOperator.CONTAINS:
            return isinstance(candidate, str) and str(self.value) in candidate
        if self.operator == MatchOperator.MAX:
            return (
                isinstance(candidate, int)
                and not isinstance(candidate, bool)
                and candidate <= int(self.value)
            )
        if self.operator == MatchOperator.IN_SET:
            return candidate in self.value if isinstance(candidate, str) else False
        if self.operator == MatchOperator.PREFIX:
            return isinstance(candidate, str) and candidate.startswith(self.value)
        if not isinstance(candidate, str):
            return False
        if self.operator == MatchOperator.PATH_PREFIX:
            return _lexical_path_prefix_matches(candidate, str(self.value))
        if self.operator == MatchOperator.PATH_GLOB:
            return _simple_path_glob_matches(candidate, str(self.value))
        if self.operator == MatchOperator.SUFFIX:
            basename = candidate.replace("\\", "/").rstrip("/").split("/")[-1]
            return bool(basename) and basename.casefold().endswith(str(self.value))
        if self.operator == MatchOperator.DOMAIN:
            hostname = _hostname_from_candidate(candidate)
            expected_domain = str(self.value)
            if hostname is None:
                return False
            if expected_domain.startswith("*."):
                base_domain = expected_domain[2:]
                return hostname != base_domain and hostname.endswith(f".{base_domain}")
            return hostname == expected_domain
        if not isinstance(candidate, str):
            return False
        tokens = _safe_command_tokens(candidate)
        if tokens is None or len(tokens) < len(self.value):
            return False
        expected = tuple(self.value) if isinstance(self.value, (list, tuple)) else ()
        if not all(isinstance(token, str) for token in expected):
            return False
        if os.name == "nt":
            return tuple(
                token.casefold() for token in tokens[: len(expected)]
            ) == tuple(token.casefold() for token in expected)
        return tokens[: len(expected)] == expected

    def as_payload(self) -> dict[str, Any]:
        value = list(self.value) if isinstance(self.value, tuple) else self.value
        return {
            "argument": self.argument,
            "operator": self.operator.value,
            "value": value,
        }

    @classmethod
    def from_payload(cls, payload: Any) -> "ArgumentMatcher":
        if not isinstance(payload, dict):
            raise PermissionGrantError("permission matcher must be an object")
        try:
            argument = payload["argument"]
            operator = MatchOperator(payload["operator"])
            value = payload["value"]
        except (KeyError, ValueError) as exc:
            raise PermissionGrantError("permission matcher is invalid") from exc
        if not isinstance(argument, str):
            raise PermissionGrantError("permission matcher argument must be a string")
        return cls(argument, operator, value)


def _rule_identifier(
    effect: RuleEffect,
    tool_name: str,
    matchers: Iterable[ArgumentMatcher],
) -> str:
    content = {
        "effect": effect.value,
        "tool": tool_name,
        "matches": [matcher.as_payload() for matcher in matchers],
    }
    canonical = json.dumps(
        content,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class PermissionRule:
    """A durable allow, ask, or deny rule with AND-combined matchers."""

    rule_id: str
    effect: RuleEffect
    tool_name: str
    matchers: tuple[ArgumentMatcher, ...] = ()

    @classmethod
    def create(
        cls,
        effect: str | RuleEffect,
        tool_name: str,
        matchers: Iterable[ArgumentMatcher] = (),
    ) -> "PermissionRule":
        normalized_effect = RuleEffect(effect)
        normalized_tool = _validate_identifier(tool_name, label="tool name")
        normalized_matchers = tuple(matchers)
        if any(m.operator == MatchOperator.OUTSIDE_FILES for m in normalized_matchers):
            if (
                normalized_effect != RuleEffect.DENY
                or normalized_tool != "read_file"
                or len(normalized_matchers) != 1
            ):
                raise PermissionGrantError(
                    "except-files must be the sole matcher of a deny read_file rule"
                )
        if len(normalized_matchers) > MAX_RULE_MATCHERS:
            raise PermissionGrantError(
                f"permission rule exceeds {MAX_RULE_MATCHERS} matchers"
            )
        try:
            rule_id = _rule_identifier(
                normalized_effect,
                normalized_tool,
                normalized_matchers,
            )
        except (TypeError, ValueError, UnicodeEncodeError) as exc:
            raise PermissionGrantError("permission rule must be valid JSON") from exc
        rule = cls(
            rule_id,
            normalized_effect,
            normalized_tool,
            normalized_matchers,
        )
        try:
            encoded = json.dumps(
                rule.as_payload(),
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            ).encode("utf-8")
        except (TypeError, ValueError, UnicodeEncodeError) as exc:
            raise PermissionGrantError("permission rule must be valid JSON") from exc
        if len(encoded) > MAX_RULE_BYTES:
            raise PermissionGrantError(
                f"permission rule exceeds {MAX_RULE_BYTES} bytes"
            )
        return rule

    @property
    def scoped(self) -> bool:
        return bool(self.matchers)

    def matches(
        self,
        tool_name: str,
        arguments: Mapping[str, Any],
        *,
        read_guard: SafetyGuard | None = None,
    ) -> bool:
        return self.tool_name == tool_name and all(
            matcher.matches(arguments, read_guard=read_guard) for matcher in self.matchers
        )

    def as_payload(self) -> dict[str, Any]:
        return {
            "id": self.rule_id,
            "effect": self.effect.value,
            "tool": self.tool_name,
            "matches": [matcher.as_payload() for matcher in self.matchers],
        }

    @classmethod
    def from_payload(cls, payload: Any) -> "PermissionRule":
        if not isinstance(payload, dict):
            raise PermissionGrantError("permission rule must be an object")
        try:
            effect = payload["effect"]
            tool_name = payload["tool"]
            raw_matchers = payload.get("matches", [])
        except KeyError as exc:
            raise PermissionGrantError(
                "permission rule is missing required fields"
            ) from exc
        if not isinstance(effect, str) or not isinstance(tool_name, str):
            raise PermissionGrantError(
                "permission rule effect and tool must be strings"
            )
        if not isinstance(raw_matchers, list):
            raise PermissionGrantError("permission rule matches must be a list")
        try:
            rule = cls.create(
                effect,
                tool_name,
                (ArgumentMatcher.from_payload(item) for item in raw_matchers),
            )
        except ValueError as exc:
            raise PermissionGrantError("permission rule is invalid") from exc
        supplied_id = payload.get("id", rule.rule_id)
        if supplied_id != rule.rule_id:
            raise PermissionGrantError(
                f"permission rule id does not match its content: {supplied_id!r}"
            )
        return rule


def build_exact_scope_matchers(
    arguments: Mapping[str, Any],
) -> list[ArgumentMatcher]:
    """Build a durable exact scope while excluding bulk content payloads."""

    matchers: list[ArgumentMatcher] = []
    for argument, value in sorted(arguments.items()):
        if argument in _BULK_ARGUMENTS:
            continue
        matchers.append(ArgumentMatcher(argument, MatchOperator.EXACT, value))
    if not matchers:
        raise PermissionGrantError(
            "this call has no bounded non-content arguments to scope safely"
        )
    return matchers


def build_command_prefix_matcher(
    command_line: str,
    prefix_text: str,
) -> ArgumentMatcher:
    """Parse and verify a user-selected argv prefix for the current command."""

    try:
        prefix = shlex.split(prefix_text, posix=os.name != "nt")
    except ValueError as exc:
        raise PermissionGrantError(f"invalid command prefix: {exc}") from exc
    matcher = ArgumentMatcher(
        "command_line",
        MatchOperator.COMMAND_PREFIX,
        prefix,
    )
    if not matcher.matches({"command_line": command_line}):
        raise PermissionGrantError(
            "command prefix must match the current simple command; "
            "compound commands, redirection, and substitution require exact approval"
        )
    return matcher


def grants_path() -> Path:
    return Path.home() / ".ash" / "permission-grants.json"


def _read_payload(path: Path) -> dict[str, Any]:
    try:
        validate_unlinked_path(
            path,
            trusted_root=path.parent.parent,
            label="permission rule state",
        )
    except ValueError as exc:
        raise PermissionGrantError(str(exc)) from exc
    if not path.exists():
        return {"version": CURRENT_PERMISSION_RULE_VERSION, "workspaces": {}}
    try:
        raw = read_bounded_open_file(
            path,
            MAX_RULE_FILE_BYTES,
            label="permission rule file",
        )
    except (OSError, ValueError) as exc:
        if "exceeds" in str(exc):
            raise PermissionGrantError("permission rule file exceeds 1 MB") from exc
        raise PermissionGrantError(f"cannot read permission rule file: {exc}") from exc
    return _decode_payload(raw)


def _decode_payload(raw: bytes) -> dict[str, Any]:
    try:
        payload = strict_json_loads(raw)
    except (UnicodeError, ValueError, json.JSONDecodeError) as exc:
        raise PermissionGrantError(f"cannot read permission rule file: {exc}") from exc
    if not isinstance(payload, dict):
        raise PermissionGrantError("permission rule file root must be an object")
    version = payload.get("version", 1)
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise PermissionGrantError("permission rule file version is invalid")
    if version > CURRENT_PERMISSION_RULE_VERSION:
        raise PermissionGrantError(
            f"permission rule file version {version} is newer than supported "
            f"version {CURRENT_PERMISSION_RULE_VERSION}"
        )
    if not isinstance(payload.get("workspaces", {}), dict):
        raise PermissionGrantError("permission rule workspaces must be an object")
    return payload


def _read_user_payload(directory: AnchoredDirectory, name: str) -> dict[str, Any]:
    try:
        raw = directory.read_file(name, max_bytes=MAX_RULE_FILE_BYTES)
    except (AnchoredFilesystemError, OSError) as exc:
        if "exceeds" in str(exc):
            raise PermissionGrantError("permission rule file exceeds 1 MB") from exc
        raise PermissionGrantError(f"cannot read permission rule file: {exc}") from exc
    if raw is None:
        return {"version": CURRENT_PERMISSION_RULE_VERSION, "workspaces": {}}
    return _decode_payload(raw)


def _normalized_workspaces(
    payload: Mapping[str, Any],
) -> dict[str, list[PermissionRule]]:
    version = int(payload.get("version", 1))
    raw_workspaces = payload.get("workspaces", {})
    assert isinstance(raw_workspaces, dict)
    normalized: dict[str, list[PermissionRule]] = {}
    for workspace, values in raw_workspaces.items():
        if not isinstance(workspace, str) or not isinstance(values, list):
            raise PermissionGrantError("permission workspace entry is invalid")
        if version == 1:
            if any(not isinstance(value, str) for value in values):
                raise PermissionGrantError(
                    "legacy permission grants must be tool names"
                )
            rules = [PermissionRule.create(RuleEffect.ALLOW, value) for value in values]
        else:
            rules = [PermissionRule.from_payload(value) for value in values]
        if len({rule.rule_id for rule in rules}) != len(rules):
            raise PermissionGrantError("permission workspace contains duplicate rules")
        if rules:
            normalized[workspace] = rules
    return normalized


def load_permission_rules(workspace: Path) -> list[PermissionRule]:
    path = grants_path()
    try:
        with AnchoredDirectory.open(
            path.parent,
            create=False,
            private=False,
            pin_path=True,
        ) as directory:
            directory.validation_path()
            payload = _read_user_payload(directory, path.name)
            directory.validation_path()
    except FileNotFoundError:
        payload = {"version": CURRENT_PERMISSION_RULE_VERSION, "workspaces": {}}
    except AnchoredFilesystemError as exc:
        raise _permission_state_error("cannot read permission rule file", exc) from exc
    workspaces = _normalized_workspaces(payload)
    return list(workspaces.get(canonical_workspace(workspace), ()))


def managed_policy_paths() -> tuple[Path, ...]:
    """Return administrator-owned policy files in increasing authority order."""

    if os.name == "nt":
        program_data = os.environ.get("ProgramData")
        return (Path(program_data) / "Ash" / "policy",) if program_data else ()
    return (
        Path("/etc/ash/policy"),
        Path("/Library/Application Support/Ash/policy"),
    )


def load_managed_permission_rules(workspace: Path) -> list[PermissionRule]:
    """Load immutable admin policy for one workspace.

    A malformed or unreadable file fails closed. Files are read in sorted order,
    with later paths taking precedence when rule identifiers conflict.
    """

    key = canonical_workspace(workspace)
    by_id: dict[str, PermissionRule] = {}
    for directory in managed_policy_paths():
        if not directory.exists():
            continue
        try:
            files: list[Path] = []
            for path in directory.iterdir():
                if path.is_symlink():
                    raise PermissionGrantError(
                        f"managed policy contains symlink: {path}"
                    )
                if not path.is_file():
                    continue
                files.append(path)
                if len(files) > MAX_MANAGED_RULE_FILES:
                    raise PermissionGrantError(
                        "managed policy contains more than "
                        f"{MAX_MANAGED_RULE_FILES} files"
                    )
            files.sort()
        except OSError as exc:
            raise PermissionGrantError(f"cannot read managed policy: {exc}") from exc
        except PermissionGrantError:
            raise
        for path in files:
            try:
                payload = _read_payload(path)
                workspaces = _normalized_workspaces(payload)
                rules = workspaces.get(key, ())
            except PermissionGrantError as exc:
                raise PermissionGrantError(
                    f"invalid managed policy {path}: {exc}"
                ) from exc
            for rule in rules:
                by_id[rule.rule_id] = rule
    return list(by_id.values())


def load_tool_grants(workspace: Path) -> set[str]:
    """Return legacy unscoped allow grants for compatibility."""

    return {
        rule.tool_name
        for rule in load_permission_rules(workspace)
        if rule.effect == RuleEffect.ALLOW and not rule.scoped
    }


@contextmanager
def _locked_rule_entry(directory: AnchoredDirectory, name: str):
    lock_name = f"{name}.lock"
    deadline = time.monotonic() + 3.0
    while True:
        descriptor = -1
        try:
            descriptor = directory.create_file(lock_name, mode=0o600)
        except FileExistsError:
            existing_descriptor = -1
            try:
                existing = directory.stat(lock_name)
                if existing is None:
                    continue
                if stat.S_ISLNK(existing.st_mode) or not stat.S_ISREG(existing.st_mode):
                    raise PermissionGrantError("permission rule lock is not a regular file")
                existing_descriptor = directory.open_file(
                    lock_name,
                    os.O_RDONLY,
                    expected=existing,
                    expected_type=stat.S_IFREG,
                )
                stale = time.time() - os.fstat(existing_descriptor).st_mtime > 30
                if stale:
                    directory.unlink(
                        lock_name,
                        expected_descriptor=existing_descriptor,
                    )
            except FileNotFoundError:
                continue
            except (AnchoredFilesystemError, OSError, ValueError) as exc:
                raise PermissionGrantError(
                    f"cannot inspect permission rule lock: {exc}"
                ) from exc
            finally:
                if existing_descriptor >= 0:
                    os.close(existing_descriptor)
            if stale:
                continue
            if time.monotonic() >= deadline:
                raise PermissionGrantError("timed out waiting for permission rule lock")
            time.sleep(0.025)
        except (AnchoredFilesystemError, OSError, ValueError) as exc:
            raise PermissionGrantError(
                f"cannot create permission rule lock: {exc}"
            ) from exc
        else:
            try:
                yield
            finally:
                try:
                    directory.unlink(
                        lock_name,
                        missing_ok=True,
                        expected_descriptor=descriptor,
                    )
                except (AnchoredFilesystemError, FileNotFoundError, OSError, ValueError):
                    pass
                os.close(descriptor)
            return


def _write_workspaces(
    directory: AnchoredDirectory,
    name: str,
    workspaces: Mapping[str, list[PermissionRule]],
) -> None:
    payload = {
        "version": CURRENT_PERMISSION_RULE_VERSION,
        "workspaces": {
            workspace: [rule.as_payload() for rule in rules]
            for workspace, rules in sorted(workspaces.items())
            if rules
        },
    }
    try:
        serialized = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode(
            "utf-8"
        )
        existing = directory.stat(name)
        if existing is not None:
            if stat.S_ISLNK(existing.st_mode) or not stat.S_ISREG(existing.st_mode):
                raise PermissionGrantError("permission rule state is not a regular file")
        temporary_name = directory.unique_name(f".{name}.", ".tmp")
        descriptor = directory.create_file(temporary_name, mode=0o600)
        renamed = False
        completed = False
        try:
            view = memoryview(serialized)
            while view:
                written = os.write(descriptor, view)
                if written <= 0:
                    raise OSError("short write while writing permission rule state")
                view = view[written:]
            os.fsync(descriptor)
            directory.validation_path()
            directory.rename(
                temporary_name,
                name,
                expected_source_descriptor=descriptor,
            )
            renamed = True
            directory.validation_path()
            if os.name != "nt":
                directory.sync()
            completed = True
        finally:
            if not completed:
                cleanup_name = name if renamed else temporary_name
                try:
                    directory.unlink(
                        cleanup_name,
                        missing_ok=True,
                        expected_descriptor=descriptor,
                    )
                except BaseException:
                    pass
            os.close(descriptor)
    except PermissionGrantError:
        raise
    except (AnchoredFilesystemError, OSError, ValueError) as exc:
        raise PermissionGrantError(f"cannot write permission rule file: {exc}") from exc


def _update_rules(
    workspace: Path,
    update: Callable[[list[PermissionRule]], list[PermissionRule]],
) -> list[PermissionRule]:
    path = grants_path()
    try:
        with AnchoredDirectory.open(
            path.parent,
            create=True,
            private=False,
            pin_path=True,
        ) as directory:
            directory.validation_path()
            with _locked_rule_entry(directory, path.name):
                directory.validation_path()
                workspaces = _normalized_workspaces(
                    _read_user_payload(directory, path.name)
                )
                key = canonical_workspace(workspace)
                rules = update(list(workspaces.get(key, ())))
                if rules:
                    workspaces[key] = rules
                else:
                    workspaces.pop(key, None)
                directory.validation_path()
                _write_workspaces(directory, path.name, workspaces)
                directory.validation_path()
            directory.validation_path()
            return rules
    except PermissionGrantError:
        raise
    except (AnchoredFilesystemError, OSError, ValueError) as exc:
        raise _permission_state_error("cannot update permission rule state", exc) from exc


def add_permission_rule(workspace: Path, rule: PermissionRule) -> list[PermissionRule]:
    def add(rules: list[PermissionRule]) -> list[PermissionRule]:
        if all(existing.rule_id != rule.rule_id for existing in rules):
            rules.append(rule)
        return rules

    return _update_rules(workspace, add)


def remove_permission_rule(workspace: Path, rule_id: str) -> list[PermissionRule]:
    _validate_identifier(rule_id, label="rule id")

    def remove(rules: list[PermissionRule]) -> list[PermissionRule]:
        remaining = [rule for rule in rules if rule.rule_id != rule_id]
        if len(remaining) == len(rules):
            raise PermissionGrantError(f"permission rule not found: {rule_id}")
        return remaining

    return _update_rules(workspace, remove)


def remove_permission_rules_for_tool(
    workspace: Path,
    tool_name: str,
    *,
    effect: RuleEffect | None = None,
) -> list[PermissionRule]:
    _validate_identifier(tool_name, label="tool name")

    def remove(rules: list[PermissionRule]) -> list[PermissionRule]:
        return [
            rule
            for rule in rules
            if not (
                rule.tool_name == tool_name
                and (effect is None or rule.effect == effect)
            )
        ]

    return _update_rules(workspace, remove)


def set_tool_grant(workspace: Path, tool_name: str, allowed: bool) -> None:
    """Maintain the version-1 unscoped allow API while writing version 2."""

    rule = PermissionRule.create(RuleEffect.ALLOW, tool_name)
    if allowed:
        add_permission_rule(workspace, rule)
        return

    def remove(rules: list[PermissionRule]) -> list[PermissionRule]:
        return [existing for existing in rules if existing.rule_id != rule.rule_id]

    _update_rules(workspace, remove)


def clear_permission_rules(workspace: Path) -> None:
    _update_rules(workspace, lambda rules: [])


def clear_tool_grants(workspace: Path) -> None:
    """Compatibility alias that clears every rule for one workspace."""

    clear_permission_rules(workspace)
