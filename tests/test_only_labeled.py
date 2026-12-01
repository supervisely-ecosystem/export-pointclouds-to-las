"""Offline tests of the copy of the labelled points of an export (LAS and LAZ written as the engine writes them, a
PLY with the engine's header)."""

import struct

import laspy
import numpy as np
import pytest

from src.only_labeled import FilterCancelled, FilterError, copy_labeled

CLASSES = np.array([0, 1, 21], np.uint8)


def write_las(path, n, compressed, seed=5):
    """A LAS 1.4 / point format 7 file with an instance and a normal in extra bytes, as the engine writes one."""
    rng = np.random.default_rng(seed)
    header = laspy.LasHeader(point_format=7, version="1.4")
    header.add_extra_dims([laspy.ExtraBytesParams("instance_id", np.uint32), laspy.ExtraBytesParams("normalX", np.float32)])
    header.scales = np.array([0.0001, 0.0001, 0.0001])
    header.offsets = np.array([100.0, -20.0, 3.0])
    header.system_identifier = "Supervisely"
    header.generating_software = "Supervisely point cloud export"
    header.global_encoding.wkt = True
    las = laspy.LasData(header)
    las.X = rng.integers(-500_000, 500_000, n, dtype=np.int32)
    las.Y = rng.integers(-500_000, 500_000, n, dtype=np.int32)
    las.Z = rng.integers(-500_000, 500_000, n, dtype=np.int32)
    las.intensity = rng.integers(0, 65535, n, dtype=np.uint16)
    las.red, las.green, las.blue = (rng.integers(0, 65535, n, dtype=np.uint16) for _ in range(3))
    las.return_number = np.ones(n, np.uint8)
    las.number_of_returns = np.ones(n, np.uint8)
    las.classification = CLASSES[rng.integers(0, 3, n)]
    las.instance_id = rng.integers(0, 9, n, dtype=np.uint32)
    las.normalX = rng.uniform(-1, 1, n).astype(np.float32)
    with laspy.open(path, mode="w", header=las.header, do_compress=compressed) as writer:
        writer.write_points(las.points)
    return las


@pytest.mark.parametrize("fmt", ["las", "laz"])
def test_las_and_laz_keep_the_labelled_points_with_their_fields_and_header(tmp_path, fmt):
    source, output = tmp_path / f"all.{fmt}", tmp_path / f"out.{fmt}"
    las = write_las(source, 1000, fmt == "laz")
    labelled = las.points.array[las.classification != 0]
    done = []

    size = copy_labeled(source, output, fmt, len(labelled), chunk_points=97, progress=done.append)

    assert size == output.stat().st_size
    assert done[-1] == 1000 and done == sorted(done) and len(done) > 1
    with laspy.open(output) as reader:
        header = reader.header
        points = reader.read_points(header.point_count)
    assert header.point_count == len(labelled) and header.number_of_points_by_return[0] == len(labelled)
    assert np.array_equal(points.array, labelled), "every field of every labelled point, in order"
    assert header.are_points_compressed is (fmt == "laz")
    assert (header.point_format.id, str(header.version)) == (7, "1.4")
    assert list(header.point_format.extra_dimension_names) == ["instance_id", "normalX"]
    assert np.array_equal(header.scales, las.header.scales) and np.array_equal(header.offsets, las.header.offsets)
    assert (header.system_identifier, header.generating_software) == ("Supervisely", "Supervisely point cloud export")
    assert header.global_encoding.wkt
    xyz = np.stack([labelled["X"], labelled["Y"], labelled["Z"]], axis=1) * header.scales + header.offsets
    assert np.allclose(header.mins, xyz.min(axis=0)) and np.allclose(header.maxs, xyz.max(axis=0))
    raw = output.read_bytes()
    assert struct.unpack_from("<I", raw, 107)[0] == 0, "legacy point count: 0 for point format 7"
    assert struct.unpack_from("<Q", raw, 247)[0] == len(labelled)


def write_ply(path, rows, comments=("Supervisely point cloud export (test)", "treeRevision abc")):
    header = "ply\nformat binary_little_endian 1.0\n" + "".join(f"comment {c}\n" for c in comments)
    header += f"element vertex {len(rows)}\n"
    kinds = {"<f8": "double", "|u1": "uchar", "<u4": "uint", "<f4": "float"}
    header += "".join(f"property {kinds[rows.dtype[name].str]} {name}\n" for name in rows.dtype.names)
    path.write_bytes((header + "end_header\n").encode() + rows.tobytes())


