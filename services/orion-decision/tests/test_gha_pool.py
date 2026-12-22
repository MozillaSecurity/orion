# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Exercise worker lifetime independently of publication producer failures."""

from __future__ import annotations

import json
import signal
import urllib.error
from email.message import Message
from types import SimpleNamespace

import pytest
from taskcluster.exceptions import TaskclusterFailure

from orion_decision import gha_pool, gha_publish
from orion_decision.gha_plan import job_id


@pytest.fixture
def pool_plan(monkeypatch):
    """Describe one eligible publication and its automatic GitHub identity."""
    for key, value in {
        "GITHUB_REPOSITORY": "MozillaSecurity/orion",
        "GITHUB_RUN_ID": "123",
        "GITHUB_RUN_ATTEMPT": "2",
        "GITHUB_RUN_NUMBER": "8",
        "GITHUB_TOKEN": "automatic-job-token",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(
        gha_pool,
        "_attempt_jobs",
        lambda *_args, **_kwargs: [
            {"name": f"Taskcluster worker {number}", "status": "in_progress"}
            for number in (1, 2)
        ],
    )
    return {"publish": True, "event": "push", "branch": "main", "revision": "a" * 40}


def _task(task_id, state, *, attempt="2"):
    return {
        "task": {"extra": {"orion": {"runId": "123", "runAttempt": attempt}}},
        "status": {"taskId": task_id, "state": state},
    }


def _publication_task(group, kind, key, attempt, *, state="completed", imports=None):
    task_key = f"receipt-{key}" if kind == "receipt" else key
    data = {
        "runId": "123",
        "revision": "a" * 40,
        "repository": "MozillaSecurity/orion",
        "runAttempt": str(attempt),
        "publicationKind": kind,
    }
    if kind == "receipt":
        data.update(service=key, importTaskIds=imports)
    else:
        data["artifactKey"] = key
    return {
        "task": {"taskGroupId": group, "extra": {"orion": data}},
        "status": {
            "taskId": gha_pool.artifact_task_id("123", attempt, task_key),
            "state": state,
            "runs": [{"state": state}],
        },
    }


def _successful_output(record):
    return {"result": "success", "outputs": {"task_id": record["status"]["taskId"]}}


def test_group_validation_rejects_failed_and_future_producers(pool_plan):
    group = gha_pool.artifact_task_id("123", 1, "decision")
    data = {**gha_pool.identity(pool_plan), "runAttempt": "3"}
    inherited = _publication_task(group, "import", "langfuzz-amd64", 1)
    completed = _publication_task(group, "import", "langfuzz-amd64", 2)
    failed = _publication_task(group, "import", "langfuzz-amd64", 3, state="failed")
    future = _publication_task(group, "import", "langfuzz-arm64", 4)

    class Queue:
        def listTaskGroup(self, _group, query=None):
            if query:
                return {"tasks": [failed, future]}
            return {"tasks": [inherited, completed], "continuationToken": "next"}

    tasks = gha_pool._completed_publication_tasks(group, data, Queue())
    assert set(tasks) == {inherited["status"]["taskId"], completed["status"]["taskId"]}
    # A completed Taskcluster import from a later attempt is insufficient without
    # the successful GitHub job output that identifies it.
    assert (
        gha_pool._successful_task_id(
            tasks, _successful_output(inherited), "import", "langfuzz-amd64"
        )
        == inherited["status"]["taskId"]
    )
    for result in (_successful_output(failed), {"result": "success"}):
        with pytest.raises(
            ValueError, match="No matching completed Taskcluster import"
        ):
            gha_pool._successful_task_id(tasks, result, "import", "langfuzz-amd64")


@pytest.mark.parametrize("superseded", [False, True])
def test_receipt_depends_on_actual_inherited_imports(
    pool_plan, monkeypatch, superseded
):
    """Schedule a current receipt against imports inherited from an earlier attempt."""
    from orion_decision import orion

    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "3")
    group = gha_pool.artifact_task_id("123", 1, "decision")
    plan = {
        "publish": True,
        "branch": "main",
        "event": "push",
        "revision": "a" * 40,
        "landing_order": 1750,
        "selected_jobs": [
            job_id("build", "fuzzilli", "amd64"),
            job_id("build", "fuzzilli", "arm64"),
        ],
    }
    imports = [
        _publication_task(group, "import", f"fuzzilli-{arch}", 2)
        for arch in ("amd64", "arm64")
    ]
    monkeypatch.setenv(
        "ORION_JOB_RESULTS",
        json.dumps(
            {
                job_id("index", "fuzzilli", arch): _successful_output(task)
                for arch, task in zip(("amd64", "arm64"), imports)
            }
        ),
    )

    class FakeQueue:
        def listTaskGroup(self, _group, query=None):
            return {"tasks": imports}

    queue = FakeQueue()
    monkeypatch.setattr(gha_pool.Taskcluster, "get_service", lambda _name: queue)
    monkeypatch.setattr(gha_pool, "require_workers", lambda: None)
    monkeypatch.setattr(
        gha_pool,
        "_actions_artifacts",
        lambda *_args: [
            {
                "id": 22,
                "name": "orion-published-image-digests-fuzzilli-123-1",
                "digest": "sha256:" + "a" * 64,
            }
        ],
    )
    downloaded_artifacts = []

    def download_artifact(artifact_id, *_args, **_kwargs):
        downloaded_artifacts.append(artifact_id)
        return {
            "fuzzilli": {
                "latest_published": not superseded,
                **({"superseded": True} if superseded else {}),
                "architectures": {
                    "amd64": "sha256:" + "b" * 64,
                    "arm64": "sha256:" + "c" * 64,
                },
            }
        }

    monkeypatch.setattr(
        gha_pool,
        "download_artifact_json",
        download_artifact,
    )
    submitted = {}
    monkeypatch.setattr(gha_pool, "submit_tasks", lambda tasks: submitted.update(tasks))

    class FakeService:
        name = "fuzzilli"
        archs = ("amd64", "arm64")

    class TestOnly:
        pass

    monkeypatch.setattr(orion, "Services", lambda _repo: {"fuzzilli": FakeService()})
    monkeypatch.setattr(orion, "ServiceHomebrew", type("Homebrew", (), {}))
    monkeypatch.setattr(orion, "ServiceMsys", type("Msys", (), {}))
    monkeypatch.setattr(orion, "ServiceTestOnly", TestOnly)
    monkeypatch.setattr(
        "orion_decision.git.GitRepo.from_existing", lambda _path: object()
    )

    receipt_id = gha_pool.schedule_receipt(plan, "fuzzilli", group)
    assert downloaded_artifacts == [22]
    if superseded:
        assert receipt_id is None
        assert submitted == {}
        return
    receipt = submitted[receipt_id]

    assert receipt_id == gha_pool.artifact_task_id("123", 3, "receipt-fuzzilli")
    assert receipt["dependencies"] == [
        gha_pool.artifact_task_id("123", 2, "fuzzilli-amd64"),
        gha_pool.artifact_task_id("123", 2, "fuzzilli-arm64"),
    ]
    assert receipt["extra"]["orion"]["runAttempt"] == "3"
    assert (
        receipt["extra"]["orion"]["published_images"]["fuzzilli"]["latest_published"]
        is True
    )
    assert receipt["extra"]["index"]["rank"] == gha_publish.DIRECT_INDEX_RANK
    assert receipt["routes"] == []
    assert receipt["extra"]["orion"]["indexPaths"] == [
        f"{gha_pool.SERVICE_ROUTE}.fuzzilli.main"
    ]


