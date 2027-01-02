"""Synthetic qualification of a persistent, supervised native SQLite owner.

Only a caller-owned private namespace and the fixed read-only protocol are
admitted. This is not SessionStore or Windows runtime admission.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from collections.abc import Callable
from contextlib import contextmanager
from typing import Any, Iterator

from ash.core import windows_sqlite_wire as wire, windows_sqlite_worker
from ash.core.installed_worker_provenance import (
    InstalledWheelQualification, verify_installed_worker_manifest, verify_local_install_manifest,
    verify_supported_installed_entrypoint,
)
from ash.core.windows_session_coordination import (
    WindowsSessionCoordinationDirectory, WindowsSessionFileLease,
)
from ash.safety.windows_anchored_read import (
    _FILE_STANDARD_INFO, _FileStandardInfo, WindowsStorageIdentity,
    retain_pinned_windows_directory,
)
from ash.safety.windows_private_file import (
    _windows_private_api, inspect_private_windows_database_sidecars,
    pin_private_windows_database_main,
)
from ash.sandbox import windows_job_process as job

_STDERR_LIMIT = 4096
_IMAGE_LIMIT = 16 * 1024 * 1024
_POLL_SECONDS = 0.01

# Qualification only: the Windows virtualenv launcher may introduce an
# intermediate process. Use the verified base CPython and fixed source
# manifest instead of accepting a self-reported descendant PID.
_WORKER_SOURCES = (
    "ash/__init__.py", "ash/core/__init__.py", "ash/safety/__init__.py",
    "ash/core/windows_sqlite_worker.py", "ash/core/windows_sqlite_wire.py",
    "ash/json_utils.py", "ash/safety/windows_anchored_read.py",
)
_SESSION_WORKER_SOURCES = _WORKER_SOURCES + (
    "ash/core/windows_session_record_worker.py", "ash/core/windows_session_record_wire.py",
    "ash/core/session_record.py", "ash/sqlite_utils.py", "ash/safety/anchored_fs.py",
)
_HISTORY_WORKER_SOURCES = _SESSION_WORKER_SOURCES + (
    "ash/core/session_history.py", "ash/core/windows_session_history_wire.py",
    "ash/core/windows_session_history_worker.py",
)
_WORKER_BOOTSTRAP = """
import hashlib, importlib, importlib.util, json, os, pathlib, sys
root = pathlib.Path(sys.argv[1])
manifest = json.loads(sys.argv[2])
cache_prefix = pathlib.Path(sys.argv[3])
if not (sys.flags.isolated and sys.flags.no_site and sys.flags.dont_write_bytecode):
    raise SystemExit(2)
if os.path.lexists(cache_prefix):
    raise SystemExit(2)
sys.pycache_prefix = str(cache_prefix)
for relative, digest in manifest.items():
    source = root / relative
    if source.resolve(strict=True) != source or hashlib.sha256(source.read_bytes()).hexdigest() != digest:
        raise SystemExit(2)
sys.path.insert(0, str(root))
mode = sys.argv[4]
if mode == 'metadata':
    name = 'ash.core.windows_sqlite_worker'
elif mode in ('create', 'reconcile'):
    name = 'ash.core.windows_session_record_worker'
elif mode in ('history', 'profile-history'):
    name = 'ash.core.windows_session_history_worker'
else:
    raise SystemExit(2)
spec = importlib.util.find_spec(name)
if spec is None or pathlib.Path(spec.origin) != root / (name.replace('.', '/') + '.py'):
    raise SystemExit(2)
worker = importlib.import_module(name)
for relative in manifest:
    module_name = relative.removesuffix('/__init__.py').removesuffix('.py').replace('/', '.')
    module = sys.modules.get(module_name)
    if module is None or pathlib.Path(module.__file__) != root / relative:
        raise SystemExit(2)
if mode in ('history', 'profile-history'):
    expected_modules = {relative.removesuffix('/__init__.py').removesuffix('.py').replace('/', '.') for relative in manifest}
    if {name for name in sys.modules if name == 'ash' or name.startswith('ash.')} != expected_modules:
        raise SystemExit(2)
