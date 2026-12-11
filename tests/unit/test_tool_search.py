from __future__ import annotations

import io
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, Field

from ash.cli import _render_context_provenance
from ash.config import AshConfig
from ash.context.history import (
    ContextBudgetAllocator,
    ContextBudgetExceededError,
    ContextFragmentKind,
    HistoryTokenEstimate,
)
from ash.core.loop import AshLoop, LARGE_CONTEXT_CODING_GUIDANCE, _default_system_prompt
from ash.core.session import Message, SessionStore
from ash.providers.base import ProviderABC, StreamChunk
from ash.providers.capabilities import ProviderCapabilities
from ash.safety.grants import ArgumentMatcher, MatchOperator, PermissionRule, RuleEffect
from ash.safety.guard import SafetyGuard
from ash.tools.base import BaseTool, ToolResult
from ash.tools.automation import ListAutomationsTool, ManageAutomationTool
from ash.tools.filesystem import ReplaceFileEditsTool
from ash.tools.tool_search import ESSENTIAL_TOOL_NAMES, SearchToolsTool
from ash.ui.headless import HeadlessUI


class TextArgs(BaseModel):
    text: str = Field(..., description="Database query text.")


@pytest.mark.parametrize("extra_path_chars", [0, 240])
def test_small_context_keeps_discovery_and_verification(
    extra_path_chars: int,
) -> None:
    # Reproduce the CI macOS provider's 501-token core-system allocation.
    workspace = Path(
        "/private/var/folders/ab/abcdefghijklmnopqrstuvwx/T/pytest-of-runner/"
        "pytest-0/test_default_runtime_discovers2"
    )
    if extra_path_chars:
        workspace /= "nested-" + "x" * extra_path_chars
    prompt = _default_system_prompt(workspace, native_tools=True, search_tools=True)
    fitted = ContextBudgetAllocator(
        max_context_tokens=4_096, completion_reserve=1_024
    ).fit_text(prompt, limit=501, count_tokens=lambda text: max(1, len(text) // 4))

    assert "next provider iteration" in fitted.text
    assert "Check requested behavior and edge cases" in fitted.text
    assert "never claim unrun tests" in fitted.text
    assert fitted.truncated is False


class DummyTool(BaseTool):
    args_schema = TextArgs

    def __init__(self, guard: SafetyGuard, name: str, description: str) -> None:
        super().__init__(guard)
        self.name = name
        self.description = description

    async def run(self, **kwargs: Any) -> ToolResult:
        args = TextArgs(**kwargs)
        return ToolResult(success=True, output=f"ran {self.name}: {args.text}")


def test_large_catalog_keeps_compact_core_and_searchable_remainder(tmp_path) -> None:
    guard = SafetyGuard(tmp_path)
    catalog: dict[str, BaseTool] = {}
    search = SearchToolsTool(guard, lambda: catalog, threshold=8)
    catalog[search.name] = search
    for name in ESSENTIAL_TOOL_NAMES:
        catalog[name] = DummyTool(guard, name, f"Essential {name} tool.")
    for index in range(40):
        name = f"optional_integration_{index}"
        catalog[name] = DummyTool(guard, name, f"Optional integration {index}.")

    visible = search.visible_tools(catalog)

    assert len(catalog) > search.threshold
    assert set(visible) == {*ESSENTIAL_TOOL_NAMES, search.name}
    assert len(visible) == 10
    assert len(visible) < len(catalog)


@pytest.mark.asyncio
async def test_default_edit_tool_is_exact_replacement_and_patch_is_discoverable(
    tmp_path,
) -> None:
    assert "replace_file_content" in ESSENTIAL_TOOL_NAMES
    assert "apply_patch" not in ESSENTIAL_TOOL_NAMES

    guard = SafetyGuard(tmp_path)
    catalog: dict[str, BaseTool] = {}
    search = SearchToolsTool(guard, lambda: catalog, threshold=8)
    catalog[search.name] = search
    for name in ESSENTIAL_TOOL_NAMES:
        catalog[name] = DummyTool(guard, name, f"Essential {name} tool.")
    catalog["apply_patch"] = DummyTool(
        guard, "apply_patch", "Apply a git-style unified diff to code."
    )

    assert "apply_patch" not in search.visible_tools(catalog)
    result = await search.run(query="apply_patch")
    assert result.success is True
    assert "apply_patch" in search.visible_tools(catalog)


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("schedule a reminder", "manage_automation"),
        ("pause a reminder", "manage_automation"),
        ("list scheduled tasks", "list_automations"),
        ("list upcoming reminders", "list_automations"),
    ],
)
@pytest.mark.asyncio
async def test_automation_tools_are_discoverable_by_common_task_intents(
    tmp_path, query: str, expected: str
) -> None:
    guard = SafetyGuard(tmp_path)
    catalog: dict[str, BaseTool] = {}
    search = SearchToolsTool(guard, lambda: catalog, threshold=1)
    catalog.update(
        {
            search.name: search,
            "list_automations": ListAutomationsTool(guard, tmp_path / "automations.db"),
            "manage_automation": ManageAutomationTool(guard, tmp_path / "automations.db"),
        }
    )

    assert set(search.visible_tools(catalog)) == {"search_tools"}
    result = await search.run(query=query, limit=3)
    names = [item["name"] for item in json.loads(result.output)["tools"]]

    assert expected in names
    assert expected in search.visible_tools(catalog)


@pytest.mark.asyncio
async def test_tool_search_ranks_activates_and_resets_exact_schemas(tmp_path) -> None:
    guard = SafetyGuard(tmp_path)
    catalog: dict[str, BaseTool] = {}
    search = SearchToolsTool(guard, lambda: catalog, threshold=2)
    database = DummyTool(guard, "database_query", "Run a SQL database query.")
    unrelated = DummyTool(guard, "send_email", "Send a message.")
    catalog.update(
        {
            search.name: search,
            database.name: database,
            unrelated.name: unrelated,
        }
    )

    assert set(search.visible_tools(catalog)) == {"search_tools"}
    result = await search.run(query="database SQL", limit=1)
    payload = json.loads(result.output)

    assert result.success is True
    assert payload["tools"] == [
        {
            "name": "database_query",
            "description": "Run a SQL database query.",
            "input_schema": database.json_schema(),
        }
    ]
    assert set(search.visible_tools(catalog)) == {
        "search_tools",
        "database_query",
    }
    search.reset_activations()
    assert set(search.visible_tools(catalog)) == {"search_tools"}

    with pytest.raises(ValueError, match="cannot be blank"):
        await search.run(query="   ")


