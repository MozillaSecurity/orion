#!/usr/bin/env bash
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
# supports-test

set -e
set -x
set -o pipefail

# shellcheck source=recipes/linux/common.sh
source "${0%/*}/common.sh"

case "${1-install}" in
  install)
    # Keep the compiler, linker, and SwiftPM dependencies through cleanup.
    sys-embed \
      binutils \
      binutils-gold \
      ca-certificates \
      git \
      libc6-dev \
      libcurl4t64 \
      libgcc-15-dev \
      libncurses6 \
      libsqlite3-0 \
      libstdc++-15-dev \
      libxml2-16 \
      zlib1g

    # Swiftly checks the full Ubuntu toolchain package list, including LLDB.
    apt-install-auto \
      curl \
      gnupg2 \
      libcurl4-openssl-dev \
      libedit2 \
      libncurses-dev \
      libpython3-dev \
      libxml2-dev \
      libz3-dev \
      pkg-config \
      python3-lldb \
      tzdata \
      unzip \
      zip \
      zlib1g-dev

    staging="$(mktemp -d)"
    trap 'rm -rf -- "$staging"' EXIT
    retry-curl "https://download.swift.org/swiftly/linux/swiftly-$(uname -m).tar.gz" | tar -xz -C "$staging"
    install -o ubuntu -g ubuntu -m 0755 "$staging/swiftly" /home/ubuntu/swiftly

    runuser -u ubuntu -- bash -ex <<'EOF'
cd "$HOME"
./swiftly init --skip-install --quiet-shell-followup -y
source "$HOME/.local/share/swiftly/env.sh"
swiftly install -y --use 6.4.2
EOF
    ;;
  test-setup)
    id -u ubuntu >/dev/null 2>&1 || useradd -m -s /bin/bash ubuntu
    ;;
  test)
    runuser -u ubuntu -- bash -exo pipefail <<'EOF'
source "$HOME/.local/share/swiftly/env.sh"
swift --version
swiftc --version

test_dir="$(mktemp -d)"
trap 'rm -rf -- "$test_dir"' EXIT
printf '%s\n' 'import Foundation' 'print(ProcessInfo.processInfo.processIdentifier)' |
  swiftc -o "$test_dir/smoke" -
"$test_dir/smoke"
EOF
    ;;
esac
