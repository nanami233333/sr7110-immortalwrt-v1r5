"""SR7110/SR7115 firmware validation, SR71WEB1 & 45MiB raw bundle discovery.

Supports:
  - 3-piece triplet: B-kernel-<tag>.bin + B-root-<tag>.bin + B-header-LAST-<tag>.bin
  - Single-file Web Recovery bundle: SR71WEB1 (80-byte <4s4s10I32s> header)
  - 45 MiB raw kernel2 image: B-FINAL-<tag>.raw
  - Plain FIT (512 MiB DRAM contract) and optional AES-128-ECB encrypted FIT
    when a 16-byte key is supplied via GUI/CLI or assets/profiles.json.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import re
import struct
import sys
import zlib
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

EB_SIZE = 0x20000
NAND_SIZE = 0x8000000
MTD_SLOT_SIZE = 0x2D00000
STOCK_A_PHY_BASE = 0x800000
STOCK_B_PHY_BASE = 0x3500000
OFF_PREFIX = 0
LEN_PREFIX = 0x180000
OFF_KERNEL = 0x180000
HDR_KERNEL_OFF = 0x180334
LEN_KERNEL = 0x600000
OFF_ROOTFS = 0x780000
LEN_ROOTFS_MAX = 0x2440000
OFF_HEADER = 0x2BE0000
LEN_HEADER = 0x20000
PLUGIN_PHY = 0x6200000
PLUGIN_LEN = 0x1E00000
HDR_ROOTFS_OFF = 0x780314
ROOT_ENVELOPE = 0
KERNEL_MAGIC = bytes.fromhex("33333333cccccccc88888888dddddddd")
SQUASHFS_MAGIC = b"hsqs"
WEB_FORMAT = "<4s4s10I32s"
WEB_HDR_SIZE = struct.calcsize(WEB_FORMAT)  # 80 bytes
WEB_UPLOAD_MAX = 46 * 1024 * 1024
KNOWN_PREFIX_SHA256: dict[str, str] = {
    "e68a989597ab648bc9fe7539f28c0cb4be3960823204a09b815f849d05f94d89": "原厂 ZXSLC SR7110 V1.0.0.3B7.8000 B 前缀 (CRC32=805b36c3)",
}


@dataclasses.dataclass(frozen=True)
class SlotProfile:
    id: str
    label: str
    off_kernel: int = OFF_KERNEL
    len_kernel: int = LEN_KERNEL
    off_rootfs: int = OFF_ROOTFS
    len_rootfs_max: int = LEN_ROOTFS_MAX
    hdr_rootfs_off: int = HDR_ROOTFS_OFF
    off_header: int = OFF_HEADER
    a_hdr_phy: int = 0x33E0000
    b_hdr_phy: int = 0x60E0000


STOCK_PROFILES = {model: SlotProfile(model, model) for model in ("SR7110", "SR7115")}


def load_known_profiles(extra_path: Optional[Path] = None) -> list[dict]:
    """Load stock profiles & optional AES keys from assets/profiles.json and optional user path."""
    candidates: list[Path] = []
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        candidates.append(Path(sys._MEIPASS) / "assets" / "profiles.json")
    here = Path(__file__).resolve().parent
    candidates.append(here / "assets" / "profiles.json")
    candidates.append(here / "profiles.json")
    if extra_path:
        candidates.append(extra_path)
    entries: list[dict] = []
    seen = set()
    for p in candidates:
        if p.is_file() and p.resolve() not in seen:
            seen.add(p.resolve())
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                for item in data.get("profiles", []):
                    if isinstance(item, dict):
                        entries.append(item)
            except Exception:
                pass
    return entries


def lookup_aes_key_for_prefix(prefix_crc32: int, extra_path: Optional[Path] = None) -> Optional[bytes]:
    target = f"{prefix_crc32 & 0xFFFFFFFF:08x}"
    for item in load_known_profiles(extra_path):
        pcrc = str(item.get("prefix_crc32", "")).lower().lstrip("0x").zfill(8) if item.get("prefix_crc32") else ""
        khex = str(item.get("aes_key_hex", "")).strip()
        if pcrc == target and len(khex) == 32:
            try:
                return bytes.fromhex(khex)
            except ValueError:
                pass
    return None


@dataclasses.dataclass
class HeaderInfo:
    soft_version: str
    board_magic: str
    build_date: str
    uboot_prefix_crc32: int
    kernel_len: int
    kernel_offset: int
    kernel_crc32: int
    rootfs_len: int
    rootfs_offset: int
    rootfs_crc32: int
    inner_crc32_stored: int
    inner_crc32_calc: int
    outer_crc32_stored: int
    outer_crc32_calc: int
    version_serial: int
    file_crc32: int
    file_sha256: str
    profile_id: str = ""
    profile_label: str = ""
    header_rel_off: int = 0

    @property
    def profile(self) -> Optional[SlotProfile]:
        return STOCK_PROFILES.get(self.profile_id)

    @property
    def is_valid(self) -> bool:
        return bool(
            self.profile
            and self.board_magic == f"ZXSLC {self.profile_id}"
            and self.header_rel_off == OFF_HEADER
            and self.inner_crc32_stored == self.inner_crc32_calc
            and self.outer_crc32_stored == self.outer_crc32_calc
            and 0 < self.kernel_len <= LEN_KERNEL - 0x20
            and self.kernel_offset == HDR_KERNEL_OFF
            and 0 < self.rootfs_len <= LEN_ROOTFS_MAX - ROOT_ENVELOPE
            and self.rootfs_offset == HDR_ROOTFS_OFF
        )

    @property
    def is_stock_valid(self) -> bool:
        root_part_off = self.rootfs_offset - 0x314
        return bool(
            self.profile
            and self.board_magic == f"ZXSLC {self.profile_id}"
            and self.inner_crc32_stored == self.inner_crc32_calc
            and self.outer_crc32_stored == self.outer_crc32_calc
            and 0 < self.kernel_len
            and OFF_KERNEL <= self.kernel_offset < MTD_SLOT_SIZE
            and self.kernel_offset + self.kernel_len <= MTD_SLOT_SIZE - LEN_HEADER
            and 0 < self.rootfs_len
            and self.rootfs_offset >= OFF_KERNEL + 0x314
            and root_part_off % EB_SIZE == 0
            and root_part_off + self.rootfs_len <= MTD_SLOT_SIZE - LEN_HEADER
        )


@dataclasses.dataclass
class WebBundleHeader:
    magic: bytes
    profile_crc32: int
    total_size: int
    kernel_off: int
    kernel_len: int
    root_off: int
    root_len: int
    header_off: int
    header_len: int
    flags: int
    reserved: int
    payload_sha256: bytes


@dataclasses.dataclass
class ValidationReport:
    ok: bool
    errors: list[str]
    warnings: list[str]
    header_info: Optional[HeaderInfo] = None
    kernel_size: int = 0
    kernel_crc32: int = 0
    kernel_payload_crc32: int = 0
    kernel_sha256: str = ""
    kernel_match: bool = False
    kernel_encrypted: bool = False
    rootfs_size: int = 0
    rootfs_crc32: int = 0
    rootfs_descriptor_crc32: int = 0
    rootfs_sha256: str = ""
    rootfs_match: bool = False
    header_sha256: str = ""
    header_crc32: int = 0
    raw_prefix_crc32: Optional[int] = None
    raw_prefix_sha256: Optional[str] = None


@dataclasses.dataclass
class FirmwareBundle:
    name: str
    source_kind: str  # "directory" | "web_bundle" | "raw45" | "manual"
    version_tag: str
    profile_id: str = ""
    kernel_path: Optional[Path] = None
    root_path: Optional[Path] = None
    header_path: Optional[Path] = None
    raw_path: Optional[Path] = None
    web_path: Optional[Path] = None
    manifest_path: Optional[Path] = None
    manifest_data: Optional[dict] = None
    mtime_str: str = ""

    def display_label(self) -> str:
        pfx = f"[{self.profile_id or '?'}] "
        if self.source_kind == "web_bundle" and self.web_path:
            return f"{pfx}{self.version_tag} [SR71WEB1 单文件 · {self.web_path.name}]"
        if self.source_kind == "raw45" and self.raw_path:
            return f"{pfx}{self.version_tag} [45MiB 整槽 · {self.raw_path.name}]"
        return f"[{self.profile_id or '?'}] {self.version_tag} ({self.name})"


def parse_header_bytes(hdr: bytes) -> HeaderInfo:
    if len(hdr) != LEN_HEADER:
        raise ValueError(f"Header must be exactly 0x{LEN_HEADER:x} bytes")

    def u(off: int) -> int:
        return struct.unpack_from("<I", hdr, off)[0]

    board = hdr[0x6C:0x78].decode("ascii", errors="replace")
    model = board[6:] if board in ("ZXSLC SR7110", "ZXSLC SR7115") else ""
    return HeaderInfo(
        soft_version=hdr[0x10:0x2C].split(b"\0", 1)[0].decode("ascii", errors="replace"),
        board_magic=board,
        build_date=hdr[0xA8:0xC0].split(b"\0", 1)[0].decode("ascii", errors="replace"),
        uboot_prefix_crc32=u(0x98),
        kernel_len=u(0x34),
        kernel_offset=u(0x38),
        kernel_crc32=u(0x3C),
        rootfs_len=u(0x40),
        rootfs_offset=u(0x44),
        rootfs_crc32=u(0x48),
        inner_crc32_stored=u(0xA4),
        inner_crc32_calc=zlib.crc32(hdr[:0xA4]) & 0xFFFFFFFF,
        outer_crc32_stored=u(0x1FC),
        outer_crc32_calc=zlib.crc32(hdr[:0x1FC]) & 0xFFFFFFFF,
        version_serial=u(0x1F4),
        file_crc32=zlib.crc32(hdr) & 0xFFFFFFFF,
        file_sha256=hashlib.sha256(hdr).hexdigest(),
        profile_id=model,
        profile_label=model,
        header_rel_off=u(0x30),
    )


def adapt_header_serial(hdr: bytes, a_serial: int) -> tuple[bytes, int, bool]:
    if not parse_header_bytes(hdr).is_valid:
        raise ValueError("Invalid incoming Header")
    if not 0 <= a_serial < 0xFFFFFFFF:
        raise ValueError("A serial cannot be incremented without overflow")
    serial = struct.unpack_from("<I", hdr, 0x1F4)[0]
    if serial > a_serial:
        return hdr, serial, False
    buf = bytearray(hdr)
    struct.pack_into("<I", buf, 0x1F4, a_serial + 1)
    struct.pack_into("<I", buf, 0x1FC, zlib.crc32(buf[:0x1FC]) & 0xFFFFFFFF)
    return bytes(buf), a_serial + 1, True


def parse_web_bundle_header(data: bytes) -> WebBundleHeader:
    if len(data) < WEB_HDR_SIZE or len(data) > WEB_UPLOAD_MAX:
        raise ValueError(f"SR71WEB1 size {len(data)} outside [80 .. {WEB_UPLOAD_MAX}]")
    m0, m1, pcrc, tot, ko, kl, ro, rl, ho, hl, flags, reserved, sha = struct.unpack_from(WEB_FORMAT, data, 0)
    if m0 != b"SR71" or m1 != b"WEB1":
        raise ValueError("Not an SR71WEB1 bundle")
    if flags != 1 or reserved != 0:
        raise ValueError(f"Invalid SR71WEB1 flags={flags} reserved={reserved} (Plugin must be preserved)")
    if tot != len(data):
        raise ValueError(f"SR71WEB1 total_size {tot} != actual {len(data)}")
    if ko != WEB_HDR_SIZE or kl != LEN_KERNEL or ro != ko + kl or ho != ro + rl or hl != LEN_HEADER or ho + hl != tot:
        raise ValueError("Noncanonical SR71WEB1 partition layout")
    if rl < EB_SIZE or rl > LEN_ROOTFS_MAX or (rl % EB_SIZE) != 0:
        raise ValueError(f"Invalid SR71WEB1 root length 0x{rl:x}")
    if hashlib.sha256(data[WEB_HDR_SIZE:]).digest() != sha:
        raise ValueError("SR71WEB1 payload SHA256 mismatch")
    return WebBundleHeader(m0 + m1, pcrc, tot, ko, kl, ro, rl, ho, hl, flags, reserved, sha)


def verify_plain_fit(fit: bytes) -> None:
    """Strict FDT v17 subset: inline kernel-1/fdt-1 + SHA256 hash-1."""
    if len(fit) < 40:
        raise ValueError("Truncated FIT")
    magic, total, so, ss, reserve, ver, compat, _, ns, nt = struct.unpack_from(">10I", fit)
    if (
        magic != 0xD00DFEED
        or total != len(fit)
        or ver != 17
        or compat > 17
        or so % 4
        or reserve % 8
        or reserve < 40
        or so < 40
        or ss < 40
        or so + nt > total
        or ss + ns > total
        or nt < 4
        or not (so + nt <= ss or ss + ns <= so)
    ):
        raise ValueError("Unsupported/malformed FIT header")
    p = reserve
    limit = min(so, ss)
    while p + 16 <= limit:
        addr, size = struct.unpack_from(">QQ", fit, p)
        p += 16
        if addr == size == 0:
            break
    else:
        raise ValueError("Invalid FIT reserve map")
    strings = fit[ss : ss + ns]
    stack: list[str] = []
    nodes: set[str] = set()
    props: dict[tuple[str, str], bytes] = {}
    p, end, ended = so, so + nt, False
    while p + 4 <= end:
        tok = struct.unpack_from(">I", fit, p)[0]
        p += 4
        if tok == 1:
            e = fit.find(b"\0", p, end)
            if e < 0 or len(stack) >= 32:
                raise ValueError("Malformed FIT node")
            name = fit[p:e].decode("ascii")
            if "/" in name or (not stack and (name or nodes)) or (stack and not name):
                raise ValueError("Unsupported FIT node name")
            stack.append(name)
            path = "/".join(stack)
            if path in nodes:
                raise ValueError("Duplicate FIT node")
            nodes.add(path)
            p = (e + 4) & ~3
        elif tok == 2:
            if not stack:
                raise ValueError("Unbalanced FIT nodes")
            stack.pop()
        elif tok == 3:
            if not stack or p + 8 > end:
                raise ValueError("Malformed FIT property")
            ln, no = struct.unpack_from(">II", fit, p)
            p += 8
            ne = strings.find(b"\0", no) if no < ns else -1
            if ne < 0 or p + ln > end:
                raise ValueError("Out-of-bounds FIT property")
            name = strings[no:ne].decode("ascii")
            key = ("/".join(stack), name)
            if key in props or name in ("data-position", "data-offset", "data-size"):
                raise ValueError("Duplicate/external FIT data unsupported")
            props[key] = fit[p : p + ln]
            p = (p + ln + 3) & ~3
        elif tok == 4:
            continue
        elif tok == 9:
            if stack or p != end:
                raise ValueError("Malformed FIT end")
            ended = True
            break
        else:
            raise ValueError("Unknown FIT token")
    if not ended:
        raise ValueError("Missing FIT end")
    images = {n for n in nodes if n.startswith("/images/") and n.count("/") == 2}
    if images != {"/images/kernel-1", "/images/fdt-1"}:
        raise ValueError("Only inline kernel-1 and fdt-1 FIT images are supported")
    for image in images:
        children = {n for n in nodes if n.startswith(image + "/")}
        if children != {image + "/hash-1"}:
            raise ValueError("Unsupported FIT hash/signature nodes")
        data = props.get((image, "data"))
        if (
            not data
            or props.get((image + "/hash-1", "algo")) != b"sha256\0"
            or props.get((image + "/hash-1", "value")) != hashlib.sha256(data).digest()
        ):
            raise ValueError(f"Missing/mismatched FIT SHA256: {image}")


def _decrypt_fit_if_key(payload: bytes, aes_key: Optional[bytes]) -> bytes:
    if not aes_key:
        raise ValueError("Encrypted/unknown target kernel rejected: no verified SR7110/SR7115 key")
    if len(aes_key) != 16 or (len(payload) % 16) != 0:
        raise ValueError("Encrypted FIT payload or AES-128 key length invalid")
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    dec = Cipher(algorithms.AES(aes_key), modes.ECB()).decryptor()
    plain = dec.update(payload) + dec.finalize()
    if plain[:4] != b"\xd0\x0d\xfe\xed":
        raise ValueError("AES decryption did not produce valid FIT header")
    tot = struct.unpack_from(">I", plain, 4)[0]
    if not 40 <= tot <= len(plain):
        raise ValueError("Decrypted FIT totalsize out of range")
    return plain[:tot]


def _validate_kernel_bytes(
    data: bytes,
    hi: HeaderInfo,
    aes_key: Optional[bytes] = None,
    allow_unverified_encrypted: bool = False,
):
    errors: list[str] = []
    full_crc = zlib.crc32(data) & 0xFFFFFFFF
    sha = hashlib.sha256(data).hexdigest()
    payload = data[0x20 : 0x20 + hi.kernel_len]
    crc = zlib.crc32(payload) & 0xFFFFFFFF
    if len(data) != LEN_KERNEL or not 40 <= hi.kernel_len <= 0x5FFFE0 or hi.kernel_offset != HDR_KERNEL_OFF:
        errors.append("Kernel must be a 0x600000-byte extent with payload <= 0x5fffe0 at descriptor offset 0x180334")
    if data[:16] != KERNEL_MAGIC:
        errors.append("Unsupported kernel envelope magic")
    if payload[:4] != b"\xd0\x0d\xfe\xed":
        key = aes_key or lookup_aes_key_for_prefix(hi.uboot_prefix_crc32)
        if key:
            try:
                verify_plain_fit(_decrypt_fit_if_key(payload, key))
            except (ValueError, struct.error, UnicodeError) as exc:
                errors.append(str(exc))
        elif not allow_unverified_encrypted:
            errors.append("Encrypted/unknown target kernel rejected: no verified SR7110/SR7115 key")
    else:
        try:
            verify_plain_fit(payload)
        except (ValueError, struct.error, UnicodeError) as exc:
            errors.append(str(exc))
    if crc != hi.kernel_crc32:
        errors.append("Kernel payload CRC32 differs from Header @0x3c")
    if any(b != 0xFF for b in data[0x20 + hi.kernel_len :]):
        errors.append("Kernel extent padding must be 0xFF")
    return not errors, full_crc, crc, sha, errors


def _root_bytes(data: bytes, hi: HeaderInfo):
    errors: list[str] = []
    if not data or len(data) > LEN_ROOTFS_MAX or len(data) % EB_SIZE:
        errors.append("Root part must be nonempty, eraseblock-aligned and <= 0x2440000")
    if data[ROOT_ENVELOPE : ROOT_ENVELOPE + 4] != SQUASHFS_MAGIC:
        errors.append("Root part must start with SquashFS magic hsqs")
    if not 4 <= hi.rootfs_len <= len(data) - ROOT_ENVELOPE:
        errors.append("Header root descriptor span exceeds the supplied root part")
    if any(b != 0xFF for b in data[ROOT_ENVELOPE + hi.rootfs_len :]):
        errors.append("Root extent padding must be 0xFF")
    crc = zlib.crc32(data) & 0xFFFFFFFF
    span_crc = zlib.crc32(data[ROOT_ENVELOPE : ROOT_ENVELOPE + hi.rootfs_len]) & 0xFFFFFFFF
    if span_crc != hi.rootfs_crc32:
        errors.append("Root descriptor-span CRC32 differs from Header @0x48")
    return not errors, len(data), crc, span_crc, hashlib.sha256(data).hexdigest(), errors


def validate_bundle(
    bundle: FirmwareBundle,
    require_kernel: bool = True,
    require_rootfs: bool = True,
    aes_key: Optional[bytes] = None,
    allow_unverified_encrypted: bool = False,
) -> ValidationReport:
    errors: list[str] = []
    warnings: list[str] = [
        "Live B-prefix CRC32 must match valid incoming Header @0x98 before writing"
    ]
    raw = None
    web_data = None
    web_hdr: Optional[WebBundleHeader] = None
    try:
        if bundle.source_kind == "raw45":
            if not bundle.raw_path or bundle.raw_path.stat().st_size != MTD_SLOT_SIZE:
                raise ValueError("Raw kernel2 must be exactly 45 MiB (0x2d00000); Plugin is separate")
            raw = bundle.raw_path.read_bytes()
            hdr = raw[OFF_HEADER : OFF_HEADER + LEN_HEADER]
        elif bundle.source_kind == "web_bundle":
            if not bundle.web_path or not bundle.web_path.is_file():
                raise ValueError("Missing SR71WEB1 bundle file")
            web_data = bundle.web_path.read_bytes()
            web_hdr = parse_web_bundle_header(web_data)
            hdr = web_data[web_hdr.header_off : web_hdr.header_off + web_hdr.header_len]
        elif bundle.source_kind in ("directory", "manual") and bundle.header_path:
            hdr = bundle.header_path.read_bytes()
        else:
            raise ValueError("Unsupported source or missing Header")

        hi = parse_header_bytes(hdr)
        if not hi.is_valid:
            raise ValueError("Invalid Header board/layout/inner CRC/outer CRC")
        if web_hdr and web_hdr.profile_crc32 != hi.uboot_prefix_crc32:
            raise ValueError("SR71WEB1 profile_crc32 differs from Header @0x98")

        report = ValidationReport(
            False,
            errors,
            warnings,
            header_info=hi,
            header_sha256=hi.file_sha256,
            header_crc32=hi.file_crc32,
        )
        if raw is not None:
            prefix = raw[:LEN_PREFIX]
            report.raw_prefix_crc32 = zlib.crc32(prefix) & 0xFFFFFFFF
            report.raw_prefix_sha256 = hashlib.sha256(prefix).hexdigest()
            if report.raw_prefix_crc32 != hi.uboot_prefix_crc32:
                errors.append("Raw prefix CRC32 differs from Header @0x98")

        if require_kernel:
            if raw is not None:
                data = raw[OFF_KERNEL:OFF_ROOTFS]
            elif web_data is not None and web_hdr is not None:
                data = web_data[web_hdr.kernel_off : web_hdr.kernel_off + web_hdr.kernel_len]
            else:
                data = bundle.kernel_path.read_bytes() if bundle.kernel_path else b""
            report.kernel_encrypted = len(data) >= 0x24 and data[0x20:0x24] != b"\xd0\x0d\xfe\xed"
            (
                report.kernel_match,
                report.kernel_crc32,
                report.kernel_payload_crc32,
                report.kernel_sha256,
                errs,
            ) = _validate_kernel_bytes(data, hi, aes_key=aes_key, allow_unverified_encrypted=allow_unverified_encrypted)
            report.kernel_size = len(data)
            errors.extend(errs)

        if require_rootfs:
            if raw is not None:
                data = raw[OFF_ROOTFS : OFF_ROOTFS + LEN_ROOTFS_MAX]
            elif web_data is not None and web_hdr is not None:
                data = web_data[web_hdr.root_off : web_hdr.root_off + web_hdr.root_len]
            else:
                data = bundle.root_path.read_bytes() if bundle.root_path else b""
            (
                report.rootfs_match,
                report.rootfs_size,
                report.rootfs_crc32,
                report.rootfs_descriptor_crc32,
                report.rootfs_sha256,
                errs,
            ) = _root_bytes(data, hi)
            errors.extend(errs)

        report.ok = not errors
        return report
    except (OSError, ValueError) as exc:
        return ValidationReport(False, [str(exc)], warnings)


def materialize_bundle_parts(
    bundle: FirmwareBundle,
    work_dir: Path,
    need_kernel: bool = True,
    need_rootfs: bool = True,
    progress_cb: Optional[Callable[[str], None]] = None,
    aes_key: Optional[bytes] = None,
    allow_unverified_encrypted: bool = False,
):
    report = validate_bundle(
        bundle,
        need_kernel,
        need_rootfs,
        aes_key=aes_key,
        allow_unverified_encrypted=allow_unverified_encrypted,
    )
    if not report.ok:
        raise ValueError("; ".join(report.errors))
    if bundle.source_kind in ("directory", "manual"):
        return (
            bundle.kernel_path if need_kernel else None,
            bundle.root_path if need_rootfs else None,
            bundle.header_path,
        )
    work_dir.mkdir(parents=True, exist_ok=True)
    kp, rp, hp = work_dir / "B-kernel.bin", work_dir / "B-root.bin", work_dir / "B-header-LAST.bin"
    if bundle.source_kind == "web_bundle":
        if progress_cb:
            progress_cb("Slicing SR71WEB1 single-file bundle into Kernel / RootFS / Header...")
        web_data = bundle.web_path.read_bytes()
        wh = parse_web_bundle_header(web_data)
        if need_kernel:
            kp.write_bytes(web_data[wh.kernel_off : wh.kernel_off + wh.kernel_len])
        if need_rootfs:
            rp.write_bytes(web_data[wh.root_off : wh.root_off + wh.root_len])
        hp.write_bytes(web_data[wh.header_off : wh.header_off + wh.header_len])
        return kp if need_kernel else None, rp if need_rootfs else None, hp

    if progress_cb:
        progress_cb("Extracting 45 MiB kernel2; prefix, gaps and Plugin are never written")
    raw = bundle.raw_path.read_bytes()
    if need_kernel:
        kp.write_bytes(raw[OFF_KERNEL:OFF_ROOTFS])
    if need_rootfs:
        rp.write_bytes(raw[OFF_ROOTFS : OFF_ROOTFS + LEN_ROOTFS_MAX])
    hp.write_bytes(raw[OFF_HEADER : OFF_HEADER + LEN_HEADER])
    return kp if need_kernel else None, rp if need_rootfs else None, hp


def discover_firmware_bundles(folder: Path) -> list[FirmwareBundle]:
    if not folder.is_dir():
        return []
    bundles: list[FirmwareBundle] = []
    manifests = list(folder.glob("*MANIFEST*.json"))

    def match_manifest(tag: str) -> tuple[Optional[Path], Optional[dict]]:
        for mp in manifests:
            if tag.lower() in mp.name.lower():
                try:
                    return mp, json.loads(mp.read_text(encoding="utf-8"))
                except Exception:
                    return mp, None
        return None, None

    for hp in sorted(folder.glob("B-header-LAST-*.bin")):
        try:
            hi = parse_header_bytes(hp.read_bytes())
            if not hi.is_valid:
                continue
        except (ValueError, OSError):
            continue
        tag = hp.name[len("B-header-LAST-") : -4]
        kp, rp = folder / f"B-kernel-{tag}.bin", folder / f"B-root-{tag}.bin"
        mp, md = match_manifest(tag)
        mtime_str = datetime.fromtimestamp(hp.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
        bundles.append(
            FirmwareBundle(
                hp.name,
                "directory",
                tag,
                hi.profile_id,
                kernel_path=kp if kp.is_file() else None,
                root_path=rp if rp.is_file() else None,
                header_path=hp,
                manifest_path=mp,
                manifest_data=md,
                mtime_str=mtime_str,
            )
        )

    for wp in sorted(list(folder.glob("*.web")) + list(folder.glob("*WEB*.bin"))):
        try:
            sz = wp.stat().st_size
            if sz < WEB_HDR_SIZE or sz > WEB_UPLOAD_MAX:
                continue
            with wp.open("rb") as f:
                if f.read(8) != b"SR71WEB1":
                    continue
            data = wp.read_bytes()
            wh = parse_web_bundle_header(data)
            hi = parse_header_bytes(data[wh.header_off : wh.header_off + wh.header_len])
            if not hi.is_valid:
                continue
            tag = wp.stem
            mp, md = match_manifest(tag)
            mtime_str = datetime.fromtimestamp(wp.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
            bundles.append(
                FirmwareBundle(
                    wp.name,
                    "web_bundle",
                    tag,
                    hi.profile_id,
                    web_path=wp,
                    manifest_path=mp,
                    manifest_data=md,
                    mtime_str=mtime_str,
                )
            )
        except (ValueError, OSError):
            continue

    for rp in sorted(folder.glob("B-FINAL-*.raw")):
        try:
            if rp.stat().st_size != MTD_SLOT_SIZE:
                continue
            with rp.open("rb") as f:
                f.seek(OFF_HEADER)
                hi = parse_header_bytes(f.read(LEN_HEADER))
            if hi.is_valid:
                tag = rp.name[len("B-FINAL-") : -4]
                mp, md = match_manifest(tag)
                mtime_str = datetime.fromtimestamp(rp.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
                bundles.append(
                    FirmwareBundle(
                        rp.name,
                        "raw45",
                        rp.stem,
                        hi.profile_id,
                        raw_path=rp,
                        manifest_path=mp,
                        manifest_data=md,
                        mtime_str=mtime_str,
                    )
                )
        except (ValueError, OSError):
            continue

    return bundles


def find_default_release_dir(app_dir: Path) -> Optional[Path]:
    for path in (
        app_dir / "final-release",
        app_dir.parent / "final-release",
        app_dir.parent.parent / "final-release",
        Path.cwd() / "final-release",
    ):
        if path.is_dir():
            return path
    return None
