from __future__ import annotations

import os
import tempfile
import time
from contextlib import contextmanager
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
        tmp.cleanup()
        while os.path.exists(tmp.name) and time.monotonic() < end:  # Windows lets go of a stopped program's folder late
            time.sleep(0.1)
            tmp.cleanup()


def drop(path) -> None:
    try:
        Path(path).unlink(missing_ok=True)
    except OSError:
        pass
