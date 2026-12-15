"""Headless CLI for SR7110 / SR7115 One-Click Firmware Packaging, Validation & SSH Flashing."""
from __future__ import annotations

import argparse
import dataclasses
import getpass
import json
import os
from pathlib import Path
import sys
from typing import Optional

from firmware_engine import FirmwareBundle, discover_firmware_bundles, validate_bundle
from fit_packager import extract_templates_from_collect_zip, pack_sr7110_all_in_one
from ssh_flasher import FlashOptions, SR7110SSHClient
from stock_collector import CollectOptions, collect_stock_profile
from telnet_unlock import (
    ZteTelnetShell,
    default_ssh_cache_dir,
    deploy_ssh_over_telnet,
    manage_ssh_over_telnet,
    prefetch_ssh_packages,
    probe_over_telnet,
    validate_port,
    validate_rfc1918_lan_ip,
)
from zte_config_unlock import MODEL_PROFILES, decode_zte_config, extract_telnet_info, unlock_config_file


def _bundle_from_args(args: argparse.Namespace) -> FirmwareBundle:
    if getattr(args, "web_bundle", None):
        wp = Path(args.web_bundle)
        return FirmwareBundle(wp.name, "web_bundle", wp.stem, web_path=wp)
    if getattr(args, "raw", None):
        rp = Path(args.raw)
        return FirmwareBundle(rp.name, "raw45", rp.stem, raw_path=rp)
    if getattr(args, "dir", None):
        bundles = discover_firmware_bundles(Path(args.dir))
        if not bundles:
            raise ValueError(f"No valid SR7110/SR7115 bundles found in {args.dir}")
        return bundles[0]
    hp = Path(args.header)
    kp = Path(args.kernel) if getattr(args, "kernel", None) else None
    rp = Path(args.root) if getattr(args, "root", None) else None
    return FirmwareBundle("cli", "manual", hp.stem, kernel_path=kp, root_path=rp, header_path=hp)


def _connect(args: argparse.Namespace) -> SR7110SSHClient:
    cli = SR7110SSHClient(log_cb=lambda lvl, msg: print(f"[{lvl}] {msg}"))
    cli.connect(
        host=args.host,
        port=args.port,
        username=args.user,
        password=args.password,
        key_filename=args.key,
    )
    return cli


def cmd_validate(args: argparse.Namespace) -> int:
    bundle = _bundle_from_args(args)
    aes = bytes.fromhex(args.aes_key) if args.aes_key else None
    rep = validate_bundle(
        bundle,
        require_kernel=not args.no_kernel,
        require_rootfs=not args.no_root,
        aes_key=aes,
        allow_unverified_encrypted=args.allow_encrypted,
    )
    print(json.dumps(dataclasses.asdict(rep), ensure_ascii=False, indent=2, default=str))
    return 0 if rep.ok else 1


def cmd_pack(args: argparse.Namespace) -> int:
    renv = Path(args.root_envelope).read_bytes()[:0x314] if args.root_envelope else None
    kenv = None
    if args.from_collect_zip:
        tpl = extract_templates_from_collect_zip(Path(args.from_collect_zip))
        hdr = Path(args.header_template).read_bytes() if args.header_template else tpl.header_template
        pfx = Path(args.uboot_prefix).read_bytes() if args.uboot_prefix else tpl.uboot_prefix
        kenv = tpl.kernel_envelope_32b
        renv = renv or tpl.rootfs_envelope_0x314
    else:
        if not args.header_template or not args.uboot_prefix:
            raise ValueError("Provide --from-collect-zip or both --header-template and --uboot-prefix")
        hdr = Path(args.header_template).read_bytes()
        pfx = Path(args.uboot_prefix).read_bytes()

    res = pack_sr7110_all_in_one(
        tag=args.tag,
        header_template=hdr,
        uboot_prefix=pfx,
        out_dir=Path(args.out_dir),
        image_bytes=Path(args.image).read_bytes() if args.image else None,
        dtb_bytes=Path(args.dtb).read_bytes() if args.dtb else None,
        fit_bytes=Path(args.fit).read_bytes() if args.fit else None,
        kernel_part_bytes=Path(args.kernel_part).read_bytes() if args.kernel_part else None,
        squashfs_bytes=Path(args.squashfs).read_bytes() if args.squashfs else None,
        root_part_bytes=Path(args.root_part).read_bytes() if args.root_part else None,
        kernel_envelope_32b=kenv,
        rootfs_envelope_0x314=renv,
        aes_key=bytes.fromhex(args.aes_key) if args.aes_key else None,
        overwrite=args.overwrite,
    )
    print(json.dumps(res.manifest, ensure_ascii=False, indent=2))
    return 0


