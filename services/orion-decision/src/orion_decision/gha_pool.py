# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Coordinate independently submitted publications and their GHA worker pool."""

from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import sys
import time
import urllib.error
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import (
    ARTIFACTS_EXPIRE,
    DEADLINE,
    OWNER_EMAIL,
    PROVISIONER_ID,
    SCHEDULER_ID,
    SOURCE_URL,
)
from .gha_publish import (
    MARKER_ROUTE,
    WORKER,
    Taskcluster,
    _actions_artifacts,
    _github_json,
    _required_artifact_digest,
    _token,
    artifact_task_id,
    download_artifact_json,
    publication_rank,
    select_attempt_artifact,
    submit_tasks,
)

LOG = logging.getLogger(__name__)

CLOSE_JOB = "Orion publication submissions complete"
SERVICE_ROUTE = "project.fuzzing.orion.gha.services"
GROUP_ROUTE = "project.fuzzing.orion.gha.groups"
TERMINAL = {"completed", "failed", "exception", "canceled"}
REQUIRE_WORKERS_RETRY_TIMEOUT = 300
# How often a pool member restarts scriptworker after it fails.
MAX_WORKER_RESTARTS = 3


def identity(plan: dict[str, Any]) -> dict[str, Any]:
    """Bind publication metadata to one eligible workflow attempt."""
    if (
        not plan.get("publish")
        or plan.get("branch") != "main"
        or os.environ["GITHUB_REPOSITORY"] != "MozillaSecurity/orion"
    ):
        raise ValueError("Only Orion main publication runs may submit tasks")
    return {
        "repository": os.environ["GITHUB_REPOSITORY"],
        "revision": plan["revision"],
        "event": plan["event"],
        "branch": plan["branch"],
        "runId": os.environ["GITHUB_RUN_ID"],
        "runAttempt": os.environ.get("GITHUB_RUN_ATTEMPT", "1"),
        "runNumber": int(os.environ["GITHUB_RUN_NUMBER"]),
        **({"landingOrder": plan["landing_order"]} if "landing_order" in plan else {}),
    }


def metadata_task(
    data: dict[str, Any],
    group: str,
    name: str,
    route: str,
    *,
    dependencies: list[str] | None = None,
) -> dict[str, Any]:
    """Store small immutable publication metadata using ordinary TC artifacts."""
    now = datetime.now(timezone.utc)
    expires = (now + ARTIFACTS_EXPIRE).isoformat()
    routes = [f"index.{route}"]
    if "landingOrder" in data and not data.get("root"):
        data = {**data, "indexPaths": [route]}
        routes = []
    return {
        "taskGroupId": group,
        "dependencies": dependencies or [],
        "created": now.isoformat(),
        "deadline": (now + DEADLINE).isoformat(),
        "expires": expires,
        "provisionerId": PROVISIONER_ID,
        "workerType": WORKER,
        "schedulerId": SCHEDULER_ID,
        "priority": "highest" if data.get("root") else "lowest",
        "routes": routes,
        "payload": {
            "maxRunTime": 3600,
            "artifact": {
                "name": "public/orion-publication.json",
                "content": data,
            },
        },
        "scopes": [],
        "metadata": {
            "name": name,
            "description": "Orion publication provenance",
            "owner": OWNER_EMAIL,
            "source": SOURCE_URL,
        },
        "extra": {
            "index": {
                "rank": publication_rank(
                    data["runNumber"], data["runAttempt"], data.get("landingOrder")
                ),
                "data": data,
            },
            "orion": data,
        },
    }


def bootstrap(plan: dict[str, Any]) -> str:
    """Submit the deterministic publication root for any eligible workflow run."""
    data = identity(plan)
    require_workers()
    group = artifact_task_id(data["runId"], 1, "decision")
    root_data = {**data, "runAttempt": "1", "root": True}
    submit_tasks(
        {
            group: metadata_task(
                root_data,
                group,
                "Orion publication decision",
                f"{GROUP_ROUTE}.run.{data['runId']}",
            )
        }
    )
    return group


