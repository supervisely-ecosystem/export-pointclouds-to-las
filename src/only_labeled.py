"""The labelled points of an export. The engine writes every point of a cloud with its class; this copies the points
whose class is not 0 (the unlabelled points' class) into the final file, of the same format, a chunk of points at a
time, so its memory does not grow with the cloud. A kept point keeps every field as the engine wrote it; the header
(point count, bounds, points per return) describes the points kept."""

from __future__ import annotations

from pathlib import Path
from typing import BinaryIO, Callable, Optional

import laspy
import numpy as np

from src.labels import UNLABELED

# About 100 MB of LAS records (46 bytes with normals) at a time; LAZ is decompressed and compressed on every core.
CHUNK_POINTS = 2_000_000
LAZ_BACKEND = laspy.LazBackend.LazrsParallel
PLY_END = b"end_header\n"
PLY_HEADER_LIMIT = 1 << 20
PLY_TYPES = {
    "char": "i1", "int8": "i1", "uchar": "u1", "uint8": "u1",
    "short": "<i2", "int16": "<i2", "ushort": "<u2", "uint16": "<u2",
    "int": "<i4", "int32": "<i4", "uint": "<u4", "uint32": "<u4",
    "float": "<f4", "float32": "<f4", "double": "<f8", "float64": "<f8",
}


class FilterError(RuntimeError):
    """The labelled points cannot be copied: the message says why."""


class FilterCancelled(FilterError):
    """A stop request ended the copy."""


def copy_labeled(
    source: Path,
    output: Path,
    fmt: str,
    expected: int,
    chunk_points: int = CHUNK_POINTS,
    progress: Optional[Callable[[int], None]] = None,
    cancelled: Callable[[], bool] = lambda: False,
) -> int:
    """Writes the points of `source`, an export of the engine as `fmt`, whose classification is not 0 as the new file
    `output`, which must not exist; the engine counted `expected` of them. Returns the size of `output`. `progress`
    gets the points of `source` read so far, `cancelled` is asked before every chunk. On any failure `output` is
    removed."""
    out = open(output, "xb")
    try:
        with out:
            copy = _copy_ply if fmt == "ply" else _copy_las
            kept = copy(source, out, fmt, expected, chunk_points, progress or (lambda done: None), cancelled)
        if kept != expected:
            raise FilterError(f"{source.name} holds {kept} labelled points, the export counted {expected}")
        return output.stat().st_size
    except BaseException:
        output.unlink(missing_ok=True)
        raise


def _stop_if(cancelled: Callable[[], bool]) -> None:
    if cancelled():
        raise FilterCancelled("Stop requested: the copy of the labelled points is cancelled")


def _copy_las(source: Path, out: BinaryIO, fmt: str, expected: int, chunk_points: int, progress, cancelled) -> int:
    compressed = fmt == "laz"
    with laspy.open(source, laz_backend=LAZ_BACKEND) as reader:
        # The writer takes a copy of the header and recounts the points, bounds and returns of what it is given.
        with laspy.open(
            out, mode="w", header=reader.header, do_compress=compressed, laz_backend=LAZ_BACKEND if compressed else None, closefd=False
        ) as writer:
            done = 0
            if expected:
                for points in reader.chunk_iterator(chunk_points):
                    _stop_if(cancelled)
                    writer.write_points(points[points.classification != UNLABELED])
                    done += len(points)
                    progress(done)
        return writer.header.point_count


def _copy_ply(source: Path, out: BinaryIO, fmt: str, expected: int, chunk_points: int, progress, cancelled) -> int:
    with open(source, "rb") as f:
        header = b""
        while not header.endswith(PLY_END):
            line = f.readline()
            if not line or len(header) > PLY_HEADER_LIMIT:
                raise FilterError(f"{source.name} is not a PLY file: its header has no end")
            header += line
        lines = header.decode("ascii").splitlines()
        if lines[:2] != ["ply", "format binary_little_endian 1.0"]:
            raise FilterError(f"{source.name} is not a binary little-endian PLY file")
        elements = [i for i, line in enumerate(lines) if line.startswith("element ")]
        if len(elements) != 1 or lines[elements[0]].split()[1] != "vertex":
            raise FilterError(f"{source.name} has elements other than its vertices")
        count = int(lines[elements[0]].split()[2])
        properties = [line.split() for line in lines if line.startswith("property ")]
        if any(len(p) != 3 or p[1] not in PLY_TYPES for p in properties):
            raise FilterError(f"{source.name} has a list or an unknown type among its properties")
        dtype = np.dtype([(p[2], PLY_TYPES[p[1]]) for p in properties])
        if "classification" not in dtype.names:
            raise FilterError(f"{source.name} has no classification")
        if source.stat().st_size - len(header) != count * dtype.itemsize:
            raise FilterError(f"{source.name} does not hold the {count} points its header declares")

        lines[elements[0]] = f"element vertex {expected}"
        out.write(("\n".join(lines) + "\n").encode("ascii"))
        kept = done = 0
        if expected:
            buffer = bytearray(min(chunk_points, count) * dtype.itemsize)
            while done < count:
                _stop_if(cancelled)
                n = min(chunk_points, count - done)
                view = memoryview(buffer)[: n * dtype.itemsize]
                if f.readinto(view) != len(view):
                    raise FilterError(f"{source.name} ends before its {count} points")
                rows = np.frombuffer(buffer, dtype, n)
                labelled = rows[rows["classification"] != UNLABELED]
                out.write(labelled.data)
                kept += len(labelled)
                done += n
                progress(done)
        return kept
