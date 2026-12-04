import asyncio
import codecs
import hashlib
import json
import os
import re
import shlex
import sys
from pathlib import Path

import pytest
from pydantic import BaseModel, Field

from ash.safety.guard import SafetyGuard, SafetyViolation
from ash.tools.command import (
    MAX_COMMAND_CWD_CHARS,
    MAX_COMMAND_INPUT_CHARS,
    MAX_COMMAND_TIMEOUT_SECONDS,
    RunCommandArgs,
    RunCommandTool,
    decode_stream,
    extract_diagnostics,
    extract_diagnostic_summary,
)
from ash.tools.base import BaseTool, ToolExecutionOutcome, ToolOutputBudget, ToolResult
from ash.tools.filesystem import (
    BINARY_FILE_ERROR,
    DEFAULT_MAX_READ_CHARS,
    EXISTS_ERROR,
    MAX_BATCH_READ_RENDER_CHARS,
    MAX_PYTHON_SYNTAX_CHECK_BYTES,
    ReadFileTool,
    ReadFilesTool,
    ReplaceFileContentTool,
    ReplaceFileEditsTool,
    WholeEditTool,
    WriteFileTool,
)
from ash.tools.base import count_output_tokens


@pytest.mark.asyncio
@pytest.mark.parametrize("edit_tool", ["write", "replace", "batch", "whole"])
async def test_python_edits_report_nonexecuting_syntax_diagnostic(
    tmp_path: Path, edit_tool: str,
) -> None:
    source = tmp_path / "module.py"
    source.write_text("def answer():\n    return 1\n", encoding="utf-8")
    guard = SafetyGuard(tmp_path)
    bad_line = "    return ("
    if edit_tool == "write":
        result = await WriteFileTool(guard).run(
            file_path="module.py", content=f"def answer():\n{bad_line}\n",
            overwrite=True,
        )
    elif edit_tool == "replace":
        result = await ReplaceFileContentTool(guard).run(
            file_path="module.py", target_content="    return 1",
            replacement_content=bad_line,
        )
    elif edit_tool == "batch":
        result = await ReplaceFileEditsTool(guard).run(
            file_path="module.py",
            edits=[{
                "start_line": 2, "end_line": 2,
                "target_content": "    return 1",
                "replacement_content": bad_line,
            }],
        )
    else:
        result = await WholeEditTool(guard).run(
            file_path="module.py", content=f"def answer():\n{bad_line}\n",
        )

    assert result.success is True
    assert source.read_text(encoding="utf-8") == f"def answer():\n{bad_line}\n"
    assert result.diagnostic_summary == {"python_syntax_errors": 1}
    assert len(result.diagnostics) == 1
    diagnostic = result.diagnostics[0]
    assert diagnostic["path"] == "module.py"
    assert diagnostic["line"] == 2
    assert diagnostic["column"] > 0
    assert diagnostic["severity"] == "error"
    assert diagnostic["code"] == "SyntaxError"
    assert "syntax" in result.output.lower()
    assert "saved" in result.output.lower()


@pytest.mark.asyncio
async def test_valid_and_nonpython_edits_do_not_add_syntax_feedback(tmp_path: Path) -> None:
    guard = SafetyGuard(tmp_path)
    valid = await WriteFileTool(guard).run(
        file_path="valid.py", content="value = 1\n",
    )
    nonpython = await WriteFileTool(guard).run(
        file_path="data.txt", content="def broken(:\n",
    )
    assert valid.success and not valid.diagnostics and not valid.diagnostic_summary
    assert nonpython.success and not nonpython.diagnostics
    assert "syntax check" not in valid.output.lower()
    assert "syntax check" not in nonpython.output.lower()


@pytest.mark.asyncio
async def test_python_advisory_catches_invalid_scope_without_executing_code(
    tmp_path: Path,
) -> None:
    import sys

    guard = SafetyGuard(tmp_path)
    result = await WriteFileTool(guard).run(
        file_path="scope.py",
        content="import sys\nsys.exit(37)\nreturn 1\n",
    )
    assert result.success
    assert result.diagnostic_summary == {"python_syntax_errors": 1}
    assert result.diagnostics[0]["line"] == 3
    assert "sys.exit" not in result.output
    assert sys.version_info.major == 3  # Running compile never executes sys.exit.


@pytest.mark.asyncio
async def test_python_syntax_advisory_bounds_input_and_does_not_echo_source(
    tmp_path: Path,
) -> None:
    guard = SafetyGuard(tmp_path)
    secret = "synthetic-private-marker-not-for-tool-result"
    bad = await WriteFileTool(guard).run(
        file_path="private.py", content=f"data = {secret!r}\ndef broken(:\n",
    )
    assert bad.success and bad.diagnostic_summary == {"python_syntax_errors": 1}
    assert secret not in bad.output
    assert secret not in repr(bad.diagnostics)
    large = await WriteFileTool(guard).run(
        file_path="large.py",
        content=("#" + "x" * MAX_PYTHON_SYNTAX_CHECK_BYTES + "\n" + "def broken(:\n"),
    )
    assert large.success and large.diagnostics == []
    assert large.diagnostic_summary == {}


