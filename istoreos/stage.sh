#!/bin/bash
# Run inside the prepared iStoreOS checkout, before the first build.
set -euo pipefail
repo=$(dirname "$(dirname "$(realpath "$0")")")
grep -qx CONFIG_TARGET_zte_zx279133_DEVICE_zte_zxslc-sr7110=y .config
[[ ! -e files && ! -L files ]]
work=$(mktemp -d "$PWD/.sr7110.XXXXXXXX")
trap 'rm -rf "$work"' EXIT
mkdir "$work"/{all,out}
sh "$repo/scripts/apply_overlay.sh" "$work/all"
(
 cd "$work/all"
 cp -a --parents \
    etc/board.json etc/board.d/99-z-sr7110-physical-ports etc/fstools-shared-overlay \
    etc/sysctl.d/99-sr7110-opt.conf etc/uci-defaults/98-sr7110-v1r5-ports \
    etc/config/{network,wireless,firewall,turboacc,system,sr7110_speedtest} \
    etc/hotplug.d/iface/*sr7110-{wan-subnet-guard,pppoe-rps,offload} \
    etc/init.d/{sr7110-*,turboacc,homebox} etc/modules.d/50-sr7110-radio \
    etc/rc.d/S99sr7110-* lib/preinit/{80_mount_root,90-sr7110-qualified-wifi} \
    sbin/tempinfo usr/libexec/zx279133-wan-ports \
    usr/sbin/sr7110-{status-led,wifi-watchdog,switch-stock,fullcone-apply} \
    usr/lib/lua/luci/model/cbi/turboacc.lua \
    usr/share/luci/menu.d/luci-app-sr7110-{offload,system,nat-iptv}.json \
    usr/share/rpcd/acl.d/{luci-mod-status-index-sr7110,sr7110-offload,luci-app-sr7110-system,luci-app-sr7110-extra}.json \
    usr/share/rpcd/ucode/sr7110_{hw,system,extra} \
    www/luci-static/resources/view/status/include/15_sr7110_hw.js \
    www/luci-static/resources/view/system/switch-stock.js \
    www/luci-static/resources/view/network/sr7110-{nat-iptv,speedtest}.js \
    "$work/out/"
)
# Keep iStoreOS cleanup, but finalize only a validated persistent B boot.
python3 - package/base-files/files/etc/init.d/done "$work/out/etc/init.d/done" <<'PYDONE'
import sys
from pathlib import Path
src, dst = map(Path, sys.argv[1:])
text = src.read_text()
assert text.count('\tmount_root done\n') == 1
dst.write_text(text.replace('\tmount_root done\n', """	if [ -f /tmp/.sr7110-overlay-started ] && [ ! -e /proc/device-tree/chosen/zte,sr7110-ram-test ]; then
        /sbin/mount_root done || return 1
        rm -f /tmp/.sr7110-overlay-started
    fi
"""))
PYDONE
cat > "$work/out/etc/uci-defaults/99-sr7110-luci-zh" <<'ZHEOF'
#!/bin/sh
uci -q batch <<'UCI' >/dev/null
set luci.main.lang='zh_cn'
set luci.languages.zh_cn='简体中文 (Simplified Chinese)'
commit luci
UCI
exit 0
ZHEOF
cd "$work/out"
sed -i "s/option hostname 'ImmortalWrt'/option hostname 'iStoreOS'/" etc/config/system
chmod 755 etc/init.d/* etc/hotplug.d/iface/* etc/uci-defaults/* sbin/* usr/sbin/* usr/libexec/zx279133-wan-ports
chmod 644 usr/share/rpcd/ucode/sr7110_*
ln -s ../init.d/turboacc etc/rc.d/S99turboacc
! grep -rq __SR7110_WIFI_KEY__ etc/config || exit 1
cd ../..
mv -T "$work/out" files