@pytest.mark.asyncio
async def test_tool_search_activations_use_bounded_lru_window(tmp_path) -> None:
    guard = SafetyGuard(tmp_path)
    catalog: dict[str, BaseTool] = {}
    search = SearchToolsTool(
        guard,
        lambda: catalog,
        threshold=1,
        max_activations=2,
    )
    first = DummyTool(guard, "first_database", "First database integration")
    second = DummyTool(guard, "second_database", "Second database integration")
    third = DummyTool(guard, "third_database", "Third database integration")
    catalog.update(
        {
            search.name: search,
            first.name: first,
            second.name: second,
            third.name: third,
        }
    )

    await search.run(query="first database", limit=1)
    await search.run(query="second database", limit=1)
    await search.run(query="first database", limit=1)
    await search.run(query="third database", limit=1)

    assert search.activated_names == {first.name, third.name}
    assert set(search.visible_tools(catalog)) == {
        search.name,
        first.name,
        third.name,
    }


@pytest.mark.asyncio
async def test_tool_search_never_advertises_matches_evicted_in_same_result(
    tmp_path: Path,
) -> None:
    guard = SafetyGuard(tmp_path)
    catalog: dict[str, BaseTool] = {}
    search = SearchToolsTool(
        guard, lambda: catalog, threshold=1, max_activations=2
    )
    catalog[search.name] = search
    for name in ("alpha_remote", "beta_remote", "gamma_remote"):
        catalog[name] = DummyTool(guard, name, "Remote integration service")

    result = await search.run(query="remote integration", limit=3)
    payload = json.loads(result.output)
    names = {item["name"] for item in payload["tools"]}

    assert result.success and result.truncated
    assert names == {"alpha_remote", "beta_remote"}
    assert payload["omitted_matches"] == 1
    assert "activation" in payload["note"]
    assert names == search.activated_names
    assert set(search.visible_tools(catalog)) == {search.name, *names}


@pytest.mark.asyncio
async def test_tool_search_uses_bounded_search_schema_and_summarizes_large_match(
    tmp_path,
) -> None:
    guard = SafetyGuard(tmp_path)

    class LargeSchemaTool(DummyTool):
        def __init__(self) -> None:
            super().__init__(guard, "large_remote", "Large remote integration")
            self._schema = {
                "type": "object",
                "properties": {
                    "needle_field": {
                        "type": "string",
                        "description": "needle searchable metadata",
                    },
                    "payload": {
                        "type": "string",
                        "description": "x" * 20_000,
                    },
                },
                "required": ["needle_field"],
            }

        def search_schema(self) -> dict[str, Any]:
            return self._schema

        def json_schema(self) -> dict[str, Any]:
            raise AssertionError("search must not copy the provider-facing schema")

    tool = LargeSchemaTool()
    catalog: dict[str, BaseTool] = {}
    search = SearchToolsTool(guard, lambda: catalog, threshold=1)
    catalog.update({search.name: search, tool.name: tool})

    result = await search.run(query="needle", limit=1)
    payload = json.loads(result.output)

    assert result.success is True
    assert payload["tools"] == [
        {
            "name": tool.name,
            "description": tool.description,
            "schema_truncated": True,
            "schema_summary": {
                "type": "object",
                "properties": ["needle_field", "payload"],
                "required": ["needle_field"],
            },
        }
    ]
    assert tool.name in search.activated_names
    assert tool.name in search.visible_tools(catalog)
    assert len(result.output.encode("utf-8")) < 16_000


def test_tool_search_rejects_invalid_activation_limit(tmp_path) -> None:
    guard = SafetyGuard(tmp_path)

    with pytest.raises(ValueError, match="activation limit"):
        SearchToolsTool(guard, lambda: {}, max_activations=0)


class SearchFlowProvider(ProviderABC):
    model_name = "search-flow"
    _ash_declared_capabilities = ProviderCapabilities(native_tools=True)

    def __init__(self) -> None:
        self.calls = 0
        self.tool_names: list[set[str]] = []

    def count_tokens(self, text: str) -> int:
        return len(text)

    async def stream_chat(self, messages, temperature=0.0, tools=None):
        self.calls += 1
        names = {item["function"]["name"] for item in (tools or [])}
        self.tool_names.append(names)
        if self.calls == 1:
            assert names == {"search_tools"}
            yield StreamChunk(
                native_tool_calls=[
                    {
                        "id": "search-call",
                        "name": "search_tools",
                        "arguments": {"query": "hidden database", "limit": 1},
                    }
                ],
                is_done=True,
            )
        elif self.calls == 2:
            assert names == {"search_tools", "hidden_database"}
            yield StreamChunk(
                native_tool_calls=[
                    {
                        "id": "hidden-call",
                        "name": "hidden_database",
                        "arguments": {"text": "select one"},
                    }
                ],
                is_done=True,
            )
        else:
            yield StreamChunk(content="tool search complete", is_done=True)


