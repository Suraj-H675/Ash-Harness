from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from ash.cli import main
from ash.commands.permissions import (
    build_argument_matchers,
    render_permission_grants,
    render_permission_modes,
)
from ash.safety.grants import MatchOperator, load_permission_rules, load_tool_grants, set_tool_grant
from ash.safety.policy import PermissionPolicy, PolicyAction


def test_permission_mode_guide_is_plain_language_and_machine_readable() -> None:
    human = render_permission_modes("interactive")
    assert "interactive (current)" in human
    assert "Read-only tools run automatically" in human
    assert "auto_approve" in human
    assert "aggregate sandbox resource containment" in human
    assert "dry_run" in human

    payload = json.loads(render_permission_modes("plan", json_output=True))
    assert payload["current_mode"] == "plan"
    assert [item["mode"] for item in payload["modes"]] == [
        "interactive",
        "auto_edit",
        "plan",
        "auto_approve",
        "dry_run",
    ]
    assert next(item for item in payload["modes"] if item["mode"] == "plan")[
        "current"
    ] is True


def test_permissions_cli_explains_modes_without_mutating_rules(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    home = tmp_path / "home"
    workspace = tmp_path / "repo"
    workspace.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(workspace)

    assert main(["permissions", "modes", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["current_mode"] == "interactive"
    assert len(payload["modes"]) == 5
    assert load_permission_rules(workspace) == []


@pytest.mark.parametrize(
    "action",
    [
        ["status"],
        ["modes"],
        ["allow", "read_file"],
        ["ask", "read_file"],
        ["deny", "read_file"],
        ["revoke", "read_file"],
        ["remove", "example-rule"],
        ["clear", "--yes"],
    ],
)
def test_permissions_json_option_is_preserved_across_subcommands(action: list[str]) -> None:
    import argparse

    from ash.cli_parser import configure_parser

    parser = argparse.ArgumentParser()
    configure_parser(parser, "test")
    assert parser.parse_args(["permissions", "--json", *action]).json is True
    assert parser.parse_args(["permissions", *action, "--json"]).json is True
    assert parser.parse_args(["permissions", "--json", *action, "--json"]).json is True
    assert parser.parse_args(["permissions", *action]).json is False


def test_permission_grant_renderer_emits_json(tmp_path: Path) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()

    payload = json.loads(
        render_permission_grants(
            workspace,
            {"run_command", "write_file"},
            json_output=True,
        )
    )

    assert payload["workspace"] == str(workspace.resolve())
    assert payload["persistent_grants"] == ["run_command", "write_file"]


def test_permissions_cli_status_allow_and_revoke(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    home = tmp_path / "home"
    workspace = tmp_path / "repo"
    workspace.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(workspace)

    assert main(["permissions", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["persistent_grants"] == []

    assert main(["permissions", "allow", "run_command", "--json"]) == 0
    allow_payload = json.loads(capsys.readouterr().out)
    assert allow_payload["persistent_grants"] == ["run_command"]
    assert load_tool_grants(workspace) == {"run_command"}

    assert main(["permissions", "revoke", "run_command", "--json"]) == 0
    revoke_payload = json.loads(capsys.readouterr().out)
    assert revoke_payload["persistent_grants"] == []
    assert load_tool_grants(workspace) == set()


def test_permissions_cli_clear_requires_confirmation(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    home = tmp_path / "home"
    workspace = tmp_path / "repo"
    workspace.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(workspace)
    set_tool_grant(workspace, "run_command", True)

    assert main(["permissions", "clear"]) == 2
    assert load_tool_grants(workspace) == {"run_command"}
    assert "cancelled" in capsys.readouterr().err

    assert main(["permissions", "clear", "--yes", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["persistent_grants"] == []
    assert load_tool_grants(workspace) == set()


@pytest.mark.parametrize("response", [EOFError, KeyboardInterrupt])
def test_permissions_cli_clear_handles_closed_input_and_interrupt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    response: type[BaseException],
) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("ASH_WORKSPACE_ROOT", str(workspace))
    monkeypatch.chdir(workspace)
    assert main(["permissions", "deny", "read_file", "--json"]) == 0
    capsys.readouterr()
    before = load_permission_rules(workspace)
    assert [rule.effect.value for rule in before] == ["deny"]
    monkeypatch.setattr("sys.stdin", SimpleNamespace(isatty=lambda: True))

    def cancelled(prompt: str) -> str:
        assert prompt == (
            f"Clear all saved user permission rules for {workspace.resolve()} "
            "(allow, ask and deny)? Managed policy stays in place. [y/N] "
        )
        raise response

    monkeypatch.setattr("builtins.input", cancelled)
    try:
        code = main(["permissions", "clear"])
    except KeyboardInterrupt:
        pytest.fail("Ctrl+C escaped the confirmation prompt")
    assert code == (130 if response is KeyboardInterrupt else 2)
    output = capsys.readouterr()
    assert "Permission grant clear cancelled." in output.err
    assert "Traceback" not in output.out + output.err
    assert load_permission_rules(workspace) == before


def test_permissions_cli_rejects_invalid_tool_name(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    home = tmp_path / "home"
    workspace = tmp_path / "repo"
    workspace.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(workspace)

    assert main(["permissions", "allow", "bad name"]) == 2
    assert "tool name" in capsys.readouterr().err


def test_permissions_cli_manages_scoped_rules_by_stable_id(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    home = tmp_path / "home"
    workspace = tmp_path / "repo"
    workspace.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(workspace)

    assert (
        main(
            [
                "permissions",
                "allow",
                "run_command",
                "--command-prefix",
                "pytest",
                "--json",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    allow_rule = payload["rules"][0]
    assert allow_rule["effect"] == "allow"
    assert allow_rule["matches"][0]["operator"] == "command_prefix"

    rules = load_permission_rules(workspace)
    policy = PermissionPolicy("interactive", persistent_rules=rules)
    assert (
        policy.evaluate("run_command", {"command_line": "pytest -q"}).action
        == PolicyAction.ALLOW
    )
    assert (
        policy.evaluate(
            "run_command", {"command_line": "pytest -q && echo unsafe"}
        ).action
        == PolicyAction.ASK
    )


def test_permissions_cli_persists_safe_suffix_rule_and_enforces_it(
    tmp_path: Path,
    monkeypatch,
) -> None:
    home = tmp_path / "home"
    workspace = tmp_path / "repo"
    workspace.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(workspace)

    assert (
        main(
            [
                "permissions",
                "allow",
                "read_file",
                "--suffix",
                "file_path=.MD",
                "--json",
            ]
        )
        == 0
    )

    rules = load_permission_rules(workspace)
    policy = PermissionPolicy("interactive", persistent_rules=rules)
    assert (
        policy.evaluate("read_file", {"file_path": "docs/README.md"}).action
        == PolicyAction.ALLOW
    )
    assert (
        policy.evaluate("read_file", {"file_path": "docs/secrets.env"}).action
        == PolicyAction.ALLOW
    )
    assert (
        rules[0].matches(
            "read_file",
            {"file_path": "docs/README.md"},
        )
        is True
    )


def test_permissions_cli_combines_path_prefix_and_suffix_on_same_argument(
    tmp_path: Path,
    monkeypatch,
) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(workspace)

    assert (
        main(
            [
                "permissions",
                "allow",
                "write_file",
                "--path-prefix",
                "file_path=docs",
                "--suffix",
                "file_path=.md",
                "--json",
            ]
        )
        == 0
    )

    policy = PermissionPolicy(
        "interactive",
        persistent_rules=load_permission_rules(workspace),
    )
    assert (
        policy.evaluate("write_file", {"file_path": "docs/guide.md"}).action
        == PolicyAction.ALLOW
    )
    assert (
        policy.evaluate("write_file", {"file_path": "docs/guide.txt"}).action
        == PolicyAction.ASK
    )
    assert (
        policy.evaluate("write_file", {"file_path": "README.md"}).action
        == PolicyAction.ASK
    )


def test_permissions_cli_persists_path_glob_rule_and_enforces_it(
    tmp_path: Path,
    monkeypatch,
) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(workspace)

    assert (
        main(
            [
                "permissions",
                "allow",
                "write_file",
                "--path-glob",
                "file_path=packages/*/README.md",
                "--json",
            ]
        )
        == 0
    )

    rules = load_permission_rules(workspace)
    assert rules[0].matchers[0].operator == MatchOperator.PATH_GLOB
    policy = PermissionPolicy("interactive", persistent_rules=rules)
    assert (
        policy.evaluate(
            "write_file", {"file_path": "packages/core/README.md"}
        ).action
        == PolicyAction.ALLOW
    )
    assert (
        policy.evaluate(
            "write_file", {"file_path": "packages/core/README.txt"}
        ).action
        == PolicyAction.ASK
    )
    assert (
        rules[0].matches(
            "write_file", {"file_path": "packages/core/README.txt"}
        )
        is False
    )


def test_permissions_cli_suffix_rule_is_rejected_for_non_path_argument(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    home = tmp_path / "home"
    workspace = tmp_path / "repo"
    workspace.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(workspace)

    assert main(["permissions", "allow", "read_file", "--suffix", "content=.md"]) == 2


def test_permissions_cli_contains_rule_scopes_text_arguments(
    tmp_path: Path,
    monkeypatch,
) -> None:
    home = tmp_path / "home"
    workspace = tmp_path / "repo"
    workspace.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(workspace)

    assert (
        main(
            [
                "permissions",
                "deny",
                "lsp",
                "--contains",
                "operation=workspace",
                "--json",
            ]
        )
        == 0
    )

    policy = PermissionPolicy(
        "interactive",
        persistent_rules=load_permission_rules(workspace),
    )
    assert (
        policy.evaluate("lsp", {"operation": "workspaceSymbol"}).action
        == PolicyAction.DENY
    )
    assert (
        policy.evaluate("lsp", {"operation": "definition"}).action == PolicyAction.ALLOW
    )


def test_permissions_cli_contains_rejects_blank_and_oversized_values(
    tmp_path,
    monkeypatch,
    capsys,
) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(workspace)

    assert main(["permissions", "deny", "lsp", "--contains", "operation="]) == 2
    assert "--contains requires ARGUMENT=VALUE" in capsys.readouterr().err

    assert (
        main(["permissions", "deny", "lsp", "--contains", "operation= ", "--json"]) == 2
    )
    assert "requires a non-empty string" in capsys.readouterr().err


def test_permissions_cli_maximum_rule_scopes_numeric_arguments(
    tmp_path: Path,
    monkeypatch,
) -> None:
    home = tmp_path / "home"
    workspace = tmp_path / "repo"
    workspace.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(workspace)

    assert (
        main(
            [
                "permissions",
                "allow",
                "web_fetch",
                "--maximum",
                "max_chars=1000",
                "--json",
            ]
        )
        == 0
    )

    policy = PermissionPolicy(
        "interactive",
        persistent_rules=load_permission_rules(workspace),
    )
    bounded = policy.evaluate(
        "web_fetch", {"url": "https://example.com", "max_chars": 1000}
    )
    unbounded = policy.evaluate(
        "web_fetch", {"url": "https://example.com", "max_chars": 1001}
    )
    invalid = policy.evaluate(
        "web_fetch", {"url": "https://example.com", "max_chars": True}
    )

    assert bounded.action == PolicyAction.ALLOW
    assert unbounded.action == PolicyAction.ASK
    assert invalid.action == PolicyAction.ASK


def test_permissions_cli_rejects_invalid_maximum_values(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    home = tmp_path / "home"
    workspace = tmp_path / "repo"
    workspace.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(workspace)

    assert main(["permissions", "allow", "lsp", "--maximum", "line=abc"]) == 2
    assert "must be an integer" in capsys.readouterr().err
    assert main(["permissions", "allow", "lsp", "--maximum", "line=0"]) == 2
    assert "positive integer" in capsys.readouterr().err


def test_permissions_cli_in_rule_scopes_enum_arguments(
    tmp_path: Path,
    monkeypatch,
) -> None:
    home = tmp_path / "home"
    workspace = tmp_path / "repo"
    workspace.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(workspace)

    assert (
        main(
            [
                "permissions",
                "allow",
                "lsp",
                "--in",
                'operation=["status","definition"]',
                "--json",
            ]
        )
        == 0
    )

    policy = PermissionPolicy(
        "interactive",
        persistent_rules=load_permission_rules(workspace),
    )
    allowed = policy.evaluate("lsp", {"operation": "definition"})
    invalid_type = policy.evaluate("lsp", {"operation": 1})

    assert allowed.action == PolicyAction.ALLOW
    assert policy.evaluate("lsp", {"operation": "status"}).action == PolicyAction.ALLOW
    assert policy.evaluate("lsp", {"operation": "hover"}).action == PolicyAction.ALLOW
    assert invalid_type.action == PolicyAction.ALLOW


def test_permissions_cli_rejects_invalid_in_sets(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    home = tmp_path / "home"
    workspace = tmp_path / "repo"
    workspace.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(workspace)

    assert main(["permissions", "allow", "lsp", "--in", "operation=status"]) == 2
    assert "must be a JSON array" in capsys.readouterr().err
    assert main(["permissions", "allow", "lsp", "--in", 'operation=["","x"]']) == 2
    assert "non-empty string choices" in capsys.readouterr().err


def test_permissions_cli_deny_exact_rule_remains_managed(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    home = tmp_path / "home"
    workspace = tmp_path / "repo"
    workspace.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(workspace)

    assert (
        main(
            [
                "permissions",
                "allow",
                "run_command",
                "--command-prefix",
                "pytest",
                "--json",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    allow_rule = payload["rules"][0]

    assert (
        main(
            [
                "permissions",
                "deny",
                "write_file",
                "--exact",
                'file_path=".env"',
                "--json",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    deny_rule = next(rule for rule in payload["rules"] if rule["effect"] == "deny")
    policy = PermissionPolicy(
        "auto_approve",
        persistent_rules=load_permission_rules(workspace),
    )
    assert (
        policy.evaluate("write_file", {"file_path": ".env"}).action == PolicyAction.DENY
    )

    assert main(["permissions", "remove", deny_rule["id"], "--json"]) == 0
    remaining = json.loads(capsys.readouterr().out)
    assert [rule["id"] for rule in remaining["rules"]] == [allow_rule["id"]]


def test_permissions_cli_rejects_invalid_scopes(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(workspace)

    assert main(["permissions", "allow", "write_file", "--command-prefix", "git"]) == 2
    assert "only valid for run_command" in capsys.readouterr().err

    assert (
        main(["permissions", "allow", "write_file", "--exact", "file_path=README"]) == 2
    )
    assert "must be JSON" in capsys.readouterr().err


def test_permission_exact_matcher_rejects_duplicate_json_fields() -> None:
    with pytest.raises(ValueError, match="must be JSON"):
        build_argument_matchers(exact=['payload={"x":1,"x":2}'])


def test_interactive_runtime_reports_invalid_permission_policy(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    home = tmp_path / "home"
    workspace = tmp_path / "repo"
    workspace.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("ASH_WORKSPACE_ROOT", str(workspace))
    monkeypatch.setenv("ASH_DB_DIRECTORY", str(home / ".ash" / "db"))
    path = home / ".ash" / "permission-grants.json"
    path.parent.mkdir(parents=True)
    path.write_text("{broken", encoding="utf-8")

    assert main(["-p", "hello"]) == 2
    error = capsys.readouterr().err
    assert "invalid permission policy" in error
    assert "cannot read permission rule file" in error


def test_runtime_permission_mode_changes_are_audit_chained(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from ash.core.session import SessionStore

    home = tmp_path / "home"
    workspace = tmp_path / "repo"
    workspace.mkdir()
    db_dir = home / ".ash" / "db"
    db_dir.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(workspace)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("ASH_WORKSPACE_ROOT", str(workspace))
    monkeypatch.setenv("ASH_DB_DIRECTORY", str(db_dir))

    async def fake_repl(loop, config, sandbox_manager, *, session_id):
        await loop.start_session()
        loop.permission_policy = PermissionPolicy(
            "plan",
            managed_rules=loop.permission_policy.managed_rules,
            persistent_rules=loop.permission_policy.persistent_rules,
            session_rules=loop.permission_policy.session_rules,
        )
        config.safety_tier = "plan"
        if loop.current_session is not None:
            loop.session_store.append_audit_log(
                loop.current_session.session_id,
                action_type="permission_mode",
                target_resource="plan",
                details={"previous_mode": "interactive", "mode": "plan"},
                result="SUCCESS",
            )
        return 0

    monkeypatch.setattr(
        "ash.cli._bootstrap_and_repl",
        fake_repl,
    )

    assert main([]) == 0
    store = SessionStore(db_dir / "sessions.db")
    try:
        session = store.list_sessions(project_path=str(workspace))[0]
        audit = store.list_audit_logs(session.session_id)
        mode_events = [item for item in audit if item.action_type == "permission_mode"]
        assert len(mode_events) == 1
        assert mode_events[0].target_resource == "plan"
        assert mode_events[0].result == "SUCCESS"
        assert store.verify_audit_log(session.session_id) == []
    finally:
        pass


def test_explicit_read_file_boundary_cli_and_deny_precedence(
    tmp_path, monkeypatch, capsys
):
    from ash.safety.grants import (
        ArgumentMatcher,
        MatchOperator,
        PermissionRule,
        RuleEffect,
        load_permission_rules,
    )
    from ash.safety.guard import SafetyGuard
    from ash.safety.policy import PermissionPolicy, PolicyAction

    home, workspace = tmp_path / "home", tmp_path / "repo"
    home.mkdir()
    workspace.mkdir()
    (workspace / "README.md").touch()
    (workspace / "source.py").touch()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(workspace)
    guard = SafetyGuard(workspace)
    assert (
        main(
            [
                "permissions",
                "deny",
                "read_file",
                "--except-files",
                "README.md",
                "source.py",
                "--json",
            ]
        )
        == 0
    )
    rule = load_permission_rules(workspace)[0]
    assert (
        PermissionRule.from_payload(json.loads(capsys.readouterr().out)["rules"][0])
        == rule
    )
    policy = PermissionPolicy("auto_approve", persistent_rules=[rule])

    def action(path, **kw):
        return policy.evaluate("read_file", {"file_path": path}, **kw).action

    assert action("README.md", read_guard=guard) == PolicyAction.ALLOW
    for path in (
        "other",
        "./README.md",
        "../repo/README.md",
        str(workspace / "README.md"),
    ):
        assert action(path, read_guard=guard) == PolicyAction.DENY
    link = workspace / "readme-copy"
    link.hardlink_to(workspace / "README.md")
    assert action("README.md", read_guard=guard) == PolicyAction.DENY
    link.unlink()
    (workspace / "source.py").unlink()
    assert action("source.py", read_guard=guard) == PolicyAction.DENY
    (workspace / "source.py").touch()
    assert action("README.md") == PolicyAction.DENY  # no executing workspace
    assert (
        policy.evaluate("read_files", {"files": [{}]}, read_guard=guard).action
        == PolicyAction.DENY
    )
    assert (
        policy.evaluate("read_files", {}, read_guard=guard).action == PolicyAction.DENY
    )
    second = PermissionRule.create(
        "deny",
        "read_file",
        [
            ArgumentMatcher("file_path", MatchOperator.OUTSIDE_FILES, ["source.py"]),
        ],
    )
    policy.set_managed_rules([second])
    assert action("README.md", read_guard=guard) == PolicyAction.DENY
    assert action("source.py", read_guard=guard) == PolicyAction.ALLOW
    policy.set_managed_rules([PermissionRule.create(RuleEffect.ASK, "read_file")])
    assert action("README.md", read_guard=guard) == PolicyAction.ASK
    assert action("other", read_guard=guard) == PolicyAction.DENY
    policy.set_managed_rules([PermissionRule.create(RuleEffect.DENY, "read_file")])
    assert action("README.md", read_guard=guard) == PolicyAction.DENY
    assert (
        PermissionPolicy().evaluate("read_file", {"file_path": "other"}).action
        == PolicyAction.ALLOW
    )


@pytest.mark.parametrize(
    "name",
    ["../a", "/a", "./a", "a/../b", "a//b", "~/a", "a*", "C:/a", "a\\b", "", "a/."],
)
def test_explicit_file_rule_requires_literal_workspace_names(name):
    from ash.safety.grants import ArgumentMatcher, MatchOperator, PermissionGrantError

    with pytest.raises(PermissionGrantError):
        ArgumentMatcher("file_path", MatchOperator.OUTSIDE_FILES, [name])


def test_except_files_is_only_a_standalone_read_denial():
    from ash.safety.grants import (
        ArgumentMatcher,
        MatchOperator,
        PermissionGrantError,
        PermissionRule,
    )

    m = ArgumentMatcher("file_path", MatchOperator.OUTSIDE_FILES, ["a", "b"])
    for action, tool, matchers in [
        ("allow", "read_file", [m]),
        ("ask", "read_file", [m]),
        ("deny", "run_command", [m]),
        ("deny", "read_file", [m, ArgumentMatcher("max_chars", MatchOperator.MAX, 4)]),
    ]:
        with pytest.raises(PermissionGrantError):
            PermissionRule.create(action, tool, matchers)
