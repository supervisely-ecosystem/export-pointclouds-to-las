"""One point cloud to one labelled file through the platform's point cloud engine (`supervisely_pointcloud`).

A streamed (octree) cloud is read where the platform serves it, with HTTP Range requests as the user who runs the
app, and its `point_cloud_octree` figures label it through their cell files. A point cloud file (PCD) is downloaded,
packed by the engine on the local disk with its exact positions, and labelled by the point indices of its
`point_cloud` figures, the numbering the labeling tool gives its points. Either way the engine streams the
points at full resolution, every one or only those of class above 0, to Team Files in parts (`src.upload`), or into a
local file where the instance's storage takes no parts. For only the labelled points of a streamed cloud it reads just
the tree nodes the figures reach.
"""

from __future__ import annotations

import hashlib
import re
import shutil
import signal
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as WaitTimeout
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Union

import supervisely as sly
import supervisely_pointcloud as spc

from src.labels import ClassLabel, FigurePlan, class_counts, plan_figures
from src.platform_api import ExportError, api_url, request, session_for
from src.resources import CELL_BYTES, DiskError, cells_bytes, check_disk, disk_available
from src.settings import FORMATS
from src.upload import PartsUpload

CONTENT_RANGE = re.compile(r"bytes (\d+)-(\d+)/\d+")
FILE_NAME = re.compile(r"^[A-Za-z0-9._-]+$")
POINT_CLOUD_EXTENSIONS = (".pcd", ".ply", ".las", ".laz")
# A point cloud file beside its pack and the pack's scratch files, in sizes of the file.
CLOUD_FILE_DISK = 4
AGENT = "Run the export on an agent with more disk space"


def get(session, url: str, what: str, headers: Optional[dict] = None):
    return request(session, "GET", url, f"Reading {what}", headers=headers)


class ServedArtifacts:
    """The `read(name, offset, length)` of the engine over the artifacts the platform serves for a streamed cloud,
    bound to one tree revision. Called from the engine's reader threads at once."""

    def __init__(self, api: sly.Api, cloud_id: int, tree_revision: str):
        self.base = api_url(api, f"point-clouds.octree/{int(cloud_id)}/{tree_revision}/")
        self.session = session_for(api)
        self.lock = threading.Lock()
        self.requests = 0
        self.bytes = 0

    def read(self, name: str, offset: int, length: Optional[int]) -> bytes:
        if not FILE_NAME.match(name):
            raise ExportError(f"{name!r} is not an artifact of the point cloud")
        what = f"{name} of the point cloud"
        if length is None:
            data = get(self.session, self.base + name, what).content
        else:
            end = offset + length - 1
            response = get(self.session, self.base + name, what, {"Range": f"bytes={offset}-{end}", "Accept-Encoding": "identity"})
            match = CONTENT_RANGE.match(response.headers.get("Content-Range", ""))
            if response.status_code != 206 or not match or (int(match.group(1)), int(match.group(2))) != (offset, end):
                raise ExportError(f"Reading bytes {offset}-{end} of {what} returned HTTP {response.status_code} without that range")
            data = response.content
            if len(data) != length:
                raise ExportError(f"Reading bytes {offset}-{end} of {what} returned {len(data)} bytes")
        with self.lock:
            self.requests += 1
            self.bytes += len(data)
        return data


class CellFiles:
    """The `read_cells(name)` of the engine: the cell file of a figure by its hash, checked against its SHA-256."""

    def __init__(self, api: sly.Api, cloud_id: int, tree_revision: str):
        self.session = session_for(api)
        self.base = api_url(api, f"point-clouds.octree.labels/{int(cloud_id)}/{tree_revision}/files/")

    def read(self, digest: str) -> bytes:
        data = get(self.session, self.base + digest, f"the cells of an object ({digest[:12]}…)").content
        if hashlib.sha256(data).hexdigest() != digest:
            raise ExportError(f"The cell file {digest} does not hash to its name")
        return data


@dataclass
class Result:
    name: str
    # The engine's summary: counts of the whole cloud, size and classes of the file.
    summary: Dict[str, Any]
    plan: FigurePlan
    streamed: bool


def run_engine(job: Callable[[spc.CancelToken], Any], on_stop: Callable[[], None] = lambda: None) -> Any:
    """Runs an engine call in a worker thread so that a stop request (SIGTERM / SIGINT, delivered to the main thread)
    cancels it, after calling `on_stop`: it then removes its partial output. A Docker agent's Stop kills the process
    outright instead, so no cancel runs there and a partial local file stays in the task's folder."""
    token = spc.CancelToken()
    previous = {}

    def stop(signum, frame):
        sly.logger.warning("Stop requested: cancelling the export")
        token.cancel()
        on_stop()

    on_main = threading.current_thread() is threading.main_thread()
    if on_main:
        for sig in (signal.SIGTERM, signal.SIGINT):
            previous[sig] = signal.signal(sig, stop)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(job, token)
            while True:
                try:
                    return future.result(timeout=0.5)
                except WaitTimeout:
                    continue
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def progress_bar(desc: str, total: int):
    bar = sly.tqdm_sly(desc=desc, total=total, unit="points", unit_scale=True, unit_divisor=1000)
    state = {"done": 0}

    def report(stage: str, done: int, total: int) -> None:
        if done > state["done"]:
            bar.update(done - state["done"])
            state["done"] = done

    return bar, report