class ScriptedDiscoveryProvider(ProviderABC):
    model_name = "intent-discovery"

    def __init__(
        self,
        query: str,
        expected_tool: str | None,
        context_window: int | None,
        *,
        native_tools: bool = True,
    ) -> None:
        self.query = query
        self.expected_tool = expected_tool
        capabilities: dict[str, Any] = {"native_tools": native_tools}
        if context_window is not None:
            capabilities.update(
                context_window=context_window,
                max_input_tokens=context_window - 1_024,
                max_output_tokens=1_024,
            )
        self._ash_declared_capabilities = ProviderCapabilities(**capabilities)
        self.calls = 0
        self.tool_names: list[set[str]] = []
        self.tool_schemas: list[dict[str, dict[str, Any]]] = []
        self.initial_system_prompt = ""

    def count_tokens(self, text: str) -> int:
        return max(1, len(text) // 4)

    async def stream_chat(self, messages, temperature=0.0, tools=None):
        self.calls += 1
        names = {item["function"]["name"] for item in (tools or [])}
        self.tool_names.append(names)
        self.tool_schemas.append(
            {
                item["function"]["name"]: item["function"]["parameters"]
                for item in (tools or [])
            }
        )
        if self.calls == 1:
            self.initial_system_prompt = messages[0]["content"]
            yield StreamChunk(
                native_tool_calls=[
                    {
                        "id": "discover-intent",
                        "name": "search_tools",
                        "arguments": {"query": self.query},
                    }
                ],
                is_done=True,
            )
        else:
            if self.expected_tool is not None:
                assert self.expected_tool in names
            yield StreamChunk(content="discovery complete", is_done=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "configured_window, provider_window, native_tools, promoted",
    [
        (4_096, 4_096, True, False),
        (16_384, 8_192, True, False),
        (65_536, 4_096, True, False),
        (65_536, None, True, False),
        (65_536, 65_536, True, True),
        (65_536, 65_536, False, True),
    ],
)
async def test_large_context_coding_tools_fit_effective_provider_window(
    tmp_path,
    configured_window: int,
    provider_window: int | None,
    native_tools: bool,
    promoted: bool,
) -> None:
    guard = SafetyGuard(tmp_path)
    from ash.tools.filesystem import ReadFileTool

    catalog: dict[str, BaseTool] = {}
    search = SearchToolsTool(guard, lambda: catalog, threshold=12)
    catalog[search.name] = search
    for name in ESSENTIAL_TOOL_NAMES:
        catalog[name] = (
            ReadFileTool(guard)
            if name == "read_file"
            else DummyTool(guard, name, f"Essential {name} tool")
        )
    for name in ("git_diff", "apply_patch"):
        catalog[name] = DummyTool(guard, name, f"Review or edit with {name}")
    catalog["replace_file_edits"] = ReplaceFileEditsTool(guard)
    for index in range(32):
        name = f"optional_tool_{index}"
        catalog[name] = DummyTool(guard, name, "Optional integration")

    config = AshConfig(
        model="local/intent-discovery", workspace_root=tmp_path,
        db_directory=tmp_path / "db", max_context_tokens=configured_window,
        max_completion_tokens=1_024, memory_backend="off",
        tool_search_threshold=12,
    )
    provider = ScriptedDiscoveryProvider(
        "git diff", None, provider_window, native_tools=native_tools
    )
    loop = AshLoop(
        SessionStore(tmp_path / "coding-budget.db"),
        provider,
        guard, HeadlessUI(output_format="text", stream=io.StringIO()),
        tmp_path, tools=catalog, config=config,
    )
    names = set(loop._provider_tools())
    expected = {*ESSENTIAL_TOOL_NAMES, "search_tools"}
    budget = loop._resolve_request_token_budget()
    assert budget is not None
    if budget.input_limit >= 24_576:
        expected.add("git_diff")
    if promoted:
        expected.add("replace_file_edits")
    assert names == expected
    assert search.activated_names == set()
    schema = loop._tool_schema_payload(loop._provider_tools())
    schema_names = {
        item["function"]["name"] if native_tools else item["name"]
        for item in schema
    }
    assert schema_names == expected
    session = await loop.start_session()
    messages = loop._build_messages(session)
    large_prompt = budget.input_limit >= 24_576
    assert ("Prefer focused symbol searches" in messages[0]["content"]) is large_prompt
    if large_prompt:
        assert "git_diff" in messages[0]["content"]
        assert LARGE_CONTEXT_CODING_GUIDANCE in messages[0]["content"]
        assert "replace_file_edits" in messages[0]["content"]
        assert "apply_patch" in messages[0]["content"]
        assert "expected_sha256" in messages[0]["content"]
    assert loop._last_context_tokens <= budget.input_limit
    if promoted:
        provider._ash_declared_capabilities = ProviderCapabilities(
            native_tools=native_tools,
            context_window=4_096,
            max_input_tokens=3_072,
            max_output_tokens=1_024,
        )
        assert "replace_file_edits" not in loop._provider_tools()
        provider._ash_declared_capabilities = ProviderCapabilities(
            native_tools=native_tools,
            context_window=65_536,
            max_input_tokens=64_512,
            max_output_tokens=1_024,
        )
        found = await search.run(query="replace_file_edits", limit=1)
        assert found.success
        assert "replace_file_edits" in search.activated_names
        assert "replace_file_edits" in loop._provider_tools()
        provider._ash_declared_capabilities = ProviderCapabilities(
            native_tools=native_tools,
            context_window=4_096,
            max_input_tokens=3_072,
            max_output_tokens=1_024,
        )
        assert "replace_file_edits" in loop._provider_tools()
    await loop.aclose()


@pytest.mark.asyncio
async def test_contextual_edit_promotion_rejects_a_custom_name_collision(tmp_path) -> None:
    guard = SafetyGuard(tmp_path)
    catalog: dict[str, BaseTool] = {}
    search = SearchToolsTool(guard, lambda: catalog, threshold=1)
    catalog[search.name] = search
    for name in ESSENTIAL_TOOL_NAMES:
        catalog[name] = DummyTool(guard, name, f"Essential {name} tool")
    catalog["replace_file_edits"] = DummyTool(
        guard, "replace_file_edits", "Custom editor with a colliding public name."
    )
    for index in range(4):
        name = f"optional_tool_{index}"
        catalog[name] = DummyTool(guard, name, "Optional integration")

    loop = AshLoop(
        SessionStore(tmp_path / "custom-edit.db"),
        ScriptedDiscoveryProvider("", None, 65_536),
        guard,
        HeadlessUI(output_format="text", stream=io.StringIO()),
        tmp_path,
        tools=catalog,
        config=AshConfig(
            model="local/intent-discovery",
            workspace_root=tmp_path,
            db_directory=tmp_path / "db",
            max_context_tokens=65_536,
            max_completion_tokens=1_024,
            memory_backend="off",
            tool_search_threshold=1,
        ),
    )
    try:
        assert "replace_file_edits" not in loop._provider_tools()
    finally:
        await loop.aclose()


@pytest.mark.asyncio
async def test_contextual_edit_fallback_can_drop_an_unpromised_schema(tmp_path) -> None:
    guard = SafetyGuard(tmp_path)
    catalog: dict[str, BaseTool] = {}
    search = SearchToolsTool(guard, lambda: catalog, threshold=1)
    catalog[search.name] = search
    for name in ESSENTIAL_TOOL_NAMES:
        catalog[name] = DummyTool(guard, name, f"Essential {name} tool")
    catalog["replace_file_edits"] = ReplaceFileEditsTool(guard)
    catalog["optional_database"] = DummyTool(
        guard, "optional_database", "Query an optional database."
    )
    config = AshConfig(
        model="local/intent-discovery",
        workspace_root=tmp_path,
        db_directory=tmp_path / "db",
        max_context_tokens=65_536,
        max_completion_tokens=1_024,
        memory_backend="off",
        tool_search_threshold=1,
    )
    loop = AshLoop(
        SessionStore(tmp_path / "edit-fallback.db"),
        ScriptedDiscoveryProvider("edit file", None, 65_536),
        guard,
        HeadlessUI(output_format="text", stream=io.StringIO()),
        tmp_path,
        tools=catalog,
        config=config,
    )
    try:
        session = await loop.start_session()
        session.messages.append(
            Message(
                role="assistant",
                content="",
                timestamp=datetime.now(UTC),
                metadata={
                    "tool_calls": [
                        {"name": "search_tools"},
                        {"name": "replace_file_edits"},
                    ]
                },
            )
        )
        visible = loop._provider_tools()
        assert "replace_file_edits" in visible
        schema = loop._tool_schema_payload(visible)
        original_schema_tokens = loop._estimate_tool_schema_tokens(schema)
        budget = loop._resolve_request_token_budget()
        assert budget is not None
        error = ContextBudgetExceededError(
            budget.input_limit - original_schema_tokens + 1,
            budget.input_limit - original_schema_tokens,
            protected_current_turn=True,
            provider_replay_state_preserved=True,
            token_estimate=HistoryTokenEstimate(1, 0, 0),
        )
        error.rejection_accounting = {
            "native_tool_schema_tokens": original_schema_tokens,
            "total_input_limit": budget.input_limit,
        }

        reduced = loop._deferred_catalog_fallback(session, error, visible, schema)

        assert reduced is not None
        reduced_tools, reduced_schema = reduced
        assert "replace_file_edits" not in reduced_tools
        assert {
            item["function"]["name"] for item in reduced_schema
        } == set(reduced_tools)
        assert {"search_tools", "replace_file_content", "run_command"} <= set(
            reduced_tools
        )
        assert search.activated_names == set()
    finally:
        await loop.aclose()


@pytest.mark.asyncio
async def test_small_context_full_catalog_mode_remains_explicit(tmp_path) -> None:
    guard = SafetyGuard(tmp_path)
    catalog: dict[str, BaseTool] = {}
    search = SearchToolsTool(guard, lambda: catalog, threshold=0)
    catalog[search.name] = search
    for name in ESSENTIAL_TOOL_NAMES:
        catalog[name] = DummyTool(guard, name, f"Essential {name} tool")
    catalog["replace_file_edits"] = ReplaceFileEditsTool(guard)
    config = AshConfig(
        model="local/intent-discovery",
        workspace_root=tmp_path,
        db_directory=tmp_path / "db",
        max_context_tokens=4_096,
        max_completion_tokens=1_024,
        memory_backend="off",
        tool_search_threshold=0,
    )
    loop = AshLoop(
        SessionStore(tmp_path / "full-catalog.db"),
        ScriptedDiscoveryProvider("", None, 4_096),
        guard,
        HeadlessUI(output_format="text", stream=io.StringIO()),
        tmp_path,
        tools=catalog,
        config=config,
    )
    try:
        assert set(loop._provider_tools()) == set(catalog)
    finally:
        await loop.aclose()


@pytest.mark.asyncio
async def test_real_git_review_tool_is_available_with_large_effective_context(
    tmp_path, monkeypatch,
) -> None:
    """Check real Git/patch schemas rather than only synthetic tool names."""
    from ash.runtime import build_tools

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    config = AshConfig(
        model="local/intent-discovery", workspace_root=tmp_path,
        db_directory=tmp_path / "db", max_context_tokens=65_536,
        max_completion_tokens=1_024, memory_backend="off",
        tool_search_threshold=32,
    )
    guard = SafetyGuard(tmp_path)
    tools = build_tools(
        guard, tmp_path, runtime_config=config,
        provider_factory=lambda *_args, **_kwargs: None,
        agent_db_path=tmp_path / "agents.db",
    )
    loop = AshLoop(
        SessionStore(tmp_path / "large-tools.db"),
        ScriptedDiscoveryProvider("review changes", None, 65_536),
        guard, HeadlessUI(output_format="text", stream=io.StringIO()),
        tmp_path, tools=tools, config=config,
    )
    assert len(tools) > config.tool_search_threshold
    visible = loop._provider_tools()
    assert {"git_diff", "search_tools"} <= visible.keys()
    assert "read_files" not in visible
    assert "apply_patch" not in visible
    discovery = await tools["search_tools"].run(query="read several source files together")
    assert discovery.success
    assert any(
        tool["name"] == "read_files"
        for tool in json.loads(discovery.output)["tools"]
    )
    assert "read_files" in loop._provider_tools()
    schema = loop._tool_schema_payload(visible)
    schemas = {item["function"]["name"]: item for item in schema}
    assert schemas["git_diff"]["function"]["parameters"] == tools[
        "git_diff"
    ].json_schema()
    session = await loop.start_session()
    messages = loop._build_messages(
        session, provider_tools=visible, tool_schema_payload=schema,
    )
    assert "run the explicitly authorized focused test" in messages[0]["content"]
    assert "`search_text` with `files_only=true`" in messages[0]["content"]
    assert "one `file:line` per matching file" in messages[0]["content"]
    assert "read focused ranges only in likely files" in messages[0]["content"]
    assert loop._last_context_tokens <= loop._resolve_request_token_budget().input_limit
    await loop.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "intent",
    [
        "edit multiple files in one operation",
        "multi-file edit",
        "bulk edit files",
        "edit many files together",
        "modify several files together",
        "change three modules at once",
        "refactor across several modules",
        "split a module into several files",
    ],
)
async def test_multifile_edit_intent_discovers_patch_instead_of_file_finder(
    tmp_path: Path, monkeypatch, intent: str,
) -> None:
    """Common coding intent must surface the actual multi-file edit tool."""
    from ash.runtime import build_tools

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    config = AshConfig(
        model="local/intent-discovery", workspace_root=tmp_path,
        db_directory=tmp_path / "db", max_context_tokens=65_536,
        max_completion_tokens=1_024, memory_backend="off",
        tool_search_threshold=32,
    )
    guard = SafetyGuard(tmp_path)
    tools = build_tools(
        guard, tmp_path, runtime_config=config,
        provider_factory=lambda *_args, **_kwargs: None,
        agent_db_path=tmp_path / "agents.db",
    )
    search = tools["search_tools"]
    assert len(tools) > config.tool_search_threshold
    assert "apply_patch" not in search.visible_tools(tools)

    selected = await search.run(query=intent, limit=1)
    assert selected.success
    assert [tool["name"] for tool in json.loads(selected.output)["tools"]] == [
        "apply_patch"
    ]
    assert "apply_patch" in search.visible_tools(tools)

    search.reset_activations()
    selected = await search.run(query="read several source files together", limit=1)
    assert selected.success
    assert [tool["name"] for tool in json.loads(selected.output)["tools"]] == [
        "read_files"
    ]
    assert "apply_patch" not in search.visible_tools(tools)

    selected = await search.run(query="edit several ranges in one file", limit=1)
    assert selected.success
    assert [tool["name"] for tool in json.loads(selected.output)["tools"]] == [
        "replace_file_edits"
    ]
    assert "apply_patch" not in search.visible_tools(tools)


