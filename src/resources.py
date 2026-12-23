"""Whether what an export keeps on the local disk fits there, checked before it is written.

Only the free space of the file system can be read from inside a task. The limit Kubernetes puts on the disk use of a
task (`ephemeral-storage`) is not visible to it: a task over that limit is evicted however much space is free.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any, Iterable, Mapping

# A cell of an object in the index the engine keeps on disk.
CELL_BYTES = 8
# Left free for the logs and whatever else runs on the disk.
DISK_RESERVE = 256 << 20
GIB = 1 << 30


class DiskError(RuntimeError):
    """The export does not fit on the local disk: the message says how much it needs and what to choose instead."""


def cells_bytes(files: Iterable[Mapping[str, Any]]) -> int:
    """The index of figure cell file pointers (`{hash, size, cells}`), each file counted once."""
    return CELL_BYTES * sum({f["hash"]: int(f["cells"]) for f in files}.values())


def disk_available(path: Path) -> int:
    return max(0, shutil.disk_usage(path).free - DISK_RESERVE)


def check_disk(what: str, need: int, available: int, instead: str) -> None:
    if need > available:
        raise DiskError(
            f"{what} needs {need / GIB:.2f} GiB of local disk and the task has {available / GIB:.2f} GiB free. {instead}"
        )
