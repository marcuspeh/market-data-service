"""Shared helpers for atomically writing parquet files.

Every store writes to a temporary file and then renames it over the
target, so a reader never observes a half-written file. The temporary
name must be **unique per writer**: with a fixed ``<file>.parquet.tmp``
name, two concurrent writers of the same ticker/year would share one
temp file, and one could rename a partially written file into place.

Atomicity is not enough on its own. A store that *merges* into an
existing file has to read it, add to what it read, and write the result
back; two writers doing that at once would each see the pre-merge file
and the second write would discard the first's rows. :func:`file_lock`
covers that window.
"""
from __future__ import annotations

import os
import tempfile
import threading
from pathlib import Path

import pandas as pd

#: Locks guarding read-modify-write cycles, keyed by the target's
#: absolute path.
_FILE_LOCKS: dict[str, threading.RLock] = {}
_FILE_LOCKS_GUARD = threading.Lock()


def file_lock(target: Path) -> threading.RLock:
    """The lock guarding read-modify-write cycles on ``target``.

    Held in a module-level registry keyed by the resolved path, so every
    store instance pointing at the same file shares one lock: a process
    runs several services (the API's and the schedulers') over a single
    cache directory, and they must not write the same file concurrently.

    The lock is **reentrant** so a nested write of the same file cannot
    deadlock the thread holding it.

    Two limits worth knowing:

    * The registry is **process-local**. It protects against concurrent
      writers inside this process, not across processes — a second
      replica sharing the same ``DATA_DIR`` would need file locking.
    * The key is case-sensitive, while some filesystems (macOS's
      default) are not. ``AAPL/2024.parquet`` and ``aapl/2024.parquet``
      are the same file but would take different locks. Both stores
      uppercase the ticker when building the path, so the two spellings
      cannot meet here.
    """
    key = str(target.resolve())
    with _FILE_LOCKS_GUARD:
        lock = _FILE_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _FILE_LOCKS[key] = lock
        return lock


def temp_path(target: Path) -> Path:
    """A unique temp path in ``target``'s directory.

    Same directory as the target so the final ``replace`` stays on one
    filesystem and is therefore atomic.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=target.parent
    )
    os.close(handle)
    return Path(name)


def write_parquet_atomic(df: pd.DataFrame, target: Path) -> None:
    """Write ``df`` to ``target`` atomically.

    The data lands in a uniquely named temp file which is then renamed
    over the target — readers see either the old file or the new one,
    never a partial write.
    """
    tmp = temp_path(target)
    try:
        df.to_parquet(tmp, index=False, engine="pyarrow")
        tmp.replace(target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
