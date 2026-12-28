# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Run scriptworker to serve Orion's publication tasks.

Usage: python -m orion_decision.gha_scriptworker <config file>
"""

from __future__ import annotations

from typing import Any

import aiohttp
from scriptworker import artifacts, utils, worker

# Orion's `.tar.bz2` archives (msys2, homebrew) are already compressed, but
# scriptworker would upload them with `Content-Encoding: bzip2`, so HTTP clients
# would decompress them on download (scriptworker already avoids this for
# `.tar.gz`).
ARCHIVE_TYPES = {".tar.bz2": ("application/x-tar", None)}

# aiohttp's default 300s total timeout would cut off large image uploads (up to
# ~2 GB), whatever `artifact_upload_timeout` says, since that can only shorten
# it. Time out stalled connections instead.
SESSION_TIMEOUT = aiohttp.ClientTimeout(total=None, sock_connect=60, sock_read=300)


def session(*args: Any, **kwargs: Any) -> aiohttp.ClientSession:
    kwargs.setdefault("timeout", SESSION_TIMEOUT)
    return utils.scriptworker_session(*args, **kwargs)


def main() -> None:
    artifacts._EXTENSION_TO_MIME_TYPE.update(ARCHIVE_TYPES)
    worker.scriptworker_session = session  # type: ignore[assignment]
    worker.main()


if __name__ == "__main__":
    main()
