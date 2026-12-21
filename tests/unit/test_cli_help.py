from __future__ import annotations

import argparse
import ast
import inspect
from pathlib import Path

import ash.cli as cli_module
import ash.cli_parser as cli_parser_module


def test_one_shot_reasoning_effort_parser_rejects_unknown_values() -> None:
    import pytest

    parser = argparse.ArgumentParser()
    cli_parser_module.configure_parser(parser, "test")
    assert (
        parser.parse_args(
            ["--prompt", "Fix bug", "--reasoning-effort", "xhigh"]
        ).reasoning_effort
        == "xhigh"
    )
    with pytest.raises(SystemExit) as error:
        parser.parse_args(["--prompt", "Fix bug", "--reasoning-effort", "invalid"])
    assert error.value.code == 2


def test_every_cli_subparser_declares_discovery_help() -> None:
    source_path = Path(inspect.getsourcefile(cli_parser_module) or "")
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    missing: list[str] = []

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if not isinstance(node.func, ast.Attribute) or node.func.attr != "add_parser":
            continue
        if any(keyword.arg == "help" for keyword in node.keywords):
            continue
        name = ast.unparse(node.args[0]) if node.args else "<unknown>"
        missing.append(f"line {node.lineno}: {name}")

    assert missing == []


def test_every_top_level_cli_command_has_a_dispatch_handler() -> None:
    parser_source_path = Path(inspect.getsourcefile(cli_parser_module) or "")
    cli_source_path = Path(inspect.getsourcefile(cli_module) or "")
    parser_tree = ast.parse(parser_source_path.read_text(encoding="utf-8"))
    cli_tree = ast.parse(cli_source_path.read_text(encoding="utf-8"))
    registered: set[str] = set()
    handled: set[str] = set()

    for node in ast.walk(parser_tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "add_parser"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "subparsers"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            registered.add(node.args[0].value)

    for node in ast.walk(cli_tree):
        if not isinstance(node, ast.Compare):
            continue
        left = node.left
        if not (
            isinstance(left, ast.Attribute)
            and isinstance(left.value, ast.Name)
            and left.value.id == "args"
            and left.attr == "command"
        ):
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

    assert registered - handled == set()


def test_top_level_help_explains_how_to_find_a_session_to_resume(capsys) -> None:
    import pytest

    with pytest.raises(SystemExit) as stopped:
        cli_module.main(["--help"])

    assert stopped.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert "Find and inspect saved sessions" in help_text
    assert "Use 'ash sessions list' to find IDs." in help_text


def test_sessions_help_explains_project_scope_and_how_to_reopen(capsys) -> None:
    import pytest

    with pytest.raises(SystemExit) as stopped:
        cli_module.main(["sessions", "--help"])

    assert stopped.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert "List shows sessions from the current project by default." in help_text
    assert "Include saved sessions from all projects when listing" in help_text
    assert "ash --resume SESSION_ID" in help_text
    assert "from the same project" in help_text


def test_continue_help_explains_saved_work_preference(capsys) -> None:
    import pytest

    with pytest.raises(SystemExit) as stopped:
        cli_module.main(["--help"])

    assert stopped.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    continue_help = help_text.split("-c, --continue", 1)[1].split("-r ", 1)[0]
    assert "Continue this project's most recently updated session with saved work." in continue_help
    assert "If none has saved work, continue the most recently updated session." in continue_help
