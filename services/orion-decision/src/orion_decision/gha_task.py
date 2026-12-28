# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Scriptworker task script for Orion publication tasks.

Usage: python -m orion_decision.gha_task <work dir> <artifact dir>

Every publication task produces exactly one artifact, described by
`payload.artifact`: either inline JSON (`content`) or a file from a GitHub
Actions artifact of this repository (`githubArtifact`). This script writes it
to scriptworker's artifact directory, and scriptworker uploads it.

Every worker serving the pool runs its own revision of this script, whichever
revision submitted the task. So when changing the payload format, keep
accepting the old one until no publication run that submits it can still be
in flight.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from .gha_publish import import_artifact


def main(work_dir: Path, artifact_dir: Path) -> None:
    task = json.loads((work_dir / "task.json").read_text())
    artifact = task["payload"]["artifact"]
    path = artifact_dir / artifact["name"]
    path.parent.mkdir(parents=True, exist_ok=True)
    if "content" in artifact:
        path.write_text(json.dumps(artifact["content"], sort_keys=True) + "\n")
    else:
        source = artifact["githubArtifact"]
        import_artifact(
            str(source["id"]),
            source["repository"],
            source["filename"],
            path,
            digest=source.get("digest") or None,
        )
    print(f"Wrote {artifact['name']} ({path.stat().st_size} bytes)")


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]))
