"""harness.db: the single-owner store (one ``SqliteActor`` thread + an OS-level owner lock).

Only one process may own a harness.db (``amberd`` is the only writer, blueprint 4). The owner
lock is an ``flock`` on ``<db>.owner.lock``; the kernel drops it when the owner dies (including
``kill -9``), so a restarted process can always take over immediately.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

from amber_connectors_sdk.blobs import BlobStore
from amber_connectors_sdk.sqlite_actor import SqliteActor
from amber_schemas.validate import contract_text

from amber_harness.telemetry import USAGE_SCHEMA


if sys.platform == "win32":
    import msvcrt

    def _try_lock(fd: int) -> bool:
        # Byte-range lock on byte 0 (may lie past EOF); the OS drops it when the process dies.
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True

    def _unlock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def _try_lock(fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


class StoreLocked(RuntimeError):
    pass


class HarnessStore(SqliteActor):
    def __init__(self, path: str | Path, *, blob_dir: str | Path | None = None, take_lock: bool = True) -> None:
        self._lock_fd: int | None = None
        if take_lock and str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(f"{path}.owner.lock", os.O_CREAT | os.O_RDWR, 0o644)
            if not _try_lock(fd):
                os.close(fd)
                raise StoreLocked(f"{path} is owned by another live process")
            pid = str(os.getpid()).encode()
            if sys.platform == "win32":
                # other processes may not touch the locked byte 0: PID lives after it, fixed width (no truncate)
                os.lseek(fd, 1, os.SEEK_SET)
                os.write(fd, pid.ljust(20))
            else:
                os.ftruncate(fd, 0)
                os.write(fd, pid)
            self._lock_fd = fd
        # Additive usage schema is also installed when opening databases with only the frozen contract.
        super().__init__(path, init_sql=contract_text("harness.sql") + USAGE_SCHEMA, name="harness")
        base = Path(path).parent if str(path) != ":memory:" else Path(".")
        self.blobs = BlobStore(blob_dir or base / "blobs")

    def close(self) -> None:
        try:
            super().close()
        finally:
            if self._lock_fd is not None:
                _unlock(self._lock_fd)
                os.close(self._lock_fd)
                self._lock_fd = None