def read_ply(path):
    data = path.read_bytes()
    end = data.index(b"end_header\n") + len(b"end_header\n")
    lines = data[:end].decode().splitlines()
    count = next(int(line.split()[2]) for line in lines if line.startswith("element vertex "))
    types = {"double": "<f8", "uchar": "u1", "uint": "<u4", "float": "<f4"}
    dtype = np.dtype([(p[2], types[p[1]]) for p in (line.split() for line in lines) if p[0] == "property"])
    assert len(data) - end == count * dtype.itemsize
    return lines, np.frombuffer(data, dtype, count, end)


def ply_rows(n, seed=7):
    rng = np.random.default_rng(seed)
    dtype = [("x", "<f8"), ("y", "<f8"), ("z", "<f8"), ("red", "u1"), ("classification", "u1"), ("instance_id", "<u4"), ("normalX", "<f4")]
    rows = np.zeros(n, dtype)
    for name in ("x", "y", "z"):
        rows[name] = rng.uniform(-50, 50, n)
    rows["red"] = rng.integers(0, 255, n)
    rows["classification"] = CLASSES[rng.integers(0, 3, n)]
    rows["instance_id"] = rng.integers(0, 9, n)
    rows["normalX"] = rng.uniform(-1, 1, n)
    return rows


def test_ply_keeps_the_labelled_points_and_its_header(tmp_path):
    source, output = tmp_path / "all.ply", tmp_path / "out.ply"
    rows = ply_rows(1000)
    write_ply(source, rows)
    labelled = rows[rows["classification"] != 0]

    size = copy_labeled(source, output, "ply", len(labelled), chunk_points=97)

    assert size == output.stat().st_size
    lines, written = read_ply(output)
    assert written.tobytes() == labelled.tobytes()
    source_lines, _ = read_ply(source)
    assert lines == [f"element vertex {len(labelled)}" if line.startswith("element vertex ") else line for line in source_lines]


@pytest.mark.parametrize("fmt", ["las", "laz", "ply"])
def test_a_cloud_without_labelled_points_gives_an_empty_file(tmp_path, fmt):
    source, output = tmp_path / f"all.{fmt}", tmp_path / f"out.{fmt}"
    if fmt == "ply":
        rows = ply_rows(50)
        rows["classification"] = 0
        write_ply(source, rows)
    else:
        las = write_las(source, 50, fmt == "laz")
        las.classification = np.zeros(50, np.uint8)
        source.unlink()
        with laspy.open(source, mode="w", header=las.header, do_compress=fmt == "laz") as writer:
            writer.write_points(las.points)

    copy_labeled(source, output, fmt, 0)

    if fmt == "ply":
        assert len(read_ply(output)[1]) == 0
    else:
        with laspy.open(output) as reader:
            assert reader.header.point_count == 0 and len(reader.read_points(10)) == 0
            assert list(reader.header.mins) == [0, 0, 0] and list(reader.header.maxs) == [0, 0, 0]


@pytest.mark.parametrize("fmt", ["laz", "ply"])
def test_a_count_other_than_the_engines_fails_and_removes_the_output(tmp_path, fmt):
    source, output = tmp_path / f"all.{fmt}", tmp_path / f"out.{fmt}"
    if fmt == "ply":
        rows = ply_rows(100)
        write_ply(source, rows)
        labelled = int((rows["classification"] != 0).sum())
    else:
        labelled = int((write_las(source, 100, True).classification != 0).sum())
    with pytest.raises(FilterError, match=f"{labelled} labelled points"):
        copy_labeled(source, output, fmt, labelled + 1)
    assert not output.exists()


def test_an_existing_output_is_kept(tmp_path):
    source, output = tmp_path / "all.ply", tmp_path / "out.ply"
    write_ply(source, ply_rows(10))
    output.write_bytes(b"mine")
    with pytest.raises(FileExistsError):
        copy_labeled(source, output, "ply", 3)
    assert output.read_bytes() == b"mine"


@pytest.mark.parametrize("fmt", ["laz", "ply"])
def test_cancel_stops_between_chunks_and_removes_the_output(tmp_path, fmt):
    source, output = tmp_path / f"all.{fmt}", tmp_path / f"out.{fmt}"
    write_ply(source, ply_rows(1000)) if fmt == "ply" else write_las(source, 1000, True)
    done = []
    with pytest.raises(FilterCancelled):
        copy_labeled(source, output, fmt, 1, chunk_points=100, progress=done.append, cancelled=lambda: len(done) >= 2)
    assert done == [100, 200] and not output.exists()