@pytest.mark.parametrize(
    ("superseded", "peer_failure"), [(False, False), (True, False), (True, True)]
)
def test_close_submissions_records_inherited_task_ids(
    tmp_path, pool_plan, monkeypatch, superseded, peer_failure
):
    """Keep inherited imports and receipts in the current monitor control record."""
    import json

    from orion_decision import orion

    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "3")
    group = gha_pool.artifact_task_id("123", 1, "decision")
    plan = {
        "publish": True,
        "branch": "main",
        "event": "push",
        "revision": "a" * 40,
        "landing_order": 1750,
        "selected_jobs": [
            job_id("build", "fuzzilli", "amd64"),
            job_id("build", "fuzzilli", "arm64"),
        ],
    }
    imported = {
        arch: _publication_task(group, "import", f"fuzzilli-{arch}", attempt)
        for arch, attempt in (("amd64", 1), ("arm64", 2))
    }
    import_ids = {arch: task["status"]["taskId"] for arch, task in imported.items()}
    receipt = _publication_task(group, "receipt", "fuzzilli", 2, imports=import_ids)
    receipt_id = receipt["status"]["taskId"]
    imports = [*imported.values(), receipt]
    results = {
        name: {"result": "success"}
        for name in ("plan", "publication-bootstrap", "graph-result")
    }
    results.update(
        {
            job_id("index", "fuzzilli", arch): _successful_output(task)
            for arch, task in imported.items()
        }
    )
    results[job_id("receipt", "fuzzilli")] = _successful_output(receipt)
    if superseded:
        results[job_id("receipt", "fuzzilli")]["outputs"] = {
            "receipt_status": "superseded"
        }
    if peer_failure:
        results[job_id("index", "peer", "amd64")] = {"result": "failure"}
    monkeypatch.setenv("ORION_JOB_RESULTS", json.dumps(results))

    class FakeQueue:
        def listTaskGroup(self, _group, query=None):
            return {"tasks": imports}

    monkeypatch.setattr(gha_pool.Taskcluster, "get_service", lambda _name: FakeQueue())
    monkeypatch.setattr(gha_pool, "require_workers", lambda: None)
    submitted = {}
    monkeypatch.setattr(gha_pool, "submit_tasks", lambda tasks: submitted.update(tasks))

    class FakeService:
        name = "fuzzilli"
        archs = ("amd64", "arm64")

    monkeypatch.setattr(orion, "Services", lambda _repo: {"fuzzilli": FakeService()})
    monkeypatch.setattr(orion, "ServiceTestOnly", type("TestOnly", (), {}))
    monkeypatch.setattr(
        "orion_decision.git.GitRepo.from_existing", lambda _path: object()
    )
    output = tmp_path / "control.json"

    if peer_failure:
        with pytest.raises(RuntimeError, match="index_peer_amd64"):
            gha_pool.close_submissions(plan, group, output)
    else:
        gha_pool.close_submissions(plan, group, output)
    record = json.loads(output.read_text())
    assert record["failed_jobs"] == (["index_peer_amd64"] if peer_failure else [])
    if superseded:
        assert not submitted
        assert set(record["task_ids"]) == set(import_ids.values())
        return
    marker_id = gha_pool.artifact_task_id("123", 3, "publication-marker")
    marker = submitted[marker_id]
    assert marker["extra"]["index"]["rank"] == gha_publish.DIRECT_INDEX_RANK
    assert marker["routes"] == []
    assert marker["extra"]["orion"]["indexPaths"] == [gha_pool.MARKER_ROUTE]
    assert set(record["task_ids"]) == {*import_ids.values(), receipt_id, marker_id}
    assert set(marker["dependencies"]) == {*import_ids.values(), receipt_id}


