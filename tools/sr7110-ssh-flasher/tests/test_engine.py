"""Synthetic offline fixtures only: these are not qualified stock firmware."""
import dataclasses
import hashlib
import json
import struct
import sys
import tempfile
import unittest
import zipfile
import zlib
from pathlib import Path
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import firmware_engine as fe
from stock_collector import (CollectOptions, collect_stock_profile, parse_proc_mtd,
                             parse_versionstates, resolve_header_offsets, resolve_stock_layout)


def make_fit():
    strings = b"data\0algo\0value\0"
    block = bytearray()
    def token(x):
        block.extend(struct.pack(">I", x))
    def node(name):
        token(1)
        block.extend(name.encode() + b"\0")
        block.extend(b"\0" * (-len(block) % 4))
    def prop(name, data):
        token(3)
        block.extend(struct.pack(">II", len(data), strings.index(name.encode() + b"\0")))
        block.extend(data)
        block.extend(b"\0" * (-len(block) % 4))
    node("")
    node("images")
    for name, data in (("kernel-1", b"synthetic kernel"), ("fdt-1", b"synthetic fdt")):
        node(name)
        prop("data", data)
        node("hash-1")
        prop("algo", b"sha256\0")
        prop("value", hashlib.sha256(data).digest())
        token(2)
        token(2)
    token(2)
    token(2)
    token(9)
    so = 56  # 40-byte FDT header + terminated reserve map.
    ss = so + len(block)
    return struct.pack(">10I", 0xD00DFEED, ss + len(strings), so, ss, 40, 17, 16, 0,
                       len(strings), len(block)) + b"\0" * 16 + block + strings


def repair_header(h):
    struct.pack_into("<I", h, 0xA4, zlib.crc32(h[:0xA4]))
    struct.pack_into("<I", h, 0x1FC, zlib.crc32(h[:0x1FC]))
    return bytes(h)


def make_parts(model="SR7110", prefix=None):
    fit = make_fit()
    k = fe.KERNEL_MAGIC + b"\x42" * 16 + fit
    k += b"\xff" * (fe.LEN_KERNEL - len(k))
    payload = b"hsqs" + b"synthetic root descriptor span" * 37
    root = payload
    root += b"\xff" * (-len(root) % fe.EB_SIZE)  # Padding is outside the CRC span.
    h = bytearray(b"\xff" * fe.LEN_HEADER)
    h[0x6C:0x78] = f"ZXSLC {model}".encode()
    for off, value in ((0x30, fe.OFF_HEADER), (0x34, len(fit)), (0x38, fe.HDR_KERNEL_OFF), (0x3C, zlib.crc32(fit)),
                       (0x40, len(payload)), (0x44, fe.HDR_ROOTFS_OFF), (0x48, zlib.crc32(payload)),
                       (0x98, zlib.crc32(prefix) if prefix else 0x12345678), (0x1F4, 4)):
        struct.pack_into("<I", h, off, value)
    return k, root, repair_header(h)


def mtd_fixture():
    # Deliberately shuffled numbering; every physical byte is accounted for.
    parts = [dict(dev="/dev/mtd13", name="bootloader", size=0x800000, erasesize=fe.EB_SIZE),
             dict(dev="/dev/mtd2", name="kernel1", size=fe.MTD_SLOT_SIZE, erasesize=fe.EB_SIZE),
             dict(dev="/dev/mtd19", name="kernel2", size=fe.MTD_SLOT_SIZE, erasesize=fe.EB_SIZE),
             dict(dev="/dev/mtd4", name="Plugin", size=fe.PLUGIN_LEN, erasesize=fe.EB_SIZE)]
    offsets = dict(zip((p["dev"] for p in parts), (0, fe.STOCK_A_PHY_BASE, fe.STOCK_B_PHY_BASE, fe.PLUGIN_PHY)))
    text = "dev: size erasesize name\n" + "".join(f'{p["dev"][5:]}: {p["size"]:08x} {p["erasesize"]:08x} "{p["name"]}"\n' for p in parts)
    return parts, offsets, text


