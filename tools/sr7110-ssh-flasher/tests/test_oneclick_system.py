"""End-to-end tests for the SR7110/SR7115 One-Click Packager, CLI & Flasher extensions."""
import hashlib
import importlib.util
import json
import struct
import sys
import tempfile
import unittest
from unittest.mock import Mock
import zipfile
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import cli
import firmware_engine as fe
import fit_packager as fp
import ssh_flasher as sf
from stock_collector import CollectOptions, collect_stock_profile, parse_proc_mtd, resolve_stock_layout


def _fake_dtb(board="sr7110"):
    b = fp.FdtBuilder()
    b.begin("")
    b.prop("compatible", f"zte,zx279133-{board}")
    b.begin("memory@80000000")
    b.prop("reg", struct.pack(">QQ", 0x80000000, 0x20000000))
    b.end()
    b.begin("chosen")
    b.prop("stdout-path", "serial0:115200n8")
    b.end()
    b.begin("soc")
    b.begin("watchdog@14f09000")
    b.prop("status", "disabled")
    b.end()
    b.end()
    b.end()
    return b.finish()


def _fake_image(size=4096):
    data = bytearray(size)
    struct.pack_into("<QQ", data, 8, 0, size)
    data[0x38:0x3C] = b"ARM\x64"
    return bytes(data)


def _fake_squashfs():
    sq = bytearray(b"hsqs" + b"\x11" * 4092)
    struct.pack_into("<HH", sq, 28, 4, 0)
    struct.pack_into("<Q", sq, 40, len(sq))
    return bytes(sq)


def _fake_header_and_prefix(model="SR7110"):
    prefix = b"\x5A" * fp.UBOOT_PREFIX_LEN
    hdr = bytearray(b"\xff" * fp.HEADER_SIZE)
    hdr[:0x200] = b"\x00" * 0x200
    hdr[0x6C:0x78] = f"ZXSLC {model}".encode("ascii")
    struct.pack_into("<I", hdr, 0x30, fp.HEADER_REL_OFF)
    struct.pack_into("<III", hdr, 0x34, 128, fp.HDR_KERNEL_OFF, 0x11111111)
    struct.pack_into("<III", hdr, 0x40, 128, fp.HDR_ROOTFS_OFF, 0x22222222)
    struct.pack_into("<I", hdr, 0x98, fp.crc32_u32(prefix))
    struct.pack_into("<I", hdr, 0xA4, fp.crc32_u32(hdr[:0xA4]))
    struct.pack_into("<I", hdr, 0x1FC, fp.crc32_u32(hdr[:0x1FC]))
    return bytes(hdr), prefix