@pytest.mark.parametrize(
    ("intent", "expected"),
    [
        ("inspect implementations across several files", "read_files"),
        ("read the definitions in these two modules", "read_files"),
        ("make changes in 7 source files", "apply_patch"),
        ("fix a bug across two modules", "apply_patch"),
        ("repair two source files", "apply_patch"),
        ("find all call sites of Foo.bar in code", "search_text"),
        ("run the visible tests for my patch", "run_command"),
        ("review changes in several files", "git_diff"),
    ],
)
@pytest.mark.asyncio
async def test_real_catalog_selects_coding_action_not_related_noun(
    tmp_path: Path, intent: str, expected: str,
) -> None:
    """Coding navigation/edit/test requests must select their actual action."""
    from ash.runtime import build_tools

    config = AshConfig(
        model="local/coding-intents", workspace_root=tmp_path,
        db_directory=tmp_path / "db", max_context_tokens=65_536,
        max_completion_tokens=1_024, memory_backend="off",
        tool_search_threshold=32,
    )
    guard = SafetyGuard(tmp_path)
    catalog = build_tools(
        guard, tmp_path, runtime_config=config,
        provider_factory=lambda *_args, **_kwargs: None,
        agent_db_path=tmp_path / "agents.db",
    )
    assert len(catalog) > config.tool_search_threshold
    result = await catalog["search_tools"].run(query=intent, limit=1)
    assert result.success
    assert [item["name"] for item in json.loads(result.output)["tools"]] == [expected]

    if expected == "read_files":
        (tmp_path / "first.py").write_text("ANSWER = 1\n")
        (tmp_path / "second.py").write_text("ANSWER = 2\n")
        actual = await catalog["read_files"].run(files=[
            {"file_path": "first.py"}, {"file_path": "second.py"},
        ])
        assert actual.success
        assert "ANSWER = 1" in actual.output
        assert "ANSWER = 2" in actual.output


