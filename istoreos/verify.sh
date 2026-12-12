#!/bin/bash
# Check a completed build, without writing to a device.
set -euo pipefail
repo=$(dirname "$(dirname "$(realpath "$0")")")
grep -qx CONFIG_TARGET_zte_zx279133_DEVICE_zte_zxslc-sr7110=y .config
kernel=$(sed -n 's/^CONFIG_EXTERNAL_KERNEL_TREE="\(.*\)"/\1/p' .config)
for sym in ZTE_ZX279133_ETH DEBUG_FS SQUASHFS_XZ JFFS2_FS; do
    grep -Fx "CONFIG_$sym=y" "$kernel/.config"
done
for sym in NF_FLOW_TABLE NFT_FLOW_OFFLOAD PPPOE; do
    grep -Ex "CONFIG_$sym=[ym]" "$kernel/.config"
done
image="$kernel/arch/arm64/boot/Image"
test -s "$image"
test -s "$kernel/drivers/net/ethernet/zte/zx279133-offload.o"
set -- bin/targets/zte/zx279133/*sr7110*rootfs.bin
[[ $# == 1 && -s $1 ]]
root=$1
bytes=$(stat -c %s "$root")
((bytes + 0x314 <= 0x2440000)) || { echo 'B rootfs window exceeded' >&2; exit 1; }
set -- bin/targets/zte/zx279133/*.manifest
[[ $# == 1 && -s $1 ]]
for pkg in istoreos-files luci-theme-argon luci-app-store luci-compat kmod-mt7996e kmod-mt7992-23-firmware wpad-openssl firewall4 kmod-nft-offload ppp-mod-pppoe odhcp6c odhcpd-ipv6only; do
    grep -F "$pkg - " "$1" | grep "^$pkg "
done
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
staging_dir/host/bin/unsquashfs4 -quiet -d "$work/fs" "$root"
fs=$work/fs
for file in etc/init.d/sr7110-feature-guard usr/share/rpcd/ucode/sr7110_hw usr/libexec/zx279133-wan-ports \
    etc/hotplug.d/iface/97-sr7110-offload www/luci-static/resources/view/status/include/15_sr7110_hw.js; do
    cmp "$repo/files/$file" "$fs/$file"
done
grep -q 'sr7110-overlay-started' "$fs/etc/init.d/done"
grep -q 'sr7110_bdata_admit' "$fs/lib/preinit/80_mount_root"
grep -q 'platform_do_upgrade() { return 1;' "$fs/lib/upgrade/platform.sh"
grep -aqF '/.isto' "$fs/lib/libfstools.so"
test -s "$fs/etc/config/wireless"
if grep -q __SR7110_WIFI_KEY__ "$fs/etc/config/wireless"; then exit 1; fi
sha256sum "$image" "$root"
printf 'SquashFS %s bytes. Raw components only. Device packaging and board tests still required.\n' "$bytes"
