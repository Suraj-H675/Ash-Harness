"""Tree-sitter-backed structural code-navigation tools."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from ash.repo.repomap import RepoMap
from ash.safety.guard import SafetyGuard
from ash.tools.base import (
    BaseTool,
    ToolExecutionContract,
    ToolOutputBudget,
    ToolResult,
    count_output_tokens,
)


class SymbolQueryArgs(BaseModel):
    query: str = Field(..., min_length=1, max_length=256)
    case_sensitive: bool = True
    path_glob: str | None = Field(
        None,
        max_length=512,
        description="Optional workspace-relative glob such as 'src/**/*.ts'.",
    )
    max_results: int = Field(100, ge=1, le=500)


def _incomplete_index_note(incomplete: bool) -> str:
    if not incomplete:
        return ""
    return (
        "\n[Repository index incomplete: some source files may not have been indexed. "
        "Use search_text or glob_files to search beyond the index.]"
    )


def _structural_result(
    lines: list[str],
    empty_message: str,
    *,
    truncated: bool,
    incomplete: bool,
    budget: ToolOutputBudget | None,
) -> ToolResult:
    """Bound whole location lines before they enter protected tool history."""

    def build(selected: list[str], context_limited: bool) -> ToolResult:
        output = "\n".join(selected) if lines else empty_message
        output += _incomplete_index_note(incomplete)
        if context_limited:
            note = "[context budget truncated structural results"
            if truncated:
                note += "; requested result limit also reached"
            note += "; narrow the query or path_glob to continue.]"
            output += ("\n" if output else "") + note
        return ToolResult(
            success=True,
            output=output,
            token_count=count_output_tokens(output),
            truncated=truncated or incomplete or context_limited,
        )

    if budget is not None:
        return budget.fit_lines(lines, build)
    return build(lines, False)


class FindSymbolTool(BaseTool):
    name = "find_symbol"
    execution_contract = ToolExecutionContract(parallel_safe=True)
    description = (
        "Find exact class, type, function, and method definitions using the "
        "workspace Tree-sitter index. It covers supported parser languages only; "
        "a clean miss does not cover unsupported extensions. Multiple matches "
        "are ambiguous candidates; check all returned locations before assuming "
        "a unique definition. Multi-line definitions include indexed end_line for focused reads; "
        "re-read source before editing."
    )
    args_schema = SymbolQueryArgs

    def __init__(self, safety_guard: SafetyGuard, repo_map: RepoMap) -> None:
        super().__init__(safety_guard)
        self.repo_map = repo_map

    async def run(self, **kwargs: Any) -> ToolResult:
        args = SymbolQueryArgs(**kwargs)
        matches = self.repo_map.find_definitions(
            args.query,
            case_sensitive=args.case_sensitive,
            path_glob=args.path_glob,
            limit=args.max_results + 1,
        )
        truncated = len(matches) > args.max_results
        matches = matches[: args.max_results]
        incomplete = self.repo_map.query_incomplete(args.path_glob)
        scope = " in indexed files" if incomplete else ""
        lines: list[str] = []
        for item in matches:
            path = self._relative_path(item.file_path)
            parent = f" in {item.parent}" if item.parent else ""
            end = f" end_line={item.end_line}" if item.end_line > item.start_line else ""
            lines.append(
                f"{path}:{item.start_line}: {item.kind} {item.name}{parent} "
                f"[{item.language}]{end}"
            )
        return _structural_result(
            lines, f"No definitions found{scope} for {args.query!r}.",
            truncated=truncated, incomplete=incomplete, budget=self.output_budget,
        )

    def _relative_path(self, path: str) -> str:
        try:
            return (
                Path(path).resolve().relative_to(self.repo_map.project_root).as_posix()
            )
        except ValueError:
            return path


class FindReferencesTool(BaseTool):
    name = "find_references"
    execution_contract = ToolExecutionContract(parallel_safe=True)
    description = (
        "Find structural identifier uses while excluding declarations, comments, "
        "and string literals. Matches are same-name candidates and are not "
        "resolved to a specific declaration. It covers supported parser "
        "languages only; a clean miss does not cover unsupported extensions."
    )
    args_schema = SymbolQueryArgs

    def __init__(self, safety_guard: SafetyGuard, repo_map: RepoMap) -> None:
        super().__init__(safety_guard)
        self.repo_map = repo_map

    async def run(self, **kwargs: Any) -> ToolResult:
        args = SymbolQueryArgs(**kwargs)
        matches = self.repo_map.find_references(
            args.query,
            case_sensitive=args.case_sensitive,
            path_glob=args.path_glob,
            limit=args.max_results + 1,
        )
        truncated = len(matches) > args.max_results
        matches = matches[: args.max_results]
        incomplete = self.repo_map.query_incomplete(args.path_glob)
        scope = " in indexed files" if incomplete else ""
        lines = [
            (
                f"{self._relative_path(item.file_path)}:"
                f"{item.start_line}:{item.start_column}: {item.name} "
                f"[{item.language}]"
            )
            for item in matches
        ]
        return _structural_result(
            lines, f"No references found{scope} for {args.query!r}.",
            truncated=truncated, incomplete=incomplete, budget=self.output_budget,
        )

    def _relative_path(self, path: str) -> str:
        try:
            return (
                Path(path).resolve().relative_to(self.repo_map.project_root).as_posix()
            )
        except ValueError:
            return path
