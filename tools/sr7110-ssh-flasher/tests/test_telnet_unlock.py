"""Unit & mock-transport tests for ZTE config.bin Telnet unlocker and Dropbear SSH deployer."""
from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import secrets
import shutil
import socketserver
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

TOOL_DIR = Path(__file__).resolve().parents[1]
if str(TOOL_DIR) not in sys.path:
    sys.path.insert(0, str(TOOL_DIR))

import cli  # noqa: E402
import telnet_unlock as tu  # noqa: E402
import zte_config_unlock as zcu  # noqa: E402


def _synthetic_xml(wan: str = "0", enabled: str = "0", product: str = "SR7110", lan_ip: str = "192.168.5.1") -> bytes:
    pwd = secrets.token_hex(12)
    return (
        '<?xml version="1.0" encoding="UTF-8"?><DB>'
        f'<Tbl name="DevInfo"><Row No="0"><DM name="ProductName" val="{product}"/></Row></Tbl>'
        f'<Tbl name="BrInfo"><Row No="0"><DM name="IPAddr" val="{lan_ip}"/></Row></Tbl>'
        '<Tbl name="Other"><Row No="0"><DM name="TS_Enable" val="0"/></Row></Tbl>'
        '<Tbl name="TelnetCfg" RowCount="1"><Row No="0">'
        f'<DM name="TS_Enable" val="{enabled}"/><DM name="Lan_Enable" val="{enabled}"/>'
        f'<DM name="Wan_Enable" val="{wan}"/><DM name="TS_Port" val="23"/>'
        f'<DM name="TS_UName" val="root"/><DM name="TS_UPwd" val="{pwd}"/>'
        '<DM name="Max_Con_Num" val="5"/></Row></Tbl></DB>'
    ).encode("utf-8")


def _tar_gz_bytes(members: list[tuple[str, bytes, int]]) -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as archive:
        for name, data, mode in members:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = mode
            archive.addfile(info, io.BytesIO(data))
    return out.getvalue()


