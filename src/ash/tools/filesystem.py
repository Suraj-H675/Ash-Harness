"""Workspace filesystem tools."""

from __future__ import annotations

import codecs
import difflib
import hashlib
import re
import sys
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from ash.core.redaction import redact_text
from ash.safety.guard import SafetyGuard, SafetyViolation
from ash.safety.path_scope import lexical_target_path
from ash.safety.scoped_io import (
    ScopedEffectUncertain,
    ScopedFileChanged,
    ScopedIOError,
    atomic_write_scoped_bytes,
    read_scoped_bytes,
    snapshot_scoped_file,
)
from ash.tools.base import (
    BaseTool,
    ToolExecutionContract,
    ToolExecutionOutcome,
    ToolResult,
    count_output_tokens,
    scoped_path_refusal,
)


BINARY_DETECTION_BYTES = 8192
DEFAULT_MAX_READ_LINES = 800
# Opaque reasoning replay can make prior tool outputs non-compacted context.
# Keep ordinary source inspections bounded; models can explicitly opt into
# larger reads or page with the returned line/column and SHA-256 cursor.
DEFAULT_MAX_READ_CHARS = 4_096
HARD_MAX_READ_CHARS = 131_072
MAX_BATCH_READ_FILES = 4
MAX_BATCH_READ_SOURCE_CHARS = 16_384
MAX_BATCH_READ_ENTRY_CHARS = 8_192
MAX_BATCH_READ_RENDER_CHARS = 24_576
MAX_TEXT_FILE_BYTES = 8 * 1024 * 1024
MAX_TEXT_ARGUMENT_CHARS = 8 * 1024 * 1024
# Compiling the changed source without execution is useful for Python modules,
# but should never add unbounded CPU/memory work to an approved file write.
MAX_PYTHON_SYNTAX_CHECK_BYTES = 128 * 1024
BINARY_FILE_ERROR = (
    "Error: Binary file detected. Use specialized image/binary viewer tools instead."
)
EXISTS_ERROR = (
    "Error: Target file already exists. Set overwrite to true to replace it, "
    "or use replace_file_content to patch specific regions."
)


NO_OP_EDIT_ERROR = (
    "Error: replacement would not change the file; no edit was made. "
    "Supply a replacement with different content."
)
IDENTICAL_EDIT_ERROR = (
    "Error: target_content and replacement_content are identical; "
    "no edit was made. Use the actual old file lines as target_content "
    "and the desired new lines as replacement_content."
)


def _uncertain_write_result(exc: ScopedEffectUncertain) -> ToolResult:
    """Preserve published-write uncertainty instead of claiming a known failure."""
    return ToolResult(
        success=False,
        output="",
        error=f"Error: {exc}",
        outcome=ToolExecutionOutcome.UNKNOWN,
    )


@dataclass(frozen=True)
class TextEncoding:
    label: str
    codec: str
    bom: bytes = b""


UTF8_ENCODING = TextEncoding("utf-8", "utf-8")
BOM_ENCODINGS = (
    TextEncoding("utf-32-le", "utf-32-le", codecs.BOM_UTF32_LE),
    TextEncoding("utf-32-be", "utf-32-be", codecs.BOM_UTF32_BE),
    TextEncoding("utf-8-sig", "utf-8", codecs.BOM_UTF8),
    TextEncoding("utf-16-le", "utf-16-le", codecs.BOM_UTF16_LE),
    TextEncoding("utf-16-be", "utf-16-be", codecs.BOM_UTF16_BE),
)

# Python's str.splitlines() treats NEL, Unicode line/paragraph separators,
# vertical tabs, form feeds and ASCII record separators as line breaks. They
# can occur *inside* valid source strings but do not advance compiler or
# search_text line numbers. Keep the fast C split on ordinary source, and use
# only physical CRLF, CR and LF when any such character is present.
_NON_PHYSICAL_LINE_BREAKS = "\v\f\x1c\x1d\x1e\x85\u2028\u2029"
_SOURCE_LINE_ENDINGS = re.compile(r"\r\n|\r|\n")


def _source_lines(text: str, *, keepends: bool = False) -> list[str]:
    if not any(marker in text for marker in _NON_PHYSICAL_LINE_BREAKS):
        return text.splitlines(keepends=keepends)
    lines: list[str] = []
    start = 0
    for ending in _SOURCE_LINE_ENDINGS.finditer(text):
        lines.append(text[start : ending.end() if keepends else ending.start()])
        start = ending.end()
    if start < len(text):
        lines.append(text[start:])
    return lines


class BinaryContentError(ValueError):
    pass


class TextEncodingError(ValueError):
    pass


def _python_syntax_advisory(
    result: ToolResult,
    *,
    resolved_path: Path,
    root: Path,
    new_text: str,
) -> ToolResult:
    """Give immediate, non-executing parser feedback after a successful edit.

    The edit has already happened and remains successful; syntax checking never
    authorizes commands, blocks intentional intermediate states, or asserts that
    a module works at runtime. Skip large files rather than stalling the loop.
    """

    if resolved_path.suffix.casefold() not in {".py", ".pyi"}:
        return result
    try:
        if len(new_text.encode("utf-8")) > MAX_PYTHON_SYNTAX_CHECK_BYTES:
            return result
        relative_path = resolved_path.relative_to(root).as_posix()
    except (UnicodeEncodeError, ValueError):
        return result
    try:
        # Compiling does not execute module code or write bytecode. Unlike
        # ast.parse(), it also catches invalid scope-level statements such as
        # a top-level return/break before the model attempts a test run.
        compile(new_text, "<edited Python source>", "exec", dont_inherit=True)
        return result
    except SyntaxError as exc:
        line = max(1, exc.lineno or 1)
        column = max(1, exc.offset or 1)
        message = " ".join(redact_text(exc.msg).split())[:160]
        code = "SyntaxError"
    except (RecursionError, ValueError):
        line = 1
        column = 1
        message = "Python parser could not validate the edited source"
        code = "SyntaxError"

    result.output += (
        "\n[File saved, but local Python "
        f"{sys.version_info.major}.{sys.version_info.minor} syntax check found "
        f"an error at line {line}, column {column}: {message}. "
        "This is an advisory, not a test result; fix or verify with the "
        "target Python version.]"
    )
    result.diagnostics = [{
        "path": relative_path,
        "line": line,
        "column": column,
        "code": code,
        "message": message,
        "severity": "error",
    }]
    result.diagnostic_summary = {"python_syntax_errors": 1}
    result.token_count = count_output_tokens(result.output)
    return result


class ReadFileArgs(BaseModel):
    file_path: str = Field(
        ...,
        description="Prefer a project-relative path, e.g. 'pkg/app.py' from list_dir.",
    )
    start_line: int = Field(1, ge=1, description="First line (1-based).")
    end_line: int | None = Field(None, ge=1, description="Last line.")
    start_column: int = Field(
        1,
        ge=1,
        description="First-line column (1-based).",
    )
    max_chars: int = Field(
        DEFAULT_MAX_READ_CHARS,
        ge=1,
        le=HARD_MAX_READ_CHARS,
        description="Source limit (default 4096).",
    )
    expected_sha256: str | None = Field(
        None,
        pattern=r"^[a-fA-F0-9]{64}$",
        description="Reject changed SHA-256.",
    )