def _artifacts(monkeypatch, plan, *, control=True):
    records = [
        {
            "id": 1,
            "name": "orion-publication-group-123-2",
            "digest": "sha256:" + "a" * 64,
        }
    ]
    if control:
        records.append(
            {
                "id": 2,
                "name": "orion-publication-control-123-2",
                "digest": "sha256:" + "b" * 64,
            }
        )
    monkeypatch.setattr(gha_pool, "_token", lambda: "worker-job-token")
    monkeypatch.setattr(gha_pool, "_actions_artifacts", lambda *_args: records)
    monkeypatch.setattr(
        gha_pool,
        "download_artifact_json",
        lambda *_args, **_kwargs: {**gha_pool.identity(plan), "task_group": "g" * 22},
    )
    monkeypatch.setattr(gha_pool.time, "sleep", lambda _seconds: None)


def test_empty_queue_does_not_stop_pool_before_submissions_close(
    pool_plan, monkeypatch
):
    """Long build gaps keep workers alive even before the first import exists."""
    _artifacts(monkeypatch, pool_plan)
    producer_polls = 0
    group_polls = 0

    def jobs(*_args):
        nonlocal producer_polls
        producer_polls += 1
        return [
            {
                "name": gha_pool.CLOSE_JOB,
                "status": "completed" if producer_polls == 3 else "in_progress",
            }
        ]

    class Queue:
        def listTaskGroup(self, group, **_kwargs):
            nonlocal group_polls
            group_polls += 1
            assert producer_polls == 3
            assert group == "g" * 22
            return {"tasks": []}

    monkeypatch.setattr(gha_pool, "_attempt_jobs", jobs)

    gha_pool.monitor_pool(pool_plan, queue=Queue(), poll_interval=0)

    assert producer_polls == 3
    assert group_polls == 1


