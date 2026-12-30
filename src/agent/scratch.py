from __future__ import annotations

import os
import tempfile
import time
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Iterator

CLEAN_S = 5


@contextmanager
def scratch(prefix: str, dir=None) -> Iterator[str]:
    # an error while it is removed never takes the place of what was done in it
    tmp = tempfile.TemporaryDirectory(prefix=prefix, dir=dir, ignore_cleanup_errors=True)
    try:
        yield tmp.name
    finally:
        end = time.monotonic() + CLEAN_S
        while True:
            with suppress(OSError, RecursionError):  # on POSIX, Python 3.11 calls itself without end for a folder it may not remove
                tmp.cleanup()
            if not os.path.exists(tmp.name) or time.monotonic() >= end:
                break
            time.sleep(0.1)  # Windows lets go of a stopped program's folder late


def drop(path) -> None:
    with suppress(OSError):
        Path(path).unlink(missing_ok=True)