class ReadFilesEntry(BaseModel):
    file_path: str = Field(..., description="Workspace-relative source path.")
    start_line: int = Field(1, ge=1, description="First line, 1-based.")
    end_line: int | None = Field(None, ge=1, description="Last line, inclusive.")
    start_column: int = Field(1, ge=1, description="First-line column, 1-based.")
    max_chars: int = Field(
        4_096,
        ge=1,
        le=MAX_BATCH_READ_ENTRY_CHARS,
        description="Maximum source characters for this range.",
    )
    expected_sha256: str | None = Field(
        None,
        pattern=r"^[a-fA-F0-9]{64}$",
        description="Optional source SHA-256; reject a stale read.",
    )


class ReadFilesArgs(BaseModel):
    files: list[ReadFilesEntry] = Field(
        ...,
        min_length=1,
        max_length=MAX_BATCH_READ_FILES,
        description="Up to four exact file ranges; total max_chars at most 16384.",
    )


@dataclass(frozen=True)
class _ReadFileSnapshot:
    args: ReadFileArgs
    metadata: str
    line_prefixes: tuple[str, ...]
    line_lengths: tuple[int, ...]
    visible_line_count: int
    selected_count: int
    total_lines: int
    end_index: int


class WriteFileArgs(BaseModel):
    file_path: str = Field(..., description="Target path for writing content.")
    content: str = Field(
        ...,
        max_length=MAX_TEXT_ARGUMENT_CHARS,
        description="Complete textual content to write.",
    )
    overwrite: bool = Field(
        False,
        description=(
            "Existing files are refused by default. Set true for an intentional "
            "full-file rewrite; prefer replace_file_content for small edits."
        ),
    )


class ReplaceFileContentArgs(BaseModel):
    file_path: str = Field(..., description="Path of target file to edit.")
    start_line: int | None = Field(
        None,
        ge=1,
        description=(
            "Optional 1-indexed inclusive start line. Prefer omitting both bounds "
            "when OLD complete lines identify exactly one block (especially after "
            "previous edits shift line numbers). Supply both bounds only when "
            "the exact current range is known; bounded edits never relocate."
        ),
    )
    end_line: int | None = Field(
        None,
        ge=1,
        description=(
            "Optional 1-indexed inclusive end line. Must be supplied with start_line."
        ),
    )
    target_content: str = Field(
        ...,
        max_length=MAX_TEXT_ARGUMENT_CHARS,
        description=(
            "OLD existing text to match, not the proposed fix: copy the exact "
            "complete lines without read_file's line numbers, including indentation. "
            "With line bounds, it must equal the entire selected range; without "
            "bounds, it must match exactly one full-line block in the file."
        ),
    )
    replacement_content: str = Field(
        ...,
        max_length=MAX_TEXT_ARGUMENT_CHARS,
        description=(
            "NEW desired text to write. Normally differs from target_content; "
            "identical no-op edits are refused. For line endings, LF-only "
            "separators follow the replaced range's local style; replacements "
            "containing CR keep their supplied separators."
        ),
    )
    expected_sha256: str | None = Field(
        None,
        description=(
            "Optional lowercase SHA-256 digest from read_file or a successful "
            "write/edit receipt. If supplied, refuse when current bytes differ."
        ),
    )


class ReplacementEdit(BaseModel):
    start_line: int = Field(
        ...,
        ge=1,
        description="Start of block range containing target content (1-indexed, inclusive).",
    )
    end_line: int = Field(
        ...,
        ge=1,
        description="End of block range containing target content (1-indexed, inclusive).",
    )
    target_content: str = Field(
        ...,
        max_length=MAX_TEXT_ARGUMENT_CHARS,
        description="Exact string to replace within this line range.",
    )
    replacement_content: str = Field(
        ...,
        max_length=MAX_TEXT_ARGUMENT_CHARS,
        description=(
            "Replacement content. LF-only separators follow the replaced range's "
            "local style; replacements containing CR keep their supplied separators."
        ),
    )


class ReplaceFileEditsArgs(BaseModel):
    file_path: str = Field(..., description="Path of target file to edit.")
    edits: list[ReplacementEdit] = Field(
        ...,
        min_length=1,
        max_length=50,
        description=(
            "Ordered exact replacements. Ranges must be non-overlapping and are "
            "all validated before any write occurs."
        ),
    )
    expected_sha256: str | None = Field(
        None,
        description=(
            "Optional lowercase SHA-256 digest from read_file or a successful "
            "write/edit receipt. If supplied, refuse when current bytes differ."
        ),
    )


class WholeEditArgs(BaseModel):
    file_path: str = Field(..., description="Absolute or relative path to the file.")
    content: str = Field(
        ...,
        max_length=MAX_TEXT_ARGUMENT_CHARS,
        description="Complete new file content.",
    )
    reason: str = Field("", description="Why the entire file is being replaced.")
    expected_sha256: str | None = Field(
        None,
        description=(
            "Optional lowercase SHA-256 digest from read_file or a successful "
            "write/edit receipt. Refuse if the existing file is missing or its "
            "current bytes differ."
        ),
    )


