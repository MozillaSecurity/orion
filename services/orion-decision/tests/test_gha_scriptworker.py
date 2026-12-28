# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Run the publication worker pool with the real scriptworker and a fake queue."""

from __future__ import annotations

import asyncio
import json
import threading
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

pytest.importorskip("scriptworker")

from scriptworker import artifacts

from orion_decision import gha_pool, gha_scriptworker


def _iso(delta: timedelta) -> str:
    return (datetime.now(timezone.utc) + delta).isoformat().replace("+00:00", "Z")


def _task(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "provisionerId": "proj-fuzzing",
        "workerType": "orion-gha-publish",
        "schedulerId": "fuzzing",
        "taskGroupId": "group",
        "dependencies": [],
        "requires": "all-completed",
        "routes": [],
        "priority": "lowest",
        "retries": 5,
        "created": _iso(timedelta()),
        "deadline": _iso(timedelta(days=1)),
        "expires": _iso(timedelta(days=180)),
        "scopes": [],
        "payload": payload,
        "metadata": {
            "name": "t",
            "description": "d",
            "owner": "o@example.com",
            "source": "https://example.com",
        },
        "tags": {},
        "extra": {},
    }


class FakeQueue(ThreadingHTTPServer):
    """Serves each task once, and records artifact uploads and resolutions."""

    def __init__(self, tasks: dict[str, dict[str, Any]]) -> None:
        super().__init__(("127.0.0.1", 0), FakeQueueHandler)
        self.unclaimed = list(tasks.items())
        self.uploads: dict[tuple[str, str], dict[str, Any]] = {}
        self.resolutions: dict[str, str] = {}

    @property
    def root_url(self) -> str:
        return f"http://127.0.0.1:{self.server_port}"


class FakeQueueHandler(BaseHTTPRequestHandler):
    server: FakeQueue

    def log_message(self, *_args: Any) -> None:
        pass

    def _reply(self, body: Any) -> None:
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _body(self) -> bytes:
        return self.rfile.read(int(self.headers.get("Content-Length", 0)))

    def do_POST(self) -> None:
        path = urllib.parse.unquote(self.path)
        body = self._body()
        parts = path.split("/")
        if "claim-work" in parts:
            if not self.server.unclaimed:
                time.sleep(0.5)
                self._reply({"tasks": []})
                return
            task_id, payload = self.server.unclaimed.pop(0)
            claim = {
                "status": {"taskId": task_id, "runs": [{"runId": 0}]},
                "runId": 0,
                "workerGroup": "proj-fuzzing",
                "workerId": "w",
                "takenUntil": _iso(timedelta(minutes=20)),
                "task": _task(payload),
                "credentials": {"clientId": "task", "accessToken": "t"},
            }
            self._reply({"tasks": [claim]})
            return
        task_id = parts[parts.index("task") + 1]
        if "artifacts" in parts:
            name = "/".join(parts[parts.index("artifacts") + 1 :])
            request = json.loads(body)
            self.server.uploads[task_id, name] = {"contentType": request["contentType"]}
            put_url = f"{self.server.root_url}/put/{task_id}/{name}"
            self._reply({"storageType": "s3", "putUrl": put_url})
            return
        self.server.resolutions[task_id] = parts[-1]
        self._reply({"status": {}})

    def do_PUT(self) -> None:
        _, _, task_id, name = self.path.split("/", 3)
        self.server.uploads[task_id, name].update(
            encoding=self.headers.get("Content-Encoding"), body=self._body()
        )
        self.send_response(200)
        self.end_headers()


def test_archives_are_uploaded_without_content_encoding(monkeypatch):
    """Don't let HTTP clients decompress Orion's already-compressed archives."""
    monkeypatch.setattr(artifacts, "_EXTENSION_TO_MIME_TYPE", {})
    artifacts._EXTENSION_TO_MIME_TYPE.update(gha_scriptworker.ARCHIVE_TYPES)
    for name in ("public/msys2.tar.bz2", "public/fuzzilli.tar.zst"):
        assert artifacts.guess_content_type_and_encoding(name)[1] is None


def test_uploads_are_not_capped_at_five_minutes(monkeypatch):
    """Let large uploads run for as long as `artifact_upload_timeout` allows."""
    monkeypatch.setattr(gha_scriptworker.worker, "scriptworker_session", None)
    monkeypatch.setattr(gha_scriptworker.worker, "main", lambda: None)
    gha_scriptworker.main()

    async def timeout():
        async with gha_scriptworker.worker.scriptworker_session() as session:
            return session.timeout

    assert asyncio.run(timeout()) == gha_scriptworker.SESSION_TIMEOUT


def test_worker_pool_serves_tasks_and_drains(monkeypatch, tmp_path):
    """Serve tasks with scriptworker, then stop it cleanly with SIGUSR1."""
    queue = FakeQueue(
        {
            "metadata": {"artifact": {"name": "public/x.json", "content": {"b": 1}}},
            "archive": {"artifact": {"name": "public/x.tar.bz2", "content": {}}},
        }
    )
    threading.Thread(target=queue.serve_forever, daemon=True).start()
    for name, value in {
        "RUNNER_TEMP": str(tmp_path),
        "TASKCLUSTER_ROOT_URL": queue.root_url,
        "TASKCLUSTER_CLIENT_ID": "project/fuzzing/ci-worker-orion-gha",
        "TASKCLUSTER_ACCESS_TOKEN": "secret",
        "TC_WORKER_ID": "gh-orion-publish-1-1-1",
        "GITHUB_REPOSITORY": "MozillaSecurity/orion",
    }.items():
        monkeypatch.setenv(name, value)

    def monitor(_plan, timeout, worker):
        deadline = time.monotonic() + 60
        while len(queue.resolutions) < 2:
            assert worker.poll() is None, "scriptworker exited early"
            assert time.monotonic() < deadline, "tasks weren't resolved"
            time.sleep(0.1)

    monkeypatch.setattr(gha_pool, "monitor_pool", monitor)
    try:
        gha_pool.run_worker_pool({}, 60)
    finally:
        queue.shutdown()

    assert queue.resolutions == {"metadata": "completed", "archive": "completed"}
    metadata = queue.uploads["metadata", "public/x.json"]
    assert metadata["contentType"] == "application/json"
    assert metadata["encoding"] == "gzip"
    archive = queue.uploads["archive", "public/x.tar.bz2"]
    assert archive["encoding"] is None
    assert archive["body"] == b"{}\n"
    assert ("metadata", "public/logs/live_backing.log") in queue.uploads
