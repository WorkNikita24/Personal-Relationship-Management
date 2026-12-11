"""Process-lifetime exclusivity, keyed by public bot ID, never by secret token."""

import hashlib
import os
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import text

from pcintel.runtime import StartupError


@contextmanager
def poller_lock(db, bot_id: int):
    key = int.from_bytes(hashlib.blake2b(f"parley-poller:{bot_id}".encode(), digest_size=8).digest(), "big", signed=True)
    if db.engine.dialect.name == "postgresql":
        with db.engine.connect() as connection:
            acquired = connection.scalar(text("SELECT pg_try_advisory_lock(:key)"), {"key": key})
            if not acquired:
                raise StartupError("duplicate")
            try:
                yield
            finally:
                connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": key})
        return
    Path("data").mkdir(exist_ok=True)
    with Path(f"data/poller-{bot_id}.lock").open("a+b") as handle:
        try:
            if os.name == "nt":
                import msvcrt
                handle.write(b"0")
                handle.flush()
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)  # type: ignore[attr-defined]
        except OSError:
            raise StartupError("duplicate") from None
        try:
            yield
        finally:
            if os.name == "nt":
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)  # type: ignore[attr-defined]
