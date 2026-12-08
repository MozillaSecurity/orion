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

#### Install rr

REVISION=7c5a08e538e7999bf996f60a8c206e122f4b8050

if is-arm64; then
  echo "[INFO] rr is currently not supported on any ARM architecture."
  exit
fi

case "${1-install}" in
  install)
    "${0%/*}/llvm.sh" auto
    apt-install-auto \
      capnproto \
      cmake \
      dpkg-dev \
      file \
      g++-multilib \
      gdb \
      git \
      libcapnp-dev \
      libzstd-dev \
      ninja-build \
      pkg-config \
      python3-pexpect \
      zlib1g-dev

    export CC=clang
    export CXX=clang++

    TMPD="$(mktemp -d -p. rr.build.XXXXXXXXXX)"
    pushd "$TMPD" >/dev/null
    git init rr
    pushd rr >/dev/null
    git remote add -t master origin https://github.com/rr-debugger/rr.git
    retry git fetch --no-tags origin "$REVISION"
    git reset --hard "$REVISION"
    PATCH="git.$(git log -1 --date=iso | grep -o '[0-9]\{4\}-[0-9]\{2\}-[0-9]\{2\}' | tr -d '-').$(git rev-parse --short HEAD)"
    sed -i "s/set(rr_VERSION_PATCH [0-9]\\+)/set(rr_VERSION_PATCH $PATCH)/" CMakeLists.txt
    popd >/dev/null
    mkdir obj
    pushd obj >/dev/null
    CC=clang CXX=clang++ cmake -G Ninja -DCMAKE_BUILD_TYPE=Release -Dstrip=TRUE -DBUILD_TESTS=False ../rr
    cmake --build .
    cpack -G DEB -D CPACK_DEBIAN_PACKAGE_SHLIBDEPS=ON
    dpkg -i dist/rr-*.deb
    popd >/dev/null
    popd >/dev/null
    rm -rf "$TMPD"
    ;;
  test)
    rr --version
    ;;
esac