def schedule_receipt(plan: dict[str, Any], service_name: str, group: str) -> str | None:
    """Record one fully published service without depending on peer services."""
    from .gha_plan import job_id
    from .git import GitRepo
    from .orion import ServiceHomebrew, ServiceMsys, Services, ServiceTestOnly

    data = identity(plan)
    service = Services(GitRepo.from_existing(Path.cwd()))[service_name]
    if isinstance(service, ServiceTestOnly):
        raise ValueError("Test-only services do not have publication receipts")
    builds = {job_id("build", service_name, arch) for arch in service.archs}
    if not builds <= set(plan["selected_jobs"]):
        raise ValueError("A service receipt requires all architecture builds")
    images = {}
    if not isinstance(service, (ServiceHomebrew, ServiceMsys)):
        artifacts = _actions_artifacts(
            os.environ["GITHUB_TOKEN"], data["repository"], data["runId"]
        )
        artifact = select_attempt_artifact(
            artifacts,
            f"orion-published-image-digests-{service_name}-{data['runId']}-",
            data["runAttempt"],
        )
        if artifact is None:
            raise ValueError(f"Docker publication metadata missing for {service_name}")
        images = download_artifact_json(
            artifact["id"],
            "published-images.json",
            data["repository"],
            digest=_required_artifact_digest(artifact),
            token=os.environ["GITHUB_TOKEN"],
        )
        publication = images.get(service_name, {})
        if publication.get("superseded") is True:
            print(f"Docker latest for {service_name} already has a newer publication")
            return None
        if publication.get("latest_published") is not True or set(
            publication.get("architectures", {})
        ) != set(service.archs):
            raise ValueError(f"Docker publication incomplete for {service_name}")
    results = json.loads(os.environ["ORION_JOB_RESULTS"])
    tasks = _completed_publication_tasks(group, data, Taskcluster.get_service("queue"))
    import_ids = {
        arch: _successful_task_id(
            tasks,
            results.get(job_id("index", service_name, arch), {}),
            "import",
            f"{service_name}-{arch}",
        )
        for arch in sorted(service.archs)
    }
    receipt_id = artifact_task_id(
        data["runId"], data["runAttempt"], f"receipt-{service_name}"
    )
    data.update(
        {
            "service": service_name,
            "published_images": images,
            "publicationKind": "receipt",
            "importTaskIds": import_ids,
        }
    )
    require_workers()
    submit_tasks(
        {
            receipt_id: metadata_task(
                data,
                group,
                f"Orion publication {service_name}",
                f"{SERVICE_ROUTE}.{service_name}.main",
                dependencies=list(import_ids.values()),
            )
        }
    )
    return receipt_id


def _successful_task_id(
    tasks: dict[str, tuple[str, str, dict[str, Any]]],
    result: dict[str, Any],
    kind: str,
    key: str,
) -> str:
    """Accept only a completed Taskcluster producer named by a successful GHA job."""
    task_id = result.get("outputs", {}).get("task_id", "")
    task = tasks.get(task_id)
    if result.get("result") != "success" or task is None or task[:2] != (kind, key):
        raise ValueError(f"No matching completed Taskcluster {kind} task for {key}")
    return task_id


