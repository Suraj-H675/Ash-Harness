import asyncio
import json
import os
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from ash.core.goals import GoalState
from ash.core.session import (
    CURRENT_SCHEMA_VERSION,
    TURN_JOURNAL_INPUT_OMITTED,
    Message,
    SessionForkConflictError,
    SessionResolutionError,
    SessionStore,
    SessionStorageError,
    ToolCallRecord,
    get_db_connection,
    write_transaction,
)
from ash.sqlite_utils import preferred_sqlite_journal_mode


def test_provider_replay_state_check_reads_durable_assistant_history(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path / "replay-history.db")
    session = store.create_session(str(tmp_path))
    now = datetime.now(timezone.utc)

    assert store.has_provider_replay_state(session.session_id) is False
    store.save_message(
        session.session_id,
        Message(role="user", content="Previous task", timestamp=now),
    )
    store.save_message(
        session.session_id,
        Message(role="assistant", content="Done", timestamp=now,
                metadata={"provider_state": [], "other": "safe"}),
    )
    assert store.has_provider_replay_state(session.session_id) is False

    store.save_message(
        session.session_id,
        Message(role="assistant", content="Earlier reasoning", timestamp=now,
                metadata={"provider_state": [{
                    "type": "reasoning", "id": "rs-1", "summary": [],
                    "encrypted_content": "opaque-state",
                }]}),
    )
    store.save_message(
        session.session_id,
        Message(role="assistant", content="Latest answer", timestamp=now),
    )
    assert store.has_provider_replay_state(session.session_id) is True


def test_provider_replay_state_check_fails_closed_on_corrupt_assistant_metadata(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path / "replay-corruption.db")
    session = store.create_session(str(tmp_path))
    store.save_message(
        session.session_id,
        Message(role="assistant", content="Stored", timestamp=datetime.now(timezone.utc)),
    )
    with closing(get_db_connection(store.db_path)) as conn, conn:
        conn.execute(
            "UPDATE messages SET metadata_json = ? WHERE session_id = ?",
            ("{invalid", session.session_id),
        )
    with pytest.raises(SessionStorageError):
        store.has_provider_replay_state(session.session_id)


@pytest.mark.parametrize(
    ("owners", "error"),
    [
        ([None], "no verified source model"),
        (["primary/one", "backup/two"], "conflicting source models"),
        (["invalid-owner"], "no verified source model"),
        (["primary/one\nunsafe"], "no verified source model"),
    ],
)
def test_replay_owner_refuses_legacy_conflicted_or_invalid_sources(
    tmp_path: Path, owners: list[str | None], error: str,
) -> None:
    store = SessionStore(tmp_path / "replay-owner.db")
    session = store.create_session(str(tmp_path))
    for idx, owner in enumerate(owners):
        metadata: dict[str, Any] = {
            "provider_state": [{
                "type": "reasoning", "id": f"rs-{idx}", "summary": [],
                "encrypted_content": "opaque",
            }],
        }
        if owner is not None:
            metadata["provider_state_owner"] = owner
        store.save_message(
            session.session_id,
            Message(
                role="assistant", content="prior",
                timestamp=datetime.now(timezone.utc), metadata=metadata,
            ),
        )
    with pytest.raises(RuntimeError, match=error + ".*/restart-context"):
        store.provider_replay_state_owner(session.session_id)


def test_replay_owner_matches_only_consistent_durable_assistant_sources(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path / "consistent-owner.db")
    session = store.create_session(str(tmp_path))
    assert store.provider_replay_state_owner(session.session_id) is None
    for idx in range(3):
        store.save_message(
            session.session_id,
            Message(
                role="assistant", content=f"prior-{idx}",
                timestamp=datetime.now(timezone.utc),
                metadata={
                    "provider_state": [{
                        "type": "reasoning", "id": f"rs-{idx}", "summary": [],
                        "encrypted_content": f"opaque-{idx}",
                    }],
                    "provider_state_owner": "backup/second",
                },
            ),
        )
    assert store.provider_replay_state_owner(session.session_id) == "backup/second"


def test_provider_replay_identity_retains_one_consistent_logical_profile(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path / "consistent-replay-identity.db")
    session = store.create_session(str(tmp_path))
    for idx in range(2):
        store.save_message(
            session.session_id,
            Message(
                role="assistant", content=f"prior-{idx}",
                timestamp=datetime.now(timezone.utc),
                metadata={
                    "provider_state": [{
                        "type": "reasoning", "id": f"rs-{idx}", "summary": [],
                        "encrypted_content": f"opaque-{idx}",
                    }],
                    "provider_state_owner": "openai/gpt-test",
                    "provider_state_credential_profile": "OPENAI_BACKUP",
                },
            ),
        )

    assert store.provider_replay_state_identity(session.session_id) == (
        "openai/gpt-test",
        "OPENAI_BACKUP",
    )


def test_provider_replay_bindings_load_from_durable_metadata(
    tmp_path: Path,
) -> None:
    from ash.providers.openai import OpenAIProvider

    store = SessionStore(tmp_path / "bound-replay-identity.db")
    session = store.create_session(str(tmp_path))
    state = [{
        "type": "reasoning",
        "id": "rs-bound-session",
        "summary": [],
        "encrypted_content": "opaque-session-fixture",
    }]
    secret = secrets.token_urlsafe(48)
    identity = OpenAIProvider(
        model_name="gpt-test",
        api_key=secret,
    ).replay_credential_identity()
    assert identity is not None
    binding = store.provider_replay_state_cipher().bind_credential_identity(
        identity,
        session_scope_id=store.provider_replay_binding_scope_id(
            session.session_id
        ),
        owner="openai/gpt-test",
        profile=None,
        state=state,
    )
    store.save_message(
        session.session_id,
        Message(
            role="assistant",
            content="prior",
            timestamp=datetime.now(timezone.utc),
            metadata={
                "provider_state": state,
                "provider_state_owner": "openai/gpt-test",
                "provider_state_credential_binding": binding,
            },
        ),
    )

    records = SessionStore.open_existing(store.db_path).provider_replay_state_bindings(
        session.session_id
    )
    assert len(records) == 1
    assert records[0].owner == "openai/gpt-test"
    assert records[0].profile is None
    assert records[0].state == state
    assert records[0].binding == binding
    assert secret not in json.dumps(records[0].binding)

    child = store.fork_session(session.session_id)
    reopened = SessionStore.open_existing(store.db_path)
    assert child.root_session_id == session.session_id
    child_records = reopened.provider_replay_state_bindings(child.session_id)
    assert child_records == records
    child_scope_id = reopened.provider_replay_binding_scope_id(child.session_id)
    assert reopened.provider_replay_state_cipher().verify_credential_identity(
        binding,
        identity,
        session_scope_id=child_scope_id,
        owner="openai/gpt-test",
        profile=None,
        state=state,
    )
    assert binding["tag"] not in store.export_session(session.session_id)


def test_legacy_provider_replay_state_requires_explicit_restart(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path / "legacy-replay-identity.db")
    session = store.create_session(str(tmp_path))
    store.save_message(
        session.session_id,
        Message(
            role="assistant",
            content="prior",
            timestamp=datetime.now(timezone.utc),
            metadata={
                "provider_state": [{
                    "type": "reasoning",
                    "id": "rs-legacy-session",
                    "summary": [],
                    "encrypted_content": "opaque-legacy-fixture",
                }],
                "provider_state_owner": "openai/gpt-test",
            },
        ),
    )

    with pytest.raises(RuntimeError, match="verified credential binding.*/restart-context"):
        store.provider_replay_state_bindings(session.session_id)


@pytest.mark.parametrize(
    "profiles",
    [
        ["OPENAI_PRIMARY", "OPENAI_BACKUP"],
        ["OPENAI_BACKUP", None],
        ["OPENAI_BACKUP\nunsafe"],
    ],
)
def test_provider_replay_identity_refuses_conflicting_or_invalid_profiles(
    tmp_path: Path,
    profiles: list[str | None],
) -> None:
    store = SessionStore(tmp_path / "conflicting-replay-identity.db")
    session = store.create_session(str(tmp_path))
    for idx, profile in enumerate(profiles):
        metadata: dict[str, Any] = {
            "provider_state": [
                {
                    "type": "reasoning",
                    "id": f"rs-{idx}",
                    "summary": [],
                    "encrypted_content": "opaque",
                }
            ],
            "provider_state_owner": "openai/gpt-test",
        }
        if profile is not None:
            metadata["provider_state_credential_profile"] = profile
        store.save_message(
            session.session_id,
            Message(
                role="assistant", content="prior",
                timestamp=datetime.now(timezone.utc), metadata=metadata,
            ),
        )
    with pytest.raises(RuntimeError, match="credential profile.*/restart-context"):
        store.provider_replay_state_identity(session.session_id)


@pytest.mark.parametrize(
    "stop_reason", ["token_budget", "iteration_limit", "circuit_breaker"]
)
def test_latest_incomplete_turn_reason_is_from_last_durable_terminal_event(
    tmp_path: Path, stop_reason: str,
) -> None:
    store = SessionStore(tmp_path / "continuity.db")
    session = store.create_session(str(tmp_path))
    store.start_turn(session.session_id, "turn-1", "first request")
    store.complete_turn("turn-1")
    store.save_runtime_events([{
        "type": "turn.completed",
        "session_id": session.session_id,
        "turn_id": "turn-1",
        "stop_reason": stop_reason,
    }])
    assert store.latest_incomplete_turn_reason(session.session_id) == stop_reason

    # Never reach past a more recent started or completed turn.
    store.start_turn(session.session_id, "turn-2", "new task")
    assert store.latest_incomplete_turn_reason(session.session_id) is None
    store.complete_turn("turn-2")
    store.save_runtime_events([{
        "type": "turn.completed",
        "session_id": session.session_id,
        "turn_id": "turn-2",
        "stop_reason": "completed",
    }])
    assert store.latest_incomplete_turn_reason(session.session_id) is None

    store.start_turn(session.session_id, "turn-3", "third request")
    store.complete_turn("turn-3")
    # An absent or unknown terminal event must never revive turn-1's notice.
    assert store.latest_incomplete_turn_reason(session.session_id) is None
    store.save_runtime_events([{
        "type": "turn.completed",
        "session_id": session.session_id,
        "turn_id": "turn-3",
        "stop_reason": "untrusted_unknown_reason",
    }])
    assert store.latest_incomplete_turn_reason(session.session_id) is None


def test_latest_interrupted_turn_has_a_continuity_reason(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "continuity.db")
    session = store.create_session(str(tmp_path))
    store.start_turn(session.session_id, "turn-1", "edit and verify")
    store.interrupt_turn("turn-1")

    assert store.latest_incomplete_turn_reason(session.session_id) == "interrupted"



@pytest.mark.parametrize(
    ("steps", "blocked"),
    [
        ([("edit", True, ""), ("check", False, "test")], True),
        ([("edit", True, ""), ("check", False, "test"),
          ("check", True, "test")], False),
        ([("edit", True, ""), ("check", False, "test"),
          ("check", True, "test"), ("edit", True, "")], True),
        ([("edit", True, ""), ("check", False, "test"),
          ("check", True, "unrelated")], True),
        ([("check", False, "test"), ("edit", True, "")], False),
        ([("edit", True, ""), ("check", None, "test")], True),
        ([("edit", True, ""), ("check", True, "test")], False),
    ],
)
def test_auto_commit_verification_evidence_is_turn_scoped_and_exact(
    tmp_path: Path,
    steps: list[tuple[str, bool | None, str]],
    blocked: bool,
) -> None:
    store = SessionStore(tmp_path / "auto-commit-evidence.db")
    session = store.create_session(str(tmp_path))
    turn_id = "verification-turn"
    store.start_turn(session.session_id, turn_id, "fix and verify")
    for index, (operation, success, command) in enumerate(steps):
        is_check = operation == "check"
        store.save_tool_call(
            session.session_id,
            ToolCallRecord(
                call_id=f"call-{index}",
                tool_name="run_command" if is_check else "write_file",
                arguments=(
                    {"command_line": command} if is_check
                    else {"file_path": "worker.py"}
                ),
                approved=True,
                dispatched=True,
                executed=True,
                success=success,
                exit_code=(0 if success else 1) if is_check and success is not None else None,
                error=None,
                timestamp=datetime.now(timezone.utc),
            ),
            turn_id=turn_id,
        )

    reason = store.auto_commit_verification_blocker(session.session_id, turn_id)
    assert (reason is not None) is blocked
    assert "missing" in (
        store.auto_commit_verification_blocker(session.session_id, "other-turn") or ""
    )


def test_auto_commit_verification_unknown_outcome_cannot_be_cleared_by_retry(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path / "unknown-command.db")
    session = store.create_session(str(tmp_path))
    turn_id = "unknown-command-turn"
    store.start_turn(session.session_id, turn_id, "edit and verify")
    for index, (tool, success) in enumerate((
        ("write_file", True),
        ("run_command", None),
        ("run_command", True),
    )):
        store.save_tool_call(
            session.session_id,
            ToolCallRecord(
                call_id=f"call-{index}", tool_name=tool,
                arguments=(
                    {"command_line": "python3 -m pytest"}
                    if tool == "run_command" else {"file_path": "worker.py"}
                ),
                approved=True, dispatched=True, executed=True,
                success=success,
                exit_code=0 if success and tool == "run_command" else None,
                timestamp=datetime.now(timezone.utc),
            ),
            turn_id=turn_id,
        )
    assert "uncertain" in (
        store.auto_commit_verification_blocker(session.session_id, turn_id) or ""
    )


@pytest.mark.parametrize(
    ("steps", "should_block"),
    [
        (["edit_ok", "check_ok", "edit_unknown"], True),
        (["edit_ok", "edit_unknown", "check_ok"], True),
        (["edit_unknown", "edit_ok", "check_ok"], True),
        (["edit_ok", "check_ok", "patch_unknown"], True),
        (["edit_ok", "check_ok", "edit_failed"], False),
        (["edit_ok", "check_ok", "edit_denied"], False),
        (["edit_ok", "check_ok", "edit_skipped"], True),
    ],
)
def test_auto_commit_never_ignores_unknown_file_effect(
    tmp_path: Path, steps: list[str], should_block: bool,
) -> None:
    """An ambiguous write invalidates the turn's safe auto-commit boundary."""
    store = SessionStore(tmp_path / "unknown-edit.db")
    session = store.create_session(str(tmp_path))
    turn_id = "unknown-edit-turn"
    store.start_turn(session.session_id, turn_id, "edit and verify")
    for index, step in enumerate(steps):
        is_check = step == "check_ok"
        is_patch = step == "patch_unknown"
        is_unknown = step in {"edit_unknown", "patch_unknown", "edit_skipped"}
        is_denied = step == "edit_denied"
        store.save_tool_call(
            session.session_id,
            ToolCallRecord(
                call_id=f"call-{index}",
                tool_name=(
                    "run_command" if is_check else "apply_patch" if is_patch
                    else "write_file"
                ),
                arguments=(
                    {"command_line": "python3 -m pytest"} if is_check
                    else {"patch": "synthetic"} if is_patch
                    else {"file_path": "module.py"}
                ),
                approved=not is_denied,
                dispatched=not is_denied,
                executed=not is_denied and step != "edit_skipped",
                success=None if is_unknown else step not in {"edit_failed", "edit_denied"},
                error="effect uncertain" if is_unknown else None,
                exit_code=0 if is_check else None,
                timestamp=datetime.now(timezone.utc),
            ),
            turn_id=turn_id,
        )

    reason = store.auto_commit_verification_blocker(session.session_id, turn_id)
    assert (reason is not None) is should_block
    if should_block:
        assert "uncertain" in reason.lower()


def test_terminal_tool_persistence_retry_is_idempotent_and_conflicts_are_rejected(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path / "tool-retry.db")
    session = store.create_session(str(tmp_path))
    turn_id = "turn-retry"
    store.start_turn(session.session_id, turn_id, "perform tool call")
    timestamp = datetime.now(timezone.utc)
    record = ToolCallRecord(
        call_id="call-retry",
        tool_name="run_command",
        arguments={"command_line": "echo hello"},
        approved=True,
        executed=True,
        dispatched=True,
        result="hello",
        error=None,
        success=True,
        exit_code=0,
        timestamp=timestamp,
    )
    message = Message(
        role="tool",
        content='{"success":true,"output":"hello"}',
        timestamp=timestamp,
        metadata={"call_id": record.call_id},
    )
    created = store.finalize_tool_call_with_message(
        session.session_id, record, message, turn_id=turn_id
    )
    retried = store.finalize_tool_call_with_message(
        session.session_id, record, message, turn_id=turn_id
    )
    loaded = store.load_session(session.session_id)
    assert len(loaded.tool_calls) == 1
    assert loaded.tool_calls[0].success is True
    assert loaded.tool_calls[0].exit_code == 0
    assert [m.metadata.get("call_id") for m in loaded.messages if m.role == "tool"] == [
        record.call_id
    ]
    assert created is True
    assert retried is False

    with pytest.raises(SessionStorageError, match="conflicting terminal tool"):
        store.finalize_tool_call_with_message(
            session.session_id,
            record.model_copy(update={"result": "different"}),
            message.model_copy(update={"content": "different"}),
            turn_id=turn_id,
        )
    with pytest.raises(SessionStorageError, match="conflicting terminal tool"):
        store.finalize_tool_call_with_message(
            session.session_id,
            record.model_copy(update={"success": False, "exit_code": 1}),
            message,
            turn_id=turn_id,
        )
    preserved = store.load_session(session.session_id)
    assert preserved.tool_calls[0].result == "hello"
    assert len([m for m in preserved.messages if m.role == "tool"]) == 1


def test_turn_journal_does_not_retain_user_input(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "turn-journal-input.db")
    session = store.create_session(str(tmp_path))
    marker = "sk-proj-" + "A" * 32

    store.start_turn(
        session.session_id,
        "turn-private-input",
        f"OPENAI_API_KEY={marker}",
    )

    row = next(
        item
        for item in store.started_turns(session.session_id)
        if item["turn_id"] == "turn-private-input"
    )
    assert row["user_input"] == TURN_JOURNAL_INPUT_OMITTED
    assert marker not in str(row["user_input"])


def test_terminal_tool_persistence_can_retry_after_transaction_rollback(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path / "tool-atomic-retry.db")
    session = store.create_session(str(tmp_path))
    turn_id = "turn-atomic-retry"
    store.start_turn(session.session_id, turn_id, "retry")
    stamp = datetime.now(timezone.utc)
    record = ToolCallRecord(
        call_id="retry-call",
        tool_name="run_command",
        arguments={"command_line": "echo ok"},
        approved=True,
        executed=True,
        dispatched=True,
        result="ok",
        timestamp=stamp,
    )
    message = Message(
        role="tool",
        content='{"success":true,"output":"ok"}',
        timestamp=stamp,
        metadata={"call_id": record.call_id},
    )
    with get_db_connection(store.db_path) as conn:
        conn.executescript(
            "CREATE TRIGGER fail_terminal_message BEFORE INSERT ON messages "
            "WHEN NEW.role = 'tool' BEGIN "
            "SELECT RAISE(ABORT, 'injected terminal message failure'); END;"
        )
    with pytest.raises(
        sqlite3.IntegrityError, match="injected terminal message failure"
    ):
        store.finalize_tool_call_with_message(
            session.session_id, record, message, turn_id=turn_id
        )
    failed = store.load_session(session.session_id)
    assert failed.tool_calls == []
    assert [item for item in failed.messages if item.role == "tool"] == []
    with get_db_connection(store.db_path) as conn:
        conn.execute("DROP TRIGGER fail_terminal_message")
    assert (
        store.finalize_tool_call_with_message(
            session.session_id, record, message, turn_id=turn_id
        )
        is True
    )
    assert (
        store.finalize_tool_call_with_message(
            session.session_id, record, message, turn_id=turn_id
        )
        is False
    )
    restored = store.load_session(session.session_id)
    assert len(restored.tool_calls) == 1
    assert len([item for item in restored.messages if item.role == "tool"]) == 1


def test_terminal_tool_persistence_completes_existing_durable_result(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path / "tool-terminal-no-message.db")
    session = store.create_session(str(tmp_path))
    turn_id = "turn-partial"
    store.start_turn(session.session_id, turn_id, "parallel read")
    stamp = datetime.now(timezone.utc)
    record = ToolCallRecord(
        call_id="partial-call",
        tool_name="read_file",
        arguments={"file_path": "safe.txt"},
        approved=True,
        executed=True,
        dispatched=True,
        result="contents",
        timestamp=stamp,
    )
    store.save_tool_call(session.session_id, record, turn_id=turn_id)
    message = Message(
        role="tool",
        content='{"success":true,"output":"contents"}',
        timestamp=stamp,
        metadata={"call_id": record.call_id},
    )
    assert (
        store.finalize_tool_call_with_message(
            session.session_id, record, message, turn_id=turn_id
        )
        is True
    )
    assert (
        store.finalize_tool_call_with_message(
            session.session_id, record, message, turn_id=turn_id
        )
        is False
    )
    assert (
        len(
            [
                item
                for item in store.load_session(session.session_id).messages
                if item.role == "tool"
            ]
        )
        == 1
    )


