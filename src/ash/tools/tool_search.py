"""Deferred provider tool discovery for large runtime inventories."""

from __future__ import annotations

import json
import re
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from itertools import islice
from typing import Any

from pydantic import BaseModel, Field, field_validator

from ash.core.redaction import redact_text
from ash.safety.guard import SafetyGuard
from ash.tools.base import BaseTool, ToolResult, count_output_tokens


ESSENTIAL_TOOL_NAMES = frozenset(
    {
        "activate_skill",
        "ask_user",
        "git_status",
        "list_dir",
        "read_file",
        "replace_file_content",
        "run_command",
        "search_text",
        "write_file",
    }
)
MAX_ACTIVATED_TOOL_SCHEMAS = 64
MAX_TOOL_SEARCH_SCHEMA_TEXT_CHARS = 8_192
MAX_TOOL_SEARCH_SCHEMA_NODES = 512
MAX_TOOL_SEARCH_EXACT_SCHEMA_BYTES = 8 * 1024
MAX_TOOL_SEARCH_DESCRIPTION_CHARS = 2_048
MAX_TOOL_SEARCH_SUMMARY_FIELDS = 32
MAX_TOOL_SEARCH_SUMMARY_FIELD_CHARS = 128
_SEARCH_WORD_PATTERN = re.compile(r"[a-z0-9]+")
_SEARCH_STOP_WORDS = frozenset(
    """
    a an and are as at be before by can could did do does for from had has have how i in
    into is it its leave making me my of on or our out please so that the their them then
    show there these they this those to up use we were what when where which who
    will with would you your action actions tool tools
    """.split()
)
_NAME_MATCH_SCORE = 100
_DESCRIPTION_MATCH_SCORE = 30
_SCHEMA_MATCH_SCORE = 10
_EXACT_NAME_MATCH_BOOST = 1_000
_PREFIX_NAME_MATCH_BOOST = 500
_MIN_QUERY_MATCH_TERMS = 2
_MULTIFILE_EDIT_ACTIONS = frozenset(
    {
        "edit", "editing", "modify", "modifying", "change", "changing",
        "update", "updating", "refactor", "refactoring", "split",
        "splitting", "rewrite", "rewriting", "fix", "repair",
    }
)
_MULTIFILE_EDIT_QUANTIFIERS = frozenset(
    {
        "multiple", "multi", "bulk", "many", "several", "two", "three",
        "four", "five", "across", "all",
    }
)
_MULTIFILE_EDIT_TARGETS = frozenset({"files", "modules", "packages"})
_CONTEXT_OMISSION_NOTE = (
    "Some tool schemas exceed the current activation or provider context budget. "
    "Narrow the search or select a model with a larger context."
)