def _completed_publication_tasks(
    group: str, data: dict[str, Any], queue: Any
) -> dict[str, tuple[str, str, dict[str, Any]]]:
    """Collect completed same-run imports and receipts by their exact task ID."""
    found: dict[str, tuple[str, str, dict[str, Any]]] = {}
    options: dict[str, str] = {}
    while True:
        page = queue.listTaskGroup(group, query=options)
        for item in page.get("tasks", []):
            status = item["status"]
            task_id = status["taskId"]
            task_definition = item.get("task", {})
            provenance = task_definition.get("extra", {}).get("orion", {})
            if (
                status.get("state") != "completed"
                or (status.get("runs") or [{}])[-1].get("state") != "completed"
            ):
                continue
            if (
                task_definition.get("taskGroupId") != group
                or str(provenance.get("runId")) != str(data["runId"])
                or str(provenance.get("revision")) != str(data["revision"])
                or str(provenance.get("repository")) != str(data["repository"])
            ):
                continue
            try:
                attempt = int(provenance["runAttempt"])
            except (KeyError, TypeError, ValueError):
                continue
            if not 1 <= attempt <= int(data["runAttempt"]):
                continue
            kind = provenance.get("publicationKind")
            key = provenance.get("artifactKey")
            if kind is None and key is not None:
                kind = "import"
            elif kind is None and provenance.get("service"):
                kind = "receipt"
            if kind == "receipt":
                key = provenance.get("service")
            if kind not in {"import", "receipt"} or not isinstance(key, str):
                continue
            expected_task_key = f"receipt-{key}" if kind == "receipt" else key
            if task_id != artifact_task_id(data["runId"], attempt, expected_task_key):
                continue
            found[task_id] = (kind, key, provenance)
        token = page.get("continuationToken")
        if not token:
            return found
        options = {"continuationToken": token}


def group_tasks(group: str, run_id: str, attempt: str, queue: Any) -> list[dict]:
    """Enumerate actual submitted tasks, including partially failed submissions."""
    root_id = artifact_task_id(run_id, 1, "decision")
    tasks = []
    options: dict[str, str] = {}
    while True:
        page = queue.listTaskGroup(group, query=options)
        for item in page.get("tasks", []):
            data = item["task"].get("extra", {}).get("orion", {})
            if item.get("status", {}).get("taskId") == root_id or (
                str(data.get("runId")) == run_id
                and str(data.get("runAttempt")) == attempt
            ):
                tasks.append(item)
        token = page.get("continuationToken")
        if not token:
            return tasks
        options = {"continuationToken": token}


def close_submissions(plan: dict[str, Any], group: str, output: Path) -> str | None:
    """Close submissions after all producers finish, without gating any import."""
    from .gha_plan import job_id
    from .git import GitRepo
    from .orion import Services, ServiceTestOnly

    data = identity(plan)
    results = json.loads(os.environ["ORION_JOB_RESULTS"])
    failed = [
        name
        for name, item in results.items()
        if item["result"] in {"failure", "cancelled"}
    ]
    if not group:
        failed.append("Missing Taskcluster publication group")
    services = Services(GitRepo.from_existing(Path.cwd()))
    required = {"plan", "publication-bootstrap", "graph-result"}
    required.update(
        job_id("receipt", service.name)
        for service in services.values()
        if not isinstance(service, ServiceTestOnly)
        and any(
            job_id("build", service.name, arch) in plan["selected_jobs"]
            for arch in service.archs
        )
    )
    required.update(
        job_id("index", service.name, arch)
        for service in services.values()
        if not isinstance(service, ServiceTestOnly)
        for arch in service.archs
        if job_id("build", service.name, arch) in plan["selected_jobs"]
    )
    failed += sorted(
        name for name in required if results.get(name, {}).get("result") != "success"
    )
    queue = Taskcluster.get_service("queue")
    expected: list[str] = []
    superseded = False
    marker = None
    try:
        tasks = _completed_publication_tasks(group, data, queue) if group else {}
        for service in services.values():
            import_ids: dict[str, str] = {}
            for arch in service.archs:
                result = results.get(job_id("index", service.name, arch), {})
                if result.get("result") != "success":
                    continue
                try:
                    import_ids[arch] = _successful_task_id(
                        tasks, result, "import", f"{service.name}-{arch}"
                    )
                except ValueError as exc:
                    failed.append(str(exc))
            expected.extend(import_ids.values())
            receipt_result = results.get(job_id("receipt", service.name), {})
            if receipt_result.get("result") == "success":
                if (
                    receipt_result.get("outputs", {}).get("receipt_status")
                    == "superseded"
                ):
                    superseded = True
                    continue
                try:
                    receipt = _successful_task_id(
                        tasks, receipt_result, "receipt", service.name
                    )
                    if tasks[receipt][2].get("importTaskIds") != import_ids:
                        raise ValueError(
                            f"Taskcluster receipt for {service.name} does not match "
                            "the successful architecture imports"
                        )
                    expected.append(receipt)
                except ValueError as exc:
                    failed.append(str(exc))
        if not failed and not superseded and group:
            require_workers()
            dependencies = expected.copy()
            marker = artifact_task_id(
                data["runId"], data["runAttempt"], "publication-marker"
            )
            submit_tasks(
                {
                    marker: metadata_task(
                        data,
                        group,
                        "Orion successful publication marker",
                        MARKER_ROUTE,
                        dependencies=dependencies,
                    )
                }
            )
            expected.append(marker)
    finally:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(
            json.dumps(
                {
                    **data,
                    "task_group": group,
                    "failed_jobs": sorted(set(failed)),
                    "task_ids": sorted(expected),
                }
            )
            + "\n"
        )
    if failed:
        raise RuntimeError(
            "Publication producers failed: " + ", ".join(sorted(set(failed)))
        )
    return marker