class ReadFileTool(BaseTool):
    name = "read_file"
    execution_contract = ToolExecutionContract(parallel_safe=True)
    description = (
        "Read numbered file lines (default 4096 source chars). For large files, "
        "search_text then read focused start_line/end_line ranges; specify "
        "max_chars for larger reads. Truncation includes next line/column and SHA-256."
    )
    args_schema = ReadFileArgs

    def __init__(self, safety_guard: SafetyGuard) -> None:
        super().__init__(safety_guard)
        self._reference_admission_context: ContextVar[
            Callable[[ToolResult], str | None] | None
        ] = ContextVar(f"read_reference_admission_{id(self)}", default=None)
        self._single_link_read: ContextVar[bool] = ContextVar(
            f"single_link_read_{id(self)}", default=False
        )

    @contextmanager
    def require_single_link(self) -> Iterator[None]:
        """Narrow this invocation at the opened descriptor, never at model request."""
        token = self._single_link_read.set(True)
        try:
            yield
        finally:
            self._single_link_read.reset(token)

    @contextmanager
    def reference_admission_context(
        self,
        callback: Callable[[ToolResult], str | None],
    ) -> Iterator[None]:
        """Offer a verified, cheaper evidence reference before result fitting."""

        token = self._reference_admission_context.set(callback)
        try:
            yield
        finally:
            self._reference_admission_context.reset(token)

    def json_schema(self) -> dict[str, Any]:
        # Optional defaults are enforced by ReadFileArgs; omitting their schema
        # annotations keeps this always-visible tool compact on small models.
        schema = super().json_schema()
        for prop in schema.get("properties", {}).values():
            if isinstance(prop, dict):
                prop.pop("default", None)
        return schema

    def budget_probe(self, **kwargs: Any) -> ToolResult:
        """Estimate a minimal cursor-bearing response without inspecting source.

        This is an admission heuristic, not evidence of a read or permission
        to perform one. Actual result fitting and scoped I/O remain authoritative.
        """
        args = ReadFileArgs(**kwargs)
        path = lexical_target_path(args.file_path, self.safety_guard.project_root)
        snapshot = _ReadFileSnapshot(
            args=args,
            metadata=_format_read_metadata(
                path,
                MAX_TEXT_FILE_BYTES,
                args.expected_sha256 or _sha256_bytes(b"read budget probe"),
                BOM_ENCODINGS[0],
            ),
            line_prefixes=("x",),
            line_lengths=(args.start_column + 1,),
            visible_line_count=1,
            selected_count=1,
            total_lines=MAX_TEXT_FILE_BYTES,
            end_index=args.start_line,
        )
        return self._render_snapshot(snapshot, 1)

    async def _read_snapshot(
        self, args: ReadFileArgs
    ) -> _ReadFileSnapshot | ToolResult:
        try:
            resolved_path = self.safety_guard.validate_mutation_path(args.file_path)
        except SafetyViolation as exc:
            return scoped_path_refusal(exc)

        if not resolved_path.exists():
            return ToolResult(
                success=False,
                output="",
                error=f"Error: File not found: {args.file_path}",
            )
        if not resolved_path.is_file():
            return ToolResult(
                success=False, output="", error=f"Error: Not a file: {args.file_path}"
            )
        try:
            if self._single_link_read.get():
                _, snapshot = snapshot_scoped_file(
                    resolved_path, self.safety_guard,
                    max_bytes=MAX_TEXT_FILE_BYTES, require_single_link=True,
                )
                if not snapshot.exists:
                    return ToolResult(
                        success=False, output="", error=f"Error: File not found: {args.file_path}"
                    )
                raw_content = snapshot.content
            else:
                _, raw_content = read_scoped_bytes(
                    resolved_path, self.safety_guard, max_bytes=MAX_TEXT_FILE_BYTES
                )
        except (OSError, ScopedIOError) as exc:
            return ToolResult(success=False, output="", error=f"Error: {exc}")
        digest = _sha256_bytes(raw_content)
        stale_error = _validate_expected_sha256(args.expected_sha256, digest)
        if stale_error is not None:
            return ToolResult(success=False, output="", error=stale_error)
        try:
            original_text, encoding = _decode_text_bytes(raw_content)
        except BinaryContentError:
            return ToolResult(success=False, output="", error=BINARY_FILE_ERROR)
        except TextEncodingError as exc:
            return ToolResult(
                success=False,
                output="",
                error=str(exc),
            )
        lines = _source_lines(original_text)
        if args.end_line is not None and args.end_line < args.start_line:
            return ToolResult(
                success=False, output="", error="Error: end_line must be >= start_line."
            )
        if args.start_line > max(1, len(lines)):
            return ToolResult(
                success=False,
                output="",
                error=(
                    f"Error: start_line {args.start_line} is beyond the file's "
                    f"{len(lines)} lines. Search for the current location or "
                    "read from the beginning; no source lines were returned."
                ),
            )
        if not lines and args.start_column != 1:
            return ToolResult(
                success=False,
                output="",
                error="Error: start_column must be 1 for an empty file.",
            )

        start_index = args.start_line - 1
        end_index = args.end_line if args.end_line is not None else len(lines)
        selected = lines[start_index:end_index]
        selected_count = len(selected)
        visible = selected[:DEFAULT_MAX_READ_LINES]
        metadata = _format_read_metadata(
            resolved_path,
            len(lines),
            digest,
            encoding,
        )

        remaining = args.max_chars
        line_prefixes: list[str] = []
        line_lengths: list[int] = []
        for index, line in enumerate(visible):
            line_number = args.start_line + index
            column = args.start_column if index == 0 else 1
            if column > len(line) + 1:
                return ToolResult(
                    success=False,
                    output="",
                    error=(
                        f"Error: start_column {column} exceeds line {line_number} "
                        f"length ({len(line)} characters)."
                    ),
                )
            offset = column - 1
            preview = line[offset : offset + remaining]
            line_prefixes.append(preview)
            line_lengths.append(len(line))
            remaining -= len(preview)
            if remaining == 0:
                break

        return _ReadFileSnapshot(
            args=args,
            metadata=metadata,
            line_prefixes=tuple(line_prefixes),
            line_lengths=tuple(line_lengths),
            visible_line_count=len(visible),
            selected_count=selected_count,
            total_lines=len(lines),
            end_index=end_index,
        )

    @staticmethod
    def _render_snapshot(
        snapshot: _ReadFileSnapshot,
        source_char_limit: int,
    ) -> ToolResult:
        args = snapshot.args
        remaining = source_char_limit
        numbered_lines: list[str] = []
        continuation: tuple[int, int] | None = None
        for index, (line_prefix, line_length) in enumerate(
            zip(snapshot.line_prefixes, snapshot.line_lengths, strict=True)
        ):
            line_number = args.start_line + index
            column = args.start_column if index == 0 else 1
            offset = column - 1
            shown = line_prefix[:remaining]
            prefix = (
                f"{line_number}: "
                if column == 1
                else f"{line_number} [column {column}]: "
            )
            numbered_lines.append(prefix + shown)
            remaining -= len(shown)
            if offset + len(shown) < line_length:
                continuation = (line_number, column + len(shown))
                break
            if remaining == 0 and index + 1 < snapshot.visible_line_count:
                continuation = (line_number + 1, 1)
                break

        if (
            continuation is None
            and remaining == 0
            and snapshot.visible_line_count < snapshot.selected_count
        ):
            continuation = (
                args.start_line + snapshot.visible_line_count,
                1,
            )
        context_limited = (
            source_char_limit < args.max_chars and continuation is not None
        )
        truncated = (
            continuation is not None
            or snapshot.selected_count > DEFAULT_MAX_READ_LINES
            or context_limited
        )

        rendered_lines = "\n".join(numbered_lines)
        output = (
            snapshot.metadata
            if not rendered_lines
            else f"{snapshot.metadata}\n{rendered_lines}"
        )
        if continuation is not None:
            next_line, next_column = continuation
            context_note = "context budget; " if context_limited else ""
            output += (
                "\n[read_file truncated: "
                f"{context_note}source_chars_limit={source_char_limit}; "
                f"next_start_line={next_line}; next_start_column={next_column}]"
            )
        elif truncated:
            output = (
                f"{output}\n"
                f"{_format_read_truncation_metadata(args.start_line, snapshot.end_index, snapshot.total_lines, snapshot.selected_count)}"
            )
            if context_limited:
                output += (
                    "\n[context budget truncated this read; "
                    "continue from the reported line.]"
                )

        return ToolResult(
            success=True,
            output=output,
            token_count=count_output_tokens(output),
            truncated=truncated,
        )

    async def run(self, **kwargs: Any) -> ToolResult:
        args = ReadFileArgs(**kwargs)
        snapshot = await self._read_snapshot(args)
        if isinstance(snapshot, ToolResult):
            return snapshot

        def build_result(source_char_limit: int) -> ToolResult:
            return self._render_snapshot(snapshot, source_char_limit)

        result = build_result(args.max_chars)
        budget = self.output_budget
        if budget is None:
            return result

        if budget.accepts(result):
            return result

        reference_admission = self._reference_admission_context.get()
        if reference_admission is not None and result.success and not result.truncated:
            reference = reference_admission(result)
            if isinstance(reference, str) and reference:
                candidate = result.model_copy(
                    update={
                        "output": reference,
                        "token_count": count_output_tokens(reference),
                    }
                )
                if budget.accepts(candidate):
                    return candidate

        nearest_rejected_limit = args.max_chars
        accepted_source_char_limit: int | None = None
        accepted_result: ToolResult | None = None
        source_char_limit = args.max_chars
        while source_char_limit > 1:
            source_char_limit = max(1, source_char_limit // 2)
            result = build_result(source_char_limit)
            if budget.accepts(result):
                accepted_source_char_limit = source_char_limit
                accepted_result = result
                break
            nearest_rejected_limit = source_char_limit

        if accepted_result is not None and accepted_source_char_limit is not None:
            gap = nearest_rejected_limit - accepted_source_char_limit
            for divisor in (2, 4, 8):
                candidate_limit = accepted_source_char_limit + gap // divisor
                if (
                    candidate_limit <= accepted_source_char_limit
                    or candidate_limit >= nearest_rejected_limit
                ):
                    continue
                candidate_result = build_result(candidate_limit)
                if budget.accepts(candidate_result):
                    accepted_result = candidate_result
                    break
            return accepted_result
        return ToolResult(
            success=False,
            output="",
            error=(
                "Context budget leaves no room for this source range. Continue from "
                "already returned evidence, request a smaller focused range, or use "
                "an explicitly enabled safe context continuation."
            ),
        )


class ReadFilesTool(BaseTool):
    """Read a handful of independent source ranges in one model round trip.

    All access is delegated to ReadFileTool so the normal anchored-file,
    stale-hash, encoding, binary and truncation protections remain authoritative.
    """

    name = "read_files"
    execution_contract = ToolExecutionContract(parallel_safe=True)
    description = (
        "Read or inspect implementations and definitions across several files "
        "or two modules. Up to 4 focused source ranges together, with numbered "
        "lines, SHA-256 and truncation markers per file. Search for symbols first; "
        "keep the combined source budget at or below 16384 characters. "
        "Each read retains normal workspace and stale-file checks."
    )
    args_schema = ReadFilesArgs

    def __init__(self, safety_guard: SafetyGuard) -> None:
        super().__init__(safety_guard)
        self._reader = ReadFileTool(safety_guard)
        self._reference_admission_context: ContextVar[
            Callable[[ReadFileTool, dict[str, Any], ToolResult], str | None] | None
        ] = ContextVar(f"batch_read_reference_admission_{id(self)}", default=None)

    @contextmanager
    def reference_admission_context(
        self, callback: Callable[[ReadFileTool, dict[str, Any], ToolResult], str | None],
    ) -> Iterator[None]:
        """Offer exact current-turn references for complete, freshly scoped reads."""
        token = self._reference_admission_context.set(callback)
        try:
            yield
        finally:
            self._reference_admission_context.reset(token)

    async def run(self, **kwargs: Any) -> ToolResult:
        args = ReadFilesArgs(**kwargs)
        if sum(item.max_chars for item in args.files) > MAX_BATCH_READ_SOURCE_CHARS:
            return ToolResult(
                success=False,
                output="",
                error=(
                    "Combined source-character limits exceed 16384; "
                    "request shorter ranges or split the batch."
                ),
            )

        snapshots: list[_ReadFileSnapshot | ToolResult] = []
        for item in args.files:
            snapshots.append(
                await self._reader._read_snapshot(ReadFileArgs(**item.model_dump()))
            )

        def rendered_results(source_char_limit: int) -> list[ToolResult]:
            return [
                snapshot
                if isinstance(snapshot, ToolResult)
                else self._reader._render_snapshot(
                    snapshot,
                    min(snapshot.args.max_chars, source_char_limit),
                )
                for snapshot in snapshots
            ]

        def build_candidate(
            results: list[ToolResult],
            *,
            prefix_count: int | None = None,
        ) -> tuple[int, ToolResult]:
            outputs: list[str] = []
            failures = 0
            truncated = False
            omitted = False
            output_chars = 0
            for index, (item, result) in enumerate(
                zip(args.files, results, strict=True), 1
            ):
                if prefix_count is not None and index > prefix_count:
                    break
                content = (
                    result.output if result.success else (result.error or "Read failed")
                )
                rendered = f"[{index}/{len(args.files)}] {item.file_path}\n{content}"
                if output_chars + len(rendered) + 2 > MAX_BATCH_READ_RENDER_CHARS:
                    omitted = True
                    break
                outputs.append(rendered)
                output_chars += len(rendered) + 2
                truncated = truncated or result.truncated
                failures += not result.success

            retained = len(outputs)
            error: str | None = None
            if prefix_count is not None and retained < len(args.files):
                note = (
                    f"[context budget: omitted {len(args.files) - retained} requested "
                    "read outcomes; retry with fewer, focused paths.]"
                )
                # Leave space for the omission marker within the render cap.
                if output_chars + len(note) > MAX_BATCH_READ_RENDER_CHARS:
                    return -1, ToolResult(success=False, output="")
                outputs.append(note)
                error = "Batch read results incomplete due to context budget."
            elif omitted:
                outputs.append(
                    f"[{retained + 1}/{len(args.files)}] Remaining batch output omitted; "
                    "request smaller ranges."
                )
                error = "Batch render limit reached; request smaller ranges."
            elif failures:
                error = f"{failures} of {len(args.files)} reads failed."

            output = "\n\n".join(outputs)
            return retained, ToolResult(
                success=failures == 0 and retained == len(args.files),
                output=output,
                error=error,
                truncated=truncated or retained < len(args.files),
                token_count=count_output_tokens(output),
            )

        requested_limits = tuple(item.max_chars for item in args.files)
        maximum_limit = max(requested_limits)
        full_results = rendered_results(maximum_limit)
        retained, complete = build_candidate(full_results)
        budget = self.output_budget
        if budget is None:
            return complete
        if retained == len(args.files) and budget.accepts(complete):
            return complete

        # Preserve new source instead of uniformly shortening every range
        # when complete prior single-read evidence can be safely referenced.
        # Never reference a failed or partial observation, or turn a redacted
        # batch into an apparently complete result. The original fitting path
        # remains authoritative if the alternative still cannot fit.
        reference_admission = self._reference_admission_context.get()
        if (
            reference_admission is not None
            and all(r.success and not r.truncated and r.error is None for r in full_results)
            and redact_text(complete.output) == complete.output
        ):
            referenced_results = []
            for item, result in zip(args.files, full_results, strict=True):
                reference = reference_admission(
                    self._reader, item.model_dump(exclude_unset=True), result,
                )
                referenced_results.append(
                    result.model_copy(update={
                        "output": reference, "token_count": count_output_tokens(reference),
                    }) if reference else result
                )
            if any(a is not b for a, b in zip(full_results, referenced_results, strict=True)):
                count, candidate = build_candidate(referenced_results)
                if (
                    count == len(args.files)
                    and candidate.success
                    and not candidate.truncated
                    and redact_text(candidate.output) == candidate.output
                    and len(candidate.output.encode("utf-8")) < len(complete.output.encode("utf-8"))
                    and budget.accepts(candidate)
                ):
                    return candidate

        candidate_limits: set[int] = {1, *requested_limits}
        limit = 1
        while limit < maximum_limit:
            candidate_limits.add(limit)
            limit *= 2

        # Test actual whole-result admission. Source characters are only a
        # deterministic rendering knob, not an additive token estimate.
        # Prefer more requested outcomes, then deeper source previews.
        best: ToolResult | None = None
        best_count = -1
        best_limit = 0
        nearest_rejected_limit = maximum_limit
        seen_limits: set[tuple[int, ...]] = set()

        def consider(source_limit: int) -> bool:
            nonlocal best, best_count, best_limit
            limits = tuple(min(n, source_limit) for n in requested_limits)
            if limits in seen_limits:
                return False
            seen_limits.add(limits)
            results = (
                full_results
                if source_limit == maximum_limit
                else rendered_results(source_limit)
            )
            count, candidate = build_candidate(results)
            if count == len(args.files) and budget.accepts(candidate):
                best, best_count, best_limit = candidate, count, source_limit
                return True
            # All outcomes did not fit. Keep the deepest useful ordered
            # prefix seen so far, not just a prefix of the largest render.
            for prefix in range(min(count, len(args.files) - 1), best_count, -1):
                kept, partial = build_candidate(results, prefix_count=prefix)
                if kept >= 0 and budget.accepts(partial):
                    best, best_count, best_limit = partial, kept, source_limit
                    break
            return False

        for candidate_limit in sorted(candidate_limits, reverse=True):
            if consider(candidate_limit):
                break
            nearest_rejected_limit = candidate_limit
        if best_count == len(args.files):
            gap = nearest_rejected_limit - best_limit
            for divisor in (2, 4, 8):
                candidate_limit = best_limit + gap // divisor
                if best_limit < candidate_limit < nearest_rejected_limit:
                    consider(candidate_limit)
        if best is not None:
            return best
        return ToolResult(
            success=False,
            output="",
            error=(
                "Context budget left no room for this navigation result; use existing "
                "evidence, edit/test, or explicitly enabled safe continuation."
            ),
        )


def verified_scope_reader(
    name: str, tool: BaseTool | None, guard: SafetyGuard
) -> ReadFileTool | None:
    """Return the actual builtin that opens files for this one guarded invocation."""
    if type(tool) is ReadFileTool and name == "read_file" and tool.safety_guard is guard:
        return tool
    if type(tool) is ReadFilesTool and name == "read_files" and tool.safety_guard is guard:
        reader = tool._reader
        if type(reader) is ReadFileTool and reader.safety_guard is guard:
            return reader
    return None


class WriteFileTool(BaseTool):
    name = "write_file"
    description = (
        "Create a workspace text file. Replacing an existing file requires "
        "overwrite=true; use replace_file_content for smaller edits. Successful "
        "writes report the committed-byte SHA-256 for a guarded follow-up edit."
    )
    args_schema = WriteFileArgs

    async def run(self, **kwargs: Any) -> ToolResult:
        args = WriteFileArgs(**kwargs)
        try:
            resolved_path = self.safety_guard.validate_mutation_path(args.file_path)
        except SafetyViolation as exc:
            return ToolResult(success=False, output="", error=str(exc))

        if resolved_path.exists() and not args.overwrite:
            return ToolResult(success=False, output="", error=EXISTS_ERROR)

        try:
            payload, expected_sha256 = _encode_for_write(
                resolved_path,
                args.content,
                self.safety_guard,
                preserve_existing=args.overwrite,
            )
            atomic_write_scoped_bytes(
                resolved_path,
                payload,
                self.safety_guard,
                overwrite=args.overwrite,
                expected_sha256=expected_sha256,
            )
        except FileExistsError:
            return ToolResult(success=False, output="", error=EXISTS_ERROR)
        except BinaryContentError:
            return ToolResult(success=False, output="", error=BINARY_FILE_ERROR)
        except TextEncodingError as exc:
            return ToolResult(success=False, output="", error=str(exc))
        except ScopedFileChanged:
            return ToolResult(
                success=False,
                output="",
                error="Error: File changed during overwrite. Read it again before editing.",
            )
        except ScopedEffectUncertain as exc:
            return _uncertain_write_result(exc)
        except (OSError, ScopedIOError) as exc:
            return ToolResult(success=False, output="", error=f"Error: {exc}")
        return _python_syntax_advisory(
            _committed_write_result(
                f"Wrote {len(args.content)} characters to {resolved_path}.",
                payload,
            ),
            resolved_path=resolved_path,
            root=self.safety_guard.project_root,
            new_text=args.content,
        )


class ReplaceFileContentTool(BaseTool):
    name = "replace_file_content"
    description = (
        "Replace OLD existing complete lines (target_content) with NEW desired "
        "lines (replacement_content). Prefer omitting both line bounds when OLD "
        "lines form a unique full-line block, especially after earlier edits; "
        "use both bounds only for a verified exact range. Bounded edits never "
        "relocate automatically. Ambiguous matches and stale hashes are rejected. "
        "Successful edits report the committed-byte SHA-256 for a guarded "
        "follow-up edit."
    )
    args_schema = ReplaceFileContentArgs

    async def run(self, **kwargs: Any) -> ToolResult:
        result = await self._replace(check_only=False, **kwargs)
        assert result is not None
        return result

    async def preflight(self, **kwargs: Any) -> ToolResult | None:
        """Return a proven pre-write rejection, or None if execution is possible.

        Callers must still run the ordinary tool after a successful check:
        file contents and permissions can change before the actual edit.
        """
        return await self._replace(check_only=True, **kwargs)

    async def _replace(self, *, check_only: bool, **kwargs: Any) -> ToolResult | None:
        args = ReplaceFileContentArgs(**kwargs)
        if (args.start_line is None) != (args.end_line is None):
            return ToolResult(
                success=False,
                output="",
                error="Error: Supply both start_line and end_line, or omit both.",
            )
        if (
            args.start_line is not None
            and args.end_line is not None
            and args.end_line < args.start_line
        ):
            return ToolResult(
                success=False, output="", error="Error: end_line must be >= start_line."
            )

        try:
            resolved_path = self.safety_guard.validate_mutation_path(args.file_path)
        except SafetyViolation as exc:
            return ToolResult(success=False, output="", error=str(exc))
        if not resolved_path.exists():
            return ToolResult(
                success=False,
                output="",
                error=f"Error: File not found: {args.file_path}",
            )
        if not resolved_path.is_file():
            return ToolResult(
                success=False, output="", error=f"Error: Not a file: {args.file_path}"
            )
        try:
            _, raw_content = read_scoped_bytes(
                resolved_path,
                self.safety_guard,
                max_bytes=MAX_TEXT_FILE_BYTES,
            )
        except (OSError, ScopedIOError) as exc:
            return ToolResult(success=False, output="", error=f"Error: {exc}")
        try:
            original_text, encoding = _decode_text_bytes(raw_content)
        except BinaryContentError:
            return ToolResult(success=False, output="", error=BINARY_FILE_ERROR)
        except TextEncodingError as exc:
            return ToolResult(
                success=False,
                output="",
                error=str(exc),
            )
        actual_sha256 = _sha256_bytes(raw_content)
        stale_error = _validate_expected_sha256(args.expected_sha256, actual_sha256)
        if stale_error is not None:
            return ToolResult(success=False, output="", error=stale_error)
        lines = _source_lines(original_text, keepends=True)

        normalized_target = _strip_trailing_newlines(
            _normalize_line_endings(args.target_content)
        )
        if args.start_line is None:
            span, match_error = _find_unique_line_span(original_text, normalized_target)
            if match_error is not None:
                if (
                    args.target_content == args.replacement_content
                    and "does not match a complete block of lines" in match_error
                ):
                    return ToolResult(
                        success=False,
                        output="",
                        error=IDENTICAL_EDIT_ERROR,
                    )
                hint = (
                    _indentation_only_mismatch_hint(original_text, normalized_target)
                    if "does not match a complete block of lines" in match_error
                    else ""
                )
                return ToolResult(success=False, output="", error=match_error + hint)
            assert span is not None
            start_index, end_index = span
            segment = "".join(lines[start_index:end_index])
            if (
                _strip_trailing_newlines(_normalize_line_endings(segment))
                != normalized_target
            ):
                return ToolResult(
                    success=False,
                    output="",
                    error="Error: target_content does not match complete file lines.",
                )
        else:
            assert args.end_line is not None
            start_index = args.start_line - 1
            end_index = args.end_line
            if start_index >= len(lines) or end_index > len(lines):
                return ToolResult(
                    success=False,
                    output="",
                    error="Error: Line range is outside file bounds.",
                )

            segment = "".join(lines[start_index:end_index])
            normalized_segment = _strip_trailing_newlines(
                _normalize_line_endings(segment)
            )
            if normalized_segment != normalized_target:
                recovery_hint = _unique_line_mismatch_hint(
                    original_text, normalized_target, start_index, end_index
                )
                mismatch, truncated = _build_mismatch_error(
                    normalized_target, normalized_segment
                )
                return ToolResult(
                    success=False,
                    output="",
                    error=mismatch + recovery_hint,
                    truncated=truncated,
                )

        replacement_lines = _replacement_lines_for_span(
            lines, start_index, end_index, args.replacement_content
        )
        new_text = "".join(lines[:start_index] + replacement_lines + lines[end_index:])
        if new_text == original_text:
            return ToolResult(
                success=False,
                output="",
                error=(
                    IDENTICAL_EDIT_ERROR
                    if args.target_content == args.replacement_content
                    else NO_OP_EDIT_ERROR
                ),
            )

        if check_only:
            return None

        try:
            payload = _encode_text_bytes(new_text, encoding)
            atomic_write_scoped_bytes(
                resolved_path,
                payload,
                self.safety_guard,
                overwrite=True,
                expected_sha256=actual_sha256,
            )
        except ScopedFileChanged:
            return ToolResult(
                success=False,
                output="",
                error="Error: File changed during edit. Read it again before editing.",
            )
        except ScopedEffectUncertain as exc:
            return _uncertain_write_result(exc)
        except (OSError, ScopedIOError) as exc:
            return ToolResult(success=False, output="", error=f"Error: {exc}")
        return _python_syntax_advisory(
            _committed_write_result(
                f"Replaced lines {start_index + 1}-{end_index} in {resolved_path}.",
                payload,
            ),
            resolved_path=resolved_path,
            root=self.safety_guard.project_root,
            new_text=new_text,
        )


class ReplaceFileEditsTool(BaseTool):
    name = "replace_file_edits"
    description = (
        "Apply multiple exact replacements to one workspace file atomically after "
        "validating every bounded line range. Successful edits report the "
        "committed-byte SHA-256 for a guarded follow-up edit."
    )
    args_schema = ReplaceFileEditsArgs

    async def run(self, **kwargs: Any) -> ToolResult:
        args = ReplaceFileEditsArgs(**kwargs)
        try:
            resolved_path = self.safety_guard.validate_mutation_path(args.file_path)
        except SafetyViolation as exc:
            return ToolResult(success=False, output="", error=str(exc))
        if not resolved_path.exists():
            return ToolResult(
                success=False,
                output="",
                error=f"Error: File not found: {args.file_path}",
            )
        if not resolved_path.is_file():
            return ToolResult(
                success=False, output="", error=f"Error: Not a file: {args.file_path}"
            )
        try:
            _, raw_content = read_scoped_bytes(
                resolved_path,
                self.safety_guard,
                max_bytes=MAX_TEXT_FILE_BYTES,
            )
        except (OSError, ScopedIOError) as exc:
            return ToolResult(success=False, output="", error=f"Error: {exc}")
        try:
            original_text, encoding = _decode_text_bytes(raw_content)
        except BinaryContentError:
            return ToolResult(success=False, output="", error=BINARY_FILE_ERROR)
        except TextEncodingError as exc:
            return ToolResult(
                success=False,
                output="",
                error=str(exc),
            )
        actual_sha256 = _sha256_bytes(raw_content)
        stale_error = _validate_expected_sha256(args.expected_sha256, actual_sha256)
        if stale_error is not None:
            return ToolResult(success=False, output="", error=stale_error)

        lines = _source_lines(original_text, keepends=True)
        validation_error = _validate_non_overlapping_edits(args.edits, len(lines))
        if validation_error is not None:
            return ToolResult(success=False, output="", error=validation_error)

        replacements: list[tuple[ReplacementEdit, list[str]]] = []
        for index, edit in enumerate(args.edits, start=1):
            segment = "".join(lines[edit.start_line - 1 : edit.end_line])
            normalized_segment = _strip_trailing_newlines(
                _normalize_line_endings(segment)
            )
            normalized_target = _strip_trailing_newlines(
                _normalize_line_endings(edit.target_content)
            )
            if normalized_segment != normalized_target:
                mismatch, truncated = _build_mismatch_error(
                    normalized_target, normalized_segment
                )
                return ToolResult(
                    success=False,
                    output="",
                    error=(
                        f"Error: edit {index} target_content does not match "
                        "the specified line range.\n"
                        f"{mismatch}"
                    ),
                    truncated=truncated,
                )
            replacement_lines = _replacement_lines_for_span(
                lines, edit.start_line - 1, edit.end_line, edit.replacement_content
            )
            if replacement_lines == lines[edit.start_line - 1 : edit.end_line]:
                return ToolResult(
                    success=False,
                    output="",
                    error=(
                        f"Error: edit {index} would not change its selected lines; "
                        "no edit was made. Remove the redundant edit and retry."
                    ),
                )
            replacements.append((edit, replacement_lines))

        new_lines = list(lines)
        for edit, replacement_lines in sorted(
            replacements, key=lambda item: item[0].start_line, reverse=True
        ):
            start_index = edit.start_line - 1
            end_index = edit.end_line
            new_lines[start_index:end_index] = replacement_lines
        new_text = "".join(new_lines)
        try:
            payload = _encode_text_bytes(new_text, encoding)
            atomic_write_scoped_bytes(
                resolved_path,
                payload,
                self.safety_guard,
                overwrite=True,
                expected_sha256=actual_sha256,
            )
        except ScopedFileChanged:
            return ToolResult(
                success=False,
                output="",
                error="Error: File changed during edit. Read it again before editing.",
            )
        except ScopedEffectUncertain as exc:
            return _uncertain_write_result(exc)
        except (OSError, ScopedIOError) as exc:
            return ToolResult(success=False, output="", error=f"Error: {exc}")
        return _python_syntax_advisory(
            _committed_write_result(
                f"Applied {len(args.edits)} edits to {resolved_path}.",
                payload,
            ),
            resolved_path=resolved_path,
            root=self.safety_guard.project_root,
            new_text=new_text,
        )


class WholeEditTool(BaseTool):
    name = "whole_edit"
    description = (
        "Replace the complete content of a file with new content. "
        "Use when the change is too large or complex for replace_file_content. "
        "The entire file content is replaced. Successful edits report the "
        "committed-byte SHA-256 for a guarded follow-up edit."
    )
    args_schema = WholeEditArgs

    async def run(self, **kwargs: Any) -> ToolResult:
        args = WholeEditArgs(**kwargs)
        try:
            resolved_path = self.safety_guard.validate_mutation_path(args.file_path)
        except SafetyViolation as exc:
            return ToolResult(success=False, output="", error=str(exc))
        try:
            payload, expected_sha256 = _encode_for_write(
                resolved_path,
                args.content,
                self.safety_guard,
                preserve_existing=True,
            )
            stale_error = _validate_expected_sha256(
                args.expected_sha256, expected_sha256
            )
            if stale_error is not None:
                return ToolResult(success=False, output="", error=stale_error)
            atomic_write_scoped_bytes(
                resolved_path,
                payload,
                self.safety_guard,
                overwrite=True,
                expected_sha256=expected_sha256,
            )
        except BinaryContentError:
            return ToolResult(success=False, output="", error=BINARY_FILE_ERROR)
        except TextEncodingError as exc:
            return ToolResult(success=False, output="", error=str(exc))
        except ScopedFileChanged:
            return ToolResult(
                success=False,
                output="",
                error="Error: File changed during overwrite. Read it again before editing.",
            )
        except ScopedEffectUncertain as exc:
            return _uncertain_write_result(exc)
        except (OSError, ScopedIOError) as exc:
            return ToolResult(success=False, output="", error=f"Error: {exc}")
        return _python_syntax_advisory(
            _committed_write_result(
                f"Whole-edit applied to {resolved_path} ({len(args.content)} chars).",
                payload,
            ),
            resolved_path=resolved_path,
            root=self.safety_guard.project_root,
            new_text=args.content,
        )


async def read_file(safety_guard: SafetyGuard, **kwargs: Any) -> ToolResult:
    return await ReadFileTool(safety_guard).run(**kwargs)


async def write_file(safety_guard: SafetyGuard, **kwargs: Any) -> ToolResult:
    return await WriteFileTool(safety_guard).run(**kwargs)


async def replace_file_content(safety_guard: SafetyGuard, **kwargs: Any) -> ToolResult:
    return await ReplaceFileContentTool(safety_guard).run(**kwargs)


async def replace_file_edits(safety_guard: SafetyGuard, **kwargs: Any) -> ToolResult:
    return await ReplaceFileEditsTool(safety_guard).run(**kwargs)


def _is_binary_content(content: bytes) -> bool:
    return b"\x00" in content[:BINARY_DETECTION_BYTES]


def _decode_text_bytes(content: bytes) -> tuple[str, TextEncoding]:
    for encoding in BOM_ENCODINGS:
        if content.startswith(encoding.bom):
            try:
                return (
                    content[len(encoding.bom) :].decode(encoding.codec),
                    encoding,
                )
            except UnicodeDecodeError as exc:
                raise TextEncodingError(
                    f"Error: File is not valid {encoding.label} text."
                ) from exc
    if _is_binary_content(content):
        raise BinaryContentError
    try:
        return content.decode("utf-8"), UTF8_ENCODING
    except UnicodeDecodeError as exc:
        raise TextEncodingError("Error: File is not valid UTF-8 text.") from exc


def _encode_text_bytes(content: str, encoding: TextEncoding) -> bytes:
    payload = encoding.bom + content.encode(encoding.codec)
    if len(payload) > MAX_TEXT_FILE_BYTES:
        raise ScopedIOError(f"content exceeds {MAX_TEXT_FILE_BYTES} bytes")
    return payload


def _encode_for_write(
    path: Path,
    content: str,
    guard: SafetyGuard,
    *,
    preserve_existing: bool,
) -> tuple[bytes, str | None]:
    if not preserve_existing or not path.exists():
        return _encode_text_bytes(content, UTF8_ENCODING), None
    _, existing = read_scoped_bytes(path, guard, max_bytes=MAX_TEXT_FILE_BYTES)
    _, encoding = _decode_text_bytes(existing)
    return _encode_text_bytes(content, encoding), _sha256_bytes(existing)


def _normalize_line_endings(content: str) -> str:
    return content.replace("\r\n", "\n").replace("\r", "\n")


def _line_ending_suffix(line: str) -> str:
    if line.endswith("\r\n"):
        return "\r\n"
    if line.endswith("\r"):
        return "\r"
    if line.endswith("\n"):
        return "\n"
    return ""


def _preferred_line_ending(
    lines: list[str], start_index: int, end_index: int
) -> str:
    endings = [
        ending
        for index in range(start_index, end_index)
        if (ending := _line_ending_suffix(lines[index]))
    ]
    if endings:
        counts = Counter(endings)
        most_common_count = max(counts.values())
        return next(ending for ending in endings if counts[ending] == most_common_count)

    search_limit = max(start_index, len(lines) - end_index)
    for distance in range(1, search_limit + 1):
        previous_index = start_index - distance
        if previous_index >= 0:
            ending = _line_ending_suffix(lines[previous_index])
            if ending:
                return ending

        next_index = end_index + distance - 1
        if next_index < len(lines):
            ending = _line_ending_suffix(lines[next_index])
            if ending:
                return ending

    return "\n"


def _replacement_lines_for_span(
    lines: list[str],
    start_index: int,
    end_index: int,
    replacement_content: str,
) -> list[str]:
    local_ending = _preferred_line_ending(lines, start_index, end_index)
    if "\r" not in replacement_content:
        replacement_content = replacement_content.replace("\n", local_ending)

    source_boundary = _line_ending_suffix(lines[end_index - 1])
    if (
        source_boundary
        and replacement_content
        and not _line_ending_suffix(replacement_content)
    ):
        replacement_content += source_boundary

    return _source_lines(replacement_content, keepends=True)


def _strip_trailing_newlines(content: str) -> str:
    return content.rstrip("\n")


def _find_unique_line_span(
    original_text: str, normalized_target: str
) -> tuple[tuple[int, int] | None, str | None]:
    if not normalized_target:
        return None, "Error: A nonempty full-line target_content is required."

    content = _normalize_line_endings(original_text)
    matches: list[int] = []
    if content.startswith(normalized_target) and (
        len(content) == len(normalized_target)
        or content[len(normalized_target)] == "\n"
    ):
        matches.append(0)

    cursor = 0
    needle = "\n" + normalized_target
    while (index := content.find(needle, cursor)) != -1:
        start = index + 1
        end = start + len(normalized_target)
        if end == len(content) or content[end] == "\n":
            matches.append(start)
            if len(matches) > 1:
                return (
                    None,
                    "Error: target_content matches multiple full-line blocks. "
                    "Specify both start_line and end_line to choose one.",
                )
        cursor = index + 1

    if not matches:
        return (
            None,
            "Error: target_content does not match a complete block of lines. "
            "Read the file again and copy the exact lines, including indentation.",
        )

    start_index = content.count("\n", 0, matches[0])
    return (start_index, start_index + normalized_target.count("\n") + 1), None


def _indentation_only_mismatch_hint(
    original_text: str, normalized_target: str
) -> str:
    """Explain a missing leading-indent match without guessing or editing.

    Only the one-line, exact-body case qualifies. No file contents are echoed,
    and an ambiguous candidate never exposes a location or auto-selects one.
    """

    if not normalized_target or "\n" in normalized_target or len(normalized_target) > 4096:
        return ""
    stripped_target = normalized_target.lstrip(" \t")
    if not stripped_target:
        return ""
    candidate_line = 0
    indent_chars = 0
    for line_number, line in enumerate(
        _normalize_line_endings(original_text).split("\n"), start=1
    ):
        if len(line) > 8192 or line == normalized_target:
            continue
        if line.lstrip(" \t") != stripped_target:
            continue
        if candidate_line:
            return (
                " The requested text has ambiguous leading indentation in "
                "multiple lines; no edit was made. Re-read the exact block and "
                "use verified bounds only if necessary."
            )
        candidate_line = line_number
        indent_chars = len(line) - len(line.lstrip(" \t"))
    if not candidate_line:
        return ""
    return (
        f" Possible leading indentation mismatch at line {candidate_line} "
        f"(current leading whitespace: {indent_chars} characters); no edit was "
        "made. Re-read that line and copy its complete OLD and NEW lines "
        "including exact spaces or tabs."
    )


def _unique_line_mismatch_hint(
    original_text: str, normalized_target: str, start_index: int, end_index: int
) -> str:
    """Diagnose a shifted match; never turn a bounded edit into a search/edit."""
    span, error = _find_unique_line_span(original_text, normalized_target)
    if span is not None and span != (start_index, end_index):
        # Match the unique-block tool's second exact physical-line validation.
        source_lines = _source_lines(original_text, keepends=True)
        segment = "".join(source_lines[span[0] : span[1]])
        if _strip_trailing_newlines(_normalize_line_endings(segment)) == normalized_target:
            return (
                f" Exact OLD lines occur once at lines {span[0] + 1}-{span[1]} "
                "instead; no edit was made. Verify the target and omit both "
                "start_line and end_line to use the unique-block mode."
            )
    if error is not None and "multiple full-line blocks" in error:
        return (
            " OLD lines occur in multiple full-line blocks; no edit was made. "
            "Read the file again and use precise current line bounds."
        )
    return (
        " If target_content uniquely matches a full-line block, "
        "omit both start_line and end_line instead."
    )


def _format_read_truncation_metadata(
    requested_start: int,
    requested_end: int,
    total_file_lines: int,
    selected_count: int,
) -> str:
    returned_end = requested_start + DEFAULT_MAX_READ_LINES - 1
    omitted_lines = max(0, selected_count - DEFAULT_MAX_READ_LINES)
    return (
        "[read_file truncated: "
        f"requested_lines={requested_start}-{requested_end}; "
        f"returned_lines={requested_start}-{returned_end}; "
        f"total_file_lines={total_file_lines}; "
        f"omitted_lines={omitted_lines}; "
        f"next_start_line={returned_end + 1}]"
    )


def _format_read_metadata(
    path: Path,
    total_lines: int,
    digest: str,
    encoding: TextEncoding,
) -> str:
    return (
        "[read_file metadata: "
        f"path={path}; sha256={digest}; encoding={encoding.label}; "
        f"total_file_lines={total_lines}]"
    )


def _sha256_bytes(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _committed_write_result(output: str, payload: bytes) -> ToolResult:
    """Report the byte payload only after its guarded atomic write completed."""

    result = ToolResult(
        success=True,
        output=f"Committed bytes SHA-256: {_sha256_bytes(payload)}.\n{output}",
    )
    result.token_count = count_output_tokens(result.output)
    return result


def _validate_expected_sha256(
    expected: str | None, actual: str | None
) -> str | None:
    if expected is None:
        return None
    if re.fullmatch(r"[a-fA-F0-9]{64}", expected) is None:
        return (
            "Error: expected_sha256 must be a 64-character hexadecimal digest. "
            "Read the file again before editing."
        )
    if actual is None:
        return "Error: Expected an existing file, but it is missing. Read it again."
    if expected.lower() == actual:
        return None
    return (
        "Error: File changed since it was read. "
        f"expected_sha256={expected}; actual_sha256={actual}. "
        "Read the file again before editing."
    )


def _validate_non_overlapping_edits(
    edits: list[ReplacementEdit],
    line_count: int,
) -> str | None:
    previous_end = 0
    for index, edit in enumerate(sorted(edits, key=lambda item: item.start_line), 1):
        if edit.end_line < edit.start_line:
            return f"Error: edit {index} end_line must be >= start_line."
        if edit.start_line <= previous_end:
            return f"Error: edit {index} overlaps an earlier edit."
        if edit.start_line - 1 >= line_count or edit.end_line > line_count:
            return f"Error: edit {index} line range is outside file bounds."
        previous_end = edit.end_line
    return None


_MAX_FULL_MISMATCH_INPUT_BYTES = 4_096
_MAX_MISMATCH_PREVIEW_LINE_BYTES = 256


def _build_mismatch_error(expected: str, actual: str) -> tuple[str, bool]:
    """Bound failed-edit feedback before it enters protected model history.

    Large mismatches show the first differing physical line and nearby context
    instead of echoing the full rejected source/target blocks. The excerpt is
    a diagnostic only: it never relaxes exact matching or selects an edit.
    """
    truncated = (
        len(expected.encode("utf-8")) + len(actual.encode("utf-8"))
        > _MAX_FULL_MISMATCH_INPUT_BYTES
    )
    if truncated:
        expected_lines = _source_lines(expected)
        actual_lines = _source_lines(actual)
        first = next(
            (
                index
                for index, (wanted, found) in enumerate(
                    zip(expected_lines, actual_lines)
                )
                if wanted != found
            ),
            min(len(expected_lines), len(actual_lines)),
        )
        start = max(0, first - 2)
        end = first + 4
        wanted_line = expected_lines[first] if first < len(expected_lines) else ""
        found_line = actual_lines[first] if first < len(actual_lines) else ""
        first_column = next(
            (
                index
                for index, (wanted, found) in enumerate(
                    zip(wanted_line, found_line)
                )
                if wanted != found
            ),
            min(len(wanted_line), len(found_line)),
        )

        def excerpt(lines: list[str]) -> list[str]:
            rendered: list[str] = []
            for index in range(start, min(end, len(lines))):
                line = lines[index]
                encoded = line.encode("utf-8")
                if len(encoded) > _MAX_MISMATCH_PREVIEW_LINE_BYTES:
                    if index == first:
                        # The first mismatch may be deep into a long line.
                        # Show the differing column, not an identical prefix.
                        column_start = max(0, first_column - 32)
                        line = (
                            f"[excerpt from column {column_start + 1}] "
                            + line[column_start : column_start + 64]
                            + " [line truncated]"
                        )
                    else:
                        line = (
                            encoded[:_MAX_MISMATCH_PREVIEW_LINE_BYTES].decode(
                                "utf-8", errors="ignore"
                            )
                            + " [line truncated]"
                        )
                rendered.append(line)
            return rendered

        diff_lines = difflib.unified_diff(
            excerpt(expected_lines), excerpt(actual_lines),
            fromfile="target_content", tofile="file_segment", lineterm="",
        )
        note = (
            "\n[diff truncated: excerpt near first mismatch at "
            f"line {first + 1}; target_content={len(expected_lines)} lines; "
            f"file_segment={len(actual_lines)} lines. Other differences omitted.]"
        )
    else:
        diff_lines = difflib.unified_diff(
            _source_lines(expected), _source_lines(actual),
            fromfile="target_content", tofile="file_segment", lineterm="",
        )
        note = ""
    diff = "\n".join(
        diff_lines
    )
    return (
        "Error: target_content does not match the specified line range. "
        "Read the file again and copy the exact complete lines, including indentation."
        f"\n{diff}{note}",
        truncated,
    )
