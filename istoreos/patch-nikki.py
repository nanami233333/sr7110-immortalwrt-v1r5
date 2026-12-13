#!/usr/bin/env python3
"""Patch extracted upstream Nikki files for SR7110 30 MiB SPI-NAND JFFS2."""

from pathlib import Path
import sys


def patch_include(base: Path) -> None:
    inc = base / "etc/nikki/scripts/include.sh"
    src = inc.read_text()
    marker = "prepare_files() {\n"
    if src.count(marker) != 1:
        raise ValueError("prepare_files() marker not unique")
    inject = (
        '\tmkdir -p /tmp/nikki-run/ui "$RUN_DIR"\n'
        '\trm -rf "$RUN_DIR/downloadUI.tmp"\n'
        '\tif [ -e "$RUN_DIR/ui" ] && [ ! -L "$RUN_DIR/ui" ]; then\n'
        '\t\tcp -a "$RUN_DIR/ui/." /tmp/nikki-run/ui/ 2>/dev/null || true\n'
        '\t\trm -rf "$RUN_DIR/ui"\n'
        "\tfi\n"
        '\t[ -L "$RUN_DIR/ui" ] || ln -s /tmp/nikki-run/ui "$RUN_DIR/ui"\n'
        '\tif [ -f "$RUN_DIR/cache.db" ] && [ ! -L "$RUN_DIR/cache.db" ]; then\n'
        '\t\t[ -s /tmp/nikki-run/cache.db ] || cp -p "$RUN_DIR/cache.db" /tmp/nikki-run/cache.db 2>/dev/null || true\n'
        '\t\trm -f "$RUN_DIR/cache.db"\n'
        "\tfi\n"
        '\t[ -L "$RUN_DIR/cache.db" ] || ln -s /tmp/nikki-run/cache.db "$RUN_DIR/cache.db"\n'
    )
    inc.write_text(src.replace(marker, marker + inject, 1))


def patch_init(base: Path) -> None:
    init = base / "etc/init.d/nikki"
    src = init.read_text()

    dns_old = "yq -M -i 'del(.dns.default-nameserver) | del(.dns.proxy-server-nameserver) | del(.dns.direct-nameserver) | del(.dns.nameserver) | del(.dns.fallback) ' \"$RUN_PROFILE_PATH\""
    dns_new = "yq -M -i 'del(.dns.default-nameserver) | del(.dns.proxy-server-nameserver) | del(.dns.direct-nameserver) | del(.dns.nameserver) | del(.dns.fallback) | del(.dns.\"fallback-filter\")' \"$RUN_PROFILE_PATH\""
    if src.count(dns_old) != 1:
        raise ValueError("dns overwrite marker not found")
    src = src.replace(dns_old, dns_new, 1)

    chk = "\t# check profile\n"
    if src.count(chk) != 1:
        raise ValueError("check profile marker not found")
    src = src.replace(
        chk,
        '\tif [ -s "$RUN_PROFILE_PATH" ]; then\n'
        "\t\tyq -M -i 'del(.global-client-fingerprint)' \"$RUN_PROFILE_PATH\"\n"
        "\tfi\n" + chk,
        1,
    )

    tp = '\tif [ "$test_profile" = 1 ]; then\n\t\tlog "Profile" "Testing..."\n'
    end = "\t\tfi\n\tfi\n\t# start core\n"
    if src.count(tp) != 1:
        raise ValueError("test_profile block start not found")
    start = src.index(tp)
    stop = src.index(end, start)
    rep = (
        tp
        + "\t\tmkdir -p /var/run/nikki/test && rm -rf /var/run/nikki/test/*\n"
        + '\t\tfor _f in "$RUN_DIR"/*; do [ -e "$_f" ] || continue; [ "${_f##*/}" = "cache.db" ] && continue; ln -s "$_f" /var/run/nikki/test/; done\n'
        + "\t\tif env \\\n"
        + '\t\t\tGOMAXPROCS="$env_go_max_procs" \\\n'
        + '\t\t\tGOMEMLIMIT="$env_go_mem_limit" \\\n'
        + '\t\t\tSAFE_PATHS="$env_safe_paths" \\\n'
        + '\t\t\tDISABLE_LOOPBACK_DETECTOR="$env_disable_loopback_detector" \\\n'
        + '\t\t\tQUIC_GO_DISABLE_GSO="$env_disable_quic_go_gso" \\\n'
        + '\t\t\tQUIC_GO_DISABLE_ECN="$env_disable_quic_go_ecn" \\\n'
        + '\t\t\tSKIP_SYSTEM_IPV6_CHECK="$env_skip_system_ipv6_check" \\\n'
        + '\t\t\t$PROG -d /var/run/nikki/test -f "$RUN_PROFILE_PATH" -t >> "$CORE_LOG_PATH" 2>&1; then\n'
        + "\t\t\trm -rf /var/run/nikki/test\n"
        + '\t\t\tlog "Profile" "Test passed."\n'
        + "\t\telse\n"
        + "\t\t\trm -rf /var/run/nikki/test\n"
        + '\t\t\tlog "Profile" "Test failed."\n'
        + '\t\t\tlog "Profile" "Please check the core log to find out the problem."\n'
        + '\t\t\tlog "App" "Exit."\n'
        + "\t\t\treturn\n"
        + "\t\tfi\n"
        + "\tfi\n"
        + "\t# start core\n"
    )
    init.write_text(src[:start] + rep + src[stop + len(end) :])


def patch_config(base: Path) -> None:
    cfg = base / "etc/config/nikki"
    src = cfg.read_text()
    old = "\toption 'fake_ip_cache' '1'\n"
    new = "\toption 'fake_ip_cache' '0'\n"
    if src.count(old) != 1:
        raise ValueError("fake_ip_cache option not found")
    cfg.write_text(src.replace(old, new, 1))


def main() -> int:
    if len(sys.argv) != 2:
        raise SystemExit("Usage: patch-nikki.py <extracted-nikki-dir>")
    base = Path(sys.argv[1])
    patch_include(base)
    patch_init(base)
    patch_config(base)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