def _attempt_jobs(
    repository: str,
    run_id: str,
    attempt: str,
    *,
    token: str | None = None,
) -> list[dict]:
    jobs = []
    page = 1
    while True:
        response = _github_json(
            f"https://api.github.com/repos/{repository}/actions/runs/{run_id}"
            f"/attempts/{attempt}/jobs?per_page=20&page={page}",
            token=token,
        )
        batch = response.get("jobs", [])
        jobs.extend(batch)
        if len(batch) < 20:
            return jobs
        page += 1


def require_workers() -> None:
    """Reject partial reruns that would submit work without this attempt's pool."""
    jobs = _github_retry(
        lambda: _attempt_jobs(
            os.environ["GITHUB_REPOSITORY"],
            os.environ["GITHUB_RUN_ID"],
            os.environ.get("GITHUB_RUN_ATTEMPT", "1"),
            token=os.environ["GITHUB_TOKEN"],
        ),
        time.monotonic() + REQUIRE_WORKERS_RETRY_TIMEOUT,
    )
    names = {"Taskcluster worker 1", "Taskcluster worker 2"}
    workers = [job for job in jobs if job["name"] in names]
    if not any(job["status"] != "completed" for job in workers):
        raise RuntimeError("This attempt has no active worker pool; re-run all jobs")


def _github_retry(operation: Callable[[], Any], deadline: float) -> Any:
    """Retry transient GitHub API outages until the caller's deadline."""
    while True:
        if time.monotonic() >= deadline:
            raise TimeoutError("GitHub API unavailable before retry deadline")
        try:
            return operation()
        except urllib.error.HTTPError as exc:
            headers: Any = exc.headers or {}
            rate_limited = exc.code == 403 and (
                headers.get("X-RateLimit-Remaining") == "0"
                or headers.get("Retry-After") is not None
            )
            if exc.code != 429 and exc.code < 500 and not rate_limited:
                raise
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            pass
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("GitHub API unavailable before retry deadline")
        time.sleep(min(60, remaining))


