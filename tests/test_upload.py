"""The upload in parts against a local stand-in for Team Files: what is stored when requests fail, the export stops or
the storage damages a part."""

import random

import pytest
import supervisely as sly
from team_files import LIMITS, TeamFiles

from src import platform_api, upload
from src.platform_api import ExportError
from src.upload import PartsUpload

REMOTE = "/tmp/export/cloud.laz"
PART = 1000


@pytest.fixture
def files(monkeypatch):
    monkeypatch.setattr(platform_api, "RETRY_MAX_DELAY", 0.01)
    monkeypatch.setattr(platform_api.time, "sleep", lambda _: None)
    monkeypatch.setattr(upload, "PART_BYTES", PART)
    server = TeamFiles({**LIMITS, "minChunkSize": None})
    yield server
    server.close()


def open_upload(server) -> PartsUpload:
    return PartsUpload.open(sly.Api(server.address, "token", ignore_task_id=True), 1, REMOTE)


def send(parts: PartsUpload, data: bytes) -> None:
    """As the engine does: the first part last."""
    for offset in [*range(PART, len(data), PART), 0]:
        parts.write(offset, data[offset : offset + PART])


DATA = random.Random(1).randbytes(9 * PART + 123)


def test_a_file_survives_failed_requests_of_every_kind(files):
    failures = {"resumable_upload.chunk": [503, "drop", 429, "drop"], "resumable_upload.complete": [502], "download": ["drop", 500]}
    files.fault = lambda route, query: failures[route].pop() if failures.get(route) else None
    with open_upload(files) as parts:
        send(parts, DATA)
        assert REMOTE not in files.files, "nothing is visible before the upload is completed"
        parts.finish(len(DATA))
    assert files.files == {REMOTE: DATA} and parts.info.path == REMOTE
    assert not any(failures.values()) and not files.sessions


def test_a_completion_whose_answer_is_lost_counts(files):
    answer = files.answer

    def lost(route, *args):
        result = answer(route, *args)
        return (502, {}, {}) if route == "resumable_upload.complete" and result[0] == 200 else result

    files.answer = lost
    with open_upload(files) as parts:
        send(parts, DATA)
        parts.finish(len(DATA))
    assert files.files == {REMOTE: DATA}


def test_a_refused_part_fails_the_export_and_leaves_nothing(files):
    files.fault = lambda route, query: 403 if query.get("partId") == "3" else None
    with pytest.raises(ExportError, match="part 3 .* HTTP 403"):
        with open_upload(files) as parts:
            send(parts, DATA)
            parts.finish(len(DATA))
    assert not files.files and not files.sessions


def test_a_stop_while_a_part_is_retried_leaves_nothing(files):
    def down(route, query):
        if route == "resumable_upload.chunk":
            parts.stop()
            return 503

    files.fault = down
    with pytest.raises(ExportError, match="stopped"):
        with open_upload(files) as parts:
            send(parts, DATA)
            parts.finish(len(DATA))
    assert not files.files and not files.sessions


def test_a_stop_while_the_stored_file_is_checked_removes_it(files):
    files.fault = lambda route, query: parts.stop() if route == "download" else None
    with pytest.raises(ExportError, match="stopped"):
        with open_upload(files) as parts:
            send(parts, DATA)
            parts.finish(len(DATA))
    assert not files.files


def test_a_damaged_file_is_removed(files):
    files.fault = lambda route, query: files.files.update({REMOTE: DATA[:4000] + b"?" + DATA[4001:]}) if route == "download" else None
    with pytest.raises(ExportError, match="differs from what was uploaded"):
        with open_upload(files) as parts:
            send(parts, DATA)
            parts.finish(len(DATA))
    assert not files.files


def test_a_missing_part_is_noticed(files):
    with pytest.raises(ExportError, match="gap at byte 1000"):
        with open_upload(files) as parts:
            parts.write(0, DATA[:PART])
            parts.write(2 * PART, DATA[2 * PART : 3 * PART])
            parts.finish(3 * PART)
    assert not files.files


def test_storages_without_parts_in_any_order(files):
    files.limits = {**LIMITS, "chunkSizeMultipleOf": 256 << 10}
    assert open_upload(files) is None and not files.sessions
    files.fault = lambda route, query: 501
    assert open_upload(files) is None


def test_a_large_cloud_gets_parts_large_enough(files):
    parts = PartsUpload.open(sly.Api(files.address, "token", ignore_task_id=True), 1, REMOTE, points=20_000_000_000)
    with parts:
        assert parts.part_bytes * LIMITS["maxChunks"] >= 20_000_000_000 * 256
