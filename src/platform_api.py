"""Requests to the platform's v3 API that outlast an API restart."""

from __future__ import annotations

import threading
import time
from typing import Any, Optional

import requests
import supervisely as sly

REQUEST_TIMEOUT = (30, 600)
# Dropped connections, 429 and 5xx answers are retried 1, 2, 4, … 30 s apart for up to 10 minutes.
RETRY_SECONDS = 600
RETRY_MAX_DELAY = 30
CONNECTIONS = 16


class ExportError(RuntimeError):
    """A point cloud cannot be exported: the message says why."""


class RequestError(ExportError):
    """The platform refused a request (HTTP 4xx)."""

    def __init__(self, message: str, status: int):
        super().__init__(message)
        self.status = status


def session_for(api: sly.Api) -> requests.Session:
    session = requests.Session()
    session.headers.update(api.headers)
    adapter = requests.adapters.HTTPAdapter(pool_connections=CONNECTIONS, pool_maxsize=CONNECTIONS)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


def api_url(api: sly.Api, path: str) -> str:
    """A v3 API path; `api_server_address` is the address the task reaches the API at (in-cluster on Kubernetes)."""
    return f"{api.api_server_address.rstrip('/')}/v3/{path}"


def request(
    session: requests.Session, method: str, url: str, what: str, stopped: Optional[threading.Event] = None, **kwargs: Any
) -> requests.Response:
    """Sends a request, body included, again until it is answered or `RETRY_SECONDS` have passed; `stopped` ends the
    retries. `what` names it in messages, e.g. "Reading …"."""
    stopped = stopped or threading.Event()
    deadline = time.monotonic() + RETRY_SECONDS
    delay = 1.0
    while True:
        try:
            response = session.request(method, url, timeout=REQUEST_TIMEOUT, **kwargs)
            # 501 is an answer: the storage has no such operation.
            if response.status_code == 501 or (response.status_code < 500 and response.status_code != 429):
                break
            error = f"HTTP {response.status_code}"
        except requests.RequestException as e:
            error = str(e)
        if time.monotonic() + delay > deadline:
            raise ExportError(f"{what} failed for {RETRY_SECONDS // 60} minutes, last: {error}")
        sly.logger.warning(f"{what} failed ({error}); retrying in {delay:.0f} s")
        if stopped.wait(delay):
            raise ExportError(f"{what} was stopped, last: {error}")
        delay = min(delay * 2, RETRY_MAX_DELAY)
    if response.status_code >= 400:
        try:
            details = response.json()
            message = (details.get("details") or {}).get("message") or details.get("error") or ""
        except (ValueError, AttributeError):
            message = ""
        raise RequestError(f"{what} failed: HTTP {response.status_code} {message}".strip(), response.status_code)
    return response
