"""SR7110/SR7115 SSH transport, hardware probing, backup & Header-last flash orchestration."""
from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import re
import shlex
import socket
import struct
import sys
import tempfile
import time
import zlib
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

try:
    import paramiko
except ModuleNotFoundError:
    paramiko = None  # Offline validation/gate tests do not require paramiko.

from firmware_engine import (
    EB_SIZE,
    LEN_PREFIX,
    OFF_HEADER,
    STOCK_PROFILES,
    FirmwareBundle,
    materialize_bundle_parts,
    validate_bundle,
)
from telnet_unlock import open_lan_tcp_socket

REMOTE_WORK_DIR = "/tmp/sr7110_flash"
REMOTE_BIN_PATH = f"{REMOTE_WORK_DIR}/sr7110_flash_b"
QUALIFICATION_BLOCKER = (
    "Production firmware writes and flash dry-run require explicit operator qualification "
    "confirmation (confirm_qualified=True)."
)
LogCb = Callable[[str, str], None]
ProgressCb = Callable[[str, float, str], None]


@dataclasses.dataclass
class DeviceProbeResult:
    connected: bool = False
    os_mode: str = "unknown"  # "stock_a" | "stock_b" | "immortalwrt_b" | "unknown"
    os_summary: str = ""
    uname: str = ""
    arch: str = ""
    uid: int = -1
    proc_mtd: str = ""
    tmp_free_mib: int = 0
    best_work_dir: str = "/tmp"
    best_work_free_mib: int = 0
    soft_version: str = ""
    hard_version: str = ""
    profile_id: str = ""
    profile_label: str = ""
    off_header: int = OFF_HEADER
    active_slot: str = "unknown"
    cur_phy: str = ""
    cur_hdr: str = ""
    tags_dev: str = ""
    wifi_dev: str = ""
    kernel2_dev: str = ""
    kernel1_dev: str = ""
    plugin_dev: str = ""
    kernel2_geometry_ok: bool = False
    b_prefix_crc32: str = ""
    a_hdr_prefix_crc32: str = ""
    b_hdr_prefix_crc32: str = ""
    b_prefix_sha256: str = ""
    a_sha256: str = ""
    b_prefix_ok: bool = False
    kernel2_bad_blocks: int = -1
    first_bad_off: str = ""
    a_header_valid: bool = False
    a_serial: int = 0
    b_header_valid: bool = False
    b_serial: int = 0
    a_kernel_encrypted: bool = False
    immortal_switch_ready: bool = False
    immortal_switch_msg: str = ""
    immortal_wifi_summary: str = ""
    can_flash_b: bool = False
    block_reason: str = QUALIFICATION_BLOCKER
    raw_versionstates: str = ""


@dataclasses.dataclass
class FlashOptions:
    mode: str = "full"  # "full" | "rootfs_only" | "header_only"
    backup_before_flash: bool = True
    reset_plugin: bool = False
    allow_encrypted: bool = False
    dry_run: bool = False
    confirm_qualified: bool = False
    aes_key: Optional[bytes] = None
    backup_root_dir: Optional[Path] = None


@dataclasses.dataclass
class FlashResult:
    success: bool
    dry_run: bool
    message: str
    backup_dir: Optional[Path] = None
    elapsed_sec: float = 0.0
    lines: list[str] = dataclasses.field(default_factory=list)


def get_embedded_flasher_path() -> Path:
    candidates: list[Path] = []
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        candidates.append(Path(sys._MEIPASS) / "assets" / "sr7110_flash_b")
    here = Path(__file__).resolve().parent
    candidates.append(here / "assets" / "sr7110_flash_b")
    candidates.append(Path.cwd() / "assets" / "sr7110_flash_b")
    path = next((p for p in candidates if p.is_file()), None)
    if not path:
        raise FileNotFoundError("未找到内置 ARM64 静态刷写程序 assets/sr7110_flash_b，请先运行 build.ps1")
    elf = path.read_bytes()
    if len(elf) < 64 or elf[:6] != b"\x7fELF\x02\x01" or struct.unpack_from("<H", elf, 18)[0] != 183:
        raise ValueError("Bundled target helper must be little-endian ELF64 AArch64")
    return path


def find_matching_web_uboot(
    profile_id: str,
    prefix_crc32: str,
    extra_crcs: Optional[list[str]] = None,
) -> Optional[Path]:
    assets_dirs: list[Path] = []
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        assets_dirs.append(Path(sys._MEIPASS) / "assets")
    assets_dirs.append(Path(__file__).resolve().parent / "assets")
    want_crcs: set[int] = set()
    for raw in [prefix_crc32, *(extra_crcs or [])]:
        if raw:
            try:
                val = int(raw, 16) & 0xFFFFFFFF
                if val:
                    want_crcs.add(val)
            except ValueError:
                pass
    if not want_crcs:
        return None
    for adir in assets_dirs:
        if not adir.is_dir():
            continue
        for cand in sorted(adir.glob(f"UBOOT-B-PREFIX-WEB-{profile_id.upper()}*.bin")):
            try:
                if cand.stat().st_size == LEN_PREFIX:
                    data = cand.read_bytes()
                    if (zlib.crc32(data) & 0xFFFFFFFF) in want_crcs and b"SR71WEB1" in data:
                        return cand
            except OSError:
                pass
    return None