@pytest.mark.parametrize(
    "conclusion, failed_jobs, message",
    [
        ("failure", [], "closed with conclusion failure"),
        ("success", ["index_funfuzz_amd64"], "Publication producers failed"),
    ],
)
def test_workers_drain_tasks_before_reporting_submission_failure(
    pool_plan, monkeypatch, conclusion, failed_jobs, message
):
    """Workers drain healthy tasks before reporting closure or producer failures."""
    _artifacts(monkeypatch, pool_plan)
    identity = gha_pool.identity(pool_plan)
    task_id = gha_pool.artifact_task_id("123", 2, "funfuzz-amd64")

    def download(_artifact, filename, *_args, **_kwargs):
        record = {**identity, "task_group": "g" * 22}
        if filename == "publication-control.json":
            record["failed_jobs"] = failed_jobs
            record["task_ids"] = [task_id]
        return record

    monkeypatch.setattr(gha_pool, "download_artifact_json", download)
    monkeypatch.setattr(
        gha_pool,
        "_attempt_jobs",
        lambda *_args: [
            {
                "name": gha_pool.CLOSE_JOB,
                "status": "completed",
                "conclusion": conclusion,
            }
        ],
    )
    polls = 0

    class Queue:
        def listTaskGroup(self, _group, **_kwargs):
            nonlocal polls
            polls += 1
            return {"tasks": [_task(task_id, "pending" if polls == 1 else "completed")]}

    with pytest.raises(RuntimeError, match=message):
        gha_pool.monitor_pool(pool_plan, queue=Queue(), poll_interval=0)

    assert polls == 2


def test_monitor_waits_for_inherited_task_ids_from_close_control(
    pool_plan, monkeypatch
):
    """Wait for a pending prior-attempt task listed in this attempt's control."""
    _artifacts(monkeypatch, pool_plan)
    task_id = gha_pool.artifact_task_id("123", 1, "langfuzz-amd64")
    identity = gha_pool.identity(pool_plan)

    def download(_artifact, filename, *_args, **_kwargs):
        record = {**identity, "task_group": "g" * 22}
        if filename == "publication-control.json":
            record.update({"failed_jobs": [], "task_ids": [task_id]})
        return record

    monkeypatch.setattr(gha_pool, "download_artifact_json", download)
    monkeypatch.setattr(
        gha_pool,
        "_attempt_jobs",
        lambda *_args: [{"name": gha_pool.CLOSE_JOB, "status": "completed"}],
    )
    polls = 0

    class Queue:
        def listTaskGroup(self, _group, **_kwargs):
            unrelated_failure = gha_pool.artifact_task_id("123", 1, "unrelated-import")
            return {
                "tasks": [
                    {
                        "task": {
                            "taskGroupId": "g" * 22,
                            "extra": {"orion": {"runId": "123", "runAttempt": "1"}},
                        },
                        "status": {
                            "taskId": unrelated_failure,
                            "state": "failed",
                        },
                    }
                ]
            }

        def status(self, requested):
            nonlocal polls
            assert requested == task_id
            polls += 1
            state = "pending" if polls == 1 else "completed"
            return {"status": {"taskId": task_id, "state": state}}

    gha_pool.monitor_pool(pool_plan, queue=Queue(), poll_interval=0)

    assert polls == 2


def test_failed_import_does_not_stop_successful_peer(pool_plan, monkeypatch):
    """Drain every scheduled import before reporting a failure in one branch."""
    _artifacts(monkeypatch, pool_plan)
    monkeypatch.setattr(
        gha_pool,
        "_attempt_jobs",
        lambda *_args: [{"name": gha_pool.CLOSE_JOB, "status": "completed"}],
    )
    polls = 0

    class Queue:
        def listTaskGroup(self, _group, **_kwargs):
            nonlocal polls
            polls += 1
            return {
                "tasks": [
                    _task("broken", "failed"),
                    _task("healthy", "pending" if polls == 1 else "completed"),
                ]
            }

    with pytest.raises(RuntimeError, match="broken"):
        gha_pool.monitor_pool(pool_plan, queue=Queue(), poll_interval=0)

    assert polls == 2


def test_missing_control_still_drains_real_submissions(pool_plan, monkeypatch):
    """A failed final upload cannot orphan imports created by earlier producers."""
    _artifacts(monkeypatch, pool_plan, control=False)
    monkeypatch.setattr(
        gha_pool,
        "_attempt_jobs",
        lambda *_args: [{"name": gha_pool.CLOSE_JOB, "status": "completed"}],
    )
    polls = 0

    class Queue:
        def listTaskGroup(self, _group, **_kwargs):
            nonlocal polls
            polls += 1
            return {
                "tasks": [
                    _task(
                        "submitted-before-step-failed",
                        "running" if polls == 1 else "completed",
                    )
                ]
            }

    with pytest.raises(RuntimeError, match="control artifact is missing"):
        gha_pool.monitor_pool(pool_plan, queue=Queue(), poll_interval=0)

    assert polls == 2