class SearchToolsArgs(BaseModel):
    query: str = Field(..., min_length=1, max_length=200)
    limit: int = Field(8, ge=1, le=20)

    @field_validator("query")
    @classmethod
    def validate_query(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("tool search query cannot be blank")
        return normalized


class SearchToolsTool(BaseTool):
    name = "search_tools"
    description = (
        "Search the available runtime tool catalog and activate exact schemas for "
        "the best matches."
    )
    args_schema = SearchToolsArgs

    def __init__(
        self,
        safety_guard: SafetyGuard,
        catalog: Callable[[], dict[str, BaseTool]],
        *,
        threshold: int = 32,
        max_activations: int = MAX_ACTIVATED_TOOL_SCHEMAS,
    ) -> None:
        super().__init__(safety_guard)
        if not 0 <= threshold <= 1000:
            raise ValueError("tool search threshold must be between 0 and 1000")
        if not 1 <= max_activations <= 1000:
            raise ValueError("tool search activation limit must be between 1 and 1000")
        self._catalog = catalog
        self.threshold = threshold
        self.max_activations = max_activations
        self.activated_names: set[str] = set()
        self._activation_order: deque[str] = deque()
        self._activation_fits: Callable[[set[str], str], bool] | None = None
        self._compact_result: Callable[[], bool] | None = None
        self._schemas_in_declarations: Callable[[], bool] | None = None

    def set_activation_budget(
        self,
        fits: Callable[[set[str], str], bool],
        *,
        compact_result: Callable[[], bool] | None = None,
        schemas_in_declarations: Callable[[], bool] | None = None,
    ) -> None:
        """Bind the owning provider's schema and search-result token budget."""

        self._activation_fits = fits
        self._compact_result = compact_result
        self._schemas_in_declarations = schemas_in_declarations

    async def run(self, **kwargs: Any) -> ToolResult:
        args = SearchToolsArgs(**kwargs)
        catalog = self._catalog()
        self.prune_activations(set(catalog))
        matches = _rank_tools(catalog, args.query, args.limit)
        selected: list[tuple[str, BaseTool]] = []
        selected_metadata: list[dict[str, Any]] = []
        selected_names: set[str] = set()
        omitted = 0
        order = deque(self._activation_order)
        query = redact_text(args.query)
        deferred_catalog = self.threshold > 0 and len(catalog) > self.threshold
        compact_result = bool(self._compact_result and self._compact_result())
        # Native calls receive exact declarations on the following request.
        # Avoid retaining a second copy in immutable tool-result history, even
        # in a large context window. The tiny-window match limit below is a
        # separate concern; do not silently discard useful larger-window matches.
        omit_schema = compact_result or bool(
            self._schemas_in_declarations and self._schemas_in_declarations()
        )
        if (
            deferred_catalog
            and compact_result
            and _is_multifile_edit_intent(_search_words(args.query))
        ):
            # The actual 4K input window cannot retain the patch schema plus
            # unrelated file-finder schemas and their protected search result.
            # Return the best edit tool now; other tools remain discoverable.
            omitted = max(0, len(matches) - 1)
            matches = matches[:1]
        for name, tool, _ in matches:
            metadata = _search_result_tool(
                name,
                tool,
                include_schema=not omit_schema,
                include_description=not compact_result,
            )
            candidate_order = deque(item for item in order if item != name)
            candidate_order.append(name)
            preview = (
                json.dumps(
                    {
                        "query": query,
                        "tools": [*selected_metadata, metadata],
                        "omitted_matches": len(matches),
                        "note": _CONTEXT_OMISSION_NOTE,
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                )
                if deferred_catalog and self._activation_fits is not None
                else ""
            )

            def over_budget(active: deque[str]) -> bool:
                return len(active) > self.max_activations or bool(
                    preview
                    and self._activation_fits is not None
                    and not self._activation_fits(set(active), preview)
                )

            while over_budget(candidate_order):
                # Do not evict a match already promised in this response.
                oldest = next(
                    (
                        item
                        for item in candidate_order
                        if item not in selected_names and item != name
                    ),
                    None,
                )
                if oldest is None:
                    break
                candidate_order.remove(oldest)
            if over_budget(candidate_order):
                omitted += 1
                continue
            order = candidate_order
            selected.append((name, tool))
            selected_names.add(name)
            selected_metadata.append(metadata)
        self._activation_order = order
        self.activated_names = set(order)
        payload: dict[str, Any] = {
            "query": query,
            "tools": selected_metadata,
        }
        if omitted:
            payload["omitted_matches"] = omitted
            payload["note"] = _CONTEXT_OMISSION_NOTE
        output = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        self.emit_event(
            {
                "type": "tool.search.completed",
                "query": query,
                "matches": [name for name, _ in selected],
                "omitted_matches": omitted,
            }
        )
        return ToolResult(
            success=True,
            output=output,
            truncated=bool(omitted),
            token_count=count_output_tokens(output),
        )

    def visible_tools(self, catalog: dict[str, BaseTool]) -> dict[str, BaseTool]:
        if self.threshold == 0 or len(catalog) <= self.threshold:
            return catalog
        visible_names = ESSENTIAL_TOOL_NAMES | self.activated_names | {self.name}
        return {name: tool for name, tool in catalog.items() if name in visible_names}

    def reset_activations(self) -> None:
        self.activated_names.clear()
        self._activation_order.clear()

    def set_catalog_provider(
        self, catalog: Callable[[], dict[str, BaseTool]]
    ) -> None:
        """Bind discovery to the owning runtime's live tool inventory."""

        self._catalog = catalog

    def prune_activations(self, available_names: set[str]) -> None:
        self.activated_names.intersection_update(available_names)
        self._activation_order = deque(
            name
            for name in self._activation_order
            if name in self.activated_names
        )


def _rank_tools(
    catalog: dict[str, BaseTool],
    query: str,
    limit: int,
) -> list[tuple[str, BaseTool, int]]:
    normalized = query.strip().casefold()
    terms = tuple(
        dict.fromkeys(
            term
            for term in _SEARCH_WORD_PATTERN.findall(normalized)
            if term not in _SEARCH_STOP_WORDS
        )
    )
    normalized_name_query = re.sub(r"\s+", "_", normalized)
    # A request to modify several source files should find the multi-file
    # patch editor, not merely a file finder or grouped reader whose names
    # happen to contain the word "files". Require all three parts of intent;
    # read-only and multiple-range-in-one-file queries keep ordinary ranking.
    query_terms = set(terms)
    multi_file_edit = _is_multifile_edit_intent(query_terms)
    change_review = "changes" in query_terms and bool(
        {"review", "inspect"}.intersection(query_terms)
    )
    ranked: list[tuple[str, BaseTool, int]] = []
    name_fallbacks: list[tuple[str, BaseTool, int]] = []
    for name, tool in catalog.items():
        if name == SearchToolsTool.name:
            continue
        normalized_name = name.casefold()
        name_words = _search_words(name)
        description = str(getattr(tool, "description", ""))[
            :MAX_TOOL_SEARCH_DESCRIPTION_CHARS
        ].casefold()
        description_words = _search_words(description)
        schema_words = _search_words(_bounded_schema_search_text(tool.search_schema()))
        score = 0
        matched_terms = 0
        for term in terms:
            if term in name_words:
                score += _NAME_MATCH_SCORE
                matched_terms += 1
            elif term in description_words:
                score += _DESCRIPTION_MATCH_SCORE
                matched_terms += 1
            elif term in schema_words:
                score += _SCHEMA_MATCH_SCORE
                matched_terms += 1
        if name == "apply_patch" and multi_file_edit:
            score += 240
            matched_terms = max(matched_terms, _MIN_QUERY_MATCH_TERMS)
        elif name == "git_diff" and change_review:
            # Reviewing modifications is not the same as reading source files.
            score += 140
            matched_terms = max(matched_terms, _MIN_QUERY_MATCH_TERMS)
        exact_name_query = normalized_name == normalized_name_query
        name_prefix_query = bool(normalized_name_query) and normalized_name.startswith(
            normalized_name_query
        )
        if exact_name_query:
            score += _EXACT_NAME_MATCH_BOOST
        elif name_prefix_query:
            score += _PREFIX_NAME_MATCH_BOOST
        if not score:
            continue
        match = (name, tool, score)
        if (
            len(terms) < _MIN_QUERY_MATCH_TERMS
            or matched_terms >= _MIN_QUERY_MATCH_TERMS
            or name_prefix_query
        ):
            ranked.append(match)
        elif matched_terms == 1 and any(term in name_words for term in terms):
            # Prefer full-query matches. A distinctive tool-name term remains
            # discoverable when a natural-language query includes extra words.
            name_fallbacks.append(match)
    candidates = ranked if ranked else name_fallbacks
    candidates.sort(key=lambda item: (-item[2], item[0]))
    return candidates[:limit]


def _is_multifile_edit_intent(terms: set[str]) -> bool:
    return (
        (
            bool(_MULTIFILE_EDIT_ACTIONS.intersection(terms))
            or {"make", "changes"}.issubset(terms)
        )
        and (
            bool(_MULTIFILE_EDIT_QUANTIFIERS.intersection(terms))
            or any(term.isdecimal() and int(term) > 1 for term in terms)
        )
        and (
            bool(_MULTIFILE_EDIT_TARGETS.intersection(terms))
            or ("multi" in terms and bool({"file", "module"}.intersection(terms)))
        )
    )


def _search_words(value: str) -> set[str]:
    return set(_SEARCH_WORD_PATTERN.findall(value.casefold()))


def _bounded_schema_search_text(schema: Any) -> str:
    """Extract bounded searchable schema text without serializing the full tree."""

    pieces: list[str] = []
    remaining = MAX_TOOL_SEARCH_SCHEMA_TEXT_CHARS
    nodes = 0
    stack: list[Any] = [schema]

    def add(value: Any) -> None:
        nonlocal remaining
        if remaining <= 0:
            return
        text = str(value)
        if not text:
            return
        clipped = text[:remaining]
        pieces.append(clipped)
        remaining -= len(clipped) + 1

    while stack and remaining > 0 and nodes < MAX_TOOL_SEARCH_SCHEMA_NODES:
        current = stack.pop()
        nodes += 1
        if isinstance(current, Mapping):
            children: list[Any] = []
            for key, value in current.items():
                if remaining <= 0 or nodes + len(children) >= MAX_TOOL_SEARCH_SCHEMA_NODES:
                    break
                add(key)
                if isinstance(value, (Mapping, list, tuple)):
                    children.append(value)
                elif isinstance(value, (str, int, float, bool)) or value is None:
                    add(value)
            stack.extend(reversed(children))
        elif isinstance(current, (list, tuple)):
            for value in reversed(current[:MAX_TOOL_SEARCH_SCHEMA_NODES]):
                stack.append(value)
        elif isinstance(current, (str, int, float, bool)) or current is None:
            add(current)
    return " ".join(pieces).casefold()


def _search_result_tool(
    name: str,
    tool: BaseTool,
    *,
    include_schema: bool = True,
    include_description: bool = True,
) -> dict[str, Any]:
    result: dict[str, Any] = {"name": name}
    if include_description:
        description = str(getattr(tool, "description", ""))[
            :MAX_TOOL_SEARCH_DESCRIPTION_CHARS
        ]
        result["description"] = description
    if not include_schema:
        return result
    schema = tool.search_schema()
    encoded = json.dumps(
        schema,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    if len(encoded.encode("utf-8")) <= MAX_TOOL_SEARCH_EXACT_SCHEMA_BYTES:
        result["input_schema"] = schema
        return result
    result["schema_truncated"] = True
    result["schema_summary"] = _schema_summary(schema)
    return result


def _schema_summary(schema: Any) -> dict[str, Any]:
    if not isinstance(schema, Mapping):
        return {"type": type(schema).__name__}
    summary: dict[str, Any] = {}
    schema_type = schema.get("type")
    if isinstance(schema_type, str):
        summary["type"] = schema_type[:MAX_TOOL_SEARCH_SUMMARY_FIELD_CHARS]
    properties = schema.get("properties")
    if isinstance(properties, Mapping):
        summary["properties"] = [
            str(name)[:MAX_TOOL_SEARCH_SUMMARY_FIELD_CHARS]
            for name in islice(properties, MAX_TOOL_SEARCH_SUMMARY_FIELDS)
        ]
    required = schema.get("required")
    if isinstance(required, Sequence) and not isinstance(required, (str, bytes)):
        summary["required"] = [
            str(name)[:MAX_TOOL_SEARCH_SUMMARY_FIELD_CHARS]
            for name in islice(iter(required), MAX_TOOL_SEARCH_SUMMARY_FIELDS)
        ]
    return summary