class SR7110SSHClient:
    def __init__(self, log_cb: Optional[LogCb] = None):
        self.client: Optional[paramiko.SSHClient] = None
        self.host, self.port, self.username = "", 22, "root"
        self._log_cb = log_cb
        self._last_connect_args: Optional[tuple] = None

    def log(self, level: str, msg: str) -> None:
        if self._log_cb:
            self._log_cb(level, msg)

    @property
    def is_connected(self) -> bool:
        tr = self.client.get_transport() if self.client else None
        return bool(tr and tr.is_active())

    def connect(
        self,
        host: str,
        port: int = 22,
        username: str = "root",
        password: Optional[str] = None,
        key_filename: Optional[str] = None,
        timeout: float = 12.0,
        expected_host_key: Optional[str] = None,
    ) -> None:
        if paramiko is None:
            raise RuntimeError("请先安装 paramiko 以启用 SSH 连接")
        self.disconnect()
        self.host, self.port, self.username = host.strip(), int(port), username.strip()
        client = paramiko.SSHClient()
        pinned_b64 = ""
        pinned_type = "ssh-ed25519"
        if expected_host_key:
            parts = expected_host_key.strip().split()
            if len(parts) < 2:
                raise ValueError("Invalid expected_host_key format")
            pinned_type, pinned_b64 = parts[0], parts[1]

            class _PinnedHostKeyPolicy(paramiko.MissingHostKeyPolicy):
                def missing_host_key(self, client_obj, hostname, key):
                    if key.get_name() != pinned_type or key.get_base64() != pinned_b64:
                        raise paramiko.SSHException(
                            f"SSH 主机公钥校验失败 (expected {pinned_type} {pinned_b64[:16]}..., "
                            f"got {key.get_name()} {key.get_base64()[:16]}...)"
                        )

            client.set_missing_host_key_policy(_PinnedHostKeyPolicy())
        else:
            client.load_system_host_keys()
            client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        kwargs: dict = {
            "hostname": self.host,
            "port": self.port,
            "username": self.username,
            "timeout": timeout,
            "banner_timeout": timeout,
            "auth_timeout": timeout,
            "look_for_keys": False,
            "allow_agent": False,
        }
        if key_filename:
            kwargs["key_filename"] = key_filename
            if password:
                kwargs["passphrase"] = password
        else:
            kwargs["password"] = password or ""

        self.log("CMD", f"正在连接 SSH {self.username}@{self.host}:{self.port} ...")
        sock = open_lan_tcp_socket(self.host, self.port, timeout=timeout)
        try:
            client.connect(sock=sock, **kwargs)
        except paramiko.AuthenticationException:
            try:
                sock.close()
            except OSError:
                pass
            if key_filename:
                sock2 = open_lan_tcp_socket(self.host, self.port, timeout=timeout)
                try:
                    kwargs["disabled_algorithms"] = {"pubkeys": []}
                    client.connect(sock=sock2, **kwargs)
                except Exception:
                    try:
                        sock2.close()
                    except OSError:
                        pass
                    raise
            else:
                raise
        except Exception:
            try:
                sock.close()
            except OSError:
                pass
            raise
        tr = client.get_transport()
        if expected_host_key and tr:
            rk = tr.get_remote_server_key()
            if rk.get_name() != pinned_type or rk.get_base64() != pinned_b64:
                client.close()
                raise paramiko.SSHException("SSH 远端主机公钥与已固定公钥不一致")
        tr.set_keepalive(10)
        self.client = client
        self._last_connect_args = (self.host, self.port, self.username, password, key_filename, timeout, expected_host_key)
        self.log("PASS", f"SSH 已连接: {self.username}@{self.host}:{self.port}")

    def _reconnect_if_needed(self) -> bool:
        if self.is_connected:
            return True
        if not self._last_connect_args:
            return False
        host, port, username, password, key_filename, timeout, expected_host_key = self._last_connect_args
        self.log("WARN", f"SSH 已断开，正在尝试自动重连 {username}@{host}:{port} ...")
        try:
            self.connect(
                host,
                port,
                username,
                password=password,
                key_filename=key_filename,
                timeout=timeout,
                expected_host_key=expected_host_key,
            )
            return True
        except Exception as exc:
            self.log("ERROR", f"自动重连失败: {exc}")
            return False

    def disconnect(self) -> None:
        if self.client:
            try:
                self.client.close()
            except Exception:
                pass
            self.client = None
            self.log("INFO", "SSH 连接已断开")

    def exec_cmd(self, cmd: str, timeout: float = 30.0) -> tuple[int, str, str]:
        if not self.is_connected or not self.client:
            raise RuntimeError("SSH 未连接")
        _, stdout, stderr = self.client.exec_command(cmd, timeout=timeout)
        out = stdout.read().decode("utf-8", errors="replace")
        err = stderr.read().decode("utf-8", errors="replace")
        return stdout.channel.recv_exit_status(), out, err

    def upload_file_stream(
        self,
        local_path: Path,
        remote_path: str,
        progress_cb: Optional[Callable[[int, int, float], None]] = None,
        max_retries: int = 3,
    ) -> str:
        if not self.is_connected or not self.client:
            raise RuntimeError("SSH 未连接")
        total = local_path.stat().st_size
        remote_dir = os.path.dirname(remote_path).replace("\\", "/")
        last_err: Optional[Exception] = None

        for attempt in range(1, max_retries + 1):
            if attempt > 1:
                self.log("WARN", f"重试上传 {local_path.name} ({attempt}/{max_retries})...")
                time.sleep(1.5)
                if not self._reconnect_if_needed():
                    raise RuntimeError(f"SSH 自动重连失败: {last_err}")

            rc, _, err = self.exec_cmd(f"mkdir -p {shlex.quote(remote_dir)}", timeout=15)
            if rc != 0:
                raise RuntimeError(f"创建远端目录失败: {err.strip()}")

            tr = self.client.get_transport() if self.client else None
            if not tr or not tr.is_active():
                last_err = RuntimeError("SSH 传输层未激活")
                continue

            chan = tr.open_session(timeout=20)
            chan.settimeout(45.0)
            chan.exec_command(f"cat > {shlex.quote(remote_path)}")

            h_sha = hashlib.sha256()
            h_md5 = hashlib.md5()
            sent = 0
            t0 = time.monotonic()
            last_report = t0
            err_bytes = b""

            try:
                with local_path.open("rb") as f:
                    while True:
                        chunk = f.read(16384)
                        if not chunk:
                            break
                        h_sha.update(chunk)
                        h_md5.update(chunk)
                        chan.sendall(chunk)
                        sent += len(chunk)
                        while chan.recv_stderr_ready():
                            err_bytes += chan.recv_stderr(4096)
                        now = time.monotonic()
                        if progress_cb and (now - last_report >= 0.12 or sent == total):
                            speed_mb = (sent / 1048576.0) / max(now - t0, 0.001)
                            progress_cb(sent, total, speed_mb)
                            last_report = now

                chan.shutdown_write()
                deadline = time.monotonic() + 30.0
                while not chan.exit_status_ready() and time.monotonic() < deadline:
                    if chan.recv_stderr_ready():
                        err_bytes += chan.recv_stderr(4096)
                    time.sleep(0.02)
                while chan.recv_stderr_ready():
                    err_bytes += chan.recv_stderr(4096)
                rc = chan.recv_exit_status() if chan.exit_status_ready() else -1
                chan.close()
                if rc != 0:
                    err_txt = err_bytes.decode("utf-8", errors="replace").strip()
                    raise RuntimeError(f"远端写入失败 ({remote_path}, rc={rc}): {err_txt or '无 stderr'}")
            except Exception as exc:
                try:
                    while chan.recv_stderr_ready():
                        err_bytes += chan.recv_stderr(4096)
                except Exception:
                    pass
                try:
                    chan.close()
                except Exception:
                    pass
                err_txt = err_bytes.decode("utf-8", errors="replace").strip()
                last_err = RuntimeError(f"上传中断 ({sent}/{total} B): {exc}" + (f" | {err_txt}" if err_txt else ""))
                if any(k in err_txt.lower() for k in ("no space", "read-only", "permission denied")):
                    raise last_err
                if attempt < max_retries:
                    self.log("WARN", f"{last_err}")
                    continue
                raise last_err

            local_sha = h_sha.hexdigest()
            local_md5 = h_md5.hexdigest()
            rc, out, _ = self.exec_cmd(
                "PATH=/sbin:/usr/sbin:/bin:/usr/bin:$PATH; "
                f"if command -v sha256sum >/dev/null 2>&1; then echo SHA256 $(sha256sum {shlex.quote(remote_path)} | awk '{{print $1}}'); "
                f"elif command -v md5sum >/dev/null 2>&1; then echo MD5 $(md5sum {shlex.quote(remote_path)} | awk '{{print $1}}'); "
                f"else echo SIZE $(wc -c < {shlex.quote(remote_path)}); fi",
                timeout=60,
            )
            line = out.strip()
            if line.startswith("SHA256 ") and line.split()[1].lower() == local_sha.lower():
                return local_sha
            if line.startswith("MD5 ") and line.split()[1].lower() == local_md5.lower():
                return local_sha
            if line.startswith("SIZE ") and int(line.split()[1]) == total:
                return local_sha
            last_err = RuntimeError(f"远端文件校验不一致: {line}")
            if attempt < max_retries:
                continue
            raise last_err

        raise last_err or RuntimeError("上传文件失败")

    def ensure_remote_flasher(self) -> str:
        self.upload_file_stream(get_embedded_flasher_path(), REMOTE_BIN_PATH)
        rc, _, err = self.exec_cmd(f"chmod 700 {shlex.quote(REMOTE_BIN_PATH)}")
        if rc:
            raise RuntimeError(err)
        return REMOTE_BIN_PATH

    def _stream_cmd_to_file(self, cmd: str, local_out: Path) -> tuple[int, int, str, int, str]:
        if not self.is_connected or not self.client:
            raise RuntimeError("SSH 未连接")
        chan = self.client.get_transport().open_session(timeout=30)
        chan.settimeout(60)
        chan.exec_command(cmd)
        local_out.parent.mkdir(parents=True, exist_ok=True)
        sha, crc, total = hashlib.sha256(), 0, 0
        err_chunks: list[bytes] = []
        try:
            with local_out.open("wb") as dst:
                while data := chan.recv(65536):
                    dst.write(data)
                    sha.update(data)
                    crc = zlib.crc32(data, crc)
                    total += len(data)
                    while chan.recv_stderr_ready():
                        err_chunks.append(chan.recv_stderr(4096))
            while chan.recv_stderr_ready():
                err_chunks.append(chan.recv_stderr(4096))
            return chan.recv_exit_status(), total, sha.hexdigest(), crc & 0xFFFFFFFF, b"".join(err_chunks).decode("utf-8", errors="replace").strip()
        finally:
            chan.close()

    def download_dd_stream(
        self,
        dev_path: str,
        local_out: Path,
        bs: int = EB_SIZE,
        count: Optional[int] = None,
        skip: int = 0,
    ) -> tuple[int, str, int]:
        if bs <= 0 or skip < 0 or (count is not None and count <= 0):
            raise ValueError("Invalid read range")
        args = f"if={shlex.quote(dev_path)} bs={bs} skip={skip}"
        if count is not None:
            args += f" count={count}"
        cmd_dd = (
            "PATH=/sbin:/usr/sbin:/bin:/usr/bin:$PATH; "
            f"if command -v dd >/dev/null 2>&1; then dd {args} 2>/dev/null; "
            f"elif command -v busybox >/dev/null 2>&1; then busybox dd {args} 2>/dev/null; "
            "else exit 127; fi"
        )
        rc, size, sha, crc, err = self._stream_cmd_to_file(cmd_dd, local_out)
        expected = bs * count if count is not None else None
        if rc or not size or (expected is not None and size != expected):
            helper = self.ensure_remote_flasher()
            rc, size, sha, crc, err = self._stream_cmd_to_file(
                f"{shlex.quote(helper)} dump {shlex.quote(dev_path)} {skip * bs} {expected or 0}",
                local_out,
            )
        if rc or not size or (expected is not None and size != expected):
            raise RuntimeError(f"读取 {dev_path} 失败: size={size}, err={err}")
        return size, sha, crc

    def probe_device(self) -> DeviceProbeResult:
        res = DeviceProbeResult(connected=self.is_connected)
        if not self.is_connected:
            res.block_reason = "SSH 未连接"
            return res

        self.log("INFO", "开始路由器环境与 128MiB SPI-NAND 安全体检...")
        rc, out, _ = self.exec_cmd(
            "echo '===UID==='; id -u 2>/dev/null; "
            "echo '===ARCH==='; uname -m 2>/dev/null; "
            "echo '===UNAME==='; uname -a 2>/dev/null; "
            "echo '===MTD==='; cat /proc/mtd 2>/dev/null; "
            "echo '===OPENWRT==='; cat /etc/openwrt_release 2>/dev/null; "
            "echo '===SOFTVER==='; cat /proc/zte/verinfo/softVersion 2>/dev/null; "
            "echo '===HARDVER==='; cat /proc/zte/verinfo/hardVersion 2>/dev/null; "
            "echo '===VERSTATES==='; cat /proc/zte/verinfo/versionstates 2>/dev/null; "
            "echo '===DFTMP==='; df -k /tmp 2>/dev/null | tail -n 1",
            timeout=25,
        )
        sections: dict[str, str] = {}
        cur = ""
        for line in out.splitlines():
            m = re.match(r"^===([A-Z0-9_]+)===$", line.strip())
            if m:
                cur = m[1]
                sections[cur] = ""
            elif cur:
                sections[cur] += line + "\n"

        try:
            res.uid = int(sections.get("UID", "-1").strip().splitlines()[0])
        except Exception:
            res.uid = -1
        res.arch = sections.get("ARCH", "").strip()
        res.uname = sections.get("UNAME", "").strip()
        res.proc_mtd = sections.get("MTD", "").strip()
        res.soft_version = sections.get("SOFTVER", "").strip()
        res.hard_version = sections.get("HARDVER", "").strip()
        res.raw_versionstates = sections.get("VERSTATES", "").strip()
        df_parts = sections.get("DFTMP", "").strip().split()
        if len(df_parts) >= 4 and df_parts[3].isdigit():
            res.tmp_free_mib = int(df_parts[3]) // 1024
            res.best_work_free_mib = res.tmp_free_mib

        openwrt_rel = sections.get("OPENWRT", "")
        if "ImmortalWrt" in openwrt_rel or "OpenWrt" in openwrt_rel or '"b_header"' in res.proc_mtd:
            res.os_mode = "immortalwrt_b"
            res.active_slot = "B"
            m_desc = re.search(r"DISTRIB_DESCRIPTION='([^']+)'", openwrt_rel)
            desc = m_desc.group(1) if m_desc else "ImmortalWrt (SR7110 B 槽)"
            res.os_summary = desc
            _, sw_out, sw_err = self.exec_cmd("/usr/sbin/sr7110-switch-stock --check 2>&1", timeout=10)
            res.immortal_switch_msg = (sw_out + sw_err).strip()
            res.immortal_switch_ready = "OK:" in res.immortal_switch_msg
            _, wifi_out, _ = self.exec_cmd("iwinfo 2>/dev/null | grep -E 'ESSID|Channel|Bit Rate' | head -n 6", timeout=10)
            res.immortal_wifi_summary = wifi_out.strip()
            res.can_flash_b = False
            res.block_reason = "当前运行在 ImmortalWrt B 槽，严禁原地覆盖；请先切回原厂 A 槽后再刷写。"
            self.log("WARN", res.block_reason)
            return res

        if res.uid != 0 or res.arch != "aarch64":
            res.block_reason = f"需要 root (uid=0, 当前={res.uid}) 且架构为 aarch64 (当前={res.arch})"
            self.log("ERROR", res.block_reason)
            return res

        try:
            helper = self.ensure_remote_flasher()
            rc, out, err = self.exec_cmd(f"{shlex.quote(helper)} probe", timeout=120)
            if rc:
                raise ValueError(err.strip() or f"probe rc={rc}")
            data = json.loads(out.strip().splitlines()[-1])
            if data.get("profile_id") not in STOCK_PROFILES:
                raise ValueError(f"未知设备板型: {data.get('profile_id')!r}")
            for key in ("kernel1_dev", "kernel2_dev", "plugin_dev"):
                if not re.fullmatch(r"/dev/mtd[0-9]+", data.get(key, "")):
                    raise ValueError(f"无效的 MTD 设备路径: {key}={data.get(key)!r}")
                setattr(res, key, data[key])
            for key in ("tags_dev", "wifi_dev"):
                val = data.get(key, "")
                if re.fullmatch(r"/dev/mtd[0-9]+", val):
                    setattr(res, key, val)
            res.profile_id = res.profile_label = data["profile_id"]
            res.soft_version = data.get("soft_version", "") or res.soft_version
            res.hard_version = data.get("hard_version", "") or res.hard_version
            try:
                res.off_header = int(str(data.get("off_header", f"0x{OFF_HEADER:08x}")), 0)
            except ValueError:
                res.off_header = OFF_HEADER
            res.active_slot = data["active_slot"]
            res.cur_phy = data.get("cur_phy", "")
            res.cur_hdr = data.get("cur_hdr", "")
            res.kernel2_geometry_ok = data.get("geometry_ok") is True
            res.kernel2_bad_blocks = int(data.get("bad_blocks", -1))
            res.first_bad_off = data.get("first_bad_off", "")
            res.b_prefix_crc32 = data["b_prefix_crc32"]
            res.a_hdr_prefix_crc32 = data.get("a_hdr_prefix_crc32", "")
            res.b_hdr_prefix_crc32 = data.get("b_hdr_prefix_crc32", "")
            res.b_prefix_sha256 = data["b_prefix_sha256"]
            res.b_prefix_ok = bool(res.b_prefix_crc32)
            res.a_sha256 = data["a_sha256"]
            res.a_header_valid = data.get("a_header_valid") is True
            res.b_header_valid = data.get("b_header_valid") is True
            res.a_serial = int(data["a_serial"])
            res.b_serial = int(data["b_serial"])
            res.a_kernel_encrypted = bool(data.get("a_kernel_encrypted", False))
            res.tmp_free_mib = int(data.get("tmp_free_mib", res.tmp_free_mib))
            res.best_work_dir = data.get("best_work_dir", "/tmp") or "/tmp"
            res.best_work_free_mib = int(data.get("best_work_free_mib", res.tmp_free_mib))

            if res.active_slot == "B":
                res.os_mode = "stock_b"
                res.os_summary = f"{res.profile_id} 原厂系统 {res.soft_version}（运行在 B 槽）"
                res.can_flash_b = False
                res.block_reason = "当前运行在原厂 B 槽 (0x03500000)，严禁原地擦写 kernel2！请先切回 A 槽。"
                self.log("WARN", res.block_reason)
                return res

            if res.active_slot != "A":
                res.os_mode = "unknown"
                res.os_summary = f"{res.profile_id} 原厂系统（槽位未知）"
                res.can_flash_b = False
                res.block_reason = f"无法确认当前处于 A 槽 (cur_phy={res.cur_phy}, cur_hdr={res.cur_hdr})"
                self.log("ERROR", res.block_reason)
                return res

            res.os_mode = "stock_a"
            res.os_summary = f"{res.profile_id} 原厂 {res.soft_version or 'Stock'} · A 槽运行中"
            if not res.kernel2_geometry_ok:
                res.block_reason = "128MiB SPI-NAND 分区几何校验未通过"
            elif not res.a_header_valid:
                res.block_reason = "A 槽校验头无效，保守拒绝写入"
            elif res.kernel2_bad_blocks != 0:
                res.block_reason = f"kernel2 检测到 {res.kernel2_bad_blocks} 个坏块 (首个 {res.first_bad_off})，保守中止"
            elif res.best_work_free_mib < 45:
                res.block_reason = f"可用临时空间不足 ({res.best_work_dir}: {res.best_work_free_mib} MiB < 45 MiB)"
            else:
                res.can_flash_b = True
                res.block_reason = ""
                self.log(
                    "PASS",
                    f"128MiB 硬件体检全部通过！型号={res.profile_id} ({res.soft_version or 'Stock'}) | "
                    f"Header=+0x{res.off_header:08x} | B前缀CRC={res.b_prefix_crc32} | "
                    f"坏块=0 | A序号={res.a_serial} | 暂存={res.best_work_dir} ({res.best_work_free_mib} MiB)",
                )
        except (OSError, RuntimeError, ValueError, KeyError) as exc:
            res.can_flash_b = False
            res.block_reason = f"原生只读体检失败: {exc}"
            self.log("ERROR", res.block_reason)
            if res.soft_version or res.hard_version:
                self.log("INFO", f"设备版本信息: soft={res.soft_version!r} hard={res.hard_version!r}")
            if res.proc_mtd:
                self.log("INFO", "路由器 /proc/mtd:\n" + res.proc_mtd)
        return res

    def backup_critical_partitions(
        self,
        probe: DeviceProbeResult,
        backup_root: Path,
        progress_cb: Optional[ProgressCb] = None,
    ) -> Path:
        if not probe.kernel1_dev or not probe.kernel2_dev or not probe.kernel2_geometry_ok:
            raise ValueError("备份需要先完成设备硬件布局体检")
        out_dir = backup_root / f"sr7110_{datetime.now():%Y%m%d_%H%M%S}"
        out_dir.mkdir(parents=True, exist_ok=False)
        items: list[tuple[str, str, Optional[int], int]] = []
        if probe.tags_dev:
            items.append(("tags.bin", probe.tags_dev, None, 0))
        if probe.wifi_dev:
            items.append(("wifi.bin", probe.wifi_dev, None, 0))
        hdr_skip = (probe.off_header or OFF_HEADER) // EB_SIZE
        items.extend([
            ("slotA-header.bin", probe.kernel1_dev, 1, hdr_skip),
            ("orig-b-prefix.bin", probe.kernel2_dev, LEN_PREFIX // EB_SIZE, 0),
            ("orig-b-header.bin", probe.kernel2_dev, 1, hdr_skip),
        ])
        manifest: dict = {
            "host": self.host,
            "profile_id": probe.profile_id,
            "off_header": f"0x{(probe.off_header or OFF_HEADER):08x}",
            "files": {},
        }
        self.log("INFO", f"正在流式备份关键只读分区到: {out_dir}")
        for idx, (name, dev, count, skip) in enumerate(items):
            if progress_cb:
                progress_cb("backup", idx / len(items), f"正在备份 {name} ({dev})...")
            size, sha, crc = self.download_dd_stream(dev, out_dir / name, count=count, skip=skip)
            manifest["files"][name] = dict(device=dev, bytes=size, sha256=sha, crc32=f"{crc:08x}")
            self.log("PASS", f"已备份 {name} ({size:,} B, CRC32={crc:08x})")
        (out_dir / "BACKUP-MANIFEST.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        if progress_cb:
            progress_cb("backup", 1.0, f"关键分区备份完成 ({len(items)} 项)")
        return out_dir

    def execute_flash(
        self,
        bundle: FirmwareBundle,
        probe: DeviceProbeResult,
        opts: FlashOptions,
        progress_cb: Optional[ProgressCb] = None,
    ) -> FlashResult:
        t_start = time.monotonic()
        if opts.mode not in ("full", "rootfs_only", "header_only"):
            return FlashResult(False, opts.dry_run, "Unknown flash mode")

        need_kernel = opts.mode == "full"
        need_rootfs = opts.mode in ("full", "rootfs_only")
        if progress_cb:
            progress_cb("verify_local", 0.1, "正在执行本地固件 CRC32/SHA256 交叉校验...")
        rep = validate_bundle(
            bundle,
            need_kernel,
            need_rootfs,
            aes_key=opts.aes_key,
            allow_unverified_encrypted=opts.allow_encrypted,
        )
        if not rep.ok:
            return FlashResult(False, opts.dry_run, "; ".join(rep.errors))
        hi = rep.header_info
        assert hi is not None
        try:
            if (
                not self.is_connected
                or probe.profile_id != hi.profile_id
                or int(probe.b_prefix_crc32, 16) != hi.uboot_prefix_crc32
            ):
                return FlashResult(False, opts.dry_run, "Live model/prefix differs from incoming valid Header")
        except ValueError:
            return FlashResult(False, opts.dry_run, "Missing live prefix CRC32")

        if not opts.confirm_qualified:
            return FlashResult(False, opts.dry_run, QUALIFICATION_BLOCKER)

        if not probe.can_flash_b:
            return FlashResult(False, opts.dry_run, f"安全门禁阻止刷写: {probe.block_reason}")
        if progress_cb:
            progress_cb("verify_local", 1.0, "本地固件交叉校验通过")

        backup_dir: Optional[Path] = None
        if opts.backup_before_flash:
            broot = opts.backup_root_dir or (Path.cwd() / "backups")
            try:
                backup_dir = self.backup_critical_partitions(probe, broot, progress_cb=progress_cb)
            except Exception as exc:
                return FlashResult(False, opts.dry_run, f"刷前关键分区备份失败，已中止: {exc}")

        stage_dir = f"{(probe.best_work_dir or '/tmp').rstrip('/')}/sr7110_flash"
        stage_bin = f"{stage_dir}/sr7110_flash_b"

        with tempfile.TemporaryDirectory(prefix="sr7110_slice_") as tmp_local:
            k_local, r_local, h_local = materialize_bundle_parts(
                bundle,
                Path(tmp_local),
                need_kernel=need_kernel,
                need_rootfs=need_rootfs,
                progress_cb=lambda m: self.log("INFO", m),
                aes_key=opts.aes_key,
                allow_unverified_encrypted=opts.allow_encrypted,
            )
            upload_plan: list[tuple[str, Path, str]] = [
                ("sr7110_flash_b", get_embedded_flasher_path(), stage_bin),
                ("B-header-LAST.bin", h_local, f"{stage_dir}/B-header-LAST.bin"),
            ]
            if need_kernel and k_local:
                upload_plan.append(("B-kernel.bin", k_local, f"{stage_dir}/B-kernel.bin"))
            if need_rootfs and r_local:
                upload_plan.append(("B-root.bin", r_local, f"{stage_dir}/B-root.bin"))

            total_upload = sum(p.stat().st_size for _, p, _ in upload_plan)
            uploaded = 0
            try:
                self.exec_cmd(f"rm -rf {shlex.quote(stage_dir)} && mkdir -p {shlex.quote(stage_dir)}", timeout=15)
                for label, lpath, rpath in upload_plan:
                    fsize = lpath.stat().st_size
                    self.log("INFO", f"正在上传 {label} ({fsize / 1048576:.2f} MiB) -> {rpath} ...")

                    def _on_chunk(sent: int, _ftot: int, speed: float, base=uploaded, lbl=label) -> None:
                        if progress_cb and total_upload > 0:
                            progress_cb("upload", min(1.0, (base + sent) / total_upload), f"上传 {lbl} · {speed:.1f} MB/s")

                    sha = self.upload_file_stream(lpath, rpath, progress_cb=_on_chunk)
                    uploaded += fsize
                    self.log("PASS", f"{label} 上传校验通过 (SHA256={sha[:16]}...)")
                self.exec_cmd(f"chmod 700 {shlex.quote(stage_bin)}", timeout=10)
            except Exception as exc:
                return FlashResult(False, opts.dry_run, f"上传阶段失败 (未触碰闪存): {exc}", backup_dir=backup_dir)

        if opts.mode == "header_only":
            cmd_parts = [stage_bin, "activate-header", "--header", f"{stage_dir}/B-header-LAST.bin"]
        else:
            cmd_parts = [
                stage_bin,
                "flash",
                "--header",
                f"{stage_dir}/B-header-LAST.bin",
                "--root",
                f"{stage_dir}/B-root.bin",
            ]
            if need_kernel:
                cmd_parts.extend(["--kernel", f"{stage_dir}/B-kernel.bin"])
            else:
                cmd_parts.append("--skip-kernel")
            if opts.reset_plugin and not opts.dry_run:
                cmd_parts.append("--reset-plugin")
        if opts.allow_encrypted or rep.kernel_encrypted:
            cmd_parts.append("--allow-encrypted")
        if opts.dry_run:
            cmd_parts.append("--dry-run")
        elif opts.confirm_qualified:
            cmd_parts.append("--confirm-qualified")

        full_cmd = " ".join(shlex.quote(p) for p in cmd_parts) + " 2>&1"
        self.log("CMD", f"执行原子刷写器: {full_cmd}")
        lines, rc = self._run_streaming_flasher(full_cmd, progress_cb)
        try:
            self.exec_cmd(f"rm -rf {shlex.quote(stage_dir)}", timeout=15)
        except Exception:
            pass

        elapsed = time.monotonic() - t_start
        if rc == 0:
            if progress_cb:
                progress_cb("done", 1.0, "全部完成")
            msg = (
                f"干跑预演全部通过（耗时 {elapsed:.1f}s，未写入闪存）"
                if opts.dry_run
                else f"B 槽固件原子刷写与全段回读校验全部 PASS（耗时 {elapsed:.1f}s）！请拔掉路由器电源 8~10 秒冷启动。"
            )
            return FlashResult(True, opts.dry_run, msg, backup_dir=backup_dir, elapsed_sec=elapsed, lines=lines)

        err_tail = next((x for x in reversed(lines) if x.startswith(("ABORT:", "ERROR:"))), f"刷写器返回错误码 {rc}")
        return FlashResult(False, opts.dry_run, err_tail, backup_dir=backup_dir, elapsed_sec=elapsed, lines=lines)

    def _run_streaming_flasher(self, full_cmd: str, progress_cb: Optional[ProgressCb]) -> tuple[list[str], int]:
        stage_labels = {
            "gate": ("flash", "硬件安全门禁校验"),
            "invalidate_header": ("flash", "擦除旧 B 槽校验头 (防砖起点)"),
            "kernel_erase": ("flash", "擦除 B 槽内核区 (+0x180000)"),
            "kernel_write": ("flash", "写入 B 槽内核 (+0x180000)"),
            "kernel_verify": ("flash", "回读校验内核 SHA256"),
            "rootfs_erase": ("flash", "擦除 B 槽 RootFS (+0x780000)"),
            "rootfs_write": ("flash", "写入 B 槽 RootFS (+0x780000)"),
            "rootfs_verify": ("flash", "回读校验 RootFS SHA256"),
            "plugin_erase": ("flash", "重置独立 Plugin/Overlay (30MiB)"),
            "uboot_write": ("flash", "写入 Web U-Boot 变更块"),
            "uboot_verify": ("flash", "全段回读校验 1.5MiB 前缀"),
            "commit_header": ("commit", "原子提交 B 槽校验头 (+0x2be0000)"),
        }
        tr = self.client.get_transport() if self.client else None
        if not tr:
            return ["ERROR: SSH transport inactive"], 1
        chan = tr.open_session(timeout=30)
        chan.exec_command(full_cmd)
        lines: list[str] = []
        buf = ""
        try:
            while True:
                if chan.recv_ready():
                    buf += chan.recv(4096).decode("utf-8", errors="replace")
                    while "\n" in buf:
                        line, buf = buf.split("\n", 1)
                        line = line.strip()
                        if not line:
                            continue
                        lines.append(line)
                        if line.startswith("PROGRESS|"):
                            parts = line.split("|", 4)
                            if len(parts) >= 4:
                                stg, d_s, t_s = parts[1], parts[2], parts[3]
                                done_i, tot_i = int(d_s or 0), max(int(t_s or 1), 1)
                                ui_stage, cn_label = stage_labels.get(stg, ("flash", stg))
                                if progress_cb:
                                    progress_cb(ui_stage, min(1.0, done_i / tot_i), f"{cn_label} ({done_i}/{tot_i})")
                        elif line.startswith(("PASS:", "GATE_PASS:", "FLASH_COMPLETE:", "DRYRUN_OK:", "DONE:")):
                            self.log("PASS", line)
                        elif line.startswith(("ERROR:", "ABORT:")):
                            self.log("ERROR", line)
                        else:
                            self.log("INFO", line)
                elif chan.exit_status_ready():
                    break
                else:
                    time.sleep(0.05)
            while chan.recv_ready():
                buf += chan.recv(4096).decode("utf-8", errors="replace")
            for rem in buf.splitlines():
                rem = rem.strip()
                if rem and not rem.startswith("PROGRESS|"):
                    lines.append(rem)
                    self.log("ERROR" if rem.startswith(("ERROR:", "ABORT:")) else "INFO", rem)
            rc = chan.recv_exit_status()
        finally:
            chan.close()
        return lines, rc

    def install_web_uboot(
        self,
        probe: DeviceProbeResult,
        dry_run: bool = False,
        prefix_path: Optional[Path] = None,
        confirm_qualified: bool = False,
        backup_root_dir: Optional[Path] = None,
        progress_cb: Optional[ProgressCb] = None,
    ) -> FlashResult:
        t_start = time.monotonic()
        if not confirm_qualified:
            return FlashResult(False, dry_run, "Prefix patching disabled: requires qualified Web U-Boot & operator confirmation")
        if not self.is_connected or not probe.can_flash_b or not probe.profile_id:
            return FlashResult(False, dry_run, f"安全门禁拦截: {probe.block_reason}")

        extra_crcs = [probe.b_hdr_prefix_crc32, probe.a_hdr_prefix_crc32]
        cand = prefix_path or find_matching_web_uboot(probe.profile_id, probe.b_prefix_crc32, extra_crcs)
        if not cand or not cand.is_file():
            return FlashResult(False, dry_run, "未找到匹配本机 B-prefix CRC32 的 SR7110/SR7115 Web U-Boot 二进制文件")
        pdata = cand.read_bytes()
        pcrc = zlib.crc32(pdata) & 0xFFFFFFFF
        allowed_crcs: set[int] = set()
        for raw in (probe.b_prefix_crc32, probe.b_hdr_prefix_crc32, probe.a_hdr_prefix_crc32):
            if raw:
                try:
                    val = int(raw, 16) & 0xFFFFFFFF
                    if val:
                        allowed_crcs.add(val)
                except ValueError:
                    pass
        if len(pdata) != LEN_PREFIX or pcrc not in allowed_crcs or b"SR71WEB1" not in pdata:
            want_str = "/".join(f"{c:08x}" for c in sorted(allowed_crcs))
            return FlashResult(
                False,
                dry_run,
                f"Web U-Boot 镜像无效: len={len(pdata)}, crc={pcrc:08x}, want={want_str}, marker={b'SR71WEB1' in pdata}",
            )

        backup_dir: Optional[Path] = None
        if backup_root_dir and not dry_run:
            backup_dir = self.backup_critical_partitions(probe, backup_root_dir, progress_cb=progress_cb)

        stage_dir = f"{(probe.best_work_dir or '/tmp').rstrip('/')}/sr7110_webuboot"
        stage_bin = f"{stage_dir}/sr7110_flash_b"
        stage_pfx = f"{stage_dir}/UBOOT-B-PREFIX-WEB.bin"
        try:
            self.exec_cmd(f"rm -rf {shlex.quote(stage_dir)} && mkdir -p {shlex.quote(stage_dir)}", timeout=15)
            self.upload_file_stream(get_embedded_flasher_path(), stage_bin)
            self.exec_cmd(f"chmod 700 {shlex.quote(stage_bin)}", timeout=10)
            self.upload_file_stream(
                cand,
                stage_pfx,
                progress_cb=lambda s, tot, spd: progress_cb("upload", min(1.0, s / max(tot, 1)), f"上传 Web U-Boot · {spd:.1f} MB/s")
                if progress_cb
                else None,
            )
        except Exception as exc:
            return FlashResult(False, dry_run, f"上传阶段失败: {exc}", backup_dir=backup_dir)

        cmd_parts = [stage_bin, "install-web-uboot", "--prefix", stage_pfx]
        cmd_parts.append("--dry-run" if dry_run else "--confirm-qualified")
        lines, rc = self._run_streaming_flasher(" ".join(shlex.quote(p) for p in cmd_parts) + " 2>&1", progress_cb)
        try:
            self.exec_cmd(f"rm -rf {shlex.quote(stage_dir)}", timeout=15)
        except Exception:
            pass
        elapsed = time.monotonic() - t_start
        if rc == 0:
            if progress_cb:
                progress_cb("done", 1.0, "Web U-Boot 安装完成")
            msg = (
                f"Web U-Boot 模拟校验通过（耗时 {elapsed:.1f}s，未写闪存）"
                if dry_run
                else f"SR7110 不死 Web U-Boot 安装成功（耗时 {elapsed:.1f}s）！请断电按住 Reset 键上电访问 http://192.168.5.1/"
            )
            return FlashResult(True, dry_run, msg, backup_dir=backup_dir, elapsed_sec=elapsed, lines=lines)
        err_tail = next((x for x in reversed(lines) if x.startswith(("ABORT:", "ERROR:"))), f"退出码 {rc}")
        return FlashResult(False, dry_run, err_tail, backup_dir=backup_dir, elapsed_sec=elapsed, lines=lines)

    def switch_immortalwrt_to_stock(self, confirm_qualified: bool = False) -> tuple[bool, str]:
        if not confirm_qualified or not self.is_connected:
            return False, "Slot switching disabled unless confirmed on a connected qualified device"
        self.log("CMD", "执行 /usr/sbin/sr7110-switch-stock --force-qualified --confirm ...")
        try:
            rc, out, err = self.exec_cmd(
                "/usr/sbin/sr7110-switch-stock --force-qualified --confirm", timeout=20
            )
            msg = (out + "\n" + err).strip()
            if rc == 0:
                self.log("PASS", "已擦除 B 槽校验头并触发重启，约 60 秒后进入原厂 A 系统")
                return True, msg or "已触发切回原厂 A 槽"
            return False, msg
        except (socket.timeout, EOFError) as exc:
            self.log("WARN", f"SSH 重启断开 ({exc})，路由器正在切回原厂 A 系统")
            return True, "设备已触发重启并断开 SSH，请等待约 60 秒进入原厂系统"

    def switch_stock_b_to_a(self, confirm_qualified: bool = False) -> tuple[bool, str]:
        if not confirm_qualified or not self.is_connected:
            return False, "Slot switching disabled unless confirmed on a connected qualified device"
        self.log("CMD", "执行原厂切槽命令 fw_flashing switch ...")
        rc, out, err = self.exec_cmd("fw_flashing switch 2>&1", timeout=20)
        msg = (out + "\n" + err).strip()
        if rc == 0:
            self.log("PASS", f"fw_flashing switch 成功: {msg}")
            return True, msg
        return False, msg