def test_group_pagination_excludes_failed_previous_attempt():
    """Retrying a workflow shares its group without inheriting old failures."""

    class Queue:
        def listTaskGroup(self, _group, *, query):
            if not query:
                return {
                    "tasks": [_task("old", "failed", attempt="1")],
                    "continuationToken": "next",
                }
            assert query == {"continuationToken": "next"}
            return {"tasks": [_task("current", "completed")]}

    tasks = gha_pool.group_tasks("g" * 22, "123", "2", Queue())

    assert [item["status"]["taskId"] for item in tasks] == ["current"]


def test_monitor_failure_drains_worker_claiming_another_runs_task(
    pool_plan, monkeypatch, tmp_path
):
    """Ordinary monitor errors stop new claims without terminating active work."""
    signals = []
    launched = []

    class FakeWorker:
        def __init__(self, args, env):
            launched.append((args, env))

        def poll(self):
            return None

        def stop_restarting(self):
            signals.append("stop_restarting")

        def send_signal(self, sig):
            signals.append(sig)

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(gha_pool, "RestartingWorker", FakeWorker)
    monkeypatch.setattr(gha_pool, "write_scriptworker_config", lambda root: root)
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("TASKCLUSTER_ACCESS_TOKEN", "secret")
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_secret")
    monkeypatch.setenv("ORION_GITHUB_TOKEN_FILE", "/runner/token")

    def failed_monitor(*_args, **_kwargs):
        raise RuntimeError("own import failed")

    monkeypatch.setattr(gha_pool, "monitor_pool", failed_monitor)

    with pytest.raises(RuntimeError, match="own import failed"):
        gha_pool.run_worker_pool(pool_plan, 10)

    assert signals == ["stop_restarting", signal.SIGUSR1]
    ((args, env),) = launched
    assert args[1:] == [
        "-m",
        "orion_decision.gha_scriptworker",
        str(tmp_path / "scriptworker"),
    ]
    assert env["ORION_GITHUB_TOKEN_FILE"] == "/runner/token"
    assert "TASKCLUSTER_ACCESS_TOKEN" not in env
    assert "GITHUB_TOKEN" not in env


def test_worker_is_restarted_if_it_fails_before_draining(monkeypatch):
    """Restart scriptworker after a crash, a few times, but not once draining."""
    exits = iter([1, 1, 1, 1, None, 0])
    started = []

    class Process:
        returncode = None

        def __init__(self, args, env):
            started.append(args)

        def poll(self):
            self.returncode = next(exits)
            return self.returncode

        def send_signal(self, sig):
            pass

    monkeypatch.setattr(gha_pool.subprocess, "Popen", Process)
    worker = gha_pool.RestartingWorker(["scriptworker"], {})

    assert [worker.poll() for _ in range(3)] == [None, None, None]
    assert worker.restarts == gha_pool.MAX_WORKER_RESTARTS
    assert worker.poll() == 1
    assert len(started) == 1 + gha_pool.MAX_WORKER_RESTARTS

    worker = gha_pool.RestartingWorker(["scriptworker"], {})
    worker.send_signal(signal.SIGUSR1)
    assert worker.poll() is None
    assert worker.poll() == 0

    exits = iter([1])
    worker = gha_pool.RestartingWorker(["scriptworker"], {})
    worker.stop_restarting()
    assert worker.poll() == 1


def test_scriptworker_config_is_private_and_valid(monkeypatch, tmp_path):
    """Write credentials to a 0600 config that scriptworker accepts."""
    scriptworker_config = pytest.importorskip("scriptworker.config")
    monkeypatch.setenv("TASKCLUSTER_ROOT_URL", "https://tc.example.com")
    monkeypatch.setenv("TASKCLUSTER_CLIENT_ID", "project/fuzzing/ci-worker-orion-gha")
    monkeypatch.setenv("TASKCLUSTER_ACCESS_TOKEN", "secret")
    monkeypatch.setenv("TC_WORKER_ID", "gh-orion-publish-1-1-1")

    path = gha_pool.write_scriptworker_config(tmp_path / "sw")

    assert path.stat().st_mode & 0o777 == 0o600
    config, credentials = scriptworker_config.create_config(str(path))
    assert credentials == {
        "clientId": "project/fuzzing/ci-worker-orion-gha",
        "accessToken": "secret",
    }
    assert config["provisioner_id"] == "proj-fuzzing"
    assert config["worker_type"] == "orion-gha-publish"
    assert config["worker_id"] == "gh-orion-publish-1-1-1"
    assert config["sign_chain_of_trust"] is False
    assert config["task_script"][1:3] == ("-m", "orion_decision.gha_task")


