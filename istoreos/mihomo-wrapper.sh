#!/bin/sh
set -eu
base=/usr/lib/sr7110-mihomo
if [ ! -x "$base/core/mihomo" ]; then
  (
    flock -x 9 || exit 1
    if [ ! -x "$base/core/mihomo" ]; then
      mount -t squashfs -o loop,ro,nodev,nosuid "$base/core.sqfs" "$base/core"
    fi
  ) 9<"$base/core.sqfs"
fi
exec "$base/core/mihomo" "$@"
