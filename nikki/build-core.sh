#!/bin/sh
set -eu
ow=${OPENWRT_DIR:?Set OPENWRT_DIR to your built ImmortalWrt checkout}
out=$PWD
archive=$(realpath "${1:?Pass the upstream release tarball}")
echo "b0f7eea3d7a526672640ac56be4bd02df012080eae5fd1e69692d83aea3e03a1  $archive" | sha256sum -c -
root=$(mktemp -d "$ow/build_dir/sr7110-nikki.XXXXXXXX")
trap 'rm -rf "$root"' EXIT
work=$(mktemp -d)
trap 'rm -rf "$root" "$work"' EXIT
cd "$work"
mkdir mcore
python3 - "$archive" <<'PY'
import hashlib, sys, tarfile, zlib
from pathlib import Path
with tarfile.open(sys.argv[1]) as release:
    apk = release.extractfile('./mihomo-meta-1.19.35.apk').read()
if not apk.startswith(b'ADBd'): raise SystemExit('Unexpected APK format')
raw = zlib.decompress(apk[4:], -15)
start = raw.index(b'\x7fELF')
core = raw[start:start+57139464]
if hashlib.sha256(core).hexdigest() != '1cf2020849ec9edac201f7f1fb62e82159e1a9412b2eee5b9e96179dee84e5c5':
    raise SystemExit('Mihomo SHA256 mismatch')
Path('mcore/mihomo').write_bytes(core)
PY
mksquashfs mcore mi.sqfs -noappend -all-root -comp xz -b 1M -no-progress -processors 6 -all-time 0 -force-file-mode 0755
install -d -m 755 "$root/usr/bin" "$root/usr/lib/sr7110-mihomo/core" "$root/usr/libexec"
install -m 644 mi.sqfs "$root/usr/lib/sr7110-mihomo/core.sqfs"
cat > "$root/usr/bin/mihomo" <<'EOF'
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
EOF
chmod 755 "$root/usr/bin/mihomo"
ln -s ../bin/mihomo "$root/usr/libexec/mihomo"
"$ow/staging_dir/host/bin/apk" mkpkg -F "$root" -I name:sr7110-mihomo-squashfs -I version:1.19.35-r1 -I arch:aarch64_cortex-a53 -I license:GPL-3.0-or-later -I 'description:Official Mihomo Meta core on read-only SquashFS for SR7110' -I 'depends:ca-bundle ip-full kmod-inet-diag kmod-tun libc !mihomo-meta !mihomo-alpha' -I 'provides:mihomo=1.19.35' --sign-key "$ow/private-key.pem" -o "$out/sr7110-mihomo-squashfs-1.19.35-r1.apk"