VS = "curverBootStartPhyAddr: 0x800000\ncurrentverphyaddr: 0x980000\ncurverheaderaddr: 0x33e0000\nbackverheaderaddr: 0x60e0000\n"


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)
        self.k, self.r, self.h = make_parts()
        for name, data in (("B-kernel-test.bin", self.k), ("B-root-test.bin", self.r), ("B-header-LAST-test.bin", self.h)):
            (self.path / name).write_bytes(data)
        self.bundle = fe.FirmwareBundle("test", "manual", "test", kernel_path=self.path / "B-kernel-test.bin",
                                       root_path=self.path / "B-root-test.bin", header_path=self.path / "B-header-LAST-test.bin")

    def test_authentic_header_fields_and_models(self):
        for model in ("SR7110", "SR7115"):
            _, _, hdr = make_parts(model)
            hi = fe.parse_header_bytes(hdr)
            self.assertTrue(hi.is_valid)
            self.assertEqual(hi.profile_id, model)
            self.assertEqual(hi.board_magic, f"ZXSLC {model}")
            self.assertEqual(hi.kernel_offset, fe.HDR_KERNEL_OFF)
            self.assertEqual(hi.rootfs_offset, 0x780314)
            self.assertEqual(hi.version_serial, 4)
            self.assertEqual(hi.uboot_prefix_crc32, 0x12345678)  # Arbitrary; no magic prefix allowlist.
        h = bytearray(self.h)
        h[0x6C:0x78] = b"ZXSLC SR9999"
        self.assertFalse(fe.parse_header_bytes(repair_header(h)).is_valid)
        for off in (0x35, 0xA4, 0x1FC):
            h = bytearray(self.h)
            h[off] ^= 1
            self.assertFalse(fe.parse_header_bytes(h).is_valid)
        with self.assertRaises(ValueError):
            fe.parse_header_bytes(self.h[:512])

    def test_descriptor_root_crc_and_preserved_envelope(self):
        rep = fe.validate_bundle(self.bundle)
        self.assertTrue(rep.ok, rep.errors)
        self.assertTrue(rep.rootfs_match and rep.kernel_match)
        # Payload starts directly at byte 0 (ROOT_ENVELOPE=0); padding must remain FF.
        root = bytearray(self.r)
        root[-1] ^= 1
        self.bundle.root_path.write_bytes(root)
        self.assertFalse(fe.validate_bundle(self.bundle).ok)
        root[-1] ^= 1
        root[8] ^= 1
        self.bundle.root_path.write_bytes(root)
        self.assertFalse(fe.validate_bundle(self.bundle).ok)

    def test_stripped_root_wrong_offset_and_span_rejected(self):
        self.bundle.root_path.write_bytes(b"bad!" + self.r[4:])
        self.assertFalse(fe.validate_bundle(self.bundle).ok)
        self.bundle.root_path.write_bytes(self.r)
        for off, value in ((0x40, len(self.r)), (0x40, 0), (0x44, fe.OFF_ROOTFS)):
            h = bytearray(self.h)
            struct.pack_into("<I", h, off, value)
            self.bundle.header_path.write_bytes(repair_header(h))
            self.assertFalse(fe.validate_bundle(self.bundle).ok)

    def test_encrypted_payload_crc_alone_cannot_pass(self):
        data = bytearray(self.k)
        data[0x20:0x24] = b"\x55" * 4
        h = bytearray(self.h)
        klen = struct.unpack_from("<I", h, 0x34)[0]
        struct.pack_into("<I", h, 0x3C, zlib.crc32(data[0x20:0x20 + klen]))
        self.bundle.kernel_path.write_bytes(data)
        self.bundle.header_path.write_bytes(repair_header(h))
        rep = fe.validate_bundle(self.bundle)
        self.assertFalse(rep.ok)
        self.assertTrue(any("key" in e for e in rep.errors))

    def test_fit_hash_and_malformed_bounds(self):
        fit = make_fit()
        fe.verify_plain_fit(fit)
        for offset in (4, 8, 12, 16, 20, 32, 36):
            buf = bytearray(fit)
            struct.pack_into(">I", buf, offset, 0xFFFFFFFC)
            with self.assertRaises(ValueError):
                fe.verify_plain_fit(buf)
        bad = fit.replace(b"synthetic kernel", b"synthetic Kernel")
        with self.assertRaises(ValueError):
            fe.verify_plain_fit(bad)
        for length in (0, 39, 57, len(fit) - 1):
            with self.assertRaises(ValueError):
                fe.verify_plain_fit(fit[:length])

    def test_missing_fit_hash_rejected(self):
        with self.assertRaises(ValueError):
            fe.verify_plain_fit(make_fit().replace(b"hash-1", b"hash-x"))

    def test_serial_and_overflow(self):
        same, serial, bumped = fe.adapt_header_serial(self.h, 3)
        self.assertEqual(same, self.h)
        self.assertFalse(bumped)
        adapted, serial, bumped = fe.adapt_header_serial(self.h, 10)
        self.assertTrue(bumped)
        self.assertEqual(serial, 11)
        hi = fe.parse_header_bytes(adapted)
        self.assertTrue(hi.is_valid)
        self.assertEqual(hi.inner_crc32_stored, fe.parse_header_bytes(self.h).inner_crc32_stored)
        with self.assertRaises(ValueError):
            fe.adapt_header_serial(self.h, 0xFFFFFFFF)

    def test_raw_slicing_exact_root_and_header_with_gaps_preserved(self):
        prefix = b"\x92" * fe.LEN_PREFIX
        k, r, h = make_parts(prefix=prefix)
        raw = bytearray(b"\xff" * fe.MTD_SLOT_SIZE)
        raw[:fe.LEN_PREFIX] = prefix
        raw[fe.OFF_KERNEL:fe.OFF_KERNEL + len(k)] = k
        raw[fe.OFF_ROOTFS:fe.OFF_ROOTFS + len(r)] = r
        raw[fe.OFF_HEADER:fe.OFF_HEADER + len(h)] = h
        raw[fe.OFF_ROOTFS + fe.LEN_ROOTFS_MAX:fe.OFF_HEADER] = b"\x39" * (fe.OFF_HEADER - fe.OFF_ROOTFS - fe.LEN_ROOTFS_MAX)
        raw_path = self.path / "B-FINAL-test.raw"
        raw_path.write_bytes(raw)
        b = fe.FirmwareBundle("raw", "raw45", "raw", raw_path=raw_path)
        rep = fe.validate_bundle(b)
        self.assertTrue(rep.ok, rep.errors)
        kp, rp, hp = fe.materialize_bundle_parts(b, self.path / "sliced")
        self.assertEqual(kp.read_bytes(), k)
        self.assertEqual(hp.read_bytes(), h)
        root_part = rp.read_bytes()
        self.assertEqual(root_part[:len(r)], r)
        self.assertEqual(len(root_part), fe.LEN_ROOTFS_MAX)
        self.assertEqual(root_part[:4], b"hsqs")
        raw[0] ^= 1
        raw_path.write_bytes(raw)
        self.assertFalse(fe.validate_bundle(b).ok)
        with self.assertRaises(ValueError):
            fe.materialize_bundle_parts(b, self.path / "invalid")

    def test_discovery_pairs_exact_tags_only(self):
        bundles = fe.discover_firmware_bundles(self.path)
        self.assertEqual(len(bundles), 1)
        self.assertTrue(fe.validate_bundle(bundles[0]).ok)
        self.bundle.root_path.rename(self.path / "B-root-other.bin")
        self.assertIsNone(fe.discover_firmware_bundles(self.path)[0].root_path)

    def test_raw_wrong_size_and_legacy_source_rejected(self):
        raw_path = self.path / "wrong.raw"
        raw_path.write_bytes(b"\0" * fe.EB_SIZE)
        self.assertFalse(fe.validate_bundle(fe.FirmwareBundle("bad", "raw45", "bad", raw_path=raw_path)).ok)
        self.assertFalse(fe.validate_bundle(fe.FirmwareBundle("bad", "unknown", "bad")).ok)