def cmd_probe(args: argparse.Namespace) -> int:
    cli = _connect(args)
    try:
        probe = cli.probe_device()
        print(json.dumps(dataclasses.asdict(probe), ensure_ascii=False, indent=2))
        return 0 if probe.can_flash_b or probe.os_mode in ("stock_b", "immortalwrt_b") else 1
    finally:
        cli.disconnect()


def cmd_collect(args: argparse.Namespace) -> int:
    cli = _connect(args)
    try:
        opts = CollectOptions(
            include_prefixes=not args.no_prefixes,
            include_fdt=not args.no_fdt,
            include_bootloader=args.bootloader,
            include_kernel_head=True,
            include_rootfs_envelope=not args.no_root_envelope,
            note=args.note,
        )
        res = collect_stock_profile(cli, Path(args.out_dir), opts=opts)
        if not res.success:
            print(f"ERROR: {res.error}", file=sys.stderr)
            return 1
        print(f"COLLECT_OK: {res.zip_path}")
        return 0
    finally:
        cli.disconnect()


def cmd_backup(args: argparse.Namespace) -> int:
    cli = _connect(args)
    try:
        probe = cli.probe_device()
        out = cli.backup_critical_partitions(probe, Path(args.out_dir))
        print(f"BACKUP_OK: {out}")
        return 0
    finally:
        cli.disconnect()


def cmd_flash(args: argparse.Namespace) -> int:
    bundle = _bundle_from_args(args)
    cli = _connect(args)
    try:
        probe = cli.probe_device()
        opts = FlashOptions(
            mode=args.mode,
            backup_before_flash=not args.no_backup,
            reset_plugin=args.reset_plugin,
            allow_encrypted=args.allow_encrypted,
            dry_run=args.dry_run,
            confirm_qualified=args.confirm_qualified,
            aes_key=bytes.fromhex(args.aes_key) if args.aes_key else None,
            backup_root_dir=Path(args.backup_dir),
        )
        res = cli.execute_flash(bundle, probe, opts)
        print(res.message)
        return 0 if res.success else 1
    finally:
        cli.disconnect()


def cmd_install_web_uboot(args: argparse.Namespace) -> int:
    cli = _connect(args)
    try:
        probe = cli.probe_device()
        res = cli.install_web_uboot(
            probe,
            dry_run=args.dry_run,
            prefix_path=Path(args.prefix),
            confirm_qualified=args.confirm_qualified,
            backup_root_dir=Path(args.backup_dir),
        )
        print(res.message)
        return 0 if res.success else 1
    finally:
        cli.disconnect()


def cmd_switch_slot(args: argparse.Namespace) -> int:
    cli = _connect(args)
    try:
        probe = cli.probe_device()
        if probe.os_mode == "immortalwrt_b":
            ok, msg = cli.switch_immortalwrt_to_stock(confirm_qualified=args.confirm_qualified)
        elif probe.os_mode == "stock_b":
            ok, msg = cli.switch_stock_b_to_a(confirm_qualified=args.confirm_qualified)
        else:
            ok, msg = False, f"Cannot switch slot in mode {probe.os_mode}"
        print(msg)
        return 0 if ok else 1
    finally:
        cli.disconnect()