class OneClickPackAndValidateTests(unittest.TestCase):
    def test_pack_all_in_one_and_discover_all_formats(self):
        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            hdr, pfx = _fake_header_and_prefix("SR7110")
            img = _fake_image()
            dtb = _fake_dtb("sr7110")
            sq = _fake_squashfs()
            renv = b"\xAB" * 0x314

            # Build a synthetic StockCollect.zip
            zpath = work / "SR7110_StockCollect_test.zip"
            with zipfile.ZipFile(zpath, "w") as zf:
                zf.writestr("slotB-header.bin", hdr)
                zf.writestr("slotB-prefix.bin", pfx)
                zf.writestr("slotA-kernel-head.bin", fp.KERNEL_MAGIC + b"\xff" * 16 + b"\xff" * 64)
                zf.writestr("slotA-rootfs-envelope.bin", renv + b"\x00" * 128)

            tpl = fp.extract_templates_from_collect_zip(zpath)
            out_dir = work / "release"
            res = fp.pack_sr7110_all_in_one(
                tag="V2TEST",
                header_template=tpl.header_template,
                uboot_prefix=tpl.uboot_prefix,
                out_dir=out_dir,
                image_bytes=img,
                dtb_bytes=dtb,
                squashfs_bytes=sq,
                kernel_envelope_32b=tpl.kernel_envelope_32b,
                rootfs_envelope_0x314=tpl.rootfs_envelope_0x314,
            )

            bundles = fe.discover_firmware_bundles(out_dir)
            kinds = {b.source_kind for b in bundles}
            self.assertEqual(kinds, {"directory", "web_bundle", "raw45"})
            for b in bundles:
                rep = fe.validate_bundle(b)
                self.assertTrue(rep.ok, f"{b.source_kind} failed: {rep.errors}")
                kp, rp, hp = fe.materialize_bundle_parts(b, work / f"mat_{b.source_kind}")
                self.assertEqual(kp.read_bytes(), res.kernel_path.read_bytes())
                self.assertEqual(hp.read_bytes(), res.header_path.read_bytes())
                self.assertEqual(rp.read_bytes()[: len(res.root_path.read_bytes())], res.root_path.read_bytes())

    def test_plain_cli_pack_and_validate_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            hdr, pfx = _fake_header_and_prefix("SR7115")
            (work / "hdr.bin").write_bytes(hdr)
            (work / "pfx.bin").write_bytes(pfx)
            (work / "renv.bin").write_bytes(b"\xCC" * 0x314)
            (work / "Image").write_bytes(_fake_image())
            (work / "board.dtb").write_bytes(_fake_dtb("sr7115"))
            (work / "root.sqfs").write_bytes(_fake_squashfs())
            out_dir = work / "out"
            rc = cli.main([
                "pack",
                "--header-template", str(work / "hdr.bin"),
                "--uboot-prefix", str(work / "pfx.bin"),
                "--root-envelope", str(work / "renv.bin"),
                "--image", str(work / "Image"),
                "--dtb", str(work / "board.dtb"),
                "--squashfs", str(work / "root.sqfs"),
                "--tag", "PLAINTEST",
                "--out-dir", str(out_dir),
            ])
            self.assertEqual(rc, 0)
            self.assertEqual(cli.main(["validate", "--web-bundle", str(out_dir / "SR7115-WEB-PLAINTEST.bin")]), 0)
            self.assertEqual(cli.main(["validate", "--raw", str(out_dir / "B-FINAL-PLAINTEST.raw")]), 0)
            self.assertEqual(cli.main(["validate", "--dir", str(out_dir)]), 0)

    @unittest.skipUnless(importlib.util.find_spec("cryptography") is not None, "cryptography unavailable")
    def test_encrypted_fit_roundtrip_and_cli(self):
        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            hdr, pfx = _fake_header_and_prefix("SR7110")
            (work / "hdr.bin").write_bytes(hdr)
            (work / "pfx.bin").write_bytes(pfx)
            (work / "renv.bin").write_bytes(b"\xCC" * 0x314)
            (work / "Image").write_bytes(_fake_image())
            (work / "board.dtb").write_bytes(_fake_dtb("sr7110"))
            (work / "root.sqfs").write_bytes(_fake_squashfs())
            aes_hex = "00112233445566778899aabbccddeeff"
            out_dir = work / "out"

            rc = cli.main([
                "pack",
                "--header-template", str(work / "hdr.bin"),
                "--uboot-prefix", str(work / "pfx.bin"),
                "--root-envelope", str(work / "renv.bin"),
                "--image", str(work / "Image"),
                "--dtb", str(work / "board.dtb"),
                "--squashfs", str(work / "root.sqfs"),
                "--aes-key", aes_hex,
                "--tag", "ENCTEST",
                "--out-dir", str(out_dir),
            ])
            self.assertEqual(rc, 0)
            web_bin = out_dir / "SR7110-WEB-ENCTEST.bin"
            # Without key: fails closed
            self.assertEqual(cli.main(["validate", "--web-bundle", str(web_bin)]), 1)
            # With key: passes
            self.assertEqual(cli.main(["validate", "--web-bundle", str(web_bin), "--aes-key", aes_hex]), 0)


