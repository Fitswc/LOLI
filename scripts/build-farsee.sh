#!/usr/bin/env bash
# Ubuntu: build-essential curl patch python3 libssl-dev zlib1g-dev libsixel-dev
set -euo pipefail

root=$(cd -- "$(dirname -- "$0")/.." && pwd)
revision=a1e0207214a7bb17cfb5cb85b5eb5b0dcc7737f0
sha256=e5f4ad4dbc7926ec27e822f82811a6815ef6daf313a86a7d42e1dc0138b7860f
# Upstream's Makefile requires a path without spaces, including on WSL.
work=$(mktemp -d /tmp/loli-farsee.XXXXXXXX)
trap 'rm -rf -- "$work"' EXIT
if (( $# == 0 )); then
    curl -fsSL --max-time 90 "https://codeload.github.com/zw3rk/farsee/tar.gz/$revision" -o "$work/src.tar.gz"
else
    cp -- "$1" "$work/src.tar.gz"
fi
cd "$work"
echo "$sha256  src.tar.gz" | sha256sum --check -
tar -xzf src.tar.gz --strip-components=1
patch -p1 --batch --fuzz=0 < "$root/patches/farsee-unix.patch"
patch -p1 --batch --fuzz=0 < "$root/patches/farsee-sixel.patch"
make -j4 CC=gcc FARSEE_WITH_RDP=0 ZLIB_LIBS="-lz -lsixel" release-cli
build/release/bin/farsee --version
install -D -s build/release/bin/farsee "$root/target/farsee"