@pytest.mark.asyncio
async def test_small_context_does_not_limit_already_visible_tool_catalog(
    tmp_path: Path,
) -> None:
    """Compact disclosure is only necessary when schemas are deferred."""
    guard = SafetyGuard(tmp_path)
    catalog: dict[str, BaseTool] = {}
    search = SearchToolsTool(guard, lambda: catalog, threshold=0)
    catalog.update({
        search.name: search,
        "apply_patch": DummyTool(
            guard, "apply_patch", "Edit multiple files in one operation"
        ),
        "glob_files": DummyTool(
            guard, "glob_files", "Find multiple files in one operation"
        ),
    })
    search.set_activation_budget(lambda _active, _preview: True,
                                 compact_result=lambda: True)
    result = await search.run(query="edit multiple files in one operation", limit=3)
    payload = json.loads(result.output)
    assert result.success and not result.truncated
    assert {item["name"] for item in payload["tools"]} == {
        "apply_patch", "glob_files"
    }
    assert "omitted_matches" not in payload


@pytest.mark.asyncio
async def test_large_context_prefers_checkpoint_review_without_git_and_git_with_marker(
    tmp_path: Path,
) -> None:
    """A non-Git coding project should not advertise a doomed Git diff."""

    guard = SafetyGuard(tmp_path)
    catalog: dict[str, BaseTool] = {}
    search = SearchToolsTool(guard, lambda: catalog, threshold=12)
    catalog[search.name] = search
    for name in ESSENTIAL_TOOL_NAMES:
        catalog[name] = DummyTool(guard, name, f"Essential {name}")
    for name in ("git_diff", "workspace_diff", "apply_patch"):
        catalog[name] = DummyTool(guard, name, f"Review via {name}")
    for index in range(25):
        name = f"optional_{index}"
        catalog[name] = DummyTool(guard, name, "Deferred integration")
    config = AshConfig(
        model="local/intent-discovery", workspace_root=tmp_path,
        db_directory=tmp_path / "db", max_context_tokens=65_536,
        max_completion_tokens=1_024, memory_backend="off",
        tool_search_threshold=12,
    )
    loop = AshLoop(
        SessionStore(tmp_path / "review-selection.db"),
        ScriptedDiscoveryProvider("review edits", None, 65_536),
        guard, HeadlessUI(output_format="text", stream=io.StringIO()),
        tmp_path, tools=catalog, config=config,
    )
    try:
        assert "workspace_diff" in loop._provider_tools()
        assert "git_diff" not in loop._provider_tools()
        loop.permission_policy.set_persistent_rules([PermissionRule.create("deny", "workspace_diff")])
        assert {"git_diff", "workspace_diff"}.isdisjoint(loop._provider_tools())
        (tmp_path / ".git").mkdir()
        assert "git_diff" in loop._provider_tools()
        assert "workspace_diff" not in loop._provider_tools()
        loop.permission_policy.set_persistent_rules([PermissionRule.create("deny", "git_diff")])
        assert {"git_diff", "workspace_diff"}.isdisjoint(loop._provider_tools())
    finally:
        await loop.aclose()


@pytest.mark.asyncio
async def test_context_provenance_reports_frozen_visible_tool_selection(
    tmp_path,
) -> None:
    guard = SafetyGuard(tmp_path)
    catalog: dict[str, BaseTool] = {}
    search = SearchToolsTool(guard, lambda: catalog, threshold=1)
    catalog.update(
        {
            search.name: search,
            "hidden_database": DummyTool(
                guard, "hidden_database", "A database integration."
            ),
            "remote_storage": DummyTool(
                guard, "remote_storage", "A remote storage integration."
            ),
        }
    )
    loop = AshLoop(
        SessionStore(tmp_path / "context-tool-provenance.db"),
        SearchFlowProvider(),
        guard,
        HeadlessUI(output_format="text", stream=io.StringIO()),
        tmp_path,
        tools=catalog,
        config=AshConfig(
            model="local/search-flow",
            workspace_root=tmp_path,
            db_directory=tmp_path / "db",
            max_context_tokens=16_384,
            max_completion_tokens=1_024,
            memory_backend="off",
        ),
    )
    session = await loop.start_session()

    loop._build_messages(session)

    assert loop._last_context_budget is not None
    tool_fragment = next(
        fragment
        for fragment in loop._last_context_budget.fragments
        if fragment.kind is ContextFragmentKind.TOOL_SCHEMA
    )
    metadata = dict(tool_fragment.metadata)
    provenance = _render_context_provenance(loop._last_context_budget)

    assert metadata["tool_count"] == "1"
    assert metadata["registry_tool_count"] == "3"
    assert metadata["deferred_tool_count"] == "2"
    assert metadata["provider_visible_tool_names"] == "search_tools"
    assert "provider_visible_tool_names=search_tools" in provenance
    assert "deferred_tool_count=2" in provenance
    await loop.aclose()


