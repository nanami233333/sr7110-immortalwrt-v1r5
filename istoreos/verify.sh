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
set -- build_dir/target-*/linux-zte_zx279133
[[ $# == 1 && -d $1 ]]
build=$1
cmp "$image" "$build/zte_zxslc-sr7110.Image"
dtb=$build/image-sr7110-persistent-bdata.dtb
test -s "$dtb"
# OpenWrt removes System.map during the final kernel pass.
symbols=$(staging_dir/toolchain-*/bin/*-linux-musl-nm "$build/vmlinux.debug")
for sym in zx279133_flow_offload_init zx279133_flows_show zx279133_flow_ports_show; do
    grep -E " [Tt] $sym$" <<< "$symbols"
done
test -s "$kernel/drivers/net/ethernet/zte/zx279133-offload.o"
set -- bin/targets/zte/zx279133/*sr7110*rootfs.bin
[[ $# == 1 && -s $1 ]]
root=$1
bytes=$(stat -c %s "$root")
((bytes + 0x314 <= 0x2440000)) || { echo 'B rootfs window exceeded' >&2; exit 1; }
set -- bin/targets/zte/zx279133/*.manifest
[[ $# == 1 && -s $1 ]]
manifest=$1
for pkg in istoreos-files luci-theme-argon luci-app-store luci-compat kmod-mt7996e kmod-mt7992-23-firmware wpad-openssl firewall4 kmod-nft-offload ppp-mod-pppoe odhcp6c odhcpd-ipv6only; do
    grep -F "$pkg - " "$1" | grep "^$pkg "
done
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
staging_dir/host/bin/unsquashfs4 -quiet -d "$work/fs" "$root" etc lib usr www
fs=$work/fs
for file in etc/init.d/istore etc/config/istore etc/config/turboacc usr/lib/lua/luci/model/cbi/turboacc.lua \
    usr/share/luci/menu.d/luci-app-sr7110-offload.json usr/share/rpcd/acl.d/sr7110-offload.json; do
    test -s "$fs/$file" || { echo "Missing $file" >&2; exit 1; }
done
for part in rom_patch dsp wa wm; do
    test -s "$fs/lib/firmware/mediatek/mt7996/mt7992_${part}_23.bin"
done
release=$(cat "$kernel/include/config/kernel.release")
for mod in nf_flow_table nft_flow_offload pppoe mt7996e; do
    grep -aqF "vermagic=$release " "$fs/lib/modules/$release/$mod.ko" || { echo "Missing module $mod" >&2; exit 1; }
done
for service in sr7110-feature-guard turboacc; do
    test -x "$fs/etc/rc.d/S99$service"
done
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
sha256sum "$image" "$dtb" "$root"
printf 'SquashFS %s bytes. Raw components only. Device packaging and board tests still required.\n' "$bytes"
if [[ -n ${COMPONENT_DIR:-} ]]; then
    umask 077
    mkdir -- "$COMPONENT_DIR"
    out=$(realpath "$COMPONENT_DIR")
    cp "$image" "$dtb" "$root" "$manifest" "$out/"
    cd "$out"
    echo 'SR7110 iStoreOS offline test only. NOT FLASHABLE. Private wireless credentials inside. Do not distribute.' > README.txt
    python3 "$repo/scripts/mkfit_lzma.py" --image Image --dtb "${dtb##*/}" --out offline.itb
    python3 "$repo/scripts/validate_fit.py" --fit offline.itb --image Image --bypass-policy absent > validation.json
    sha256sum Image *.dtb *.bin *.manifest offline.itb validation.json README.txt > SHA256SUMS
    sha256sum -c SHA256SUMS
fi