class StockMtdCompatibilityTests(unittest.TestCase):
    def test_whole_flash_master_and_missing_sysfs_offsets(self):
        mtd_txt = (
            "dev: size erasesize name\n"
            'mtd0: 08000000 00020000 "whole_flash"\n'
            'mtd1: 00100000 00020000 "bootloader"\n'
            'mtd2: 00100000 00020000 "tags"\n'
            'mtd3: 00200000 00020000 "wifi"\n'
            'mtd4: 00200000 00020000 "usercfg"\n'
            'mtd5: 00200000 00020000 "defcfg"\n'
            'mtd6: 02d00000 00020000 "kernel1"\n'
            'mtd7: 02d00000 00020000 "kernel2"\n'
            'mtd8: 01e00000 00020000 "Plugin"\n'
        )
        parts = parse_proc_mtd(mtd_txt)
        with self.assertRaises(ValueError):
            resolve_stock_layout(parts, {}, allow_contiguous_fallback=False)
        layout = resolve_stock_layout(parts, {}, allow_contiguous_fallback=True)
        self.assertEqual(layout["kernel1"]["dev"], "/dev/mtd6")
        self.assertEqual(layout["kernel2"]["dev"], "/dev/mtd7")
        self.assertEqual(layout["Plugin"]["dev"], "/dev/mtd8")

    def test_collect_with_missing_offsets_and_rootfs_envelope(self):
        mtd_txt = (
            "dev: size erasesize name\n"
            'mtd0: 08000000 00020000 "whole_flash"\n'
            'mtd1: 00800000 00020000 "bootloader"\n'
            'mtd2: 02d00000 00020000 "kernel1"\n'
            'mtd3: 02d00000 00020000 "kernel2"\n'
            'mtd4: 01e00000 00020000 "Plugin"\n'
        )
        vs = "curverBootStartPhyAddr: 0x800000\ncurrentverphyaddr: 0x980000\ncurverheaderaddr: 0x33e0000\n"
        hdr, pfx = _fake_header_and_prefix("SR7110")

        class FakeSSH:
            is_connected = True

            def exec_cmd(self, cmd, timeout=30):
                return 0, (
                    f"===MTD===\n{mtd_txt}===VERSTATES===\n{vs}===SOFTVER===\nV1.0\n"
                    "===HARDVER===\nV1.0\n===OFFSETS===\nmtd0 MISSING\nmtd1 MISSING\n"
                ), ""

            def download_dd_stream(self, dev, out, bs=fe.EB_SIZE, count=None, skip=0):
                if bs == 4096 and skip == fe.OFF_ROOTFS // 4096:
                    data = b"\xaa" * 0x314 + b"hsqs" + b"\x00" * (4096 - 0x318)
                elif skip == fe.OFF_HEADER // fe.EB_SIZE:
                    data = hdr
                elif skip == fe.LEN_PREFIX // fe.EB_SIZE:
                    data = fe.KERNEL_MAGIC + b"\x00" * 16 + b"\xff" * (fe.EB_SIZE - 32)
                elif skip == 0 and count == fe.LEN_PREFIX // fe.EB_SIZE:
                    data = pfx
                else:
                    data = b"\xff" * (bs * count)
                out.write_bytes(data)
                return len(data), hashlib.sha256(data).hexdigest(), zlib.crc32(data)

        with tempfile.TemporaryDirectory() as td:
            res = collect_stock_profile(
                FakeSSH(),
                Path(td),
                CollectOptions(include_fdt=False, include_rootfs_envelope=True),
            )
            self.assertTrue(res.success, res.error)
            tpl = fp.extract_templates_from_collect_zip(res.zip_path)
            self.assertEqual(len(tpl.rootfs_envelope_0x314 or b""), fp.ROOTFS_HDR_LEN)

    def test_real_3b7_mtd_slot_aliases_and_stock_header_offset(self):
        mtd_txt = (
            "dev:    size   erasesize  name\n"
            'mtd0: 08000000 00020000 "whole flash"\n'
            'mtd1: 00100000 00020000 "bootloader"\n'
            'mtd2: 00100000 00020000 "tags"\n'
            'mtd3: 00200000 00020000 "wifi"\n'
            'mtd4: 00200000 00020000 "usercfg"\n'
            'mtd5: 00200000 00020000 "defcfg"\n'
            'mtd6: 02d00000 00020000 "kernel1"\n'
            'mtd7: 02d00000 00020000 "kernel2"\n'
            'mtd8: 01ca0000 00020000 "rootfs1"\n'
            'mtd9: 02d00000 00020000 "rootfs2"\n'
            'mtd10: 01e00000 00020000 "Plugin"\n'
        )
        parts = parse_proc_mtd(mtd_txt)
        offsets = {
            "/dev/mtd0": 0,
            "/dev/mtd1": 0x0000000,
            "/dev/mtd2": 0x0100000,
            "/dev/mtd3": 0x0200000,
            "/dev/mtd4": 0x0400000,
            "/dev/mtd5": 0x0600000,
            "/dev/mtd6": 0x0800000,
            "/dev/mtd7": 0x3500000,
            "/dev/mtd8": 0x0E40000,
            "/dev/mtd9": 0x3500000,
            "/dev/mtd10": 0x6200000,
        }
        layout = resolve_stock_layout(parts, offsets, allow_contiguous_fallback=False)
        self.assertEqual(layout["kernel1"]["dev"], "/dev/mtd6")
        self.assertEqual(layout["kernel2"]["dev"], "/dev/mtd7")
        self.assertEqual(layout["Plugin"]["dev"], "/dev/mtd10")

        bad_offsets = dict(offsets, **{"/dev/mtd8": 0x3500000})
        with self.assertRaises(ValueError):
            resolve_stock_layout(parts, bad_offsets, allow_contiguous_fallback=False)

        from stock_collector import resolve_header_offsets

        vs_3b7 = (
            "curverBootStartPhyAddr: 0x00800000\n"
            "currentverphyaddr: 0x00980000\n"
            "curverheaderaddr: 0x02ae0000\n"
            "IsCurrentVersion: 0x00000001\n"
            "backverphyaddr: 0x03680000\n"
            "backverheaderaddr: 0x057e0000\n"
            "IsCurrentVersion: 0x00000000\n"
        )
        from stock_collector import parse_versionstates

        parsed_vs = parse_versionstates(vs_3b7)
        self.assertEqual(parsed_vs["IsCurrentVersion"], 1)
        self.assertEqual(resolve_header_offsets(parsed_vs), (0x022E0000, 0x022E0000, "A"))

        hdr = bytearray(b"\xff" * fe.LEN_HEADER)
        hdr[:0x200] = b"\x00" * 0x200
        hdr[0x6C:0x78] = b"ZXSLC SR7110"
        struct.pack_into("<III", hdr, 0x34, 0x004A8C70, 0x00180334, 0x3ABCBC6E)
        struct.pack_into("<III", hdr, 0x40, 0x01CA0000, 0x00640314, 0xF252C5BB)
        struct.pack_into("<I", hdr, 0x98, 0x805B36C3)
        struct.pack_into("<I", hdr, 0xA4, zlib.crc32(hdr[:0xA4]) & 0xFFFFFFFF)
        struct.pack_into("<I", hdr, 0x1FC, zlib.crc32(hdr[:0x1FC]) & 0xFFFFFFFF)
        hi = fe.parse_header_bytes(bytes(hdr))
        self.assertTrue(hi.is_stock_valid)
        self.assertFalse(hi.is_valid)


if __name__ == "__main__":
    unittest.main()
