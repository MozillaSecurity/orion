== Orion Decision ==

Orion Decision loads the repository's service graph, plans affected work, and runs
the GitHub Actions plan, build, and Taskcluster publication commands. The checked-in
`.github/workflows/orion.yml` is generated from tracked service definitions, Dockerfiles,
service inputs, and recipes. Regenerate it with:

```sh
cd services/orion-decision
tox -e gha-workflow
```

The pre-commit hook rewrites the generated workflow. CI checks that the committed
workflow matches the service graph. Protect `main` with the required status check
**Orion workflow result**.

GitHub Actions runs pull requests, pushes to `main`, a Monday 05:00 UTC expiry
check, and manual runs. Manual runs accept comma-separated service names in
`force_services`. Pull requests build and test the head commit without publication
credentials. Main-branch publication pushes Docker architecture images and a combined
`latest` manifest. It also imports per-architecture Docker archives and native archives
into FXCI's Taskcluster artifact and index routes. A failed-job-only rerun can reuse
the newest live build artifact for the same service and architecture from an earlier
attempt of that run. Retrying a failed Taskcluster import creates a new import task
with the current attempt and the retained build artifact's ID and digest. Successful
architecture imports can carry forward from earlier attempts. Service receipts and
the baseline marker depend on the exact tasks reported by successful publication jobs.
Expired or missing build artifacts require rerunning the relevant build job. A retry
that submits new Taskcluster tasks needs at least one active worker in its own attempt.

Publication follows the first-parent order of commits on `main`, then the GitHub
workflow run number and attempt for builds of the same commit. Docker stages each
architecture under a run-specific tag. A per-service promotion job checks the
existing Docker `latest` index before updating it with those immutable digests.
A newer run that skips or fails the service's builds leaves its previous `latest`
available. A promotion superseded by an already-published newer image succeeds
without issuing a Docker publication receipt or advancing the complete-run baseline.

Each FXCI archive route advances when its own import succeeds. GitHub Actions
waits for the Taskcluster artifacts, then serializes index updates for each archive
and service receipt. Both the `main` routes and revision-specific routes use the
same ordering. The complete-service receipt depends on all architecture imports
and, for Docker services, successful promotion. Successful FXCI archive imports
remain available when a peer build, import, or Docker promotion fails.

At cutover, let publication jobs from the previous workflow finish before enabling
this workflow. Avoid rerunning the previous workflow afterward. The FXCI routes
retain their names and use a higher rank than the previous automatic index routes.
The publisher compares full revision and workflow order while holding the lock. Docker
promotion reads the existing run ID and attempt annotations and looks up the
revision and run number in GitHub when an older manifest lacks those fields. Keep
`main` history append-only so its first-parent commit positions remain stable.

Windows 2025 runners use their preinstalled MSYS2 `bsdtar` only to extract the
downloaded bootstrap archive; native builds then use that downloaded MSYS2 runtime.

Configure the `dockerhub` GitHub environment with variable `DOCKERHUB_USERNAME` and
secret `DOCKERHUB_TOKEN`.

Set the repository variable `ORION_TASKCLUSTER_ROOT_URL` to
`https://firefox-ci-tc.services.mozilla.com`. The planner and dependency preparation
use this public endpoint for publication baselines, expiry checks, and unchanged
service archives. This Orion-specific variable does not change the Taskcluster
environment used by recipes or by the services themselves.

Create the `fxci` GitHub environment with variable `TASKCLUSTER_ROOT_URL` set to
`https://firefox-ci-tc.services.mozilla.com` and these secrets:

| Secret | FXCI client |
| --- | --- |
| `TASKCLUSTER_CI_WORKER_ORION_GHA_ACCESS_TOKEN` | `project/fuzzing/ci-worker-orion-gha` |
| `TASKCLUSTER_GH_ORION_PUBLISHER_ACCESS_TOKEN` | `project/fuzzing/gh-orion-publisher` |

These must be credentials issued by FXCI, rather than the existing Community TC
credentials. The worker client needs the matching FXCI worker identity and pool roles:

```text
assume:worker-id:proj-fuzzing/gh-orion-publish-*
assume:worker-pool:proj-fuzzing/orion-gha-publish
```

The publisher client creates tasks for scheduler `fuzzing` and queue
`proj-fuzzing/orion-gha-publish`. Task creation uses the default project
`none`, which the deployment's anonymous role authorizes. No explicit project
creation scope is needed. The client needs:

```text
queue:create-task:highest:proj-fuzzing/orion-gha-publish
queue:scheduler-id:fuzzing
queue:route:index.project.fuzzing.orion.*
index:insert-task:project.fuzzing.orion.*
```

The highest-priority creation scope also authorizes lower-priority imports. Tasks
delegate no additional scopes; resolution, reclaim, and artifact uploads use the
claimed task's credentials. The worker identity/pool roles must exist or be covered
by FXCI's matching role patterns.

GHA creates a root task directly for every eligible push, scheduled run, or manual
run. All imports and publication receipts share its task group. A retry reuses the
same root, while import IDs identify the individual attempt. No Taskcluster GitHub
integration or `.taskcluster.yml` decision is needed. The two GHA-hosted workers
serve this FXCI queue until submissions close and all submitted tasks settle.

Each worker job runs [scriptworker](https://github.com/mozilla-releng/scriptworker)
(the `publish` extra of this package). Every publication task produces exactly one
artifact, described by `payload.artifact`: inline JSON (`content`), or a file from
one of this repository's Actions artifacts (`githubArtifact`). Scriptworker claims
each task and runs `orion_decision.gha_task`, which writes that artifact; scriptworker
then uploads it and the task log, and resolves the task. Chain of Trust signing is
off, since nothing verifies these tasks.

The workflow's `GITHUB_TOKEN` has Actions artifact read access and contents read
access. The worker job writes that token to a mode-0600 file for import tasks, and
keeps the raw credential, and its Taskcluster credentials, out of the tasks'
environment. Import task metadata binds the repository, revision, workflow run,
current attempt, and exact source artifact.

Disable the old external Taskcluster Orion expiry cron hook when enabling this
workflow; otherwise both schedulers may rebuild expiring environments. The legacy
hook is external deployment configuration and is not changed by this repository.
Disable Orion's old Community TC GitHub integration when applying this cutover;
GHA now submits the complete FXCI publication graph directly.
