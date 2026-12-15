"""Read-only SR7110/SR7115 qualification & firmware template capture.

100% read-only over SSH; excludes tags, wifi, usercfg, defcfg and Plugin.
Supports both modern kernels exposing /sys/class/mtd/mtdN/offset and older
ZTE stock kernels with whole-flash master aliases and contiguous partitions.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import re
import tempfile
import zipfile
import zlib
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

from firmware_engine import (
    EB_SIZE,
    KERNEL_MAGIC,
    LEN_HEADER,
    LEN_PREFIX,
    MTD_SLOT_SIZE,
    NAND_SIZE,
    OFF_HEADER,
    OFF_ROOTFS,
    PLUGIN_LEN,
    PLUGIN_PHY,
    STOCK_A_PHY_BASE,
    STOCK_B_PHY_BASE,
    parse_header_bytes,
)

CollectProgressCb = Callable[[float, str], None]


@dataclasses.dataclass
class CollectOptions:
    include_prefixes: bool = True
    include_fdt: bool = True
    include_bootloader: bool = False
    include_kernel_head: bool = True
    include_rootfs_envelope: bool = False
    note: str = ""


@dataclasses.dataclass
class CollectResult:
    success: bool
    zip_path: Optional[Path] = None
    profile: dict = dataclasses.field(default_factory=dict)
    report_md: str = ""
    error: str = ""


def parse_versionstates(text: str) -> dict[str, int]:
    result: dict[str, int] = {}
    for line in text.splitlines():
        m = re.fullmatch(r"\s*([A-Za-z0-9_]+)\s*[:=]\s*(0x[0-9a-fA-F]+|\d+)\s*", line)
        if m:
            key, val = m[1], int(m[2], 0)
            if key in result:
                # Vendor /proc/zte/verinfo/versionstates prints IsCurrentVersion once per slot section.
                if key == "IsCurrentVersion":
                    continue
                raise ValueError(f"Duplicate versionstates field: {key}")
            result[key] = val
    return result


def parse_proc_mtd(text: str) -> list[dict]:
    parts: list[dict] = []
    for line in text.splitlines():
        if not line.strip().startswith("mtd"):
            continue
        m = re.fullmatch(r'\s*(mtd\d+):\s*([0-9a-fA-F]+)\s+([0-9a-fA-F]+)\s+"([^"\n]+)"\s*', line)
        if not m:
            raise ValueError("Malformed /proc/mtd")
        if any(p["name"] == m[4] or p["dev"] == f"/dev/{m[1]}" for p in parts):
            raise ValueError("Ambiguous MTD name/number")
        parts.append(
            dict(
                dev=f"/dev/{m[1]}",
                name=m[4],
                size=int(m[2], 16),
                erasesize=int(m[3], 16),
            )
        )
    return parts


def _is_master_alias(part: dict, all_parts: list[dict]) -> bool:
    return (
        len(all_parts) > 1
        and part["size"] == NAND_SIZE
        and part["name"] not in ("kernel1", "kernel2", "Plugin", "plugin", "rootfs_data")
    )


def _is_slot_alias(part: dict, all_parts: list[dict]) -> bool:
    has_b_header = any(p["name"] == "b_header" for p in all_parts)
    if part["name"] in ("rootfs1", "rootfs2"):
        return True
    return part["name"] == "rootfs" and not has_b_header


def resolve_stock_layout(
    parts: list[dict],
    offsets: dict[str, int],
    allow_contiguous_fallback: bool = False,
) -> dict[str, dict]:
    non_masters = [p for p in parts if not _is_master_alias(p, parts) and not _is_slot_alias(p, parts)]
    masters = [p for p in parts if _is_master_alias(p, parts)]
    slot_aliases = [p for p in parts if _is_slot_alias(p, parts)]
    if len(masters) > 1:
        raise ValueError("Ambiguous whole-flash master MTD partitions")

    eff_offsets = dict(offsets)
    if allow_contiguous_fallback:
        missing = [p for p in non_masters if p["dev"] not in eff_offsets]
        if missing and len(missing) == len(non_masters):
            cursor = 0
            for p in sorted(non_masters, key=lambda x: int(x["dev"].split("mtd")[-1])):
                eff_offsets[p["dev"]] = cursor
                cursor += p["size"]
            for m in masters:
                eff_offsets[m["dev"]] = 0

    by_name = {p["name"]: p for p in parts}
    plugin_part = by_name.get("Plugin") or by_name.get("plugin") or by_name.get("rootfs_data")
    expected = {
        "kernel1": (STOCK_A_PHY_BASE, MTD_SLOT_SIZE),
        "kernel2": (STOCK_B_PHY_BASE, MTD_SLOT_SIZE),
    }
    for name, (base, size) in expected.items():
        part = by_name.get(name)
        if not part or part["size"] != size or eff_offsets.get(part["dev"]) != base:
            raise ValueError(f"Unqualified {name} physical geometry")
    if not plugin_part or plugin_part["size"] != PLUGIN_LEN or eff_offsets.get(plugin_part["dev"]) != PLUGIN_PHY:
        raise ValueError("Unqualified Plugin physical geometry")
    if "Plugin" not in by_name:
        by_name["Plugin"] = plugin_part

    for m in masters:
        if eff_offsets.get(m["dev"], 0) != 0:
            raise ValueError("Invalid whole-flash master offset")

    for alias in slot_aliases:
        astart = eff_offsets.get(alias["dev"])
        if astart is None:
            continue
        aend = astart + alias["size"]
        if astart < 0 or astart % EB_SIZE or alias["size"] <= 0 or aend > NAND_SIZE:
            raise ValueError(f"Unqualified slot alias {alias['name']} geometry")
        if alias["name"] == "rootfs1" and not (STOCK_A_PHY_BASE <= astart and aend <= STOCK_A_PHY_BASE + MTD_SLOT_SIZE):
            raise ValueError("rootfs1 alias escapes kernel1 bounds")
        if alias["name"] == "rootfs2" and not (STOCK_B_PHY_BASE <= astart and aend <= STOCK_B_PHY_BASE + MTD_SLOT_SIZE):
            raise ValueError("rootfs2 alias escapes kernel2 bounds")
        if alias["name"] == "rootfs" and not (
            (STOCK_A_PHY_BASE <= astart and aend <= STOCK_A_PHY_BASE + MTD_SLOT_SIZE)
            or (STOCK_B_PHY_BASE <= astart and aend <= STOCK_B_PHY_BASE + MTD_SLOT_SIZE)
        ):
            raise ValueError("rootfs alias escapes kernel1/kernel2 bounds")

    intervals: list[tuple[int, int]] = []
    for part in non_masters:
        start = eff_offsets.get(part["dev"])
        if (
            start is None
            or start < 0
            or start % EB_SIZE
            or not part["size"]
            or part["size"] % EB_SIZE
            or part["erasesize"] != EB_SIZE
        ):
            raise ValueError("Unknown/misaligned MTD geometry")
        intervals.append((start, start + part["size"]))
    intervals.sort()
    cursor = 0
    for start, end in intervals:
        if start != cursor or end > NAND_SIZE:
            raise ValueError("MTD gaps/overlaps or non-128MiB NAND")
        cursor = end
    if cursor != NAND_SIZE:
        raise ValueError("MTD coverage is not 128MiB")
    return by_name


def resolve_header_offsets(vs: dict[str, int]) -> tuple[int, int, str]:
    boot, phy, hdr = (vs.get(k) for k in ("curverBootStartPhyAddr", "currentverphyaddr", "curverheaderaddr"))
    if boot == STOCK_A_PHY_BASE and phy in (STOCK_A_PHY_BASE, STOCK_A_PHY_BASE + LEN_PREFIX) and hdr is not None:
        hdr_off = hdr - STOCK_A_PHY_BASE
        slot = "A"
    elif boot == STOCK_B_PHY_BASE and phy in (STOCK_B_PHY_BASE, STOCK_B_PHY_BASE + LEN_PREFIX) and hdr is not None:
        hdr_off = hdr - STOCK_B_PHY_BASE
        slot = "B"
    else:
        raise ValueError("Unknown/contradictory active slot evidence")
    if not (LEN_PREFIX < hdr_off <= OFF_HEADER) or (hdr_off % EB_SIZE) != 0:
        raise ValueError(f"Unsupported Header slot offset: 0x{hdr_off:x}")
    if "backverheaderaddr" in vs:
        want_back = (STOCK_B_PHY_BASE if slot == "A" else STOCK_A_PHY_BASE) + hdr_off
        if vs["backverheaderaddr"] != want_back:
            raise ValueError("Unknown backup Header address")
    return hdr_off, hdr_off, slot


def compute_chunk_crc32s(data: bytes, chunk_size: int = EB_SIZE) -> list[dict]:
    return [
        dict(
            offset=f"0x{off:06x}",
            length=len(data[off : off + chunk_size]),
            crc32=f"{zlib.crc32(data[off : off + chunk_size]) & 0xFFFFFFFF:08x}",
            all_ff=all(b == 0xFF for b in data[off : off + chunk_size]),
        )
        for off in range(0, len(data), chunk_size)
    ]


def build_report_markdown(profile: dict) -> str:
    ha = profile.get("header_a") or {}
    hb = profile.get("header_b") or {}
    kh = profile.get("kernel_head") or {}
    sys_i = profile.get("system") or {}
    lines = [
        "# ZTE BE5100 Pro+ (SR7110 / SR7115) 原厂系统只读采集报告",
        "",
        f"- 采集时间：`{profile.get('collected_at', '')}`",
        f"- 识别型号：`{profile.get('model', 'unknown')}`",
        f"- 软件版本：`{sys_i.get('soft_version') or ha.get('soft_version') or '(未知)'}`",
        f"- 硬件版本：`{sys_i.get('hard_version') or '(未知)'}`",
        f"- 当前运行槽：`{profile.get('active_slot', 'unknown')}`",
        f"- 备注：`{profile.get('note') or '(无)'}`",
        "",
        "## A / B 槽校验头摘要",
        "",
        f"- A 槽 Header：`board={ha.get('board_magic', '?')}`, `prefix_crc32={ha.get('uboot_prefix_crc32', 0):08x}` "
        f"(`serial={ha.get('version_serial', '?')}`, `klen=0x{ha.get('kernel_len', 0):x}`, `rlen=0x{ha.get('rootfs_len', 0):x}`)",
        f"- B 槽 Header：`board={hb.get('board_magic', '?')}`, `prefix_crc32={hb.get('uboot_prefix_crc32', 0):08x}` "
        f"(`serial={hb.get('version_serial', '?')}`, `klen=0x{hb.get('kernel_len', 0):x}`, `rlen=0x{hb.get('rootfs_len', 0):x}`)",
    ]
    sl = profile.get("stock_slot_layout") or {}
    if sl:
        lines.extend([
            "",
            "## 原厂槽位内部几何",
            "",
            f"- 槽位校验头相对偏移：`{sl.get('off_header', '')}`（A 槽物理 `{sl.get('a_header_phy', '')}` / B 槽物理 `{sl.get('b_header_phy', '')}`）",
            f"- 内核描述符偏移/长度：`{sl.get('kernel_offset_hdr', '')}` / `{sl.get('kernel_len', '')}`",
            f"- RootFS 块偏移/封装偏移/长度：`{sl.get('rootfs_nand_offset', '')}` / `{sl.get('rootfs_offset_hdr', '')}` / `{sl.get('rootfs_len', '')}` (`{sl.get('rootfs_fstype_hint', '')}`)",
        ])
    if kh:
        lines.extend([
            "",
            "## 原厂内核封装样本 (+0x180000)",
            "",
            f"- 前 16 字节：`{kh.get('first_16_hex', '')}`（ZTE 魔数匹配：`{kh.get('magic_matches_zte', False)}`）",
            f"- `+0x20` 载荷头：`{kh.get('payload_head_hex', '')}`（{'明文 FIT' if kh.get('plain_fit') else '加密/非明文载荷'}）",
        ])
    lines.extend([
        "",
        "## 原始 `/proc/mtd` 与 `versionstates`",
        "",
        "```text",
        (profile.get("mtd_text") or "").strip(),
        "```",
        "",
        "```text",
        (profile.get("versionstates") or "").strip(),
        "```",
        "",
        "## 完整结构化数据",
        "",
        "```json",
        json.dumps(profile, ensure_ascii=False, indent=2),
        "```",
        "",
    ])
    return "\n".join(lines)


def collect_stock_profile(ssh_client, out_dir: Path, opts: Optional[CollectOptions] = None, progress_cb=None) -> CollectResult:
    opts = opts or CollectOptions()
    if not ssh_client or not ssh_client.is_connected:
        return CollectResult(False, error="SSH 未连接")

    def progress(frac: float, text: str) -> None:
        if progress_cb:
            progress_cb(frac, text)

    try:
        progress(0.05, "正在读取 MTD 分区名、物理偏移与 versionstates...")
        rc, out, err = ssh_client.exec_cmd(
            "echo '===MTD==='; cat /proc/mtd; "
            "echo '===VERSTATES==='; cat /proc/zte/verinfo/versionstates; "
            "echo '===SOFTVER==='; cat /proc/zte/verinfo/softVersion 2>/dev/null; "
            "echo '===HARDVER==='; cat /proc/zte/verinfo/hardVersion 2>/dev/null; "
            "echo '===OFFSETS==='; for p in /sys/class/mtd/mtd[0-9]*; do "
            "case ${p##*/} in *ro) continue;; esac; "
            "printf '%s ' ${p##*/}; cat $p/offset 2>/dev/null || echo MISSING; done",
            timeout=30,
        )
        if rc:
            raise ValueError(f"无法采集分区布局: {err}")

        sections: dict[str, str] = {}
        key = ""
        for line in out.splitlines():
            m = re.fullmatch(r"===([A-Z]+)===", line.strip())
            if m:
                key = m[1]
                sections[key] = ""
            elif key:
                sections[key] += line + "\n"

        parts = parse_proc_mtd(sections.get("MTD", ""))
        offsets: dict[str, int] = {}
        for line in sections.get("OFFSETS", "").splitlines():
            m = re.fullmatch(r"(mtd\d+) (0x[0-9a-fA-F]+|\d+)", line.strip())
            if m:
                if f"/dev/{m[1]}" in offsets:
                    raise ValueError("Duplicate physical MTD offset")
                offsets[f"/dev/{m[1]}"] = int(m[2], 0)

        layout = resolve_stock_layout(parts, offsets, allow_contiguous_fallback=True)
        aoff, boff, active = resolve_header_offsets(parse_versionstates(sections.get("VERSTATES", "")))
        profile: dict = dict(
            collector_version="2.2-sr7110",
            collected_at=datetime.now().isoformat(),
            note=opts.note,
            active_slot=active,
            system=dict(
                soft_version=sections.get("SOFTVER", "").strip(),
                hard_version=sections.get("HARDVER", "").strip(),
            ),
            mtd_text=sections.get("MTD", "").strip(),
            mtd_partitions=parts,
            physical_offsets={k: f"0x{v:08x}" for k, v in offsets.items()},
            versionstates=sections.get("VERSTATES", ""),
            stock_slot_layout={},
            production_qualified=False,
            files={},
        )

        with tempfile.TemporaryDirectory(prefix="sr7110_collect_") as td:
            work = Path(td)
            files: list[tuple[Path, str]] = []

            def capture(dev: str, name: str, count: Optional[int], skip: int = 0, bs: int = EB_SIZE) -> bytes:
                path = work / name
                size, sha, crc = ssh_client.download_dd_stream(dev, path, bs=bs, count=count, skip=skip)
                data = path.read_bytes()
                if len(data) != size or (count is not None and size != bs * count):
                    raise ValueError(f"Short capture: {name}")
                profile["files"][name] = dict(device=dev, bytes=size, sha256=sha, crc32=f"{crc:08x}")
                files.append((path, name))
                return data

            progress(0.20, "正在读取并校验原厂 A 槽校验头...")
            ah = capture(layout["kernel1"]["dev"], "slotA-header.bin", 1, aoff // EB_SIZE)
            hi = parse_header_bytes(ah)
            if not hi.is_stock_valid:
                raise ValueError("Unqualified A Header/model/layout")
            profile["model"] = hi.profile_id
            profile["header_a"] = dataclasses.asdict(hi)
            actual_roff = max(LEN_PREFIX, hi.rootfs_offset - 0x314)
            profile["stock_slot_layout"] = dict(
                off_header=f"0x{aoff:08x}",
                a_header_phy=f"0x{STOCK_A_PHY_BASE + aoff:08x}",
                b_header_phy=f"0x{STOCK_B_PHY_BASE + boff:08x}",
                kernel_offset_hdr=f"0x{hi.kernel_offset:08x}",
                kernel_len=f"0x{hi.kernel_len:08x}",
                rootfs_nand_offset=f"0x{actual_roff:08x}",
                rootfs_offset_hdr=f"0x{hi.rootfs_offset:08x}",
                rootfs_len=f"0x{hi.rootfs_len:08x}",
                rootfs_fstype_hint="",
            )

            bh = capture(layout["kernel2"]["dev"], "slotB-header.bin", 1, boff // EB_SIZE)
            profile["header_b"] = dataclasses.asdict(parse_header_bytes(bh))

            if opts.include_prefixes:
                for slot, name in (("A", "kernel1"), ("B", "kernel2")):
                    progress(0.35 if slot == "A" else 0.50, f"正在流式读取 {slot} 槽 1.5MiB U-Boot 前缀...")
                    pdata = capture(layout[name]["dev"], f"slot{slot}-prefix.bin", LEN_PREFIX // EB_SIZE)
                    profile[f"prefix_{slot.lower()}_chunks"] = compute_chunk_crc32s(pdata, EB_SIZE)

            if opts.include_kernel_head:
                progress(0.62, "正在提取原厂内核头部样本 (128 KiB)...")
                khead = capture(layout["kernel1"]["dev"], "slotA-kernel-head.bin", 1, LEN_PREFIX // EB_SIZE)
                profile["kernel_head"] = dict(
                    first_16_hex=khead[:16].hex(),
                    payload_head_hex=khead[0x20:0x30].hex(),
                    magic_matches_zte=(khead[:16] == KERNEL_MAGIC),
                    plain_fit=(khead[0x20:0x24] == b"\xd0\x0d\xfe\xed"),
                )

            if opts.include_rootfs_envelope:
                progress(0.68, f"正在提取 +0x{actual_roff:06x} RootFS 头部样本 (0x314 封装)...")
                renv = capture(layout["kernel1"]["dev"], "slotA-rootfs-envelope.bin", 1, actual_roff // 4096, bs=4096)
                payload_sig = renv[0x314:0x318] if len(renv) >= 0x318 else b""
                if payload_sig == b"hsqs":
                    fs_hint = "squashfs"
                elif renv[:2] == b"\x85\x19":
                    fs_hint = "jffs2"
                else:
                    fs_hint = payload_sig.hex()
                profile["stock_slot_layout"]["rootfs_fstype_hint"] = fs_hint

            if opts.include_fdt:
                progress(0.74, "正在读取运行态设备树 /sys/firmware/fdt...")
                try:
                    capture("/sys/firmware/fdt", "live-fdt.dtb", None, bs=4096)
                except (OSError, RuntimeError, ValueError) as exc:
                    profile["fdt_error"] = str(exc)

            if opts.include_bootloader:
                boot = layout.get("bootloader")
                if boot:
                    capture(boot["dev"], "bootloader.bin", boot["size"] // EB_SIZE)

            progress(0.82, "正在计算受保护 A 槽 (45 MiB) SHA256...")
            a_path = work / "protected-a.bin"
            size, sha, _ = ssh_client.download_dd_stream(
                layout["kernel1"]["dev"], a_path, count=MTD_SLOT_SIZE // EB_SIZE
            )
            if size != MTD_SLOT_SIZE:
                raise ValueError("Short protected A read")
            profile["protected_a_sha256"] = sha

            report = build_report_markdown(profile)
            (work / "profile.json").write_text(json.dumps(profile, ensure_ascii=False, indent=2), encoding="utf-8")
            (work / "REPORT.md").write_text(report, encoding="utf-8")
            files += [(work / "profile.json", "profile.json"), (work / "REPORT.md", "REPORT.md")]

            out_dir.mkdir(parents=True, exist_ok=True)
            zip_path = out_dir / f"SR7110_StockCollect_{datetime.now():%Y%m%d_%H%M%S_%f}.zip"
            with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as archive:
                for path, name in files:
                    archive.write(path, name)

        progress(1.0, f"只读采集完成：{zip_path.name}")
        return CollectResult(True, zip_path=zip_path, profile=profile, report_md=report)
    except Exception as exc:
        return CollectResult(False, error=str(exc))