@pytest.mark.parametrize("event", ["push", "schedule", "workflow_dispatch"])
def test_bootstrap_submits_same_run_root_for_every_event(pool_plan, monkeypatch, event):
    """Every publication event creates its group directly under a stable run root."""
    submitted = {}
    monkeypatch.setattr(gha_pool, "submit_tasks", lambda tasks: submitted.update(tasks))
    monkeypatch.setattr(
        gha_pool.Taskcluster,
        "get_service",
        lambda name: pytest.fail(f"bootstrap must not call Taskcluster {name} API"),
    )
    plan = {**pool_plan, "event": event}

    root_id = gha_pool.bootstrap(plan)

    expected_id = gha_pool.artifact_task_id("123", 1, "decision")
    root = submitted[expected_id]
    assert root_id == expected_id
    assert root["taskGroupId"] == expected_id
    assert root["routes"] == [f"index.{gha_pool.GROUP_ROUTE}.run.123"]
    assert root["extra"]["orion"] == {
        "repository": "MozillaSecurity/orion",
        "revision": "a" * 40,
        "event": event,
        "branch": "main",
        "runId": "123",
        "runAttempt": "1",
        "runNumber": 8,
        "root": True,
    }


def test_bootstrap_reuses_retry_root_and_rejects_changed_provenance(
    pool_plan, monkeypatch
):
    """Stable root IDs make exact retries safe and reject a changed revision."""

    class AlreadyExists(TaskclusterFailure):
        status_code = 409

    class Queue:
        def __init__(self):
            self.tasks = {}

        def createTask(self, task_id, task):
            if task_id in self.tasks:
                raise AlreadyExists("duplicate")
            self.tasks[task_id] = task

        def task(self, task_id):
            return self.tasks[task_id]

    queue = Queue()
    monkeypatch.setattr(gha_pool.Taskcluster, "get_service", lambda _name: queue)
    first_id = gha_pool.bootstrap(pool_plan)
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "3")
    retry_id = gha_pool.bootstrap(pool_plan)

    assert retry_id == first_id
    assert len(queue.tasks) == 1
    changed = {**pool_plan, "revision": "b" * 40}
    with pytest.raises(RuntimeError, match="different publication provenance"):
        gha_pool.bootstrap(changed)


@pytest.mark.parametrize("final_root_state", ["completed", "failed"])
def test_retry_waits_for_queued_shared_root_after_imports_complete(
    pool_plan, monkeypatch, final_root_state
):
    """A retry waits for its queued root but ignores a prior root's final result."""
    root_id = gha_pool.artifact_task_id("123", 1, "decision")
    _artifacts(monkeypatch, pool_plan)

    def download(_artifact, filename, *_args, **_kwargs):
        record = {**gha_pool.identity(pool_plan), "task_group": root_id}
        if filename == "publication-control.json":
            record["task_ids"] = []
        return record

    monkeypatch.setattr(gha_pool, "download_artifact_json", download)
    monkeypatch.setattr(
        gha_pool,
        "_attempt_jobs",
        lambda *_args: [{"name": gha_pool.CLOSE_JOB, "status": "completed"}],
    )
    calls = 0

    class Queue:
        def listTaskGroup(self, group, **_kwargs):
            nonlocal calls
            calls += 1
            assert group == root_id
            root_state = "pending" if calls == 1 else final_root_state
            return {
                "tasks": [
                    _task(root_id, root_state, attempt="1"),
                    _task("attempt-2-import", "completed"),
                ]
            }

    monkeypatch.setattr(
        gha_pool.Taskcluster,
        "get_service",
        lambda name: (_ for _ in ()).throw(AssertionError(name))
        if name == "index"
        else None,
    )
    gha_pool.monitor_pool(pool_plan, queue=Queue(), poll_interval=0)

    assert calls == 2


