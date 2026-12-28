# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Tests for the scriptworker task script of Orion publication tasks."""

from __future__ import annotations

import json
from typing import Any

from orion_decision import gha_task


def _run(tmp_path, artifact: dict[str, Any]) -> None:
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    (work_dir / "task.json").write_text(json.dumps({"payload": {"artifact": artifact}}))
    gha_task.main(work_dir, tmp_path / "artifacts")


def test_inline_content_is_written_as_sorted_json(tmp_path):
    """Write inline JSON exactly as the generic-worker tasks did."""
    _run(tmp_path, {"name": "public/orion-publication.json", "content": {"b": 1}})

    written = tmp_path / "artifacts" / "public" / "orion-publication.json"
    assert written.read_text() == '{"b": 1}\n'


def test_github_artifact_is_imported(tmp_path, monkeypatch):
    """Download the named GitHub artifact member into the artifact directory."""
    imported = []

    def fake_import(artifact_id, repository, filename, destination, digest=None):
        imported.append((artifact_id, repository, filename, destination, digest))
        destination.write_bytes(b"image bytes")

    monkeypatch.setattr(gha_task, "import_artifact", fake_import)
    artifact = {
        "name": "public/fuzzilli.tar.zst",
        "githubArtifact": {
            "id": "801",
            "repository": "MozillaSecurity/orion",
            "filename": "fuzzilli-amd64.tar.zst",
            "digest": "sha256:" + "1" * 64,
        },
    }
    _run(tmp_path, artifact)

    destination = tmp_path / "artifacts" / "public" / "fuzzilli.tar.zst"
    assert imported == [
        (
            "801",
            "MozillaSecurity/orion",
            "fuzzilli-amd64.tar.zst",
            destination,
            "sha256:" + "1" * 64,
        )
    ]