def test_session_creation_initializes_required_tables(tmp_path: Path) -> None:
    db_path = tmp_path / "session_store.db"
    store = SessionStore(db_path)

    session = store.create_session(project_path=str(tmp_path))
    loaded = store.load_session(session.session_id)

    assert loaded.session_id == session.session_id
    assert loaded.project_path == str(tmp_path)
    assert loaded.created_at == session.created_at
    assert loaded.messages == []
    assert loaded.tool_calls == []

    with get_db_connection(db_path) as conn:
        table_names = {
            row["name"]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        index_names = {
            row["name"]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            ).fetchall()
        }

    assert {
        "sessions",
        "messages",
        "tool_calls",
        "audit_logs",
        "runtime_events",
        "mcp_task_handles",
    }.issubset(table_names)
    assert {
        "idx_messages_session",
        "idx_tool_calls_session",
        "idx_audit_session",
        "idx_runtime_events_session_sequence",
        "idx_runtime_events_turn_sequence",
    }.issubset(index_names)
    with get_db_connection(db_path) as conn:
        assert (
            conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0]
            == CURRENT_SCHEMA_VERSION
        )
        assert "mcp_tasks" in table_names
        assert {
            "idx_mcp_tasks_session_status",
            "idx_mcp_tasks_session_turn",
            "idx_mcp_task_handles_session_archived",
        }.issubset(index_names)
        audit_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(audit_logs)")
        }
        assert "previous_hash" in audit_columns
        session_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(sessions)")
        }
        assert "total_cache_read_tokens" in session_columns
        assert "context_summary_message_count" in session_columns
        assert "total_cache_write_tokens" in session_columns
        assert "estimated_prompt_tokens" in session_columns
        assert "estimated_completion_tokens" in session_columns
        assert "estimated_cost_usd" in session_columns
        assert "pricing_unknown_turns" in session_columns
        assert "project_key" in session_columns
        assert {
            "parent_session_id",
            "root_session_id",
            "fork_message_count",
            "branch_name",
            "branch_summary",
            "depth",
        }.issubset(session_columns)
        assert {"idx_sessions_parent", "idx_sessions_root_depth"}.issubset(index_names)
        assert "idx_sprints_session_state_created" in index_names
        assert "idx_goals_session_updated" in index_names
        assert "idx_goals_one_current_per_session" in index_names
        assert "goals" in table_names
        assert "turn_id" in {
            row["name"] for row in conn.execute("PRAGMA table_info(messages)")
        }
        assert "turn_id" in {
            row["name"] for row in conn.execute("PRAGMA table_info(tool_calls)")
        }
        assert "usage_json" in {
            row["name"] for row in conn.execute("PRAGMA table_info(turn_journal)")
        }
        assert "recovery_json" in {
            row["name"] for row in conn.execute("PRAGMA table_info(turn_journal)")
        }
        assert "call_id" in {
            row["name"] for row in conn.execute("PRAGMA table_info(file_checkpoints)")
        }


def test_v15_migration_adds_context_summary_message_count(tmp_path: Path) -> None:
    db_path = tmp_path / "v14.db"
    store = SessionStore(db_path)
    session = store.create_session(str(tmp_path))
    store.save_context_summary(session.session_id, "legacy summary")

    with closing(get_db_connection(db_path)) as conn, conn:
        conn.execute("ALTER TABLE sessions DROP COLUMN context_summary_message_count")
        conn.execute("DROP INDEX IF EXISTS idx_sprints_session_state_created")
        conn.execute("DELETE FROM schema_migrations WHERE version >= 15")

    migrated = SessionStore(db_path)

    assert len(
        list(
            tmp_path.glob(
                f"v14.db.before-v{CURRENT_SCHEMA_VERSION}-migration.*.backup"
            )
        )
    ) == 1
    with get_db_connection(db_path) as conn:
        assert conn.execute(
            "SELECT MAX(version) FROM schema_migrations"
        ).fetchone()[0] == CURRENT_SCHEMA_VERSION
        columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(sessions)")
        }
        assert "context_summary_message_count" in columns
        indexes = {
            row["name"]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            )
        }
        assert "idx_sprints_session_state_created" in indexes
    loaded = migrated.load_session(session.session_id)
    assert loaded.context_summary == "legacy summary"
    assert loaded.context_summary_message_count == 0


def test_v16_migration_adds_durable_goals(tmp_path: Path) -> None:
    db_path = tmp_path / "v15.db"
    store = SessionStore(db_path)
    session = store.create_session(str(tmp_path))

    with closing(get_db_connection(db_path)) as conn, conn:
        conn.execute("DROP TABLE goals")
        conn.execute("DELETE FROM schema_migrations WHERE version >= 16")

    migrated = SessionStore(db_path)

    assert len(
        list(
            tmp_path.glob(
                f"v15.db.before-v{CURRENT_SCHEMA_VERSION}-migration.*.backup"
            )
        )
    ) == 1
    with get_db_connection(db_path) as conn:
        assert conn.execute(
            "SELECT MAX(version) FROM schema_migrations"
        ).fetchone()[0] == CURRENT_SCHEMA_VERSION
        assert conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'goals'"
        ).fetchone() is not None
    goal = migrated.create_goal(
        session.session_id,
        "Finish the migration",
        max_continuations=3,
    )
    assert goal.state is GoalState.ACTIVE


def test_v17_migration_marks_historical_usage_pricing_unknown(tmp_path: Path) -> None:
    db_path = tmp_path / "v16.db"
    store = SessionStore(db_path)
    session = store.create_session(str(tmp_path))
    store.save_session_token_stats(session.session_id, 10, 5, 0.01)

    with closing(get_db_connection(db_path)) as conn, conn:
        conn.execute("ALTER TABLE sessions DROP COLUMN pricing_unknown_turns")
        conn.execute("DELETE FROM schema_migrations WHERE version >= 17")

    migrated = SessionStore(db_path)

    assert len(
        list(
            tmp_path.glob(
                f"v16.db.before-v{CURRENT_SCHEMA_VERSION}-migration.*.backup"
            )
        )
    ) == 1
    usage = migrated.get_session_usage(session.session_id)
    assert usage.pricing_unknown_turns == 1
    assert usage.cost_known is False
    with get_db_connection(db_path) as conn:
        assert conn.execute(
            "SELECT MAX(version) FROM schema_migrations"
        ).fetchone()[0] == CURRENT_SCHEMA_VERSION


def test_v19_migration_adds_session_permission_mode_override(tmp_path: Path) -> None:
    db_path = tmp_path / "v18.db"
    store = SessionStore(db_path)
    session = store.create_session(str(tmp_path), model="ollama/test")

    with closing(get_db_connection(db_path)) as conn, conn:
        conn.execute("ALTER TABLE sessions DROP COLUMN permission_mode")
        conn.execute("DELETE FROM schema_migrations WHERE version >= 19")

    migrated = SessionStore(db_path)

    assert len(
        list(
            tmp_path.glob(
                f"v18.db.before-v{CURRENT_SCHEMA_VERSION}-migration.*.backup"
            )
        )
    ) == 1
    with get_db_connection(db_path) as conn:
        assert conn.execute(
            "SELECT MAX(version) FROM schema_migrations"
        ).fetchone()[0] == CURRENT_SCHEMA_VERSION
        columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(sessions)")
        }
        assert "permission_mode" in columns
    loaded = migrated.load_session(session.session_id)
    assert loaded.permission_mode == ""
    assert migrated.session_permission_mode(session.session_id) == ""


def test_current_migration_backup_remains_v16_rollback_state(tmp_path: Path) -> None:
    db_path = tmp_path / "v16.db"
    store = SessionStore(db_path)
    session = store.create_session(str(tmp_path))
    store.save_message(
        session.session_id,
        Message(
            role="user",
            content="rollback compatibility probe",
            timestamp=datetime.now(timezone.utc),
        ),
    )

    conn = get_db_connection(db_path)
    try:
        conn.executescript(
            """
            DROP TRIGGER messages_fts_insert;
            DROP TRIGGER messages_fts_delete;
            DROP TRIGGER messages_fts_update;
            DROP TABLE messages_fts;
            ALTER TABLE sessions DROP COLUMN pricing_unknown_turns;
            DELETE FROM schema_migrations WHERE version >= 17;
            """
        )
        conn.commit()
    finally:
        conn.close()

    SessionStore(db_path)

    backups = list(
        tmp_path.glob(
            f"v16.db.before-v{CURRENT_SCHEMA_VERSION}-migration.*.backup"
        )
    )
    assert len(backups) == 1
    with sqlite3.connect(backups[0]) as backup_conn:
        assert backup_conn.execute(
            "SELECT MAX(version) FROM schema_migrations"
        ).fetchone()[0] == 16
        assert "pricing_unknown_turns" not in {
            row[1] for row in backup_conn.execute("PRAGMA table_info(sessions)")
        }
        assert backup_conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type = 'table' AND name = 'messages_fts'"
        ).fetchone() is None
    with get_db_connection(db_path) as migrated_conn:
        assert migrated_conn.execute(
            "SELECT MAX(version) FROM schema_migrations"
        ).fetchone()[0] == CURRENT_SCHEMA_VERSION
        assert "pricing_unknown_turns" in {
            row[1] for row in migrated_conn.execute("PRAGMA table_info(sessions)")
        }
        assert migrated_conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type = 'table' AND name = 'messages_fts'"
        ).fetchone() is not None


def test_goal_lifecycle_is_durable_bounded_and_redacted(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "goals.db")
    session = store.create_session(str(tmp_path))
    goal = store.create_goal(
        session.session_id,
        "Fix auth with OPENAI_API_KEY=sk-proj-abcdefghijklmnopqrstuvwxyz",
        max_continuations=2,
    )

    assert goal.state is GoalState.ACTIVE
    assert "sk-proj-" not in goal.objective
    assert store.load_current_goal(session.session_id) == goal
    with pytest.raises(ValueError, match="already has a current Goal"):
        store.create_goal(session.session_id, "Second Goal", max_continuations=2)

    goal = store.record_goal_progress(
        goal.goal_id,
        "Observed OPENAI_API_KEY=sk-proj-abcdefghijklmnopqrstuvwxyz in fixture",
    )
    assert "sk-proj-" not in goal.last_evidence

    goal = store.claim_goal_continuation(goal.goal_id)
    assert goal.continuations_used == 1
    assert goal.state is GoalState.ACTIVE
    goal = store.claim_goal_continuation(goal.goal_id)
    assert goal.continuations_used == 2
    assert goal.state is GoalState.ACTIVE
    goal = store.claim_goal_continuation(goal.goal_id)
    assert goal.state is GoalState.BUDGET_LIMITED

    goal = store.resume_current_goal(session.session_id)
    assert goal.state is GoalState.ACTIVE
    assert goal.continuations_used == 0
    goal = store.pause_current_goal(session.session_id)
    assert goal is not None
    assert goal.state is GoalState.PAUSED
    goal = store.resume_current_goal(session.session_id)
    assert goal.state is GoalState.ACTIVE

    completed = store.record_goal_progress(
        goal.goal_id,
        "Targeted tests pass",
        complete=True,
    )
    assert completed.state is GoalState.COMPLETE
    assert completed.completed_at is not None
    assert store.load_current_goal(session.session_id) is None


def test_session_preserves_opaque_provider_replay_state(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "provider-state.db")
    session = store.create_session(str(tmp_path))
    now = datetime.now(timezone.utc)
    replay_state = [
        {
            "type": "reasoning",
            "id": "rs_1",
            "summary": [],
            "status": "completed",
            "encrypted_content": "opaque-encrypted-reasoning",
        }
    ]

    store.save_message(
        session.session_id,
        Message(
            role="assistant",
            content="",
            timestamp=now,
            metadata={"provider_state": replay_state},
        ),
    )

    loaded = store.load_session(session.session_id)
    assert loaded.messages[-1].metadata["provider_state"] == replay_state

    replacement = store.create_goal(
        session.session_id,
        "Follow-up cleanup",
        max_continuations=1,
    )
    cleared = store.clear_current_goal(session.session_id)
    assert cleared.goal_id == replacement.goal_id
    assert cleared.state is GoalState.CLEARED
    assert store.load_current_goal(session.session_id) is None


