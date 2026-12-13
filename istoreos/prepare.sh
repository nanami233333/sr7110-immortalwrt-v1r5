#!/bin/bash
# Run in a dedicated, freshly cloned iStoreOS tree with feeds installed.
set -euo pipefail
here=$(dirname "$(realpath "$0")")
base=$(realpath "$1")
kernel=$(realpath "$2")
z=target/linux/zte
sub=$z/zx279133
[[ -d feeds/store && -f include/kernel.mk && ! -e $z && ! -e files && ! -e .config ]]
[[ -s $kernel/drivers/net/ethernet/zte/zx279133-offload.c && ! -e $kernel/.config ]]
[[ $(make -s -C "$kernel" kernelversion) == 6.18.38 ]]
patch --batch -d "$kernel" -p1 < "$here/linux-6.18.38.patch"
mkdir -p "$sub" "$z"/{image,dts,base-files/lib/upgrade}
cp "$base"/target/linux/generic/{config,kernel}-6.18 target/linux/generic/
sed -e 's/ cpiogz usb/ cpiogz/' -e '/SR1010/d' -e 's/RAM-boot images/components/' "$base/$z/Makefile" > "$z/Makefile"
sed 's/initramfs FIT images/components/' "$base/$sub/target.mk" > "$sub/target.mk"
cp -r "$base/$sub/firmware" "$sub/"
for f in mcode_mtk7992 mcode_intel; do test -s "$sub/firmware/zte/zx279133/$f.bin"; done
sed "s|^CONFIG_EXTRA_FIRMWARE_DIR=.*|CONFIG_EXTRA_FIRMWARE_DIR=\"$PWD/$sub/firmware\"|" "$base/$sub/config-6.18" > "$sub/config-6.18"
cp "$here/image.mk" "$z/image/Makefile"
cp "$here/../dts/sr7110-persistent-bdata.dts" "$z/dts/"
cat > "$z/base-files/lib/upgrade/platform.sh" <<'GUARD'
platform_check_image() { echo 'SR7110 requires device-specific A/B packaging' >&2; return 1; }
platform_do_upgrade() { return 1; }
GUARD
rm -f package/base-files/files/usr/sbin/mount_root
for _rst in package/base-files/files/sbin/factoryreset package/base-files/files/sbin/firstboot; do
    cat > "$_rst" <<'GUARD'
#!/bin/sh
echo 'SR7110 shares SPI-NAND rootfs_data with stock; block-dd factoryreset is disabled' >&2
exit 1
GUARD
    chmod 755 "$_rst"
done
cp "$base"/package/kernel/linux/modules/{crypto,lib}.mk package/kernel/linux/modules/
git apply "$here/symvers.patch"
cp "$here"/500-*.patch package/kernel/mac80211/patches/build/
cp "$here/../wireless/patches/100-sr7110-mt7992-eeprom.patch" package/kernel/mt76/patches/0900-sr7110-eeprom.patch
mkdir -p package/sr7110-nikki
cp "$here/sr7110-nikki.mk" package/sr7110-nikki/Makefile
cp "$here/patch-nikki.py" package/sr7110-nikki/patch-nikki.py
cp "$here/mihomo-wrapper.sh" package/sr7110-nikki/mihomo-wrapper.sh
# Same upstream fstools revision, different overlay subdirectory from V1R5.
for tree in "$base" .; do
    grep -qx 'PKG_SOURCE_VERSION:=16718b6e3c0fc7db7be6ae5848db0eae88ac8a8b' "$tree/package/system/fstools/Makefile"
done
for num in 100-fstools 200 201 202 203 204 205; do
    cp "$base/package/system/fstools/patches/$num"-*.patch package/system/fstools/patches/
done
sed -i 's/\.owrt/.isto/g' package/system/fstools/patches/20[0-5]-*.patch
# The shared overlay patch links block-mount against libfstools.
sed -i '/DEPENDS:=+ubox .* +blkid$/s/$/ +fstools/' package/system/fstools/Makefile
cp "$here/profile" .config
printf 'CONFIG_EXTERNAL_KERNEL_TREE="%s"\n' "$kernel" >>.config
for broken in luci-app-weechat gst1-plugins-base dmapd gnunet gnunet-fuse gst1-libav gst1-plugins-bad gst1-plugins-good gst1-plugins-ugly libdmapsharing libextractor grilo-plugins lcdgrilo luci-app-baidupcs-web prosody; do
    ./scripts/feeds uninstall "$broken" >/dev/null 2>&1 || true
done
make defconfig
for pkg in istoreos-files luci-theme-argon luci-app-store firewall4 kmod-nft-offload kmod-mt7996e kmod-mt7992-23-firmware iwinfo iperf3 wpad-openssl ppp-mod-pppoe odhcp6c odhcpd-ipv6only yq sr7110-mihomo-squashfs nikki luci-app-nikki luci-i18n-nikki-zh-cn; do grep -Fx "CONFIG_PACKAGE_$pkg=y" .config; done
grep -Fx CONFIG_USE_APK=y .config
grep -Fx CONFIG_TARGET_zte_zx279133_DEVICE_zte_zxslc-sr7110=y .config
