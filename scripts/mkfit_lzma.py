# -*- coding: utf-8 -*-
"""mkfit_lzma.py -- Pure-Python FIT builder for ZTE SR7110 / SR7115 (512 MiB DDR3).

512 MiB DRAM FIT load map (`0x80000000..0x9fffffff`, usable kernel RAM `< 0x9d700000`):
  - fdt-1:     load/entry = 0x87000000
  - FIT image: loaded by U-Boot at 0x88000000 (max 0x5FFFDF bytes inside 6 MiB B-slot kernel)
  - ramdisk-1: load/entry = 0x89000000 (optional, for RAM-boot qualification FITs)
  - kernel-1:  load/entry = 0x8b000000 (LZMA FORMAT_ALONE, 2 MiB-aligned, end <= 0x9d700000)
"""
import argparse
import hashlib
import lzma
import os
from pathlib import Path
import struct
import zlib

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIMIT = 0x5FFFDF  # 6 MiB B-slot kernel partition minus 0x21 (32-byte ZTE header margin)
SOURCE_ADDRESS = 0x88000000
FDT_LOAD = 0x87000000
RAMDISK_LOAD = 0x89000000
KERNEL_LOAD = 0x8B000000

FDT_MAGIC = 0xD00DFEED
FDT_BEGIN_NODE, FDT_END_NODE, FDT_PROP, FDT_NOP, FDT_END = 1, 2, 3, 4, 9


def align4(n):
    return (n + 3) & ~3


def parse_fit(d):
    from validate_fit import parse_fdt
    props, _ = parse_fdt(d)
    return props, len(d)