def export_cloud(
    api: sly.Api,
    cloud: Any,
    labels: Mapping[int, ClassLabel],
    fmt: str,
    output: Union[Path, PartsUpload],
    work_dir: Path,
    labeled_only: bool = False,
    threads: Optional[int] = None,
    readers: int = 4,
) -> Result:
    """Writes `cloud` (`api.pointcloud.get_info_by_id`) with its labels in `fmt` as the new file `output` or through an
    upload, which it finishes: every point, or with `labeled_only` the points of class above 0."""
    if fmt not in FORMATS:
        raise ExportError(f"Unknown format {fmt!r}: choose one of {', '.join(FORMATS)}")
    annotation = api.pointcloud.annotation.download(cloud.id)
    octree = (cloud.meta or {}).get("octree")
    scratch = Path(tempfile.mkdtemp(prefix="cloud-", dir=work_dir))
    try:
        if octree:
            revision = octree.get("treeRevision")
            if not isinstance(revision, str) or not FILE_NAME.match(revision):
                raise ExportError(f'Point cloud "{cloud.name}" has no tree revision')
            plan = plan_figures(annotation, labels, revision)
            files = [f.file for f in plan.figures]
            need = cells_bytes(files)
            sly.logger.info(f"{cloud.name}: {len(files)} figures, {need // CELL_BYTES:,} cells ({need / 2**20:,.0f} MiB of local disk)")
            check_disk(f'The objects of "{cloud.name}" while it is exported', need, disk_available(work_dir), AGENT)
            figures = [
                {"cell_file": f.file["hash"], "cell_count": int(f.file["cells"]), "class": f.index, "instance": f.instance}
                for f in plan.figures
            ]
            served = ServedArtifacts(api, cloud.id, revision)
            source, points = served.read, int(octree.get("pointCount") or 0)
            read_cells = CellFiles(api, cloud.id, revision).read
        else:
            plan = plan_figures(annotation, labels, None)
            figures = [{"indices": f.indices, "class": f.index, "instance": f.instance} for f in plan.figures]
            check_disk(
                f'Reading the file of "{cloud.name}"', CLOUD_FILE_DISK * int(cloud.size or 0), disk_available(work_dir), AGENT
            )
            suffix = Path(cloud.name).suffix.lower()
            file = scratch / f"cloud{suffix if suffix in POINT_CLOUD_EXTENSIONS else '.pcd'}"
            api.pointcloud.download_path(cloud.id, str(file))
            source = scratch / "pack"
            # Exact positions: the pack's grid reproduces the file's coordinates (precision 0).
            packed = run_engine(lambda token: spc.ingest(str(file), source, precision=0, threads=threads, cancel=token))
            file.unlink()
            revision, points = packed["treeRevision"], int(packed["pointCount"])
            read_cells = None

        upload = output if isinstance(output, PartsUpload) else None
        target = {"output_path": upload.write, "part_bytes": upload.part_bytes} if upload else {"output_path": output}
        if not upload:
            # The index of the cells grows before the file does.
            target["max_bytes"] = max(0, disk_available(work_dir) - (need if octree else 0))

        def job(token: spc.CancelToken) -> Dict[str, Any]:
            summary = spc.export_points(
                source, revision, figures=figures, format=fmt, labeled_only=labeled_only, read_cells=read_cells,
                work_dir=scratch, threads=threads, readers=readers, progress=report, cancel=token, **target
            )
            if upload:
                upload.finish(summary["size"])
            return summary

        bar, report = progress_bar(f"Exporting {cloud.name}", points)
        try:
            summary = run_engine(job, upload.stop if upload else lambda: None)
        except spc.ExportError as e:
            if upload or "may be written" not in str(e):
                raise
            smaller = "Choose LAZ, or only labeled points, or run" if fmt != "laz" or not labeled_only else "Run"
            raise DiskError(f'"{cloud.name}" does not fit on the local disk: {e}. {smaller} the export on an agent with more disk space') from e
        bar.close()
        if octree:
            summary["http"] = {"requests": served.requests, "bytes": served.bytes}
        else:
            summary["records"] = packed["recordCount"]
        return Result(Path(upload.remote if upload else output).name, summary, plan, bool(octree))
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def describe(result: Result, labels: Mapping[int, ClassLabel], cloud: Any) -> Dict[str, Any]:
    """The report entry of one exported point cloud: `points`, `size` and `classes` are the file's, the other counts
    the whole cloud's."""
    s = result.summary
    report = {
        "pointCloudId": cloud.id,
        "name": cloud.name,
        "streamed": result.streamed,
        "file": result.name,
        "format": s["format"],
        "size": s["size"],
        "points": s["writtenPoints"],
        "totalPoints": s["pointCount"],
        "labeledPoints": s["labeledPoints"],
        "unlabeledPoints": s["unlabeledPoints"],
        "overlapPoints": s["overlapPoints"],
        "classes": class_counts(s["classes"], labels),
        "objects": [
            {"figureId": f.figure_id, "objectId": f.object_id, "class": labels[f.class_id].name, "index": f.index,
             "instance": f.instance, "points": points}
            for f, points in zip(result.plan.figures, s["figures"])
        ],
        "attributes": s["attributes"],
        "seconds": round(s["seconds"], 1),
    }
    if result.plan.skipped:
        report["skippedFigures"] = result.plan.skipped
    if s.get("ignoredIndices"):
        report["ignoredIndices"] = s["ignoredIndices"]
    if "las" in s:
        report["las"] = s["las"]
    return report