@pytest.mark.asyncio
async def test_loop_exposes_search_match_on_next_iteration_and_budgets_visible_tools(
    tmp_path,
) -> None:
    guard = SafetyGuard(tmp_path)
    catalog: dict[str, BaseTool] = {}
    search = SearchToolsTool(guard, lambda: catalog, threshold=2)
    hidden = DummyTool(guard, "hidden_database", "Hidden database access.")
    other = DummyTool(guard, "other_remote", "Another remote integration.")
    catalog.update({search.name: search, hidden.name: hidden, other.name: other})
    provider = SearchFlowProvider()
    loop = AshLoop(
        SessionStore(tmp_path / "sessions.db"),
        provider,
        guard,
        HeadlessUI(output_format="text", stream=io.StringIO()),
        tmp_path,
        tools=catalog,
        safety_tier="auto_approve",
    )
    await loop.start_session()
    initial_schema_tokens = loop._estimate_tool_schema_tokens()

    response = await loop.run_turn("use the hidden database")

    assert response == "tool search complete"
    assert provider.tool_names == [
        {"search_tools"},
        {"search_tools", "hidden_database"},
        {"search_tools", "hidden_database"},
    ]
    assert loop._estimate_tool_schema_tokens() > initial_schema_tokens
    await loop.start_session()
    assert set(loop._provider_tools()) == {"search_tools"}
    await loop.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_window", [4_096, 65_536])
async def test_broad_tool_discovery_does_not_overflow_small_provider_window(
    tmp_path: Path, provider_window: int,
) -> None:
    """A broad search must not make the very next provider request impossible."""

    workspace = tmp_path / ("nested-" + "x" * 120)
    workspace.mkdir()
    guard = SafetyGuard(workspace)
    catalog: dict[str, BaseTool] = {}
    search = SearchToolsTool(guard, lambda: catalog, threshold=1)
    catalog[search.name] = search

    class VerboseIntegration(DummyTool):
        def search_schema(self) -> dict[str, Any]:
            return self.json_schema()

        def json_schema(self) -> dict[str, Any]:
            return {
                "type": "object",
                "properties": {
                    f"field_{index}": {
                        "type": "string",
                        "description": "Remote service request field for structured records.",
                    }
                    for index in range(24)
                },
            }

    for index in range(18):
        name = f"remote_integration_{index:02d}"
        catalog[name] = VerboseIntegration(
            guard, name, "Use remote integration to inspect records and history."
        )
    provider = ScriptedDiscoveryProvider("remote integration", None, provider_window)
    config = AshConfig(
        model="local/intent-discovery",
        workspace_root=workspace,
        db_directory=workspace / "db",
        max_context_tokens=provider_window,
        max_completion_tokens=1_024,
        memory_backend="off",
        tool_search_threshold=1,
    )
    store = SessionStore(workspace / "many-tools.db")
    loop = AshLoop(
        store,
        provider,
        guard,
        HeadlessUI(output_format="text", stream=io.StringIO()),
        workspace,
        tools=catalog,
        config=config,
    )
    try:
        session = await loop.start_session()
        response = await loop.run_turn("Find the relevant remote integration")
        assert response == "discovery complete"
        assert provider.calls == 2
        found = [
            call
            for call in store.load_session(session.session_id).tool_calls
            if call.tool_name == "search_tools"
        ]
        assert len(found) == 1 and found[0].success
        discovered = json.loads(found[0].result or "{}")
        if provider_window == 4_096:
            assert discovered["omitted_matches"] > 0
            assert "context budget" in discovered["note"]
        else:
            assert "omitted_matches" not in discovered
            assert len(discovered["tools"]) == 8
        declared = {item["name"] for item in discovered["tools"]}
        assert declared <= search.activated_names
        assert declared <= provider.tool_names[1]
        if provider_window == 4_096:
            assert len(provider.tool_names[1]) < 9
    finally:
        await loop.aclose()


@pytest.mark.asyncio
async def test_loop_search_catalog_tracks_runtime_additions_and_removals(
    tmp_path,
) -> None:
    guard = SafetyGuard(tmp_path)
    initial_catalog: dict[str, BaseTool] = {}
    search = SearchToolsTool(guard, lambda: initial_catalog, threshold=1)
    initial_catalog[search.name] = search
    loop = AshLoop(
        SessionStore(tmp_path / "live-search.db"),
        SearchFlowProvider(),
        guard,
        HeadlessUI(output_format="text", stream=io.StringIO()),
        tmp_path,
        tools=initial_catalog,
    )
    late = DummyTool(guard, "late_mcp_tool", "Query a live remote catalog.")
    loop.tools[late.name] = late

    result = await search.run(query="live remote", limit=1)
    assert json.loads(result.output)["tools"][0]["name"] == late.name
    assert late.name in search.activated_names

    loop.tools.pop(late.name)
    search.prune_activations(set(loop.tools))
    result = await search.run(query="live remote", limit=1)
    assert json.loads(result.output)["tools"] == []
    assert late.name not in search.activated_names
    await loop.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("native_tools", [True, False])