def monitor_pool(
    plan: dict[str, Any],
    *,
    queue: Any | None = None,
    timeout: float = 16200,
    poll_interval: float = 60,
    worker: Any | None = None,
) -> None:
    """Drain all submitted tasks before reporting producer or closure failures."""
    data = identity(plan)
    queue = queue or Taskcluster.get_service("queue")
    deadline = time.monotonic() + timeout
    group = None
    closed = False
    closure_error = None
    control_error = None
    expected: set[str] = set()
    failed_producers: set[str] = set()
    while time.monotonic() < deadline:
        if worker is not None and worker.poll() is not None:
            raise RuntimeError(f"Scriptworker exited early ({worker.returncode})")
        if not closed:
            jobs = _github_retry(
                lambda: _attempt_jobs(
                    data["repository"], data["runId"], data["runAttempt"]
                ),
                deadline,
            )
            close_job = next((job for job in jobs if job["name"] == CLOSE_JOB), None)
            closed = close_job is not None and close_job["status"] == "completed"
            if (
                closed
                and close_job is not None
                and close_job.get("conclusion") not in (None, "success")
            ):
                closure_error = "Publication submissions closed with conclusion " + str(
                    close_job["conclusion"]
                )
            if group is None or closed:
                artifacts = _github_retry(
                    lambda: _actions_artifacts(
                        _token(), data["repository"], data["runId"]
                    ),
                    deadline,
                )
                prefixes = [("group", "group.json")]
                if closed:
                    prefixes.append(("control", "publication-control.json"))
                for prefix, filename in prefixes:
                    name = (
                        f"orion-publication-{prefix}-"
                        f"{data['runId']}-{data['runAttempt']}"
                    )
                    artifact = next(
                        (
                            item
                            for item in artifacts
                            if item["name"] == name and not item.get("expired")
                        ),
                        None,
                    )
                    if artifact is None:
                        if prefix == "control":
                            control_error = "Publication control artifact is missing"
                        continue
                    try:
                        record = _github_retry(
                            lambda: download_artifact_json(
                                artifact["id"],
                                filename,
                                data["repository"],
                                digest=_required_artifact_digest(artifact),
                            ),
                            deadline,
                        )
                        if any(
                            str(record.get(key)) != str(data[key])
                            for key in ("repository", "revision", "runId", "runAttempt")
                        ):
                            raise ValueError(
                                "Worker-pool control belongs to another attempt"
                            )
                        candidate = record.get("task_group")
                        if candidate:
                            if group is not None and group != candidate:
                                raise ValueError(
                                    "Publication group changed during this run"
                                )
                            group = candidate
                        if prefix == "control":
                            expected.update(record.get("task_ids", []))
                            failed_producers.update(record.get("failed_jobs", []))
                    except (ValueError, KeyError, json.JSONDecodeError) as exc:
                        control_error = str(exc)
        if closed:
            if not group:
                group = artifact_task_id(data["runId"], 1, "decision")
            tasks = group_tasks(group, data["runId"], data["runAttempt"], queue)
            found = {item["status"]["taskId"] for item in tasks}
            for task_id in expected - found:
                try:
                    status = queue.status(task_id)
                    tasks.append({"status": status.get("status", status)})
                except Exception as exc:
                    if getattr(exc, "status_code", None) != 404:
                        raise
                    control_error = f"Expected publication task is missing: {task_id}"
            pending = [
                item for item in tasks if item["status"]["state"] not in TERMINAL
            ]
            if not pending:
                failed = [
                    item["status"]["taskId"]
                    for item in tasks
                    if item["status"]["state"] != "completed"
                    and not (
                        item["status"]["taskId"]
                        == artifact_task_id(data["runId"], 1, "decision")
                        and data["runAttempt"] != "1"
                    )
                ]
                if control_error:
                    raise RuntimeError(control_error)
                if failed_producers:
                    raise RuntimeError(
                        "Publication producers failed: "
                        + ", ".join(sorted(failed_producers))
                    )
                if closure_error:
                    raise RuntimeError(closure_error)
                if failed:
                    raise RuntimeError("TC imports failed: " + ", ".join(failed))
                return
        time.sleep(min(poll_interval, max(0, deadline - time.monotonic())))
    raise TimeoutError("Timed out draining Taskcluster publication graph")