class GeometryTests(unittest.TestCase):
    def test_dynamic_mtd_resolution(self):
        parts, offsets, text = mtd_fixture()
        parsed = parse_proc_mtd(text)
        self.assertEqual(parsed, parts)
        layout = resolve_stock_layout(parsed, offsets)
        self.assertEqual(layout["kernel2"]["dev"], "/dev/mtd19")
        self.assertEqual(layout["Plugin"]["size"], 0x1E00000)

    def test_geometry_failures(self):
        parts, offsets, text = mtd_fixture()
        for name in ("kernel1", "kernel2", "Plugin"):
            wrong = [dict(p) for p in parts]
            next(p for p in wrong if p["name"] == name)["size"] += fe.EB_SIZE
            with self.assertRaises(ValueError):
                resolve_stock_layout(wrong, offsets)
        wrong = dict(offsets)
        wrong["/dev/mtd19"] += fe.EB_SIZE
        with self.assertRaises(ValueError):
            resolve_stock_layout(parts, wrong)
        with self.assertRaises(ValueError):
            resolve_stock_layout(parts, {})
        with self.assertRaises(ValueError):
            parse_proc_mtd(text + 'mtd1: 02d00000 00020000 "kernel2"\n')
        with self.assertRaises(ValueError):
            parse_proc_mtd('mtd2: broken "kernel2"')

    def test_slot_evidence_consistency_no_fallback(self):
        self.assertEqual(resolve_header_offsets(parse_versionstates(VS)), (fe.OFF_HEADER, fe.OFF_HEADER, "A"))
        for text in ("", VS.replace("0x800000", "0x3500000"), VS.replace("0x33e0000", "0x33e0001"),
                     VS.replace("0x60e0000", "0x6100000")):
            with self.assertRaises(ValueError):
                resolve_header_offsets(parse_versionstates(text))
        with self.assertRaises(ValueError):
            parse_versionstates(VS + "curverheaderaddr: 0x33e0000\n")