def test_runtime_session_load_uses_persisted_compaction_window(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions.db")
    session = store.create_session(str(tmp_path))
    for index in range(6):
        store.save_message(
            session.session_id,
            Message(
                role="user" if index % 2 == 0 else "assistant",
                content=f"message-{index}",
                timestamp=datetime.now(timezone.utc),
            ),
        )
    store.save_tool_call(
        session.session_id,
        ToolCallRecord(
            call_id="call-history",
            tool_name="read_file",
            arguments={"file_path": "README.md"},
            approved=True,
            dispatched=True,
            executed=True,
            result="ok",
            timestamp=datetime.now(timezone.utc),
        ),
    )
    store.save_context_summary(
        session.session_id,
        "summary of the first four messages",
        summarized_message_count=4,
    )

    full = store.load_session(session.session_id)
    runtime = store.load_session(session.session_id, runtime_window=True)

    assert [message.content for message in full.messages] == [
        f"message-{index}" for index in range(6)
    ]
    assert len(full.tool_calls) == 1
    assert full.resident_message_offset == 0
    assert full.context_summary_message_count == 4
    assert [message.content for message in runtime.messages] == [
        "message-4",
        "message-5",
    ]
    assert [call.call_id for call in runtime.tool_calls] == ["call-history"]
    assert runtime.resident_message_offset == 4
    assert runtime.context_summary_message_count == 4
    assert runtime.resident_history_is_windowed is True


def test_runtime_session_load_bounds_recent_tool_call_tail(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ash.core.session as session_module

    monkeypatch.setattr(session_module, "MAX_RUNTIME_SESSION_TOOL_CALLS", 2)
    store = SessionStore(tmp_path / "sessions.db")
    session = store.create_session(str(tmp_path))
    for index in range(4):
        store.save_tool_call(
            session.session_id,
            ToolCallRecord(
                call_id=f"call-{index}",
                tool_name="read_file",
                arguments={"file_path": f"{index}.txt"},
                approved=True,
                dispatched=True,
                executed=True,
                result=f"result-{index}",
                timestamp=datetime(2026, 1, 1, 0, 0, index, tzinfo=timezone.utc),
            ),
        )

    runtime = store.load_session(session.session_id, runtime_window=True)
    full = store.load_session(session.session_id)

    assert [call.call_id for call in runtime.tool_calls] == ["call-2", "call-3"]
    assert [call.call_id for call in full.tool_calls] == [
        "call-0",
        "call-1",
        "call-2",
        "call-3",
    ]


def test_mcp_task_state_is_durable_and_updatable(tmp_path: Path) -> None:
    db_path = tmp_path / "session_store.db"
    store = SessionStore(db_path)
    session = store.create_session(project_path=str(tmp_path))
    initial = {
        "taskId": "task-1",
        "status": "working",
        "createdAt": "2026-09-20T00:00:00Z",
        "lastUpdatedAt": "2026-09-20T00:00:01Z",
        "ttlMs": 60_000,
    }
    store.save_mcp_task(
        task_id="task-1",
        session_id=session.session_id,
        turn_id="turn-1",
        call_id="call-1",
        server_name="server",
        remote_tool_name="slow",
        contract_fingerprint="contract",
        server_fingerprint="server-fingerprint",
        protocol_version="2026-07-28",
        task=initial,
        answered_inputs={},
    )
    with get_db_connection(db_path) as conn:
        created_at = conn.execute(
            "SELECT created_at FROM mcp_tasks WHERE task_id = 'task-1'"
        ).fetchone()[0]

    completed = {
        **initial,
        "status": "completed",
        "lastUpdatedAt": "2026-09-20T00:00:02Z",
        "result": {"content": [{"type": "text", "text": "done"}]},
    }
    store.save_mcp_task(
        task_id="task-1",
        session_id=session.session_id,
        turn_id="turn-1",
        call_id="call-1",
        server_name="server",
        remote_tool_name="slow",
        contract_fingerprint="contract",
        server_fingerprint="server-fingerprint",
        protocol_version="2026-07-28",
        task=completed,
        answered_inputs={"approve": "fingerprint"},
    )

    rows = store.list_mcp_tasks(session.session_id)
    assert len(rows) == 1
    row = rows[0]
    assert row["task_id"] == "task-1"
    assert row["status"] == "completed"
    assert row["created_at"] == created_at
    assert row["server_name"] == "server"
    assert row["remote_tool_name"] == "slow"
    assert row["contract_fingerprint"] == "contract"
    assert row["server_fingerprint"] == "server-fingerprint"
    assert row["protocol_version"] == "2026-07-28"
    assert row["task_json"] == json.dumps(
        completed, ensure_ascii=False, sort_keys=True
    )
    assert row["answered_inputs_json"] == json.dumps(
        {"approve": "fingerprint"}, ensure_ascii=False, sort_keys=True
    )

    store.delete_mcp_task("server", "task-1")
    assert store.list_mcp_tasks(session.session_id) == []


def test_ambiguous_mcp_task_archive_is_atomic_and_project_scoped(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "sessions.db"
    store = SessionStore(db_path)
    session = store.create_session(str(tmp_path))
    turn_id = "turn-unknown"
    call_id = "call-unknown"
    store.start_turn(session.session_id, turn_id, "refund an invoice")
    pending = ToolCallRecord(
        call_id=call_id,
        tool_name="mcp__billing__refund",
        arguments={},
        approved=True,
        executed=False,
        dispatched=True,
        timestamp=datetime.now(timezone.utc),
    )
    store.save_tool_call(session.session_id, pending, turn_id=turn_id)
    store.save_mcp_task(
        task_id="remote-task-unknown",
        session_id=session.session_id,
        turn_id=turn_id,
        call_id=call_id,
        server_name="billing",
        remote_tool_name="refund",
        contract_fingerprint="contract",
        server_fingerprint="server-fingerprint",
        protocol_version="2026-07-28",
        task={
            "taskId": "remote-task-unknown",
            "status": "working",
            "createdAt": "2026-09-20T00:00:00Z",
            "lastUpdatedAt": "2026-09-20T00:00:01Z",
            "ttlMs": 60_000,
        },
        answered_inputs={},
    )
    with closing(get_db_connection(db_path)) as conn, conn:
        conn.execute(
            "CREATE TRIGGER fail_mcp_task_handle BEFORE INSERT ON mcp_task_handles "
            "BEGIN SELECT RAISE(ABORT, 'injected task archive failure'); END"
        )

    terminal = pending.model_copy(
        update={
            "executed": True,
            "error": "outcome unknown; no retry",
            "timestamp": datetime.now(timezone.utc),
        }
    )
    with pytest.raises(sqlite3.IntegrityError, match="injected task archive failure"):
        store.save_tool_call(
            session.session_id,
            terminal,
            turn_id=turn_id,
            archive_ambiguous_mcp_task=True,
        )

    still_pending = store.load_session(session.session_id).tool_calls[0]
    assert still_pending.error is None
    assert [row["task_id"] for row in store.list_mcp_tasks(session.session_id)] == [
        "remote-task-unknown"
    ]
    assert store.list_ambiguous_mcp_task_handles(str(tmp_path)) == []

    with closing(get_db_connection(db_path)) as conn, conn:
        conn.execute("DROP TRIGGER fail_mcp_task_handle")
    store.save_tool_call(
        session.session_id,
        terminal,
        turn_id=turn_id,
        archive_ambiguous_mcp_task=True,
    )

    handles = store.list_ambiguous_mcp_task_handles(str(tmp_path))
    assert len(handles) == 1
    assert handles[0].task_id == "remote-task-unknown"
    assert handles[0].session_id == session.session_id
    assert handles[0].call_id == call_id
    assert handles[0].last_status == "working"
    assert store.list_mcp_tasks(session.session_id) == []
    assert store.list_ambiguous_mcp_task_handles(str(tmp_path / "other")) == []


@pytest.mark.parametrize("ambiguous", [False, True])
def test_recovered_mcp_failure_archives_only_unknown_outcomes(
    tmp_path: Path, ambiguous: bool
) -> None:
    store = SessionStore(tmp_path / "sessions.db")
    session = store.create_session(str(tmp_path))
    turn_id, call_id, task_id = "turn-failed", "call-failed", "task-failed"
    store.start_turn(session.session_id, turn_id, "remote operation")
    store.save_tool_call(
        session.session_id,
        ToolCallRecord(
            call_id=call_id,
            tool_name="mcp__remote__run",
            arguments={},
            approved=True,
            dispatched=True,
            executed=False,
            timestamp=datetime.now(timezone.utc),
        ),
        turn_id=turn_id,
    )
    store.save_mcp_task(
        task_id=task_id,
        session_id=session.session_id,
        turn_id=turn_id,
        call_id=call_id,
        server_name="remote",
        remote_tool_name="run",
        contract_fingerprint="contract",
        server_fingerprint="server-id",
        protocol_version="2026-07-28",
        task={
            "taskId": task_id,
            "status": "failed",
            "createdAt": "2026-09-20T00:00:00Z",
            "lastUpdatedAt": "2026-09-20T00:00:01Z",
            "ttlMs": 60000,
            "error": {"code": -1, "message": "failed"},
        },
        answered_inputs={},
    )
    inserted = store.finalize_mcp_task_recovery(
        server_name="remote",
        task_id=task_id,
        session_id=session.session_id,
        turn_id=turn_id,
        call_id=call_id,
        tool_name="mcp__remote__run",
        success=False,
        ambiguous=ambiguous,
        result="",
        error="remote failure",
        message=Message(
            role="tool",
            content="remote failure",
            metadata={"call_id": call_id},
            timestamp=datetime.now(timezone.utc),
        ),
        audit_details={"call_id": call_id, "replayed": False},
    )
    assert inserted is True
    assert store.list_mcp_tasks(session.session_id) == []
    handles = store.list_ambiguous_mcp_task_handles(tmp_path)
    assert [handle.task_id for handle in handles] == ([task_id] if ambiguous else [])
    recovered_call = store.load_session(session.session_id).tool_calls[0]
    assert recovered_call.success is (None if ambiguous else False)
    assert recovered_call.exit_code is None
    assert (
        len(
            [
                m
                for m in store.load_session(session.session_id).messages
                if m.role == "tool"
            ]
        )
        == 1
    )
    assert store.verify_audit_log(session.session_id) == []


def test_missing_tool_call_does_not_discard_durable_mcp_task(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions.db")
    session = store.create_session(str(tmp_path))
    store.start_turn(session.session_id, "turn-1", "remote operation")
    store.save_mcp_task(
        task_id="task-orphan",
        session_id=session.session_id,
        turn_id="turn-1",
        call_id="call-missing",
        server_name="remote",
        remote_tool_name="run",
        contract_fingerprint="contract",
        server_fingerprint="server-id",
        protocol_version="2026-07-28",
        task={
            "taskId": "task-orphan",
            "status": "working",
            "createdAt": "2026-09-20T00:00:00Z",
            "lastUpdatedAt": "2026-09-20T00:00:01Z",
            "ttlMs": 60000,
        },
        answered_inputs={},
    )
    assert (
        store.finalize_mcp_task_recovery(
            server_name="remote",
            task_id="task-orphan",
            session_id=session.session_id,
            turn_id="turn-1",
            call_id="call-missing",
            tool_name="mcp__remote__run",
            success=False,
            ambiguous=True,
            result="",
            error="unknown",
            audit_details={},
            message=Message(
                role="tool",
                content="unknown",
                metadata={"call_id": "call-missing"},
                timestamp=datetime.now(timezone.utc),
            ),
        )
        is False
    )
    assert [row["task_id"] for row in store.list_mcp_tasks(session.session_id)] == [
        "task-orphan"
    ]
    assert store.list_ambiguous_mcp_task_handles(tmp_path) == []
    assert (
        len(
            [
                m
                for m in store.load_session(session.session_id).messages
                if m.role == "tool"
            ]
        )
        == 0
    )


def test_v19_session_database_migrates_without_losing_active_mcp_tasks(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "sessions.db"
    store = SessionStore(db_path)
    session = store.create_session(str(tmp_path))
    store.save_mcp_task(
        task_id="task-before-migration",
        session_id=session.session_id,
        turn_id="turn-1",
        call_id="call-1",
        server_name="server",
        remote_tool_name="tool",
        contract_fingerprint="contract",
        server_fingerprint="server-fingerprint",
        protocol_version="2026-07-28",
        task={
            "taskId": "task-before-migration",
            "status": "working",
            "createdAt": "2026-09-20T00:00:00Z",
            "lastUpdatedAt": "2026-09-20T00:00:01Z",
            "ttlMs": 60_000,
        },
        answered_inputs={},
    )
    with closing(get_db_connection(db_path)) as conn, conn:
        conn.execute("DROP INDEX idx_mcp_task_handles_session_archived")
        conn.execute("DROP TABLE mcp_task_handles")
        conn.execute("ALTER TABLE file_checkpoints DROP COLUMN after_mode")
        conn.execute("DELETE FROM schema_migrations WHERE version >= 20")

    migrated = SessionStore(db_path)

    assert [row["task_id"] for row in migrated.list_mcp_tasks(session.session_id)] == [
        "task-before-migration"
    ]
    with closing(get_db_connection(db_path)) as conn:
        assert conn.execute(
            "SELECT MAX(version) FROM schema_migrations"
        ).fetchone()[0] == CURRENT_SCHEMA_VERSION
        assert conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' "
            "AND name = 'mcp_task_handles'"
        ).fetchone()


def test_v20_migration_adds_checkpoint_after_mode_without_losing_rows(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "v20.db"
    store = SessionStore(db_path)
    session = store.create_session(str(tmp_path))
    store.save_file_checkpoint(
        session.session_id,
        "turn-1",
        "whole_edit",
        str(tmp_path / "file.txt"),
        existed=True,
        before_content=b"before",
        before_mode=0o100640,
        call_id="call-1",
    )
    with closing(get_db_connection(db_path)) as conn, conn:
        conn.execute("ALTER TABLE file_checkpoints DROP COLUMN after_mode")
        conn.execute("DELETE FROM schema_migrations WHERE version >= 21")

    migrated = SessionStore(db_path)

    with closing(get_db_connection(db_path)) as conn:
        columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(file_checkpoints)")
        }
        row = conn.execute(
            "SELECT before_content, before_mode, after_mode FROM file_checkpoints "
            "WHERE session_id = ?",
            (session.session_id,),
        ).fetchone()
        version = conn.execute(
            "SELECT MAX(version) FROM schema_migrations"
        ).fetchone()[0]

    assert "after_mode" in columns
    assert bytes(row["before_content"]) == b"before"
    assert row["before_mode"] == 0o100640
    assert row["after_mode"] is None
    assert version == CURRENT_SCHEMA_VERSION
    assert migrated.load_session(session.session_id).session_id == session.session_id


def test_v21_migration_preserves_tool_calls_without_inventing_outcomes(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "v21-tool-calls.db"
    store = SessionStore(db_path)
    session = store.create_session(str(tmp_path))
    store.save_tool_call(
        session.session_id,
        ToolCallRecord(
            call_id="old-command",
            tool_name="run_command",
            arguments={"command_line": "false"},
            approved=True,
            dispatched=True,
            executed=True,
            result="checks failed on stdout",
            error=None,
            timestamp=datetime.now(timezone.utc),
        ),
    )
    with closing(get_db_connection(db_path)) as conn, conn:
        conn.execute("ALTER TABLE tool_calls DROP COLUMN success")
        conn.execute("ALTER TABLE tool_calls DROP COLUMN exit_code")
        conn.execute("DELETE FROM schema_migrations WHERE version >= 22")

    migrated = SessionStore(db_path)
    recovered = migrated.load_session(session.session_id).tool_calls[0]
    assert recovered.result == "checks failed on stdout"
    assert recovered.error is None
    assert recovered.success is None
    assert recovered.exit_code is None
    with closing(get_db_connection(db_path)) as conn:
        row = conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()
    assert row is not None and row[0] == CURRENT_SCHEMA_VERSION
    backups = list(
        tmp_path.glob(
            f"v21-tool-calls.db.before-v{CURRENT_SCHEMA_VERSION}-migration.*.backup"
        )
    )
    assert len(backups) == 1


def test_mcp_task_durable_state_has_count_and_payload_limits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ash.core.session as session_module

    monkeypatch.setattr(session_module, "MAX_DURABLE_MCP_TASKS_PER_SESSION", 2)
    monkeypatch.setattr(session_module, "MAX_DURABLE_MCP_TASK_STATE_BYTES", 256)
    monkeypatch.setattr(
        session_module,
        "MAX_DURABLE_MCP_ANSWERED_INPUTS_BYTES",
        128,
    )
    monkeypatch.setattr(session_module, "MAX_DURABLE_MCP_ANSWERED_INPUTS", 2)
    store = SessionStore(tmp_path / "sessions.db")
    session = store.create_session(project_path=str(tmp_path))
    base_task = {
        "taskId": "task",
        "status": "working",
        "createdAt": "2026-09-20T00:00:00Z",
        "lastUpdatedAt": "2026-09-20T00:00:01Z",
    }

    def save(task_id: str, call_id: str, *, task=None, answered=None) -> None:
        payload = dict(base_task if task is None else task)
        payload["taskId"] = task_id
        store.save_mcp_task(
            task_id=task_id,
            session_id=session.session_id,
            turn_id=f"turn-{call_id}",
            call_id=call_id,
            server_name="server",
            remote_tool_name="slow",
            contract_fingerprint="contract",
            server_fingerprint="server-fingerprint",
            protocol_version="2026-07-28",
            task=payload,
            answered_inputs={} if answered is None else answered,
        )

    save("task-1", "call-1")
    save("task-2", "call-2")
    # Updating an existing row must not consume another capacity slot.
    save("task-1", "call-1", answered={"approve": "yes"})

    with pytest.raises(ValueError, match="capacity exceeded"):
        save("task-3", "call-3")
    with pytest.raises(ValueError, match="task state exceeds 256"):
        save(
            "task-1",
            "call-1",
            task={**base_task, "padding": "x" * 300},
        )
    with pytest.raises(ValueError, match="answered-input history exceeds 2 entries"):
        save(
            "task-1",
            "call-1",
            answered={"a": "1", "b": "2", "c": "3"},
        )
    with pytest.raises(ValueError, match="answered-input history exceeds 128"):
        save("task-1", "call-1", answered={"a": "x" * 200})
    with pytest.raises(ValueError, match="strict JSON"):
        save("task-1", "call-1", task={**base_task, "value": float("nan")})

    # Simulate an oversized legacy/corrupt row set that predates the write cap.
    with closing(get_db_connection(store.db_path)) as conn, conn:
        conn.execute(
            """
            INSERT INTO mcp_tasks (
                task_id, session_id, turn_id, call_id, server_name,
                remote_tool_name, contract_fingerprint, server_fingerprint,
                protocol_version, status, task_json, answered_inputs_json,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "task-legacy",
                session.session_id,
                "turn-legacy",
                "call-legacy",
                "legacy-server",
                "slow",
                "contract",
                "legacy-fingerprint",
                "2026-07-28",
                "working",
                json.dumps({**base_task, "taskId": "task-legacy"}),
                "{}",
                "2026-09-20T00:00:00Z",
                "2026-09-20T00:00:01Z",
            ),
        )

    with pytest.raises(SessionStorageError, match="task count exceeds"):
        store.list_mcp_tasks(session.session_id)


def test_mcp_task_ids_are_namespaced_by_server_and_cannot_be_reassigned(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path / "sessions.db")
    first = store.create_session(project_path=str(tmp_path))
    second = store.create_session(project_path=str(tmp_path))
    task = {
        "taskId": "shared-id",
        "status": "working",
        "createdAt": "2026-09-20T00:00:00Z",
        "lastUpdatedAt": "2026-09-20T00:00:01Z",
        "ttlMs": None,
    }
    for server_name, session_id, call_id in (
        ("alpha", first.session_id, "call-a"),
        ("beta", second.session_id, "call-b"),
    ):
        store.save_mcp_task(
            task_id="shared-id",
            session_id=session_id,
            turn_id=f"turn-{call_id}",
            call_id=call_id,
            server_name=server_name,
            remote_tool_name="slow",
            contract_fingerprint="contract",
            server_fingerprint=f"fingerprint-{server_name}",
            protocol_version="2026-07-28",
            task=task,
            answered_inputs={},
        )

    assert len(store.list_mcp_tasks(first.session_id)) == 1
    assert len(store.list_mcp_tasks(second.session_id)) == 1

    with pytest.raises(ValueError, match="reused a durable taskId"):
        store.save_mcp_task(
            task_id="shared-id",
            session_id=second.session_id,
            turn_id="turn-other",
            call_id="call-other",
            server_name="alpha",
            remote_tool_name="slow",
            contract_fingerprint="contract",
            server_fingerprint="fingerprint-alpha",
            protocol_version="2026-07-28",
            task=task,
            answered_inputs={},
        )

    with pytest.raises(ValueError, match="server identity"):
        store.save_mcp_task(
            task_id="shared-id",
            session_id=first.session_id,
            turn_id="turn-call-a",
            call_id="call-a",
            server_name="alpha",
            remote_tool_name="slow",
            contract_fingerprint="contract",
            server_fingerprint="replacement-fingerprint",
            protocol_version="2026-07-28",
            task=task,
            answered_inputs={},
        )

    row = store.list_mcp_tasks(first.session_id)[0]
    assert row["server_fingerprint"] == "fingerprint-alpha"


def test_v12_migration_adds_mcp_task_table_with_backup(tmp_path: Path) -> None:
    db_path = tmp_path / "v11.db"
    SessionStore(db_path)
    with closing(get_db_connection(db_path)) as conn, conn:
        conn.execute("DROP TABLE mcp_tasks")
        conn.execute("DELETE FROM schema_migrations WHERE version >= 12")

    SessionStore(db_path)

    assert len(
        list(
            tmp_path.glob(
                f"v11.db.before-v{CURRENT_SCHEMA_VERSION}-migration.*.backup"
            )
        )
    ) == 1
    with get_db_connection(db_path) as conn:
        assert conn.execute(
            "SELECT MAX(version) FROM schema_migrations"
        ).fetchone()[0] == CURRENT_SCHEMA_VERSION
        assert conn.execute(
            "SELECT COUNT(*) FROM sqlite_master "
            "WHERE type = 'table' AND name = 'mcp_tasks'"
        ).fetchone()[0] == 1
        assert "server_fingerprint" in {
            row["name"] for row in conn.execute("PRAGMA table_info(mcp_tasks)")
        }


def test_v13_migration_binds_existing_mcp_task_table_to_server_identity(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "v12.db"
    SessionStore(db_path)
    with closing(get_db_connection(db_path)) as conn, conn:
        conn.execute("DROP TABLE mcp_tasks")
        conn.executescript(
            """
            CREATE TABLE mcp_tasks (
                task_id TEXT NOT NULL,
                session_id TEXT NOT NULL,
                turn_id TEXT NOT NULL,
                call_id TEXT NOT NULL,
                server_name TEXT NOT NULL,
                remote_tool_name TEXT NOT NULL,
                contract_fingerprint TEXT NOT NULL,
                protocol_version TEXT NOT NULL,
                status TEXT NOT NULL,
                task_json TEXT NOT NULL,
                answered_inputs_json TEXT NOT NULL DEFAULT '{}',
                created_at TIMESTAMP NOT NULL,
                updated_at TIMESTAMP NOT NULL,
                PRIMARY KEY(server_name, task_id),
                UNIQUE(session_id, call_id)
            );
            """
        )
        conn.execute("DELETE FROM schema_migrations WHERE version >= 13")

    SessionStore(db_path)

    assert len(
        list(
            tmp_path.glob(
                f"v12.db.before-v{CURRENT_SCHEMA_VERSION}-migration.*.backup"
            )
        )
    ) == 1
    with get_db_connection(db_path) as conn:
        columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(mcp_tasks)")
        }
        assert "server_fingerprint" in columns
        assert conn.execute(
            "SELECT MAX(version) FROM schema_migrations"
        ).fetchone()[0] == CURRENT_SCHEMA_VERSION


def test_v14_migration_scopes_tool_call_and_event_ids_to_sessions(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "v13.db"
    store = SessionStore(db_path)
    first = store.create_session(project_path="/workspace/first")
    second = store.create_session(project_path="/workspace/second")
    with closing(get_db_connection(db_path)) as conn, conn:
        conn.execute("DROP TABLE tool_calls")
        conn.execute("DROP TABLE runtime_events")
        conn.executescript(
            """
            CREATE TABLE tool_calls (
                call_id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                tool_name TEXT NOT NULL,
                arguments_json TEXT NOT NULL,
                approved INTEGER CHECK(approved IN (0, 1)) DEFAULT 0,
                executed INTEGER CHECK(executed IN (0, 1)) DEFAULT 0,
                dispatched INTEGER CHECK(dispatched IN (0, 1)) DEFAULT 0,
                result TEXT,
                error TEXT,
                timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                turn_id TEXT,
                FOREIGN KEY(session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
            );
            CREATE TABLE runtime_events (
                sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id TEXT NOT NULL UNIQUE,
                session_id TEXT NOT NULL,
                turn_id TEXT,
                operation_id TEXT,
                event_type TEXT NOT NULL,
                schema_version INTEGER NOT NULL,
                timestamp TIMESTAMP NOT NULL,
                event_json TEXT NOT NULL,
                FOREIGN KEY(session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
            );
            """
        )
        conn.execute(
            """
            INSERT INTO tool_calls (
                call_id, session_id, tool_name, arguments_json, approved,
                executed, dispatched, timestamp, turn_id
            ) VALUES (?, ?, ?, ?, 1, 0, 1, ?, ?)
            """,
            (
                "shared-call-id",
                first.session_id,
                "write_file",
                '{"path":"first.txt"}',
                "2026-06-02T11:00:00+00:00",
                "turn-first",
            ),
        )
        first_event = {
            "schema_version": 1,
            "event_id": "shared-event-id",
            "timestamp": "2026-07-10T00:00:00+00:00",
            "source": {"type": "runtime", "id": "ash"},
            "session_id": first.session_id,
            "turn_id": "turn-first",
            "operation_id": None,
            "parent_event_id": None,
            "type": "turn.started",
        }
        conn.execute(
            """
            INSERT INTO runtime_events (
                event_id, session_id, turn_id, operation_id, event_type,
                schema_version, timestamp, event_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "shared-event-id",
                first.session_id,
                "turn-first",
                None,
                "turn.started",
                1,
                "2026-07-10T00:00:00+00:00",
                json.dumps(first_event, sort_keys=True, separators=(",", ":")),
            ),
        )
        conn.execute("DELETE FROM schema_migrations WHERE version >= 14")

    migrated = SessionStore(db_path)

    assert len(
        list(
            tmp_path.glob(
                f"v13.db.before-v{CURRENT_SCHEMA_VERSION}-migration.*.backup"
            )
        )
    ) == 1
    with get_db_connection(db_path) as conn:
        assert conn.execute(
            "SELECT MAX(version) FROM schema_migrations"
        ).fetchone()[0] == CURRENT_SCHEMA_VERSION
    assert migrated.load_session(first.session_id).tool_calls[0].call_id == (
        "shared-call-id"
    )
    assert migrated.list_runtime_events(first.session_id)[0].event["event_id"] == (
        "shared-event-id"
    )

    migrated.save_tool_call(
        second.session_id,
        ToolCallRecord(
            call_id="shared-call-id",
            tool_name="read_file",
            arguments={"file_path": "second.txt"},
            approved=False,
            executed=False,
            timestamp=datetime(2026, 6, 2, 11, 1, tzinfo=timezone.utc),
        ),
        turn_id="turn-second",
    )
    assert migrated.save_runtime_events(
        [
            {
                **first_event,
                "session_id": second.session_id,
                "turn_id": "turn-second",
                "type": "turn.completed",
            }
        ]
    ) == 1
    assert migrated.load_session(first.session_id).tool_calls[0].tool_name == "write_file"
    assert migrated.load_session(second.session_id).tool_calls[0].tool_name == "read_file"
    assert [
        item.event["type"] for item in migrated.list_runtime_events(second.session_id)
    ] == ["turn.completed"]


def test_session_store_rejects_linked_database_file_and_parent(tmp_path: Path) -> None:
    target = tmp_path / "target.db"
    with sqlite3.connect(target) as connection:
        connection.execute("CREATE TABLE marker(value TEXT)")
    linked_file = tmp_path / "sessions.db"
    outside = tmp_path / "outside"
    outside.mkdir()
    linked_parent = tmp_path / "linked-db"
    try:
        linked_file.symlink_to(target)
        linked_parent.symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"symlinks are unavailable: {exc}")

    for database in (linked_file, linked_parent / "sessions.db"):
        with pytest.raises(SessionStorageError, match="symlink or junction"):
            SessionStore(database)

    assert not (outside / "sessions.db").exists()
    with sqlite3.connect(target) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='sessions'"
        ).fetchone()[0] == 0


def test_session_store_rejects_database_identity_replacement(tmp_path: Path) -> None:
    database = tmp_path / "sessions.db"
    replacement = tmp_path / "replacement.db"
    moved = tmp_path / "sessions-original.db"
    store = SessionStore(database)
    session = store.create_session("/workspace")
    replacement_store = SessionStore(replacement)
    replacement_store.create_session("/replacement")

    try:
        database.rename(moved)
        replacement.rename(database)

        with pytest.raises(SessionStorageError, match="file identity changed"):
            store.load_session(session.session_id)
    finally:
        if database.exists() and moved.exists():
            database.unlink()
            moved.rename(database)


def test_legacy_database_is_backed_up_and_migrated(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.db"
    with sqlite3.connect(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE sessions (
                session_id TEXT PRIMARY KEY,
                project_path TEXT NOT NULL,
                created_at TIMESTAMP
            );
            CREATE TABLE messages (
                message_id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                role TEXT,
                content TEXT NOT NULL,
                timestamp TIMESTAMP,
                metadata_json TEXT
            );
            INSERT INTO sessions VALUES ('legacy', '/workspace', '2026-01-01T00:00:00+00:00');
            """
        )

    store = SessionStore(db_path)

    assert store.load_session("legacy").session_id == "legacy"
    backups = list(
        tmp_path.glob(
            f"legacy.db.before-v{CURRENT_SCHEMA_VERSION}-migration.*.backup"
        )
    )
    assert len(backups) == 1
    with sqlite3.connect(backups[0]) as conn:
        assert conn.execute("SELECT session_id FROM sessions").fetchone()[0] == "legacy"


def test_v7_migration_preserves_checkpoints_and_adds_call_granularity(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "v6.db"
    store = SessionStore(db_path)
    session = store.create_session(str(tmp_path))
    with closing(get_db_connection(db_path)) as conn, conn:
        conn.execute("DROP INDEX IF EXISTS idx_file_checkpoints_call")
        conn.execute("DROP TABLE file_checkpoints")
        conn.executescript(
            """
            CREATE TABLE file_checkpoints (
                checkpoint_id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                turn_id TEXT NOT NULL,
                tool_name TEXT NOT NULL,
                path TEXT NOT NULL,
                existed INTEGER NOT NULL CHECK(existed IN (0, 1)),
                before_content BLOB,
                before_mode INTEGER,
                after_sha256 TEXT,
                restored INTEGER NOT NULL DEFAULT 0 CHECK(restored IN (0, 1)),
                created_at TIMESTAMP NOT NULL,
                UNIQUE(session_id, turn_id, path)
            );
            """
        )
        conn.execute(
            "INSERT INTO file_checkpoints "
            "(session_id, turn_id, tool_name, path, existed, before_content, "
            "created_at) VALUES (?, 'turn-1', 'whole_edit', 'file.txt', 1, ?, ?)",
            (session.session_id, b"before", datetime.now(timezone.utc).isoformat()),
        )
        conn.execute("DELETE FROM schema_migrations WHERE version >= 7")

    migrated = SessionStore(db_path)

    rows = migrated.file_checkpoints_for_turns(session.session_id, ["turn-1"])
    assert len(rows) == 1
    assert rows[0]["before_content"] == b"before"
    assert rows[0]["call_id"] == ""
    migrated.save_file_checkpoint(
        session.session_id,
        "turn-1",
        "whole_edit",
        "file.txt",
        existed=True,
        before_content=b"second",
        before_mode=None,
        call_id="call-2",
    )
    assert len(migrated.file_checkpoints_for_turns(session.session_id, ["turn-1"])) == 2
    assert len(
        list(
            tmp_path.glob(
                f"v6.db.before-v{CURRENT_SCHEMA_VERSION}-migration.*.backup"
            )
        )
    ) == 1


def test_session_forks_form_a_durable_redacted_tree(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "tree.db")
    root = store.create_session(str(tmp_path), model="test/model")
    now = datetime.now(timezone.utc)
    store.save_message(
        root.session_id,
        Message(role="user", content="one", timestamp=now),
        token_count=3,
        prompt_tokens=2,
        turn_id="turn-root",
    )
    store.save_message(
        root.session_id,
        Message(role="assistant", content="answer", timestamp=now),
        token_count=4,
        completion_tokens=3,
        turn_id="turn-root",
    )

    child = store.fork_session(
        root.session_id,
        message_count=2,
        branch_name="  alternate   design  ",
        branch_summary="Use OPENAI_API_KEY=sk-proj-abcdefghijklmnopqrstuvwxyz",
    )
    grandchild = store.fork_session(child.session_id, branch_name="second pass")
    sibling = store.fork_session(root.session_id, branch_name="different path")
    tree = store.session_tree(grandchild.session_id)

    assert [node.session_id for node in tree] == [
        root.session_id,
        child.session_id,
        grandchild.session_id,
        sibling.session_id,
    ]
    assert [node.depth for node in tree] == [0, 1, 2, 1]
    assert child.parent_session_id == root.session_id
    assert child.root_session_id == root.session_id
    assert child.fork_message_count == 2
    assert child.branch_name == "alternate design"
    assert "sk-proj" not in child.branch_summary
    assert "REDACTED" in child.branch_summary
    assert tree[0].children == (child.session_id, sibling.session_id)
    assert tree[1].children == (grandchild.session_id,)
    assert tree[2].children == ()
    assert [message.content for message in grandchild.messages] == ["one", "answer"]
    with get_db_connection(store.db_path) as conn:
        copied = conn.execute(
            "SELECT token_count, prompt_tokens, completion_tokens, turn_id "
            "FROM messages WHERE session_id = ? ORDER BY message_id",
            (child.session_id,),
        ).fetchall()
    assert [row["token_count"] for row in copied] == [3, 4]
    assert [row["prompt_tokens"] for row in copied] == [2, 0]
    assert [row["completion_tokens"] for row in copied] == [0, 3]
    assert [row["turn_id"] for row in copied] == [None, None]


def test_context_restart_forks_new_reasoning_window_without_tool_replay(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path / "context-restart.db")
    root = store.create_session(
        str(tmp_path), model="openai/gpt-6-luna", permission_mode="plan"
    )
    store.start_turn(root.session_id, "turn-old", "old task")
    store.save_message(
        root.session_id,
        Message(role="user", content="Investigate the issue", timestamp=datetime.now(timezone.utc)),
    )
    store.save_message(
        root.session_id,
        Message(
            role="assistant",
            content="",
            timestamp=datetime.now(timezone.utc),
            metadata={
                "provider_state": [{
                    "type": "reasoning",
                    "id": "rs-old",
                    "summary": [],
                    "encrypted_content": "PRIVATE-OPAQUE",
                }]
            },
        ),
    )
    store.complete_turn("turn-old")
    store.append_audit_log(
        root.session_id,
        action_type="command_run",
        target_resource="local-command",
        details={"result": "completed"},
        result="SUCCESS",
    )
    parent_before = store.load_session(root.session_id)
    restart = store.restart_context_session(
        root.session_id,
        expected_project_path=tmp_path,
        user_handoff="Inspect the updated code. OPENAI_API_KEY=sk-proj-abcdefghijklmnopqrstuvwxyz",
    )
    assert restart.parent_session_id == root.session_id
    assert restart.fork_message_count == 0
    assert restart.model == "openai/gpt-6-luna"
    assert restart.permission_mode == "plan"
    assert len(restart.messages) == 1
    assert restart.messages[0].role == "user"
    assert "Inspect the updated code" in restart.messages[0].content
    assert "not imported or authorized for replay" in restart.messages[0].content.lower()
    assert "sk-proj-" not in restart.messages[0].content
    assert "REDACTED" in restart.messages[0].content
    assert "PRIVATE-OPAQUE" not in repr(restart)
    assert restart.tool_calls == []
    assert store.started_turns(restart.session_id) == []
    assert store.verify_audit_log(restart.session_id) == []
    assert store.verify_audit_log(root.session_id) == []
    assert len(store.list_audit_logs(root.session_id)) == 1
    assert store.list_audit_logs(restart.session_id) == []
    assert store.load_session(root.session_id).messages == parent_before.messages
    assert store.get_session_lineage(restart.session_id).parent_session_id == root.session_id


def test_context_restart_refuses_incomplete_parent_and_is_atomic(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "context-restart-guard.db")
    root = store.create_session(str(tmp_path))
    store.start_turn(root.session_id, "turn-unfinished", "unfinished side effect")
    for state in ("started", "interrupted"):
        if state == "interrupted":
            store.interrupt_turn("turn-unfinished")
        with pytest.raises(SessionForkConflictError):
            store.restart_context_session(
                root.session_id, expected_project_path=tmp_path,
                user_handoff="Do not repeat the previous operation"
            )
        assert len(store.session_tree(root.session_id)) == 1

    with pytest.raises(ValueError, match="different workspace"):
        store.restart_context_session(
            root.session_id, expected_project_path=tmp_path / "wrong",
            user_handoff="Resume manually"
        )
    with pytest.raises(ValueError, match="bounded, printable"):
        store.restart_context_session(
            root.session_id, expected_project_path=tmp_path,
            user_handoff="unsafe\x00handoff"
        )
    assert len(store.session_tree(root.session_id)) == 1


def test_context_restart_accepts_only_reconciled_interrupted_turn(
    tmp_path: Path,
) -> None:
    """A failed coding turn can be handed off only after real recovery."""
    from ash.core.checkpoints import recover_interrupted_turns
    from ash.safety.guard import SafetyGuard

    store = SessionStore(tmp_path / "interrupted-context-restart.db")
    source = store.create_session(
        str(tmp_path), model="openai/gpt-6-luna", permission_mode="plan"
    )
    store.start_turn(source.session_id, "turn-overflow", "fix two modules")
    store.save_message(source.session_id, Message(
        role="assistant", content="In progress",
        timestamp=datetime.now(timezone.utc),
        metadata={"provider_state": [{
            "type": "reasoning", "id": "old-state", "summary": [],
            "encrypted_content": "SENSITIVE-OPAQUE-STATE",
        }]},
    ))
    store.interrupt_turn("turn-overflow")
    with pytest.raises(SessionForkConflictError, match="quiescent"):
        store.restart_context_session(
            source.session_id, expected_project_path=tmp_path,
            user_handoff="Inspect existing changes before continuing",
        )

    recovery = recover_interrupted_turns(
        store, SafetyGuard(project_root=tmp_path), source.session_id,
        include_quiescent_interrupted=True,
    )
    assert recovery.interrupted_turns == 1
    assert not recovery.needs_attention
    before = store.load_session(source.session_id)
    child = store.restart_context_session(
        source.session_id, expected_project_path=tmp_path,
        user_handoff="Inspect existing changes before continuing",
    )
    assert child.parent_session_id == source.session_id
    assert child.model == "openai/gpt-6-luna"
    assert child.permission_mode == "plan"
    assert child.fork_message_count == 0
    assert child.tool_calls == []
    assert len(child.messages) == 1
    assert "Inspect existing changes" in child.messages[0].content
    assert "Recorded successful local-edit checkpoint paths" not in (
        child.messages[0].content
    )
    assert "not imported or authorized for replay" in child.messages[0].content.lower()
    assert "SENSITIVE-OPAQUE-STATE" not in repr(child)
    assert before.messages == store.load_session(source.session_id).messages
    assert store.interrupted_recovery_reports(source.session_id)[0]["status"] == "interrupted"


def _save_context_stop_for_interactive_task(
    store: SessionStore,
    session_id: str,
    turn_id: str,
    objective: str,
    *,
    metadata: dict[str, object] | None = None,
    reason: str = "opaque_context",
) -> None:
    from ash.core.session import (
        INTERACTIVE_CONTEXT_TASK_MARKER,
        INTERACTIVE_CONTEXT_TASK_MARKER_VERSION,
    )

    store.start_turn(session_id, turn_id, objective)
    store.save_message(
        session_id,
        Message(
            role="user",
            content=objective,
            timestamp=datetime.now(timezone.utc),
            metadata=(
                metadata
                if metadata is not None
                else {
                    INTERACTIVE_CONTEXT_TASK_MARKER: {
                        "version": INTERACTIVE_CONTEXT_TASK_MARKER_VERSION,
                    }
                }
            ),
        ),
        turn_id=turn_id,
    )
    store.interrupt_turn(turn_id)
    store.save_runtime_events([{
        "type": "turn.error",
        "session_id": session_id,
        "turn_id": turn_id,
        "stop_reason": reason,
    }])


def test_interactive_context_restart_carries_exact_task_with_atomic_provenance(
    tmp_path: Path,
) -> None:
    from ash.core.checkpoints import recover_interrupted_turns
    from ash.safety.guard import SafetyGuard

    store = SessionStore(tmp_path / "interactive-context-task.db")
    source = store.create_session(
        str(tmp_path), model="openai/gpt-6-luna", permission_mode="plan"
    )
    objective = "  Fix the parser and run the focused tests. \n"
    _save_context_stop_for_interactive_task(
        store, source.session_id, "turn-context-stop", objective
    )
    parent_before = store.load_session(source.session_id)
    candidate = store.interactive_context_restart_task(
        source.session_id, expected_project_path=tmp_path
    )

    assert candidate is not None
    assert candidate.objective == objective
    assert candidate.stop_reason == "opaque_context"
    assert candidate.source_session_id == source.session_id
    assert candidate.source_turn_id == "turn-context-stop"

    recovery = recover_interrupted_turns(
        store,
        SafetyGuard(project_root=tmp_path),
        source.session_id,
        include_quiescent_interrupted=True,
    )
    assert recovery.interrupted_turns == 1
    child = store.restart_context_from_task(
        source.session_id,
        expected_project_path=tmp_path,
        selection=candidate,
    )

    assert child.parent_session_id == source.session_id
    assert child.model == source.model
    assert child.permission_mode == "plan"
    assert child.tool_calls == []
    assert child.messages[0].content.endswith(objective)
    assert store.load_session(source.session_id).messages == parent_before.messages
    assert store.find_interactive_context_restart_children(candidate) == (
        child.session_id,
    )
    with pytest.raises(SessionForkConflictError, match="already exists"):
        store.restart_context_from_task(
            source.session_id,
            expected_project_path=tmp_path,
            selection=candidate,
        )
    assert store.started_turns(child.session_id) == []
    with store._connect() as conn:
        metadata = conn.execute(
            "SELECT metadata_json FROM messages WHERE session_id = ?",
            (child.session_id,),
        ).fetchone()["metadata_json"]
    assert "source_turn_id" in metadata
    assert "source_message_id" in metadata
    assert "source_objective_sha256" not in metadata
    assert objective not in metadata


def test_interactive_context_restart_refuses_stale_task_selection_atomically(
    tmp_path: Path,
) -> None:
    from ash.core.checkpoints import recover_interrupted_turns
    from ash.safety.guard import SafetyGuard

    store = SessionStore(tmp_path / "interactive-context-task-stale.db")
    source = store.create_session(str(tmp_path), permission_mode="plan")
    _save_context_stop_for_interactive_task(
        store, source.session_id, "turn-stale", "Repair the reported failure."
    )
    candidate = store.interactive_context_restart_task(
        source.session_id, expected_project_path=tmp_path
    )
    assert candidate is not None
    recover_interrupted_turns(
        store,
        SafetyGuard(project_root=tmp_path),
        source.session_id,
        include_quiescent_interrupted=True,
    )
    with store._connect() as conn:
        conn.execute(
            "UPDATE messages SET content = ? WHERE message_id = ?",
            ("Changed after preview", candidate.source_message_id),
        )

    with pytest.raises(
        SessionForkConflictError,
        match="changed after task review|changed after task",
    ):
        store.restart_context_from_task(
            source.session_id,
            expected_project_path=tmp_path,
            selection=candidate,
        )
    assert len(store.session_tree(source.session_id)) == 1


def test_interactive_context_restart_keeps_unknown_external_outcome_blocked(
    tmp_path: Path,
) -> None:
    from ash.core.session import (
        INTERACTIVE_CONTEXT_TASK_MARKER,
        INTERACTIVE_CONTEXT_TASK_MARKER_VERSION,
    )

    store = SessionStore(tmp_path / "interactive-context-task-unknown.db")
    source = store.create_session(str(tmp_path), permission_mode="plan")
    turn_id = "turn-unknown-external"
    objective = "Repair the issue and inspect external action state."
    store.start_turn(source.session_id, turn_id, objective)
    store.save_message(
        source.session_id,
        Message(
            role="user",
            content=objective,
            timestamp=datetime.now(timezone.utc),
            metadata={
                INTERACTIVE_CONTEXT_TASK_MARKER: {
                    "version": INTERACTIVE_CONTEXT_TASK_MARKER_VERSION,
                }
            },
        ),
        turn_id=turn_id,
    )
    store.save_tool_call(
        source.session_id,
        ToolCallRecord(
            call_id="unknown-external-call",
            tool_name="run_command",
            arguments={"command_line": "perform external action"},
            approved=True,
            dispatched=True,
            executed=False,
            result=None,
            error=None,
            success=None,
            timestamp=datetime.now(timezone.utc),
        ),
        turn_id=turn_id,
    )
    store.interrupt_turn(turn_id)
    store.save_runtime_events([{
        "type": "turn.error",
        "session_id": source.session_id,
        "turn_id": turn_id,
        "stop_reason": "opaque_context",
    }])
    candidate = store.interactive_context_restart_task(
        source.session_id, expected_project_path=tmp_path
    )
    assert candidate is not None

    with pytest.raises(SessionForkConflictError, match="quiescent"):
        store.restart_context_from_task(
            source.session_id,
            expected_project_path=tmp_path,
            selection=candidate,
        )
    assert len(store.session_tree(source.session_id)) == 1


@pytest.mark.parametrize(
    ("content", "metadata", "reason"),
    [
        ("Fix the issue", None, "error"),
        ("Fix the issue", {}, "opaque_context"),
        (
            "Fix the issue",
            {
                "interactive_context_restart_task": {"version": 1},
                "images": [{"path": "diagram.png"}],
            },
            "opaque_context",
        ),
        ("Fix token=sk-abcdefghijklmnopqrstuvwxyz", None, "opaque_context"),
        ("[REDACTED]", None, "opaque_context"),
    ],
)
def test_interactive_context_restart_requires_exact_unredacted_direct_task(
    tmp_path: Path,
    content: str,
    metadata: dict[str, object] | None,
    reason: str,
) -> None:
    store = SessionStore(tmp_path / f"interactive-context-task-{reason}.db")
    source = store.create_session(str(tmp_path))
    _save_context_stop_for_interactive_task(
        store,
        source.session_id,
        "turn-ineligible",
        content,
        metadata=metadata,
        reason=reason,
    )

    assert store.interactive_context_restart_task(
        source.session_id, expected_project_path=tmp_path
    ) is None


def test_interactive_context_restart_rejects_truncated_and_completed_objectives(
    tmp_path: Path,
) -> None:
    from ash.core.session import (
        INTERACTIVE_CONTEXT_TASK_MARKER,
        INTERACTIVE_CONTEXT_TASK_MARKER_VERSION,
    )

    store = SessionStore(tmp_path / "interactive-context-task-incomplete.db")
    interrupted = store.create_session(str(tmp_path))
    oversized = "Fix this safely. " * 600
    _save_context_stop_for_interactive_task(
        store, interrupted.session_id, "turn-oversized", oversized
    )
    assert store.interactive_context_restart_task(
        interrupted.session_id, expected_project_path=tmp_path
    ) is None

    completed = store.create_session(str(tmp_path))
    store.start_turn(completed.session_id, "turn-completed", "Done already")
    store.save_message(
        completed.session_id,
        Message(
            role="user",
            content="Done already",
            timestamp=datetime.now(timezone.utc),
            metadata={
                INTERACTIVE_CONTEXT_TASK_MARKER: {
                    "version": INTERACTIVE_CONTEXT_TASK_MARKER_VERSION,
                }
            },
        ),
        turn_id="turn-completed",
    )
    store.complete_turn("turn-completed")
    assert store.interactive_context_restart_task(
        completed.session_id, expected_project_path=tmp_path
    ) is None


def test_interactive_context_restart_refuses_ambiguous_task_messages(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path / "interactive-context-task-ambiguous.db")
    source = store.create_session(str(tmp_path))
    _save_context_stop_for_interactive_task(
        store, source.session_id, "turn-ambiguous-task", "Repair the parser."
    )
    store.save_message(
        source.session_id,
        Message(
            role="user",
            content="Also update its docs.",
            timestamp=datetime.now(timezone.utc),
            metadata={},
        ),
        turn_id="turn-ambiguous-task",
    )

    assert store.interactive_context_restart_task(
        source.session_id, expected_project_path=tmp_path
    ) is None


def test_automatic_context_restart_accepts_successful_tool_discovery(
    tmp_path: Path,
) -> None:
    from ash.core.checkpoints import recover_interrupted_turns
    from ash.safety.guard import SafetyGuard

    store = SessionStore(tmp_path / "tool-discovery-context-restart.db")
    source = store.create_session(
        str(tmp_path), model="openai/gpt-6-luna", permission_mode="plan"
    )
    store.start_turn(source.session_id, "turn-discovery", "Inspect source navigation")
    store.save_message(
        source.session_id,
        Message(
            role="assistant",
            content="",
            timestamp=datetime.now(timezone.utc),
            metadata={"provider_state": [{
                "type": "reasoning",
                "id": "search-tools-replay",
                "summary": [],
                "status": "completed",
                "encrypted_content": "opaque-search-tools-state",
            }]},
        ),
    )
    store.save_tool_call(
        source.session_id,
        ToolCallRecord(
            call_id="discover-read-files",
            tool_name="search_tools",
            arguments={"query": "read source definitions", "limit": 1},
            approved=True,
            dispatched=True,
            executed=True,
            success=True,
            result='{"tools": [{"name": "read_files"}]}',
            error=None,
            timestamp=datetime.now(timezone.utc),
        ),
        turn_id="turn-discovery",
    )
    store.interrupt_turn("turn-discovery")
    recovery = recover_interrupted_turns(
        store,
        SafetyGuard(project_root=tmp_path),
        source.session_id,
        include_quiescent_interrupted=True,
    )
    assert recovery.interrupted_turns == 1
    assert not recovery.needs_attention

    parent_before = store.load_session(source.session_id)
    child = store.restart_context_session(
        source.session_id,
        expected_project_path=tmp_path,
        user_handoff="Continue inspecting source navigation in a fresh context",
        automatic=True,
    )

    assert child.parent_session_id == source.session_id
    assert child.fork_message_count == 0
    assert child.tool_calls == []
    assert len(child.messages) == 1
    assert "Continue inspecting source navigation" in child.messages[0].content
    assert "not imported or authorized for replay" in child.messages[0].content.lower()
    assert "opaque-search-tools-state" not in repr(child)
    parent_after = store.load_session(source.session_id)
    assert parent_before.messages == parent_after.messages
    assert parent_before.tool_calls == parent_after.tool_calls
    assert store.verify_audit_log(source.session_id) == []
    assert store.verify_audit_log(child.session_id) == []


def test_context_restart_rejects_recovered_ambiguous_external_action(
    tmp_path: Path,
) -> None:
    from ash.core.checkpoints import recover_interrupted_turns
    from ash.safety.guard import SafetyGuard

    store = SessionStore(tmp_path / "ambiguous-interrupted.db")
    source = store.create_session(str(tmp_path))
    store.start_turn(source.session_id, "turn-ambiguous", "send external notification")
    store.save_tool_call(source.session_id, ToolCallRecord(
        call_id="unknown-side-effect", tool_name="run_command",
        arguments={"command_line": "example"}, approved=True,
        dispatched=True, executed=False, result=None, error=None,
        timestamp=datetime.now(timezone.utc),
    ), turn_id="turn-ambiguous")
    store.interrupt_turn("turn-ambiguous")
    recovery = recover_interrupted_turns(
        store, SafetyGuard(project_root=tmp_path), source.session_id
    )
    assert recovery.needs_attention
    assert recovery.unknown_calls
    report = store.interrupted_recovery_reports(source.session_id)[0]
    assert report["status"] == "needs_attention"
    with pytest.raises(SessionForkConflictError, match="quiescent"):
        store.restart_context_session(
            source.session_id, expected_project_path=tmp_path,
            user_handoff="Do not replay unknown work",
        )
    assert len(store.session_tree(source.session_id)) == 1


def test_context_restart_preserves_known_completed_action_and_native_gate(
    tmp_path: Path,
) -> None:
    from ash.core.checkpoints import recover_interrupted_turns
    from ash.safety.guard import SafetyGuard

    store = SessionStore(tmp_path / "known-interrupted-tool.db")
    source = store.create_session(str(tmp_path), model="openai/gpt-6-luna")
    store.start_turn(source.session_id, "turn-known", "fix source")
    store.save_tool_call(source.session_id, ToolCallRecord(
        call_id="known-edit", tool_name="replace_file_content",
        arguments={"file_path": "module.py"}, approved=True,
        dispatched=True, executed=True, success=True,
        result="edit completed", error=None,
        timestamp=datetime.now(timezone.utc),
    ), turn_id="turn-known")
    store.interrupt_turn("turn-known")
    report = recover_interrupted_turns(
        store, SafetyGuard(project_root=tmp_path), source.session_id,
        include_quiescent_interrupted=True,
    )
    assert report.interrupted_turns == 1
    assert report.unknown_calls == ()
    # A provider-native checkpoint is not the same as an explicit user
    # handoff, and must still reject an interrupted source conversation.
    with pytest.raises(SessionForkConflictError, match="quiescent"):
        store.install_native_context_checkpoint(
            source.session_id,
            checkpoint_owner="openai/test-checkpoint",
            expected_project_path=tmp_path,
            expected_parent_messages=0,
            expected_parent_revision=store.session_history_revision(source.session_id),
            checkpoint=[{
                "type": "responses_compacted_input",
                "output": [{"type": "compaction", "encrypted_content": "opaque"}],
            }],
        )
    child = store.restart_context_session(
        source.session_id, expected_project_path=tmp_path,
        user_handoff="Inspect the known edit; do not repeat it",
    )
    assert child.tool_calls == []
    assert [record.call_id for record in store.load_session(source.session_id).tool_calls] == [
        "known-edit"
    ]
    assert store.load_session(source.session_id).tool_calls[0].success is True


@pytest.mark.parametrize("invalid_recovery", [
    "{}", "garbled", '{"status":"interrupted"}',
    '{"status":"interrupted","unknown_calls":[],"unresolved_files":[],"recovered_calls":[{"ambiguous":true}]}',
    '{"status":"interrupted","unknown_calls":[{"call_id":"bad"}],"unresolved_files":[],"recovered_calls":[]}',
])
def test_context_restart_refuses_unverified_interruption_receipt(
    tmp_path: Path, invalid_recovery: str,
) -> None:
    store = SessionStore(tmp_path / "tampered-interrupted.db")
    source = store.create_session(str(tmp_path))
    store.start_turn(source.session_id, "turn-old", "old request")
    store.interrupt_turn("turn-old")
    with get_db_connection(store.db_path) as conn:
        conn.execute(
            "UPDATE turn_journal SET recovery_json=? WHERE turn_id=?",
            (invalid_recovery, "turn-old"),
        )
        conn.commit()
    with pytest.raises(SessionForkConflictError, match="quiescent"):
        store.restart_context_session(
            source.session_id, expected_project_path=tmp_path,
            user_handoff="Recheck all work",
        )
    assert len(store.session_tree(source.session_id)) == 1


def test_context_restart_rejects_live_mcp_task_even_with_completed_turn(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path / "context-restart-task.db")
    source = store.create_session(str(tmp_path))
    store.start_turn(source.session_id, "turn-task", "watch task")
    store.complete_turn("turn-task")
    store.save_mcp_task(
        task_id="task-1", session_id=source.session_id, turn_id="turn-task",
        call_id="mcp-call", server_name="test-server",
        remote_tool_name="submit", contract_fingerprint="contract",
        server_fingerprint="server", protocol_version="2025-11-25",
        task={"status": "working"}, answered_inputs={},
    )
    with pytest.raises(SessionForkConflictError, match="external tasks"):
        store.restart_context_session(
            source.session_id, expected_project_path=tmp_path,
            user_handoff="Wait for the external task"
        )
    assert len(store.session_tree(source.session_id)) == 1


def test_context_restart_rejects_unconfirmed_side_effect_without_replay(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path / "unconfirmed-restart.db")
    root = store.create_session(str(tmp_path))
    store.start_turn(root.session_id, "turn-side-effect", "run a remote operation")
    store.save_tool_call(
        root.session_id,
        ToolCallRecord(
            call_id="side-effect",
            tool_name="run_command",
            arguments={"command_line": "true"},
            approved=True,
            dispatched=True,
            executed=False,
            result=None,
            error=None,
            timestamp=datetime.now(timezone.utc),
        ),
        turn_id="turn-side-effect",
    )
    store.complete_turn("turn-side-effect")
    with pytest.raises(SessionForkConflictError, match="ambiguous actions"):
        store.restart_context_session(
            root.session_id,
            expected_project_path=tmp_path,
            user_handoff="Do not repeat any external operations",
        )
    assert len(store.session_tree(root.session_id)) == 1


def test_context_restart_does_not_inherit_summary_from_empty_parent(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path / "restart-empty-summary.db")
    root = store.create_session(str(tmp_path))
    store.save_context_summary(
        root.session_id,
        "Parent-only private analysis and stale evidence",
        summarized_message_count=0,
    )
    child = store.restart_context_session(
        root.session_id,
        expected_project_path=tmp_path,
        user_handoff="Verify current files before doing any work",
    )
    assert child.context_summary == ""
    assert child.context_summary_message_count == 0
    assert len(child.messages) == 1
    assert "Parent-only private analysis" not in repr(child)
    assert store.load_session(root.session_id).context_summary.startswith(
        "Parent-only private analysis"
    )


@pytest.mark.parametrize("checkpoint_kind", ["restart", "native"])
@pytest.mark.parametrize("dispatched", [False, True], ids=["legacy", "current"])
def test_context_checkpoint_rejects_completed_turn_with_unknown_tool_outcome(
    tmp_path: Path, checkpoint_kind: str, dispatched: bool,
) -> None:
    store = SessionStore(tmp_path / "unknown-outcome-checkpoint.db")
    parent = store.create_session(str(tmp_path), model="openai/example")
    store.start_turn(parent.session_id, "turn-unknown", "run command")
    store.save_tool_call(
        parent.session_id,
        ToolCallRecord(
            call_id="unknown-outcome",
            tool_name="run_command",
            arguments={"command_line": "touch changed-file"},
            approved=True,
            dispatched=True,
            executed=True,
            success=None,
            result="",
            error="command timed out after dispatch",
            timestamp=datetime.now(timezone.utc),
        ),
        turn_id="turn-unknown",
    )
    if not dispatched:
        # Deliberately model a historical, inconsistent row rather than
        # admitting it through the current persistence API.
        with closing(get_db_connection(store.db_path)) as conn, conn:
            conn.execute(
                "UPDATE tool_calls SET dispatched = 0 WHERE call_id = ?",
                ("unknown-outcome",),
            )
    store.complete_turn("turn-unknown")
    assert store.load_session(parent.session_id).tool_calls[-1].success is None

    with pytest.raises(SessionForkConflictError, match="ambiguous actions"):
        if checkpoint_kind == "restart":
            store.restart_context_session(
                parent.session_id,
                expected_project_path=tmp_path,
                user_handoff="Check whether the previous command took effect",
            )
        else:
            store.install_native_context_checkpoint(
                parent.session_id,
                checkpoint_owner="openai/test-checkpoint",
                expected_project_path=tmp_path,
                expected_parent_messages=0,
                expected_parent_revision=store.session_history_revision(
                    parent.session_id
                ),
                checkpoint=[{
                    "type": "responses_compacted_input",
                    "output": [{
                        "type": "compaction",
                        "encrypted_content": "opaque-test-only",
                    }],
                }],
            )
    assert len(store.session_tree(parent.session_id)) == 1


@pytest.mark.parametrize("checkpoint_kind", ["restart", "native"])
@pytest.mark.parametrize("success", [False, True])
def test_context_checkpoint_allows_confirmed_completed_tool_outcome(
    tmp_path: Path, checkpoint_kind: str, success: bool,
) -> None:
    store = SessionStore(tmp_path / "known-outcome-checkpoint.db")
    parent = store.create_session(str(tmp_path), model="openai/example")
    store.save_tool_call(
        parent.session_id,
        ToolCallRecord(
            call_id="known-outcome",
            tool_name="run_command",
            arguments={"command_line": "true"},
            approved=True,
            dispatched=True,
            executed=True,
            success=success,
            result="" if success else None,
            error=None if success else "command exited with a known failure",
            timestamp=datetime.now(timezone.utc),
        ),
    )
    if checkpoint_kind == "restart":
        child = store.restart_context_session(
            parent.session_id, expected_project_path=tmp_path,
            user_handoff="Continue from the verified outcome",
        )
    else:
        child = store.install_native_context_checkpoint(
            parent.session_id,
            checkpoint_owner="openai/test-checkpoint",
            expected_project_path=tmp_path,
            expected_parent_messages=0,
            expected_parent_revision=store.session_history_revision(
                parent.session_id
            ),
            checkpoint=[{
                "type": "responses_compacted_input",
                "output": [{
                    "type": "compaction", "encrypted_content": "opaque-test-only",
                }],
            }],
        )
    assert child.parent_session_id == parent.session_id
    assert len(store.session_tree(parent.session_id)) == 2


def test_context_restart_refuses_inconsistent_dispatched_tool_state(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path / "restart-unknown-dispatch.db")
    parent = store.create_session(str(tmp_path))
    store.save_tool_call(
        parent.session_id,
        ToolCallRecord(
            call_id="unknown-dispatch",
            tool_name="run_command",
            arguments={"command_line": "true"},
            approved=True,
            dispatched=True,
            executed=False,
            result=None,
            error="dispatch status inconsistent",
            timestamp=datetime.now(timezone.utc),
        ),
    )
    # Exercise recovery of a corrupt/legacy database row. New writes cannot
    # create this inconsistent state via save_tool_call().
    with closing(get_db_connection(store.db_path)) as conn, conn:
        conn.execute(
            "UPDATE tool_calls SET approved = 0 WHERE call_id = ?",
            ("unknown-dispatch",),
        )
    with pytest.raises(SessionForkConflictError, match="ambiguous actions"):
        store.restart_context_session(
            parent.session_id,
            expected_project_path=tmp_path,
            user_handoff="Recheck external effects before continuing",
        )
    assert len(store.session_tree(parent.session_id)) == 1


def test_native_context_checkpoint_preserves_parent_without_replaying_actions(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path / "native-checkpoint.db")
    root = store.create_session(
        str(tmp_path), model="openai/gpt-6-luna", permission_mode="dry_run"
    )
    store.save_message(
        root.session_id,
        Message(role="user", content="Fix the feature", timestamp=datetime.now(timezone.utc)),
    )
    source_before = store.load_session(root.session_id)
    checkpoint = [{
        "type": "responses_compacted_input",
        "output": [
            {
                "type": "message", "role": "user", "id": "msg-1",
                "status": "completed",
                "content": [{"type": "input_text", "text": "Fix the feature"}],
            },
            {"type": "compaction", "id": "cp-1",
             "encrypted_content": "OPAQUE_CHECKPOINT"},
        ],
    }]
    child = store.install_native_context_checkpoint(
        root.session_id,
        checkpoint_owner="openai/test-checkpoint",
        checkpoint_credential_profile="OPENAI_BACKUP",
        expected_project_path=tmp_path,
        expected_parent_messages=1,
        expected_parent_revision=store.session_history_revision(root.session_id),
        checkpoint=checkpoint,
    )
    assert child.parent_session_id == root.session_id
    assert child.permission_mode == "dry_run"
    assert child.fork_message_count == 0
    assert len(child.messages) == 1
    assert child.messages[0].role == "assistant"
    assert child.messages[0].content == ""
    assert child.messages[0].metadata["provider_state"] == checkpoint
    assert child.messages[0].metadata["provider_state_credential_profile"] == (
        "OPENAI_BACKUP"
    )
    assert child.tool_calls == []
    assert store.list_audit_logs(child.session_id) == []
    assert store.verify_audit_log(child.session_id) == []
    assert store.load_session(root.session_id).messages == source_before.messages


def test_native_checkpoint_child_does_not_inherit_parent_summary(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path / "checkpoint-empty-summary.db")
    parent = store.create_session(str(tmp_path))
    store.save_context_summary(parent.session_id, "Old private summary")
    checkpoint = [{
        "type": "responses_compacted_input",
        "output": [{"type": "compaction", "encrypted_content": "synthetic-opaque"}],
    }]
    child = store.install_native_context_checkpoint(
        parent.session_id,
        checkpoint_owner="openai/test-checkpoint",
        expected_project_path=tmp_path,
        expected_parent_messages=0,
        expected_parent_revision=store.session_history_revision(parent.session_id),
        checkpoint=checkpoint,
    )
    assert child.context_summary == ""
    assert child.context_summary_message_count == 0
    assert len(child.messages) == 1
    assert "Old private summary" not in repr(child)
    assert store.load_session(parent.session_id).context_summary == "Old private summary"


def test_native_checkpoint_refuses_malformed_or_stale_source_atomically(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path / "native-checkpoint-guard.db")
    root = store.create_session(str(tmp_path))
    original = [{
        "type": "responses_compacted_input",
        "output": [{"type": "compaction", "encrypted_content": "opaque"}],
    }]
    with pytest.raises(SessionForkConflictError, match="source session changed"):
        store.install_native_context_checkpoint(
            root.session_id,
            checkpoint_owner="openai/test-checkpoint",
            expected_project_path=tmp_path,
            expected_parent_messages=1,
            expected_parent_revision=store.session_history_revision(root.session_id),
            checkpoint=original,
        )
    for bad in (
        [{"type": "reasoning", "id": "rs", "summary": [],
          "encrypted_content": "opaque"}],
        [{"type": "compaction", "encrypted_content": ""}],
        [{"type": "compaction", "encrypted_content": "opaque", "unsafe": True}],
        [{
            "type": "responses_compacted_input",
            "output": [
                {"type": "function_call", "call_id": "action"},
                {"type": "compaction", "encrypted_content": "opaque"},
            ],
        }],
        [{
            "type": "responses_compacted_input",
            "output": [{"type": "message", "role": "user",
                        "content": [{"type": "input_text", "text": "no compaction"}]}],
        }],
        [],
    ):
        with pytest.raises(ValueError):
            store.install_native_context_checkpoint(
                root.session_id,
                checkpoint_owner="openai/test-checkpoint",
                expected_project_path=tmp_path,
                expected_parent_messages=0,
                expected_parent_revision=store.session_history_revision(root.session_id),
                checkpoint=bad,
            )
    assert len(store.session_tree(root.session_id)) == 1


def test_native_checkpoint_rejects_same_count_rewritten_source(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path / "checkpoint-revision.db")
    root = store.create_session(str(tmp_path))
    store.save_message(
        root.session_id,
        Message(role="user", content="original",
                timestamp=datetime.now(timezone.utc)),
    )
    revision = store.session_history_revision(root.session_id)
    with get_db_connection(store.db_path) as conn, conn:
        conn.execute(
            "UPDATE messages SET content = ? WHERE session_id = ?",
            ("changed concurrently", root.session_id),
        )
    assert store.durable_message_count(root.session_id) == 1
    assert store.session_history_revision(root.session_id) != revision
    with pytest.raises(SessionForkConflictError, match="source session changed"):
        store.install_native_context_checkpoint(
            root.session_id,
            checkpoint_owner="openai/test-checkpoint",
            expected_project_path=tmp_path,
            expected_parent_messages=1,
            expected_parent_revision=revision,
            checkpoint=[{
                "type": "responses_compacted_input",
                "output": [{"type": "compaction",
                            "encrypted_content": "opaque"}],
            }],
        )
    assert len(store.session_tree(root.session_id)) == 1


def test_native_checkpoint_rejects_model_change_during_remote_compaction(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path / "checkpoint-model-race.db")
    root = store.create_session(str(tmp_path), model="openai/gpt-6-luna")
    store.save_message(
        root.session_id,
        Message(
            role="user", content="original",
            timestamp=datetime.now(timezone.utc),
        ),
    )
    revision = store.session_history_revision(root.session_id)
    store.update_session_model(root.session_id, "openai/gpt-6-astra")
    assert store.session_history_revision(root.session_id) == revision
    with pytest.raises(
        SessionForkConflictError, match="source session model changed"
    ):
        store.install_native_context_checkpoint(
            root.session_id,
            checkpoint_owner="openai/test-checkpoint",
            expected_project_path=tmp_path,
            expected_parent_messages=1,
            expected_parent_revision=revision,
            expected_parent_model="openai/gpt-6-luna",
            checkpoint=[{
                "type": "responses_compacted_input",
                "output": [
                    {"type": "compaction", "encrypted_content": "synthetic"}
                ],
            }],
        )
    assert len(store.session_tree(root.session_id)) == 1


def test_native_checkpoint_rejects_permission_change_during_remote_compaction(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path / "checkpoint-policy-race.db")
    root = store.create_session(str(tmp_path), permission_mode="plan")
    store.save_message(
        root.session_id,
        Message(
            role="user", content="original",
            timestamp=datetime.now(timezone.utc),
        ),
    )
    revision = store.session_history_revision(root.session_id)
    store.update_session_permission_mode(root.session_id, "auto_approve")
    assert store.session_history_revision(root.session_id) == revision
    with pytest.raises(
        SessionForkConflictError, match="permission mode changed"
    ):
        store.install_native_context_checkpoint(
            root.session_id,
            checkpoint_owner="openai/test-checkpoint",
            expected_project_path=tmp_path,
            expected_parent_messages=1,
            expected_parent_revision=revision,
            expected_parent_permission_mode="plan",
            checkpoint=[{
                "type": "responses_compacted_input",
                "output": [
                    {"type": "compaction", "encrypted_content": "synthetic"}
                ],
            }],
        )
    assert len(store.session_tree(root.session_id)) == 1


def test_recovery_points_skip_steering_and_preserve_full_durable_prefix(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "points.db")
    parent = store.create_session(str(tmp_path))
    now = datetime.now(timezone.utc)
    for turn, role, content in (
        ("first", "user", "First task"),
        ("first", "assistant", "Working"),
        ("first", "user", "Steering message"),
        ("first", "assistant", "Done"),
        ("second", "user", "Second task"),
        ("second", "assistant", "Done"),
        ("third", "user", "Third task"),
        ("third", "assistant", "Done"),
    ):
        store.save_message(
            parent.session_id, Message(
                role=role, content=content, timestamp=now,
                metadata={"steering": True} if content == "Steering message" else {},
            ),
            turn_id=turn,
        )
    revision, points = store.recovery_points(parent.session_id)
    assert [(p.message_count, p.prompt_excerpt) for p in points] == [
        (6, "Third task"), (4, "Second task"), (0, "First task")
    ]
    assert store.recovery_points(parent.session_id, limit=1)[1] == points[:1]
    assert revision == store.session_history_revision(parent.session_id)
    child = store.fork_session(
        parent.session_id, expected_project_path=tmp_path, message_count=4,
        _expected_parent_revision=revision,
    )
    assert len(child.messages) == 4
    assert len(store.load_session(parent.session_id).messages) == 8
    # Forked history loses original turn IDs but retains steering metadata.
    assert [p.message_count for p in store.recovery_points(child.session_id)[1]] == [0]


def test_recovery_point_stale_selection_fails_without_creating_child(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "points.db")
    parent = store.create_session(str(tmp_path))
    now = datetime.now(timezone.utc)
    store.save_message(parent.session_id, Message(role="user", content="Task", timestamp=now))
    revision, points = store.recovery_points(parent.session_id)
    assert points[0].message_count == 0
    store.save_message(parent.session_id, Message(role="assistant", content="Later", timestamp=now))
    with pytest.raises(SessionForkConflictError, match="source session changed"):
        store.fork_session(
            parent.session_id, expected_project_path=tmp_path,
            message_count=points[0].message_count, _expected_parent_revision=revision,
        )
    assert len(store.list_sessions(project_path=str(tmp_path))) == 1


def test_recovery_point_refuses_split_tool_pair(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "points.db")
    parent = store.create_session(str(tmp_path))
    now = datetime.now(timezone.utc)
    store.save_message(parent.session_id, Message(role="user", content="Task", timestamp=now))
    store.save_message(parent.session_id, Message(
        role="assistant", content="", timestamp=now,
        metadata={"tool_calls": [{"id": "call-1"}]},
    ))
    store.save_message(parent.session_id, Message(
        role="user", content="Not a complete boundary", timestamp=now,
    ))
    assert [p.message_count for p in store.recovery_points(parent.session_id)[1]] == [0]


def test_session_fork_rejects_incomplete_tool_and_turn_boundaries(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path / "boundaries.db")
    session = store.create_session(str(tmp_path))
    now = datetime.now(timezone.utc)
    store.save_message(
        session.session_id,
        Message(
            role="assistant",
            content="",
            timestamp=now,
            metadata={"tool_calls": [{"id": "call-1"}]},
        ),
    )
    store.save_message(
        session.session_id,
        Message(role="tool", content="done", timestamp=now),
    )

    with pytest.raises(ValueError, match="assistant/tool-call pair"):
        store.fork_session(session.session_id, message_count=1)

    turn_session = store.create_session(str(tmp_path))
    store.save_message(
        turn_session.session_id,
        Message(role="user", content="work", timestamp=now),
        turn_id="turn-1",
    )
    store.save_message(
        turn_session.session_id,
        Message(role="assistant", content="done", timestamp=now),
        turn_id="turn-1",
    )
    with pytest.raises(ValueError, match="splits an Ash turn"):
        store.fork_session(turn_session.session_id, message_count=1)


def test_session_fork_rejects_workspace_mismatch_without_creating_child(
    tmp_path: Path,
) -> None:
    source_workspace = tmp_path / "source"
    expected_workspace = tmp_path / "expected"
    source_workspace.mkdir()
    expected_workspace.mkdir()
    store = SessionStore(tmp_path / "fork-scope.db")
    source = store.create_session(str(source_workspace))

    with pytest.raises(ValueError, match="different workspace") as exc_info:
        store.fork_session(
            source.session_id,
            expected_project_path=expected_workspace,
        )

    assert type(exc_info.value) is ValueError
    assert store.session_tree(source.session_id)[0].children == ()


def test_session_fork_rejects_started_turn_without_mutating_journal(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path / "fork-active-turn.db")
    source = store.create_session(str(tmp_path))
    store.start_turn(source.session_id, "turn-active", "still running")
    with closing(get_db_connection(store.db_path)) as conn:
        before = conn.execute(
            "SELECT turn_id, status, started_at, completed_at FROM turn_journal "
            "WHERE session_id = ?",
            (source.session_id,),
        ).fetchall()

    with pytest.raises(SessionForkConflictError, match="finish or recover"):
        store.fork_session(source.session_id, expected_project_path=tmp_path)

    with closing(get_db_connection(store.db_path)) as conn:
        after = conn.execute(
            "SELECT turn_id, status, started_at, completed_at FROM turn_journal "
            "WHERE session_id = ?",
            (source.session_id,),
        ).fetchall()
    assert [tuple(row) for row in after] == [tuple(row) for row in before]
    assert store.session_tree(source.session_id)[0].children == ()


def test_fork_session_does_not_preload_source_history(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SessionStore(tmp_path / "fork-no-preload.db")
    source = store.create_session(str(tmp_path))
    now = datetime.now(timezone.utc)
    for content in ("one", "two", "three"):
        store.save_message(
            source.session_id,
            Message(role="user", content=content, timestamp=now),
        )
    original_load = store.load_session
    loaded_ids: list[str] = []

    def tracking_load(session_id: str, **kwargs):
        loaded_ids.append(session_id)
        return original_load(session_id, **kwargs)

    monkeypatch.setattr(store, "load_session", tracking_load)

    child = store.fork_session(source.session_id, message_count=2)

    assert loaded_ids == [child.session_id]
    assert [message.content for message in child.messages] == ["one", "two"]


def test_rewind_session_does_not_preload_full_history(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SessionStore(tmp_path / "rewind-no-preload.db")
    session = store.create_session(str(tmp_path))
    now = datetime.now(timezone.utc)
    for content in ("one", "two", "three"):
        store.save_message(
            session.session_id,
            Message(role="user", content=content, timestamp=now),
        )
    original_load = store.load_session
    loaded_ids: list[str] = []

    def tracking_load(session_id: str, **kwargs):
        loaded_ids.append(session_id)
        return original_load(session_id, **kwargs)

    monkeypatch.setattr(store, "load_session", tracking_load)

    rewound = store.rewind_session(session.session_id, 1)

    assert loaded_ids == [session.session_id]
    assert [message.content for message in rewound.messages] == ["one"]


def test_session_cleanup_deletes_only_complete_inactive_trees(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "cleanup.db")
    root = store.create_session(str(tmp_path))
    child = store.fork_session(root.session_id, branch_name="active")
    stale = "2020-01-01T00:00:00+00:00"
    with get_db_connection(store.db_path) as conn, conn:
        conn.execute(
            "UPDATE sessions SET updated_at = ? WHERE session_id = ?",
            (stale, root.session_id),
        )

    assert store.cleanup_sessions(30) == 0
    assert len(store.session_tree(root.session_id)) == 2

    with get_db_connection(store.db_path) as conn, conn:
        conn.execute(
            "UPDATE sessions SET updated_at = ? WHERE root_session_id = ?",
            (stale, root.session_id),
        )
    assert store.cleanup_sessions(30) == 2
    with pytest.raises(KeyError, match="Session not found"):
        store.load_session(child.session_id)


def test_protected_session_remains_recent_for_subsequent_retention_cleanup(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path / "retention.db")
    root = store.create_session(str(tmp_path))
    active = store.fork_session(root.session_id, branch_name="resumed")
    expired = store.create_session(str(tmp_path))
    with get_db_connection(store.db_path) as conn, conn:
        conn.execute(
            "UPDATE sessions SET updated_at = ?",
            ("2020-01-01T00:00:00+00:00",),
        )

    assert store.cleanup_sessions(
        30, project_path=str(tmp_path), protected_session_id=active.session_id
    ) == 1
    # A second Ash process applies retention while the resumed user is idle.
    other_store = SessionStore(store.db_path)
    assert other_store.cleanup_sessions(30, project_path=str(tmp_path)) == 0
    assert store.load_session(root.session_id).session_id == root.session_id
    assert store.load_session(active.session_id).session_id == active.session_id
    with pytest.raises(KeyError, match="Session not found"):
        store.load_session(expired.session_id)


def test_session_retention_does_not_delete_old_session_during_a_new_turn(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path / "retention.db")
    root = store.create_session(str(tmp_path))
    active = store.fork_session(root.session_id, branch_name="in-progress")
    expired = store.create_session(str(tmp_path))
    with get_db_connection(store.db_path) as conn, conn:
        conn.execute(
            "UPDATE sessions SET updated_at = ?",
            ("2020-01-01T00:00:00+00:00",),
        )

    # A different Ash process may apply retention while this turn is planning
    # or running a turn-start hook, before its first user message is persisted.
    lease = store.acquire_session_runtime_lease(active.session_id)
    try:
        store.start_turn(active.session_id, "active-turn", "Investigate the bug")
        other_store = SessionStore(store.db_path)
        assert other_store.cleanup_sessions(30, project_path=str(tmp_path)) == 1
    finally:
        lease.close()
    assert store.load_session(active.session_id).session_id == active.session_id
    assert store.load_session(root.session_id).session_id == root.session_id
    assert len(store.started_turns(active.session_id)) == 1
    with pytest.raises(KeyError, match="Session not found"):
        store.load_session(expired.session_id)


@pytest.mark.skipif(os.name != "posix", reason="cross-process flock is POSIX-only")
def test_cleanup_skips_expired_tree_with_leased_branch_in_another_process(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "retention.db"
    store = SessionStore(db_path)
    root = store.create_session(str(tmp_path))
    active = store.fork_session(root.session_id, branch_name="in-progress")
    expired = store.create_session(str(tmp_path))
    with get_db_connection(store.db_path) as conn, conn:
        conn.execute(
            "UPDATE sessions SET updated_at = ?",
            ("2020-01-01T00:00:00+00:00",),
        )

    ready = tmp_path / "lease-ready"
    release = tmp_path / "lease-release"
    lease_code = """
import sys
import time
from pathlib import Path
from ash.core.session import SessionStore

database = Path(sys.argv[1])
session_id = sys.argv[2]
ready = Path(sys.argv[3])
release = Path(sys.argv[4])
lease = SessionStore(database).acquire_session_runtime_lease(session_id)
try:
    ready.write_text("ready", encoding="utf-8")
    deadline = time.monotonic() + 20
    while not release.exists():
        if time.monotonic() >= deadline:
            raise TimeoutError("parent did not release test lease")
        time.sleep(0.01)
finally:
    lease.close()
"""
    cleanup_code = """
import sys
from ash.core.session import SessionStore

store = SessionStore(sys.argv[1])
print(store.cleanup_sessions(30, project_path=sys.argv[2]))
"""
    lease_process = subprocess.Popen(
        [
            sys.executable,
            "-c",
            lease_code,
            str(db_path),
            active.session_id,
            str(ready),
            str(release),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )

    try:
        deadline = time.monotonic() + 5
        while not ready.exists() and lease_process.poll() is None:
            if time.monotonic() >= deadline:
                break
            time.sleep(0.01)
        if not ready.exists():
            stdout, stderr = lease_process.communicate(timeout=5)
            pytest.fail(f"lease process did not become ready: {stdout}\n{stderr}")

        busy_cleanup = subprocess.run(
            [sys.executable, "-c", cleanup_code, str(db_path), str(tmp_path)],
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert busy_cleanup.returncode == 0, busy_cleanup.stderr
        assert busy_cleanup.stdout.strip() == "1"
        assert store.load_session(root.session_id).session_id == root.session_id
        assert store.load_session(active.session_id).session_id == active.session_id
        with pytest.raises(KeyError, match="Session not found"):
            store.load_session(expired.session_id)

        release.write_text("release", encoding="utf-8")
        stdout, stderr = lease_process.communicate(timeout=5)
        assert lease_process.returncode == 0, (stdout, stderr)

        idle_cleanup = subprocess.run(
            [sys.executable, "-c", cleanup_code, str(db_path), str(tmp_path)],
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert idle_cleanup.returncode == 0, idle_cleanup.stderr
        assert idle_cleanup.stdout.strip() == "2"
        with pytest.raises(KeyError, match="Session not found"):
            store.load_session(root.session_id)
        with pytest.raises(KeyError, match="Session not found"):
            store.load_session(active.session_id)
    finally:
        release.write_text("release", encoding="utf-8")
        if lease_process.poll() is None:
            lease_process.kill()
            lease_process.communicate(timeout=5)


def test_session_cleanup_treats_unrepresentable_retention_as_noop(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path / "cleanup.db")
    session = store.create_session(str(tmp_path))

    assert store.cleanup_sessions(10**12) == 0
    assert store.load_session(session.session_id).session_id == session.session_id


def test_session_fork_rolls_back_the_entire_child_on_copy_failure(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path / "rollback.db")
    root = store.create_session(str(tmp_path))
    store.save_message(
        root.session_id,
        Message(
            role="user",
            content="cannot copy",
            timestamp=datetime.now(timezone.utc),
        ),
    )
    with get_db_connection(store.db_path) as conn, conn:
        conn.execute(
            f"CREATE TRIGGER reject_branch_copy BEFORE INSERT ON messages "
            f"WHEN NEW.session_id != '{root.session_id}' "
            "BEGIN SELECT RAISE(ABORT, 'forced copy failure'); END"
        )

    with pytest.raises(sqlite3.IntegrityError, match="forced copy failure"):
        store.fork_session(root.session_id, branch_name="must rollback")

    assert [item.session_id for item in store.list_sessions()] == [root.session_id]
    assert store.get_session_lineage(root.session_id).children == ()


def test_discard_unchanged_leaf_fork_is_narrow_and_fail_closed(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "discard-fork.db")
    root = store.create_session(str(tmp_path))

    disposable = store.fork_session(root.session_id, branch_name="disposable")
    assert store.discard_unchanged_leaf_fork(
        disposable.session_id,
        parent_session_id=root.session_id,
        created_at=disposable.created_at,
        updated_at=disposable.updated_at,
    ) is True
    with pytest.raises(KeyError, match="Session not found"):
        store.load_session(disposable.session_id)
    assert store.get_session_lineage(root.session_id).children == ()

    modified = store.fork_session(root.session_id, branch_name="modified")
    store.save_message(
        modified.session_id,
        Message(
            role="user",
            content="keep me",
            timestamp=datetime.now(timezone.utc),
        ),
    )
    assert store.discard_unchanged_leaf_fork(
        modified.session_id,
        parent_session_id=root.session_id,
        created_at=modified.created_at,
        updated_at=modified.updated_at,
    ) is False
    assert store.load_session(modified.session_id).messages[0].content == "keep me"

    audited = store.fork_session(root.session_id, branch_name="audited")
    store.append_audit_log(
        audited.session_id,
        action_type="command_run",
        target_resource="rollback-proof",
        details={"source": "test"},
        result="SUCCESS",
    )
    assert store.discard_unchanged_leaf_fork(
        audited.session_id,
        parent_session_id=root.session_id,
        created_at=audited.created_at,
        updated_at=audited.updated_at,
    ) is False
    assert len(store.list_audit_logs(audited.session_id)) == 1

    tooled = store.fork_session(root.session_id, branch_name="tooled")
    store.save_tool_call(
        tooled.session_id,
        ToolCallRecord(
            call_id="rollback-proof-call",
            tool_name="read_file",
            arguments={"file_path": "README.md"},
            approved=True,
            executed=False,
            timestamp=datetime.now(timezone.utc),
        ),
    )
    assert store.discard_unchanged_leaf_fork(
        tooled.session_id,
        parent_session_id=root.session_id,
        created_at=tooled.created_at,
        updated_at=tooled.updated_at,
    ) is False
    assert store.load_session(tooled.session_id).tool_calls[0].call_id == (
        "rollback-proof-call"
    )

    parent = store.fork_session(root.session_id, branch_name="has-child")
    child = store.fork_session(parent.session_id, branch_name="descendant")
    assert store.discard_unchanged_leaf_fork(
        parent.session_id,
        parent_session_id=root.session_id,
        created_at=parent.created_at,
        updated_at=parent.updated_at,
    ) is False
    assert store.load_session(child.session_id).parent_session_id == parent.session_id

    assert store.discard_unchanged_leaf_fork(
        parent.session_id,
        parent_session_id="wrong-parent",
        created_at=parent.created_at,
        updated_at=parent.updated_at,
    ) is False


def test_runtime_event_log_is_ordered_idempotent_and_redacted(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "events.db")
    session = store.create_session(str(tmp_path))
    github_token = "ghp_" + "A" * 36
    base = {
        "schema_version": 1,
        "timestamp": "2026-07-10T00:00:00+00:00",
        "source": {"type": "runtime", "id": "ash"},
        "session_id": session.session_id,
        "turn_id": "turn-1",
        "operation_id": None,
        "parent_event_id": None,
    }
    events = [
        {**base, "event_id": "event-1", "type": "turn.started"},
        {
            **base,
            "event_id": "event-2",
            "type": "tool.completed",
            "output": (
                "OPENAI_API_KEY=sk-proj-abcdefghijklmnopqrstuvwxyz "
                f"github={github_token}"
            ),
        },
    ]

    assert store.save_runtime_events(events) == 2
    assert store.save_runtime_events(events) == 0
    replay = store.list_runtime_events(session.session_id, limit=1)
    remainder = store.list_runtime_events(
        session.session_id, after_sequence=replay[-1].sequence
    )

    assert [item.event["type"] for item in [*replay, *remainder]] == [
        "turn.started",
        "tool.completed",
    ]
    assert "sk-proj" not in remainder[0].event["output"]
    assert github_token not in remainder[0].event["output"]
    assert "REDACTED" in remainder[0].event["output"]


def test_runtime_event_ids_are_scoped_per_session(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "events.db")
    first = store.create_session(str(tmp_path / "first"))
    second = store.create_session(str(tmp_path / "second"))

    def event(session_id: str, event_type: str) -> dict[str, object]:
        return {
            "schema_version": 1,
            "event_id": "shared-event-id",
            "timestamp": "2026-07-10T00:00:00+00:00",
            "source": {"type": "runtime", "id": "ash"},
            "session_id": session_id,
            "turn_id": "turn-1",
            "operation_id": None,
            "parent_event_id": None,
            "type": event_type,
        }

    first_event = event(first.session_id, "turn.started")
    second_event = event(second.session_id, "turn.completed")

    assert store.save_runtime_events([first_event]) == 1
    assert store.save_runtime_events([second_event]) == 1
    assert store.save_runtime_events([first_event]) == 0
    assert store.save_runtime_events([second_event]) == 0

    assert [item.event["type"] for item in store.list_runtime_events(first.session_id)] == [
        "turn.started"
    ]
    assert [item.event["type"] for item in store.list_runtime_events(second.session_id)] == [
        "turn.completed"
    ]


def test_runtime_event_replay_validates_cursor_and_limit(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "events.db")

    with pytest.raises(ValueError, match="after_sequence"):
        store.list_runtime_events("missing", after_sequence=-1)
    with pytest.raises(ValueError, match="limit"):
        store.list_runtime_events("missing", limit=0)


def test_recent_runtime_event_tail_is_bounded_indexed_and_session_scoped(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path / "events.db")
    session = store.create_session(str(tmp_path / "project"))
    other = store.create_session(str(tmp_path / "other"))
    events = [
        {
            "event_id": f"recent-{index}",
            "session_id": session.session_id,
            "timestamp": "2026-11-21T00:00:00+00:00",
            "type": "turn.started",
        }
        for index in range(5_000)
    ]
    assert store.save_runtime_events(events) == len(events)
    assert store.save_runtime_events(
        [{"event_id": "other-session", "session_id": other.session_id, "type": "turn.started"}]
    ) == 1

    with closing(get_db_connection(store.db_path)) as conn, conn:
        conn.execute(
            "UPDATE runtime_events SET event_json = ? WHERE session_id = ? "
            "AND sequence = (SELECT MAX(sequence) FROM runtime_events WHERE session_id = ?)",
            ("not-json", session.session_id, session.session_id),
        )

    recent = store.list_recent_runtime_events(session.session_id, limit=300)
    assert len(recent) == 299
    assert recent[0].sequence == 4_701
    assert recent[-1].sequence == 4_999
    assert {item.event["session_id"] for item in recent} == {session.session_id}
    assert store.list_recent_runtime_events(other.session_id)[0].event[
        "session_id"
    ] == other.session_id
    with pytest.raises(ValueError, match="limit"):
        store.list_recent_runtime_events(session.session_id, limit=301)


def test_newer_database_schema_is_refused(tmp_path: Path) -> None:
    db_path = tmp_path / "future.db"
    with sqlite3.connect(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE schema_migrations (
                version INTEGER PRIMARY KEY,
                applied_at TIMESTAMP NOT NULL
            );
            INSERT INTO schema_migrations VALUES (999, '2026-01-01T00:00:00+00:00');
            """
        )

    with pytest.raises(SessionStorageError, match="newer"):
        SessionStore(db_path)


def test_manual_backup_is_consistent_and_never_overwrites(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions.db")
    session = store.create_session("/workspace")
    destination = tmp_path / "manual.backup"

    assert store.backup(destination) == destination
    assert (
        SessionStore(destination).load_session(session.session_id).session_id
        == session.session_id
    )
    with pytest.raises(SessionStorageError, match="already exists"):
        store.backup(destination)


def test_manual_backup_rejects_plain_parent_directory_swap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ash.core.session as session_module

    source_directory = tmp_path / "db"
    target_directory = tmp_path / "target"
    saved_directory = tmp_path / "target-original"
    replacement_directory = tmp_path / "replacement"
    source_directory.mkdir()
    target_directory.mkdir()
    replacement_directory.mkdir()
    store = SessionStore(source_directory / "sessions.db")
    store.create_session("/workspace")
    real_open = session_module.AnchoredDirectory.open
    swapped = False

    def open_then_swap(path, **kwargs):
        nonlocal swapped
        directory = real_open(path, **kwargs)
        if Path(path) == target_directory and not swapped:
            swapped = True
            target_directory.rename(saved_directory)
            replacement_directory.rename(target_directory)
        return directory

    monkeypatch.setattr(
        session_module.AnchoredDirectory,
        "open",
        staticmethod(open_then_swap),
    )

    with pytest.raises(SessionStorageError):
        store.backup(target_directory / "manual.backup")

    assert swapped is True
    assert not (target_directory / "manual.backup").exists()
    assert not (saved_directory / "manual.backup").exists()


def test_manual_backup_does_not_follow_destination_swapped_to_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ash.core.session as session_module

    store = SessionStore(tmp_path / "sessions.db")
    source_session = store.create_session("/source")
    destination = tmp_path / "manual.backup"
    victim = tmp_path / "victim.db"
    with sqlite3.connect(victim) as connection:
        connection.execute("CREATE TABLE victim_marker(value TEXT)")
        connection.execute("INSERT INTO victim_marker VALUES ('do-not-touch')")

    real_connect = sqlite3.connect
    swapped = False

    def swap_before_destination_open(database, *args, **kwargs):
        nonlocal swapped
        if Path(str(database)) == destination and not swapped:
            swapped = True
            try:
                destination.symlink_to(victim)
            except OSError as exc:
                pytest.skip(f"symlinks are unavailable: {exc}")
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(session_module.sqlite3, "connect", swap_before_destination_open)

    assert store.backup(destination) == destination
    assert swapped is False
    monkeypatch.setattr(session_module.sqlite3, "connect", real_connect)
    with real_connect(victim) as connection:
        assert connection.execute("SELECT value FROM victim_marker").fetchone() == (
            "do-not-touch",
        )
        assert (
            connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sessions'"
            ).fetchone()
            is None
        )
    assert SessionStore(destination).load_session(source_session.session_id).session_id == (
        source_session.session_id
    )
    assert source_session.session_id in {
        item.session_id for item in store.list_sessions(limit=10)
    }


def test_manual_backup_does_not_follow_source_swapped_to_symlink(
    tmp_path: Path,
) -> None:
    source = tmp_path / "sessions.db"
    store = SessionStore(source)
    source_session = store.create_session("/source")
    replacement = tmp_path / "replacement.db"
    replacement_store = SessionStore(replacement)
    replacement_session = replacement_store.create_session("/replacement")
    destination = tmp_path / "manual.backup"
    source.unlink()
    try:
        source.symlink_to(replacement)
    except OSError as exc:
        pytest.skip(f"symlinks are unavailable: {exc}")

    with pytest.raises(SessionStorageError):
        store.backup(destination)

    assert not destination.exists()
    assert SessionStore(replacement).load_session(replacement_session.session_id).session_id == (
        replacement_session.session_id
    )
    assert source_session.session_id != replacement_session.session_id


def test_manual_backup_rejects_regular_file_replacement_before_backup(
    tmp_path: Path,
) -> None:
    source = tmp_path / "sessions.db"
    store = SessionStore(source)
    source_session = store.create_session("/source")
    original = tmp_path / "sessions-original.db"
    source.rename(original)

    replacement_store = SessionStore(source)
    replacement_session = replacement_store.create_session("/replacement")
    destination = tmp_path / "manual.backup"

    with pytest.raises(SessionStorageError, match="file identity changed"):
        store.backup(destination)

    assert not destination.exists()
    assert source_session.session_id != replacement_session.session_id
    assert SessionStore(source).load_session(replacement_session.session_id).session_id == (
        replacement_session.session_id
    )


def test_manual_backup_never_copies_replacement_during_regular_file_aba_swap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ash.core.session as session_module

    source = tmp_path / "sessions.db"
    store = SessionStore(source)
    source_session = store.create_session("/source")
    replacement = tmp_path / "replacement.db"
    replacement_store = SessionStore(replacement)
    replacement_session = replacement_store.create_session("/replacement")
    destination = tmp_path / "manual.backup"
    original_hold = tmp_path / "original-held.db"
    real_copy = session_module._copy_descriptor
    swapped = False

    def swap_away_and_back(source_descriptor, destination_descriptor):
        nonlocal swapped
        if not swapped:
            swapped = True
            source.replace(original_hold)
            replacement.replace(source)
            try:
                real_copy(source_descriptor, destination_descriptor)
            finally:
                source.replace(replacement)
                original_hold.replace(source)
            return
        real_copy(source_descriptor, destination_descriptor)

    monkeypatch.setattr(session_module, "_copy_descriptor", swap_away_and_back)

    try:
        created = store.backup(destination)
    except SessionStorageError:
        assert not destination.exists()
    else:
        backup_ids = {
            item.session_id for item in SessionStore(created).list_sessions(limit=10)
        }
        assert source_session.session_id in backup_ids
        assert replacement_session.session_id not in backup_ids

    assert swapped is True
    assert SessionStore(source).load_session(source_session.session_id).session_id == (
        source_session.session_id
    )
    assert SessionStore(replacement).load_session(replacement_session.session_id).session_id == (
        replacement_session.session_id
    )


@pytest.mark.skipif(
    preferred_sqlite_journal_mode() != "WAL",
    reason="runtime intentionally avoids WAL because its SQLite version is vulnerable",
)
def test_manual_backup_rejects_live_uncoordinated_wal_then_succeeds_after_close(
    tmp_path: Path,
) -> None:
    source = tmp_path / "sessions.db"
    store = SessionStore(source)
    destination = tmp_path / "manual.backup"

    writer = sqlite3.connect(source)
    try:
        writer.execute("PRAGMA wal_autocheckpoint=0")
        session_id = "wal-session"
        writer.execute(
            """
            INSERT INTO sessions (
                session_id, project_path, created_at, title, updated_at, model
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                session_id,
                "/wal",
                "2026-09-23T00:00:00+00:00",
                "from wal",
                "2026-09-23T00:00:00+00:00",
                "provider/model",
            ),
        )
        writer.commit()
        assert Path(f"{source}-wal").exists()

        with pytest.raises(SessionStorageError, match="WAL sidecar"):
            store.backup(destination)
        assert not destination.exists()
    finally:
        writer.close()

    assert store.backup(destination) == destination
    assert SessionStore(destination).load_session(session_id).title == "from wal"


def test_manual_backup_quiesces_concurrent_session_writer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ash.core.session as session_module

    source = tmp_path / "sessions.db"
    store = SessionStore(source)
    original = store.create_session("/before-backup")
    destination = tmp_path / "manual.backup"
    copy_entered = threading.Event()
    writer_started = threading.Event()
    writer_done = threading.Event()
    writer_reached_acquire = threading.Event()
    writer_session_id: list[str] = []
    writer_errors: list[BaseException] = []
    completed_during_copy: list[bool] = []
    real_copy = session_module._copy_descriptor
    real_acquire = session_module._acquire_database_coordination

    def observe_acquire(
        db_path,
        *,
        exclusive,
        coordination_parent_descriptor=None,
    ):
        if threading.current_thread().name == "backup-writer" and not exclusive:
            writer_reached_acquire.set()
        return real_acquire(
            db_path,
            exclusive=exclusive,
            coordination_parent_descriptor=coordination_parent_descriptor,
        )

    def writer() -> None:
        assert copy_entered.wait(5)
        writer_started.set()
        try:
            session = store.create_session("/during-backup")
            writer_session_id.append(session.session_id)
        except BaseException as exc:
            writer_errors.append(exc)
        finally:
            writer_done.set()

    def observe_copy(*args, **kwargs):
        copy_entered.set()
        assert writer_started.wait(5)
        assert writer_reached_acquire.wait(5)
        completed_during_copy.append(writer_done.wait(0.25))
        return real_copy(*args, **kwargs)

    monkeypatch.setattr(
        session_module,
        "_acquire_database_coordination",
        observe_acquire,
    )
    monkeypatch.setattr(session_module, "_copy_descriptor", observe_copy)
    writer_thread = threading.Thread(target=writer, name="backup-writer")
    writer_thread.start()
    try:
        assert store.backup(destination) == destination
        writer_thread.join(5)
    finally:
        copy_entered.set()
        writer_thread.join(5)

    assert not writer_thread.is_alive()
    assert completed_during_copy == [False]
    assert writer_errors == []
    assert len(writer_session_id) == 1
    backup_ids = {
        item.session_id for item in SessionStore(destination).list_sessions(limit=10)
    }
    live_ids = {item.session_id for item in SessionStore(source).list_sessions(limit=10)}
    assert original.session_id in backup_ids
    assert writer_session_id[0] not in backup_ids
    assert writer_session_id[0] in live_ids


@pytest.mark.skipif(os.name != "posix", reason="cross-process flock is POSIX-only")
def test_manual_backup_quiesces_cross_process_session_connection(
    tmp_path: Path,
) -> None:
    source = tmp_path / "sessions.db"
    store = SessionStore(source)
    original = store.create_session("/before-backup")
    destination = tmp_path / "manual.backup"
    attempt = tmp_path / "backup-attempt"
    result = tmp_path / "backup-result"
    held_connection = get_db_connection(source)
    child: subprocess.Popen[str] | None = None

    child_code = """
from pathlib import Path
import sys
import ash.core.session as session_module
from ash.core.session import SessionStore

database = Path(sys.argv[1])
destination = Path(sys.argv[2])
attempt = Path(sys.argv[3])
result = Path(sys.argv[4])
real_acquire = session_module._acquire_database_coordination

def marked_acquire(
    db_path,
    *,
    exclusive,
    coordination_parent_descriptor=None,
):
    if exclusive:
        attempt.write_text("waiting", encoding="utf-8")
    return real_acquire(
        db_path,
        exclusive=exclusive,
        coordination_parent_descriptor=coordination_parent_descriptor,
    )

session_module._acquire_database_coordination = marked_acquire
store = SessionStore(database)
try:
    store.backup(destination)
except BaseException as exc:
    result.write_text("error:" + repr(exc), encoding="utf-8")
    raise
else:
    result.write_text("ok", encoding="utf-8")
"""

    try:
        child = subprocess.Popen(
            [
                sys.executable,
                "-c",
                child_code,
                str(source),
                str(destination),
                str(attempt),
                str(result),
            ],
            text=True,
        )
        deadline = time.monotonic() + 5
        while not attempt.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert attempt.exists()
        time.sleep(0.25)
        assert child.poll() is None
        assert not result.exists()
    finally:
        held_connection.close()

    assert child is not None
    child.wait(timeout=5)
    assert child.returncode == 0
    assert result.read_text(encoding="utf-8") == "ok"
    backup_ids = {
        item.session_id for item in SessionStore(destination).list_sessions(limit=10)
    }
    assert original.session_id in backup_ids


def test_manual_backup_rejects_reentrant_open_connection(
    tmp_path: Path,
) -> None:
    source = tmp_path / "sessions.db"
    store = SessionStore(source)
    store.create_session("/workspace")
    destination = tmp_path / "manual.backup"

    with get_db_connection(source):
        with pytest.raises(SessionStorageError, match="current thread holds"):
            store.backup(destination)

    assert not destination.exists()


def test_nested_database_read_completes_while_writer_is_queued(tmp_path: Path) -> None:
    import ash.core.session as session_module

    source = tmp_path / "sessions.db"
    store = SessionStore(source)
    first_opened = threading.Event()
    attempt_nested = threading.Event()
    nested_done = threading.Event()
    release_first = threading.Event()
    writer_done = threading.Event()
    errors: list[BaseException] = []

    def reader() -> None:
        first = None
        try:
            first = get_db_connection(source)
            first_opened.set()
            assert attempt_nested.wait(5)
            with closing(get_db_connection(source)) as second:
                assert second.execute("SELECT 1").fetchone()[0] == 1
            nested_done.set()
            assert release_first.wait(5)
        except BaseException as exc:
            errors.append(exc)
        finally:
            if first is not None:
                first.close()

    def writer() -> None:
        try:
            with session_module.exclusive_database_access(source):
                pass
        except BaseException as exc:
            errors.append(exc)
        finally:
            writer_done.set()

    reader_thread = threading.Thread(target=reader)
    reader_thread.start()
    assert first_opened.wait(5)

    writer_thread = threading.Thread(target=writer)
    writer_thread.start()
    state = session_module._database_coordination_state(store.db_path)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        with state.condition:
            if state.waiting_writers:
                break
        time.sleep(0.005)
    else:
        release_first.set()
        reader_thread.join(5)
        writer_thread.join(5)
        pytest.fail("writer never entered the coordination queue")

    attempt_nested.set()
    try:
        assert nested_done.wait(2), "nested reader blocked behind the queued writer"
        assert not writer_done.is_set()
    finally:
        release_first.set()
        reader_thread.join(5)
        writer_thread.join(5)

    assert not reader_thread.is_alive()
    assert not writer_thread.is_alive()
    assert writer_done.is_set()
    assert errors == []


@pytest.mark.skipif(os.name == "nt", reason="descriptor-anchored POSIX regression")
def test_exclusive_database_access_parent_swap_fails_without_writing_replacement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ash.core.session as session_module
    import ash.safety.anchored_fs as anchored_fs

    state_root = tmp_path / "state"
    state_root.mkdir()
    source = state_root / "db" / "sessions.db"
    saved_root = tmp_path / "state-saved"
    replacement = tmp_path / "replacement"
    replacement.mkdir()
    real_open_or_create = anchored_fs._open_or_create_directory
    swapped = False

    def open_or_create_then_swap(
        parent_descriptor,
        name,
        *,
        create,
        expected=None,
        traversal_only=False,
    ):
        nonlocal swapped
        if name == "db" and not swapped:
            state_root.rename(saved_root)
            state_root.symlink_to(replacement, target_is_directory=True)
            swapped = True
        return real_open_or_create(
            parent_descriptor,
            name,
            create=create,
            expected=expected,
            traversal_only=traversal_only,
        )

    monkeypatch.setattr(
        anchored_fs,
        "_open_or_create_directory",
        open_or_create_then_swap,
    )

    with pytest.raises(SessionStorageError):
        with session_module.exclusive_database_access(source):
            pass

    assert swapped is True
    assert not (replacement / "db").exists()


def test_manual_backup_fails_closed_without_descriptor_validation_support(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ash.core.session as session_module

    store = SessionStore(tmp_path / "sessions.db")
    store.create_session("/workspace")
    destination = tmp_path / "manual.backup"

    real_connect = session_module.sqlite3.connect

    class ConnectionWithoutDeserialize:
        def close(self) -> None:
            return None

    def connect_without_deserialize(database, *args, **kwargs):
        if database == ":memory:":
            return ConnectionWithoutDeserialize()
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(session_module.sqlite3, "connect", connect_without_deserialize)

    with pytest.raises(
        SessionStorageError,
        match="Secure session backup validation is unavailable",
    ):
        store.backup(destination)

    assert not destination.exists()


def test_message_storage_round_trips_in_insert_order(tmp_path: Path) -> None:
    db_path = tmp_path / "session_store.db"
    store = SessionStore(db_path)
    session = store.create_session(project_path="/workspace")

    first = Message(
        role="user",
        content="Build the config loader.",
        timestamp=datetime(2026, 6, 2, 10, 0, tzinfo=timezone.utc),
        metadata={"turn": 1},
    )
    second = Message(
        role="assistant",
        content="Done.",
        timestamp=datetime(2026, 6, 2, 10, 1, tzinfo=timezone.utc),
        metadata={"tokens": 42},
    )

    store.save_message(session.session_id, first)
    store.save_message(session.session_id, second)

    loaded = store.load_session(session.session_id)

    assert loaded.messages == [first, second]


def test_tool_call_storage_inserts_and_updates_records(tmp_path: Path) -> None:
    db_path = tmp_path / "session_store.db"
    store = SessionStore(db_path)
    session = store.create_session(project_path="/workspace")

    record = ToolCallRecord(
        call_id="call-1",
        tool_name="write_file",
        arguments={"path": "ash/config.py"},
        approved=True,
        executed=False,
        timestamp=datetime(2026, 6, 2, 11, 0, tzinfo=timezone.utc),
    )
    updated = record.model_copy(
        update={
            "dispatched": True,
            "executed": True,
            "result": "SUCCESS",
            "timestamp": datetime(2026, 6, 2, 11, 1, tzinfo=timezone.utc),
        }
    )

    store.save_tool_call(session.session_id, record)
    store.save_tool_call(session.session_id, updated)

    loaded = store.load_session(session.session_id)

    assert loaded.tool_calls == [updated]


@pytest.mark.parametrize(
    ("approved", "dispatched", "executed"),
    [(False, True, False), (False, False, True), (True, False, True)],
)
def test_tool_call_save_rejects_impossible_lifecycle_states(
    tmp_path: Path, approved: bool, dispatched: bool, executed: bool,
) -> None:
    store = SessionStore(tmp_path / "invalid-state.db")
    session = store.create_session(str(tmp_path))
    record = ToolCallRecord(
        call_id="invalid-call", tool_name="run_command",
        arguments={"command_line": "echo test"},
        approved=approved, dispatched=dispatched, executed=executed,
        timestamp=datetime.now(timezone.utc),
    )
    with pytest.raises(SessionStorageError, match="inconsistent tool-call state"):
        store.save_tool_call(session.session_id, record)
    assert store.load_session(session.session_id).tool_calls == []


def test_tool_call_save_rejects_identity_rebinding_and_state_rollback(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path / "tool-call-identity.db")
    session = store.create_session(str(tmp_path))
    original = ToolCallRecord(
        call_id="fixed-call", tool_name="run_command",
        arguments={"command_line": "echo safe"},
        approved=True, dispatched=False, executed=False,
        timestamp=datetime.now(timezone.utc),
    )
    store.save_tool_call(session.session_id, original, turn_id="turn-original")

    for conflicting in (
        original.model_copy(update={"tool_name": "write_file"}),
        original.model_copy(update={"arguments": {"command_line": "echo unsafe"}}),
    ):
        with pytest.raises(SessionStorageError, match="conflicting tool-call identity"):
            store.save_tool_call(session.session_id, conflicting)
    with pytest.raises(SessionStorageError, match="conflicting tool-call identity"):
        store.save_tool_call(
            session.session_id, original, turn_id="turn-other"
        )

    dispatched = original.model_copy(update={"dispatched": True})
    store.save_tool_call(session.session_id, dispatched, turn_id="turn-original")
    completed = dispatched.model_copy(update={
        "executed": True, "success": True, "result": "done", "exit_code": 0,
    })
    store.save_tool_call(session.session_id, completed, turn_id="turn-original")
    store.save_tool_call(session.session_id, completed, turn_id="turn-original")
    for changed in (
        completed.model_copy(update={"dispatched": False}),
        completed.model_copy(update={"approved": False}),
        completed.model_copy(update={"executed": False}),
        completed.model_copy(update={"result": "different"}),
    ):
        with pytest.raises(SessionStorageError):
            store.save_tool_call(session.session_id, changed)

    assert store.load_session(session.session_id).tool_calls == [completed]


def test_tool_call_finalization_cannot_undo_durable_dispatch(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "tool-finalization-state.db")
    session = store.create_session(str(tmp_path))
    original = ToolCallRecord(
        call_id="dispatched-call", tool_name="run_command",
        arguments={"command_line": "echo saved"},
        approved=True, dispatched=True, executed=False,
        timestamp=datetime.now(timezone.utc),
    )
    store.save_tool_call(session.session_id, original)
    message = Message(
        role="tool", content="not executed",
        timestamp=original.timestamp,
        metadata={"call_id": original.call_id},
    )
    with pytest.raises(SessionStorageError, match="cannot move backward"):
        store.finalize_tool_call_with_message(
            session.session_id,
            original.model_copy(update={
                "approved": False, "dispatched": False, "result": "not executed",
            }),
            message,
        )
    assert store.load_session(session.session_id).tool_calls == [original]

    completed = original.model_copy(update={
        "executed": True, "result": "done", "success": True, "exit_code": 0,
    })
    assert store.finalize_tool_call_with_message(
        session.session_id,
        completed,
        message.model_copy(update={"content": "done"}),
    )
    assert store.load_session(session.session_id).tool_calls == [completed]


def test_tool_call_terminal_success_without_output_cannot_be_rewritten(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path / "empty-output-tool.db")
    session = store.create_session(str(tmp_path))
    completed = ToolCallRecord(
        call_id="empty-output", tool_name="run_command",
        arguments={"command_line": "true"}, approved=True,
        dispatched=True, executed=True, success=True, exit_code=0,
        timestamp=datetime.now(timezone.utc),
    )
    store.save_tool_call(session.session_id, completed)
    with pytest.raises(SessionStorageError, match="terminal tool-call"):
        store.save_tool_call(session.session_id, completed.model_copy(update={
            "success": False, "exit_code": 1,
        }))
    assert store.load_session(session.session_id).tool_calls == [completed]


def test_terminal_tool_message_seals_call_even_without_result_fields(
    tmp_path: Path,
) -> None:
    """A denied/no-op terminal result cannot later turn into an executed call."""
    store = SessionStore(tmp_path / "terminal-without-record-result.db")
    session = store.create_session(str(tmp_path))
    original = ToolCallRecord(
        call_id="denied-call", tool_name="run_command",
        arguments={"command_line": "echo not-run"},
        approved=False, dispatched=False, executed=False,
        timestamp=datetime.now(timezone.utc),
    )
    message = Message(
        role="tool", content='{"success":false,"error":"denied"}',
        timestamp=original.timestamp, metadata={"call_id": original.call_id},
    )
    assert store.finalize_tool_call_with_message(
        session.session_id, original, message
    ) is True
    changed = original.model_copy(update={
        "approved": True, "dispatched": True, "executed": True,
        "result": "unverified execution", "success": True, "exit_code": 0,
    })
    with pytest.raises(SessionStorageError, match="terminal tool-call"):
        store.save_tool_call(session.session_id, changed)
    with pytest.raises(SessionStorageError, match="terminal tool-call"):
        store.finalize_tool_call_with_message(session.session_id, changed, message)
    with pytest.raises(SessionStorageError, match="terminal tool-call"):
        store.save_tool_call(
            session.session_id, original, turn_id="unrelated-later-turn"
        )
    altered_timestamp = original.model_copy(update={
        "timestamp": datetime(2030, 1, 1, tzinfo=timezone.utc),
    })
    with pytest.raises(SessionStorageError, match="terminal tool-call"):
        store.save_tool_call(session.session_id, altered_timestamp)
    with pytest.raises(SessionStorageError, match="terminal tool-call"):
        store.finalize_tool_call_with_message(
            session.session_id, altered_timestamp, message,
        )
    assert store.load_session(session.session_id).tool_calls == [original]
    assert [
        m for m in store.load_session(session.session_id).messages if m.role == "tool"
    ] == [message]


def test_tool_call_ids_are_scoped_per_session(tmp_path: Path) -> None:
    db_path = tmp_path / "session_store.db"
    store = SessionStore(db_path)
    first = store.create_session(project_path="/workspace/first")
    second = store.create_session(project_path="/workspace/second")
    first_record = ToolCallRecord(
        call_id="shared-call-id",
        tool_name="write_file",
        arguments={"path": "first.txt"},
        approved=True,
        executed=False,
        dispatched=True,
        timestamp=datetime(2026, 6, 2, 11, 0, tzinfo=timezone.utc),
    )
    second_record = ToolCallRecord(
        call_id="shared-call-id",
        tool_name="read_file",
        arguments={"file_path": "second.txt"},
        approved=False,
        executed=False,
        dispatched=False,
        timestamp=datetime(2026, 6, 2, 11, 1, tzinfo=timezone.utc),
    )

    store.save_tool_call(first.session_id, first_record, turn_id="turn-first")
    store.save_tool_call(second.session_id, second_record, turn_id="turn-second")

    assert store.load_session(first.session_id).tool_calls == [first_record]
    assert store.load_session(second.session_id).tool_calls == [second_record]
    assert (
        store.tool_call_for_recovery(
            first.session_id,
            "turn-first",
            "shared-call-id",
        )["tool_name"]
        == "write_file"
    )
    assert (
        store.tool_call_for_recovery(
            second.session_id,
            "turn-second",
            "shared-call-id",
        )["tool_name"]
        == "read_file"
    )


def test_audit_log_hash_chain_detects_tampering(tmp_path: Path) -> None:
    db_path = tmp_path / "session_store.db"
    store = SessionStore(db_path)
    session = store.create_session(project_path="/workspace")

    first = store.append_audit_log(
        session.session_id,
        action_type="user_approval",
        target_resource="write_file",
        details={"call_id": "call-1", "path": "a.py"},
        result="APPROVED",
    )
    second = store.append_audit_log(
        session.session_id,
        action_type="file_write",
        target_resource="write_file",
        details={"call_id": "call-1", "success": True},
        result="SUCCESS",
    )

    assert first.previous_hash == ""
    assert second.previous_hash == first.sha256_hash
    assert store.verify_audit_log(session.session_id) == []

    with get_db_connection(db_path) as conn, conn:
        conn.execute(
            "UPDATE audit_logs SET details_json = ? WHERE log_id = ?",
            ('{"call_id":"call-1","success":false}', second.log_id),
        )

    assert store.verify_audit_log(session.session_id) == [
        f"audit log {second.log_id} sha256_hash mismatch"
    ]


def test_automatic_context_restart_rejects_tampered_parent_audit_atomically(
    tmp_path: Path,
) -> None:
    """The durable fork boundary must not trust only an outer caller check."""
    from ash.core.checkpoints import recover_interrupted_turns
    from ash.safety.guard import SafetyGuard

    store = SessionStore(tmp_path / "audit-fork.db")
    source = store.create_session(str(tmp_path), model="openai/gpt-6-luna")
    store.start_turn(source.session_id, "source-turn", "Fix the code")
    store.save_tool_call(
        source.session_id,
        ToolCallRecord(
            call_id="known-edit",
            tool_name="replace_file_content",
            arguments={"file_path": "module.py"},
            approved=True,
            dispatched=True,
            executed=True,
            success=True,
            result="edit completed",
            error=None,
            timestamp=datetime.now(timezone.utc),
        ),
        turn_id="source-turn",
    )
    store.interrupt_turn("source-turn")
    recovery = recover_interrupted_turns(
        store, SafetyGuard(tmp_path), source.session_id,
        include_quiescent_interrupted=True,
    )
    assert not recovery.needs_attention
    audit = store.append_audit_log(
        source.session_id,
        action_type="file_write",
        target_resource="replace_file_content",
        details={"call_id": "known-edit", "success": True},
        result="SUCCESS",
    )
    with get_db_connection(store.db_path) as conn, conn:
        conn.execute(
            "UPDATE audit_logs SET details_json = ? WHERE log_id = ?",
            ('{"call_id":"known-edit","success":false}', audit.log_id),
        )
    assert store.verify_audit_log(source.session_id)

    with pytest.raises(SessionForkConflictError, match="audit integrity"):
        store.restart_context_session(
            source.session_id,
            expected_project_path=tmp_path,
            user_handoff="Reinspect the existing edit before continuing",
            automatic=True,
        )
    assert len(store.session_tree(source.session_id)) == 1


def test_audit_append_serializes_chain_tail_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "session_store.db"
    first_store = SessionStore(db_path)
    session = first_store.create_session(project_path=str(tmp_path))
    second_store = SessionStore(db_path)
    original_append = SessionStore._append_audit_log_in_connection
    first_entered = threading.Event()
    release_first = threading.Event()
    second_entered = threading.Event()
    counter_lock = threading.Lock()
    calls = 0

    def controlled_append(self, conn, session_id, **kwargs):
        nonlocal calls
        with counter_lock:
            calls += 1
            call_number = calls
        if call_number == 1:
            first_entered.set()
            assert release_first.wait(timeout=2)
        elif call_number == 2:
            second_entered.set()
        return original_append(self, conn, session_id, **kwargs)

    monkeypatch.setattr(
        SessionStore,
        "_append_audit_log_in_connection",
        controlled_append,
    )
    errors: list[BaseException] = []

    def append(store: SessionStore, target: str) -> None:
        try:
            store.append_audit_log(
                session.session_id,
                action_type="tool_call",
                target_resource=target,
                details={"target": target},
                result="SUCCESS",
            )
        except BaseException as exc:
            errors.append(exc)

    first = threading.Thread(target=append, args=(first_store, "first"))
    second = threading.Thread(target=append, args=(second_store, "second"))
    first.start()
    assert first_entered.wait(timeout=2)
    second.start()
    try:
        assert second_entered.wait(timeout=0.1) is False
    finally:
        release_first.set()
    first.join(timeout=2)
    second.join(timeout=2)

    assert not first.is_alive()
    assert not second.is_alive()
    assert errors == []
    assert first_store.verify_audit_log(session.session_id) == []


def test_connection_uses_safe_journal_mode_and_foreign_keys(tmp_path: Path) -> None:
    db_path = tmp_path / "session_store.db"

    conn = get_db_connection(db_path)
    try:
        assert (
            conn.execute("PRAGMA journal_mode;").fetchone()[0].upper()
            == preferred_sqlite_journal_mode()
        )
        assert conn.execute("PRAGMA synchronous;").fetchone()[0] == 1
        assert conn.execute("PRAGMA foreign_keys;").fetchone()[0] == 1
    finally:
        conn.close()


def test_connection_initialization_failure_closes_live_sqlite_handle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ash.core.session as session_module

    store = SessionStore(tmp_path / "sessions.db")
    original = store.create_session(str(tmp_path))
    primary = sqlite3.OperationalError("synthetic journal configuration failure")
    opened: list[sqlite3.Connection] = []

    def fail_after_connect(connection: sqlite3.Connection) -> str:
        assert connection.execute("SELECT 1").fetchone()[0] == 1
        opened.append(connection)
        raise primary

    try:
        with monkeypatch.context() as patch:
            patch.setattr(session_module, "configure_sqlite_journal_mode", fail_after_connect)
            with pytest.raises(sqlite3.OperationalError) as error:
                store.open_connection()
        assert error.value is primary
        assert len(opened) == 1
        with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
            opened[0].execute("SELECT 1")
        with session_module.exclusive_database_access(store.db_path):
            pass
        assert store.load_session(original.session_id).session_id == original.session_id
    finally:
        for connection in opened:
            connection.close()


@pytest.mark.skipif(os.name != "posix", reason="simulates a missing POSIX coordination backend")
def test_connection_refuses_missing_database_coordination_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ash.core.session as session_module

    store = SessionStore(tmp_path / "sessions.db")
    before = store.create_session(project_path=str(tmp_path))

    with monkeypatch.context() as patch:
        patch.setattr(session_module, "fcntl", None)
        with pytest.raises(SessionStorageError, match="database coordination is unavailable"):
            with closing(store.open_connection()):
                pass  # Refuse rather than accept a process-local-only lease.

    # Failed acquisition did not leak the in-process reservation.
    with session_module.exclusive_database_access(store.db_path):
        pass
    assert store.load_session(before.session_id).session_id == before.session_id


@pytest.mark.skipif(os.name != "posix", reason="POSIX advisory lock regression")
def test_session_runtime_lease_rejects_second_active_owner(tmp_path: Path) -> None:
    db_path = tmp_path / "session_store.db"
    first_store = SessionStore(db_path)
    session = first_store.create_session(project_path=str(tmp_path))
    second_store = SessionStore(db_path)

    first_lease = first_store.acquire_session_runtime_lease(session.session_id)
    try:
        with pytest.raises(SessionStorageError, match="active in another Ash process"):
            second_store.acquire_session_runtime_lease(session.session_id)
    finally:
        first_lease.close()

    second_lease = second_store.acquire_session_runtime_lease(session.session_id)
    second_lease.close()


@pytest.mark.asyncio
async def test_write_transaction_serializes_concurrent_writes(tmp_path: Path) -> None:
    db_path = tmp_path / "session_store.db"

    with get_db_connection(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE writes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                label TEXT NOT NULL
            )
            """
        )

    gate = asyncio.Event()
    entered: list[str] = []

    async def write_first() -> None:
        async with write_transaction(db_path) as conn:
            entered.append("first-start")
            await gate.wait()
            conn.execute("INSERT INTO writes (label) VALUES (?)", ("first",))
            entered.append("first-end")

    async def write_second() -> None:
        async with write_transaction(db_path) as conn:
            entered.append("second-start")
            conn.execute("INSERT INTO writes (label) VALUES (?)", ("second",))
            entered.append("second-end")

    first_task = asyncio.create_task(write_first())
    await asyncio.sleep(0)
    second_task = asyncio.create_task(write_second())
    await asyncio.sleep(0.05)

    assert entered == ["first-start"]

    gate.set()
    await asyncio.gather(first_task, second_task)

    with get_db_connection(db_path) as conn:
        labels = [
            row["label"]
            for row in conn.execute(
                "SELECT label FROM writes ORDER BY id ASC"
            ).fetchall()
        ]

    assert entered == ["first-start", "first-end", "second-start", "second-end"]
    assert labels == ["first", "second"]


def test_write_transaction_can_contend_across_sequential_event_loops(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "session_store.db"
    SessionStore(db_path)

    async def contend() -> None:
        entered = asyncio.Event()
        release = asyncio.Event()

        async def first() -> None:
            async with write_transaction(db_path):
                entered.set()
                await release.wait()

        async def second() -> None:
            await entered.wait()
            async with write_transaction(db_path):
                return

        first_task = asyncio.create_task(first())
        second_task = asyncio.create_task(second())
        await entered.wait()
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(first_task, second_task)

    asyncio.run(contend())
    asyncio.run(contend())


def test_get_recent_session_summaries(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "test.db")
    s1 = store.create_session(str(tmp_path))
    s2 = store.create_session(str(tmp_path))

    store.save_message(
        s1.session_id,
        Message(role="user", content="hello", timestamp=datetime.now(timezone.utc)),
    )
    store.save_message(
        s2.session_id,
        Message(role="user", content="goodbye", timestamp=datetime.now(timezone.utc)),
    )

    summaries = store.get_recent_session_summaries(str(tmp_path), limit=2)
    assert len(summaries) == 2
    assert any("hello" in s for s in summaries)
    assert any("goodbye" in s for s in summaries)


def test_recent_session_summaries_are_bounded_recent_tails(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "test.db")
    session = store.create_session(str(tmp_path))
    for index in range(40):
        store.save_message(
            session.session_id,
            Message(
                role="user",
                content=f"message-{index:02d} " + ("x" * 180),
                timestamp=datetime.now(timezone.utc),
            ),
        )

    summaries = store.get_recent_session_summaries(str(tmp_path), limit=1)

    assert len(summaries) == 1
    assert len(summaries[0]) <= 2000
    assert "message-39" in summaries[0]
    assert "message-00" not in summaries[0]


def test_session_scope_resolves_equivalent_project_paths(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    alias = tmp_path / "alias"
    try:
        alias.symlink_to(project, target_is_directory=True)
    except OSError:
        pytest.skip("directory symlinks are unavailable")
    store = SessionStore(tmp_path / "test.db")
    session = store.create_session(str(alias))

    listed = store.list_sessions(project_path=str(project))

    assert [item.session_id for item in listed] == [session.session_id]
    assert session.project_path == str(project.resolve())


def test_session_resolution_supports_exact_id_and_case_insensitive_title(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path / "test.db")
    older = store.create_session(str(tmp_path))
    store.create_session(str(tmp_path))
    store.rename_session(older.session_id, "Auth Refactor")

    assert (
        store.resolve_session(older.session_id, str(tmp_path)).session_id
        == older.session_id
    )
    assert (
        store.resolve_session("auth refactor", str(tmp_path)).session_id
        == older.session_id
    )
    assert store.latest_session(str(tmp_path)).session_id == older.session_id


def test_session_resolution_rejects_ambiguous_and_cross_project_references(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path / "test.db")
    first = store.create_session(str(tmp_path))
    second = store.create_session(str(tmp_path))
    third = store.create_session(str(tmp_path))
    foreign = store.create_session(str(tmp_path / "other"))
    store.rename_session(first.session_id, "duplicate")
    store.rename_session(second.session_id, "DUPLICATE")
    store.rename_session(third.session_id, "Duplicate")

    with pytest.raises(SessionResolutionError, match="ambiguous"):
        store.resolve_session("duplicate", str(tmp_path))
    with pytest.raises(SessionResolutionError, match="different project"):
        store.resolve_session(foreign.session_id, str(tmp_path))
    with pytest.raises(SessionResolutionError, match="no session"):
        store.resolve_session("missing", str(tmp_path))


def test_list_and_rename_sessions(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions.db")
    first = store.create_session(str(tmp_path))
    second = store.create_session(str(tmp_path / "other"))
    store.save_message(
        first.session_id,
        Message(role="user", content="hello", timestamp=datetime.now(timezone.utc)),
    )
    store.rename_session(first.session_id, "  feature   work  ")

    project_sessions = store.list_sessions(project_path=str(tmp_path))
    assert [item.session_id for item in project_sessions] == [first.session_id]
    assert project_sessions[0].title == "feature work"
    assert project_sessions[0].message_count == 1
    assert store.list_sessions(query="feature")[0].session_id == first.session_id
    assert second.session_id in {
        item.session_id for item in store.list_sessions(limit=10)
    }


def test_session_list_limit_is_bounded(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions.db")

    with pytest.raises(ValueError, match="limit must be between 1 and 1000"):
        store.list_sessions(limit=1001)


def test_session_tree_and_lineage_fail_closed_above_node_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ash.core.session as session_module

    monkeypatch.setattr(session_module, "MAX_SESSION_TREE_NODES", 2)
    store = SessionStore(tmp_path / "sessions.db")
    root = store.create_session(str(tmp_path))
    first = store.fork_session(root.session_id, branch_name="first")
    store.fork_session(root.session_id, branch_name="second")
    store.fork_session(root.session_id, branch_name="third")
    store.fork_session(first.session_id, branch_name="grandchild")

    with pytest.raises(SessionStorageError, match="child-node limit"):
        store.get_session_lineage(root.session_id)
    with pytest.raises(SessionStorageError, match="session tree exceeds"):
        store.session_tree(first.session_id)


def test_rename_session_rejects_oversized_title_without_mutation(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions.db")
    session = store.create_session(str(tmp_path))
    store.rename_session(session.session_id, "Original")

    with pytest.raises(ValueError, match="session title cannot exceed 256 characters"):
        store.rename_session(session.session_id, "x" * 257)

    assert store.load_session(session.session_id).title == "Original"


def test_fork_title_suffix_stays_within_session_title_limit(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions.db")
    session = store.create_session(str(tmp_path))
    store.rename_session(session.session_id, "x" * 256)

    fork = store.fork_session(session.session_id)

    assert fork.title.endswith(" (fork)")
    assert len(fork.title) <= 256


def test_create_session_rejects_oversized_model_metadata(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions.db")

    with pytest.raises(ValueError, match="session model cannot exceed 512 UTF-8 bytes"):
        store.create_session(str(tmp_path), model="x" * 513)

    assert store.list_sessions(limit=10) == []


def test_session_summary_search_matches_redacted_context_summary(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path / "sessions.db")
    session = store.create_session(str(tmp_path))
    store.save_context_summary(session.session_id, "Reviewed authentication flow")

    matching = store.list_sessions(project_path=str(tmp_path), query="authentication")
    non_matching = store.list_sessions(project_path=str(tmp_path), query="payments")

    assert [item.session_id for item in matching] == [session.session_id]
    assert matching[0].context_summary == "Reviewed authentication flow"
    assert non_matching == []


def test_session_message_search_is_project_scoped_and_excludes_tool_output(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path / "sessions.db")
    project = tmp_path / "project"
    other_project = tmp_path / "other"
    project.mkdir()
    other_project.mkdir()
    current = store.create_session(str(project))
    other = store.create_session(str(other_project))
    timestamp = datetime.now(timezone.utc)
    store.save_message(
        current.session_id,
        Message(
            role="user",
            content="Investigate authentication migration behavior",
            timestamp=timestamp,
        ),
    )
    store.save_message(
        current.session_id,
        Message(
            role="assistant",
            content="The migration keeps the legacy authentication route safe.",
            timestamp=timestamp,
        ),
    )
    store.save_message(
        current.session_id,
        Message(
            role="tool",
            content="secret-only-tool-needle",
            timestamp=timestamp,
        ),
    )
    store.save_message(
        other.session_id,
        Message(
            role="user",
            content="authentication migration from another project",
            timestamp=timestamp,
        ),
    )

    hits = store.search_session_messages(
        project_path=project,
        query="authentication migration",
    )

    assert {hit.session_id for hit in hits} == {current.session_id}
    assert {hit.role for hit in hits} == {"user", "assistant"}
    assert all("authentication" in hit.excerpt.casefold() for hit in hits)
    assert (
        store.search_session_messages(
            project_path=project,
            query="secret-only-tool-needle",
        )
        == []
    )


def test_session_summary_message_search_deduplicates_hits_in_rank_order(
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    other_project = tmp_path / "other"
    store = SessionStore(tmp_path / "sessions.db")
    first = store.create_session(str(project))
    second = store.create_session(str(project))
    external = store.create_session(str(other_project))
    timestamp = datetime.now(timezone.utc)
    for content in (
        "needle repeated in this session",
        "needle appears twice in this session",
    ):
        store.save_message(
            first.session_id,
            Message(role="user", content=content, timestamp=timestamp),
        )
    store.save_message(
        second.session_id,
        Message(role="assistant", content="needle in another session", timestamp=timestamp),
    )
    store.save_message(
        external.session_id,
        Message(role="user", content="needle outside this project", timestamp=timestamp),
    )

    summaries = store.search_session_summaries(
        project_path=project,
        query="needle",
        limit=50,
    )
    ranked_ids = tuple(
        dict.fromkeys(
            hit.session_id
            for hit in store.search_session_messages(
                project_path=project,
                query="needle",
                limit=50,
            )
        )
    )

    assert {summary.session_id for summary in summaries} == {
        first.session_id,
        second.session_id,
    }
    assert len(summaries) == 2
    assert tuple(summary.session_id for summary in summaries) == ranked_ids


def test_session_preview_reads_only_bounded_messages_and_no_tool_calls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SessionStore(tmp_path / "sessions.db")
    session = store.create_session(str(tmp_path))
    timestamp = datetime.now(timezone.utc)
    for index in range(10):
        store.save_message(
            session.session_id,
            Message(
                role="assistant",
                content=(f"message-{index}" if index < 9 else "x" * 5000),
                timestamp=timestamp,
            ),
        )
    statements: list[str] = []
    connect = store._connect

    def traced_connect() -> sqlite3.Connection:
        connection = connect()
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(store, "_connect", traced_connect)

    preview = store.load_session_preview(session.session_id)

    assert [message.content for message in preview] == [
        "message-7",
        "message-8",
        "x" * 1200,
    ]
    assert any("LIMIT 3" in statement.upper() for statement in statements)
    assert not any("TOOL_CALLS" in statement.upper() for statement in statements)


def test_session_message_search_rebuilds_existing_messages_on_v18_migration(
    tmp_path: Path,
) -> None:
    database = tmp_path / "sessions.db"
    store = SessionStore(database)
    session = store.create_session(str(tmp_path))
    store.save_message(
        session.session_id,
        Message(
            role="user",
            content="historical migration search needle",
            timestamp=datetime.now(timezone.utc),
        ),
    )
    conn = get_db_connection(database)
    try:
        conn.executescript(
            """
            DROP TRIGGER messages_fts_insert;
            DROP TRIGGER messages_fts_delete;
            DROP TRIGGER messages_fts_update;
            DROP TABLE messages_fts;
            DELETE FROM schema_migrations WHERE version >= 18;
            """
        )
        conn.commit()
    finally:
        conn.close()

    migrated = SessionStore(database)

    hits = migrated.search_session_messages(
        project_path=tmp_path,
        query="historical needle",
    )
    assert [hit.session_id for hit in hits] == [session.session_id]
    with get_db_connection(database) as conn:
        assert (
            conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0]
            == CURRENT_SCHEMA_VERSION
        )


def test_rename_unknown_session_fails(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions.db")
    with pytest.raises(KeyError, match="Session not found"):
        store.rename_session("missing", "name")


@pytest.mark.parametrize("fault", [
    "missing", "arguments", "error", "duplicate", "denial", "command", "dispatched",
    "contradictory", "wrong_kind",
])
@pytest.mark.parametrize("kind", ["invalid_search", "model_patch_context"])
def test_automatic_context_restart_requires_matching_navigation_refusal_witness(
    tmp_path: Path, fault: str, kind: str,
) -> None:
    from ash.core.checkpoints import recover_interrupted_turns
    from ash.safety.guard import SafetyGuard

    store = SessionStore(tmp_path / "navigation-rejection.db")
    source = store.create_session(str(tmp_path))
    turn_id = "interrupted-coding"
    store.start_turn(source.session_id, turn_id, "Inspect the source")
    tool = {"command": "run_command", "wrong_kind": "read_file"}.get(
        fault, "apply_patch" if kind == "model_patch_context" else "search_text"
    )
    args = {"command_line": "untrusted"} if fault == "command" else (
        {"file_path": "source.py"} if fault == "wrong_kind" else {"pattern": "("}
    )
    store.save_tool_call(source.session_id, ToolCallRecord(
        call_id="rejected", tool_name=tool, arguments=args,
        approved=fault == "dispatched", dispatched=fault == "dispatched",
        executed=fault == "dispatched", success=False, error="invalid search",
        result=None, timestamp=datetime.now(timezone.utc),
    ), turn_id=turn_id)
    details = {
        "call_id": "rejected", "arguments": args if fault != "arguments" else {"pattern": "other"},
        "error": "invalid search" if fault != "error" else "different error",
        "automatic_context_safe_rejection": kind, "dispatched": False,
    }
    if fault != "missing":
        for _ in range(2 if fault == "duplicate" else 1):
            store.append_audit_log(
                source.session_id, action_type="safety_block" if fault == "denial" else "tool_call",
                target_resource=tool, details=details,
                result="BLOCKED_BY_GUARD" if fault == "denial" else "FAILURE",
            )
    if fault == "contradictory":
        store.append_audit_log(
            source.session_id, action_type="safety_block", target_resource=tool,
            details={"call_id": "rejected", "arguments": args}, result="BLOCKED_BY_GUARD",
        )
    assert not store.verify_audit_log(source.session_id)
    store.interrupt_turn(turn_id)
    recover_interrupted_turns(store, SafetyGuard(tmp_path), source.session_id,
                              include_quiescent_interrupted=True)
    with pytest.raises(SessionForkConflictError):
        store.restart_context_session(
            source.session_id, expected_project_path=tmp_path,
            user_handoff="Inspect the source, no replay", automatic=True,
        )
    assert len(store.session_tree(source.session_id)) == 1


@pytest.mark.asyncio
async def test_read_handoff_parser_uses_physical_source_lines(tmp_path: Path) -> None:
    from ash.core.session import _parse_automatic_context_read_output
    from ash.safety.guard import SafetyGuard
    from ash.tools.filesystem import ReadFileTool

    (tmp_path / "a.py").write_text(
        "# comment\u20282: not a physical line\nreal_second_line = 5\n"
    )
    result = await ReadFileTool(SafetyGuard(tmp_path)).run(
        file_path="a.py", start_line=1, end_line=1
    )
    assert result.success and not result.truncated
    observation = _parse_automatic_context_read_output(result.output)
    assert observation is not None
    assert (observation.first_line, observation.last_line, observation.total_lines) == (1, 1, 2)


def test_read_handoff_parser_rejects_large_nonconsecutive_range() -> None:
    from ash.core.session import _parse_automatic_context_read_output

    output = (
        "[read_file metadata: path=/tmp/a.py; sha256=" + "a" * 64
        + "; encoding=utf-8; total_file_lines=2147483647]\n"
        "1: x\n2147483647: y"
    )
    assert _parse_automatic_context_read_output(output) is None


def test_v23_skill_context_migration_defaults_to_historical_behavior(tmp_path: Path) -> None:
    database = tmp_path / "history.db"
    initial = SessionStore(database)
    session = initial.create_session(str(tmp_path))
    with closing(sqlite3.connect(database)) as conn, conn:
        conn.execute("ALTER TABLE sessions DROP COLUMN exclude_discovered_skills")
        conn.execute("DELETE FROM schema_migrations WHERE version = 24")
        conn.execute("PRAGMA user_version = 23")
    upgraded = SessionStore(database)
    assert upgraded.excludes_discovered_skills(session.session_id) is False
    [backup] = tmp_path.glob("history.db.before-v24-migration.*.backup")
    with closing(sqlite3.connect(backup)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0] == 23
        assert "exclude_discovered_skills" not in {
            row[1] for row in conn.execute("PRAGMA table_info(sessions)")
        }
        assert conn.execute("SELECT session_id FROM sessions").fetchall() == [(session.session_id,)]
    with closing(sqlite3.connect(database)) as conn, conn:
        assert conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0] == 24
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE sessions SET exclude_discovered_skills = 7")
