"""A file sent to Team Files in parts while it is being written: nothing of it is kept on disk.

The platform's resumable upload stores the parts out of sight and makes them one file when the upload is completed, so
a failed or stopped export leaves nothing in Team Files. A part stays in memory until it is stored, so a dropped
connection costs one part sent again, not the export. The header of a LAS, LAZ or PLY file (counts, bounds, chunk
table offset) is known only at the end: the engine hands its part over last, which the order of the part numbers
allows. No SHA-256 of the whole file can be computed on the way for the same reason; instead every part is read back
from the stored file and compared with the SHA-256 of what was sent.
"""

from __future__ import annotations

import hashlib
import threading
from concurrent.futures import FIRST_EXCEPTION, Future, ThreadPoolExecutor, wait
from typing import Any, Dict, List, Optional

import supervisely as sly

from src.platform_api import ExportError, RequestError, api_url, request, session_for

MIB = 1 << 20
PART_BYTES = 32 * MIB
# Parts in memory at once, each being sent.
PARALLEL_PARTS = 4
# More than a point takes in any format, to choose parts large enough for the storage's limit on their number.
POINT_BYTES_BOUND = 256
UNSUPPORTED = (404, 405, 501)


class PartsUpload:
    """`write` takes the parts from the engine, `finish` completes and checks the file; leaving the context without
    `finish` discards what was sent."""

    @classmethod
    def open(cls, api: sly.Api, team_id: int, remote: str, points: int = 0) -> Optional[PartsUpload]:
        """Starts the upload of a file of about `points` points; None where the storage cannot take one in parts of any
        order."""
        session = session_for(api)
        url = api_url(api, "file-storage.resumable_upload.")
        try:
            started = request(
                session, "POST", url + "request", f"Starting the upload of {remote}", json={"teamId": team_id, "path": remote}
            ).json()
        except RequestError as e:
            if e.status not in UNSUPPORTED:
                raise
            sly.logger.info(f"This instance takes no uploads in parts ({e})")
            return None
        upload = cls(api, team_id, remote, session, url, started["sessionId"])
        limits = started.get("limits") or {}
        needed = -(-points * POINT_BYTES_BOUND // (limits.get("maxChunks") or 10000))
        upload.part_bytes = max(PART_BYTES, limits.get("minChunkSize") or 0, -(-needed // MIB) * MIB)
        # Google Cloud Storage takes parts only one after another, in multiples of a block size.
        if limits.get("chunkSizeMultipleOf") or not limits.get("isParallelUploadSupported"):
            sly.logger.info("The storage of this instance takes parts of a file only in order")
            upload.abort()
            return None
        return upload

    def __init__(self, api: sly.Api, team_id: int, remote: str, session, url: str, session_id: str):
        self.api, self.team_id, self.remote = api, team_id, remote
        self.session, self.url, self.session_id = session, url, session_id
        self.part_bytes = PART_BYTES
        self.pool = ThreadPoolExecutor(max_workers=PARALLEL_PARTS, thread_name_prefix="upload")
        self.slots = threading.Semaphore(PARALLEL_PARTS)
        self.stopped = threading.Event()
        self.pending: List[Future] = []
        # (size, SHA-256) of every part by its offset.
        self.parts: Dict[int, tuple] = {}
        self.info: Any = None

    def __enter__(self) -> PartsUpload:
        return self

    def __exit__(self, *_: Any) -> None:
        if self.info is None:
            self.abort()
        self.pool.shutdown()

    def stop(self) -> None:
        """Ends the waits and retries of an upload in progress, from any thread."""
        self.stopped.set()

    def check(self) -> None:
        if self.stopped.is_set():
            raise ExportError("The upload was stopped")
        done = [f for f in self.pending if f.done()]
        self.pending = [f for f in self.pending if not f.done()]
        for future in done:
            future.result()

    def write(self, offset: int, data: bytes) -> None:
        """The engine's `write_part`: returns once there is room for another part."""
        self.slots.acquire()
        try:
            self.check()
            self.pending.append(self.pool.submit(self._send, offset, data))
        except BaseException:
            self.slots.release()
            raise

    def _send(self, offset: int, data: bytes) -> None:
        try:
            number = offset // self.part_bytes + 1
            request(
                self.session,
                "POST",
                self.url + "chunk",
                f"Uploading part {number} of {self.remote}",
                self.stopped,
                params={"sessionId": self.session_id, "partId": number, "offset": offset},
                headers={"Content-Type": "application/octet-stream"},
                data=data,
            )
            self.parts[offset] = (len(data), hashlib.sha256(data).digest())
        finally:
            self.slots.release()

    def _wait(self) -> None:
        wait(self.pending, return_when=FIRST_EXCEPTION)
        self.check()

    def finish(self, size: int) -> None:
        """Completes the file of `size` bytes and checks what is stored; a file that differs is removed."""
        self._wait()
        end = 0
        for offset in sorted(self.parts):
            if offset != end:
                raise ExportError(f"The parts of {self.remote} leave a gap at byte {end}")
            end += self.parts[offset][0]
        if end != size:
            raise ExportError(f"{end} bytes of {self.remote} were uploaded, the export wrote {size}")
        body = {"sessionId": self.session_id, "parts": list(range(1, len(self.parts) + 1))}
        try:
            request(self.session, "POST", self.url + "complete", f"Completing the upload of {self.remote}", self.stopped, json=body)
        except RequestError as e:
            # An upload completed by a request whose answer was lost is unknown to the next one.
            if e.status != 404:
                raise
        info = self.api.file.get_info_by_path(self.team_id, self.remote)
        if info is None:
            raise ExportError(f"{self.remote} is not in Team Files after its upload")
        try:
            if info.sizeb != size:
                raise ExportError(f"{info.sizeb} bytes are stored as {self.remote}, not {size}")
            sly.logger.info(f"Checking the {size / 2**30:.2f} GiB stored as {self.remote}")
            self.pending = [self.pool.submit(self._verify, offset, *part) for offset, part in self.parts.items()]
            self._wait()
        except BaseException:
            self.stop()
            wait(self.pending)
            self.api.file.remove_file(self.team_id, self.remote)
            raise
        self.info = info

    def _verify(self, offset: int, size: int, digest: bytes) -> None:
        if self.stopped.is_set():
            return
        end = offset + size - 1
        what = f"Checking bytes {offset}-{end} of {self.remote}"
        # Whole in memory: a connection dropped halfway is then retried like any other read.
        response = request(
            self.session,
            "POST",
            api_url(self.api, "file-storage.download"),
            what,
            self.stopped,
            json={"teamId": self.team_id, "path": self.remote},
            headers={"Range": f"bytes={offset}-{end}", "Accept-Encoding": "identity"},
        )
        if response.status_code != 206 or hashlib.sha256(response.content).digest() != digest:
            raise ExportError(f"{what} failed: the stored file differs from what was uploaded")

    def abort(self) -> None:
        self.stop()
        wait(self.pending)
        try:
            self.session.post(self.url + "abort", json={"sessionId": self.session_id}, timeout=30).raise_for_status()
        except Exception as e:
            sly.logger.warning(f"The unfinished upload of {self.remote} could not be discarded: {e}")