class CollectorTests(unittest.TestCase):
    def test_collection_uses_dynamic_names_and_preserves_header_fields(self):
        parts, offsets, mtd = mtd_fixture()
        k, r, h = make_parts()
        class FakeSSH:
            is_connected = True
            def exec_cmd(self, cmd, timeout=30):
                return 0, f"===MTD===\n{mtd}===VERSTATES===\n{VS}===OFFSETS===\n" + "".join(f"{dev[5:]} {off}\n" for dev, off in offsets.items()), ""
            def download_dd_stream(self, dev, out, bs=fe.EB_SIZE, count=None, skip=0):
                if skip == fe.OFF_HEADER // fe.EB_SIZE:
                    data = h
                elif skip == fe.LEN_PREFIX // fe.EB_SIZE:
                    data = k[:fe.EB_SIZE]
                else:
                    data = b"\xff" * (bs * count)
                out.write_bytes(data)
                return len(data), hashlib.sha256(data).hexdigest(), zlib.crc32(data)
        with tempfile.TemporaryDirectory() as td:
            result = collect_stock_profile(FakeSSH(), Path(td), CollectOptions(include_fdt=False))
            self.assertTrue(result.success, result.error)
            with zipfile.ZipFile(result.zip_path) as archive:
                profile = json.loads(archive.read("profile.json"))
                self.assertFalse(profile["production_qualified"])
                self.assertEqual(profile["model"], "SR7110")
                self.assertEqual(profile["header_a"]["rootfs_offset"], 0x780314)
                self.assertEqual(profile["files"]["slotB-prefix.bin"]["device"], "/dev/mtd19")
                self.assertEqual(archive.read("slotA-header.bin"), h)
                self.assertNotIn("protected-a.bin", archive.namelist())

    def test_unknown_layout_collects_no_binary(self):
        ssh = Mock(is_connected=True)
        ssh.exec_cmd.return_value = (0, "===MTD===\n", "")
        with tempfile.TemporaryDirectory() as td:
            result = collect_stock_profile(ssh, Path(td))
        self.assertFalse(result.success)
        ssh.download_dd_stream.assert_not_called()


class SSHGatesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            import ssh_flasher
            cls.module = ssh_flasher
        except ModuleNotFoundError as exc:
            raise unittest.SkipTest(f"SSH dependency unavailable: {exc}")

    def test_prefix_and_switch_api_disabled_without_remote_calls(self):
        client = self.module.SR7110SSHClient()
        client.exec_cmd = Mock(side_effect=AssertionError("Unexpected router call"))
        probe = self.module.DeviceProbeResult(can_flash_b=True, profile_id="SR7110")
        self.assertFalse(client.install_web_uboot(probe).success)
        self.assertFalse(client.install_web_uboot(probe, dry_run=True).success)
        self.assertFalse(client.switch_stock_b_to_a()[0])
        self.assertFalse(client.switch_immortalwrt_to_stock()[0])
        client.exec_cmd.assert_not_called()

    def test_flash_is_blocked_even_with_forged_ready_probe(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td)
            k, r, h = make_parts()
            for name, data in (("k", k), ("r", r), ("h", h)):
                (path / name).write_bytes(data)
            bundle = fe.FirmwareBundle("test", "manual", "test", kernel_path=path / "k", root_path=path / "r", header_path=path / "h")
            client = self.module.SR7110SSHClient()
            client.client = Mock()
            client.client.get_transport.return_value.is_active.return_value = True
            client.exec_cmd = Mock(side_effect=AssertionError("Unexpected router call"))
            probe = self.module.DeviceProbeResult(can_flash_b=True, profile_id="SR7110", b_prefix_crc32="12345678")
            for mode in ("full", "rootfs_only", "header_only"):
                for dry in (False, True):
                    result = client.execute_flash(bundle, probe, self.module.FlashOptions(mode=mode, dry_run=dry))
                    self.assertFalse(result.success)
                    self.assertEqual(result.message, self.module.QUALIFICATION_BLOCKER)
            probe.b_prefix_crc32 = "87654321"
            self.assertIn("differs", client.execute_flash(bundle, probe, self.module.FlashOptions()).message)
            client.exec_cmd.assert_not_called()


class WebUbootMatchingTests(unittest.TestCase):
    def test_find_matching_web_uboot_accepts_interrupted_prefix_via_hdr_crc(self):
        import tempfile
        from unittest.mock import patch
        import ssh_flasher

        real_asset = Path(__file__).resolve().parents[1] / "assets" / "UBOOT-B-PREFIX-WEB-SR7110-3B7.bin"
        if real_asset.is_file():
            # Known SR7110 3B7 Web U-Boot asset has CRC32=805b36c3; simulate interrupted live prefix (e2a34a49)
            matched = ssh_flasher.find_matching_web_uboot(
                "sr7110",
                "e2a34a49",
                extra_crcs=["805b36c3", "805b36c3"],
            )
            self.assertIsNotNone(matched)
            data = matched.read_bytes()
            self.assertEqual(zlib.crc32(data) & 0xFFFFFFFF, 0x805B36C3)
            self.assertIn(b"SR71WEB1", data)
            return

        # Clean source checkout omits binary U-Boot blobs; test matching via frozen _MEIPASS assets dir.
        with tempfile.TemporaryDirectory() as tmp:
            assets_dir = Path(tmp) / "assets"
            assets_dir.mkdir(parents=True)
            synth = (b"\xff" * 0x100) + b"SR71WEB1" + (b"\x00" * (ssh_flasher.LEN_PREFIX - 0x108))
            cand = assets_dir / "UBOOT-B-PREFIX-WEB-SR7110-SYNTH.bin"
            cand.write_bytes(synth)
            expected_crc = f"{zlib.crc32(synth) & 0xFFFFFFFF:08x}"
            with patch.object(sys, "frozen", True, create=True), patch.object(sys, "_MEIPASS", tmp, create=True):
                matched = ssh_flasher.find_matching_web_uboot(
                    "sr7110",
                    "e2a34a49",
                    extra_crcs=[expected_crc, expected_crc],
                )
                self.assertEqual(matched, cand)


if __name__ == "__main__":
    unittest.main()