@pytest.mark.asyncio
async def test_coding_loop_can_correct_edit_using_immediate_syntax_feedback(
    tmp_path: Path,
) -> None:
    """The diagnostic is present in the next provider request, not only ToolResult."""
    from ash.core.loop import AshLoop
    from ash.core.session import SessionStore
    from ash.providers.base import ProviderABC, StreamChunk
    from ash.providers.capabilities import ProviderCapabilities
    from ash.ui.headless import HeadlessUI
    import io

    (tmp_path / "module.py").write_text(
        "def answer():\n    return 1\n", encoding="utf-8"
    )

    class CorrectOnSyntaxFeedback(ProviderABC):
        model_name = "synthetic-feedback"
        _ash_declared_capabilities = ProviderCapabilities(native_tools=True)

        def __init__(self) -> None:
            self.calls = 0
            self.saw_diagnostic = False

        def count_tokens(self, text):
            return max(1, len(text) // 4)

        async def stream_chat(self, messages, temperature=0.0, tools=None):
            self.calls += 1
            if self.calls == 2:
                self.saw_diagnostic = (
                    "python_syntax_errors" in repr(messages)
                    and "SyntaxError" in repr(messages)
                )
                assert self.saw_diagnostic
            if self.calls <= 2:
                yield StreamChunk(
                    is_done=True,
                    native_tool_calls=[{
                        "call_id": f"edit-{self.calls}",
                        "name": "replace_file_content",
                        "arguments": {
                            "file_path": "module.py",
                            "target_content": (
                                "    return 1" if self.calls == 1 else "    return ("
                            ),
                            "replacement_content": (
                                "    return (" if self.calls == 1 else "    return 2"
                            ),
                        },
                    }],
                )
            else:
                yield StreamChunk(content="Edits complete", is_done=True)

    async def allow_edit(_name, _arguments):
        return True

    provider = CorrectOnSyntaxFeedback()
    guard = SafetyGuard(tmp_path)
    ui = HeadlessUI(output_format="stream-json", stream=io.StringIO())
    loop = AshLoop(
        SessionStore(tmp_path / "session.db"), provider, guard, ui,
        tmp_path, tools={"replace_file_content": ReplaceFileContentTool(guard)},
        on_tool_approval=allow_edit,
    )
    try:
        session = await loop.start_session()
        assert await loop.run_turn("Edit and correct the Python function") == "Edits complete"
        assert provider.calls == 3 and provider.saw_diagnostic
        assert (tmp_path / "module.py").read_text() == (
            "def answer():\n    return 2\n"
        )
        assert [call.success for call in loop.session_store.load_session(
            session.session_id
        ).tool_calls] == [True, True]
    finally:
        await loop.aclose()


@pytest.mark.asyncio
async def test_batch_read_preserves_numbered_ranges_and_file_hashes(
    guard: SafetyGuard, project_root: Path,
) -> None:
    (project_root / "left.py").write_text("alpha\nbeta\ngamma\n")
    (project_root / "right.py").write_text("one\ntwo\nthree\n")
    tool = ReadFilesTool(guard)
    result = await tool.run(files=[
        {"file_path": "left.py", "start_line": 2, "end_line": 3},
        {"file_path": "right.py", "start_line": 1, "end_line": 2},
    ])
    assert result.success and not result.truncated
    assert "[1/2] left.py" in result.output
    assert "2: beta" in result.output
    assert "3: gamma" in result.output
    assert "[2/2] right.py" in result.output
    assert "1: one" in result.output
    assert "2: two" in result.output
    assert result.output.count("SHA-256") == 2 or result.output.count("sha256") == 2
    assert tool.execution_contract.parallel_safe


@pytest.mark.asyncio
async def test_batch_read_keeps_normal_per_file_limits_and_truncation(
    guard: SafetyGuard, project_root: Path,
) -> None:
    (project_root / "first.py").write_text("abcdefghij\nmore\n")
    (project_root / "second.py").write_text("tail\n")
    result = await ReadFilesTool(guard).run(files=[
        {"file_path": "first.py", "max_chars": 3},
        {"file_path": "second.py", "max_chars": 10},
    ])
    assert result.success
    assert result.truncated
    assert "next_start_line" in result.output
    assert "[2/2] second.py" in result.output
    assert "1: tail" in result.output


@pytest.mark.asyncio
async def test_budgeted_batch_read_preserves_ordered_ranges_and_full_fit(
    guard: SafetyGuard,
    project_root: Path,
) -> None:
    (project_root / "implementation.py").write_text(
        "".join(f"implementation_value_{line:03} = {line}\n" for line in range(1, 251)),
        encoding="utf-8",
    )
    (project_root / "caller.py").write_text(
        "from implementation import implementation_value_001\n"
        "print(implementation_value_001)\n",
        encoding="utf-8",
    )
    (project_root / "test_case.py").write_text(
        "def test_implementation():\n    assert True\n",
        encoding="utf-8",
    )
    tool = ReadFilesTool(guard)

    def result_bytes(result: ToolResult) -> int:
        return len(
            json.dumps(
                result.model_dump(mode="python"),
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                default=str,
            ).encode("utf-8")
        )

    def section(output: str, index: int, path: str) -> str:
        label = f"[{index}/3] {path}\n"
        start = output.index(label) + len(label)
        next_label = output.find("\n\n[", start)
        return output[start:] if next_label < 0 else output[start:next_label]

    requests = [
        {"file_path": "implementation.py", "max_chars": 4_096},
        {"file_path": "caller.py", "max_chars": 512},
        {"file_path": "test_case.py", "max_chars": 512},
    ]
    full = await tool.run(files=requests)
    floor = await tool.run(files=[{**request, "max_chars": 1} for request in requests])
    budget_cap = (result_bytes(full) + result_bytes(floor)) // 2
    budget = ToolOutputBudget(
        accepts=lambda result: result_bytes(result) <= budget_cap,
        can_dispatch=True,
    )
    with tool.output_budget_context(budget):
        bounded = await tool.run(files=requests)

    assert budget.accepts(bounded), result_bytes(bounded)
    assert bounded.success
    assert bounded.truncated
    assert result_bytes(bounded) <= budget_cap
    assert (
        bounded.output.index("[1/3] implementation.py")
        < bounded.output.index("[2/3] caller.py")
        < bounded.output.index("[3/3] test_case.py")
    )
    assert (
        len(re.findall(r"(?m)^\d+: ", section(bounded.output, 1, "implementation.py")))
        >= 10
    )
    assert "next_start_line=" in section(bounded.output, 1, "implementation.py")
    assert "1: from implementation import implementation_value_001" in section(
        bounded.output, 2, "caller.py"
    )
    assert "2: print(implementation_value_001)" in section(
        bounded.output, 2, "caller.py"
    )
    assert "1: def test_implementation():" in section(bounded.output, 3, "test_case.py")
    assert "2:     assert True" in section(bounded.output, 3, "test_case.py")
    assert "omitted" not in bounded.output.lower()
    assert bounded.output.count("sha256=") == 3

    full_budget = ToolOutputBudget(
        accepts=lambda result: result_bytes(result) <= result_bytes(full),
        can_dispatch=True,
    )
    with tool.output_budget_context(full_budget):
        full_fit = await tool.run(files=requests)
    assert full_fit.model_dump() == full.model_dump()

    reordered = [requests[1], requests[0], requests[2]]
    reordered_full = await tool.run(files=reordered)
    reordered_floor = await tool.run(
        files=[{**request, "max_chars": 1} for request in reordered]
    )
    reordered_cap = (result_bytes(reordered_full) + result_bytes(reordered_floor)) // 2
    reordered_budget = ToolOutputBudget(
        accepts=lambda result: result_bytes(result) <= reordered_cap,
        can_dispatch=True,
    )
    with tool.output_budget_context(reordered_budget):
        reordered_result = await tool.run(files=reordered)
    assert reordered_budget.accepts(reordered_result), result_bytes(reordered_result)
    assert reordered_result.success
    assert (
        reordered_result.output.index("[1/3] caller.py")
        < reordered_result.output.index("[2/3] implementation.py")
        < reordered_result.output.index("[3/3] test_case.py")
    )
    assert "next_start_line=" in section(
        reordered_result.output, 2, "implementation.py"
    )
    assert "1: from implementation import implementation_value_001" in section(
        reordered_result.output, 1, "caller.py"
    )
    assert "1: implementation_value_001 = 1" in section(
        reordered_result.output, 2, "implementation.py"
    )
    assert "1: def test_implementation():" in section(
        reordered_result.output, 3, "test_case.py"
    )


@pytest.mark.asyncio
async def test_budgeted_batch_read_preserves_partial_unicode_continuation(
    guard: SafetyGuard,
    project_root: Path,
) -> None:
    long_line = 'value = "' + "漢😀" * 4_000 + '"'
    (project_root / "unicode.py").write_text(
        "preamble = 0\n" + long_line + "\nignored = True\n",
        encoding="utf-8",
    )
    (project_root / "caller.py").write_text("first\ncaller_tail\n", encoding="utf-8")
    (project_root / "test_case.py").write_text("first\nassert True\n", encoding="utf-8")
    tool = ReadFilesTool(guard)
    requests = [
        {
            "file_path": "unicode.py",
            "start_line": 2,
            "end_line": 2,
            "start_column": 9,
            "max_chars": 4_096,
        },
        {
            "file_path": "caller.py",
            "start_line": 2,
            "end_line": 2,
            "max_chars": 512,
        },
        {
            "file_path": "test_case.py",
            "start_line": 2,
            "end_line": 2,
            "max_chars": 512,
        },
    ]

    def result_bytes(result: ToolResult) -> int:
        return len(result.model_dump_json().encode("utf-8"))

    full = await tool.run(files=requests)
    floor = await tool.run(files=[{**request, "max_chars": 1} for request in requests])
    budget_cap = (result_bytes(full) + result_bytes(floor)) // 2
    budget = ToolOutputBudget(
        accepts=lambda result: result_bytes(result) <= budget_cap,
        can_dispatch=True,
    )
    with tool.output_budget_context(budget):
        result = await tool.run(files=requests)

    assert budget.accepts(result), result_bytes(result)
    assert result.success
    assert "2 [column 9]: " in result.output
    continuation = re.search(
        r"next_start_line=(\d+); next_start_column=(\d+)", result.output
    )
    assert continuation is not None
    assert continuation.group(1) == "2"
    assert int(continuation.group(2)) < 9 + 4_096
    excerpt = re.search(r"2 \[column 9\]: (.*)", result.output)
    assert excerpt is not None
    assert int(continuation.group(2)) == 9 + len(excerpt.group(1))
    assert "2: caller_tail" in result.output
    assert "2: assert True" in result.output


@pytest.mark.asyncio
async def test_budgeted_batch_read_reports_when_ranges_cannot_fit(
    guard: SafetyGuard,
    project_root: Path,
) -> None:
    for name in ("first.py", "second.py", "third.py"):
        (project_root / name).write_text(
            "".join(f"value_{line:03} = {line}\n" for line in range(120)),
            encoding="utf-8",
        )
    tool = ReadFilesTool(guard)
    requests = [
        {"file_path": f"{name}.py", "max_chars": 512}
        for name in ("first", "second", "third")
    ]

    def result_bytes(result: ToolResult) -> int:
        return len(
            json.dumps(
                result.model_dump(mode="python"),
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                default=str,
            ).encode("utf-8")
        )

    full = await tool.run(files=requests)
    floor = await tool.run(files=[{**request, "max_chars": 1} for request in requests])
    budget_cap = min(result_bytes(full), result_bytes(floor)) // 2
    budget = ToolOutputBudget(
        accepts=lambda result: result_bytes(result) <= budget_cap,
        can_dispatch=True,
    )
    with tool.output_budget_context(budget):
        bounded = await tool.run(files=requests)

    assert budget.accepts(bounded)
    assert not bounded.success
    assert bounded.truncated
    assert "context budget" in (bounded.output + " " + (bounded.error or "")).lower()
    assert "omitted" in bounded.output.lower()
    assert not all(
        f"[{index}/3] {name}.py" in bounded.output
        for index, name in enumerate(("first", "second", "third"), 1)
    )


@pytest.mark.asyncio
async def test_budgeted_batch_read_keeps_useful_prefix_when_all_cannot_fit(
    guard: SafetyGuard, project_root: Path,
) -> None:
    names = ("definition", "consumer", "verification", "config")
    for name in names:
        (project_root / f"{name}.py").write_text(
            "FIRST_SENTINEL = 123\n" + "data = 42\n" * 500
            if name == "definition" else f"{name.upper()}_SENTINEL = 7\n",
            encoding="utf-8",
        )
    tool = ReadFilesTool(guard)
    files = [
        {"file_path": f"{name}.py", "max_chars": 4096 if name == "definition" else 512}
        for name in names
    ]
    budget = ToolOutputBudget(
        accepts=lambda result: len(result.model_dump_json().encode("utf-8")) <= 1100,
        can_dispatch=True,
    )
    with tool.output_budget_context(budget):
        result = await tool.run(files=files)
    assert budget.accepts(result)
    assert not result.success and result.truncated
    assert "FIRST_SENTINEL" in result.output
    assert "omitted" in result.output and "sha256=" in result.output


@pytest.mark.asyncio
async def test_budgeted_batch_read_preserves_ranges_under_render_cap(
    guard: SafetyGuard, project_root: Path,
) -> None:
    for index in range(4):
        (project_root / f"module_{index}.py").write_text(
            f"MARKER_{index} = 1\n" + "0123456789\n" * 800, encoding="utf-8"
        )
    tool = ReadFilesTool(guard)
    files = [{"file_path": f"module_{i}.py", "max_chars": 4096} for i in range(4)]
    full = await tool.run(files=files)
    assert not full.success and "render limit" in (full.error or "")
    budget = ToolOutputBudget(
        accepts=lambda result: len(result.model_dump_json().encode("utf-8")) <= 60_000,
        can_dispatch=True,
    )
    with tool.output_budget_context(budget):
        result = await tool.run(files=files)
    assert result.success and result.truncated
    assert len(result.output) <= MAX_BATCH_READ_RENDER_CHARS
    assert all(f"MARKER_{i} = 1" in result.output for i in range(4))
    assert budget.accepts(result)


@pytest.mark.asyncio
async def test_batch_read_isolated_failure_never_leaks_out_of_workspace(
    guard: SafetyGuard, project_root: Path,
) -> None:
    outside = project_root.parent / "outside-private-token.txt"
    outside.write_text("UNSAFE_SECRET_DO_NOT_DISCLOSE")
    (project_root / "safe.py").write_text("safe = True\n")
    (project_root / "alias.py").symlink_to(outside)
    result = await ReadFilesTool(guard).run(files=[
        {"file_path": "safe.py"},
        {"file_path": "alias.py"},
        {"file_path": "../outside-private-token.txt"},
    ])
    assert not result.success
    assert "1: safe = True" in result.output
    assert "2 of 3 reads failed" in result.error
    assert "UNSAFE_SECRET_DO_NOT_DISCLOSE" not in result.output
    assert "UNSAFE_SECRET_DO_NOT_DISCLOSE" not in result.error


@pytest.mark.asyncio
async def test_batch_read_rejects_stale_hash_without_suppressing_other_reads(
    guard: SafetyGuard, project_root: Path,
) -> None:
    (project_root / "stale.py").write_text("changed\n")
    (project_root / "current.py").write_text("current\n")
    result = await ReadFilesTool(guard).run(files=[
        {"file_path": "stale.py", "expected_sha256": "0" * 64},
        {"file_path": "current.py"},
    ])
    assert not result.success
    assert "1 of 2 reads failed" in result.error
    assert "[2/2] current.py" in result.output
    assert "1: current" in result.output


@pytest.mark.asyncio
async def test_batch_read_rejects_overlarge_sum_without_reading_files(
    guard: SafetyGuard, project_root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ash.tools.filesystem as filesystem_module

    tool = ReadFilesTool(guard)

    def unexpected_read(*_args: object, **_kwargs: object) -> tuple[Path, bytes]:
        raise AssertionError("over-budget batches must not read any files")

    for index in range(3):
        (project_root / f"existing-{index}.py").write_text("value = 1\n", encoding="utf-8")
    monkeypatch.setattr(filesystem_module, "read_scoped_bytes", unexpected_read)
    result = await tool.run(files=[
        {"file_path": f"existing-{index}.py", "max_chars": 8_192}
        for index in range(3)
    ])
    assert not result.success
    assert "exceed 16384" in result.error


@pytest.mark.asyncio
async def test_batch_read_count_and_per_entry_limits_are_schema_enforced(
    guard: SafetyGuard,
) -> None:
    from pydantic import ValidationError

    tool = ReadFilesTool(guard)
    with pytest.raises(ValidationError):
        await tool.run(files=[{"file_path": "x"}] * 5)
    with pytest.raises(ValidationError):
        await tool.run(files=[{"file_path": "x", "max_chars": 8_193}])
    with pytest.raises(ValidationError):
        await tool.run(files=[])


@pytest.mark.asyncio
async def test_batch_read_output_overrun_fails_closed(
    guard: SafetyGuard, project_root: Path,
) -> None:
    for index in range(4):
        (project_root / f"large_{index}.py").write_text(
            ("0123456789\n" * 800),
            encoding="utf-8",
        )
    tool = ReadFilesTool(guard)
    result = await tool.run(files=[
        {"file_path": f"large_{index}.py", "max_chars": 4_096}
        for index in range(4)
    ])
    assert not result.success
    assert result.truncated
    assert len(result.output) <= MAX_BATCH_READ_RENDER_CHARS + 100
    assert "omitted" in result.output
    assert "render limit" in result.error


@pytest.fixture
def project_root(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    return root


@pytest.fixture
def guard(project_root: Path) -> SafetyGuard:
    return SafetyGuard(project_root)


def test_run_command_schema_rejects_oversized_command_and_cwd() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        RunCommandArgs(command_line="x" * (MAX_COMMAND_INPUT_CHARS + 1))
    with pytest.raises(ValidationError):
        RunCommandArgs(command_line="echo ok", cwd="x" * (MAX_COMMAND_CWD_CHARS + 1))
    with pytest.raises(ValidationError):
        RunCommandArgs(
            command_line="echo ok",
            timeout_seconds=MAX_COMMAND_TIMEOUT_SECONDS + 1,
        )


def test_run_command_model_schema_explains_workspace_cwd_and_exact_permissions(
    guard: SafetyGuard,
) -> None:
    tool = RunCommandTool(guard)
    schema = tool.json_schema()
    assert "project" in tool.description.lower()
    assert "project" in schema["properties"]["cwd"]["description"].lower()
    assert "cd" in schema["properties"]["command_line"]["description"]
    assert "exact" in schema["properties"]["command_line"]["description"]


def test_edit_tool_schemas_distinguish_old_new_content_and_existing_files(
    guard: SafetyGuard,
) -> None:
    """The model receives edit semantics before choosing an unsafe no-op."""
    write_tool = WriteFileTool(guard)
    write = write_tool.json_schema()["properties"]
    assert "existing" in write_tool.description.lower()
    assert "overwrite" in write_tool.description.lower()
    assert write["overwrite"]["default"] is False
    assert "existing" in write["overwrite"]["description"].lower()
    assert "true" in write["overwrite"]["description"]

    replace_tool = ReplaceFileContentTool(guard)
    replace = replace_tool.json_schema()["properties"]
    assert "old" in replace_tool.description.lower()
    assert "new" in replace_tool.description.lower()
    assert "old" in replace["target_content"]["description"].lower()
    assert "new" in replace["replacement_content"]["description"].lower()
    assert "line" in replace["replacement_content"]["description"].lower()
    assert "prefer omitting both line bounds" in replace_tool.description.lower()
    assert "never relocate" in replace_tool.description.lower()
    assert "previous edits shift line numbers" in replace["start_line"]["description"]


def test_provider_tool_schema_elides_generated_titles_but_preserves_fields(
    guard: SafetyGuard,
) -> None:
    class NamedArgs(BaseModel):
        title: str = Field(..., min_length=1)
        count: int = Field(1, ge=1)

    class NamedTool(BaseTool):
        name = "named"
        description = "Name a result."
        args_schema = NamedArgs

        async def run(self, **kwargs: object) -> ToolResult:
            return ToolResult(success=True, output=str(kwargs))

    original = NamedArgs.model_json_schema()
    schema = NamedTool(guard).json_schema()
    assert "title" in original["properties"]["title"]
    assert "title" not in schema
    assert "title" in schema["properties"]
    assert "title" not in schema["properties"]["title"]
    assert "title" not in schema["properties"]["count"]
    assert schema["properties"]["title"]["minLength"] == 1
    assert schema["properties"]["count"]["minimum"] == 1
    assert schema["required"] == ["title"]


def test_tool_result_structured_metadata_is_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ash.tools.base as base_module

    with pytest.raises(ValueError, match="at most 256 items"):
        ToolResult(success=True, output="ok", diagnostics=[{}] * 257)

    monkeypatch.setattr(base_module, "MAX_TOOL_RESULT_STRUCTURED_BYTES", 128)
    with pytest.raises(ValueError, match="structured metadata exceeds 128"):
        ToolResult(
            success=True,
            output="ok",
            citations=[{"url": "https://example.com/" + "x" * 256}],
        )

    monkeypatch.setattr(base_module, "MAX_TOOL_RESULT_IMAGE_DATA_BYTES", 8)
    with pytest.raises(ValueError, match="image data exceeds 8"):
        ToolResult(
            success=True,
            output="ok",
            image_blocks=[
                {"type": "image", "media_type": "image/png", "data": "123456789"}
            ],
        )

    monkeypatch.setattr(base_module, "MAX_TOOL_RESULT_TEXT_BYTES", 8)
    with pytest.raises(ValueError, match="tool-result text exceeds 8"):
        ToolResult(success=True, output="123456789")

    with pytest.raises(ValueError, match="structured metadata must be serializable"):
        ToolResult(
            success=True,
            output="ok",
            diagnostics=[{"value": object()}],
        )

    with pytest.raises(ValueError, match="structured metadata must be serializable"):
        ToolResult(
            success=True,
            output="ok",
            diagnostics=[{"value": float("nan")}],
        )


@pytest.mark.asyncio
async def test_read_file_returns_numbered_line_slice(
    project_root: Path,
    guard: SafetyGuard,
) -> None:
    target = project_root / "notes.txt"
    target.write_text("one\ntwo\nthree\n", encoding="utf-8")

    result = await ReadFileTool(guard).run(
        file_path="notes.txt",
        start_line=2,
        end_line=3,
    )

    assert result.success is True
    digest = hashlib.sha256("one\ntwo\nthree\n".encode("utf-8")).hexdigest()
    assert result.output == (
        f"[read_file metadata: path={target}; sha256={digest}; encoding=utf-8; "
        "total_file_lines=3]\n"
        "2: two\n3: three"
    )
    assert result.error is None
    assert result.truncated is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "embedded_separator",
    ["\x85", "\u2028", "\u2029", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e"],
    ids=[
        "unicode-nel", "unicode-line", "unicode-paragraph", "vertical-tab",
        "form-feed", "file-separator", "group-separator", "record-separator",
    ],
)
async def test_read_search_and_bounded_edit_agree_on_physical_source_lines(
    project_root: Path, guard: SafetyGuard, embedded_separator: str,
) -> None:
    """Valid source strings must not turn into phantom editor line numbers."""
    from ash.tools.search import SearchTextTool

    original = f'label = "a{embedded_separator}b"\nanswer = 1\n'
    compile(original, "module.py", "exec")
    target = project_root / "module.py"
    target.write_text(original, encoding="utf-8")
    search = await SearchTextTool(guard).run(
        pattern="answer = 1", fixed_strings=True, directory_path="module.py"
    )
    read = await ReadFileTool(guard).run(file_path="module.py")
    assert search.success and search.output == "module.py:2:answer = 1"
    assert read.success and "total_file_lines=2" in read.output
    assert f'1: label = "a{embedded_separator}b"\n2: answer = 1' in read.output

    changed = await ReplaceFileContentTool(guard).run(
        file_path="module.py", start_line=2, end_line=2,
        target_content="answer = 1", replacement_content="answer = 2",
    )
    assert changed.success, changed.error
    assert target.read_text(encoding="utf-8") == original.replace("answer = 1", "answer = 2")
    compile(target.read_text(encoding="utf-8"), "module.py", "exec")


@pytest.mark.asyncio
async def test_multi_range_edits_and_unique_block_respect_physical_lines(
    project_root: Path, guard: SafetyGuard,
) -> None:
    target = project_root / "mixed.txt"
    original = "header = 'alpha\u2028beta'\r\nfirst = 1\nsecond = 2\rthird = 3\r\n"
    target.write_bytes(original.encode("utf-8"))
    read = await ReadFileTool(guard).run(file_path="mixed.txt")
    assert read.success and "total_file_lines=4" in read.output
    assert "2: first = 1\n3: second = 2\n4: third = 3" in read.output

    batch = await ReplaceFileEditsTool(guard).run(
        file_path="mixed.txt", edits=[
            {"start_line": 2, "end_line": 2, "target_content": "first = 1",
             "replacement_content": "first = 10"},
            {"start_line": 4, "end_line": 4, "target_content": "third = 3",
             "replacement_content": "third = 30"},
        ],
    )
    assert batch.success, batch.error
    assert target.read_bytes() == original.replace(
        "first = 1", "first = 10"
    ).replace("third = 3", "third = 30").encode("utf-8")

    unique = await ReplaceFileContentTool(guard).run(
        file_path="mixed.txt",
        target_content="header = 'alpha\u2028beta'",
        replacement_content="header = 'gamma\u2028delta'",
    )
    assert unique.success, unique.error
    assert target.read_bytes().startswith("header = 'gamma\u2028delta'\r\n".encode())


@pytest.mark.asyncio
@pytest.mark.parametrize("start_line", [4, 100])
async def test_read_file_rejects_stale_start_line_after_end_of_file(
    project_root: Path, guard: SafetyGuard, start_line: int,
) -> None:
    (project_root / "short.py").write_text("one\ntwo\nthree\n", encoding="utf-8")

    result = await ReadFileTool(guard).run(
        file_path="short.py", start_line=start_line,
    )

    assert not result.success
    assert not result.output
    assert f"start_line {start_line}" in (result.error or "")
    assert "3 lines" in (result.error or "")


@pytest.mark.asyncio
async def test_read_file_empty_source_stays_readable_but_invalid_column_refused(
    project_root: Path, guard: SafetyGuard,
) -> None:
    (project_root / "empty.py").write_bytes(b"")
    tool = ReadFileTool(guard)

    empty = await tool.run(file_path="empty.py")
    bad_line = await tool.run(file_path="empty.py", start_line=2)
    bad_column = await tool.run(file_path="empty.py", start_column=2)

    assert empty.success and "total_file_lines=0" in empty.output
    assert not bad_line.success and "start_line 2" in (bad_line.error or "")
    assert not bad_column.success and "start_column" in (bad_column.error or "")


@pytest.mark.asyncio
async def test_batch_read_reports_stale_range_without_hiding_other_source(
    project_root: Path, guard: SafetyGuard,
) -> None:
    (project_root / "old.py").write_text("one\n")
    (project_root / "current.py").write_text("current\n")
    result = await ReadFilesTool(guard).run(files=[
        {"file_path": "old.py", "start_line": 9},
        {"file_path": "current.py"},
    ])

    assert not result.success and "1 of 2 reads failed" in (result.error or "")
    assert "start_line 9" in result.output
    assert "[2/2] current.py" in result.output
    assert "1: current" in result.output


@pytest.mark.asyncio
async def test_default_read_budget_is_small_but_full_file_access_remains_explicit(
    project_root: Path, guard: SafetyGuard,
) -> None:
    # Large source reads are especially costly when an opaque provider state
    # prevents history compaction. Keep the normal inspection bounded without
    # removing the ability to inspect an exact larger range on demand.
    assert DEFAULT_MAX_READ_CHARS == 4_096
    content = "# " + "x" * 20_000
    path = project_root / "module.py"
    path.write_text(content + "\n")
    reader = ReadFileTool(guard)

    first = await reader.run(file_path="module.py")
    assert first.success and first.truncated
    assert "source_chars_limit=4096" in first.output
    assert "next_start_line=1; next_start_column=4097" in first.output
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    assert f"sha256={digest}" in first.output

    # An explicit larger read is not silently reduced to the new default.
    explicit = await reader.run(file_path="module.py", max_chars=32_768)
    assert explicit.success and not explicit.truncated
    assert f"1: {content}" in explicit.output
    assert f"sha256={digest}" in explicit.output

    # Exact cursor pagination reconstructs content without losing characters.
    second = await reader.run(
        file_path="module.py", start_line=1, end_line=1,
        start_column=4_097, max_chars=32_768, expected_sha256=digest,
    )
    assert second.success and not second.truncated
    assert content[4_096:] in second.output


@pytest.mark.asyncio
async def test_read_file_policy_denial_is_a_completed_refusal(
    project_root: Path, guard: SafetyGuard
) -> None:
    outside = project_root.parent / "outside-marker.txt"
    outside.write_text("private marker\n", encoding="utf-8")

    result = await ReadFileTool(guard).run(file_path="../outside-marker.txt")

    assert result.success is False
    assert result.outcome is ToolExecutionOutcome.COMPLETED
    assert "outside project scope" in (result.error or "")
    assert outside.read_text(encoding="utf-8") == "private marker\n"


@pytest.mark.asyncio
async def test_read_file_blocks_binary_null_byte(
    project_root: Path,
    guard: SafetyGuard,
) -> None:
    target = project_root / "image.bin"
    target.write_bytes(b"ASH\x00binary")

    result = await ReadFileTool(guard).run(file_path="image.bin")

    assert result.success is False
    assert result.error == BINARY_FILE_ERROR


@pytest.mark.asyncio
async def test_read_file_rejects_oversized_text(
    project_root: Path,
    guard: SafetyGuard,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("ash.tools.filesystem.MAX_TEXT_FILE_BYTES", 4)
    (project_root / "large.txt").write_bytes(b"12345")

    result = await ReadFileTool(guard).run(file_path="large.txt")

    assert result.success is False
    assert result.error == "Error: file exceeds 4 bytes"


@pytest.mark.asyncio
async def test_read_file_scope_refusal_guides_relative_path_without_rewriting(
    project_root: Path, guard: SafetyGuard
) -> None:
    target = project_root / "billing" / "tax.py"
    target.parent.mkdir()
    target.write_text("SAFE\n", encoding="utf-8")

    result = await ReadFileTool(guard).run(file_path="/workspace/billing/tax.py")

    assert result.success is False
    assert "outside project scope" in (result.error or "")
    assert "project-relative" in (result.error or "")
    assert "/workspace/billing/tax.py" in (result.error or "")
    assert "SAFE" not in result.output
    assert (await ReadFileTool(guard).run(file_path="billing/tax.py")).success is True


@pytest.mark.asyncio
async def test_write_file_rejects_oversized_text(
    project_root: Path,
    guard: SafetyGuard,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("ash.tools.filesystem.MAX_TEXT_FILE_BYTES", 4)

    result = await WriteFileTool(guard).run(file_path="large.txt", content="12345")

    assert result.success is False
    assert result.error == "Error: content exceeds 4 bytes"
    assert not (project_root / "large.txt").exists()


@pytest.mark.asyncio
async def test_replace_file_rejects_oversized_text_without_mutating(
    project_root: Path,
    guard: SafetyGuard,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("ash.tools.filesystem.MAX_TEXT_FILE_BYTES", 4)
    target = project_root / "large.txt"
    target.write_bytes(b"12345")

    result = await ReplaceFileContentTool(guard).run(
        file_path="large.txt",
        start_line=1,
        end_line=1,
        target_content="12345",
        replacement_content="small",
    )

    assert result.success is False
    assert result.error == "Error: file exceeds 4 bytes"
    assert target.read_bytes() == b"12345"


@pytest.mark.asyncio
async def test_read_file_truncation_reports_follow_up_range(
    project_root: Path,
    guard: SafetyGuard,
) -> None:
    target = project_root / "large.txt"
    target.write_text(
        "\n".join(f"line {index}" for index in range(1, 806)) + "\n",
        encoding="utf-8",
    )

    result = await ReadFileTool(guard).run(
        file_path="large.txt", max_chars=16_384,
    )

    assert result.success is True
    assert result.truncated is True
    assert "[read_file metadata:" in result.output
    assert "800: line 800" in result.output
    assert "801: line 801" not in result.output
    assert (
        "[read_file truncated: requested_lines=1-805; returned_lines=1-800; "
        "total_file_lines=805; omitted_lines=5; next_start_line=801]" in result.output
    )


@pytest.mark.asyncio
async def test_read_file_paginates_a_single_long_code_line_without_losing_text(
    project_root: Path,
    guard: SafetyGuard,
) -> None:
    line = "const payload = '" + "a" * 75000 + "';"
    (project_root / "bundle.js").write_text(line + "\n", encoding="utf-8")
    reader = ReadFileTool(guard)

    first = await reader.run(file_path="bundle.js")
    assert first.success and first.truncated
    assert len(first.output) < 10_000
    assert (
        f"next_start_line=1; next_start_column={DEFAULT_MAX_READ_CHARS + 1}"
        in first.output
    )
    assert 1_000 < first.token_count < 3_000

    parts: list[str] = []
    column = 1
    for _ in range(8):
        result = await reader.run(
            file_path="bundle.js", start_line=1, end_line=1,
            start_column=column, max_chars=20_000,
        )
        assert result.success
        rendered = next(
            re.fullmatch(r"1(?: \[column \d+\])?: (.*)", item)
            for item in result.output.splitlines()
            if re.fullmatch(r"1(?: \[column \d+\])?: (.*)", item)
        )
        # Column continuation labels do not become part of the source text.
        parts.append(rendered[1])
        if not result.truncated:
            break
        cursor = re.search(r"next_start_line=(\d+); next_start_column=(\d+)", result.output)
        assert cursor is not None
        assert int(cursor[1]) == 1
        assert int(cursor[2]) > column
        column = int(cursor[2])
    assert "".join(parts) == line


@pytest.mark.asyncio
async def test_read_file_paginates_many_large_lines_and_can_resume_exactly(
    project_root: Path,
    guard: SafetyGuard,
) -> None:
    lines = [f"line_{index:04d}:" + "z" * 300 for index in range(1, 151)]
    (project_root / "big.py").write_text("\n".join(lines) + "\n", encoding="utf-8")
    reader = ReadFileTool(guard)
    first = await reader.run(file_path="big.py", max_chars=1000)
    assert first.success and first.truncated
    cursor = re.search(r"next_start_line=(\d+); next_start_column=(\d+)", first.output)
    assert cursor is not None
    next_line, next_column = int(cursor[1]), int(cursor[2])
    assert next_line <= 4
    resumed = await reader.run(
        file_path="big.py", start_line=next_line, start_column=next_column,
        max_chars=1000,
    )
    assert resumed.success
    assert f"{next_line}" in resumed.output
    assert len(resumed.output) < 1400


@pytest.mark.asyncio
async def test_read_file_rejects_invalid_continuation_column(
    project_root: Path,
    guard: SafetyGuard,
) -> None:
    (project_root / "short.txt").write_text("short\n")
    result = await ReadFileTool(guard).run(
        file_path="short.txt", start_column=100,
    )
    assert result.success is False
    assert "start_column" in (result.error or "")


@pytest.mark.asyncio
async def test_read_file_continuation_refuses_changed_file(
    project_root: Path,
    guard: SafetyGuard,
) -> None:
    target = project_root / "concurrent.py"
    target.write_text("# " + "x" * 40_000 + "\n", encoding="utf-8")
    reader = ReadFileTool(guard)
    first = await reader.run(file_path="concurrent.py")
    assert first.success and first.truncated
    original_digest = hashlib.sha256(target.read_bytes()).hexdigest()
    assert f"sha256={original_digest}" in first.output

    target.write_text("# " + "y" * 40_000 + "\n", encoding="utf-8")
    stale = await reader.run(
        file_path="concurrent.py", start_column=32_769,
        expected_sha256=original_digest,
    )
    assert stale.success is False
    assert stale.output == ""
    assert "File changed since it was read" in (stale.error or "")

    fresh = await reader.run(
        file_path="concurrent.py", start_column=32_769,
        expected_sha256=hashlib.sha256(target.read_bytes()).hexdigest(),
    )
    assert fresh.success is True
    assert "[column 32769]" in fresh.output


@pytest.mark.asyncio
async def test_read_file_unicode_continuation_preserves_source_characters(
    project_root: Path,
    guard: SafetyGuard,
) -> None:
    text = "σ界🌱" * 100
    target = project_root / "unicode.txt"
    target.write_text(text + "\n", encoding="utf-16")
    reader = ReadFileTool(guard)
    first = await reader.run(file_path="unicode.txt", max_chars=17)
    assert first.success and first.truncated
    assert "encoding=utf-16-le" in first.output
    assert "1: " + text[:17] in first.output
    second = await reader.run(
        file_path="unicode.txt", start_line=1, end_line=1,
        start_column=18, max_chars=19,
        expected_sha256=hashlib.sha256(target.read_bytes()).hexdigest(),
    )
    assert second.success and second.truncated
    assert "1 [column 18]: " + text[17:36] in second.output
    assert "next_start_line=1; next_start_column=37" in second.output


@pytest.mark.asyncio
async def test_read_file_exact_character_budget_does_not_fake_truncation(
    project_root: Path,
    guard: SafetyGuard,
) -> None:
    (project_root / "equal.txt").write_text("abcd\n")
    reader = ReadFileTool(guard)
    exact = await reader.run(file_path="equal.txt", max_chars=4)
    assert exact.success and not exact.truncated
    (project_root / "equal.txt").write_text("abcd\nmore\n")
    next_line = await reader.run(file_path="equal.txt", max_chars=4)
    assert next_line.success and next_line.truncated
    assert "next_start_line=2; next_start_column=1" in next_line.output


def test_tool_output_token_estimate_counts_dense_code_and_unicode() -> None:
    from ash.context.tokens import OpenAITokenCounter

    for output in ("x" * 90_000, "界" * 12_000, "print(1)\n" * 20_000):
        count = count_output_tokens(output)
        assert count >= len(output.encode("utf-8")) // 4
        assert count == OpenAITokenCounter("test").count(output)
    assert count_output_tokens("") == 0


@pytest.mark.asyncio
async def test_run_command_extracts_bounded_structured_diagnostics(
    project_root: Path,
    guard: SafetyGuard,
) -> None:
    command = (
        "printf '%s\\n' "
        "'src/app.py:12:5: error: expected expression' "
        "'src/app.py:20: [E501] line too long' "
        "'FAILED tests/unit/test_app.py::test_app - AssertionError'"
    )

    result = await RunCommandTool(guard).run(command_line=command)

    paths = [diagnostic["path"] for diagnostic in result.diagnostics]
    assert result.success is True
    assert len(result.diagnostics) == 3
    assert "src/app.py" in paths
    assert any(diagnostic["code"] == "E501" for diagnostic in result.diagnostics)
    assert any(
        diagnostic["symbol"] == "test_app"
        and diagnostic["path"] == "tests/unit/test_app.py"
        for diagnostic in result.diagnostics
    )


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        (
            "F401 [*] `os` imported but unused\n"
            " --> src/app.py:1:8\n"
            "F821 Undefined name `missing`\n"
            " --> src/app.py:4:12\n",
            [
                ("src/app.py", 1, 8, "F401", "error"),
                ("src/app.py", 4, 12, "F821", "error"),
            ],
        ),
        (
            "src/app.py:1:8: F401 `os` imported but unused\n",
            [("src/app.py", 1, 8, "F401", "error")],
        ),
        (
            "src/main.go:2:27: cannot use string as int\n",
            [("src/main.go", 2, 27, None, "error")],
        ),
        (
            "error[E0308]: mismatched types\n"
            " --> src/main.rs:1:26\n",
            [("src/main.rs", 1, 26, "E0308", "error")],
        ),
        (
            "src/app.py:8: error: Incompatible types [assignment]\n"
            "src/app.py:10: warning: Check this call\n"
            "FAILED tests/unit/test_app.py::test_bad - AssertionError\n",
            [
                ("src/app.py", 8, None, None, "error"),
                ("src/app.py", 10, None, None, "warning"),
                ("tests/unit/test_app.py", None, None, None, "error"),
            ],
        ),
    ],
)
def test_command_diagnostics_recognize_coding_tool_output(
    output: str, expected: list[tuple[str, int | None, int | None, str | None, str]]
) -> None:
    diagnostics = extract_diagnostics(output, "")
    assert [
        (
            item["path"],
            item["line"],
            item["column"],
            item["code"],
            item["severity"],
        )
        for item in diagnostics
    ] == expected


def test_pytest_short_traceback_retains_failing_location_and_assertion() -> None:
    output = (
        "F                                                                        [100%]\n"
        "=================================== FAILURES ===================================\n"
        "________________________________ test_discount _________________________________\n"
        "test_invoice.py:5: in test_discount\n"
        "    assert compute_total() == 9\n"
        "E   assert 10 == 9\n"
        "E    +  where 10 = compute_total()\n"
        "=========================== short test summary info ============================\n"
        "FAILED test_invoice.py::test_discount - assert 10 == 9\n"
        "1 failed in 0.09s\n"
    )

    diagnostics = extract_diagnostics(output, "")

    assert any(
        item["path"] == "test_invoice.py"
        and item["line"] == 5
        and item["symbol"] == "test_discount"
        and item["severity"] == "error"
        and "assert 10 == 9" in item["message"]
        for item in diagnostics
    )
    assert any(
        item["path"] == "test_invoice.py"
        and item["symbol"] == "test_discount"
        for item in diagnostics
    )
    assert extract_diagnostic_summary(output, "") == {"pytest_failed": 1}


def test_pytest_traceback_exposes_related_source_and_collect_error_locations() -> None:
    output = (
        "============================= ERRORS =============================\n"
        "________________ ERROR collecting tests/test_shipping.py ________________\n"
        "tests/test_shipping.py:2: in <module>\n"
        "    from package.shipping import compute\n"
        "src/package/shipping.py:17: in <module>\n"
        "    raise ValueError('invalid configuration')\n"
        "E   ValueError: invalid configuration\n"
        "=========================== short test summary info ============================\n"
        "ERROR tests/test_shipping.py - ValueError: invalid configuration\n"
        "1 error in 0.12s\n"
    )

    diagnostics = extract_diagnostics(output, "")

    assert any(
        item["path"] == "src/package/shipping.py"
        and item["line"] == 17
        and item["severity"] == "error"
        and item["code"] == "ValueError"
        and "ValueError" in item["message"]
        for item in diagnostics
    )
    assert any(
        item["path"] == "tests/test_shipping.py" and item["line"] == 2
        for item in diagnostics
    )
    assert any(
        item["path"] == "tests/test_shipping.py"
        and item["severity"] == "error"
        and "ValueError: invalid configuration" in item["message"]
        for item in diagnostics
    )


def test_pytest_traceback_parser_does_not_invent_failure_from_plain_file_log() -> None:
    output = (
        "test_invoice.py:5: in test_discount\n"
        "E   assert 10 == 9\n"
        "src/billing.py:12: ValueError: example only\n"
        "1 passed in 0.03s\n"
    )
    assert extract_diagnostics(output, "") == []


def test_python_traceback_diagnostic_points_to_innermost_failing_source() -> None:
    traceback_output = (
        "Traceback (most recent call last):\n"
        '  File "entry.py", line 4, in <module>\n'
        "    run()\n"
        '  File "src/billing.py", line 17, in run\n'
        "    return total / 0\n"
        "ZeroDivisionError: division by zero\n"
    )

    diagnostics = extract_diagnostics("", traceback_output)

    assert any(
        item["path"] == "src/billing.py"
        and item["line"] == 17
        and item["code"] == "ZeroDivisionError"
        and item["severity"] == "error"
        and "division by zero" in item["message"]
        for item in diagnostics
    )


def test_python_traceback_diagnostics_require_real_traceback_header() -> None:
    output = (
        'File "src/billing.py", line 17, in run\n'
        "ZeroDivisionError: division by zero\n"
        "1 passed in 0.04s\n"
    )
    assert extract_diagnostics(output, "") == []


def test_pytest_traceback_diagnostics_keep_the_existing_fifty_item_limit() -> None:
    output = (
        "============================ FAILURES ============================\n"
        + "".join(
            f"tests/test_case_{i}.py:{i + 1}: in test_case_{i}\n"
            f"E   assert {i} == -1\n"
            for i in range(100)
        )
        + "===================== short test summary info =====================\n"
    )
    diagnostics = extract_diagnostics(output, "")
    assert len(diagnostics) == 50
    assert diagnostics[0]["line"] == 1
    assert diagnostics[-1]["line"] == 50


@pytest.mark.asyncio
async def test_pytest_failure_locations_remain_redacted_in_full_tool_result(
    guard: SafetyGuard,
) -> None:
    from ash.sandbox import SANDBOX_TIER_BWRAP
    from ash.sandbox.manager import SandboxResult

    class FailedPytestSandbox:
        tier = SANDBOX_TIER_BWRAP

        async def run(self, *_args, **_kwargs) -> SandboxResult:
            return SandboxResult(
                exit_code=1,
                stdout=(
                    "================== FAILURES ==================\n"
                    "tests/test_config.py:8: in test_key\n"
                    "E   AssertionError: token=supersecretvalue\n"
                    "================== short test summary info ==================\n"
                    "FAILED tests/test_config.py::test_key - AssertionError\n"
                    "1 failed in 0.02s\n"
                ),
                stderr="",
                tier=SANDBOX_TIER_BWRAP,
                backend_name="fixture",
            )

    result = await RunCommandTool(
        guard, sandbox_manager=FailedPytestSandbox()
    ).run(command_line="echo test")

    assert result.success is False
    assert any(item["line"] == 8 for item in result.diagnostics)
    assert "supersecretvalue" not in result.model_dump_json()
    assert "[REDACTED]" in result.model_dump_json()


@pytest.mark.asyncio
@pytest.mark.parametrize("exit_code", [0, 1])
async def test_command_stderr_is_not_a_failure_when_exit_code_is_zero(
    tmp_path: Path, exit_code: int,
) -> None:
    script = (
        "import sys;"
        "print('check completed');"
        "print('nonfatal warning', file=sys.stderr);"
        f"sys.exit({exit_code})"
    )
    result = await RunCommandTool(SafetyGuard(tmp_path)).run(
        command_line=f"{shlex.quote(sys.executable)} -c {shlex.quote(script)}"
    )

    assert result.success is (exit_code == 0)
    assert result.exit_code == exit_code
    assert "check completed" in result.output
    if exit_code == 0:
        assert result.error is None
        assert "[stderr]" in result.output
        assert "nonfatal warning" in result.output
    else:
        assert "nonfatal warning" in (result.error or "")


@pytest.mark.asyncio
@pytest.mark.parametrize("unknown_outcome", [False, True])
async def test_sandboxed_successful_command_stderr_preserves_outcome(
    guard: SafetyGuard, unknown_outcome: bool,
) -> None:
    from ash.sandbox import SANDBOX_TIER_BWRAP
    from ash.sandbox.manager import SandboxResult

    class WarningSandbox:
        tier = SANDBOX_TIER_BWRAP

        async def run(self, *_args, **_kwargs) -> SandboxResult:
            return SandboxResult(
                exit_code=0,
                stdout="suite passed\n",
                stderr="src/app.py:4:2: warning: nonfatal\n",
                tier=SANDBOX_TIER_BWRAP,
                backend_name="fixture",
                outcome_unknown=unknown_outcome,
            )

    result = await RunCommandTool(guard, sandbox_manager=WarningSandbox()).run(
        command_line="echo test"
    )
    if unknown_outcome:
        assert result.outcome is ToolExecutionOutcome.UNKNOWN
        assert "nonfatal" in (result.error or "")
    else:
        assert result.success and result.exit_code == 0
        assert result.error is None
        assert "[stderr]" in result.output and "nonfatal" in result.output
        assert result.diagnostics[0]["severity"] == "warning"


@pytest.mark.asyncio
async def test_successful_command_bounds_combined_stdout_and_stderr(
    guard: SafetyGuard,
) -> None:
    from ash.sandbox import SANDBOX_TIER_BWRAP
    from ash.sandbox.manager import SandboxResult

    class VerboseSandbox:
        tier = SANDBOX_TIER_BWRAP

        async def run(self, *_args, **_kwargs) -> SandboxResult:
            return SandboxResult(
                exit_code=0,
                stdout="head\n" + "progress\n" * 18_000 + "tail\n",
                stderr="nonfatal verification warning\n",
                tier=SANDBOX_TIER_BWRAP,
                backend_name="fixture",
            )

    result = await RunCommandTool(guard, sandbox_manager=VerboseSandbox()).run(
        command_line="echo test"
    )
    assert result.success and result.exit_code == 0 and result.error is None
    assert result.truncated
    assert len(result.output) <= 100_000
    assert "nonfatal verification warning" in result.output
    assert "[stderr]" in result.output


@pytest.mark.asyncio
async def test_real_python_command_failure_exposes_source_traceback(
    tmp_path: Path,
) -> None:
    (tmp_path / "billing.py").write_text(
        "def quote():\n    return 9 / 0\n",
        encoding="utf-8",
    )
    (tmp_path / "entry.py").write_text(
        "from billing import quote\nquote()\n", encoding="utf-8"
    )

    result = await RunCommandTool(SafetyGuard(tmp_path)).run(
        command_line=f"{shlex.quote(sys.executable)} -B entry.py",
        timeout_seconds=20,
    )

    assert result.success is False
    assert result.exit_code == 1
    assert any(
        item["path"].endswith("billing.py")
        and item["line"] == 2
        and item["code"] == "ZeroDivisionError"
        for item in result.diagnostics
    )


@pytest.mark.asyncio
async def test_run_command_exposes_real_pytest_failure_line_to_coding_agent(
    tmp_path: Path,
) -> None:
    source = tmp_path / "test_invoice.py"
    source.write_text(
        "def compute_total():\n"
        "    return 10\n\n"
        "def test_discount():\n"
        "    assert compute_total() == 9\n",
        encoding="utf-8",
    )

    result = await RunCommandTool(SafetyGuard(tmp_path)).run(
        command_line=(
            f"{shlex.quote(sys.executable)} -m pytest -q --no-header "
            "--tb=short test_invoice.py"
        ),
        timeout_seconds=20,
    )

    assert result.success is False
    assert result.exit_code == 1
    assert result.diagnostic_summary["pytest_failed"] == 1
    assert any(
        diagnostic["path"] == "test_invoice.py"
        and diagnostic["line"] == 5
        and "assert 10 == 9" in diagnostic["message"]
        for diagnostic in result.diagnostics
    )


def test_ruff_summary_does_not_invent_pytest_or_mypy_failures() -> None:
    output = (
        "F401 [*] `os` imported but unused\n"
        " --> src/app.py:1:8\n"
        "Found 2 errors.\n"
        "[*] 1 fixable with the `--fix` option.\n"
    )
    assert extract_diagnostic_summary(output, "") == {
        "ruff_error_count": 2,
        "ruff_fixable": 1,
    }


def test_framework_summary_survives_thousands_of_noisy_lines() -> None:
    """Actionable final test results must not be lost after the first 2K lines."""

    output = (
        "initial warning\n" * 2400
        + "FAILED tests/test_invoice.py::test_discount - AssertionError\n"
        + "======== 1 failed, 3 passed in 0.43s ========\n"
        + "Found 2 errors in 2 files (checked 17 source files)\n"
    )
    assert extract_diagnostic_summary(output, "") == {
        "pytest_failed": 1,
        "pytest_passed": 3,
        "mypy_error_count": 2,
    }


def test_framework_summary_survives_noisy_stderr_with_stdout_test_result() -> None:
    stderr = "warning: unrelated tool output\n" * 2400
    stdout = "======== 2 failed, 5 passed in 0.38s ========\n"
    assert extract_diagnostic_summary(stdout, stderr) == {
        "pytest_failed": 2,
        "pytest_passed": 5,
    }


def test_ruff_summary_retains_header_evidence_and_terminal_count_after_noise() -> None:
    output = (
        "F401 [*] `os` imported but unused\n"
        " --> src/example.py:1:8\n"
        + "other non-diagnostic output\n" * 2400
        + "Found 3 errors.\n"
        + "1 fixable with the --fix option.\n"
    )
    assert extract_diagnostic_summary(output, "") == {
        "ruff_error_count": 3,
        "ruff_fixable": 1,
    }


def test_python_test_failure_sites_take_priority_over_unrelated_stderr_errors() -> None:
    stderr = "".join(
        f"src/vendor/noise_{i}.py:{i + 1}: error: unrelated previous output\n"
        for i in range(60)
    )
    stdout = (
        "================== FAILURES ==================\n"
        "tests/test_invoice.py:8: in test_discount\n"
        "E   assert 20 == 19\n"
        "================= short test summary info =================\n"
        "FAILED tests/test_invoice.py::test_discount - AssertionError\n"
        "1 failed in 0.04s\n"
    )
    diagnostics = extract_diagnostics(stdout, stderr)
    assert len(diagnostics) <= 50
    assert any(
        item["path"] == "tests/test_invoice.py"
        and item["line"] == 8
        and "assert 20 == 19" in item["message"]
        for item in diagnostics
    )


@pytest.mark.asyncio
async def test_real_verbose_pytest_failure_keeps_structured_summary_and_location(
    tmp_path: Path,
) -> None:
    (tmp_path / "test_checkout.py").write_text(
        "def test_total():\n    assert 10 == 9\n", encoding="utf-8"
    )
    (tmp_path / "noisy_runner.py").write_text(
        "import subprocess, sys\n"
        "sys.stderr.write('previous warning\\n' * 2400)\n"
        "result = subprocess.run([sys.executable, '-m', 'pytest', '-q', "
        "'--no-header', '--tb=short', 'test_checkout.py'], "
        "capture_output=True, text=True, check=False)\n"
        "sys.stdout.write(result.stdout)\n"
        "sys.stderr.write(result.stderr)\n"
        "sys.exit(result.returncode)\n",
        encoding="utf-8",
    )
    result = await RunCommandTool(SafetyGuard(tmp_path)).run(
        command_line=f"{shlex.quote(sys.executable)} -B noisy_runner.py",
        timeout_seconds=20,
    )
    assert not result.success and result.exit_code == 1
    assert result.diagnostic_summary["pytest_failed"] == 1
    assert any(
        item["path"] == "test_checkout.py"
        and item["line"] == 2
        and "assert 10 == 9" in item["message"]
        for item in result.diagnostics
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("pty", [False, True])
async def test_command_tail_preserves_pytest_counts_after_many_short_lines(
    guard: SafetyGuard, pty: bool,
) -> None:
    """A 12K-character tail can hold >2K lines; inspect its actual end."""

    script = (
        "import sys;"
        "sys.stdout.write('x\\n'*60000);sys.stdout.flush();"
        "sys.stdout.write('FAILED tests/test_module.py::test_case - AssertionError\\n'"
        "+'1 failed, 2 passed in 0.12s\\n');sys.stdout.flush();"
        "sys.exit(1)"
    )
    result = await RunCommandTool(guard).run(
        command_line=f"{shlex.quote(sys.executable)} -c {shlex.quote(script)}",
        timeout_seconds=20,
        pty=pty,
    )
    assert not result.success and result.exit_code == 1
    assert result.truncated
    assert "1 failed, 2 passed in 0.12s" in result.output
    assert result.diagnostic_summary == {
        "pytest_failed": 1,
        "pytest_passed": 2,
    }


@pytest.mark.parametrize(
    ("stream", "truncated"),
    [("stderr", True), ("stderr", False), ("stdout", False)],
)
@pytest.mark.asyncio
async def test_sandboxed_command_redacts_truncated_stderr_and_diagnostics(
    guard: SafetyGuard,
    stream: str,
    truncated: bool,
) -> None:
    from ash.sandbox import SANDBOX_TIER_BWRAP
    from ash.sandbox.manager import SandboxResult

    secret = "supersecretvalue"

    class FakeSandbox:
        tier = SANDBOX_TIER_BWRAP

        async def run(self, *_args, **_kwargs) -> SandboxResult:
            diagnostic = f"src/app.py:12:5: error: token={secret}\n"
            return SandboxResult(
                exit_code=1,
                stdout=diagnostic if stream == "stdout" else "",
                stderr=diagnostic if stream == "stderr" else "",
                tier=SANDBOX_TIER_BWRAP,
                backend_name="fixture",
                output_truncated=truncated,
            )

    result = await RunCommandTool(guard, sandbox_manager=FakeSandbox()).run(
        command_line="echo test"
    )

    assert result.success is False
    assert result.truncated is truncated
    assert secret not in result.model_dump_json()
    if stream == "stderr":
        assert "[REDACTED]" in (result.error or "")
    else:
        assert "[REDACTED]" in result.output
    assert "[REDACTED]" in result.diagnostics[0]["message"]


@pytest.mark.skipif(os.name != "posix", reason="PTY execution is POSIX-only")
@pytest.mark.asyncio
async def test_run_command_pty_has_real_controlling_terminal(
    guard: SafetyGuard,
) -> None:
    script = (
        "import os; "
        "print('tty=' + ','.join(str(os.isatty(fd)) for fd in (0,1,2))); "
        "print('foreground=' + str(os.tcgetpgrp(0) == os.getpgrp()))"
    )
    command = f"{shlex.quote(sys.executable)} -c {shlex.quote(script)}"

    result = await RunCommandTool(guard).run(command_line=command, pty=True)

    assert result.success is True
    assert "tty=True,True,True" in result.output
    assert "foreground=True" in result.output


@pytest.mark.skipif(os.name != "posix", reason="PTY execution is POSIX-only")
@pytest.mark.asyncio
async def test_run_command_pty_timeout_after_effect_is_unknown(
    guard: SafetyGuard,
    project_root: Path,
) -> None:
    marker = project_root / "pty-timeout-effect.txt"
    script = (
        "from pathlib import Path; import time; "
        f"Path({str(marker)!r}).write_text('effect'); time.sleep(30)"
    )
    command = (
        f"{shlex.quote(sys.executable)} -c "
        f"{shlex.quote(script)}"
    )

    result = await RunCommandTool(guard, project_root=project_root).run(
        command_line=command,
        timeout_seconds=1,
        pty=True,
    )

    assert marker.read_text(encoding="utf-8") == "effect"
    assert result.success is False
    assert result.error == "Error: Command timed out after 1 seconds."
    assert result.outcome is ToolExecutionOutcome.UNKNOWN
    assert result.exit_code is None


@pytest.mark.skipif(os.name != "posix", reason="PTY execution is POSIX-only")
@pytest.mark.asyncio
async def test_run_command_pty_enforces_output_capture_limit(
    guard: SafetyGuard,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ash.tools.command as command_module

    monkeypatch.setattr(command_module, "MAX_COMMAND_OUTPUT_CHARS", 64)
    command = (
        f"{shlex.quote(sys.executable)} -c "
        f"{shlex.quote('import sys; sys.stdout.write(\"x\" * 4096); sys.stdout.flush()')}"
    )

    result = await RunCommandTool(guard).run(command_line=command, pty=True)

    assert result.truncated is True
    assert len(result.output) < 256
    assert "Process output capture limit reached" in result.output
    assert result.outcome is ToolExecutionOutcome.COMPLETED
    assert result.exit_code == 0


@pytest.mark.skipif(os.name != "posix", reason="PTY execution is POSIX-only")
@pytest.mark.asyncio
async def test_run_command_pty_concurrent_spawns_complete(
    guard: SafetyGuard,
) -> None:
    script = "import os; print(os.isatty(0) and os.tcgetpgrp(0) == os.getpgrp())"
    command = f"{shlex.quote(sys.executable)} -c {shlex.quote(script)}"

    results = await asyncio.gather(
        *(RunCommandTool(guard).run(command_line=command, pty=True) for _ in range(8))
    )

    assert all(result.success for result in results)
    assert all("True" in result.output for result in results)


@pytest.mark.skipif(os.name != "posix", reason="PTY execution is POSIX-only")
@pytest.mark.asyncio
async def test_run_command_pty_redacts_provider_key(
    guard: SafetyGuard,
) -> None:
    provider_key = "xai-" + "a" * 80
    script = f"print({provider_key!r}, flush=True)"
    command = f"{shlex.quote(sys.executable)} -c {shlex.quote(script)}"

    result = await RunCommandTool(guard).run(command_line=command, pty=True)

    assert result.success is True
    assert provider_key not in result.output
    assert "[REDACTED]" in result.output


@pytest.mark.asyncio
async def test_run_command_bounds_diagnostic_count(
    project_root: Path,
    guard: SafetyGuard,
) -> None:
    lines = [
        f"src/file-{index}.py:{index}: error: bad {index}" for index in range(60)
    ]
    quoted_lines = " ".join(f"'{line}'" for line in lines)
    command = f"printf '%s\\n' {quoted_lines}"

    result = await RunCommandTool(guard).run(command_line=command)

    assert len(result.diagnostics) == 50


@pytest.mark.asyncio
async def test_run_command_aggregates_framework_summaries(
    project_root: Path,
    guard: SafetyGuard,
) -> None:
    output = "\n".join(
        [
            "FAILED tests/unit/test_a.py::test_one - AssertionError",
            "FAILED tests/unit/test_b.py::test_two",
            "=========== 2 failed, 7 passed, 1 error in 0.12s ===========",
            "Found 3 errors in 2 files (checked 10 source files)",
            "1 fixable with the --fix option.",
        ]
    )
    command = f"cat <<'ASH_DIAGNOSTICS'\n{output}\nASH_DIAGNOSTICS"

    result = await RunCommandTool(guard).run(command_line=command)

    assert result.success is True
    assert result.diagnostic_summary == {
        "pytest_failed": 2,
        "pytest_passed": 7,
        "pytest_errors": 1,
        "mypy_error_count": 3,
        "ruff_fixable": 1,
    }


@pytest.mark.asyncio
async def test_read_file_truncation_metadata_respects_start_line(
    project_root: Path,
    guard: SafetyGuard,
) -> None:
    target = project_root / "large.txt"
    target.write_text(
        "\n".join(f"line {index}" for index in range(1, 1001)) + "\n",
        encoding="utf-8",
    )

    result = await ReadFileTool(guard).run(
        file_path="large.txt",
        start_line=101,
        end_line=950,
        max_chars=16_384,
    )

    assert result.success is True
    assert result.truncated is True
    assert "[read_file metadata:" in result.output
    assert "900: line 900" in result.output
    assert "901: line 901" not in result.output
    assert (
        "[read_file truncated: requested_lines=101-950; returned_lines=101-900; "
        "total_file_lines=1000; omitted_lines=50; next_start_line=901]" in result.output
    )


@pytest.mark.asyncio
async def test_write_file_creates_parent_directories_and_respects_overwrite(
    project_root: Path,
    guard: SafetyGuard,
) -> None:
    tool = WriteFileTool(guard)

    created = await tool.run(file_path="src/app.py", content="print('ok')\n")
    blocked = await tool.run(file_path="src/app.py", content="print('again')\n")
    overwritten = await tool.run(
        file_path="src/app.py",
        content="print('again')\n",
        overwrite=True,
    )

    assert created.success is True
    assert blocked.success is False
    assert blocked.error == EXISTS_ERROR
    assert overwritten.success is True
    assert (project_root / "src" / "app.py").read_text(
        encoding="utf-8"
    ) == "print('again')\n"
    assert list((project_root / "src").glob(".app.py.*.tmp")) == []


@pytest.mark.asyncio
async def test_write_file_atomic_write_preserves_exact_newlines(
    project_root: Path,
    guard: SafetyGuard,
) -> None:
    target = project_root / "script.txt"
    content = "one\r\ntwo\r\n"

    result = await WriteFileTool(guard).run(
        file_path="script.txt",
        content=content,
        overwrite=True,
    )

    assert result.success is True
    assert target.read_bytes() == content.encode("utf-8")
    assert list(project_root.glob(".script.txt.*.tmp")) == []


@pytest.mark.asyncio
async def test_read_file_reports_invalid_utf8_without_traceback(
    project_root: Path,
    guard: SafetyGuard,
) -> None:
    (project_root / "legacy.txt").write_bytes(b"valid prefix\xff")

    result = await ReadFileTool(guard).run(file_path="legacy.txt")

    assert result.success is False
    assert result.error == "Error: File is not valid UTF-8 text."


@pytest.mark.parametrize(
    ("label", "codec", "bom"),
    [
        ("utf-8-sig", "utf-8", codecs.BOM_UTF8),
        ("utf-16-le", "utf-16-le", codecs.BOM_UTF16_LE),
        ("utf-16-be", "utf-16-be", codecs.BOM_UTF16_BE),
        ("utf-32-le", "utf-32-le", codecs.BOM_UTF32_LE),
        ("utf-32-be", "utf-32-be", codecs.BOM_UTF32_BE),
    ],
)
@pytest.mark.asyncio
async def test_read_file_supports_bom_tagged_unicode(
    project_root: Path,
    guard: SafetyGuard,
    label: str,
    codec: str,
    bom: bytes,
) -> None:
    target = project_root / "unicode.txt"
    raw = bom + "alpha\nbeta\n".encode(codec)
    target.write_bytes(raw)

    result = await ReadFileTool(guard).run(file_path="unicode.txt")

    assert result.success is True
    assert f"sha256={hashlib.sha256(raw).hexdigest()}" in result.output
    assert f"encoding={label}" in result.output
    assert "1: alpha" in result.output
    assert "2: beta" in result.output


@pytest.mark.parametrize(
    ("codec", "bom"),
    [
        ("utf-8", codecs.BOM_UTF8),
        ("utf-16-le", codecs.BOM_UTF16_LE),
        ("utf-16-be", codecs.BOM_UTF16_BE),
        ("utf-32-le", codecs.BOM_UTF32_LE),
        ("utf-32-be", codecs.BOM_UTF32_BE),
    ],
)
@pytest.mark.parametrize(
    "tool_type",
    [ReplaceFileContentTool, ReplaceFileEditsTool],
    ids=["single_edit", "multi_edit"],
)
@pytest.mark.asyncio
async def test_replace_file_tools_preserve_bom_encoding_and_crlf(
    project_root: Path,
    guard: SafetyGuard,
    tool_type: type[ReplaceFileContentTool] | type[ReplaceFileEditsTool],
    codec: str,
    bom: bytes,
) -> None:
    target = project_root / "unicode.txt"
    original = bom + "one\r\ntwo\r\n".encode(codec)
    target.write_bytes(original)

    result = await _run_single_range_edit(
        tool_type,
        guard,
        file_path="unicode.txt",
        start_line=2,
        end_line=2,
        target_content="two\n",
        replacement_content="TWO",
    )

    assert result.success is True
    assert target.read_bytes() == bom + "one\r\nTWO\r\n".encode(codec)


@pytest.mark.asyncio
async def test_write_file_overwrite_preserves_bom_encoding(
    project_root: Path,
    guard: SafetyGuard,
) -> None:
    target = project_root / "unicode.txt"
    target.write_bytes(codecs.BOM_UTF16_BE + "old\n".encode("utf-16-be"))

    result = await WriteFileTool(guard).run(
        file_path="unicode.txt",
        content="new\n",
        overwrite=True,
    )

    assert result.success is True
    raw = target.read_bytes()
    assert raw.startswith(codecs.BOM_UTF16_BE)
    assert raw[len(codecs.BOM_UTF16_BE) :].decode("utf-16-be") == "new\n"


@pytest.mark.asyncio
async def test_write_file_blocks_paths_outside_project(
    project_root: Path,
    guard: SafetyGuard,
) -> None:
    outside = project_root.parent / "outside.txt"
    outside.write_text("original\n", encoding="utf-8")

    result = await WriteFileTool(guard).run(
        file_path="../outside.txt", content="nope", overwrite=True
    )

    assert result.success is False
    assert result.outcome is ToolExecutionOutcome.COMPLETED
    assert "outside project scope" in (result.error or "")
    assert outside.read_text(encoding="utf-8") == "original\n"


@pytest.mark.parametrize(
    ("tool_type", "arguments"),
    [
        (
            ReplaceFileContentTool,
            {"target_content": "original", "replacement_content": "changed"},
        ),
        (
            ReplaceFileEditsTool,
            {
                "edits": [
                    {
                        "start_line": 1,
                        "end_line": 1,
                        "target_content": "original",
                        "replacement_content": "changed",
                    }
                ]
            },
        ),
        (WholeEditTool, {"content": "changed"}),
    ],
    ids=["replace_file_content", "replace_file_edits", "whole_edit"],
)
@pytest.mark.asyncio
async def test_direct_edit_tools_refuse_out_of_scope_without_raising(
    project_root: Path,
    guard: SafetyGuard,
    tool_type: type[ReplaceFileContentTool] | type[ReplaceFileEditsTool] | type[WholeEditTool],
    arguments: dict[str, object],
) -> None:
    outside = project_root.parent / "outside-edit.txt"
    outside.write_text("original\n", encoding="utf-8")

    result = await tool_type(guard).run(
        file_path="../outside-edit.txt", **arguments
    )

    assert result.success is False
    assert result.outcome is ToolExecutionOutcome.COMPLETED
    assert "outside project scope" in (result.error or "")
    assert outside.read_text(encoding="utf-8") == "original\n"


@pytest.mark.asyncio
async def test_write_file_does_not_clobber_file_created_during_write(
    project_root: Path,
    guard: SafetyGuard,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ash.tools import filesystem

    target = project_root / "new.txt"
    real_write = filesystem.atomic_write_scoped_bytes

    def racing_write(*args, **kwargs):
        target.write_text("created concurrently", encoding="utf-8")
        return real_write(*args, **kwargs)

    monkeypatch.setattr(filesystem, "atomic_write_scoped_bytes", racing_write)
    result = await WriteFileTool(guard).run(file_path="new.txt", content="agent")

    assert result.success is False
    assert result.error == EXISTS_ERROR
    assert target.read_text(encoding="utf-8") == "created concurrently"


@pytest.mark.asyncio
async def test_write_file_blocks_parent_symlink_swap_race(
    project_root: Path,
    guard: SafetyGuard,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parent = project_root / "src"
    parent.mkdir()
    outside = project_root.parent / "outside"
    outside.mkdir()
    original_validate = guard.validate_mutation_path
    calls = 0

    def racing_validate(path):
        nonlocal calls
        result = original_validate(path)
        calls += 1
        if calls == 3:
            parent.rename(project_root / "src-original")
            try:
                parent.symlink_to(outside, target_is_directory=True)
            except OSError as exc:
                pytest.skip(f"Symlink creation is unavailable: {exc}")
        return result

    monkeypatch.setattr(guard, "validate_mutation_path", racing_validate)
    result = await WriteFileTool(guard).run(file_path="src/new.txt", content="agent")

    assert result.success is False
    assert not (outside / "new.txt").exists()


@pytest.mark.asyncio
async def test_edit_detects_file_change_during_atomic_write(
    project_root: Path,
    guard: SafetyGuard,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ash.tools import filesystem

    target = project_root / "doc.txt"
    target.write_text("old\n", encoding="utf-8")
    real_write = filesystem.atomic_write_scoped_bytes

    def racing_write(*args, **kwargs):
        target.write_text("concurrent\n", encoding="utf-8")
        return real_write(*args, **kwargs)

    monkeypatch.setattr(filesystem, "atomic_write_scoped_bytes", racing_write)
    result = await ReplaceFileContentTool(guard).run(
        file_path="doc.txt",
        start_line=1,
        end_line=1,
        target_content="old",
        replacement_content="new",
    )

    assert result.success is False
    assert "changed during edit" in (result.error or "")
    assert target.read_text(encoding="utf-8") == "concurrent\n"


@pytest.mark.asyncio
async def test_atomic_overwrite_preserves_executable_mode(
    project_root: Path,
    guard: SafetyGuard,
) -> None:
    target = project_root / "script.sh"
    target.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    target.chmod(0o755)

    result = await WriteFileTool(guard).run(
        file_path="script.sh",
        content="#!/bin/sh\nexit 0\n",
        overwrite=True,
    )

    assert result.success is True
    assert target.stat().st_mode & 0o777 == 0o755


@pytest.mark.skipif(os.name != "posix", reason="POSIX parent-directory fsync")
@pytest.mark.parametrize("tool_type", ["create", "overwrite", "replace", "batch", "whole"])
@pytest.mark.asyncio
async def test_file_tools_report_unknown_when_parent_sync_fails_after_publication(
    project_root: Path,
    guard: SafetyGuard,
    monkeypatch: pytest.MonkeyPatch,
    tool_type: str,
) -> None:
    """A published edit cannot be described as a proven unexecuted failure."""
    import stat
    from ash.safety import scoped_io

    target = project_root / "doc.txt"
    if tool_type != "create":
        target.write_text("before\n", encoding="utf-8")
    original_sync = scoped_io.os.fsync

    def fault_after_publish(fd: int) -> None:
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError("injected parent-directory sync failure")
        original_sync(fd)

    monkeypatch.setattr(scoped_io.os, "fsync", fault_after_publish)
    if tool_type in {"create", "overwrite"}:
        result = await WriteFileTool(guard).run(
            file_path="doc.txt", content="after\n", overwrite=tool_type == "overwrite"
        )
    elif tool_type == "replace":
        result = await ReplaceFileContentTool(guard).run(
            file_path="doc.txt", target_content="before", replacement_content="after"
        )
    elif tool_type == "batch":
        result = await ReplaceFileEditsTool(guard).run(
            file_path="doc.txt",
            edits=[{
                "start_line": 1, "end_line": 1,
                "target_content": "before", "replacement_content": "after",
            }],
        )
    else:
        result = await WholeEditTool(guard).run(file_path="doc.txt", content="after\n")

    assert target.read_text(encoding="utf-8") == "after\n"
    assert result.success is False
    assert result.outcome is ToolExecutionOutcome.UNKNOWN
    assert "may have changed" in (result.error or "")


@pytest.mark.skipif(os.name != "posix", reason="POSIX staged-file sync")
@pytest.mark.asyncio
async def test_file_write_prepublication_sync_error_remains_known_failure(
    project_root: Path,
    guard: SafetyGuard,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import stat
    from ash.safety import scoped_io

    target = project_root / "doc.txt"
    target.write_bytes(b"before\n")
    real_sync = scoped_io.os.fsync

    def fail_staged_file_sync(fd: int) -> None:
        if stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("injected staged-file sync error")
        real_sync(fd)

    monkeypatch.setattr(scoped_io.os, "fsync", fail_staged_file_sync)
    result = await WriteFileTool(guard).run(
        file_path="doc.txt", content="after\n", overwrite=True
    )

    assert not result.success
    assert result.outcome is ToolExecutionOutcome.COMPLETED
    assert "staged-file sync error" in (result.error or "")
    assert target.read_bytes() == b"before\n"


async def _run_single_range_edit(
    tool_type: type[ReplaceFileContentTool] | type[ReplaceFileEditsTool],
    guard: SafetyGuard,
    *,
    file_path: str,
    start_line: int,
    end_line: int,
    target_content: str,
    replacement_content: str,
) -> ToolResult:
    if tool_type is ReplaceFileContentTool:
        return await tool_type(guard).run(
            file_path=file_path,
            start_line=start_line,
            end_line=end_line,
            target_content=target_content,
            replacement_content=replacement_content,
        )
    return await tool_type(guard).run(
        file_path=file_path,
        edits=[
            {
                "start_line": start_line,
                "end_line": end_line,
                "target_content": target_content,
                "replacement_content": replacement_content,
            }
        ],
    )


@pytest.mark.parametrize(
    "tool_type",
    [ReplaceFileContentTool, ReplaceFileEditsTool],
    ids=["single_edit", "multi_edit"],
)
@pytest.mark.parametrize("line_ending", ["\r\n", "\r"], ids=["crlf", "cr"])
@pytest.mark.asyncio
async def test_replace_file_tools_preserve_crlf_and_cr_line_endings(
    project_root: Path,
    guard: SafetyGuard,
    tool_type: type[ReplaceFileContentTool] | type[ReplaceFileEditsTool],
    line_ending: str,
) -> None:
    target = project_root / "doc.txt"
    target.write_bytes(f"one{line_ending}two{line_ending}three{line_ending}".encode())

    result = await _run_single_range_edit(
        tool_type,
        guard,
        file_path="doc.txt",
        start_line=2,
        end_line=2,
        target_content="two\n",
        replacement_content="TWO",
    )

    assert result.success is True
    assert target.read_bytes() == f"one{line_ending}TWO{line_ending}three{line_ending}".encode()
    assert list(target.parent.glob(".doc.txt.*.tmp")) == []


@pytest.mark.parametrize(
    "tool_type",
    [ReplaceFileContentTool, ReplaceFileEditsTool],
    ids=["single_edit", "multi_edit"],
)
@pytest.mark.asyncio
async def test_replace_file_tools_leave_mixed_unedited_endings_unchanged(
    project_root: Path,
    guard: SafetyGuard,
    tool_type: type[ReplaceFileContentTool] | type[ReplaceFileEditsTool],
) -> None:
    target = project_root / "doc.txt"
    target.write_bytes(b"before\r\nold\rnext\nlast")

    result = await _run_single_range_edit(
        tool_type,
        guard,
        file_path="doc.txt",
        start_line=3,
        end_line=3,
        target_content="next\n",
        replacement_content="NEXT",
    )

    assert result.success is True
    assert target.read_bytes() == b"before\r\nold\rNEXT\nlast"


@pytest.mark.parametrize(
    "tool_type",
    [ReplaceFileContentTool, ReplaceFileEditsTool],
    ids=["single_edit", "multi_edit"],
)
@pytest.mark.parametrize(
    ("source", "end_line", "target_content", "expected"),
    [
        (
            b"head\r\none\r\ntwo\rtail",
            3,
            "one\ntwo",
            b"head\r\nnew-a\r\nnew-b\rtail",
        ),
        (
            b"head\r\none\r\ntwo\rthree\rtail",
            4,
            "one\ntwo\nthree",
            b"head\r\nnew-a\rnew-b\rtail",
        ),
    ],
    ids=["first-ending-breaks-tie", "majority-ending-wins"],
)
@pytest.mark.asyncio
async def test_replace_file_tools_choose_local_ending_for_mixed_spans(
    project_root: Path,
    guard: SafetyGuard,
    tool_type: type[ReplaceFileContentTool] | type[ReplaceFileEditsTool],
    source: bytes,
    end_line: int,
    target_content: str,
    expected: bytes,
) -> None:
    target = project_root / "doc.txt"
    target.write_bytes(source)

    result = await _run_single_range_edit(
        tool_type,
        guard,
        file_path="doc.txt",
        start_line=2,
        end_line=end_line,
        target_content=target_content,
        replacement_content="new-a\nnew-b",
    )

    assert result.success is True
    assert target.read_bytes() == expected


@pytest.mark.parametrize(
    "tool_type",
    [ReplaceFileContentTool, ReplaceFileEditsTool],
    ids=["single_edit", "multi_edit"],
)
@pytest.mark.asyncio
async def test_replace_file_tools_expand_multiline_replacement_locally(
    project_root: Path,
    guard: SafetyGuard,
    tool_type: type[ReplaceFileContentTool] | type[ReplaceFileEditsTool],
) -> None:
    target = project_root / "doc.txt"
    target.write_bytes(b"head\r\nold\r\ntail\r\nlast")

    result = await _run_single_range_edit(
        tool_type,
        guard,
        file_path="doc.txt",
        start_line=2,
        end_line=2,
        target_content="old",
        replacement_content="new-a\nnew-b\nnew-c",
    )

    assert result.success is True
    assert target.read_bytes() == b"head\r\nnew-a\r\nnew-b\r\nnew-c\r\ntail\r\nlast"


@pytest.mark.parametrize(
    "tool_type",
    [ReplaceFileContentTool, ReplaceFileEditsTool],
    ids=["single_edit", "multi_edit"],
)
@pytest.mark.parametrize(
    ("replacement", "expected"),
    [
        ("last\nnext", b"head\r\nlast\r\nnext"),
        ("last\nnext\n", b"head\r\nlast\r\nnext\r\n"),
    ],
    ids=["preserve-unterminated-eof", "explicit-final-newline"],
)
@pytest.mark.asyncio
async def test_replace_file_tools_preserve_or_explicitly_add_final_newline(
    project_root: Path,
    guard: SafetyGuard,
    tool_type: type[ReplaceFileContentTool] | type[ReplaceFileEditsTool],
    replacement: str,
    expected: bytes,
) -> None:
    target = project_root / "doc.txt"
    target.write_bytes(b"head\r\nlast")

    result = await _run_single_range_edit(
        tool_type,
        guard,
        file_path="doc.txt",
        start_line=2,
        end_line=2,
        target_content="last",
        replacement_content=replacement,
    )

    assert result.success is True
    assert target.read_bytes() == expected


@pytest.mark.parametrize(
    ("replacement", "expected"),
    [
        ("new\r\nnext", b"head\nnew\r\nnext\nfoot\n"),
        ("new\rnext", b"head\nnew\rnext\nfoot\n"),
    ],
    ids=["explicit-crlf", "explicit-cr"],
)
@pytest.mark.parametrize(
    "tool_type",
    [ReplaceFileContentTool, ReplaceFileEditsTool],
    ids=["single_edit", "multi_edit"],
)
@pytest.mark.asyncio
async def test_replace_file_tools_retain_explicit_replacement_endings(
    project_root: Path,
    guard: SafetyGuard,
    tool_type: type[ReplaceFileContentTool] | type[ReplaceFileEditsTool],
    replacement: str,
    expected: bytes,
) -> None:
    target = project_root / "doc.txt"
    target.write_bytes(b"head\nold\nfoot\n")

    result = await _run_single_range_edit(
        tool_type,
        guard,
        file_path="doc.txt",
        start_line=2,
        end_line=2,
        target_content="old",
        replacement_content=replacement,
    )

    assert result.success is True
    assert target.read_bytes() == expected


@pytest.mark.parametrize(
    "tool_type",
    [ReplaceFileContentTool, ReplaceFileEditsTool],
    ids=["single_edit", "multi_edit"],
)
@pytest.mark.asyncio
async def test_replace_file_tools_delete_unterminated_final_line_without_rewriting_prefix(
    project_root: Path,
    guard: SafetyGuard,
    tool_type: type[ReplaceFileContentTool] | type[ReplaceFileEditsTool],
) -> None:
    target = project_root / "doc.txt"
    target.write_bytes(b"first\r\nlast")

    result = await _run_single_range_edit(
        tool_type,
        guard,
        file_path="doc.txt",
        start_line=2,
        end_line=2,
        target_content="last",
        replacement_content="",
    )

    assert result.success is True
    assert target.read_bytes() == b"first\r\n"


@pytest.mark.parametrize(
    "tool_type",
    [ReplaceFileContentTool, ReplaceFileEditsTool],
    ids=["single_edit", "multi_edit"],
)
@pytest.mark.asyncio
async def test_replace_file_tools_check_encoded_size_and_leave_source_unchanged(
    project_root: Path,
    guard: SafetyGuard,
    monkeypatch: pytest.MonkeyPatch,
    tool_type: type[ReplaceFileContentTool] | type[ReplaceFileEditsTool],
) -> None:
    from ash.tools import filesystem

    original = codecs.BOM_UTF16_LE + "a\n".encode("utf-16-le")
    target = project_root / "doc.txt"
    target.write_bytes(original)
    monkeypatch.setattr(filesystem, "MAX_TEXT_FILE_BYTES", 8)

    result = await _run_single_range_edit(
        tool_type,
        guard,
        file_path="doc.txt",
        start_line=1,
        end_line=1,
        target_content="a",
        replacement_content="longer",
    )

    assert result.success is False
    assert result.error == "Error: content exceeds 8 bytes"
    assert target.read_bytes() == original


@pytest.mark.asyncio
async def test_replace_file_content_accepts_matching_expected_sha256(
    project_root: Path,
    guard: SafetyGuard,
) -> None:
    target = project_root / "doc.txt"
    original = "one\ntwo\nthree\n"
    target.write_text(original, encoding="utf-8")
    expected_sha256 = hashlib.sha256(original.encode("utf-8")).hexdigest()

    result = await ReplaceFileContentTool(guard).run(
        file_path="doc.txt",
        start_line=2,
        end_line=2,
        target_content="two",
        replacement_content="TWO",
        expected_sha256=expected_sha256,
    )

    assert result.success is True
    assert target.read_text(encoding="utf-8") == "one\nTWO\nthree\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("edit_tool", ["write", "replace", "batch", "whole"])
async def test_atomic_file_writes_report_exact_committed_byte_sha256(
    project_root: Path,
    guard: SafetyGuard,
    edit_tool: str,
) -> None:
    target = project_root / "receipt.txt"
    original = codecs.BOM_UTF16_LE + "one\r\ntwo\rthree\n".encode("utf-16-le")
    if edit_tool != "write":
        target.write_bytes(original)

    if edit_tool == "write":
        result = await WriteFileTool(guard).run(
            file_path=target.name, content="one\r\ntwo\rthree\n"
        )
        expected = "one\r\ntwo\rthree\n".encode("utf-8")
    elif edit_tool == "replace":
        result = await ReplaceFileContentTool(guard).run(
            file_path=target.name,
            start_line=1,
            end_line=1,
            target_content="one",
            replacement_content="ONE",
            expected_sha256=hashlib.sha256(original).hexdigest(),
        )
        expected = codecs.BOM_UTF16_LE + "ONE\r\ntwo\rthree\n".encode("utf-16-le")
    elif edit_tool == "batch":
        result = await ReplaceFileEditsTool(guard).run(
            file_path=target.name,
            edits=[
                {
                    "start_line": 1,
                    "end_line": 1,
                    "target_content": "one",
                    "replacement_content": "ONE",
                },
                {
                    "start_line": 3,
                    "end_line": 3,
                    "target_content": "three",
                    "replacement_content": "THREE",
                },
            ],
            expected_sha256=hashlib.sha256(original).hexdigest(),
        )
        expected = codecs.BOM_UTF16_LE + "ONE\r\ntwo\rTHREE\n".encode("utf-16-le")
    else:
        result = await WholeEditTool(guard).run(
            file_path=target.name,
            content="ONE\r\ntwo\rTHREE\n",
            expected_sha256=hashlib.sha256(original).hexdigest(),
        )
        expected = codecs.BOM_UTF16_LE + "ONE\r\ntwo\rTHREE\n".encode("utf-16-le")

    actual = target.read_bytes()
    digest = hashlib.sha256(actual).hexdigest()
    assert result.success is True
    assert actual == expected
    assert f"Committed bytes SHA-256: {digest}." in result.output
    assert result.token_count == count_output_tokens(result.output)


@pytest.mark.asyncio
async def test_committed_digest_chains_edits_and_rejects_later_external_change(
    project_root: Path,
    guard: SafetyGuard,
) -> None:
    target = project_root / "receipt.txt"
    target.write_bytes(b"alpha = 1\r\nbeta = 2\r\ngamma = 3\r\n")
    reader = ReadFileTool(guard)
    initial_read = await reader.run(file_path=target.name)
    initial_digest = re.search(r"sha256=([a-f0-9]{64})", initial_read.output)
    assert initial_read.success and initial_digest is not None

    first = await ReplaceFileContentTool(guard).run(
        file_path=target.name,
        start_line=1,
        end_line=1,
        target_content="alpha = 1",
        replacement_content="alpha = 10",
        expected_sha256=initial_digest.group(1),
    )
    first_receipt = re.search(
        r"Committed bytes SHA-256: ([a-f0-9]{64})\.", first.output
    )
    assert first.success and first_receipt is not None

    second = await ReplaceFileContentTool(guard).run(
        file_path=target.name,
        start_line=3,
        end_line=3,
        target_content="gamma = 3",
        replacement_content="gamma = 30",
        expected_sha256=first_receipt.group(1),
    )
    second_receipt = re.search(
        r"Committed bytes SHA-256: ([a-f0-9]{64})\.", second.output
    )
    assert second.success and second_receipt is not None
    assert target.read_bytes() == b"alpha = 10\r\nbeta = 2\r\ngamma = 30\r\n"

    external = target.read_bytes().replace(b"beta = 2", b"beta = 20")
    target.write_bytes(external)
    stale = await ReplaceFileContentTool(guard).run(
        file_path=target.name,
        start_line=2,
        end_line=2,
        target_content="beta = 20",
        replacement_content="beta = 200",
        expected_sha256=second_receipt.group(1),
    )
    assert not stale.success
    assert "File changed since it was read" in (stale.error or "")
    assert target.read_bytes() == external


@pytest.mark.asyncio
async def test_ambiguous_atomic_write_does_not_report_a_digest(
    project_root: Path,
    guard: SafetyGuard,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ash.safety.scoped_io import ScopedEffectUncertain

    target = project_root / "uncertain.txt"
    target.write_text("before\n", encoding="utf-8")

    def uncertain_write(*args: object, **kwargs: object) -> None:
        raise ScopedEffectUncertain("publication durability is unknown")

    monkeypatch.setattr(
        "ash.tools.filesystem.atomic_write_scoped_bytes", uncertain_write
    )
    result = await ReplaceFileContentTool(guard).run(
        file_path=target.name,
        start_line=1,
        end_line=1,
        target_content="before",
        replacement_content="after",
        expected_sha256=hashlib.sha256(b"before\n").hexdigest(),
    )
    assert result.success is False
    assert result.outcome is ToolExecutionOutcome.UNKNOWN
    assert result.output == ""
    assert "SHA-256" not in (result.error or "")

@pytest.mark.asyncio
async def test_replace_file_content_finds_unique_full_line_without_bounds(
    project_root: Path, guard: SafetyGuard
) -> None:
    target = project_root / "doc.txt"
    original = "before\n    old text\nafter\n"
    target.write_text(original, encoding="utf-8")

    result = await ReplaceFileContentTool(guard).run(
        file_path="doc.txt",
        target_content="    old text",
        replacement_content="    new text",
        expected_sha256=hashlib.sha256(original.encode()).hexdigest(),
    )

    assert result.success is True
    assert "lines 2-2" in result.output
    assert target.read_text(encoding="utf-8") == "before\n    new text\nafter\n"


@pytest.mark.asyncio
async def test_replace_file_content_identical_target_and_replacement_is_refused(
    project_root: Path,
    guard: SafetyGuard,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = project_root / "doc.txt"
    original = "before\n    old text\nafter\n"
    target.write_text(original, encoding="utf-8")

    def unexpected_write(*args: object, **kwargs: object) -> None:
        raise AssertionError("no-op edit must not rewrite the source")

    monkeypatch.setattr("ash.tools.filesystem.atomic_write_scoped_bytes", unexpected_write)
    result = await ReplaceFileContentTool(guard).run(
        file_path="doc.txt",
        target_content="    old text",
        replacement_content="    old text",
    )

    assert result.success is False
    assert "identical" in (result.error or "")
    assert "no edit" in (result.error or "")
    assert target.read_text(encoding="utf-8") == original


@pytest.mark.asyncio
async def test_replace_file_content_identical_nonexistent_lines_do_not_claim_success(
    project_root: Path,
    guard: SafetyGuard,
) -> None:
    target = project_root / "doc.txt"
    original = "    return subtotal - discount_percent\n"
    target.write_text(original, encoding="utf-8")
    requested = "    return subtotal - subtotal * (discount_percent / Decimal('100'))"

    result = await ReplaceFileContentTool(guard).run(
        file_path="doc.txt",
        target_content=requested,
        replacement_content=requested,
    )

    assert result.success is False
    assert "identical" in (result.error or "")
    assert "no edit" in (result.error or "")
    assert target.read_text(encoding="utf-8") == original

    recovered = await ReplaceFileContentTool(guard).run(
        file_path="doc.txt",
        target_content="    return subtotal - discount_percent",
        replacement_content=requested,
    )
    assert recovered.success is True
    assert target.read_text(encoding="utf-8") == requested + "\n"


@pytest.mark.parametrize(
    ("initial", "requested", "expected"),
    [
        (b"text", "text\n", b"text\n"),
        (b"text\n", "text\r\n", b"text\r\n"),
    ],
    ids=["add-final-newline", "change-line-ending"],
)
@pytest.mark.asyncio
async def test_replace_file_content_identical_arguments_can_change_line_endings(
    project_root: Path,
    guard: SafetyGuard,
    initial: bytes,
    requested: str,
    expected: bytes,
) -> None:
    target = project_root / "doc.txt"
    target.write_bytes(initial)

    result = await ReplaceFileContentTool(guard).run(
        file_path="doc.txt",
        target_content=requested,
        replacement_content=requested,
    )

    assert result.success is True
    assert target.read_bytes() == expected


@pytest.mark.asyncio
async def test_replace_file_content_unique_multiline_preserves_mixed_endings(
    project_root: Path, guard: SafetyGuard
) -> None:
    target = project_root / "doc.txt"
    target.write_bytes(codecs.BOM_UTF8 + b"first\r\nsecond\r\nthird\nfourth\r")

    result = await ReplaceFileContentTool(guard).run(
        file_path="doc.txt",
        target_content="second\nthird",
        replacement_content="SECOND\nTHIRD",
    )

    assert result.success is True
    assert "lines 2-3" in result.output
    assert (
        target.read_bytes() == codecs.BOM_UTF8 + b"first\r\nSECOND\r\nTHIRD\nfourth\r"
    )


@pytest.mark.parametrize(
    ("source", "needle", "message"),
    [
        ("same\nother\nsame\n", "same", "multiple full-line blocks"),
        ("before suffix\nafter\n", "before", "complete block of lines"),
        ("before\nafter\n", "not present", "complete block of lines"),
        ("before\nafter\n", "", "nonempty full-line"),
        ("before\nafter\n", "\n", "nonempty full-line"),
    ],
)
@pytest.mark.asyncio
async def test_replace_file_content_unique_mode_fails_closed(
    project_root: Path,
    guard: SafetyGuard,
    source: str,
    needle: str,
    message: str,
) -> None:
    target = project_root / "doc.txt"
    target.write_text(source, encoding="utf-8")

    result = await ReplaceFileContentTool(guard).run(
        file_path="doc.txt",
        target_content=needle,
        replacement_content="changed",
    )

    assert result.success is False
    assert message in (result.error or "")
    assert target.read_text(encoding="utf-8") == source


@pytest.mark.asyncio
async def test_replace_file_content_unique_mode_checks_hash_and_bounds(
    project_root: Path, guard: SafetyGuard
) -> None:
    target = project_root / "doc.txt"
    target.write_text("one\ntwo\n", encoding="utf-8")
    tool = ReplaceFileContentTool(guard)

    stale = await tool.run(
        file_path="doc.txt",
        target_content="two",
        replacement_content="new",
        expected_sha256="0" * 64,
    )
    missing_end = await tool.run(
        file_path="doc.txt",
        start_line=2,
        target_content="two",
        replacement_content="new",
    )

    assert stale.success is False
    assert "File changed since it was read" in (stale.error or "")
    assert missing_end.success is False
    assert "Supply both" in (missing_end.error or "")
    assert target.read_text(encoding="utf-8") == "one\ntwo\n"


@pytest.mark.asyncio
async def test_replace_file_content_unique_mode_preserves_physical_unicode_line(
    project_root: Path, guard: SafetyGuard
) -> None:
    target = project_root / "doc.txt"
    original = "one\u2028two\nthree\n"
    target.write_text(original, encoding="utf-8")

    result = await ReplaceFileContentTool(guard).run(
        file_path="doc.txt",
        target_content="one\u2028two",
        replacement_content="new",
    )

    assert result.success is True
    assert target.read_text(encoding="utf-8") == "new\nthree\n"

    target.write_text(original, encoding="utf-8")
    # Matching only a substring on either side of the embedded separator
    # must still refuse the edit, rather than treating it as a new source line.
    for partial in ("one", "two"):
        rejected = await ReplaceFileContentTool(guard).run(
            file_path="doc.txt", target_content=partial,
            replacement_content="unsafe",
        )
        assert not rejected.success
        assert "does not match a complete block of lines" in (rejected.error or "")
        assert target.read_text(encoding="utf-8") == original


@pytest.mark.asyncio
async def test_replace_file_content_rejects_stale_expected_sha256(
    project_root: Path,
    guard: SafetyGuard,
) -> None:
    target = project_root / "doc.txt"
    target.write_text("one\ntwo\nthree\n", encoding="utf-8")

    result = await ReplaceFileContentTool(guard).run(
        file_path="doc.txt",
        start_line=2,
        end_line=2,
        target_content="two",
        replacement_content="TWO",
        expected_sha256="0" * 64,
    )

    assert result.success is False
    assert "File changed since it was read" in (result.error or "")
    assert "actual_sha256=" in (result.error or "")
    assert target.read_text(encoding="utf-8") == "one\ntwo\nthree\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("edit_tool", ["replace", "batch", "whole"])
@pytest.mark.parametrize("malformed", ["a" * 63, "g" * 64, "a" * 62 + "\ufb00"])
async def test_edit_tools_reject_malformed_expected_sha256_without_echo(
    project_root: Path,
    guard: SafetyGuard,
    edit_tool: str,
    malformed: str,
) -> None:
    target = project_root / "doc.txt"
    original = "one\ntwo\nthree\n"
    target.write_text(original, encoding="utf-8")

    if edit_tool == "replace":
        result = await ReplaceFileContentTool(guard).run(
            file_path="doc.txt",
            start_line=2,
            end_line=2,
            target_content="two",
            replacement_content="TWO",
            expected_sha256=malformed,
        )
    elif edit_tool == "batch":
        result = await ReplaceFileEditsTool(guard).run(
            file_path="doc.txt",
            edits=[
                {
                    "start_line": 2,
                    "end_line": 2,
                    "target_content": "two",
                    "replacement_content": "TWO",
                }
            ],
            expected_sha256=malformed,
        )
    else:
        result = await WholeEditTool(guard).run(
            file_path="doc.txt",
            content=original.replace("two", "TWO"),
            expected_sha256=malformed,
        )

    assert result.success is False
    assert "64-character hexadecimal digest" in (result.error or "")
    assert malformed not in (result.error or "")
    assert "File changed since it was read" not in (result.error or "")
    assert target.read_text(encoding="utf-8") == original


@pytest.mark.asyncio
async def test_whole_edit_honors_caller_digest_and_refuses_missing_target(
    project_root: Path, guard: SafetyGuard,
) -> None:
    target = project_root / "doc.txt"
    original = b"original\n"
    digest = hashlib.sha256(original).hexdigest()
    target.write_bytes(b"concurrent edit\n")
    tool = WholeEditTool(guard)

    stale = await tool.run(
        file_path="doc.txt", content="replacement\n", expected_sha256=digest,
    )
    assert not stale.success
    assert "File changed since it was read" in (stale.error or "")
    assert target.read_bytes() == b"concurrent edit\n"

    missing = await tool.run(
        file_path="missing.txt", content="replacement\n", expected_sha256=digest,
    )
    assert not missing.success
    assert not (project_root / "missing.txt").exists()

    target.write_bytes(original)
    matched = await tool.run(
        file_path="doc.txt", content="replacement\n", expected_sha256=digest.upper(),
    )
    assert matched.success
    assert target.read_bytes() == b"replacement\n"


@pytest.mark.asyncio
async def test_replace_file_edits_applies_multiple_ranges_atomically(
    project_root: Path,
    guard: SafetyGuard,
) -> None:
    target = project_root / "doc.txt"
    target.write_bytes(b"one\r\ntwo\rthree\nfour")

    result = await ReplaceFileEditsTool(guard).run(
        file_path="doc.txt",
        edits=[
            {
                "start_line": 1,
                "end_line": 1,
                "target_content": "one",
                "replacement_content": "ONE",
            },
            {
                "start_line": 3,
                "end_line": 4,
                "target_content": "three\nfour",
                "replacement_content": "THREE\nFOUR",
            },
        ],
    )

    assert result.success is True
    assert target.read_bytes() == b"ONE\r\ntwo\rTHREE\nFOUR"


@pytest.mark.asyncio
@pytest.mark.parametrize("mixed", [False, True])
async def test_replace_file_edits_rejects_redundant_ranges_without_any_write(
    project_root: Path,
    guard: SafetyGuard,
    monkeypatch: pytest.MonkeyPatch,
    mixed: bool,
) -> None:
    """No-op ranges must not count as applied, even alongside a valid edit."""
    target = project_root / "doc.txt"
    original = b"one\r\ntwo\r\nthree\r\n"
    target.write_bytes(original)

    def unexpected_write(*args: object, **kwargs: object) -> None:
        raise AssertionError("a redundant edit must not rewrite the source")

    monkeypatch.setattr("ash.tools.filesystem.atomic_write_scoped_bytes", unexpected_write)
    edits = [
        {
            "start_line": 1,
            "end_line": 1,
            "target_content": "one",
            "replacement_content": "one",
        },
    ]
    if mixed:
        edits.insert(0, {
            "start_line": 3,
            "end_line": 3,
            "target_content": "three",
            "replacement_content": "THREE",
        })

    result = await ReplaceFileEditsTool(guard).run(file_path="doc.txt", edits=edits)

    assert not result.success
    assert result.outcome is ToolExecutionOutcome.COMPLETED
    assert f"edit {2 if mixed else 1}" in (result.error or "")
    assert "no edit was made" in (result.error or "")
    assert target.read_bytes() == original


@pytest.mark.asyncio
async def test_replace_file_edits_allows_identical_text_that_changes_line_endings(
    project_root: Path, guard: SafetyGuard,
) -> None:
    target = project_root / "doc.txt"
    target.write_bytes(b"one\ntwo\n")

    result = await ReplaceFileEditsTool(guard).run(
        file_path="doc.txt",
        edits=[{
            "start_line": 2,
            "end_line": 2,
            "target_content": "two",
            "replacement_content": "two\r\n",
        }],
    )

    assert result.success
    assert target.read_bytes() == b"one\ntwo\r\n"


@pytest.mark.asyncio
async def test_replace_file_edits_rejects_mismatch_without_partial_write(
    project_root: Path,
    guard: SafetyGuard,
) -> None:
    target = project_root / "doc.txt"
    original = "one\ntwo\nthree\n"
    target.write_text(original, encoding="utf-8")

    result = await ReplaceFileEditsTool(guard).run(
        file_path="doc.txt",
        edits=[
            {
                "start_line": 1,
                "end_line": 1,
                "target_content": "one",
                "replacement_content": "ONE",
            },
            {
                "start_line": 3,
                "end_line": 3,
                "target_content": "wrong",
                "replacement_content": "THREE",
            },
        ],
    )

    assert result.success is False
    assert "edit 2 target_content does not match" in (result.error or "")
    assert "Read the file again" in (result.error or "")
    assert target.read_text(encoding="utf-8") == original


@pytest.mark.asyncio
@pytest.mark.parametrize("batch", [False, True])
async def test_failed_large_exact_edit_reports_bounded_actionable_mismatch(
    project_root: Path, guard: SafetyGuard, batch: bool,
) -> None:
    """A pre-write refusal must not flood protected model context with diff text."""
    target = project_root / "module.py"
    original = "".join(
        f"    result_{i:04d} = original_value_{i:04d}\n" for i in range(900)
    )
    incorrect_target = "".join(
        f"    result_{i:04d} = desired_value_{i:04d}\n" for i in range(900)
    )
    target.write_text(original, encoding="utf-8")
    if batch:
        result = await ReplaceFileEditsTool(guard).run(
            file_path="module.py", edits=[{
                "start_line": 1, "end_line": 900,
                "target_content": incorrect_target,
                "replacement_content": "not written",
            }],
        )
    else:
        result = await ReplaceFileContentTool(guard).run(
            file_path="module.py", start_line=1, end_line=900,
            target_content=incorrect_target,
            replacement_content="not written",
        )
    assert not result.success
    assert result.outcome is ToolExecutionOutcome.COMPLETED
    assert result.truncated is True
    assert len((result.error or "").encode("utf-8")) <= 8192
    assert "target_content" in (result.error or "")
    assert "file_segment" in (result.error or "")
    assert "line 1" in (result.error or "")
    assert "Read the file again" in (result.error or "")
    assert "truncated" in (result.error or "")
    assert target.read_text(encoding="utf-8") == original


@pytest.mark.asyncio
async def test_failed_exact_edit_locates_late_mismatch_without_echoing_large_lines(
    project_root: Path, guard: SafetyGuard,
) -> None:
    target = project_root / "module.py"
    prefix = "".join(f"unchanged_{i:04d} = True\n" for i in range(899))
    original = prefix + 'line_900 = "' + "🚀" * 10_000 + '"\n'
    expected = prefix + 'line_900 = "' + "🛰" * 10_000 + '"\n'
    target.write_text(original, encoding="utf-8")

    result = await ReplaceFileContentTool(guard).run(
        file_path="module.py", start_line=1, end_line=900,
        target_content=expected, replacement_content="not written",
    )
    assert not result.success
    assert result.outcome is ToolExecutionOutcome.COMPLETED
    assert result.truncated is True
    assert len((result.error or "").encode("utf-8")) <= 8192
    assert "line 900" in (result.error or "")
    assert "🚀" in (result.error or "")
    assert "🛰" in (result.error or "")
    assert target.read_text(encoding="utf-8") == original


@pytest.mark.asyncio
async def test_long_line_mismatch_excerpt_shows_actual_differing_column(
    project_root: Path, guard: SafetyGuard,
) -> None:
    """Long shared prefixes must not make a truncated diff look identical."""
    target = project_root / "module.py"
    prefix = 'message = "' + "unchanged_" * 1200
    original = prefix + 'ACTUAL_VALUE"\n'
    expected = prefix + 'WRONG_VALUE"\n'
    target.write_text(original, encoding="utf-8")

    result = await ReplaceFileContentTool(guard).run(
        file_path="module.py", start_line=1, end_line=1,
        target_content=expected, replacement_content="not written",
    )
    assert not result.success and result.truncated
    assert len((result.error or "").encode("utf-8")) <= 8192
    assert "ACTUAL_VALUE" in (result.error or "")
    assert "WRONG_VALUE" in (result.error or "")
    assert "column" in (result.error or "")
    assert target.read_text(encoding="utf-8") == original


@pytest.mark.asyncio
async def test_small_exact_edit_mismatch_keeps_full_unified_diff(
    project_root: Path, guard: SafetyGuard,
) -> None:
    target = project_root / "module.py"
    target.write_text("alpha = 1\nbeta = 2\n", encoding="utf-8")

    result = await ReplaceFileContentTool(guard).run(
        file_path="module.py", start_line=2, end_line=2,
        target_content="beta = 3", replacement_content="beta = 4",
    )
    assert not result.success
    assert result.truncated is False
    assert "--- target_content" in (result.error or "")
    assert "+++ file_segment" in (result.error or "")
    assert "-beta = 3" in (result.error or "")
    assert "+beta = 2" in (result.error or "")
    assert "diff truncated" not in (result.error or "")
    assert target.read_text(encoding="utf-8") == "alpha = 1\nbeta = 2\n"


@pytest.mark.asyncio
async def test_replace_file_edits_rejects_overlapping_ranges(
    project_root: Path,
    guard: SafetyGuard,
) -> None:
    target = project_root / "doc.txt"
    target.write_text("one\ntwo\nthree\n", encoding="utf-8")

    result = await ReplaceFileEditsTool(guard).run(
        file_path="doc.txt",
        edits=[
            {
                "start_line": 1,
                "end_line": 2,
                "target_content": "one\ntwo",
                "replacement_content": "ONE\nTWO",
            },
            {
                "start_line": 2,
                "end_line": 3,
                "target_content": "two\nthree",
                "replacement_content": "TWO\nTHREE",
            },
        ],
    )

    assert result.success is False
    assert "overlaps an earlier edit" in (result.error or "")
    assert target.read_text(encoding="utf-8") == "one\ntwo\nthree\n"


@pytest.mark.asyncio
async def test_replace_file_content_does_not_search_outside_requested_bounds(
    project_root: Path,
    guard: SafetyGuard,
) -> None:
    target = project_root / "doc.txt"
    target.write_text("target\nmiddle\ntarget\n", encoding="utf-8")

    result = await ReplaceFileContentTool(guard).run(
        file_path="doc.txt",
        start_line=2,
        end_line=2,
        target_content="target",
        replacement_content="changed",
    )

    assert result.success is False
    assert "target_content does not match" in (result.error or "")
    assert "multiple full-line blocks" in (result.error or "")
    assert "use precise current line bounds" in (result.error or "")
    assert target.read_text(encoding="utf-8") == "target\nmiddle\ntarget\n"


@pytest.mark.asyncio
async def test_replace_file_content_mismatch_explains_safe_unique_block_recovery(
    project_root: Path,
    guard: SafetyGuard,
) -> None:
    target = project_root / "doc.txt"
    original = "header\n    unique line\nfooter\n"
    target.write_text(original, encoding="utf-8")
    tool = ReplaceFileContentTool(guard)

    mismatch = await tool.run(
        file_path="doc.txt",
        start_line=1,
        end_line=1,
        target_content="    unique line",
        replacement_content="    replaced",
    )
    assert mismatch.success is False
    assert "Read the file again" in (mismatch.error or "")
    assert "omit both start_line and end_line" in (mismatch.error or "")
    assert "lines 2-2" in (mismatch.error or "")
    assert "--- target_content" in (mismatch.error or "")
    assert target.read_text(encoding="utf-8") == original

    recovered = await tool.run(
        file_path="doc.txt",
        target_content="    unique line",
        replacement_content="    replaced",
    )
    assert recovered.success is True
    assert target.read_text(encoding="utf-8") == "header\n    replaced\nfooter\n"


@pytest.mark.asyncio
async def test_replace_file_content_reports_shifted_exact_match_without_relocating(
    project_root: Path, guard: SafetyGuard
) -> None:
    target = project_root / "doc.txt"
    target.write_text("header\nold\nfooter\n", encoding="utf-8")
    tool = ReplaceFileContentTool(guard)
    first = await tool.run(
        file_path="doc.txt",
        target_content="header",
        replacement_content="header\nnew line",
    )
    assert first.success is True
    new_text = "header\nnew line\nold\nfooter\n"
    assert target.read_text(encoding="utf-8") == new_text
    current_hash = hashlib.sha256(new_text.encode()).hexdigest()

    failed = await tool.run(
        file_path="doc.txt",
        start_line=2,
        end_line=2,
        target_content="old",
        replacement_content="updated",
        expected_sha256=current_hash,
    )
    assert failed.success is False
    assert "once at lines 3-3" in (failed.error or "")
    assert "no edit was made" in (failed.error or "")
    assert target.read_text(encoding="utf-8") == new_text

    recovered = await tool.run(
        file_path="doc.txt",
        target_content="old",
        replacement_content="updated",
        expected_sha256=current_hash,
    )
    assert recovered.success is True
    assert target.read_text(encoding="utf-8") == "header\nnew line\nupdated\nfooter\n"


@pytest.mark.asyncio
async def test_replace_file_content_mismatch_does_not_guess_among_duplicate_blocks(
    project_root: Path, guard: SafetyGuard
) -> None:
    target = project_root / "doc.txt"
    source = "header\nrepeat\nseparator\nrepeat\nfooter\n"
    target.write_text(source, encoding="utf-8")
    tool = ReplaceFileContentTool(guard)
    failed = await tool.run(
        file_path="doc.txt",
        start_line=3,
        end_line=3,
        target_content="repeat",
        replacement_content="changed",
    )
    assert failed.success is False
    assert "multiple full-line blocks" in (failed.error or "")
    assert "once at lines" not in (failed.error or "")
    assert target.read_text(encoding="utf-8") == source

    unique_mode = await tool.run(
        file_path="doc.txt",
        target_content="repeat",
        replacement_content="changed",
    )
    assert unique_mode.success is False
    assert target.read_text(encoding="utf-8") == source


@pytest.mark.asyncio
async def test_replace_file_content_stale_read_prevents_shifted_match_diagnostics(
    project_root: Path, guard: SafetyGuard
) -> None:
    target = project_root / "doc.txt"
    before = "first\nold\nlast\n"
    target.write_text(before, encoding="utf-8")
    stale_digest = hashlib.sha256(before.encode()).hexdigest()
    target.write_text("inserted\n" + before, encoding="utf-8")
    failed = await ReplaceFileContentTool(guard).run(
        file_path="doc.txt",
        start_line=2,
        end_line=2,
        target_content="old",
        replacement_content="changed",
        expected_sha256=stale_digest,
    )
    assert failed.success is False
    assert "File changed since it was read" in (failed.error or "")
    assert "once at lines" not in (failed.error or "")
    assert target.read_text(encoding="utf-8") == "inserted\n" + before


@pytest.mark.asyncio
async def test_replace_file_content_mismatch_does_not_fuzz_indentation(
    project_root: Path, guard: SafetyGuard
) -> None:
    target = project_root / "doc.txt"
    source = "first\n    old\nlast\n"
    target.write_text(source, encoding="utf-8")
    failed = await ReplaceFileContentTool(guard).run(
        file_path="doc.txt",
        start_line=1,
        end_line=1,
        target_content="old",
        replacement_content="new",
    )
    assert failed.success is False
    assert "once at lines" not in (failed.error or "")
    assert target.read_text(encoding="utf-8") == source


@pytest.mark.asyncio
async def test_replace_file_content_identifies_unique_indent_only_mismatch(
    project_root: Path, guard: SafetyGuard
) -> None:
    target = project_root / "invoice.py"
    source = "def subtotal():\n    return price - 5\n"
    target.write_text(source, encoding="utf-8")
    tool = ReplaceFileContentTool(guard)

    result = await tool.run(
        file_path="invoice.py",
        target_content="return price - 5",
        replacement_content="return price - 10",
    )

    assert result.success is False
    assert "does not match a complete block of lines" in (result.error or "")
    assert "line 2" in (result.error or "")
    assert "leading indentation" in (result.error or "")
    assert "no edit was made" in (result.error or "")
    assert target.read_text(encoding="utf-8") == source
    assert (await tool.preflight(
        file_path="invoice.py",
        target_content="return price - 5",
        replacement_content="return price - 10",
    )).error == result.error


@pytest.mark.asyncio
async def test_replace_file_content_ambiguous_indentation_refuses_to_guess(
    project_root: Path, guard: SafetyGuard
) -> None:
    target = project_root / "invoice.py"
    source = "def first():\n    return price - 5\ndef second():\n\treturn price - 5\n"
    target.write_text(source, encoding="utf-8")

    result = await ReplaceFileContentTool(guard).run(
        file_path="invoice.py",
        target_content="return price - 5",
        replacement_content="return price - 10",
    )

    assert result.success is False
    assert "ambiguous" in (result.error or "")
    assert "no edit was made" in (result.error or "")
    assert "line 2" not in (result.error or "")
    assert target.read_text(encoding="utf-8") == source


@pytest.mark.asyncio
async def test_indent_hint_rejects_arbitrary_substrings_and_stale_hashes(
    project_root: Path, guard: SafetyGuard
) -> None:
    target = project_root / "invoice.py"
    old_text = "def subtotal():\n    return price - 5\n"
    target.write_text(old_text, encoding="utf-8")
    tool = ReplaceFileContentTool(guard)

    partial = await tool.run(
        file_path="invoice.py",
        target_content="price - 5",
        replacement_content="price - 10",
    )
    assert not partial.success
    assert "Possible leading indentation mismatch" not in (partial.error or "")
    assert target.read_text(encoding="utf-8") == old_text

    stale = await tool.run(
        file_path="invoice.py",
        target_content="return price - 5",
        replacement_content="return price - 10",
        expected_sha256="0" * 64,
    )
    assert not stale.success
    assert "File changed since it was read" in (stale.error or "")
    assert "Possible leading indentation mismatch" not in (stale.error or "")
    assert target.read_text(encoding="utf-8") == old_text


@pytest.mark.asyncio
async def test_indent_only_hint_does_not_expose_existing_source_text(
    project_root: Path, guard: SafetyGuard
) -> None:
    target = project_root / "config.py"
    target.write_text(
        "def config():\n    return 'OPENAI_API_KEY=private-test-marker'\n",
        encoding="utf-8",
    )

    result = await ReplaceFileContentTool(guard).run(
        file_path="config.py",
        target_content="return 'OPENAI_API_KEY=private-test-marker'",
        replacement_content="return 'safe'",
    )

    assert not result.success
    assert "Possible leading indentation mismatch at line 2" in (result.error or "")
    assert "private-test-marker" not in (result.error or "")


@pytest.mark.asyncio
async def test_replace_file_content_shift_hint_keeps_unicode_source_location_safe(
    project_root: Path, guard: SafetyGuard
) -> None:
    target = project_root / "doc.txt"
    source = "header\none\u2028two\nfooter\n"
    target.write_text(source, encoding="utf-8")
    failed = await ReplaceFileContentTool(guard).run(
        file_path="doc.txt",
        start_line=1,
        end_line=1,
        target_content="one\u2028two",
        replacement_content="replacement",
    )
    assert failed.success is False
    assert "once at lines 2-2 instead; no edit was made" in (failed.error or "")
    assert target.read_text(encoding="utf-8") == source


@pytest.mark.asyncio
async def test_run_command_executes_with_scoped_cwd(
    project_root: Path,
    guard: SafetyGuard,
) -> None:
    marker = project_root / "marker.txt"
    marker.write_text("hello", encoding="utf-8")
    script = 'from pathlib import Path; print(Path("marker.txt").read_text())'
    command = f"{shlex.quote(sys.executable)} -c {shlex.quote(script)}"

    result = await RunCommandTool(guard).run(command_line=command, cwd=".")

    assert result.success is True
    assert result.output.strip() == "hello"
    assert result.error is None


@pytest.mark.asyncio
async def test_run_command_defaults_to_project_root_cwd(
    project_root: Path,
    guard: SafetyGuard,
) -> None:
    marker = project_root / "marker.txt"
    marker.write_text("from-root", encoding="utf-8")
    script = 'from pathlib import Path; print(Path("marker.txt").read_text())'
    command = f"{shlex.quote(sys.executable)} -c {shlex.quote(script)}"

    result = await RunCommandTool(guard).run(command_line=command)

    assert result.success is True
    assert result.output.strip() == "from-root"


@pytest.mark.asyncio
async def test_run_command_streams_redacted_output_with_invocation_context(
    project_root: Path,
    guard: SafetyGuard,
) -> None:
    script = (
        "import sys,time; "
        "print('first', flush=True); "
        "time.sleep(0.2); "
        "print('token=supersecretvalue', file=sys.stderr, flush=True)"
    )
    command = f"{shlex.quote(sys.executable)} -c {shlex.quote(script)}"
    tool = RunCommandTool(guard)
    events: list[dict[str, object]] = []
    tool.set_event_sink(events.append)

    with tool.event_context({"call_id": "call-1", "tool": "run_command"}):
        pending = asyncio.create_task(tool.run(command_line=command))
        for _ in range(20):
            if events:
                break
            await asyncio.sleep(0.02)
        assert pending.done() is False
        assert events[0] == {
            "call_id": "call-1",
            "tool": "run_command",
            "type": "tool.output",
            "stream": "stdout",
            "delta": "first\n",
        }
        result = await pending

    assert result.success is True
    streamed = "".join(str(event["delta"]) for event in events)
    assert "supersecretvalue" not in streamed
    assert "[REDACTED]" in streamed
    assert {event["stream"] for event in events} == {"stdout", "stderr"}


@pytest.mark.asyncio
async def test_run_command_redacts_bare_provider_keys_from_final_result(
    project_root: Path,
    guard: SafetyGuard,
) -> None:
    provider_key = "xai-" + "a" * 80
    script = (
        "import sys; "
        f"print({provider_key!r}); "
        f"print({provider_key!r}, file=sys.stderr)"
    )
    command = f"{shlex.quote(sys.executable)} -c {shlex.quote(script)}"

    result = await RunCommandTool(guard).run(command_line=command)

    assert result.success is True
    assert provider_key not in result.output
    assert provider_key not in (result.error or "")
    assert result.error is None
    assert "[stderr]" in result.output
    assert result.output.count("[REDACTED]") == 2


@pytest.mark.asyncio
async def test_run_command_bounds_live_output(
    guard: SafetyGuard,
) -> None:
    script = "import sys; sys.stdout.write('word ' * 25000); sys.stdout.flush()"
    command = f"{shlex.quote(sys.executable)} -c {shlex.quote(script)}"
    tool = RunCommandTool(guard)
    events: list[dict[str, object]] = []
    tool.set_event_sink(events.append)

    result = await tool.run(command_line=command)

    streamed = "".join(
        str(event["delta"]) for event in events if event["type"] == "tool.output"
    )
    tail = [event for event in events if event["type"] == "tool.output.tail"]
    assert result.truncated is True
    assert len(streamed) < 100100
    assert "Live command output truncated" in streamed
    assert len(tail) == 1
    assert 0 < len(str(tail[0]["delta"])) <= 12_000


@pytest.mark.asyncio
async def test_run_command_handles_output_capture_limit_without_escaping(
    project_root: Path,
    guard: SafetyGuard,
) -> None:
    script = "import sys; sys.stdout.write('x' * 120000)"
    command = f"{shlex.quote(sys.executable)} -c {shlex.quote(script)}"

    result = await RunCommandTool(guard).run(command_line=command)

    assert result.success is True
    assert result.truncated is True
    assert "Process output capture limit reached" in result.output
    assert result.outcome is ToolExecutionOutcome.COMPLETED
    assert result.exit_code == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("pty", [False, True])
@pytest.mark.parametrize("exit_status", [0, 1])
async def test_run_command_finishes_finite_verbose_test_before_reporting_success(
    project_root: Path, guard: SafetyGuard, pty: bool, exit_status: int
) -> None:
    script = (
        "import pathlib,sys,time;"
        "sys.stdout.write('x'*150000);sys.stdout.flush();"
        "time.sleep(0.2);"
        f"pathlib.Path('test-finished.txt').write_text('finished');sys.exit({exit_status})"
    )
    command = f"{shlex.quote(sys.executable)} -c {shlex.quote(script)}"
    result = await RunCommandTool(guard).run(
        command_line=command, timeout_seconds=5, pty=pty
    )

    assert (project_root / "test-finished.txt").read_text() == "finished"
    assert result.success is (exit_status == 0)
    assert result.exit_code == exit_status
    assert result.outcome is ToolExecutionOutcome.COMPLETED
    assert result.truncated is True
    assert "Process output capture limit reached" in result.output


@pytest.mark.asyncio
@pytest.mark.parametrize("pty", [False, True])
async def test_run_command_keeps_final_failure_summary_after_verbose_output(
    guard: SafetyGuard, pty: bool
) -> None:
    script = (
        "import sys,time;"
        "sys.stdout.write('noise\\n'*20000);sys.stdout.flush();"
        "time.sleep(.1);"
        "sys.stdout.write("
        "'FAILED tests/test_events.py::test_null - AssertionError\\n'"
        "'1 failed, 2 passed in 0.12s\\n');"
        "sys.stderr.write('src/parser.py:42:5: error: bad result\\n'"
        "'token=supersecretvalue\\n');"
        "sys.exit(1)"
    )
    command = f"{shlex.quote(sys.executable)} -c {shlex.quote(script)}"

    from io import StringIO

    from rich.console import Console

    from ash.ui.terminal import TerminalUI

    tool = RunCommandTool(guard)
    events = []
    tool.set_event_sink(events.append)
    with tool.event_context({"tool": "run_command", "call_id": "verbose-test"}):
        result = await tool.run(command_line=command, timeout_seconds=10, pty=pty)

    assert result.success is False
    assert result.exit_code == 1
    assert result.outcome is ToolExecutionOutcome.COMPLETED
    assert result.truncated is True
    assert "Process output capture limit reached" in result.output
    assert "FAILED tests/test_events.py::test_null" in result.output
    assert "1 failed, 2 passed in 0.12s" in result.output
    assert len(result.output) + len(result.error or "") <= 100_000
    assert result.diagnostic_summary["pytest_failed"] == 1
    assert result.diagnostic_summary["pytest_passed"] == 2
    assert any(item["path"] == "src/parser.py" for item in result.diagnostics)
    assert "supersecretvalue" not in result.model_dump_json()
    assert "[REDACTED]" in result.model_dump_json()
    output = StringIO()
    ui = TerminalUI(console=Console(file=output, force_terminal=False))
    for event in events:
        ui.emit_event(event)
    visible = output.getvalue()
    assert "Live command output truncated" in visible
    assert visible.count("FAILED tests/test_events.py::test_null") == 1
    assert "1 failed, 2 passed in 0.12s" in visible
    assert "supersecretvalue" not in visible


@pytest.mark.asyncio
async def test_run_command_kills_runaway_output_before_continuing_side_effect(
    project_root: Path, guard: SafetyGuard, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ash.tools.command as command_module

    monkeypatch.setattr(command_module, "MAX_COMMAND_DRAIN_BYTES", 150_000)
    script = (
        "import pathlib,sys,time;"
        "sys.stdout.write('x'*300000);sys.stdout.flush();"
        "time.sleep(30);"
        "pathlib.Path('should-not-run.txt').write_text('ran')"
    )
    command = f"{shlex.quote(sys.executable)} -c {shlex.quote(script)}"
    result = await RunCommandTool(guard).run(
        command_line=command, timeout_seconds=5
    )

    assert result.success is False
    assert result.outcome is ToolExecutionOutcome.UNKNOWN
    assert result.exit_code is None
    assert result.truncated is True
    assert not (project_root / "should-not-run.txt").exists()


@pytest.mark.asyncio
async def test_run_command_scrubs_secret_environment(
    project_root: Path,
    guard: SafetyGuard,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SECRET_TOKEN", "super-secret")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-secret")
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    script = (
        "import os; "
        "print(os.getenv('SECRET_TOKEN', 'missing')); "
        "print(os.getenv('ANTHROPIC_API_KEY', 'missing')); "
        "print(bool(os.getenv('PATH'))); "
        "print(os.getenv('ASH_WORKSPACE_ROOT', ''))"
    )
    command = f"{shlex.quote(sys.executable)} -c {shlex.quote(script)}"

    result = await RunCommandTool(guard).run(command_line=command)

    assert result.success is True
    lines = result.output.splitlines()
    assert lines[0] == "missing"
    assert lines[1] == "missing"
    assert lines[2] == "True"
    assert lines[3] == str(project_root)


@pytest.mark.asyncio
async def test_run_command_forwards_only_explicitly_allowlisted_environment(
    guard: SafetyGuard,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BUILD_CHANNEL", "nightly")
    monkeypatch.setenv("UNLISTED_SECRET", "must-not-leak")
    script = (
        "import os; "
        "print(os.getenv('BUILD_CHANNEL', 'missing')); "
        "print(os.getenv('UNLISTED_SECRET', 'missing'))"
    )
    command = f"{shlex.quote(sys.executable)} -c {shlex.quote(script)}"

    result = await RunCommandTool(guard, environment_allowlist=["BUILD_CHANNEL"]).run(
        command_line=command
    )

    assert result.success is True
    assert result.output.splitlines() == ["nightly", "missing"]


@pytest.mark.asyncio
async def test_run_command_strips_desktop_session_authority_by_default(
    guard: SafetyGuard,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    desktop_env = {
        "DISPLAY": ":77",
        "WAYLAND_DISPLAY": "wayland-9",
        "XAUTHORITY": "/tmp/xauthority",
        "DBUS_SESSION_BUS_ADDRESS": "unix:path=/tmp/session-bus",
    }
    for name, value in desktop_env.items():
        monkeypatch.setenv(name, value)
    script = (
        "import os; "
        "names=('DISPLAY','WAYLAND_DISPLAY','XAUTHORITY','DBUS_SESSION_BUS_ADDRESS'); "
        "print('|'.join(os.getenv(name, 'missing') for name in names))"
    )
    command = f"{shlex.quote(sys.executable)} -c {shlex.quote(script)}"

    default_result = await RunCommandTool(guard).run(command_line=command)
    opted_in_result = await RunCommandTool(
        guard,
        environment_allowlist=desktop_env,
    ).run(command_line=command)

    assert default_result.success is True
    assert default_result.output.strip() == "missing|missing|missing|missing"
    assert opted_in_result.success is True
    assert (
        opted_in_result.output.strip()
        == ":77|wayland-9|/tmp/xauthority|unix:path=/tmp/session-bus"
    )


@pytest.mark.skipif(os.name != "posix", reason="POSIX executable PATH semantics")
@pytest.mark.asyncio
async def test_run_command_workspace_path_requires_explicit_opt_in(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "workspace"
    host_bin = tmp_path / "host-bin"
    workspace.mkdir()
    host_bin.mkdir()
    workspace_helper = workspace / "helper"
    host_helper = host_bin / "helper"
    workspace_helper.write_text("#!/bin/sh\nprintf WORKSPACE\n", encoding="utf-8")
    host_helper.write_text("#!/bin/sh\nprintf HOST\n", encoding="utf-8")
    workspace_helper.chmod(0o755)
    host_helper.chmod(0o755)
    monkeypatch.setenv("PATH", os.pathsep.join((str(workspace), str(host_bin))))
    guard = SafetyGuard(workspace)

    default_result = await RunCommandTool(guard, project_root=workspace).run(
        command_line="helper"
    )
    opted_in_result = await RunCommandTool(
        guard,
        project_root=workspace,
        environment_allowlist=["PATH"],
    ).run(command_line="helper")

    assert default_result.success is True
    assert default_result.output == "HOST"
    assert opted_in_result.success is True
    assert opted_in_result.output == "WORKSPACE"


@pytest.mark.asyncio
@pytest.mark.parametrize("pty", [False, True])
async def test_command_timeout_retains_bounded_redacted_partial_output(
    project_root: Path, guard: SafetyGuard, pty: bool
) -> None:
    canary = "SYNTHETIC_TASK21_CANARY"
    script = (
        "import sys,time;"
        "sys.stdout.write('early-before-timeout\\n'+'noise\\n'*5000+"
        "'src/timeout_case.py:42:1: error: late diagnostic\\n');"
        "sys.stdout.flush();"
        f"sys.stderr.write('token={canary}\\n');sys.stderr.flush();"
        "time.sleep(30)"
    )
    command = f"{shlex.quote(sys.executable)} -c {shlex.quote(script)}"
    result = await RunCommandTool(guard, project_root=project_root).run(
        command_line=command,
        timeout_seconds=1,
        pty=pty,
    )

    assert not result.success
    assert result.error == "Error: Command timed out after 1 seconds."
    assert result.outcome is ToolExecutionOutcome.UNKNOWN
    assert result.exit_code is None
    assert "Partial output before timeout" in result.output
    assert "early-before-timeout" not in result.output
    assert "late diagnostic" in result.output
    assert "Earlier output omitted" in result.output
    assert "[REDACTED]" in result.output
    assert any(
        item["path"] == "src/timeout_case.py" and item["line"] == 42
        for item in result.diagnostics
    )
    assert result.truncated
    assert canary not in result.model_dump_json()
    assert len(result.output) + len(result.error or "") < 25_000


@pytest.mark.asyncio
async def test_run_command_timeout_after_effect_is_unknown(
    guard: SafetyGuard,
    project_root: Path,
) -> None:
    marker = project_root / "scoped-timeout-effect.txt"
    script = (
        "from pathlib import Path; import time; "
        f"Path({str(marker)!r}).write_text('effect'); time.sleep(30)"
    )
    command = (
        f"{shlex.quote(sys.executable)} -c {shlex.quote(script)}"
    )

    result = await RunCommandTool(guard, project_root=project_root).run(
        command_line=command,
        timeout_seconds=1,
    )

    assert marker.read_text(encoding="utf-8") == "effect"
    assert result.success is False
    assert result.error == "Error: Command timed out after 1 seconds."
    assert result.outcome is ToolExecutionOutcome.UNKNOWN
    assert result.exit_code is None


@pytest.mark.asyncio
@pytest.mark.parametrize("pty", [False, True])
async def test_command_timeout_cleanup_survives_second_cancellation(
    project_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    pty: bool,
) -> None:
    import ash.sandbox.process_utils as process_utils
    import ash.tools.command as command_module

    cleanup_started = asyncio.Event()
    release_cleanup = asyncio.Event()
    cleanup_finished = asyncio.Event()
    cleanup_calls = 0

    class FakeProcess:
        pid = 12345
        returncode = None

    async def fake_spawn(*_args, **_kwargs):
        return FakeProcess()

    async def blocked_output(*_args, **_kwargs):
        await asyncio.Event().wait()

    async def fake_terminate(_process, *, plan, grace_seconds=1.0):
        nonlocal cleanup_calls
        cleanup_calls += 1
        cleanup_started.set()
        await release_cleanup.wait()
        cleanup_finished.set()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_spawn)
    monkeypatch.setattr(command_module, "communicate_process", blocked_output)
    monkeypatch.setattr(command_module, "communicate_pty_process", blocked_output)
    monkeypatch.setattr(process_utils, "terminate_process_tree", fake_terminate)

    tool = RunCommandTool(SafetyGuard(project_root), project_root=project_root)
    kwargs = dict(
        timeout_seconds=0.02,
        cwd=None,
        env={"PATH": os.environ.get("PATH", "")},
        stream_callback=None,
        expected_cwd_identity=None,
    )
    if pty:
        task = asyncio.create_task(
            tool._run_pty(
                ["/bin/sh", "-c", "true"],
                passthrough_env_names=(),
                **kwargs,
            )
        )
    else:
        task = asyncio.create_task(tool._run_scoped("true", **kwargs))

    try:
        await asyncio.wait_for(cleanup_started.wait(), timeout=1)
        task.cancel()
        done, _ = await asyncio.wait({task}, timeout=0.05)
        assert not done, "command returned while subprocess cleanup was still running"
    finally:
        release_cleanup.set()
        if not task.done():
            await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 1)
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cleanup_finished.is_set()
    assert cleanup_calls == 1


@pytest.mark.asyncio
async def test_run_command_cleans_process_tree_after_unexpected_io_failure(
    project_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import contextmanager
    from types import SimpleNamespace

    import ash.tools.command as command_module

    class FakeProcess:
        returncode = None

    process = FakeProcess()
    cleaned = False

    @contextmanager
    def launch_context():
        yield SimpleNamespace(
            argv=("/bin/sh", "-c", "printf ok"),
            pass_fds=(),
            cwd=str(project_root),
        )

    async def spawn(*args, **kwargs):
        del args, kwargs
        return process

    async def fail_communicate(*args, **kwargs):
        del args, kwargs
        raise RuntimeError("command stream failed")

    async def cleanup(target, *, plan=None, grace_seconds=1.0):
        nonlocal cleaned
        del plan, grace_seconds
        assert target is process
        cleaned = True
        return None, False

    monkeypatch.setattr(
        command_module,
        "prepare_process_tree",
        lambda *args, **kwargs: SimpleNamespace(spawn_options={}),
    )
    monkeypatch.setattr(
        command_module,
        "prepare_scoped_process_launch",
        lambda *args, **kwargs: launch_context(),
    )
    monkeypatch.setattr(command_module.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(command_module, "communicate_process", fail_communicate)
    monkeypatch.setattr(
        command_module,
        "settle_process_tree_after_cancellation",
        cleanup,
    )
    tool = RunCommandTool(SafetyGuard(project_root), project_root=project_root)

    with pytest.raises(RuntimeError, match="command stream failed"):
        await tool._run_scoped(
            "printf ok",
            5,
            None,
            env={"PATH": os.defpath},
            stream_callback=lambda *_args: None,  # type: ignore[arg-type]
            expected_cwd_identity=None,
        )

    assert cleaned is True


@pytest.mark.asyncio
async def test_run_command_does_not_spawn_without_tree_preflight(
    project_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ash.tools import command as command_module
    from ash.sandbox.process_utils import ProcessTreeUnavailable

    def unavailable(*args: object, **kwargs: object) -> object:
        raise ProcessTreeUnavailable("taskkill unavailable")

    monkeypatch.setattr(command_module, "prepare_process_tree", unavailable)
    monkeypatch.setattr(
        command_module.asyncio,
        "create_subprocess_shell",
        lambda *args, **kwargs: pytest.fail("command must not launch"),
    )

    result = await RunCommandTool(SafetyGuard(project_root)).run(
        command_line="printf unsafe",
    )

    assert result.success is False
    assert "command was not started" in (result.error or "")


@pytest.mark.asyncio
async def test_run_command_blocks_unsafe_commands(guard: SafetyGuard) -> None:
    with pytest.raises(SafetyViolation):
        await RunCommandTool(guard).run(command_line="rm -rf /")


@pytest.mark.asyncio
async def test_run_command_blocks_wrapped_dynamic_executable_before_launch(
    guard: SafetyGuard,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "ash.tools.command.asyncio.create_subprocess_shell",
        lambda *args, **kwargs: pytest.fail("blocked command must not launch"),
    )

    with pytest.raises(SafetyViolation, match="dynamic executable expansion"):
        await RunCommandTool(guard).run(
            command_line='cmd=rm; timeout 5 env "$cmd" -rf /'
        )


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX cwd race regression")
@pytest.mark.asyncio
async def test_run_command_refuses_workspace_replaced_after_tool_creation(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    saved = tmp_path / "workspace-saved"
    replacement = tmp_path / "replacement"
    workspace.mkdir()
    replacement.mkdir()
    tool = RunCommandTool(SafetyGuard(workspace), project_root=workspace)
    workspace.rename(saved)
    replacement.rename(workspace)

    result = await tool.run(command_line="printf unsafe > marker.txt")

    assert result.success is False
    assert "working directory identity changed" in (result.error or "")
    assert not (saved / "marker.txt").exists()
    assert not (workspace / "marker.txt").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX cwd race regression")
@pytest.mark.asyncio
async def test_run_command_cwd_swap_cannot_escape_workspace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cwd = workspace / "work"
    cwd.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    saved = workspace / "work-saved"
    guard = SafetyGuard(workspace)
    real_validate_path = guard.validate_path
    swapped = False

    def validate_then_swap(path):
        nonlocal swapped
        resolved = real_validate_path(path)
        if path == "work" and not swapped:
            swapped = True
            cwd.rename(saved)
            try:
                cwd.symlink_to(outside, target_is_directory=True)
            except OSError as exc:
                pytest.skip(f"symlink creation is unavailable: {exc}")
        return resolved

    monkeypatch.setattr(guard, "validate_path", validate_then_swap)

    with pytest.raises(SafetyViolation, match="outside project scope"):
        await RunCommandTool(guard, project_root=workspace).run(
            command_line="printf safe > marker.txt",
            cwd="work",
        )

    assert swapped is True
    assert not (outside / "marker.txt").exists()
    assert not (saved / "marker.txt").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX cwd race regression")
@pytest.mark.asyncio
async def test_run_command_uses_held_cwd_after_path_is_swapped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ash.sandbox import process_utils as process_utils_module

    real_prepare = process_utils_module._prepare_posix_cwd_launch

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cwd = workspace / "work"
    cwd.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    saved = workspace / "work-saved"
    swapped = False

    def prepare_after_swap(*args, **kwargs):
        nonlocal swapped
        if not swapped:
            swapped = True
            cwd.rename(saved)
            try:
                cwd.symlink_to(outside, target_is_directory=True)
            except OSError as exc:
                pytest.skip(f"symlink creation is unavailable: {exc}")
        return real_prepare(*args, **kwargs)

    monkeypatch.setattr(
        process_utils_module,
        "_prepare_posix_cwd_launch",
        prepare_after_swap,
    )

    result = await RunCommandTool(
        SafetyGuard(workspace), project_root=workspace
    ).run(
        command_line="printf safe > marker.txt",
        cwd="work",
    )

    assert swapped is True
    assert result.success is True
    assert not (outside / "marker.txt").exists()
    assert (saved / "marker.txt").read_text(encoding="utf-8") == "safe"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX descriptor cwd")
@pytest.mark.asyncio
async def test_run_command_fails_closed_without_descriptor_cwd(
    project_root: Path,
    guard: SafetyGuard,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ash.sandbox import process_utils as process_utils_module
    from ash.sandbox.process_utils import ProcessTreeUnavailable

    def unavailable(*args, **kwargs):
        raise ProcessTreeUnavailable("race-resistant cwd launch unavailable")

    monkeypatch.setattr(
        process_utils_module,
        "_prepare_posix_cwd_launch",
        unavailable,
    )
    monkeypatch.setattr(
        "ash.tools.command.asyncio.create_subprocess_shell",
        lambda *args, **kwargs: pytest.fail("command must not launch"),
    )

    result = await RunCommandTool(guard, project_root=project_root).run(
        command_line="printf unsafe"
    )

    assert result.success is False
    assert "race-resistant cwd launch unavailable" in (result.error or "")


def test_decode_stream_falls_back_to_cp1252() -> None:
    assert decode_stream(b"\x93quoted\x94") == "\u201cquoted\u201d"


@pytest.mark.asyncio
async def test_whole_edit_tool(tmp_path: Path) -> None:
    test_file = tmp_path / "big.py"
    test_file.write_text("old content")

    guard = SafetyGuard(project_root=tmp_path)
    tool = WholeEditTool(guard)
    result = await tool.run(
        file_path=str(test_file),
        content="new content\nwith more lines\n" * 100,
        reason="major refactor",
    )

    assert result.success, f"whole_edit failed: {result.error}"
    assert test_file.read_text() == "new content\nwith more lines\n" * 100
    assert list(tmp_path.glob(".big.py.*.tmp")) == []


@pytest.mark.asyncio
async def test_whole_edit_blocks_paths_outside_project(guard: SafetyGuard) -> None:
    result = await WholeEditTool(guard).run(
        file_path="../outside.txt", content="nope"
    )
    assert result.success is False
    assert result.outcome is ToolExecutionOutcome.COMPLETED
    assert "outside project scope" in (result.error or "")


def test_auto_commit_tool_is_in_default_tools():
    """auto_commit should be in the default tools dict."""
    from ash.__main__ import _build_tools
    from ash.safety.guard import SafetyGuard
    from pathlib import Path

    guard = SafetyGuard(project_root=Path("/tmp"))
    tools = _build_tools(guard)
    assert "auto_commit" in tools, "auto_commit must be in default tools dict"
    assert tools["auto_commit"].name == "auto_commit"
    assert "replace_file_edits" in tools
    assert tools["replace_file_edits"].name == "replace_file_edits"


def test_default_command_tools_receive_environment_allowlist(tmp_path: Path) -> None:
    from ash.__main__ import _build_tools
    from ash.config import AshConfig

    tools = _build_tools(
        SafetyGuard(project_root=tmp_path),
        runtime_config=AshConfig(command_env_allowlist=["BUILD_CHANNEL"]),
    )

    assert tools["run_command"].environment_allowlist == ("BUILD_CHANNEL",)
    assert tools["background_process"].environment_allowlist == ("BUILD_CHANNEL",)
    assert tools["auto_commit"].environment_allowlist == ("BUILD_CHANNEL",)


def test_default_auto_commit_tool_receives_runtime_sandbox(tmp_path: Path) -> None:
    from ash.__main__ import _build_tools
    from ash.safety.guard import SafetyGuard

    manager = object()
    tools = _build_tools(
        SafetyGuard(project_root=tmp_path),
        sandbox_manager=manager,
    )

    assert tools["auto_commit"].sandbox_manager is manager


@pytest.mark.asyncio
async def test_auto_commit_tool_runs_successfully(tmp_path):
    """AutoCommitTool should create a commit when called with valid args."""
    from ash.tools.git import AutoCommitTool
    from ash.safety.guard import SafetyGuard
    import subprocess

    # Initialize a git repo
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@test.com"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )

    # Create a file and commit
    (tmp_path / "test.txt").write_text("hello")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "initial"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )

    # Write a new file
    (tmp_path / "new.txt").write_text("world")

    guard = SafetyGuard(project_root=tmp_path)
    tool = AutoCommitTool(guard)
    result = await tool.run(message="add new file", paths=["new.txt"])

    assert result.success, f"auto_commit failed: {result.error}"
    assert "commit" in result.output.lower() or "create" in result.output.lower()