@pytest.mark.parametrize("threshold", [0, 2])
async def test_blanket_denials_hide_tools_from_declarations_and_discovery(
    tmp_path: Path, native_tools: bool, threshold: int,
) -> None:
    guard = SafetyGuard(tmp_path)
    catalog = {
        name: DummyTool(guard, name, name)
        for name in ("list_dir", "workspace_diff", "read_file", "replace_file_content")
    }
    catalog["replace_file_edits"] = ReplaceFileEditsTool(guard)
    search = SearchToolsTool(guard, lambda: catalog, threshold=threshold)
    catalog[search.name] = search
    provider = ScriptedDiscoveryProvider("no request", None, 65_536, native_tools=native_tools)
    loop = AshLoop(
        SessionStore(tmp_path / "restricted-tools.db"),
        provider, guard, HeadlessUI(output_format="text", stream=io.StringIO()),
        tmp_path, tools=catalog,
        config=AshConfig(workspace_root=tmp_path, max_context_tokens=65_536),
    )
    try:
        # Simulate discovery before the owner restricts the tools; stale activations
        # must not advertise them. A scoped rule does not disable the whole tool.
        await search.run(query="workspace_diff", limit=1)
        old_tools, _ = loop._provider_tool_snapshot()
        assert {"list_dir", "workspace_diff", "replace_file_edits"} <= set(old_tools)
        loop.permission_policy.set_managed_rules([PermissionRule.create("deny", "list_dir")])
        loop.permission_policy.set_persistent_rules([PermissionRule.create("deny", "workspace_diff")])
        loop.permission_policy.add_session_rule(PermissionRule.create("deny", "replace_file_edits"))
        loop.permission_policy.add_session_rule(PermissionRule.create(
            RuleEffect.DENY, "replace_file_content",
            [ArgumentMatcher("text", MatchOperator.EXACT, "protected")],
        ))
        visible, declarations = loop._provider_tool_snapshot()
        assert set(visible) == {"search_tools", "read_file", "replace_file_content"}
        assert loop._provider_tool_schema_names(declarations) == set(visible)
        assert set(loop.tools) == set(catalog)
        result = await search.run(query="workspace_diff", limit=1)
        assert json.loads(result.output)["tools"] == []
        assert "workspace_diff" not in search.activated_names

        session = await loop.start_session()
        [blocked] = await loop._execute_tool_calls(
            [{"call_id": "stale", "name": "list_dir", "arguments": {"text": "."}}],
            session, tools_snapshot=old_tools,
        )
        assert blocked["success"] is False
        calls = loop.session_store.load_session(session.session_id).tool_calls
        assert len(calls) == 1
        assert calls[0].error == "matched deny rule"
        assert not calls[0].approved and not calls[0].dispatched and not calls[0].executed

        [hidden] = await loop._execute_tool_calls(
            [{"call_id": "hidden", "name": "list_dir", "arguments": {"text": "."}}],
            session, tools_snapshot=visible,
        )
        assert hidden["success"] is False
        calls = loop.session_store.load_session(session.session_id).tool_calls
        assert calls[-1].error == "matched deny rule"
        assert not calls[-1].approved and not calls[-1].dispatched and not calls[-1].executed
        log = loop.session_store.list_audit_logs(session.session_id)[-1]
        assert log.action_type == "safety_block"
        assert log.result == "BLOCKED_BY_GUARD"

        loop.permission_policy.set_managed_rules([])
        loop.permission_policy.set_persistent_rules([])
        [not_in_snapshot] = await loop._execute_tool_calls(
            [{"call_id": "unavailable", "name": "list_dir", "arguments": {"text": "."}}],
            session, tools_snapshot=visible,
        )
        assert not_in_snapshot["success"] is False
        calls = loop.session_store.load_session(session.session_id).tool_calls
        assert calls[-1].error == "Unknown tool: list_dir"
        assert not calls[-1].approved and not calls[-1].dispatched and not calls[-1].executed
        assert "list_dir" in loop._provider_tools()
        result = await search.run(query="workspace_diff", limit=1)
        assert json.loads(result.output)["tools"][0]["name"] == "workspace_diff"
        assert "workspace_diff" in loop._provider_tools()
        assert provider.calls == 0
    finally:
        await loop.aclose()


@pytest.mark.asyncio
async def test_iteration_tool_snapshot_survives_live_catalog_removal(tmp_path) -> None:
    guard = SafetyGuard(tmp_path)
    tool = DummyTool(guard, "dynamic_tool", "A changing remote tool.")
    loop = AshLoop(
        SessionStore(tmp_path / "snapshot.db"),
        SearchFlowProvider(),
        guard,
        HeadlessUI(output_format="text", stream=io.StringIO()),
        tmp_path,
        tools={tool.name: tool},
        safety_tier="auto_approve",
    )
    session = await loop.start_session()
    snapshot = dict(loop.tools)
    loop.tools.pop(tool.name)

    results = await loop._execute_tool_calls(
        [
            {
                "call_id": "dynamic-1",
                "name": tool.name,
                "arguments": {"text": "still valid"},
            }
        ],
        session,
        tools_snapshot=snapshot,
    )

    assert results[0]["success"] is True
    assert results[0]["output"] == "ran dynamic_tool: still valid"
    await loop.aclose()


