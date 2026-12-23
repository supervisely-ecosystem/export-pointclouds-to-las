"""A local stand-in for the platform's Team Files, as its API routes behave: uploads in parts
(`file-storage.resumable_upload.*`: hidden until completed, a part sent again replaces the first), one-request uploads,
ranged downloads, info by path and removal. Files are kept in memory."""

import base64
import hashlib
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

LIMITS = {"isParallelUploadSupported": True, "minChunkSize": 5 << 20, "maxChunkSize": 5 << 30, "maxChunks": 10000, "chunkSizeMultipleOf": None}


class TeamFiles:
    def __init__(self, limits=LIMITS):
        self.limits = limits
        self.files, self.sessions = {}, {}
        # Asked before a request is served: returns None, an HTTP status to answer, or "drop" (halfway the body).
        self.fault = lambda route, query: None
        self.log = []
        self.lock = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):
                outer.serve(self)

            def log_message(self, *_):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.address = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def body(self, handler, drop):
        """The request's body; half of it and a dead connection with `drop`."""
        if handler.headers.get("Transfer-Encoding") == "chunked":
            data = bytearray()
            while size := int(handler.rfile.readline(), 16):
                data += handler.rfile.read(size)
                handler.rfile.readline()
            handler.rfile.readline()
            return bytes(data)
        size = int(handler.headers.get("Content-Length") or 0)
        data = handler.rfile.read(size // 2 if drop else size)
        if drop:
            handler.close_connection = True
            handler.connection.shutdown(socket.SHUT_RDWR)
            return None
        return data

    def serve(self, handler):
        url = urlparse(handler.path)
        route = url.path.rsplit("/", 1)[-1].removeprefix("file-storage.")
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        with self.lock:
            fault = self.fault(route, query)
        data = self.body(handler, fault == "drop")
        if data is None:
            return
        if handler.headers.get("Content-Type", "").startswith("application/json") and data:
            query.update(json.loads(data))
        self.log.append(route)
        status, headers, answer = (fault, {}, {"error": "fault"}) if fault else self.answer(route, query, data, handler.headers)
        payload = answer if isinstance(answer, bytes) else json.dumps(answer).encode()
        handler.send_response(status)
        for name, value in {"Content-Length": len(payload), "Content-Type": "application/json", **headers}.items():
            handler.send_header(name, str(value))
        handler.end_headers()
        try:
            handler.wfile.write(payload)
        except OSError:
            pass

    def answer(self, route, query, data, headers):
        if route == "resumable_upload.request":
            session = f"session-{len(self.sessions)}"
            self.sessions[session] = {"path": query["path"], "parts": {}}
            return 200, {}, {"sessionId": session, "limits": self.limits}
        if route.startswith("resumable_upload."):
            session = self.sessions.get(query["sessionId"])
            if session is None:
                return 404, {}, {"error": "Session not found"}
            if route.endswith("chunk"):
                session["parts"][int(query["partId"])] = data
                return 200, {}, {"md5": None}
            del self.sessions[query["sessionId"]]
            if route.endswith("complete"):
                assert query["parts"] == sorted(session["parts"])
                self.files[session["path"]] = b"".join(session["parts"][i] for i in query["parts"])
            return 200, {}, {}
        if route == "upload":
            self.files[query["path"]] = data
            return 200, {}, {"hash": self.sha256(data), "sha256": self.sha256(data)}
        if route == "download":
            start, end = map(int, headers["Range"].removeprefix("bytes=").split("-"))
            return 206, {"Content-Type": "application/octet-stream"}, self.files[query["path"]][start : end + 1]
        if route == "list":
            return 200, {}, [self.info(path) for path in self.files if path.startswith(query["path"])]
        if route in ("remove", "bulk.remove"):
            for path in query.get("paths") or [query["path"]]:
                self.files.pop(path, None)
            return 200, {}, {}
        return 404, {}, {"error": f"no route {route}"}

    @staticmethod
    def sha256(data):
        return base64.b64encode(hashlib.sha256(data).digest()).decode()

    def info(self, path):
        name = path.rsplit("/", 1)[-1]
        meta = {"size": len(self.files[path]), "mime": "application/octet-stream", "ext": name.rsplit(".", 1)[-1]}
        return {
            "id": 1, "userId": 1, "teamId": 1, "name": name, "path": path, "storagePath": path, "fullStorageUrl": path, "meta": meta,
            "hash": self.sha256(self.files[path]), "createdAt": "", "updatedAt": "", "type": "file",
        }