class ZteConfigUnlockTests(unittest.TestCase):
    def test_sr7110_and_sr7410_auto_decode_and_surgical_patch(self):
        for profile_id in ("sr7110", "sr7410"):
            with self.subTest(profile_id=profile_id):
                prof = zcu.MODEL_PROFILES[profile_id]
                xml = _synthetic_xml(product=profile_id.upper())
                meta = zcu.ZteConfigMeta(
                    profile_id=profile_id,
                    profile_label=str(prof["label"]),
                    payload_type=4,
                    key_str=str(prof["key"]),
                    iv_str=str(prof["iv"]),
                )
                binary = zcu.encode_zte_config(xml, meta)
                decoded_xml, detected_meta = zcu.decode_zte_config(binary, model="auto")
                self.assertEqual(decoded_xml, xml)
                self.assertEqual(detected_meta.profile_id, profile_id)

                modified, changes = zcu.patch_telnet_lan_only(decoded_xml)
                self.assertEqual(len(changes), 2)
                expected = xml.replace(b'name="Lan_Enable" val="0"', b'name="Lan_Enable" val="1"')
                tstart = expected.index(b'<Tbl name="TelnetCfg"')
                expected = expected[:tstart] + expected[tstart:].replace(
                    b'name="TS_Enable" val="0"', b'name="TS_Enable" val="1"'
                )
                self.assertEqual(modified, expected)

    def test_outer_header_signature_type2_and_type0_roundtrips(self):
        xml = _synthetic_xml()
        cases = [
            zcu.ZteConfigMeta(
                profile_id="sig",
                profile_label="sig",
                payload_type=4,
                key_str="ZXHNH298QKey02710010",
                iv_str="ZXHNH298QIv02710010",
                signature=b"ZXHN H298Q",
                include_outer_header=True,
                outer_little_endian=True,
                outer_version=0x1234,
                zlib_level=6,
            ),
            zcu.ZteConfigMeta(
                profile_id="ecb",
                profile_label="ecb",
                payload_type=2,
                key_str="Renjx%2$CjM",
                iv_str="",
                include_unencrypted_length=True,
            ),
            zcu.ZteConfigMeta(
                profile_id="plain",
                profile_label="plain",
                payload_type=0,
                key_str="",
                iv_str="",
            ),
        ]
        for idx, meta in enumerate(cases):
            with self.subTest(case=idx):
                binary = zcu.encode_zte_config(xml, meta)
                dec, det_meta = zcu.decode_zte_config(
                    binary,
                    model="custom" if meta.payload_type == 2 else "auto",
                    key=meta.key_str if meta.payload_type == 2 else None,
                )
                self.assertEqual(dec, xml)
                self.assertEqual(zcu.encode_zte_config(dec, det_meta), binary)

    def test_unlock_config_file_outputs_and_no_password_leak(self):
        xml = _synthetic_xml(lan_ip="192.168.5.1")
        prof = zcu.MODEL_PROFILES["sr7110"]
        meta = zcu.ZteConfigMeta(
            profile_id="sr7110",
            profile_label=str(prof["label"]),
            payload_type=4,
            key_str=str(prof["key"]),
            iv_str=str(prof["iv"]),
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "config.bin"
            original_bin = zcu.encode_zte_config(xml, meta)
            src.write_bytes(original_bin)
            out_dir = root / "out"
            res = zcu.unlock_config_file(src, out_dir, model="auto")
            self.assertEqual(res.unlocked_xml, out_dir / "config-telnet-lan-only.xml")
            redec, _ = zcu.decode_zte_config(res.unlocked_bin.read_bytes(), model="sr7110")
            info = zcu.extract_telnet_info(redec)
            self.assertEqual((info.ts_enable, info.lan_enable, info.wan_enable), ("1", "1", "0"))
            self.assertEqual(info.lan_ip_hint, "192.168.5.1")
            self.assertNotIn(info.password, res.report_path.read_text(encoding="utf-8"))
            with self.assertRaises(FileExistsError):
                zcu.unlock_config_file(src, out_dir, model="auto")

    def test_reject_wan_telnet_duplicate_entities_and_corruption(self):
        with self.assertRaisesRegex(ValueError, "WAN"):
            zcu.patch_telnet_lan_only(_synthetic_xml(wan="1"))
        self.assertEqual(zcu.patch_telnet_lan_only(_synthetic_xml(enabled="1"))[1], [])

        dup_xml = _synthetic_xml().replace(b"</Row></Tbl></DB>", b'<DM name="TS_Enable" val="0"/></Row></Tbl></DB>')
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            zcu.patch_telnet_lan_only(dup_xml)

        prof = zcu.MODEL_PROFILES["sr7110"]
        meta = zcu.ZteConfigMeta("sr7110", "sr7110", 4, str(prof["key"]), str(prof["iv"]))
        with self.assertRaisesRegex(ValueError, "entities"):
            zcu.decode_zte_config(zcu.encode_zte_config(b'<!DOCTYPE DB [<!ENTITY x "y">]>' + _synthetic_xml(), meta))
        with self.assertRaisesRegex(ValueError, "BAMC"):
            zcu.decode_zte_config(b"BAMC12345678")

        good = zcu.encode_zte_config(_synthetic_xml(), meta)
        for bad in (b"\0" + good[1:], good + b"x", good[:-1], good[:72] + bytes([good[72] ^ 1]) + good[73:]):
            with self.assertRaises((ValueError, struct.error)):
                zcu.decode_zte_config(bad)

    def test_cli_unlock_config(self):
        prof = zcu.MODEL_PROFILES["sr7110"]
        meta = zcu.ZteConfigMeta("sr7110", "sr7110", 4, str(prof["key"]), str(prof["iv"]))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "config.bin"
            src.write_bytes(zcu.encode_zte_config(_synthetic_xml(), meta))
            rc = cli.main(["unlock-config", "--in-file", str(src), "--out-dir", str(root / "out"), "--model", "sr7110"])
            self.assertEqual(rc, 0)
            self.assertTrue((root / "out" / "config-telnet-lan-only.bin").is_file())


class TelnetShellAndDeployerTests(unittest.TestCase):
    def _mock_telnet_server(self, *, good_user: str, good_pw: str, uid: str = "0", remote_files: dict[str, bytes] | None = None):
        secret_pw = good_pw
        files = remote_files or {}
        last_commands: list[str] = []

        class Handler(socketserver.StreamRequestHandler):
            @staticmethod
            def _strip_iac(raw: bytes) -> bytes:
                out = bytearray()
                i = 0
                while i < len(raw):
                    if raw[i] == 255 and i + 2 < len(raw) and raw[i + 1] in (251, 252, 253, 254):
                        i += 3
                        continue
                    out.append(raw[i])
                    i += 1
                return bytes(out)

            def _read_clean_line(self) -> str:
                while True:
                    raw = self.rfile.readline()
                    if not raw:
                        return ""
                    txt = self._strip_iac(raw).decode("utf-8", "replace").strip()
                    if txt or raw.endswith((b"\n", b"\r")):
                        return txt

            def handle(self):
                # Send RFC 854 IAC negotiation bytes before login prompt.
                self.wfile.write(bytes([255, 253, 24, 255, 251, 1, 255, 250, 24, 1, 255, 240]))
                self.wfile.write(b"Router login: ")
                self.wfile.flush()
                user = self._read_clean_line()
                self.wfile.write(b"Password: ")
                self.wfile.flush()
                pw = self._read_clean_line()
                if user != good_user or pw != secret_pw:
                    self.wfile.write(b"Login incorrect\r\n")
                    self.wfile.flush()
                    return
                self.wfile.write(b"# ")
                self.wfile.flush()
                while True:
                    line = self._read_clean_line()
                    if not line:
                        break
                    last_commands.append(line)
                    # Extract start/end token format used by ZteTelnetShell.run()
                    start_tok = line.split("'\\n", 1)[1].split("\\n'", 1)[0]
                    end_tok = line.rsplit("'\\n", 1)[1].split(":%s", 1)[0]
                    cmd = line.split("\\n'; ", 1)[1].split("; _ztet_rc=", 1)[0]
                    rc = 0
                    out = ""
                    if cmd == "id -u":
                        out = uid
                    elif cmd.startswith("wc -c < "):
                        path = cmd.split("< ", 1)[1].strip("'\"")
                        out = str(len(files[path]))
                    elif cmd.startswith("hexdump -v -s "):
                        parts = cmd.split()
                        off, cnt = int(parts[3]), int(parts[5])
                        path = parts[-1].strip("'\"")
                        out = files[path][off : off + cnt].hex()
                    elif cmd.startswith("wget -q -O "):
                        _, rhs = cmd.split("wget -q -O ", 1)
                        target, url = rhs.rsplit(" ", 1)
                        target = target.strip("'\"")
                        url = url.strip("'\"")
                        files[target] = urllib.request.urlopen(url, timeout=5).read()
                    elif cmd == "fail_with_secret":
                        rc = 1
                        out = f"leaked={secret_pw}"
                    self.wfile.write(f"\r\n{start_tok}\r\n{out}\r\n{end_tok}:{rc}\r\n# ".encode("utf-8"))
                    self.wfile.flush()

        class Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True

        srv = Server(("127.0.0.1", 0), Handler)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        return srv, last_commands

    def test_raw_socket_telnet_iac_hexdump_and_redaction(self):
        pw = "P@" + secrets.token_hex(6)
        payload_blob = os.urandom(40000) + b"\xff\x00telnet-edge-bytes"
        srv, _ = self._mock_telnet_server(good_user="admin", good_pw=pw, remote_files={"/var/sample.bin": payload_blob})
        try:
            port = srv.server_address[1]
            with self.assertRaisesRegex(tu.RemoteError, "认证失败"):
                tu.ZteTelnetShell("127.0.0.1", port, "admin", "wrong")

            with tu.ZteTelnetShell("127.0.0.1", port, "admin", pw) as sh:
                self.assertEqual(sh.read_file("/var/sample.bin"), payload_blob)
                with self.assertRaises(tu.RemoteError) as ctx:
                    sh.run("fail_with_secret")
                self.assertNotIn(pw, str(ctx.exception))
        finally:
            srv.shutdown()
            srv.server_close()

        srv_nonroot, _ = self._mock_telnet_server(good_user="guest", good_pw=pw, uid="1000")
        try:
            with self.assertRaisesRegex(tu.RemoteError, "UID 0"):
                tu.ZteTelnetShell("127.0.0.1", srv_nonroot.server_address[1], "guest", pw)
        finally:
            srv_nonroot.shutdown()
            srv_nonroot.server_close()

    def test_ephemeral_http_transfer_and_token_isolation(self):
        pw = secrets.token_hex(8)
        payload = b"DROPBEAR_TEST_ARCHIVE_" + os.urandom(2048)
        srv, _ = self._mock_telnet_server(good_user="root", good_pw=pw)
        try:
            with tu.ZteTelnetShell("127.0.0.1", srv.server_address[1], "root", pw) as sh:
                tu.transfer_payload_via_http(sh, "127.0.0.1", "127.0.0.1", payload, "/var/payload.tar.gz")
                with tu.ephemeral_payload_http(payload, "127.0.0.1", "127.0.0.1") as url:
                    wrong = url.rsplit("/", 2)[0] + "/wrong/payload.tar.gz"
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(wrong, timeout=5)
                    self.assertEqual(ctx.exception.code, 404)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_runtime_builder_guards_and_dlspeed_boot_hook(self):
        bad_ipk = _tar_gz_bytes([("./data.tar.gz", _tar_gz_bytes([("../../evil", b"x", 0o755), ("./opt/sbin/dropbear", b"OK", 0o755)]), 0o644)])
        self.assertEqual(tu.extract_ipk_allowlist(bad_ipk), {"sbin/dropbear": b"OK"})

        with self.assertRaisesRegex(ValueError, "SHA256 mismatch"):
            tu.relocate_pinned_elf("sbin/dropbear", b"not-real-dropbear")

        archive = tu.write_deterministic_tar_gz(
            {
                "install.sh": b"#!/bin/sh\n",
                "sbin/dropbear": b"elf",
                "lib/ld-2.27.so": b"ld",
                "lib/libc-2.27.so": b"libc",
                "authorized_keys": b"ssh-ed25519 AAAA\n",
                "settings.conf": b"SSH_PORT='22'\n",
                "VERSION": b"sr7110-ssh-toolkit-2-ram\n",
            },
            {"lib/ld-linux-aarch64.so.1": "ld-2.27.so"},
        )
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tf:
            for m in tf:
                self.assertEqual((m.uid, m.gid, m.mtime), (0, 0, 0))
            self.assertEqual(tf.getmember("install.sh").mode, 0o755)
            self.assertEqual(tf.getmember("sbin/dropbear").mode, 0o755)
            self.assertEqual(tf.getmember("lib/ld-2.27.so").mode, 0o755)
            self.assertEqual(tf.getmember("lib/libc-2.27.so").mode, 0o755)
            self.assertEqual(tf.getmember("authorized_keys").mode, 0o600)
            self.assertEqual(tf.getmember("settings.conf").mode, 0o600)
            self.assertEqual(tf.getmember("VERSION").mode, 0o644)

        for cdir in (TOOL_DIR / "dist" / "cache" / "entware", TOOL_DIR / "cache" / "entware"):
            if tu.check_ssh_cache_status(cdir)[0]:
                full_raw = tu.build_ssh_runtime_bytes(
                    mode="ram",
                    base_dir=tu.RAM_BASE_DIR,
                    authorized_key_bytes=b"ssh-ed25519 AAAA\n",
                    lan_ip="192.168.5.1",
                    ssh_port=22,
                    cache_dir=cdir,
                )
                with tarfile.open(fileobj=io.BytesIO(full_raw), mode="r:gz") as tf:
                    lib_members = [m for m in tf if m.isfile() and m.name.startswith("lib/")]
                    self.assertGreater(len(lib_members), 0)
                    for m in lib_members:
                        self.assertEqual(m.mode & 0o111, 0o111, f"{m.name} must be executable")
                break

        # Stock boot bundle guard
        with self.assertRaisesRegex(ValueError, "未在|不在已验证白名单"):
            tu.make_dlspeed_boot_bundle(b"invalid", "/Plugin/sr7110-ssh", allow_untested_stock=False)

        orig_mon = b"#!/bin/sh\necho stock\n"
        stock = _tar_gz_bytes([(tu.DLSPEED_MONITOR_MEMBER, orig_mon, 0o750), ("dlspeed_rt/bin", b"123", 0o640)])
        patched = tu.make_dlspeed_boot_bundle(stock, "/Plugin/sr7110-ssh", allow_untested_stock=True)
        with tarfile.open(fileobj=io.BytesIO(patched), mode="r:gz") as tf:
            mon = tf.extractfile(tu.DLSPEED_MONITOR_MEMBER).read()
            self.assertIn(b"/Plugin/sr7110-ssh/start.sh", mon)
            self.assertTrue(mon.endswith(orig_mon))
            self.assertEqual(tf.getmember(tu.DLSPEED_MONITOR_MEMBER).mode, 0o750)
            self.assertEqual(tf.extractfile("dlspeed_rt/bin").read(), b"123")

        bad_layout = _tar_gz_bytes([("../escape", b"x", 0o644), (tu.DLSPEED_MONITOR_MEMBER, orig_mon, 0o755)])
        with self.assertRaisesRegex(ValueError, "非预期路径"):
            tu.make_dlspeed_boot_bundle(bad_layout, "/Plugin/sr7110-ssh", allow_untested_stock=True)

    def test_generated_posix_scripts_syntax(self):
        sh_bin = shutil.which("sh")
        for mode, base in (("ram", tu.RAM_BASE_DIR), ("plugin", "/Plugin/sr7110-ssh")):
            scripts = tu.generate_router_scripts(base, mode)
            self.assertEqual(set(scripts), {"install.sh", "start.sh", "stop.sh", "boot.sh", "uninstall.sh"})
            start_txt = scripts["start.sh"].decode("utf-8")
            self.assertIn("-D /var/zse/dropbear", start_txt)
            self.assertIn("/var/zse/shells", start_txt)
            self.assertIn("/var/zse/passwd", start_txt)
            self.assertIn("root:x:0:0:root", start_txt)
            self.assertIn("/var/zse/dropbear/authorized_keys", start_txt)
            for name, content in scripts.items():
                self.assertNotIn(b"\r", content, f"{name} must be LF only")
                if sh_bin:
                    res = subprocess.run([sh_bin, "-n"], input=content, capture_output=True)
                    self.assertEqual(res.returncode, 0, f"{mode}/{name}: {res.stderr.decode()}")

    @unittest.skipUnless(
        importlib.util.find_spec("cryptography") is not None and importlib.util.find_spec("paramiko") is not None,
        "cryptography or paramiko unavailable",
    )
    def test_pure_python_ed25519_keygen_paramiko_load(self):
        import paramiko
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ed25519

        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "keys"
            priv, pub_bytes = tu.ensure_ed25519_client_keypair(d)
            pkey = paramiko.Ed25519Key.from_private_key_file(str(priv))
            self.assertEqual(pkey.get_name(), "ssh-ed25519")
            self.assertTrue(pub_bytes.decode().startswith(f"ssh-ed25519 {pkey.get_base64()}"))

            # Encrypted user-supplied private key should raise a clear passphrase error.
            enc_key = ed25519.Ed25519PrivateKey.generate()
            enc_priv = Path(tmp) / "enc_ed25519"
            enc_pub = Path(tmp) / "enc_ed25519.pub"
            enc_priv.write_bytes(
                enc_key.private_bytes(
                    encoding=serialization.Encoding.PEM,
                    format=serialization.PrivateFormat.OpenSSH,
                    encryption_algorithm=serialization.BestAvailableEncryption(b"secret-pass"),
                )
            )
            enc_pub.write_bytes(
                enc_key.public_key().public_bytes(
                    encoding=serialization.Encoding.OpenSSH,
                    format=serialization.PublicFormat.OpenSSH,
                )
            )
            with self.assertRaisesRegex(ValueError, "口令密码"):
                tu.ensure_ed25519_client_keypair(d, public_key_path=enc_pub, identity_path=enc_priv)

    def test_open_lan_tcp_socket_does_not_fall_through_to_tun(self):
        from unittest import mock

        fake_sock = mock.MagicMock()
        fake_sock.connect.side_effect = ConnectionRefusedError("closed")

        with mock.patch.object(tu, "find_same_subnet_local_ip", return_value="192.168.5.42"), \
             mock.patch.object(tu.socket, "socket", return_value=fake_sock), \
             mock.patch.object(tu.socket, "create_connection") as create_conn:
            with self.assertRaises(ConnectionRefusedError):
                tu.open_lan_tcp_socket("192.168.5.1", 22, timeout=2.0)

        fake_sock.bind.assert_called_once_with(("192.168.5.42", 0))
        fake_sock.connect.assert_called_once_with(("192.168.5.1", 22))
        fake_sock.close.assert_called_once()
        create_conn.assert_not_called()


if __name__ == "__main__":
    unittest.main()