raise SystemExit(worker.main() if mode in ('metadata', 'history', 'profile-history') else worker.main(mode))
"""


def _trusted_worker_base(mode: str) -> tuple[Path, Path, Path]:
    source_root = Path(__file__).resolve(strict=True).parents[2]
    venv = Path(sys.prefix).resolve(strict=True)
    if (Path(sys.executable).resolve(strict=True) != venv / "Scripts/python.exe"
            or (mode not in {"history", "profile-history"} and venv != source_root.parent / ".venv")):
        raise OSError("SQLite qualification requires the canonical virtualenv")
    configuration = (venv / "pyvenv.cfg").read_text(encoding="utf-8")
    values = dict(line.split(" = ", 1) for line in configuration.splitlines() if " = " in line)
    base = Path(getattr(sys, "_base_executable", "")).resolve(strict=True)
    if (values.get("implementation") != "CPython" or values.get("include-system-site-packages") != "false"
            or not values.get("home") or base != Path(values["home"]).resolve(strict=True) / "python.exe"
            or base == Path(sys.executable)):
        raise OSError("SQLite qualification base interpreter does not match its virtualenv")
    return source_root, venv, base


def verify_profile_history_install() -> str:
    """Refuse unsupported local installs before opening profile state."""
    source_root, venv, base = _trusted_worker_base("profile-history")
    verify_supported_installed_entrypoint(source_root, venv, base)
    verify_local_install_manifest(source_root, _HISTORY_WORKER_SOURCES)
    return hashlib.sha256(base.read_bytes()).hexdigest()


def _qualification_worker_launch(*, cache_prefix: Path, expected_base_sha256: str, mode: str = "metadata",
                                 installed: InstalledWheelQualification | None = None) -> tuple[str, tuple[str, ...], str]:
    source_root, venv, base = _trusted_worker_base(mode)
    if hashlib.sha256(base.read_bytes()).hexdigest() != expected_base_sha256:
        raise OSError("SQLite qualification base interpreter digest changed")
    if os.path.lexists(cache_prefix):
        raise OSError("SQLite qualification cache prefix must be absent")
    sources: tuple[str, ...]
    if mode == "metadata":
        sources = _WORKER_SOURCES
        worker_path = "ash/core/windows_sqlite_worker.py"
    elif mode in {"create", "reconcile"}:
        sources = _SESSION_WORKER_SOURCES
        worker_path = "ash/core/windows_session_record_worker.py"
    elif mode in {"history", "profile-history"}:
        sources = _HISTORY_WORKER_SOURCES
        worker_path = "ash/core/windows_session_history_worker.py"
    else:
        raise ValueError("Unsupported SQLite qualification worker mode")
    if mode == "history":
        if installed is None or source_root == venv.parent / "src":
            raise ValueError("Session history qualification requires a verified installed wheel")
        manifest = verify_installed_worker_manifest(installed.archive, installed.sha256, source_root, sources)
    elif mode == "profile-history":
        if installed is not None:
            raise ValueError("Existing profile history uses the trusted local installation")
        verify_supported_installed_entrypoint(source_root, venv, base)
        manifest = verify_local_install_manifest(source_root, sources)
    else:
        if installed is not None:
            raise ValueError("Installed receipt is only admitted for history qualification")
        manifest = {}
        for relative in sources:
            path = source_root / relative
            if path.resolve(strict=True) != path:
                raise OSError("SQLite qualification source is redirected")
            manifest[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
    if Path(windows_sqlite_worker.__file__).resolve(strict=True) != source_root / "ash/core/windows_sqlite_worker.py":
        raise OSError("SQLite qualification worker origin does not match its source manifest")
    return str(base), ("-I", "-S", "-B", "-c", _WORKER_BOOTSTRAP, str(source_root), json.dumps(manifest), str(cache_prefix), mode), manifest[worker_path]


def _verify_worker_hello(hello: dict[str, Any], *, pid: int, path: str, digest: str) -> None:
    pid_matches = hello["pid"] == pid
    path_matches = hello["database_path"] == path
    module_matches = hello["module_sha256"] == digest
    if not (pid_matches and path_matches and module_matches):
        raise wire.WireError(
            f"SQLite actor hello mismatch: pid={pid_matches} path={path_matches} module={module_matches}"
        )


@dataclass(frozen=True)
class WindowsSQLiteActorQualification:
    pid: int
    inspections: tuple[dict[str, Any], ...]
    identity: WindowsStorageIdentity
    settlement: job.WindowsJobObservation


class _Transport:
    def __init__(self, pipes: job._DuplexPipes, cancel: threading.Event, *, parse_reply: Callable[..., dict[str, Any]] = wire.parse_reply) -> None:
        self._pipes = pipes
        self._cancel = cancel
        self._stderr_bytes = 0
        self._parse_reply = parse_reply

    def _poll(self, deadline: float) -> None:
        if self._cancel.is_set():
            raise InterruptedError("SQLite actor cancelled")
        if time.monotonic() >= deadline:
            raise TimeoutError("SQLite actor protocol deadline exceeded")
        assert self._pipes.output.stderr is not None
        try:
            data = os.read(self._pipes.output.stderr.fd, min(1024, _STDERR_LIMIT + 1 - self._stderr_bytes))
        except BlockingIOError:
            return
        self._stderr_bytes += len(data)
        if self._stderr_bytes > _STDERR_LIMIT:
            raise wire.WireError("SQLite actor diagnostic output exceeded its limit")

    def _write(self, data: bytes, deadline: float) -> None:
        assert self._pipes.stdin is not None
        offset = 0
        while offset < len(data):
            self._poll(deadline)
            try:
                count = os.write(self._pipes.stdin, data[offset:offset + 4096])
            except BlockingIOError:
                count = 0
            if count < 0 or count > min(4096, len(data) - offset):
                raise wire.WireError("Invalid SQLite actor pipe write")
            offset += count
            if not count:
                time.sleep(_POLL_SECONDS)

    def _read(self, length: int, deadline: float) -> bytes:
        assert self._pipes.output.stdout is not None
        data = bytearray()
        while len(data) < length:
            self._poll(deadline)
            try:
                chunk = os.read(self._pipes.output.stdout.fd, min(4096, length - len(data)))
            except BlockingIOError:
                time.sleep(_POLL_SECONDS)
                continue
            if not chunk:
                raise wire.WireError("SQLite actor pipe closed before its reply")
            data.extend(chunk)
        return bytes(data)

    def request(self, message: dict[str, Any], timeout: float) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        self._write(wire.encode_frame(message), deadline)
        length = wire.frame_length(self._read(4, deadline))
        reply = self._parse_reply(
            self._read(length, deadline), nonce=message["nonce"],
            sequence=message["id"], operation=message["op"],
        )
        if not reply["ok"]:
            raise wire.WireError("SQLite actor refused its operation")
        return reply["result"]


def _observe_retained_startup(startup: job._OwnedJobStartup) -> job.WindowsJobObservation | None:
    if startup.owner is not None:
        return startup.owner._observe_settlement()
    root = startup.process.process
    active = startup.api.active(startup.job)
    if active:
        return None
    if job._valid_handle(root):
        if not startup.api.root_exited(root):
            return None
        return job.WindowsJobObservation(startup.api.exit_code(root), True, 0)
    # Documented failed CreateProcess with no output root and no job members.
    # This status can never qualify a successful actor.
    return job.WindowsJobObservation(1, False, 0)


def _settle_retained_startup(
    startup: job._OwnedJobStartup, *, graceful: bool,
    uncertainty: threading.Event, timeout: float, cancel: threading.Event | None = None,
) -> job.WindowsJobObservation:
    """Stay on the dedicated owner thread until actual terminal observation.

    A bounded deadline reports uncertainty, not permission to unwind the pin,
    lease, pipe or job scopes. Normal process exit may wait for this thread.
    """
    deadline = time.monotonic() + timeout
    requested = False
    while True:
        try:
            observed = _observe_retained_startup(startup)
            if observed is not None:
                return observed
        except BaseException:
            uncertainty.set()
        try:
            cancelled = cancel is not None and cancel.is_set()
        except BaseException:
            cancelled = True
        if cancelled:
            uncertainty.set()
        if not requested and (not graceful or cancelled or time.monotonic() >= deadline):
            requested = True
            try:
                if startup.owner is not None:
                    startup.owner._request_termination()
                else:
                    # No owner means resume has not been dispatched. Stop the
                    # exact suspended root, not a PID or a process lookup.
                    root = startup.process.process
                    if job._valid_handle(root):
                        startup.api.request_stop_unresumed_root(root)
                    elif startup.api.active(startup.job):
                        startup.api.stop_job(startup.job)
            except BaseException:
                uncertainty.set()
        if time.monotonic() >= deadline:
            uncertainty.set()
        try:
            time.sleep(_POLL_SECONDS)
        except BaseException:
            # An interrupted observation delay is not settlement evidence.
            uncertainty.set()


def _release_settled_startup(startup: job._OwnedJobStartup) -> None:
    if startup.owner is not None:
        job._finish((startup._close_thread, startup.owner._release_handles))
    else:
        # Only called after terminal observation, never after a timeout.
        root = startup.process.process
        actions: list[Callable[[], None]] = [startup._close_thread]
        if job._valid_handle(root):
            actions.append(lambda: startup.api.close(root))
        actions.append(lambda: startup.api.close(startup.job))
        job._finish(actions)


def qualify_supervised_readonly_windows_store(
    directory: WindowsSessionCoordinationDirectory, *,
    expected_path: PureWindowsPath, expected_identity: WindowsStorageIdentity,
    cancel: threading.Event, uncertainty: threading.Event, expected_base_sha256: str, timeout: float = 5.0,
) -> WindowsSQLiteActorQualification:
    """Synthetic multi-operation qualification on a dedicated non-daemon owner.

    The caller retains the original trusted directory through supervisor
    completion. This scope duplicates it, holds a shared coordination lease
    and the exact read-only main pin until both child and job are settled.
    The qualification also assumes the exclusively controlled canonical
    source and base interpreter are not concurrently modified.
    """
    current = threading.current_thread()
    if current is threading.main_thread() or current.daemon:
        raise RuntimeError("SQLite actor requires a dedicated non-daemon supervisor")
    if not 0 < timeout <= 30:
        raise ValueError("SQLite actor deadline is invalid")
    api = _windows_private_api()
    with retain_pinned_windows_directory(
        directory.handle, directory_identity=directory.identity,
    ) as retained:
        binding = WindowsSessionCoordinationDirectory(retained, directory.identity)
        lease = WindowsSessionFileLease(str(expected_path), binding, exclusive=False)
        primary: BaseException | None = None
        try:
            lease.acquire()
            with pin_private_windows_database_main(
                retained, directory_identity=binding.identity,
                expected_path=expected_path, read_only=True,
            ) as database:
                if database.identity != expected_identity or not 100 <= database.initial_size <= _IMAGE_LIMIT:
                    raise OSError("SQLite actor main image does not match its bound receipt")
                header = api.read_database_header(database.handle)
                if header[:16] != b"SQLite format 3\x00" or header[18:20] != b"\x01\x01":
                    raise OSError("SQLite actor requires a rollback-journal image")

                def verify() -> None:
                    if inspect_private_windows_database_sidecars(
                        retained, directory_identity=binding.identity,
                        database=database, expected_path=expected_path,
                    ):
                        raise OSError("SQLite actor refuses sidecars")
                    size = api.storage._query_as(database.handle, _FILE_STANDARD_INFO, _FileStandardInfo).end_of_file
                    if size != database.initial_size or api.read_database_header(database.handle) != header:
                        raise OSError("SQLite actor main image changed")

                verify()
                result = _exercise_worker(expected_path, expected_identity, verify, cancel, uncertainty, timeout, expected_base_sha256)
                verify()
                return result
        except BaseException as exc:
            primary = exc
            raise
        finally:
            try:
                lease.close()
            except BaseException:
                if primary is None:
                    raise
                primary.add_note("Closing the SQLite actor coordination lease also failed.")


@dataclass
class _WorkerReceipt:
    settlement: job.WindowsJobObservation | None = None
    postverified: bool = False
    handles_released: bool = False
    pipes: job._DuplexPipes | None = None

    @property
    def terminal_and_released(self) -> bool:
        return bool(self.settlement is not None and self.settlement.root_signaled
                    and self.settlement.active_processes == 0 and self.postverified and self.handles_released
                    and self.pipes is not None and self.pipes.parent_ends_released)


@contextmanager
def _owned_qualification_worker(
    expected_path: PureWindowsPath,
    verify: Callable[[], None], cancel: threading.Event, uncertainty: threading.Event, timeout: float,
    expected_base_sha256: str, receipt: _WorkerReceipt, *, mode: str = "metadata",
    parse_reply: Callable[..., dict[str, Any]] = wire.parse_reply,
    installed: InstalledWheelQualification | None = None,
) -> Iterator[tuple[job.WindowsOwnedJobProcess, _Transport, str, str]]:
    nonce = secrets.token_hex(16)
    cache_prefix = Path(expected_path.parent) / f".actor-cache-{nonce}"
    executable, arguments, module_digest = _qualification_worker_launch(
        cache_prefix=cache_prefix, expected_base_sha256=expected_base_sha256, mode=mode, installed=installed,
    )
    system = os.environ["SystemRoot"]
    home = str(expected_path.parent)
    environment = {"SystemRoot": system, "WINDIR": system, "PATH": str(Path(system) / "System32"),
                   "HOME": home, "USERPROFILE": home, "APPDATA": home, "LOCALAPPDATA": home,
                   "TEMP": home, "TMP": home}
    with job._capture_duplex_pipes() as pipes:
        receipt.pipes = pipes
        startup = job._prepare_owned_job(
            executable, arguments,
            home, environment,
        )
        primary: BaseException | None = None
        graceful = False
        try:
            if cancel.is_set():
                raise InterruptedError("SQLite actor cancelled before launch")
            if hashlib.sha256(Path(executable).read_bytes()).hexdigest() != expected_base_sha256:
                raise OSError("SQLite qualification base interpreter digest changed")
            if os.path.lexists(cache_prefix):
                raise OSError("SQLite qualification cache prefix must be absent")
            with pipes.open_stdin_reader() as reader:
                owner = startup.start(pipes.output, reader=reader)
            transport = _Transport(pipes, cancel, parse_reply=parse_reply)
            yield owner, transport, module_digest, nonce
            graceful = True
        except BaseException as exc:
            primary = exc
            raise
        finally:
            settlement = _settle_retained_startup(
                startup, graceful=graceful, uncertainty=uncertainty, timeout=timeout,
            )
            receipt.settlement = settlement
            cleanup = primary
            try:
                verify()
                receipt.postverified = True
            except BaseException as exc:
                if cleanup is None:
                    cleanup = exc
                else:
                    cleanup.add_note("Post-settlement SQLite actor verification also failed.")
            try:
                _release_settled_startup(startup)
                receipt.handles_released = True
            except BaseException as exc:
                if cleanup is None:
                    cleanup = exc
                else:
                    cleanup.add_note("Releasing settled SQLite actor handles also failed.")
            if primary is None and cleanup is not None:
                raise cleanup
        if uncertainty.is_set() or not settlement.root_signaled or settlement.root_exit_code != 0:
            raise OSError("SQLite actor did not complete cleanly")


def _exercise_worker(
    expected_path: PureWindowsPath, expected_identity: WindowsStorageIdentity,
    verify: Callable[[], None], cancel: threading.Event, uncertainty: threading.Event, timeout: float,
    expected_base_sha256: str,
) -> WindowsSQLiteActorQualification:
    receipt = _WorkerReceipt()
    with _owned_qualification_worker(
        expected_path, verify, cancel, uncertainty, timeout, expected_base_sha256, receipt,
    ) as (owner, transport, module_digest, nonce):
        def request(operation: str, sequence: int, **extra: Any) -> dict[str, Any]:
            return transport.request({
                "version": 1, "nonce": nonce, "id": sequence, "op": operation, **extra,
            }, timeout)

        hello = request("hello", 0, database={
            "path": str(expected_path), "volume": expected_identity.volume_serial_number,
            "file_id": expected_identity.file_id.hex(),
        })
        _verify_worker_hello(hello, pid=owner.pid, path=str(expected_path), digest=module_digest)
        verify()
        first = request("inspect", 1)
        verify()
        second = request("inspect", 2)
        verify()
        if first != second:
            raise wire.WireError("SQLite actor metadata changed between operations")
        request("close", 3)
    assert receipt.settlement is not None
    return WindowsSQLiteActorQualification(owner.pid, (first, second), expected_identity, receipt.settlement)
