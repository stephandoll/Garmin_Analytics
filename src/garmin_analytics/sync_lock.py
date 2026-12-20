"""Coordinate POSIX writers and the dashboard's non-blocking lock probe."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def sync_lock(path: Path, *, wait: bool = False) -> Iterator[bool]:
    import fcntl

    # Keep the inode in place: a leftover file is not evidence of a live lock.
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
        else:
            yield True
