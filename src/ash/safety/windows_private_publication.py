"""Supervised atomic no-replace publication in a qualified private directory.

This is a create-only qualification, not general workspace-write admission.
The caller owns a cooperating, strict private namespace and retains its
original directory through the dedicated non-daemon supervisor's completion.
"""

from __future__ import annotations

import hashlib
import os
import secrets
import threading
from pathlib import Path, PureWindowsPath

from ash.core.windows_sqlite_actor import (
    _release_settled_startup, _settle_retained_startup, _trusted_worker_base,
)
from ash.safety.windows_anchored_read import (
    WindowsStorageIdentity, _check_handle, _storage_leaf_bytes, retain_pinned_windows_directory,
)
from ash.safety.windows_private_file import (
    WindowsPrivateStagedFile, _open_private_windows_publication_stage,
    _verify_database_directory, _windows_private_api,
)
from ash.safety.windows_publication_worker import _rename_buffer
from ash.safety.windows_workspace_read import _workspace_read_api
from ash.sandbox import windows_job_process as job

_BOOTSTRAP = """
import hashlib, pathlib, sys
source = pathlib.Path(sys.argv[1])
digest = sys.argv[2]
if not (sys.flags.isolated and sys.flags.no_site and sys.flags.dont_write_bytecode):
    raise SystemExit(2)
if source.resolve(strict=True) != source:
    raise SystemExit(2)
data = source.read_bytes()
if hashlib.sha256(data).hexdigest() != digest:
    raise SystemExit(2)
sys.argv = [str(source), sys.argv[3], sys.argv[4]]
namespace = {'__name__': '__main__', '__file__': str(source)}
exec(compile(data, str(source), 'exec'), namespace)
raise SystemExit(namespace['main']())
"""


class WindowsPublicationUncertain(OSError):
    """The exact private stage or destination may remain; never replay."""


def _launch_publication_worker(
    stage: int, *, parent: PureWindowsPath, leaf: str, expected_base_sha256: str,
    cancel: threading.Event, uncertainty: threading.Event, timeout: float,
) -> job.WindowsJobObservation:
    source_root, _, base = _trusted_worker_base("metadata")
    worker = source_root / "ash/safety/windows_publication_worker.py"
    if worker.resolve(strict=True) != worker:
        raise OSError("Windows publication worker source is redirected")
    digest = hashlib.sha256(worker.read_bytes()).hexdigest()
    if hashlib.sha256(base.read_bytes()).hexdigest() != expected_base_sha256:
        raise OSError("Windows publication base interpreter digest changed")
    system = os.environ["SystemRoot"]
    home = str(parent)
    env = {"SystemRoot": system, "WINDIR": system, "PATH": str(Path(system) / "System32"),
           "HOME": home, "USERPROFILE": home, "APPDATA": home, "LOCALAPPDATA": home,
           "TEMP": home, "TMP": home}
    api = job._windows_job_api()
    with api.own_publication_stage(stage) as inherited:
        startup = job._prepare_owned_job(str(base), ("-I", "-S", "-B", "-c", _BOOTSTRAP,
                                         str(worker), digest, str(inherited), leaf), home, env)
        primary: BaseException | None = None
        graceful = False
        try:
            if cancel.is_set():
                raise InterruptedError("Windows publication cancelled before launch")
            if hashlib.sha256(base.read_bytes()).hexdigest() != expected_base_sha256:
                raise OSError("Windows publication base interpreter digest changed")
            startup.start(publication_stage=inherited)
            graceful = True
        except BaseException as exc:
            primary = exc
            raise
        finally:
            observation = _settle_retained_startup(startup, graceful=graceful, uncertainty=uncertainty,
                                                   timeout=timeout, cancel=cancel)
            try:
                _release_settled_startup(startup)
            except BaseException as exc:
                if primary is None:
                    raise
                primary.add_note(f"Releasing the settled publication child also failed: {type(exc).__name__}")
    return observation


def qualify_supervised_private_windows_create(
    directory: int, *, directory_identity: WindowsStorageIdentity, expected_parent: PureWindowsPath,
    leaf: str, payload: bytes, expected_base_sha256: str, cancel: threading.Event,
    uncertainty: threading.Event, timeout: float = 5.0,
) -> WindowsPrivateStagedFile:
    """Atomically create an absent name, preserving ambiguous/foreign artifacts.

    The caller owns the exact private namespace exclusively while the parent
    holds the main directory and stage file object. This does not provide
    expected-content replacement, crash-durable directory metadata or a
    guarantee against hostile same-principal edits.
    """
    current = threading.current_thread()
    if current is threading.main_thread() or current.daemon or not 0 < timeout <= 30:
        raise ValueError("Windows publication requires a dedicated supervisor")
    _storage_leaf_bytes(leaf)
    _rename_buffer(leaf)  # Validate the fixed child ABI/name before creating anything.
    if cancel.is_set():
        raise InterruptedError("Windows publication cancelled before staging")
    private = _windows_private_api()
    workspace = _workspace_read_api()
    stage_name = f".ash-stage-{secrets.token_hex(16)}"
    stage_path, target_path = expected_parent / stage_name, expected_parent / leaf
    with retain_pinned_windows_directory(directory, directory_identity=directory_identity) as retained:
        with private.private_security() as security:
            def inventory() -> dict[str, bool]:
                _verify_database_directory(private, retained, directory_identity, expected_parent, security)
                workspace.require_case_insensitive_directory(retained)
                entries = dict(workspace.list_bounded(retained))
                _verify_database_directory(private, retained, directory_identity, expected_parent, security)
                return entries

            before = inventory()
            if leaf.casefold() in {name.casefold() for name in before}:
                raise FileExistsError("Windows publication target already exists")
            with _open_private_windows_publication_stage(
                retained, stage_name, payload, directory_identity=directory_identity,
                expected_parent_path=expected_parent,
            ) as (stage, receipt):
                try:
                    observation = _launch_publication_worker(
                        stage, parent=expected_parent, leaf=leaf, expected_base_sha256=expected_base_sha256,
                        cancel=cancel, uncertainty=uncertainty, timeout=timeout,
                    )
                    _check_handle(private.storage.info(stage), directory=False, expected=receipt.identity)
                    private.verify_protected_acl(stage, security)
                    if private.read_bounded_file_digest(stage, receipt.size) != receipt.sha256:
                        raise WindowsPublicationUncertain("Windows publication stage content changed")
                    physical = private.local_ntfs_path(stage)
                    after = inventory()
                    if (observation.root_signaled and observation.active_processes == 0
                            and observation.root_exit_code == 0 and not uncertainty.is_set() and not cancel.is_set()
                            and physical.parts == target_path.parts and stage_name not in after and after.get(leaf) is False):
                        return receipt
                    if (observation.root_signaled and observation.active_processes == 0
                            and observation.root_exit_code == 3 and not uncertainty.is_set() and not cancel.is_set()
                            and physical.parts == stage_path.parts and after.get(stage_name) is False and leaf in after):
                        raise FileExistsError("Windows publication collided; stage retained")
                    raise WindowsPublicationUncertain("Windows publication outcome could not be verified; stage or target retained")
                except (FileExistsError, WindowsPublicationUncertain):
                    raise
                except Exception as exc:
                    raise WindowsPublicationUncertain("Windows publication failed after staging; artifact retained") from exc
                except BaseException as exc:
                    exc.add_note("Windows publication was interrupted; the stage or target may remain.")
                    raise
