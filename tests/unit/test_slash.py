import ast
import inspect
from pathlib import Path

import pytest

import ash.cli as cli_module
from ash.commands.slash import (
    COMMANDS,
    SlashCommand,
    matching_commands,
    parse_slash_command,
    render_help,
)


def test_parse_normal_prompt_returns_none() -> None:
    assert parse_slash_command("fix the tests") is None


def test_parse_alias_and_quoted_argument() -> None:
    command, arguments = parse_slash_command('/rename "release work"')
    assert command.name == "rename"
    assert arguments == ["release work"]

    alias, _ = parse_slash_command("/clear")
    assert alias.name == "new"
    native, native_args = parse_slash_command("/compact-native")
    assert native.name == "compact-native"
    assert native_args == []

    expected_aliases = {
        "/reset": "new",
        "/continue": "resume",
        "/branch": "fork",
        "/checkpoint": "rewind",
        "/compress": "compact",
        "/tasks": "agents",
    }
    for text, canonical in expected_aliases.items():
        parsed, _ = parse_slash_command(text)
        assert parsed.name == canonical



@pytest.mark.parametrize("handoff", [
    "Don't repeat the previous command.",
    'Preserve "quoted  text" and the  spaces.',
    r'Inspect r"\d+" and C:\example\file.',
    '"Fix the two-module issue next"',
    "Unmatched quote: '",
    "First line\nSecond line\twith tab",
])
def test_restart_context_parses_literal_handoff(handoff: str) -> None:
    command, arguments = parse_slash_command("/ReStArT-CoNtExT " + handoff)
    assert command.name == "restart-context"
    assert arguments == [handoff]


def test_restart_context_empty_handoff_and_other_command_syntax() -> None:
    command, arguments = parse_slash_command("/restart-context  ")
    assert command.name == "restart-context"
    assert arguments == []
    command, arguments = parse_slash_command("/restart-context")
    assert command.name == "restart-context"
    assert arguments == []
    with pytest.raises(ValueError, match="Invalid command syntax"):
        parse_slash_command("/rename unmatched '")


def test_unknown_command_has_helpful_error() -> None:
    with pytest.raises(ValueError, match="/help"):
        parse_slash_command("/wat")


def test_unknown_command_suggests_close_match() -> None:
    with pytest.raises(ValueError, match=r"Did you mean /model\?"):
        parse_slash_command("/modle")


def test_help_lists_core_session_commands() -> None:
    rendered = render_help()
    assert "/sessions [search QUERY|prune DAYS]" in rendered
    assert "/rewind [message-count [--files]]" in rendered
    assert "/resume [session]" in rendered
    assert "/restart-context [<handoff-for-next-turn>]" in rendered
    assert "/compact-native" in rendered
    assert "/status" in rendered
    assert "/usage" in rendered
    assert "/settings" in rendered
    assert "/cancel" in rendered
    assert "/retry" in rendered
    assert "/review [worktree|staged|commit REF|branch BASE]" in rendered
    assert "/diff [--staged|--unstaged|--turn] [path]" in rendered
    assert "/copy" in rendered
    assert "/plan [on|off]" in rendered
    assert "/processes [stop JOB_ID]" in rendered
    assert "/goal [pause|resume|clear|OBJECTIVE]" in rendered
    assert "/hooks" in rendered
    assert "/reload-plugins" in rendered
    assert "update NAME" in rendered
    assert "update --all" in rendered
    assert "/help [query]" in rendered
    assert "aliases: /clear, /reset" in rendered
    assert "/capabilities [--refresh]" in rendered
    assert (
        "/memory [status|index PATH|index-workspace [LIMIT]|search QUERY|export|clear]"
        in rendered
    )
    assert max(len(line) for line in rendered.splitlines()) < 140


def test_help_places_long_usage_description_on_next_line() -> None:
    rendered = render_help("mcp")
    lines = rendered.splitlines()

    assert lines[0].startswith("/mcp [status")
    assert any(
        line.startswith("  Inspect, authorize, or reload live MCP servers")
        for line in lines[1:]
    )


def test_help_filters_by_command_alias_and_description() -> None:
    assert "/review [worktree|staged|commit REF|branch BASE]" in render_help("git")
    assert "/diff [--staged|--unstaged|--turn] [path]" in render_help("checkpoint")
    assert "/new" in render_help("clear")
    assert "/exit" in render_help("/quit")
    assert render_help("definitely-not-a-command") == (
        "No slash commands match 'definitely-not-a-command'."
    )


def test_help_search_matches_each_term_across_command_metadata() -> None:
    rendered = render_help("model switch")

    assert "/model [provider/model]" in rendered


@pytest.mark.parametrize(("query", "usage", "command_name"), [
    ("  Previous  Conversation ", "/resume [session]", "resume"),
    ("find saved chats", "/sessions [search QUERY|prune DAYS]", "sessions"),
    ("conversation tree", "/tree", "tree"),
    ("what changed", "/diff [--staged|--unstaged|--turn] [path]", "diff"),
])
def test_help_discovers_commands_by_ordinary_intent(
    query: str, usage: str, command_name: str,
) -> None:
    assert [command.name for command in matching_commands(query)] == [command_name]
    assert render_help(query).startswith(usage)


def test_help_search_words_are_not_command_aliases() -> None:
    with pytest.raises(ValueError, match="Unknown command"):
        parse_slash_command("/previous conversation")
    command, arguments = parse_slash_command("/continue session-id")
    assert command.name == "resume"
    assert arguments == ["session-id"]


def test_help_lists_mcp_authorization_actions() -> None:
    rendered = render_help("mcp")

    assert "/mcp [status [--json]|refresh [SERVER]|login SERVER|logout SERVER|" in rendered
    assert "Inspect, authorize, or reload live MCP servers" in rendered


def test_help_lists_browser_runtime_actions() -> None:
    rendered = render_help("browser")

    assert (
        "/browser [status|inspect [URL]|connect [URL] [--reuse-storage-state]|"
        "disconnect|reset-profile]" in rendered
    )
    assert "Attach or return browser tools at runtime" in rendered


def test_help_can_render_runtime_custom_command_catalog() -> None:
    commands = (
        *COMMANDS,
        SlashCommand(
            "project:review",
            "Review this project's release notes",
            "/project:review [arguments]",
        ),
    )

    rendered = render_help("release", commands=commands)

    assert "/project:review [arguments]" in rendered
    assert "Review this project's release notes" in rendered


def test_every_registered_slash_command_has_a_repl_handler() -> None:
    source_path = Path(inspect.getsourcefile(cli_module) or "")
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    handled: set[str] = set()

    for node in ast.walk(tree):
        if not isinstance(node, ast.Compare):
            continue
        if not isinstance(node.left, ast.Attribute) or node.left.attr != "name":
            continue
        for comparator in node.comparators:
            if isinstance(comparator, ast.Constant) and isinstance(comparator.value, str):
                handled.add(comparator.value)
            elif isinstance(comparator, (ast.Set, ast.Tuple, ast.List)):
                handled.update(
                    element.value
                    for element in comparator.elts
                    if isinstance(element, ast.Constant)
                    and isinstance(element.value, str)
                )

    registered = {command.name for command in COMMANDS}
    assert registered - handled == set()