def test_missing_group_metadata_drains_deterministic_run_root(pool_plan, monkeypatch):
    """Missing Actions metadata still drains current submissions through the root."""
    monkeypatch.setattr(gha_pool, "_token", lambda: "worker-job-token")
    monkeypatch.setattr(gha_pool, "_actions_artifacts", lambda *_args: [])
    monkeypatch.setattr(
        gha_pool,
        "_attempt_jobs",
        lambda *_args: [{"name": gha_pool.CLOSE_JOB, "status": "completed"}],
    )
    root_id = gha_pool.artifact_task_id("123", 1, "decision")
    calls = 0

    class Queue:
        def listTaskGroup(self, group, **_kwargs):
            nonlocal calls
            calls += 1
            assert group == root_id
            state = "running" if calls == 1 else "completed"
            return {"tasks": [_task("attempt-2-import", state)]}

    monkeypatch.setattr(
        gha_pool.Taskcluster,
        "get_service",
        lambda name: pytest.fail(f"monitor must not call Taskcluster {name} API"),
    )
    with pytest.raises(RuntimeError, match="control artifact is missing"):
        gha_pool.monitor_pool(pool_plan, queue=Queue(), poll_interval=0)

    assert calls == 2


@pytest.mark.parametrize("problem", ["wrong-attempt", "wrong-group", "missing-task"])
def test_bad_control_drains_known_group_before_failing(pool_plan, monkeypatch, problem):
    """Invalid control metadata must not strand another active import."""
    _artifacts(monkeypatch, pool_plan)
    monkeypatch.setattr(
        gha_pool,
        "_attempt_jobs",
        lambda *_args: [{"name": gha_pool.CLOSE_JOB, "status": "completed"}],
    )

    def download(_artifact, filename, *_args, **_kwargs):
        record = {**gha_pool.identity(pool_plan), "task_group": "g" * 22}
        if filename == "publication-control.json":
            if problem == "wrong-attempt":
                record["runAttempt"] = "1"
            elif problem == "wrong-group":
                record["task_group"] = "b" * 22
            else:
                record["task_ids"] = ["m" * 22]
        return record

    class Missing(Exception):
        status_code = 404

    polls = 0

    class Queue:
        def listTaskGroup(self, group, **_kwargs):
            nonlocal polls
            polls += 1
            assert group == "g" * 22
            return {
                "tasks": [_task("healthy", "running" if polls == 1 else "completed")]
            }

        def status(self, _task_id):
            raise Missing()

    monkeypatch.setattr(gha_pool, "download_artifact_json", download)
    with pytest.raises(RuntimeError):
        gha_pool.monitor_pool(pool_plan, queue=Queue(), poll_interval=0)
    assert polls == 2


@pytest.mark.parametrize(
    "error",
    [
        urllib.error.HTTPError("https://api.github.com", 502, "busy", Message(), None),
        TimeoutError("socket read timed out"),
    ],
)
def test_github_outage_does_not_retire_worker_pool(pool_plan, monkeypatch, error):
    """Workers continue serving through temporary GitHub producer-status outages."""
    _artifacts(monkeypatch, pool_plan)
    polls = 0

    def jobs(*_args):
        nonlocal polls
        polls += 1
        if polls == 1:
            raise error
        return [
            {
                "name": gha_pool.CLOSE_JOB,
                "status": "in_progress" if polls == 2 else "completed",
            }
        ]

    monkeypatch.setattr(gha_pool, "_attempt_jobs", jobs)
    queue = SimpleNamespace(listTaskGroup=lambda *_args, **_kwargs: {"tasks": []})
    gha_pool.monitor_pool(pool_plan, queue=queue, poll_interval=0)
    assert polls == 3


@pytest.mark.parametrize(
    "states, allowed",
    [
        ([], False),
        (["in_progress"], True),
        (["completed", "completed"], False),
        (["completed", "in_progress"], True),
        (["queued", "queued"], True),
    ],
)
def test_submissions_require_this_attempts_worker_pool(
    pool_plan,
    monkeypatch,
    states,
    allowed,
):
    """Partial retries cannot submit orphan tasks; one failed member allows peers."""
    requests = []

    def jobs(repository, run_id, attempt, *, token):
        requests.append((repository, run_id, attempt, token))
        return [
            {"name": f"Taskcluster worker {number}", "status": state}
            for number, state in enumerate(states, 1)
        ]

    monkeypatch.setattr(gha_pool, "_attempt_jobs", jobs)
    if allowed:
        gha_pool.require_workers()
    else:
        with pytest.raises(RuntimeError, match="re-run all jobs"):
            gha_pool.require_workers()
    assert requests == [("MozillaSecurity/orion", "123", "2", "automatic-job-token")]