class FdtBuilder:
    def __init__(self):
        self.struct = bytearray()
        self.strings = bytearray()
        self.stroff = {}

    def nameoff(self, name):
        if name not in self.stroff:
            self.stroff[name] = len(self.strings)
            self.strings += name.encode() + b'\0'
        return self.stroff[name]

    def begin(self, name):
        self.struct += struct.pack('>I', FDT_BEGIN_NODE) + name.encode() + b'\0'
        self.struct += b'\0' * (align4(len(self.struct)) - len(self.struct))

    def end(self):
        self.struct += struct.pack('>I', FDT_END_NODE)

    def prop(self, name, val):
        if isinstance(val, str):
            val = val.encode() + b'\0'
        self.struct += struct.pack('>III', FDT_PROP, len(val), self.nameoff(name)) + val
        self.struct += b'\0' * (align4(len(self.struct)) - len(self.struct))

    def prop32(self, name, v):
        self.prop(name, struct.pack('>I', v))

    def finish(self, timestamp, description):
        # END_NODE closes the root; FDT_END separately terminates the stream.
        structure = self.struct + struct.pack('>I', FDT_END)
        hdr_len = 40 + 16
        total = align4(hdr_len + len(structure) + len(self.strings))
        hdr = struct.pack(
            '>10I',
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
        out = bytearray(hdr) + b'\0' * 16 + structure + self.strings
        out += b'\0' * (total - len(out))
        return bytes(out)


def compress_kernel_lzma(raw_image: bytes, dict_size: int = 16 << 20) -> bytes:
    filters = [{
        'id': lzma.FILTER_LZMA1,
        'dict_size': dict_size,
        'lc': 4,
        'lp': 0,
        'pb': 2,
        'mode': lzma.MODE_NORMAL,
    }]
    return lzma.compress(raw_image, format=lzma.FORMAT_ALONE, filters=filters)


def build(kdata: bytes, fdt: bytes, ts: int, ramdisk: bytes | None = None) -> bytes:
    b = FdtBuilder()
    b.begin('')
    b.prop32('timestamp', ts)
    b.prop('description', 'SR7110 OpenWrt FIT LZMA')
    b.prop32('#address-cells', 1)

    b.begin('images')

    b.begin('kernel-1')
    b.prop('description', 'Linux kernel for ZTE SR7110 (lzma, ARM64)')
    b.prop('data', kdata)
    b.prop('type', 'kernel')
    b.prop('arch', 'arm64')
    b.prop('os', 'linux')
    b.prop('compression', 'lzma')
    b.prop32('load', KERNEL_LOAD)
    b.prop32('entry', KERNEL_LOAD)
    b.begin('hash-1')
    b.prop('algo', 'sha256')
    b.prop('value', hashlib.sha256(kdata).digest())
    b.end()
    b.end()

    b.begin('fdt-1')
    b.prop('description', 'ZTE SR7110 (BE5100 Pro+) device tree blob')
    b.prop('data', fdt)
    b.prop('type', 'flat_dt')
    b.prop('arch', 'arm64')
    b.prop('compression', 'none')
    b.prop32('load', FDT_LOAD)
    b.prop32('entry', FDT_LOAD)
    b.begin('hash-1')
    b.prop('algo', 'sha256')
    b.prop('value', hashlib.sha256(fdt).digest())
    b.end()
    b.end()

    if ramdisk is not None:
        b.begin('ramdisk-1')
        b.prop('description', 'ZTE SR7110 initramfs cpio.xz')
        b.prop('data', ramdisk)
        b.prop('type', 'ramdisk')
        b.prop('arch', 'arm64')
        b.prop('os', 'linux')
        b.prop('compression', 'none')
        b.prop32('load', RAMDISK_LOAD)
        b.prop32('entry', RAMDISK_LOAD)
        b.begin('hash-1')
        b.prop('algo', 'sha256')
        b.prop('value', hashlib.sha256(ramdisk).digest())
        b.end()
        b.end()

    b.end()  # /images

    b.begin('configurations')
    b.prop('default', 'conf-1')
    b.begin('conf-1')
    b.prop('description', 'ZTE SR7110 OpenWrt')
    b.prop('kernel', 'kernel-1')
    b.prop('fdt', 'fdt-1')
    if ramdisk is not None:
        b.prop('ramdisk', 'ramdisk-1')
    b.end()
    b.end()  # /configurations

    b.end()  # /
    return b.finish(ts, 'SR7110 OpenWrt FIT LZMA')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image', required=True, help='Uncompressed ARM64 Linux Image')
    parser.add_argument('--kdata', help='Pre-compressed FORMAT_ALONE .lzma kernel (optional)')
    parser.add_argument('--dtb', help='Compiled SR7110 .dtb file (or use --src-fit)')
    parser.add_argument('--src-fit', help='Existing FIT to extract /images/fdt-1:data from')
    parser.add_argument('--ramdisk', help='Optional XZ-compressed initramfs cpio for RAM-boot FIT')
    parser.add_argument('--out', default=os.path.join(ROOT, 'out', 'sr7110-fit-lzma.bin'))
    parser.add_argument('--limit', type=lambda x: int(x, 0), default=LIMIT)
    args = parser.parse_args()

    img = Path(args.image).read_bytes()
    if args.kdata:
        kdata = Path(args.kdata).read_bytes()
    else:
        kdata = compress_kernel_lzma(img)

    if args.dtb:
        fdt = Path(args.dtb).read_bytes()
    elif args.src_fit:
        props, _ = parse_fit(Path(args.src_fit).read_bytes())
        fdt = props['/images/fdt-1:data']
    else:
        raise SystemExit('Either --dtb or --src-fit is required')

    parse_fit(fdt)
    # validate() below compares the bounded decompression against Image.

    ramdisk = Path(args.ramdisk).read_bytes() if args.ramdisk else None
    p = kdata[0]
    dict_mib = struct.unpack_from('<I', kdata, 1)[0] >> 20
    print(
        f'kdata len {len(kdata)} (0x{len(kdata):X})  '
        f'lc={p % 9} lp={(p // 9) % 5} pb={p // 45} dict={dict_mib}MiB'
    )

    fit = build(kdata, fdt, zlib.crc32(img) & 0xFFFFFFFF, ramdisk=ramdisk)
    from validate_fit import validate
    validate(fit, image_path=args.image, bypass_policy='ignore', limit=args.limit)
    out_path = Path(args.out)
    if out_path.exists():
        raise ValueError('Output already exists; choose a new filename')
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open('xb') as stream:
        stream.write(fit)
    print(
        f'FIT   len {len(fit)} (0x{len(fit):X})  '
        f'limit 0x{args.limit:X}  margin {args.limit - len(fit)}'
    )
    assert len(fit) <= args.limit, f'FIT size 0x{len(fit):X} exceeds limit 0x{args.limit:X}'

    chk, _ = parse_fit(fit)
    assert chk['/images/kernel-1:data'] == kdata
    assert chk['/images/fdt-1:data'] == fdt
    if ramdisk is not None:
        assert chk['/images/ramdisk-1:data'] == ramdisk
    print(f'verify OK: kernel-1={len(kdata)} B, fdt-1={len(fdt)} B, roundtrip OK')


if __name__ == '__main__':
    main()