@pytest.mark.parametrize(
    ("intent", "query", "expected_tool", "context_window"),
    [
        (
            "Read the documentation at this public webpage.",
            "read a webpage",
            "web_fetch",
            4_096,
        ),
        (
            "Launch another agent for a focused coding investigation.",
            "launch another agent",
            "spawn_agent",
            4_096,
        ),
        (
            "Hand this focused coding subtask to another agent to work in parallel.",
            "hand this focused coding subtask to another agent to work in parallel",
            "delegate_agents",
            8_192,
        ),
        (
            "Apply several exact replacements to one file atomically.",
            "apply several exact replacements to one file atomically",
            "replace_file_edits",
            8_192,
        ),
        (
            "Edit multiple files in one operation.",
            "edit multiple files in one operation",
            "apply_patch",
            4_096,
        ),
        (
            "Refactor across several modules.",
            "refactor across several modules",
            "apply_patch",
            65_536,
        ),
        (
            "Fill out a browser form.",
            "fill out a browser form",
            "browser_type",
            4_096,
        ),
        (
            "Review my staged and unstaged code changes.",
            "review my staged and unstaged code changes",
            "git_diff",
            4_096,
        ),
        (
            "Run pytest and leave it running so I can check progress.",
            "run pytest and leave it running so I can check progress",
            "background_process",
            4_096,
        ),
        (
            "Wait for my background test process to produce output.",
            "wait for background process output",
            "background_process",
            4_096,
        ),
        (
            "Start a server and keep it running while I edit code.",
            "start server",
            "background_process",
            4_096,
        ),
        (
            "Show the current Git patch.",
            "get git patch",
            "git_diff",
            4_096,
        ),
        (
            "Show me a plan before making changes.",
            "show me a plan before making changes",
            None,
            4_096,
        ),
        ("Undo my last change.", "undo my last change", None, 4_096),
        (
            "Find a connected MCP action to create an issue.",
            "find a connected MCP action to create an issue",
            None,
            4_096,
        ),
    ],
)
@pytest.mark.asyncio
async def test_default_runtime_discovers_tools_for_natural_language_intents(
    tmp_path,
    monkeypatch,
    intent: str,
    query: str,
    expected_tool: str | None,
    context_window: int,
) -> None:
    from ash.runtime import build_tools

    if intent.startswith("Run pytest and leave it running"):
        # macOS CI uses a deeply nested /private/var/folders test workspace.
        # Its real project path must still fit the protected 4K discovery turn.
        tmp_path = tmp_path / ("deep-project-" + "x" * 72)
        tmp_path.mkdir()

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    config = AshConfig(
        model="local/intent-discovery",
        workspace_root=tmp_path,
        db_directory=tmp_path / "db",
        max_context_tokens=16_384,
        max_completion_tokens=1_024,
        memory_backend="off",
        tool_search_threshold=32,
    )
    guard = SafetyGuard(tmp_path)

    def unexpected_provider_factory(*_args, **_kwargs):
        raise AssertionError("discovery evaluation does not call provider tools")

    catalog = build_tools(
        guard,
        tmp_path,
        runtime_config=config,
        provider_factory=unexpected_provider_factory,
        agent_db_path=tmp_path / "agents.db",
    )
    provider = ScriptedDiscoveryProvider(query, expected_tool, context_window)
    store = SessionStore(tmp_path / "intent-discovery.db")
    loop = AshLoop(
        store,
        provider,
        guard,
        HeadlessUI(output_format="text", stream=io.StringIO()),
        tmp_path,
        tools=catalog,
        config=config,
    )

    assert len(catalog) > config.tool_search_threshold
    initial_payload = loop._tool_schema_payload()
    initial_names = {item["function"]["name"] for item in initial_payload}
    assert initial_names == {*ESSENTIAL_TOOL_NAMES, "search_tools"}

    session = await loop.start_session()
    response = await loop.run_turn(intent)

    assert response == "discovery complete"
    assert provider.tool_names[0] == initial_names
    assert (
        provider.tool_schemas[0]["search_tools"]
        == catalog["search_tools"].json_schema()
    )
    if expected_tool is None:
        assert provider.tool_names[1] == initial_names
        assert not catalog["search_tools"].activated_names
    else:
        assert expected_tool in provider.tool_names[1]
        assert expected_tool in catalog["search_tools"].activated_names
        if expected_tool == "background_process":
            assert "apply_patch" not in provider.tool_names[1]
        assert (
            provider.tool_schemas[1][expected_tool]
            == catalog[expected_tool].json_schema()
        )
        discovered = next(
            item
            for item in store.load_session(session.session_id).tool_calls
            if item.tool_name == "search_tools"
        )
        matched = next(
            item
            for item in json.loads(discovered.result or "{}")["tools"]
            if item["name"] == expected_tool
        )
        if context_window == 4_096:
            # The next native-tool request carries the full declaration. Keep
            # the compact discovery result to its name in the tightest window.
            assert matched == {"name": expected_tool}
        if expected_tool == "apply_patch" and context_window == 4_096:
            search_result = json.loads(discovered.result or "{}")
            assert [item["name"] for item in search_result["tools"]] == [
                "apply_patch"
            ]
            assert search_result["omitted_matches"] > 0
        # This scripted native provider receives the exact schema above on
        # the next iteration, for every effective context size. Do not also
        # retain a duplicate in the persisted discovery response.
        assert "input_schema" not in matched
        assert "schema_summary" not in matched
        assert "schema_truncated" not in matched
    assert "search_tools" in provider.initial_system_prompt
    assert "next provider iteration" in provider.initial_system_prompt.casefold()
    assert "concrete tool actions" in provider.initial_system_prompt.casefold()
    assert "Check requested behavior and edge cases" in provider.initial_system_prompt
    await loop.aclose()


@pytest.mark.asyncio
async def test_discovery_recovers_a_distinctive_name_term_from_natural_language(
    tmp_path,
) -> None:
    """Extra conversational words must not hide an exact catalog-name term."""
    guard = SafetyGuard(tmp_path)
    catalog: dict[str, BaseTool] = {}
    search = SearchToolsTool(guard, lambda: catalog, threshold=1)
    catalog.update(
        {
            search.name: search,
            "spawn_agent": DummyTool(
                guard,
                "spawn_agent",
                "Run a bounded provider-backed worker on a focused subtask.",
            ),
            "send_email": DummyTool(guard, "send_email", "Send an email."),
        }
    )

    result = await search.run(query="launch another agent")
    assert [item["name"] for item in json.loads(result.output)["tools"]] == [
        "spawn_agent"
    ]
    assert "spawn_agent" in search.visible_tools(catalog)


@pytest.mark.asyncio
async def test_webpage_read_intent_discovers_web_fetch_without_a_model_call(
    tmp_path,
) -> None:
    """The advertised tool should match how developers ask to read a URL."""
    from ash.tools.web import WebFetchTool

    guard = SafetyGuard(tmp_path)
    catalog: dict[str, BaseTool] = {}
    search = SearchToolsTool(guard, lambda: catalog, threshold=1)
    catalog.update(
        {
            search.name: search,
            "web_fetch": WebFetchTool(guard),
            "send_email": DummyTool(guard, "send_email", "Send an email."),
        }
    )

    result = await search.run(query="read a webpage")
    assert [item["name"] for item in json.loads(result.output)["tools"]] == [
        "web_fetch"
    ]
    assert "web_fetch" in search.visible_tools(catalog)


@pytest.mark.asyncio
async def test_one_term_name_fallback_does_not_pollute_stronger_matches(
    tmp_path,
) -> None:
    guard = SafetyGuard(tmp_path)
    catalog: dict[str, BaseTool] = {}
    search = SearchToolsTool(guard, lambda: catalog, threshold=1)
    catalog.update(
        {
            search.name: search,
            "audit_lookup": DummyTool(
                guard, "audit_lookup", "Inspect history of changes to your files."
            ),
            "history_backup": DummyTool(
                guard, "history_backup", "Store a recovery archive."
            ),
        }
    )

    result = await search.run(query="inspect history of changes")
    assert [item["name"] for item in json.loads(result.output)["tools"]] == [
        "audit_lookup"
    ]


@pytest.mark.asyncio
async def test_discovery_schema_omission_tracks_provider_declarations(tmp_path: Path) -> None:
    guard = SafetyGuard(tmp_path)
    catalog: dict[str, BaseTool] = {}
    search = SearchToolsTool(guard, lambda: catalog, threshold=1)
    tool = DummyTool(guard, "database_query", "Run a SQL database query.")
    catalog.update({search.name: search, tool.name: tool})
    native = True
    search.set_activation_budget(lambda _active, _preview: True,
                                 schemas_in_declarations=lambda: native)
    result = await search.run(query=tool.name, limit=1)
    assert json.loads(result.output)["tools"] == [
        {"name": tool.name, "description": tool.description}
    ]
    assert tool.name in search.visible_tools(catalog)
    native = False
    result = await search.run(query=tool.name, limit=1)
    assert json.loads(result.output)["tools"] == [
        {"name": tool.name, "description": tool.description,
         "input_schema": tool.json_schema()}
    ]
