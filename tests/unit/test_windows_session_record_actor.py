"""Synthetic custody decisions; actual native worker tests are separate."""

import threading
from contextlib import contextmanager
from pathlib import PureWindowsPath
from types import SimpleNamespace
from uuid import uuid4

import pytest

from ash.core import windows_session_record_actor as actor
from ash.core import windows_session_record_wire as wire
from ash.core.windows_sqlite_wire import WireError
from ash.safety.windows_anchored_read import WindowsStorageIdentity
from ash.safety.windows_private_file import WindowsPrivateStagedFile
from ash.sandbox.windows_job_process import WindowsJobObservation


@pytest.mark.parametrize(("scenario", "outcome", "modes"), [
    ("success", "committed", ["create", "reconcile"]),
    ("partial", "absent", ["create", "reconcile"]),
    ("lost-ack", "committed", ["create", "reconcile"]),
    ("unsettled", "unknown", ["create"]),
    ("unclosed-pipes", "unknown", ["create"]),
    ("cancelled", "unknown", ["create"]),
    ("bad-verification", "unknown", ["create"]),
    ("mismatch", "unknown", ["create"]),
    ("reconcile-mismatch", "unknown", ["create", "reconcile"]),
])
def test_session_actor_never_replays_and_reconciles_only_after_terminal(monkeypatch, scenario, outcome, modes):
    path = PureWindowsPath(r"C:\synthetic\project\sessions.db")
    fields = {"session_id": str(uuid4()), "project_path": str(path.parent),
              "created_at": "2027-01-02T01:02:03+00:00", "updated_at": "2027-01-02T01:02:04+00:00",
              "model": "synthetic-model", "permission_mode": "plan", "exclude_discovered_skills": False}
    expected = wire.root_insert_row(fields)
    staged = WindowsPrivateStagedFile(WindowsStorageIdentity(7, b"\x01" * 16), 4096, "a" * 64)
    cancel = threading.Event()
    uncertainty = threading.Event()
    events = []
    observed = None
    verification_count = 0

    def verify():
        nonlocal verification_count
        verification_count += 1
        if scenario == "bad-verification" and verification_count == 2:
            raise OSError("synthetic sidecar mismatch")

    @contextmanager
    def supervise(_path, verify_worker, _cancel, _uncertainty, _timeout, _digest, receipt, *, mode, parse_reply):
        nonlocal observed
        if mode == "reconcile":
            assert events[-1] == ("released", "create")
        pid = 101 if mode == "create" else 102
        events.append(("launch", mode))

        def request(message, _timeout):
            nonlocal observed
            op = message["op"]
            events.append(("request", op))
            if op == "hello":
                return {"pid": pid, "database_path": str(path), "module_sha256": "b" * 64}
            if op == "create":
                assert mode == "create" and message["row"] == fields
                if scenario == "partial":
                    raise TimeoutError("partial synthetic frame")
                observed = expected._asdict()
                if scenario in {"lost-ack", "unsettled", "unclosed-pipes"}:
                    raise WireError("lost synthetic receipt")
                if scenario == "cancelled":
                    cancel.set()
                    raise InterruptedError("synthetic cancellation")
                if scenario == "mismatch":
                    return {"row": {**observed, "project_key": "unexpected"}}
                return {"row": observed}
            if op == "read":
                assert message["session_id"] == expected.session_id
                if mode == "reconcile" and scenario == "reconcile-mismatch":
                    return {"row": {**observed, "project_key": "unexpected"}}
                return {"row": observed}
            assert op == "close"
            return {"closed": True}

        try:
            yield SimpleNamespace(pid=pid), SimpleNamespace(request=request), "b" * 64, "c" * 32
        finally:
            if scenario == "unsettled" and mode == "create":
                uncertainty.set()
            else:
                receipt.settlement = WindowsJobObservation(0, True, 0)
                verify_worker()
                receipt.postverified = receipt.handles_released = True
                receipt.pipes = SimpleNamespace(parent_ends_released=scenario != "unclosed-pipes")
                events.append(("released", mode))

    monkeypatch.setattr(actor, "_owned_qualification_worker", supervise)
    result = actor._qualify_record_under_pin(path, staged, fields, expected, verify, cancel, uncertainty, "d" * 64, 1)
    assert result.outcome == outcome
    assert [value for event, value in events if event == "launch"] == modes
    assert events.count(("request", "create")) == 1
    assert result.row == (expected._asdict() if outcome == "committed" else None)
    assert result.session_id == expected.session_id
