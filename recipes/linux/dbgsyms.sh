#!/usr/bin/env bash
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

set -e
set -x
set -o pipefail

# shellcheck source=recipes/linux/common.sh
source "${0%/*}/common.sh"

#### Setup the Ubuntu debug symbol server (https://wiki.ubuntu.com/DebuggingProgramCrash)

apt-install-auto \
  ca-certificates \
  curl \
  gpg \
  gpg-agent \
  lsb-release

if [[ ! -f /etc/apt/sources.list.d/ddebs.list ]]; then
  keypath="$(install-apt-key http://ddebs.ubuntu.com/dbgsym-release-key.asc)"
  cat <<-EOF >/etc/apt/sources.list.d/ddebs.list
	deb [signed-by=${keypath}] http://ddebs.ubuntu.com/ $(lsb_release -cs) main restricted universe multiverse
	deb [signed-by=${keypath}] http://ddebs.ubuntu.com/ $(lsb_release -cs)-updates main restricted universe multiverse
	deb [signed-by=${keypath}] http://ddebs.ubuntu.com/ $(lsb_release -cs)-proposed main restricted universe multiverse
	EOF

  sys-update
fi

# Install every available dbgsym matching its runtime package's version.
function sys-embed-dbgsym() {
  local arch pkg runtime version symbol versions installed=0 missing=0
  arch="$(dpkg --print-architecture)"
  for pkg in "$@"; do
    if ! runtime="$(dpkg-query -W -f='${db:Status-Status} ${Version}' "$pkg:$arch" 2>/dev/null)" || [[ $runtime != installed\ * ]]; then
      echo "ERROR: Runtime package $pkg is not installed. Check the debug-symbol package list." >&2
      missing=1
      continue
    fi

    version="${runtime#installed }"
    symbol="$pkg-dbgsym:$arch"
    if ! versions="$(apt-cache show "$symbol" 2>/dev/null | awk '$1 == "Version:" { print $2 }')" || [[ -z $versions ]]; then
      echo "ERROR: Debug-symbol package $symbol is missing from APT. Check the debug-symbol package list." >&2
      missing=1
      continue
    fi

    if ! grep -Fxq -- "$version" <<<"$versions"; then
      echo "WARNING: No matching debug symbols available for $pkg=$version." >&2
      continue
    fi

    if sys-embed "$symbol=$version"; then
      ((installed += 1))
    else
      echo "WARNING: Failed to install $symbol=$version." >&2
    fi
  done

  if ((installed == 0)); then
    echo "ERROR: No requested debug-symbol packages could be installed." >&2
    return 1
  fi
  echo "Installed matching debug symbols for $installed of $# requested packages." >&2
  return "$missing"
}