def _telnet_credentials(args: argparse.Namespace) -> tuple[str, str, int]:
    if getattr(args, "config", None):
        cfg_bytes = Path(args.config).read_bytes()
        if cfg_bytes.lstrip().startswith(b"<"):
            info = extract_telnet_info(cfg_bytes)
        else:
            xml, _ = decode_zte_config(cfg_bytes, model=getattr(args, "model", "auto") or "auto")
            info = extract_telnet_info(xml)
        return info.username, info.password, validate_port(getattr(args, "telnet_port", None) or info.port)
    user = getattr(args, "telnet_user", None) or input("Telnet 用户名 (TS_UName): ").strip()
    pwd = getattr(args, "telnet_password", None) or os.environ.get("ZTE_TELNET_PASSWORD")
    if pwd is None:
        pwd = getpass.getpass("Telnet 密码 (TS_UPwd): ")
    return user, pwd, validate_port(getattr(args, "telnet_port", 23) or 23)


def cmd_unlock_config(args: argparse.Namespace) -> int:
    res = unlock_config_file(
        Path(args.in_file),
        Path(args.out_dir),
        model=args.model,
        key=args.key,
        iv=args.iv,
    )
    print(json.dumps({
        "profile_id": res.meta.profile_id,
        "profile_label": res.meta.profile_label,
        "output_dir": str(res.output_dir),
        "unlocked_bin": str(res.unlocked_bin),
        "telnet_port": res.telnet_after.port,
        "changes": res.changes,
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_prefetch_ssh(args: argparse.Namespace) -> int:
    cdir = Path(args.cache_dir) if args.cache_dir else default_ssh_cache_dir()
    out = prefetch_ssh_packages(cdir, log_cb=lambda lvl, msg: print(f"[{lvl}] {msg}"))
    print(f"PREFETCH_OK: {out}")
    return 0


def cmd_telnet_doctor(args: argparse.Namespace) -> int:
    host = validate_rfc1918_lan_ip(args.host)
    user, pwd, tport = _telnet_credentials(args)
    with ZteTelnetShell(host, tport, user, pwd) as shell:
        rep = probe_over_telnet(shell, host, tport)
    print(json.dumps(dataclasses.asdict(rep), ensure_ascii=False, indent=2))
    return 0


def cmd_unlock_ssh(args: argparse.Namespace) -> int:
    user, pwd, tport = _telnet_credentials(args)
    res = deploy_ssh_over_telnet(
        host=args.host,
        telnet_port=tport,
        telnet_user=user,
        telnet_password=pwd,
        ssh_port=args.ssh_port,
        mode=args.mode,
        client_dir=Path(args.out_dir),
        cache_dir=Path(args.cache_dir) if args.cache_dir else None,
        public_key_path=Path(args.public_key) if args.public_key else None,
        identity_path=Path(args.identity) if args.identity else None,
        bind_address=args.bind_address,
        log_cb=lambda lvl, msg: print(f"[{lvl}] {msg}"),
    )
    print(json.dumps({
        "success": res.success,
        "host": res.host,
        "ssh_port": res.ssh_port,
        "user": res.native_user,
        "mode": res.mode,
        "base_dir": res.base_dir,
        "identity_path": str(res.identity_path),
        "ssh_config": str(res.ssh_config_path),
        "known_hosts": str(res.known_hosts_path),
        "host_public_key": res.host_public_key,
        "verified_pty": res.verified_pty,
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_ssh_autostart(args: argparse.Namespace) -> int:
    user, pwd, tport = _telnet_credentials(args)
    action_map = {"enable": "enable-autostart", "disable": "disable-autostart", "status": "status"}
    msg = manage_ssh_over_telnet(
        action=action_map[args.action],
        host=args.host,
        telnet_port=tport,
        telnet_user=user,
        telnet_password=pwd,
        allow_untested_boot=args.allow_untested_boot,
        bind_address=args.bind_address,
    )
    print(msg)
    return 0


def cmd_uninstall_ssh(args: argparse.Namespace) -> int:
    user, pwd, tport = _telnet_credentials(args)
    msg = manage_ssh_over_telnet(
        action="uninstall",
        host=args.host,
        telnet_port=tport,
        telnet_user=user,
        telnet_password=pwd,
    )
    print(msg)
    return 0


def _add_ssh_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--host", required=True)
    p.add_argument("--port", type=int, default=22)
    p.add_argument("--user", default="root")
    p.add_argument("--password")
    p.add_argument("--key")


def _add_telnet_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--host", default="192.168.5.1")
    p.add_argument("--telnet-port", type=int, default=0, help="Override Telnet port (defaults to config or 23)")
    p.add_argument("--config", help="Unlocked config-original.xml or config.bin to read Telnet credentials")
    p.add_argument("--telnet-user", help="Telnet username (if not using --config)")
    p.add_argument("--telnet-password", help="Telnet password (or set ZTE_TELNET_PASSWORD)")
    p.add_argument("--model", choices=["auto", *MODEL_PROFILES.keys()], default="auto")


def _add_bundle_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--dir", help="Firmware directory")
    p.add_argument("--web-bundle", help="SR71WEB1 single-file .bin")
    p.add_argument("--raw", help="45 MiB raw kernel2 image")
    p.add_argument("--kernel", help="B-kernel-*.bin")
    p.add_argument("--root", help="B-root-*.bin")
    p.add_argument("--header", help="B-header-LAST-*.bin")
    p.add_argument("--aes-key", help="Optional 32-hex-char AES-128 key")
    p.add_argument("--allow-encrypted", action="store_true")


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="sr7110-flasher-cli", description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_val = sub.add_parser("validate", help="Offline validate triplet, SR71WEB1, or 45MiB raw")
    _add_bundle_args(p_val)
    p_val.add_argument("--no-kernel", action="store_true")
    p_val.add_argument("--no-root", action="store_true")
    p_val.set_defaults(func=cmd_validate)

    p_pack = sub.add_parser("pack", help="One-click package Image+DTB+SquashFS+StockCollect into release artifacts")
    p_pack.add_argument("--from-collect-zip")
    p_pack.add_argument("--header-template")
    p_pack.add_argument("--uboot-prefix")
    p_pack.add_argument("--root-envelope")
    p_pack.add_argument("--image")
    p_pack.add_argument("--dtb")
    p_pack.add_argument("--fit")
    p_pack.add_argument("--kernel-part")
    p_pack.add_argument("--squashfs")
    p_pack.add_argument("--root-part")
    p_pack.add_argument("--aes-key")
    p_pack.add_argument("--tag", default="V1R1-SR7110")
    p_pack.add_argument("--out-dir", required=True)
    p_pack.add_argument("--overwrite", action="store_true")
    p_pack.set_defaults(func=cmd_pack)

    p_probe = sub.add_parser("probe", help="Read-only SSH hardware & MTD gate probe")
    _add_ssh_args(p_probe)
    p_probe.set_defaults(func=cmd_probe)

    p_col = sub.add_parser("collect", help="Read-only stock firmware & envelope collection")
    _add_ssh_args(p_col)
    p_col.add_argument("--out-dir", default="collections")
    p_col.add_argument("--note", default="")
    p_col.add_argument("--no-prefixes", action="store_true")
    p_col.add_argument("--no-fdt", action="store_true")
    p_col.add_argument("--no-root-envelope", action="store_true")
    p_col.add_argument("--bootloader", action="store_true")
    p_col.set_defaults(func=cmd_collect)

    p_bak = sub.add_parser("backup", help="Backup tags/wifi/A-header/B-prefix/B-header")
    _add_ssh_args(p_bak)
    p_bak.add_argument("--out-dir", default="backups")
    p_bak.set_defaults(func=cmd_backup)

    p_fl = sub.add_parser("flash", help="Header-last atomic B-slot flash")
    _add_ssh_args(p_fl)
    _add_bundle_args(p_fl)
    p_fl.add_argument("--mode", choices=["full", "rootfs_only", "header_only"], default="full")
    p_fl.add_argument("--no-backup", action="store_true")
    p_fl.add_argument("--reset-plugin", action="store_true")
    p_fl.add_argument("--dry-run", action="store_true")
    p_fl.add_argument("--confirm-qualified", action="store_true")
    p_fl.add_argument("--backup-dir", default="backups")
    p_fl.set_defaults(func=cmd_flash)

    p_ub = sub.add_parser("install-web-uboot", help="Atomic Header-last Web U-Boot prefix installation")
    _add_ssh_args(p_ub)
    p_ub.add_argument("--prefix", required=True)
    p_ub.add_argument("--dry-run", action="store_true")
    p_ub.add_argument("--confirm-qualified", action="store_true")
    p_ub.add_argument("--backup-dir", default="backups")
    p_ub.set_defaults(func=cmd_install_web_uboot)

    p_sw = sub.add_parser("switch-slot", help="Switch ImmortalWrt B -> Stock A or Stock B -> A")
    _add_ssh_args(p_sw)
    p_sw.add_argument("--confirm-qualified", action="store_true")
    p_sw.set_defaults(func=cmd_switch_slot)

    p_uc = sub.add_parser("unlock-config", help="Offline unlock LAN Telnet in ZTE config.bin (SR7110/SR7115/SR7410)")
    p_uc.add_argument("--in-file", required=True, help="Exported stock config.bin")
    p_uc.add_argument("--out-dir", required=True, help="New directory to write unlocked config.bin & reports")
    p_uc.add_argument("--model", choices=["auto", *MODEL_PROFILES.keys(), "custom"], default="auto")
    p_uc.add_argument("--key", help="Custom AES Key string")
    p_uc.add_argument("--iv", help="Custom AES IV string")
    p_uc.set_defaults(func=cmd_unlock_config)

    p_pf = sub.add_parser("prefetch-ssh", help="Pre-download SHA256-pinned Entware AArch64 Dropbear SSH packages")
    p_pf.add_argument("--cache-dir")
    p_pf.set_defaults(func=cmd_prefetch_ssh)

    p_td = sub.add_parser("telnet-doctor", help="Read-only hardware & /Plugin check over Telnet")
    _add_telnet_args(p_td)
    p_td.set_defaults(func=cmd_telnet_doctor)

    p_us = sub.add_parser("unlock-ssh", help="Deploy & verify isolated Root Dropbear SSH over Telnet")
    _add_telnet_args(p_us)
    p_us.add_argument("--ssh-port", type=int, default=22)
    p_us.add_argument("--mode", choices=["ram", "plugin"], default="ram")
    p_us.add_argument("--out-dir", default="ssh-client", help="Directory for generated Ed25519 keys & ssh_config")
    p_us.add_argument("--cache-dir")
    p_us.add_argument("--public-key")
    p_us.add_argument("--identity")
    p_us.add_argument("--bind-address")
    p_us.set_defaults(func=cmd_unlock_ssh)

    p_sa = sub.add_parser("ssh-autostart", help="Manage /Plugin SSH boot hook via dlspeed_rt override")
    p_sa.add_argument("action", choices=["enable", "disable", "status"])
    _add_telnet_args(p_sa)
    p_sa.add_argument("--allow-untested-boot", action="store_true")
    p_sa.add_argument("--bind-address")
    p_sa.set_defaults(func=cmd_ssh_autostart)

    p_un = sub.add_parser("uninstall-ssh", help="Safely remove installed isolated Dropbear SSH runtime")
    _add_telnet_args(p_un)
    p_un.set_defaults(func=cmd_uninstall_ssh)

    ns = parser.parse_args(argv)
    return int(ns.func(ns))


if __name__ == "__main__":
    raise SystemExit(main())