def test_attempt_jobs_uses_small_pages_and_collects_all_jobs(monkeypatch):
    """Fetch all attempt jobs in smaller GitHub pages that avoid large responses."""
    requests = []

    def github_json(url, *, token):
        requests.append((url, token))
        page = int(url.rsplit("page=", 1)[1])
        if page == 1:
            return {"jobs": [{"id": number} for number in range(20)]}
        return {"jobs": [{"id": 20}]}

    monkeypatch.setattr(gha_pool, "_github_json", github_json)

    jobs = gha_pool._attempt_jobs("MozillaSecurity/orion", "123", "2", token="t")

    assert [job["id"] for job in jobs] == list(range(21))
    assert requests == [
        (
            "https://api.github.com/repos/MozillaSecurity/orion/actions/runs/123"
            "/attempts/2/jobs?per_page=20&page=1",
            "t",
        ),
        (
            "https://api.github.com/repos/MozillaSecurity/orion/actions/runs/123"
            "/attempts/2/jobs?per_page=20&page=2",
            "t",
        ),
    ]


@pytest.mark.parametrize(
    "error",
    [
        urllib.error.HTTPError("https://api.github.com", 502, "busy", Message(), None),
        urllib.error.HTTPError("https://api.github.com", 503, "busy", Message(), None),
        urllib.error.HTTPError("https://api.github.com", 429, "busy", Message(), None),
        urllib.error.URLError("connection reset"),
        TimeoutError("socket read timed out"),
    ],
)
def test_worker_pool_check_retries_transient_github_errors(
    pool_plan, monkeypatch, error
):
    """Transient API failures during submission validation recover before failing."""
    calls = 0

    def jobs(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise error
        return [
            {"name": f"Taskcluster worker {number}", "status": "in_progress"}
            for number in (1, 2)
        ]

    monkeypatch.setattr(gha_pool, "_attempt_jobs", jobs)
    monkeypatch.setattr(gha_pool.time, "sleep", lambda _seconds: None)

    gha_pool.require_workers()

    assert calls == 2


@pytest.mark.parametrize(
    "header, value",
    [("Retry-After", "1"), ("X-RateLimit-Remaining", "0")],
)
def test_worker_pool_check_retries_rate_limited_forbidden_response(
    pool_plan, monkeypatch, header, value
):
    """A rate-limited GitHub 403 is temporary even though ordinary 403s are not."""
    calls = 0
    headers = Message()
    headers[header] = value

    def jobs(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise urllib.error.HTTPError(
                "https://api.github.com", 403, "rate limited", headers, None
            )
        return [
            {"name": f"Taskcluster worker {number}", "status": "in_progress"}
            for number in (1, 2)
        ]

    monkeypatch.setattr(gha_pool, "_attempt_jobs", jobs)
    monkeypatch.setattr(gha_pool.time, "sleep", lambda _seconds: None)

    gha_pool.require_workers()

    assert calls == 2


def test_worker_pool_check_bounds_transient_github_retries(pool_plan, monkeypatch):
    """Persistent GitHub errors eventually stop submission validation attempts."""
    now = 0
    calls = 0

    def monotonic():
        return now

    def sleep(seconds):
        nonlocal now
        now += seconds

    def jobs(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        raise urllib.error.HTTPError(
            "https://api.github.com", 502, "busy", Message(), None
        )

    monkeypatch.setattr(gha_pool, "_attempt_jobs", jobs)
    monkeypatch.setattr(gha_pool.time, "monotonic", monotonic)
    monkeypatch.setattr(gha_pool.time, "sleep", sleep)

    with pytest.raises(TimeoutError, match="GitHub API unavailable"):
        gha_pool.require_workers()

    assert calls == 5
    assert now == gha_pool.REQUIRE_WORKERS_RETRY_TIMEOUT


@pytest.mark.parametrize("status", [401, 403])
def test_worker_pool_check_does_not_retry_permanent_github_errors(
    pool_plan, monkeypatch, status
):
    """Authentication and other permanent API failures fail without waiting."""
    calls = 0

    def jobs(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        raise urllib.error.HTTPError(
            "https://api.github.com", status, "forbidden", Message(), None
        )

    monkeypatch.setattr(gha_pool, "_attempt_jobs", jobs)
    monkeypatch.setattr(
        gha_pool.time, "sleep", lambda _seconds: pytest.fail("unexpected retry wait")
    )

    with pytest.raises(urllib.error.HTTPError):
        gha_pool.require_workers()

    assert calls == 1
