# -*- coding: utf-8 -*-
"""Standalone SR7110 / SR7115 FIT Builder, 512 MiB DRAM Validator & All-in-One Packager.

Designed to be self-contained inside tools/sr7110-ssh-flasher/ so both the GUI
PyInstaller executable and CLI can package OpenWrt build outputs (Image + DTB +
SquashFS + StockCollect.zip templates) into:
  - B-kernel-<tag>.bin       (6 MiB, preserved 32B envelope + FIT + 0xFF pad)
  - B-root-<tag>.bin         (128 KiB aligned <= 0x2440000, preserved 0x314 envelope + hsqs)
  - B-header-LAST-<tag>.bin  (128 KiB patched B-slot header)
  - SR7110-WEB-<tag>.bin     (80-byte SR71WEB1 single-file Web Recovery bundle)
  - B-FINAL-<tag>.raw        (45 MiB offline full-slot analysis image)
  - MANIFEST-<tag>.json      (SHA256 / CRC32 / physical extents manifest)
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import lzma
from pathlib import Path
import struct
from typing import Optional
import zipfile
import zlib

ERASE_BLOCK = 0x20000
SLOT_SIZE = 0x2D00000
UBOOT_PREFIX_LEN = 0x180000
KERNEL_REL_OFF = 0x180000
HDR_KERNEL_OFF = 0x00180334
KERNEL_PART_MAX = 0x600000
ROOTFS_PART_OFF = 0x780000
ROOTFS_HDR_LEN = 0
HDR_ROOTFS_OFF = 0x00780314
ROOTFS_PART_MAX = 0x2440000
HEADER_REL_OFF = 0x2BE0000
HEADER_SIZE = 0x20000
PLUGIN_PHY = 0x6200000
PLUGIN_LEN = 0x1E00000

KERNEL_MAGIC = bytes.fromhex("33333333cccccccc88888888dddddddd")
DEFAULT_SR7110_AES_KEY = b"SR7110c3e62bb146"
BOARDS = (b"ZXSLC SR7110", b"ZXSLC SR7115")
WEB_FORMAT = "<4s4s10I32s"
WEB_HDR_SIZE = struct.calcsize(WEB_FORMAT)  # 80 bytes

FIT_LIMIT = 0x5FFFDF
DRAM_BASE = 0x80000000
DRAM_SIZE_512M = 0x20000000
DRAM_USABLE_END = 0x9D700000
SOURCE_ADDRESS = 0x88000000
FDT_LOAD = 0x87000000
RAMDISK_LOAD = 0x89000000
KERNEL_LOAD = 0x8B000000

FDT_MAGIC = 0xD00DFEED
FDT_BEGIN_NODE, FDT_END_NODE, FDT_PROP, FDT_NOP, FDT_END = 1, 2, 3, 4, 9


def _align4(n: int) -> int:
    return (n + 3) & ~3


def crc32_u32(data: bytes) -> int:
    return zlib.crc32(data) & 0xFFFFFFFF


def pad_eraseblock(data: bytes) -> bytes:
    return data + b"\xff" * (-len(data) % ERASE_BLOCK)


class FdtBuilder:
    def __init__(self) -> None:
        self.struct = bytearray()
        self.strings = bytearray()
        self.stroff: dict[str, int] = {}

    def nameoff(self, name: str) -> int:
        if name not in self.stroff:
            self.stroff[name] = len(self.strings)
            self.strings += name.encode("ascii") + b"\0"
        return self.stroff[name]

    def begin(self, name: str) -> None:
        self.struct += struct.pack(">I", FDT_BEGIN_NODE) + name.encode("ascii") + b"\0"
        self.struct += b"\0" * (_align4(len(self.struct)) - len(self.struct))

    def end(self) -> None:
        self.struct += struct.pack(">I", FDT_END_NODE)

    def prop(self, name: str, val: bytes | str) -> None:
        if isinstance(val, str):
            val = val.encode("ascii") + b"\0"
        self.struct += struct.pack(">III", FDT_PROP, len(val), self.nameoff(name)) + val
        self.struct += b"\0" * (_align4(len(self.struct)) - len(self.struct))

    def prop32(self, name: str, v: int) -> None:
        self.prop(name, struct.pack(">I", v))

    def finish(self) -> bytes:
        structure = self.struct + struct.pack(">I", FDT_END)
        hdr_len = 40 + 16
        total = _align4(hdr_len + len(structure) + len(self.strings))
        hdr = struct.pack(
            ">10I",
            FDT_MAGIC,
            total,
            hdr_len,
            hdr_len + len(structure),
            40,
            17,
            16,
            0,
            len(self.strings),
            len(structure),
        )
        out = bytearray(hdr) + b"\0" * 16 + structure + self.strings
        out += b"\0" * (total - len(out))
        return bytes(out)


def parse_fdt(data: bytes) -> tuple[dict[str, bytes], dict]:
    if len(data) < 40:
        raise ValueError("Truncated FDT header")
    magic, total, ost, ostr, ors, ver, compat, _cpu, nstr, nst = struct.unpack_from(">10I", data)
    if magic != FDT_MAGIC:
        raise ValueError("Not FDT magic")
    if ver != 17 or compat > 17:
        raise ValueError(f"Unsupported FDT version {ver}/{compat}")
    if total != len(data):
        raise ValueError(f"FDT totalsize {total} != supplied length {len(data)}")
    if ost < 40 or ost % 4 or nst % 4 or ors < 40 or ors % 8 or ostr < 40:
        raise ValueError("Malformed FDT alignment/bounds")
    if ost + nst > total or ostr + nstr > total or nst < 12 or nstr <= 0:
        raise ValueError("FDT block out of bounds")
    if not (ost + nst <= ostr or ostr + nstr <= ost):
        raise ValueError("FDT structure/strings overlap")

    ro = ors
    while True:
        if ro + 16 > total:
            raise ValueError("Unterminated FDT reserve map")
        if (ost < ro + 16 and ro < ost + nst) or (ostr < ro + 16 and ro < ostr + nstr):
            raise ValueError("FDT reserve map overlaps structure/strings")
        addr, size = struct.unpack_from(">QQ", data, ro)
        ro += 16
        if addr == 0 and size == 0:
            break

    strings = data[ostr : ostr + nstr]
    end = ost + nst
    o = ost
    stack: list[str] = []
    nodes: set[str] = set()
    props: dict[str, bytes] = {}
    children_started: list[bool] = []
    end_offset: Optional[int] = None
    while o < end:
        token_at = o
        if o + 4 > end:
            raise ValueError("Truncated FDT token")
        (tok,) = struct.unpack_from(">I", data, o)
        o += 4
        if tok == FDT_BEGIN_NODE:
            e = data.find(b"\0", o, end)
            if e < o:
                raise ValueError(f"Unterminated FDT node at 0x{token_at:x}")
            name = data[o:e].decode("ascii")
            if "/" in name or (not stack and (name or nodes)) or (stack and not name):
                raise ValueError("Invalid FDT node name")
            if stack:
                children_started[-1] = True
            stack.append(name)
            path = "/".join(stack)
            if path in nodes:
                raise ValueError(f"Duplicate FDT node {path}")
            nodes.add(path)
            children_started.append(False)
            o = _align4(e + 1)
            if o > end:
                raise ValueError("FDT node alignment out of bounds")
        elif tok == FDT_END_NODE:
            if not stack:
                raise ValueError("FDT END_NODE underflow")
            stack.pop()
            children_started.pop()
        elif tok == FDT_PROP:
            if not stack or children_started[-1] or o + 8 > end:
                raise ValueError("Malformed FDT property")
            length, no = struct.unpack_from(">II", data, o)
            o += 8
            if no >= len(strings):
                raise ValueError("FDT property name offset out of bounds")
            ne = strings.find(b"\0", no)
            if ne <= no:
                raise ValueError("Unterminated FDT property name")
            pname = strings[no:ne].decode("ascii")
            if o + length > end:
                raise ValueError("FDT property data out of bounds")
            key = "/".join(stack) + ":" + pname
            if key in props:
                raise ValueError(f"Duplicate FDT property {key}")
            props[key] = data[o : o + length]
            o = _align4(o + length)
            if o > end:
                raise ValueError("FDT property alignment out of bounds")
        elif tok == FDT_NOP:
            pass
        elif tok == FDT_END:
            if not nodes or stack or o != end:
                raise ValueError("Malformed FDT_END")
            end_offset = token_at
            break
        else:
            raise ValueError(f"Unknown FDT token 0x{tok:08x}")
    if end_offset is None:
        raise ValueError("Missing FDT_END")
    return props, {"nodes": len(nodes), "properties": len(props), "bytes": total, "sha256": hashlib.sha256(data).hexdigest()}


def compress_kernel_lzma(raw_image: bytes, dict_size: int = 16 << 20) -> bytes:
    filters = [{
        "id": lzma.FILTER_LZMA1,
        "dict_size": dict_size,
        "lc": 4,
        "lp": 0,
        "pb": 2,
        "mode": lzma.MODE_NORMAL,
    }]
    return lzma.compress(raw_image, format=lzma.FORMAT_ALONE, filters=filters)


def build_fit(kdata: bytes, fdt: bytes, ts: int, ramdisk: Optional[bytes] = None) -> bytes:
    b = FdtBuilder()
    b.begin("")
    b.prop32("timestamp", ts)
    b.prop("description", "SR7110 OpenWrt FIT LZMA")
    b.prop32("#address-cells", 1)
    b.begin("images")

    b.begin("kernel-1")
    b.prop("description", "Linux kernel for ZTE SR7110 (lzma, ARM64)")
    b.prop("data", kdata)
    b.prop("type", "kernel")
    b.prop("arch", "arm64")
    b.prop("os", "linux")
    b.prop("compression", "lzma")
    b.prop32("load", KERNEL_LOAD)
    b.prop32("entry", KERNEL_LOAD)
    b.begin("hash-1")
    b.prop("algo", "sha256")
    b.prop("value", hashlib.sha256(kdata).digest())
    b.end()
    b.end()

    b.begin("fdt-1")
    b.prop("description", "ZTE SR7110 (BE5100 Pro+) device tree blob")
    b.prop("data", fdt)
    b.prop("type", "flat_dt")
    b.prop("arch", "arm64")
    b.prop("compression", "none")
    b.prop32("load", FDT_LOAD)
    b.prop32("entry", FDT_LOAD)
    b.begin("hash-1")
    b.prop("algo", "sha256")
    b.prop("value", hashlib.sha256(fdt).digest())
    b.end()
    b.end()

    if ramdisk is not None:
        b.begin("ramdisk-1")
        b.prop("description", "ZTE SR7110 initramfs cpio.xz")
        b.prop("data", ramdisk)
        b.prop("type", "ramdisk")
        b.prop("arch", "arm64")
        b.prop("os", "linux")
        b.prop("compression", "none")
        b.prop32("load", RAMDISK_LOAD)
        b.prop32("entry", RAMDISK_LOAD)
        b.begin("hash-1")
        b.prop("algo", "sha256")
        b.prop("value", hashlib.sha256(ramdisk).digest())
        b.end()
        b.end()

    b.end()
    b.begin("configurations")
    b.prop("default", "conf-1")
    b.begin("conf-1")
    b.prop("description", "ZTE SR7110 OpenWrt")
    b.prop("kernel", "kernel-1")
    b.prop("fdt", "fdt-1")
    if ramdisk is not None:
        b.prop("ramdisk", "ramdisk-1")
    b.end()
    b.end()
    b.end()
    return b.finish()


def validate_fit_512m(data: bytes, expected_image: Optional[bytes] = None) -> dict:
    if not 40 <= len(data) <= FIT_LIMIT:
        raise ValueError(f"FIT size 0x{len(data):x} outside (40 .. 0x{FIT_LIMIT:x})")
    props, meta = parse_fdt(data)
    if props.get("/configurations:default") != b"conf-1\0":
        raise ValueError("FIT /configurations:default must be conf-1")
    if props.get("/configurations/conf-1:kernel") != b"kernel-1\0" or props.get("/configurations/conf-1:fdt") != b"fdt-1\0":
        raise ValueError("FIT conf-1 must bind kernel-1 and fdt-1")
    if "/configurations/conf-1:ramdisk" in props:
        raise ValueError("Persistent B-slot FIT must not include ramdisk-1")

    ranges = [(SOURCE_ADDRESS, SOURCE_ADDRESS + len(data), "FIT source")]
    board = ""
    for name, kind, comp, expected_load in (
        ("kernel-1", "kernel", "lzma", KERNEL_LOAD),
        ("fdt-1", "flat_dt", "none", FDT_LOAD),
    ):
        pfx = f"/images/{name}:"
        if props.get(pfx + "type") != kind.encode() + b"\0":
            raise ValueError(f"Wrong FIT type for {name}")
        if props.get(pfx + "arch") != b"arm64\0":
            raise ValueError(f"Wrong FIT arch for {name}")
        if props.get(pfx + "compression") != comp.encode() + b"\0":
            raise ValueError(f"Wrong FIT compression for {name}")
        blob = props.get(pfx + "data")
        if not blob:
            raise ValueError(f"Missing data in {name}")
        if props.get(f"/images/{name}/hash-1:algo") != b"sha256\0":
            raise ValueError(f"Missing sha256 algo in {name}")
        if props.get(f"/images/{name}/hash-1:value") != hashlib.sha256(blob).digest():
            raise ValueError(f"FIT SHA256 mismatch in {name}")
        load_raw = props.get(pfx + "load", b"")
        entry_raw = props.get(pfx + "entry", b"")
        if len(load_raw) != 4 or len(entry_raw) != 4:
            raise ValueError(f"Missing load/entry in {name}")
        load = struct.unpack(">I", load_raw)[0]
        entry = struct.unpack(">I", entry_raw)[0]
        if load != entry or load != expected_load:
            raise ValueError(f"FIT load/entry mismatch for {name}: 0x{load:x}")
        if name == "kernel-1":
            dec = lzma.LZMADecompressor(format=lzma.FORMAT_ALONE, memlimit=128 << 20)
            unpacked = dec.decompress(blob, max_length=(DRAM_USABLE_END - load) + 1)
            if len(unpacked) > DRAM_USABLE_END - load or not dec.eof or dec.unused_data:
                raise ValueError("Decompressed kernel-1 exceeds bounds or has trailing bytes")
            if expected_image is not None and unpacked != expected_image:
                raise ValueError("Decompressed kernel-1 differs from supplied Image")
            if len(unpacked) < 64 or unpacked[0x38:0x3C] != b"ARM\x64":
                raise ValueError("Invalid ARM64 Image magic")
            text_off, img_sz = struct.unpack_from("<QQ", unpacked, 8)
            if img_sz == 0 or text_off > load - DRAM_BASE or (load - text_off) % (2 << 20) != 0:
                raise ValueError("Invalid ARM64 Image placement/size")
            reserved = max(len(unpacked), img_sz)
            ranges.append((load, load + reserved, name))
        else:
            fp, _ = parse_fdt(blob)
            compat_raw = fp.get(":compatible", b"")
            primary = compat_raw.split(b"\0", 1)[0]
            if not compat_raw.endswith(b"\0") or primary not in (b"zte,zx279133-sr7110", b"zte,zx279133-sr7115"):
                raise ValueError(f"DTB compatible must be zte,zx279133-sr7110/sr7115 (got {primary!r})")
            board = primary.rsplit(b"-", 1)[1].decode("ascii").upper()
            if "/chosen:zte,sr7110-ram-test" in fp:
                raise ValueError("RAM-test DTB (zte,sr7110-ram-test) cannot be packaged for persistent B-slot")
            mem_reg = fp.get("/memory@80000000:reg", b"")
            if len(mem_reg) != 16:
                raise ValueError("DTB missing /memory@80000000:reg")
            m_base, m_size = struct.unpack(">QQ", mem_reg)
            if m_base != DRAM_BASE or m_size != DRAM_SIZE_512M:
                raise ValueError("DTB memory@80000000 is not 512 MiB (0x80000000, 0x20000000)")
            if fp.get("/chosen:stdout-path") != b"serial0:115200n8\0":
                raise ValueError("DTB stdout-path must be serial0:115200n8")
            if fp.get("/soc/watchdog@14f09000:status") != b"disabled\0":
                raise ValueError("DTB watchdog@14f09000 must be disabled")
            ranges.append((load, load + len(blob), name))

    for i, (s1, e1, n1) in enumerate(ranges):
        if s1 < DRAM_BASE or e1 > DRAM_USABLE_END:
            raise ValueError(f"Range [0x{s1:x}, 0x{e1:x}) outside usable DRAM for {n1}")
        for s2, e2, n2 in ranges[i + 1 :]:
            if not (e1 <= s2 or e2 <= s1):
                raise ValueError(f"DRAM overlap between {n1} and {n2}")
    return {"meta": meta, "board": board, "ranges": ranges}


def aes128_ecb_transform(data: bytes, key: bytes, encrypt: bool) -> bytes:
    if len(key) != 16:
        raise ValueError("AES-128 key must be exactly 16 bytes")
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    padded = data
    if encrypt and (len(padded) % 16) != 0:
        padded = padded + b"\xff" * (-len(padded) % 16)
    cipher = Cipher(algorithms.AES(key), modes.ECB())
    ctx = cipher.encryptor() if encrypt else cipher.decryptor()
    return ctx.update(padded) + ctx.finalize()


@dataclasses.dataclass
class StockTemplates:
    header_template: bytes
    uboot_prefix: bytes
    kernel_envelope_32b: bytes
    rootfs_envelope_0x314: Optional[bytes]
    source_summary: str


def extract_templates_from_collect_zip(zip_path: Path) -> StockTemplates:
    with zipfile.ZipFile(zip_path, "r") as zf:
        names = set(zf.namelist())

        def find_member(suffixes: tuple[str, ...]) -> Optional[bytes]:
            for suf in suffixes:
                for n in sorted(names):
                    if n.endswith(suf):
                        return zf.read(n)
            return None

        hdr_b = find_member(("slotB-header.bin",))
        hdr_a = find_member(("slotA-header.bin",))
        pfx_b = find_member(("slotB-prefix.bin",))
        pfx_a = find_member(("slotA-prefix.bin",))
        khead = find_member(("slotA-kernel-head.bin",))
        renv = find_member(("slotA-rootfs-envelope.bin",))

        prefix = pfx_b or pfx_a
        if not prefix or len(prefix) != UBOOT_PREFIX_LEN:
            raise ValueError("采集包中缺少有效的 1.5 MiB U-Boot 前缀样本")

        hdr: Optional[bytes] = None
        for cand in (hdr_b, hdr_a):
            if cand and len(cand) == HEADER_SIZE and cand[0x6C:0x78] in BOARDS:
                if struct.unpack_from("<I", cand, 0xA4)[0] == crc32_u32(cand[:0xA4]) and \
                   struct.unpack_from("<I", cand, 0x1FC)[0] == crc32_u32(cand[:0x1FC]) and \
                   struct.unpack_from("<I", cand, 0x98)[0] == crc32_u32(prefix):
                    hdr = cand
                    break
        if hdr is None:
            raise ValueError("采集包中缺少与 B 前缀 CRC32 匹配的有效 128 KiB Header 模板")

        kenv = khead[:32] if (khead and len(khead) >= 32 and khead[:16] == KERNEL_MAGIC) else (KERNEL_MAGIC + b"\xff" * 16)
        root_env = renv[:ROOTFS_HDR_LEN] if (renv and len(renv) >= ROOTFS_HDR_LEN) else None
        return StockTemplates(
            header_template=hdr,
            uboot_prefix=prefix,
            kernel_envelope_32b=kenv,
            rootfs_envelope_0x314=root_env,
            source_summary=f"{zip_path.name} (board={hdr[0x6C:0x78].decode('ascii')}, prefix_crc={crc32_u32(prefix):08x})",
        )


@dataclasses.dataclass
class PackResult:
    out_dir: Path
    tag: str
    board: str
    prefix_crc32: str
    kernel_path: Path
    root_path: Path
    header_path: Path
    web_path: Path
    raw_path: Path
    manifest_path: Path
    manifest: dict


def pack_sr7110_all_in_one(
    *,
    tag: str,
    header_template: bytes,
    uboot_prefix: bytes,
    out_dir: Path,
    image_bytes: Optional[bytes] = None,
    dtb_bytes: Optional[bytes] = None,
    fit_bytes: Optional[bytes] = None,
    kernel_part_bytes: Optional[bytes] = None,
    squashfs_bytes: Optional[bytes] = None,
    root_part_bytes: Optional[bytes] = None,
    kernel_envelope_32b: Optional[bytes] = None,
    rootfs_envelope_0x314: Optional[bytes] = None,
    aes_key: Optional[bytes] = None,
    overwrite: bool = True,
) -> PackResult:
    """Assemble B-kernel, B-root, B-header-LAST, SR7110-WEB, B-FINAL.raw & MANIFEST."""
    if len(header_template) != HEADER_SIZE or header_template[0x6C:0x78] not in BOARDS:
        raise ValueError("Header template must be 128 KiB for ZXSLC SR7110 or SR7115")
    if len(uboot_prefix) != UBOOT_PREFIX_LEN:
        raise ValueError("U-Boot prefix must be 1.5 MiB")
    prefix_crc = crc32_u32(uboot_prefix)
    if struct.unpack_from("<I", header_template, 0x98)[0] != prefix_crc:
        raise ValueError(f"Header @0x98 ({struct.unpack_from('<I', header_template, 0x98)[0]:08x}) != prefix CRC32 ({prefix_crc:08x})")
    if struct.unpack_from("<I", header_template, 0xA4)[0] != crc32_u32(header_template[:0xA4]) or \
       struct.unpack_from("<I", header_template, 0x1FC)[0] != crc32_u32(header_template[:0x1FC]):
        raise ValueError("Header template inner/outer CRC32 mismatch")

    board_str = header_template[0x6C:0x78].decode("ascii")
    expected_board = board_str.split(" ", 1)[1]

    # 1. Build or validate Kernel part
    if kernel_part_bytes is not None:
        if len(kernel_part_bytes) != KERNEL_PART_MAX or kernel_part_bytes[:16] != KERNEL_MAGIC:
            raise ValueError("Supplied B-kernel part must be 6 MiB with ZTE magic")
        kernel_part = kernel_part_bytes
        # Detect plain FIT vs encrypted
        if kernel_part[0x20:0x24] == b"\xd0\x0d\xfe\xed":
            fit_len = struct.unpack_from(">I", kernel_part, 0x24)[0]
            fit_raw = kernel_part[0x20 : 0x20 + fit_len]
            info = validate_fit_512m(fit_raw)
            if info["board"] != expected_board:
                raise ValueError(f"FIT DTB board {info['board']} != Header {expected_board}")
            k_payload_len = fit_len
        else:
            if not aes_key:
                raise ValueError("Kernel part appears encrypted; supply 16-byte AES key or plain FIT/Image")
            # Scan 0xFF tail to find encrypted span
            end = len(kernel_part)
            while end > 0x20 and kernel_part[end - 1] == 0xFF:
                end -= 1
            k_payload_len = end - 0x20
            dec = aes128_ecb_transform(kernel_part[0x20 : 0x20 + k_payload_len], aes_key, encrypt=False)
            if dec[:4] != b"\xd0\x0d\xfe\xed":
                raise ValueError("AES decryption did not yield valid FIT magic")
            fit_len = struct.unpack_from(">I", dec, 4)[0]
            info = validate_fit_512m(dec[:fit_len])
            if info["board"] != expected_board:
                raise ValueError(f"Encrypted FIT DTB board {info['board']} != Header {expected_board}")
    else:
        if fit_bytes is None:
            if image_bytes is None or dtb_bytes is None:
                raise ValueError("Must provide either B-kernel, FIT, or (Image + DTB)")
            kdata = compress_kernel_lzma(image_bytes)
            fit_bytes = build_fit(kdata, dtb_bytes, crc32_u32(image_bytes))
        info = validate_fit_512m(fit_bytes, expected_image=image_bytes)
        if info["board"] != expected_board:
            raise ValueError(f"DTB board {info['board']} != Header {expected_board}")
        payload = aes128_ecb_transform(fit_bytes, aes_key, encrypt=True) if aes_key else fit_bytes
        if len(payload) > (0x5FFFE0 if aes_key else FIT_LIMIT):
            raise ValueError(f"Kernel payload {len(payload)} exceeds max")
        env32 = kernel_envelope_32b or (KERNEL_MAGIC + b"\xff" * 16)
        if len(env32) != 32 or env32[:16] != KERNEL_MAGIC:
            raise ValueError("Kernel 32-byte envelope must start with ZTE magic")
        k_payload_len = len(payload)
        kernel_part = env32 + payload + b"\xff" * (KERNEL_PART_MAX - 32 - k_payload_len)

    # 2. Build or validate RootFS part
    if root_part_bytes is not None:
        if not 0 < len(root_part_bytes) <= ROOTFS_PART_MAX or (len(root_part_bytes) % ERASE_BLOCK) != 0:
            raise ValueError("Supplied B-root must be 128 KiB aligned and <= 0x2440000")
        if root_part_bytes[ROOTFS_HDR_LEN : ROOTFS_HDR_LEN + 4] != b"hsqs":
            raise ValueError("Supplied B-root missing hsqs magic at offset 0")
        root_part = root_part_bytes
        r_payload_len = struct.unpack_from("<Q", root_part, ROOTFS_HDR_LEN + 40)[0]
        # Allow padded SquashFS up to trailing 0xFF if exact bytes_used wasn't padded
        trim_end = len(root_part)
        while trim_end > ROOTFS_HDR_LEN and root_part[trim_end - 1] == 0xFF:
            trim_end -= 1
        if r_payload_len <= trim_end - ROOTFS_HDR_LEN:
            # Check if bytes_used or aligned span has no non-FF after
            if all(b == 0xFF for b in root_part[ROOTFS_HDR_LEN + r_payload_len :]):
                pass
            else:
                r_payload_len = trim_end - ROOTFS_HDR_LEN
    else:
        if squashfs_bytes is None:
            raise ValueError("Must provide either B-root or SquashFS image")
        if len(squashfs_bytes) < 96 or squashfs_bytes[:4] != b"hsqs":
            raise ValueError("RootFS must start with SquashFS magic 'hsqs'")
        major, minor = struct.unpack_from("<HH", squashfs_bytes, 28)
        bytes_used, = struct.unpack_from("<Q", squashfs_bytes, 40)
        if (major, minor) != (4, 0) or bytes_used < 96 or bytes_used > len(squashfs_bytes):
            raise ValueError("Invalid SquashFS v4.0 superblock")
        env_r = (rootfs_envelope_0x314 or b"") if ROOTFS_HDR_LEN else b""
        if ROOTFS_HDR_LEN and len(env_r) != ROOTFS_HDR_LEN:
            raise ValueError("Missing RootFS subheader template")
        r_payload_len = len(squashfs_bytes)
        root_part = pad_eraseblock(env_r + squashfs_bytes)
        if len(root_part) > ROOTFS_PART_MAX:
            raise ValueError(f"RootFS part size 0x{len(root_part):x} exceeds 0x{ROOTFS_PART_MAX:x}")

    capacity = (ROOTFS_PART_MAX - ROOTFS_HDR_LEN) // 512 * 512
    sq_major, sq_minor = struct.unpack_from("<HH", root_part, ROOTFS_HDR_LEN + 28)
    sq_used, = struct.unpack_from("<Q", root_part, ROOTFS_HDR_LEN + 40)
    if (sq_major, sq_minor) != (4, 0) or not 96 <= sq_used <= min(r_payload_len, capacity):
        raise ValueError("SquashFS bytes_used exceeds readable mtdblock capacity")

    # 3. Patch B-slot Header preserving unknown stock fields
    hbuf = bytearray(header_template)
    kcrc = crc32_u32(kernel_part[0x20 : 0x20 + k_payload_len])
    rcrc = crc32_u32(root_part[ROOTFS_HDR_LEN : ROOTFS_HDR_LEN + r_payload_len])
    struct.pack_into("<I", hbuf, 0x30, HEADER_REL_OFF)
    struct.pack_into("<III", hbuf, 0x34, k_payload_len, HDR_KERNEL_OFF, kcrc)
    struct.pack_into("<III", hbuf, 0x40, r_payload_len, HDR_ROOTFS_OFF, rcrc)
    struct.pack_into("<I", hbuf, 0xA4, crc32_u32(hbuf[:0xA4]))
    # Ensure new B-slot serial is strictly greater than default 4 if coming from untouched stock B header
    if struct.unpack_from("<I", hbuf, 0x1F4)[0] <= 4:
        struct.pack_into("<I", hbuf, 0x1F4, 5)
    struct.pack_into("<I", hbuf, 0x1FC, crc32_u32(hbuf[:0x1FC]))
    header = bytes(hbuf)

    # 4. Build SR71WEB1 single-file bundle & 45 MiB .raw
    ko = WEB_HDR_SIZE
    ro = ko + len(kernel_part)
    ho = ro + len(root_part)
    web_payload = kernel_part + root_part + header
    web_meta = struct.pack(
        WEB_FORMAT,
        b"SR71",
        b"WEB1",
        prefix_crc,
        WEB_HDR_SIZE + len(web_payload),
        ko,
        len(kernel_part),
        ro,
        len(root_part),
        ho,
        len(header),
        1,
        0,
        hashlib.sha256(web_payload).digest(),
    )
    web_bundle = web_meta + web_payload

    raw_slot = bytearray(b"\xff" * SLOT_SIZE)
    raw_slot[:UBOOT_PREFIX_LEN] = uboot_prefix
    raw_slot[KERNEL_REL_OFF : KERNEL_REL_OFF + len(kernel_part)] = kernel_part
    raw_slot[ROOTFS_PART_OFF : ROOTFS_PART_OFF + len(root_part)] = root_part
    raw_slot[HEADER_REL_OFF : HEADER_REL_OFF + len(header)] = header
    raw_bytes = bytes(raw_slot)

    # 5. Write outputs & MANIFEST
    out_dir.mkdir(parents=True, exist_ok=True)
    model_short = expected_board  # SR7110 / SR7115
    k_path = out_dir / f"B-kernel-{tag}.bin"
    r_path = out_dir / f"B-root-{tag}.bin"
    h_path = out_dir / f"B-header-LAST-{tag}.bin"
    w_path = out_dir / f"{model_short}-WEB-{tag}.bin"
    raw_path = out_dir / f"B-FINAL-{tag}.raw"
    m_path = out_dir / f"MANIFEST-{tag}.json"

    for p, data in (
        (k_path, kernel_part),
        (r_path, root_part),
        (h_path, header),
        (w_path, web_bundle),
        (raw_path, raw_bytes),
    ):
        if p.exists() and not overwrite:
            raise FileExistsError(f"Output exists: {p}")
        p.write_bytes(data)

    manifest = {
        "board": board_str,
        "model": model_short,
        "tag": tag,
        "encrypted_kernel": bool(aes_key),
        "uboot_prefix_crc32": f"{prefix_crc:08x}",
        "uboot_prefix_sha256": hashlib.sha256(uboot_prefix).hexdigest(),
        "flash_extents": {
            "header_invalidate": {"physical": 0x060E0000, "erase_len": HEADER_SIZE},
            "kernel": {
                "file": k_path.name,
                "physical": 0x03680000,
                "erase_len": KERNEL_PART_MAX,
                "write_len": len(kernel_part),
                "payload_len": k_payload_len,
                "payload_crc32": f"{kcrc:08x}",
                "crc32": f"{crc32_u32(kernel_part):08x}",
                "sha256": hashlib.sha256(kernel_part).hexdigest(),
            },
            "root": {
                "file": r_path.name,
                "physical": 0x03C80000,
                "squashfs_physical": 0x03C80314,
                "erase_len": ROOTFS_PART_MAX,
                "write_len": len(root_part),
                "descriptor_len": r_payload_len,
                "descriptor_crc32": f"{rcrc:08x}",
                "crc32": f"{crc32_u32(root_part):08x}",
                "sha256": hashlib.sha256(root_part).hexdigest(),
            },
            "header_commit": {
                "file": h_path.name,
                "physical": 0x060E0000,
                "write_len": HEADER_SIZE,
                "inner_crc32": f"{struct.unpack_from('<I', header, 0xA4)[0]:08x}",
                "outer_crc32": f"{struct.unpack_from('<I', header, 0x1FC)[0]:08x}",
                "crc32": f"{crc32_u32(header):08x}",
                "sha256": hashlib.sha256(header).hexdigest(),
            },
            "web_bundle": {
                "file": w_path.name,
                "magic": "SR71WEB1",
                "bytes": len(web_bundle),
                "sha256": hashlib.sha256(web_bundle).hexdigest(),
            },
            "full_slot_raw": {
                "file": raw_path.name,
                "physical": 0x03500000,
                "bytes": len(raw_bytes),
                "sha256": hashlib.sha256(raw_bytes).hexdigest(),
            },
        },
    }
    m_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return PackResult(
        out_dir=out_dir,
        tag=tag,
        board=board_str,
        prefix_crc32=f"{prefix_crc:08x}",
        kernel_path=k_path,
        root_path=r_path,
        header_path=h_path,
        web_path=w_path,
        raw_path=raw_path,
        manifest_path=m_path,
        manifest=manifest,
    )
