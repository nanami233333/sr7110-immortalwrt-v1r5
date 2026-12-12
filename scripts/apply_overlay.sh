#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-only
# Apply ZTE SR7110 (巡天 BE5100 Pro+) userspace overlay to a target rootfs
# directory and enforce strict file permissions (zero world-writable files so
# rpcd/ucode.so never rejects LuCI scripts).
set -eu

if [ "$#" -ne 1 ] || [ ! -d "$1" ]; then
    echo "Usage: $0 <target-rootfs-dir>" >&2
    exit 1
fi

ROOT="$(CDPATH= cd -P -- "$1" && pwd -P)"
SCRIPT_DIR="$(CDPATH= cd -P -- "$(dirname -- "$0")" && pwd -P)"
REPO_DIR="$(dirname -- "$SCRIPT_DIR")"
SRC="$REPO_DIR/files"

# Reject host root, a checkout or an ancestor of this source tree before copying.
case "$ROOT/" in /|//|"$SRC/"*) echo 'Unsafe target rootfs' >&2; exit 1 ;; esac
case "$REPO_DIR/" in "$ROOT/"*) echo 'Target contains the source tree' >&2; exit 1 ;; esac
[ ! -e "$ROOT/.git" ] || { echo 'Target is a checkout' >&2; exit 1; }
# Never follow an existing target symlink out of the staging directory.
find "$SRC" -mindepth 1 -print | while IFS= read -r path; do
    rel=${path#"$SRC/"}
    [ ! -L "$ROOT/$rel" ] || { echo "Symlink at overlay destination: $rel" >&2; exit 1; }
done
[ ! -L "$ROOT/etc/rc.d" ] || { echo 'Refusing symlinked rc.d' >&2; exit 1; }
cp -a "$SRC/." "$ROOT/"
# Each image gets a fresh PSK. Never store it in the source tree or build log.
python3 - "$ROOT" <<'PY'
from pathlib import Path
import sys, secrets
root = Path(sys.argv[1]); key = secrets.token_hex(16)
for name in ('config/wireless', 'config/zte_mesh', 'uci-defaults/99-sr7110-opt-defaults', 'uci-defaults/99-z-sr7110-v1r2-defaults'):
    path = root / 'etc' / name
    text = path.read_text()
    if '__SR7110_WIFI_KEY__' not in text:
        raise SystemExit('Missing wireless key placeholder in ' + name)
    path.write_text(text.replace('__SR7110_WIFI_KEY__', key))
PY

# Enforce executable permissions on scripts/init/hotplug/uci-defaults
for rel in \
    bin/genwancfg \
    sbin/tempinfo \
    lib/netifd/proto/ppp.sh \
    usr/libexec/zx279133-wan-ports \
    usr/libexec/zte-mesh/attach \
    usr/libexec/zte-mesh/wlan-sync \
    usr/libexec/rpcd/luci.zte-mesh \
    usr/sbin/sr7110-fullcone-apply \
    usr/sbin/sr7110-status-led \
    usr/sbin/sr7110-switch-stock \
    usr/sbin/sr7110-wifi-watchdog \
    etc/board.d/99-z-sr7110-physical-ports \
    etc/uci-defaults/98-sr7110-v1r5-ports \
    etc/uci-defaults/99-sr7110-opt-defaults \
    etc/uci-defaults/99-z-sr7110-v1r2-defaults \
    etc/uci-defaults/99-z-sr7110-v1r4-wireless \
    etc/hotplug.d/iface/01-dialcheck \
    etc/hotplug.d/iface/01-mvifcreate \
    etc/hotplug.d/iface/25-sr7110-wan-subnet-guard \
    etc/hotplug.d/iface/95-sr7110-pppoe-rps \
    etc/hotplug.d/iface/97-sr7110-offload \
    etc/hotplug.d/iface/99-sr7110-openclash-wan \
    etc/init.d/done \
    etc/init.d/homebox \
    etc/init.d/sr7110-cpufreq \
    etc/init.d/sr7110-feature-guard \
    etc/init.d/sr7110-irq-balance \
    etc/init.d/sr7110-status-led \
    etc/init.d/sr7110-wifi-watchdog \
    etc/init.d/syncdial \
    etc/init.d/turboacc \
    etc/init.d/zte-mesh \
    etc/rc.local
do
    [ -f "$ROOT/$rel" ] && chmod 0755 "$ROOT/$rel"
done

# Retire the migration which assigned physical LAN1 to WAN.
rm -f "$ROOT/etc/uci-defaults/98-sr7110-ppu5-eth0-migrate"
# Ensure syncdial, sr7110-wifi-watchdog, and sr7110-status-led init are enabled
mkdir -p "$ROOT/etc/rc.d"
if [ -f "$ROOT/etc/init.d/sr7110-feature-guard" ]; then
    ln -sf "../init.d/sr7110-feature-guard" "$ROOT/etc/rc.d/S99sr7110-feature-guard"
fi
if [ -f "$ROOT/etc/init.d/syncdial" ]; then
    ln -sf "../init.d/syncdial" "$ROOT/etc/rc.d/S99syncdial"
fi
if [ -f "$ROOT/etc/init.d/sr7110-wifi-watchdog" ]; then
    ln -sf "../init.d/sr7110-wifi-watchdog" "$ROOT/etc/rc.d/S99sr7110-wifi-watchdog"
fi
if [ -f "$ROOT/etc/init.d/sr7110-status-led" ]; then
    ln -sf "../init.d/sr7110-status-led" "$ROOT/etc/rc.d/S99sr7110-status-led"
fi

# Restrict sensitive config files
for rel in \
    etc/config/wireless \
    etc/config/zte_mesh \
    etc/config/network
do
    [ -f "$ROOT/$rel" ] && chmod 0600 "$ROOT/$rel"
done

# Enforce 0644 on LuCI/rpcd/ucode/preinit assets
for rel in \
    lib/preinit/80_mount_root \
    lib/preinit/90-sr7110-qualified-wifi \
    etc/board.json \
    etc/sr7110-feature-kernel.json \
    usr/share/rpcd/ucode/sr7110_extra \
    usr/share/rpcd/ucode/sr7110_hw \
    usr/share/rpcd/ucode/sr7110_system \
    usr/share/rpcd/ucode/sr7110_wifi_adv \
    usr/share/rpcd/ucode/luci \
    usr/share/ucode/luci/controller/admin/uci.uc \
    usr/share/rpcd/acl.d/luci-app-sr7110-extra.json \
    usr/share/rpcd/acl.d/luci-app-sr7110-system.json \
    usr/share/rpcd/acl.d/luci-app-sr7110-wifi-adv.json \
    usr/share/rpcd/acl.d/luci-mod-status-index-sr7110.json \
    usr/share/rpcd/acl.d/luci-app-zte-mesh.json \
    usr/share/luci/menu.d/luci-app-sr7110-nat-iptv.json \
    usr/share/luci/menu.d/luci-app-sr7110-system.json \
    usr/share/luci/menu.d/luci-app-sr7110-wifi-adv.json \
    usr/share/luci/menu.d/luci-app-zte-mesh.json \
    usr/share/luci/menu.d/luci-mod-system.json \
    usr/share/ucitrack/luci-app-syncdial.json \
    www/luci-static/resources/view/status/include/15_sr7110_hw.js \
    www/luci-static/resources/view/status/include/29_ports.js \
    www/luci-static/resources/view/network/sr7110-nat-iptv.js \
    www/luci-static/resources/view/network/sr7110-speedtest.js \
    www/luci-static/resources/view/network/wifi-advanced.js \
    www/luci-static/resources/view/network/zte-mesh.js \
    www/luci-static/resources/view/system/switch-stock.js
do
    [ -f "$ROOT/$rel" ] && chmod 0644 "$ROOT/$rel"
done

# Only normalize files supplied by this overlay. Preserve unrelated package modes.
find "$SRC" -type f -print | while IFS= read -r path; do
    chmod go-w "$ROOT/${path#"$SRC/"}"
done

# Verify shell syntax on core scripts
for rel in \
    bin/genwancfg \
    sbin/tempinfo \
    lib/netifd/proto/ppp.sh \
    usr/libexec/zx279133-wan-ports \
    usr/sbin/sr7110-fullcone-apply \
    usr/sbin/sr7110-status-led \
    usr/sbin/sr7110-switch-stock \
    usr/sbin/sr7110-wifi-watchdog \
    lib/preinit/80_mount_root \
    lib/preinit/90-sr7110-qualified-wifi \
    etc/init.d/sr7110-feature-guard \
    etc/init.d/sr7110-irq-balance \
    etc/init.d/sr7110-status-led \
    etc/init.d/sr7110-wifi-watchdog \
    etc/board.d/99-z-sr7110-physical-ports \
    etc/uci-defaults/98-sr7110-v1r5-ports \
    etc/uci-defaults/99-sr7110-opt-defaults \
    etc/uci-defaults/99-z-sr7110-v1r2-defaults \
    etc/uci-defaults/99-z-sr7110-v1r4-wireless \
    etc/hotplug.d/iface/25-sr7110-wan-subnet-guard \
    etc/init.d/done \
    etc/init.d/homebox \
    etc/init.d/syncdial
do
    [ -f "$ROOT/$rel" ] && sh -n "$ROOT/$rel"
done

WW_COUNT="$(find "$ROOT" -type f -perm -0002 | wc -l)"
if [ "$WW_COUNT" -ne 0 ]; then
    echo "ERROR: Found $WW_COUNT world-writable files in $ROOT" >&2
    exit 1
fi

echo "SR7110 BE5100 Pro+ overlay applied and verified cleanly."