def write_scriptworker_config(root: Path) -> Path:
    """Write a private scriptworker config for this pool member, and return it.

    The worker's Taskcluster credentials go in the config file rather than the
    environment, since scriptworker passes its environment on to tasks.
    """
    work_dir = root / "work"
    artifact_dir = root / "artifacts"
    config = {
        "taskcluster_root_url": os.environ["TASKCLUSTER_ROOT_URL"],
        "credentials": {
            "clientId": os.environ["TASKCLUSTER_CLIENT_ID"],
            "accessToken": os.environ["TASKCLUSTER_ACCESS_TOKEN"],
        },
        "provisioner_id": PROVISIONER_ID,
        "worker_group": PROVISIONER_ID,
        "worker_type": WORKER,
        "worker_id": os.environ["TC_WORKER_ID"],
        "work_dir": str(work_dir),
        "log_dir": str(root / "logs"),
        "artifact_dir": str(artifact_dir),
        "task_log_dir": str(artifact_dir / "public" / "logs"),
        "task_script": [
            sys.executable,
            "-m",
            "orion_decision.gha_task",
            str(work_dir),
            str(artifact_dir),
        ],
        "task_max_timeout": 3600,
        # Docker image tarballs can be several GB.
        "artifact_upload_timeout": 3600,
        # Nothing verifies these tasks' chain of trust, so don't sign it. The key
        # path must still be set, but isn't read.
        "sign_chain_of_trust": False,
        "ed25519_private_key_path": "unused",  # pragma: allowlist secret
    }
    root.mkdir(parents=True, exist_ok=True)
    path = root / "config.json"
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(descriptor, 0o600)  # in case the file already existed
    with os.fdopen(descriptor, "w") as file:
        json.dump(config, file)
    return path


class RestartingWorker:
    """Scriptworker, restarted if it fails before being asked to drain.

    Scriptworker exits on some queue errors that generic-worker survived, e.g. a
    failure to create an artifact or resolve a task after retries. That task's
    claim then expires and the queue retries it, so carry on serving the pool.
    """

    def __init__(self, args: list[str], env: dict[str, str]) -> None:
        self._args = args
        self._env = env
        self._draining = False
        self.restarts = 0
        self.process = subprocess.Popen(args, env=env)

    @property
    def returncode(self) -> int | None:
        return self.process.returncode

    def poll(self) -> int | None:
        result = self.process.poll()
        if result and not self._draining and self.restarts < MAX_WORKER_RESTARTS:
            self.restarts += 1
            LOG.warning("Scriptworker exited with status %s; restarting", result)
            self.process = subprocess.Popen(self._args, env=self._env)
            return None
        return result

    def stop_restarting(self) -> None:
        self._draining = True

    def send_signal(self, sig: int) -> None:
        self._draining = True
        self.process.send_signal(sig)

    def wait(self, timeout: float | None = None) -> int:
        return self.process.wait(timeout=timeout)

    def terminate(self) -> None:
        self._draining = True
        self.process.terminate()


def run_worker_pool(plan: dict[str, Any], timeout: float) -> None:
    """Run one pool member, and drain it on all exits."""
    config = write_scriptworker_config(Path(os.environ["RUNNER_TEMP"]) / "scriptworker")
    # Only what tasks need: no Taskcluster or raw GitHub credentials.
    passed = ("HOME", "PATH", "TMPDIR", "ORION_GITHUB_TOKEN_FILE")
    env = {name: os.environ[name] for name in passed if name in os.environ}
    worker = RestartingWorker(
        [sys.executable, "-m", "orion_decision.gha_scriptworker", str(config)], env
    )
    try:
        monitor_pool(plan, timeout=timeout, worker=worker)
    finally:
        # A crash now (e.g. from a workflow cancel's SIGINT) is final.
        worker.stop_restarting()
        if worker.poll() is None:
            worker.send_signal(signal.SIGUSR1)
        try:
            result = worker.wait(timeout=3800)
        except subprocess.TimeoutExpired:
            worker.terminate()
            worker.wait(timeout=30)
            raise RuntimeError("Scriptworker exceeded its drain deadline") from None
        if result:
            raise RuntimeError(f"Scriptworker exited with status {result}")
