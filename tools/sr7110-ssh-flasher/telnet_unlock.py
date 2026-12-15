"""Pure-Python Telnet shell, Dropbear SSH runtime builder, and one-click SSH deployer.

Reference & attribution:
  - OwnDing/zte-sr7410 (MIT License): isolated /var/zsl + /var/zse Entware
    Dropbear relocation, /var/pts newinstance devpts PTY fix, ephemeral LAN
    HTTP transfer with hexdump byte-for-byte read-back verification, and safe
    dlspeed_rt.tar.gz autostart hook.

Uses raw RFC 854 TCP sockets (no stdlib telnetlib or telnetlib3 needed, so it
works on Python 3.10 through 3.15+) and cryptography/paramiko (no ssh-keygen.exe
or curl required on Windows).
"""
from __future__ import annotations

import copy
import dataclasses
import gzip
import hashlib
import io
import ipaddress
import json
import os
import re
import secrets
import shlex
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.request
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path, PurePosixPath
from typing import Callable, Optional

try:
    import paramiko
except ModuleNotFoundError:
    paramiko = None

try:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519
    _HAS_CRYPTOGRAPHY = True
except ModuleNotFoundError:
    _HAS_CRYPTOGRAPHY = False

PRIVATE_NETWORKS = tuple(ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))

LIB_FILES = (
    "ld-2.27.so",
    "libc-2.27.so",
    "libcrypt-2.27.so",
    "libgcc_s.so.1",
    "libnss_dns-2.27.so",
    "libnss_files-2.27.so",
    "libresolv-2.27.so",
    "libutil-2.27.so",
)

LIB_LINKS = {
    "ld-linux-aarch64.so.1": "ld-2.27.so",
    "libc.so.6": "libc-2.27.so",
    "libcrypt.so.1": "libcrypt-2.27.so",
    "libnss_dns.so.2": "libnss_dns-2.27.so",
    "libnss_files.so.2": "libnss_files-2.27.so",
    "libresolv.so.2": "libresolv-2.27.so",
    "libutil.so.1": "libutil-2.27.so",
}

# Verified ELF hashes & equal-length relocation counts from OwnDing/zte-sr7410 ssh-deps-v1.
RELOCATION_PATCHES = {
    "sbin/dropbear": ("25ea272775127222a6106aee59e712e1a9b20a70e53a25e612a50dedeae39de4", 3, 3),
    "lib/libc-2.27.so": ("9a2ba6fdce4bb9053f1b1078fc524cb9cc0cb3c4386d07470085a59ad9af42c4", 2, 4),
    "lib/ld-2.27.so": ("9cf11983a8983de8f05aa0134ac0aafc6c34eb45138e8591cc397a6c09a3ab1c", 1, 3),
    "lib/libnss_files-2.27.so": ("ce798f87f78a35760019c4966da93dada813c9771735adeb51f6f782013de387", 0, 4),
}

STOCK_DLSPEED_SHA256S = {
    "a3cb1f4c29f1228f313b1b1f9385317fa8cc9cf58010c56b95acd10690eac241",
}

DLSPEED_MONITOR_MEMBER = "dlspeed_rt/dlspeed_monitor.sh"
RUN_DIR = "/var/zte-ssh-run"
RAM_BASE_DIR = "/var/zte-ssh"
CANDIDATE_PLUGIN_BASES = ("/Plugin/sr7110-ssh", "/Plugin/sr7410-ssh")
ALL_TOOLKIT_BASES = (*CANDIDATE_PLUGIN_BASES, RAM_BASE_DIR)
TOOLKIT_VERSION_PREFIX = "sr7110-ssh-toolkit-4"

LogCb = Callable[[str, str], None]


class RemoteError(RuntimeError):
    """Error during Telnet / remote SSH deployment or verification."""


def validate_rfc1918_lan_ip(value: str) -> str:
    try:
        addr = ipaddress.IPv4Address(value.strip())
    except ipaddress.AddressValueError as exc:
        raise ValueError(f"请输入合法的局域网 IPv4 地址: {value!r}") from exc
    if not any(addr in net for net in PRIVATE_NETWORKS):
        raise ValueError("安全限制：仅允许 RFC1918 局域网 IPv4 地址 (192.168.x.x / 10.x.x.x / 172.16-31.x.x)")
    return str(addr)


def validate_port(value: int | str) -> int:
    num = int(value)
    if not 1 <= num <= 65535:
        raise ValueError(f"端口号必须在 1..65535 之间: {value}")
    return num


def detect_local_bind_ip(router_ip: str, port: int = 23) -> str:
    local_ip = find_same_subnet_local_ip(router_ip)
    if local_ip:
        return local_ip
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.connect((router_ip, port))
        return sock.getsockname()[0]


def find_same_subnet_local_ip(host: str) -> Optional[str]:
    """Return a local host IPv4 in the same /24 subnet as RFC1918 host, bypassing VPN/TUN routes."""
    try:
        target = ipaddress.IPv4Address(host.strip())
    except ipaddress.AddressValueError:
        return None
    if not any(target in net for net in PRIVATE_NETWORKS):
        return None
    target_prefix = str(target).rsplit(".", 1)[0] + "."
    candidates: list[str] = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip_s = info[4][0]
            if ip_s.startswith(target_prefix) and ip_s != str(target):
                candidates.append(ip_s)
    except OSError:
        pass
    if not candidates and os.name == "nt":
        try:
            kw: dict = {"text": True, "errors": "replace", "timeout": 3}
            if hasattr(subprocess, "CREATE_NO_WINDOW"):
                kw["creationflags"] = subprocess.CREATE_NO_WINDOW
            out = subprocess.check_output(["ipconfig"], **kw)
            for ip_s in re.findall(r"(?:\d{1,3}\.){3}\d{1,3}", out):
                if ip_s.startswith(target_prefix) and ip_s != str(target) and not ip_s.endswith(".255"):
                    candidates.append(ip_s)
        except Exception:
            pass
    return candidates[0] if candidates else None


def open_lan_tcp_socket(host: str, port: int, timeout: float = 8.0) -> socket.socket:
    """Connect to host:port, binding to a same-/24 NIC IP first when present to avoid TUN interception."""
    local_ip = find_same_subnet_local_ip(host)
    if local_ip:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        try:
            sock.bind((local_ip, 0))
        except OSError:
            sock.close()
        else:
            try:
                sock.connect((host, int(port)))
                return sock
            except BaseException:
                sock.close()
                raise
    return socket.create_connection((host, int(port)), timeout=timeout)


def find_entware_lock_path() -> Path:
    candidates: list[Path] = []
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        candidates.append(Path(sys._MEIPASS) / "assets" / "entware.lock.json")
    here = Path(__file__).resolve().parent
    candidates.append(here / "assets" / "entware.lock.json")
    candidates.append(Path.cwd() / "assets" / "entware.lock.json")
    for p in candidates:
        if p.is_file():
            return p
    raise FileNotFoundError("未找到 assets/entware.lock.json")


def load_entware_lock() -> dict:
    return json.loads(find_entware_lock_path().read_text(encoding="utf-8"))


def default_ssh_cache_dir(base_dir: Optional[Path] = None) -> Path:
    if base_dir is not None:
        return Path(base_dir) / "cache" / "entware"
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent / "cache" / "entware"
    return Path(__file__).resolve().parent / "cache" / "entware"


# ---------------------------------------------------------------------------
# Pure-Python RFC 854 Telnet Shell (works on Python 3.10..3.15+)
# ---------------------------------------------------------------------------
_IAC = 255
_DONT = 254
_DO = 253
_WONT = 252
_WILL = 251
_SB = 250
_SE = 240


class ZteTelnetShell:
    """Minimal raw-socket RFC 854 Telnet shell with randomized command delimiters."""

    def __init__(self, host: str, port: int, user: str, password: str, timeout: float = 8.0):
        if any(c in (user + password) for c in ("\r", "\n", "\x00")):
            raise ValueError("Telnet 凭据不能包含换行或控制字符")
        self.host = host
        self.port = int(port)
        self.user = user
        self.password = password
        self._sock = open_lan_tcp_socket(self.host, self.port, timeout=timeout)
        self._buf = bytearray()
        self._iac_state = 0  # 0=data, 1=after IAC, 2=after DO/DONT/WILL/WONT, 3=in SB, 4=SB after IAC
        self._iac_cmd = 0
        self._eof = False

        try:
            idx, _, _ = self.expect([rb"(?i)(?:login|username):\s*"], timeout=timeout)
            if idx < 0:
                raise RemoteError("未检测到路由器 Telnet 登录提示 (login/username)")
            self._write_raw(user.encode("utf-8") + b"\r\n")

            idx, _, _ = self.expect([rb"(?i)password:\s*"], timeout=timeout)
            if idx < 0:
                raise RemoteError("未检测到 Telnet 密码提示 (password)")
            self._write_raw(password.encode("utf-8") + b"\r\n")

            idx, _, _ = self.expect(
                [
                    rb"(?m)(?:^|\n)[^\r\n]*[#$] ?$",
                    rb"(?i)login incorrect",
                    rb"(?i)login:",
                ],
                timeout=timeout,
            )
            if idx != 0:
                raise RemoteError("Telnet 账号或密码认证失败（已停止，不做自动重试）")
            if self.run("id -u", timeout=timeout).strip() != "0":
                raise RemoteError("需要 UID 0 (root) Telnet Shell")
        except BaseException:
            self.close()
            raise

    def _write_raw(self, data: bytes) -> None:
        self._sock.sendall(data)

    def _consume_chunk(self, chunk: bytes) -> None:
        replies = bytearray()
        for b in chunk:
            if self._iac_state == 0:
                if b == _IAC:
                    self._iac_state = 1
                else:
                    self._buf.append(b)
            elif self._iac_state == 1:
                if b == _IAC:
                    self._buf.append(_IAC)
                    self._iac_state = 0
                elif b in (_DO, _DONT, _WILL, _WONT):
                    self._iac_cmd = b
                    self._iac_state = 2
                elif b == _SB:
                    self._iac_state = 3
                else:
                    self._iac_state = 0
            elif self._iac_state == 2:
                if self._iac_cmd == _DO:
                    replies.extend((_IAC, _WONT, b))
                elif self._iac_cmd == _WILL:
                    replies.extend((_IAC, _DONT, b))
                self._iac_state = 0
            elif self._iac_state == 3:
                if b == _IAC:
                    self._iac_state = 4
            elif self._iac_state == 4:
                if b == _SE:
                    self._iac_state = 0
                elif b != _IAC:
                    self._iac_state = 3
        if replies:
            self._sock.sendall(bytes(replies))

    def expect(self, patterns: list[bytes], timeout: float = 30.0) -> tuple[int, Optional[re.Match[bytes]], bytes]:
        compiled = [re.compile(p) for p in patterns]
        deadline = time.monotonic() + timeout
        while True:
            data = bytes(self._buf)
            for idx, pat in enumerate(compiled):
                match = pat.search(data)
                if match is not None:
                    consumed = data[: match.end()]
                    del self._buf[: match.end()]
                    return idx, match, consumed
            if self._eof:
                del self._buf[:]
                return -1, None, data
            rem = deadline - time.monotonic()
            if rem <= 0:
                return -1, None, b""
            self._sock.settimeout(min(rem, 1.0))
            try:
                chunk = self._sock.recv(4096)
            except socket.timeout:
                continue
            if not chunk:
                self._eof = True
                continue
            self._consume_chunk(chunk)

    def run(self, command: str, timeout: float = 30.0) -> str:
        token = secrets.token_hex(12)
        start, end = "__START_" + token, "__END_" + token
        script = (
            "printf '\\n" + start + "\\n'; "
            + command
            + "; _ztet_rc=$?; printf '\\n" + end + ":%s\\n' \"$_ztet_rc\""
        )
        self._write_raw(script.encode("utf-8") + b"\r\n")
        pattern = rb"\r?\n" + end.encode("ascii") + rb":([0-9]+)\r?\n"
        idx, match, data = self.expect([pattern], timeout=timeout)
        if idx < 0 or match is None:
            raise RemoteError("Telnet 远端命令执行超时")
        starts = list(re.finditer(rb"\r?\n" + start.encode("ascii") + rb"\r?\n", data))
        if not starts:
            raise RemoteError("Telnet 远端输出起始标记缺失")
        body = data[starts[-1].end() : match.start()]
        text = body.decode("utf-8", "replace").replace("\r\n", "\n")
        rc = int(match.group(1))
        if rc != 0:
            safe = text.replace(self.password, "<redacted>") if self.password else text
            raise RemoteError(f"远端命令失败 (rc={rc}): {safe[-1500:]}")
        return text

    def read_file(self, path: str, max_size: int = 8 * 1024 * 1024) -> bytes:
        quoted = shlex.quote(path)
        size_txt = self.run("wc -c < " + quoted, timeout=20).strip()
        if not size_txt.isdigit() or not (0 <= int(size_txt) <= max_size):
            raise RemoteError(f"远端文件大小超出允许范围: {size_txt!r}")
        total = int(size_txt)
        out = bytearray()
        for off in range(0, total, 32768):
            cnt = min(32768, total - off)
            encoded = self.run(f"hexdump -v -s {off} -n {cnt} -e '1/1 \"%02x\"' " + quoted, timeout=30).strip()
            if len(encoded) != cnt * 2 or re.fullmatch(r"[0-9a-f]*", encoded) is None:
                raise RemoteError("hexdump 回读校验格式异常")
            out.extend(bytes.fromhex(encoded))
        return bytes(out)

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass

    def __enter__(self) -> "ZteTelnetShell":
        return self

    def __exit__(self, *args) -> None:
        self.close()


# ---------------------------------------------------------------------------
# Pinned Entware SSH runtime builder & offline cache
# ---------------------------------------------------------------------------
def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def check_ssh_cache_status(cache_dir: Optional[Path] = None) -> tuple[bool, int, int, list[str]]:
    """Return (all_ready, cached_count, total_count, missing_filenames)."""
    cdir = Path(cache_dir) if cache_dir else default_ssh_cache_dir()
    lock = load_entware_lock()
    missing: list[str] = []
    ready = 0
    for pkg in lock["packages"]:
        p = cdir / pkg["filename"]
        if p.is_file():
            try:
                if _sha256_hex(p.read_bytes()) == pkg["sha256"]:
                    ready += 1
                    continue
            except OSError:
                pass
        missing.append(pkg["filename"])
    return len(missing) == 0, ready, len(lock["packages"]), missing


def fetch_pinned_package(package: dict, base_url: str, cache_dir: Path) -> bytes:
    cache_dir.mkdir(parents=True, exist_ok=True)
    path = cache_dir / package["filename"]
    if path.exists():
        data = path.read_bytes()
        if _sha256_hex(data) != package["sha256"]:
            raise ValueError(f"本地缓存包 SHA256 校验失败: {package['filename']}")
        return data

    url = base_url + package["filename"]
    req = urllib.request.Request(url, headers={"User-Agent": "SR7110-SSH-Flasher/2.0"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = resp.read(8 * 1024 * 1024 + 1)
    except Exception as exc:
        raise OSError(
            f"下载失败 ({package['filename']}): {exc}。请确认当前电脑可访问 GitHub Releases "
            "或先在有网环境预下载离线组件包到 cache/entware/"
        ) from exc

    if len(data) > 8 * 1024 * 1024:
        raise ValueError(f"软件包体积异常: {package['filename']}")
    if _sha256_hex(data) != package["sha256"]:
        raise ValueError(f"下载包 SHA256 校验不匹配: {package['filename']}")
    tmp = path.with_suffix(".download")
    tmp.write_bytes(data)
    tmp.replace(path)
    return data


def prefetch_ssh_packages(
    cache_dir: Optional[Path] = None,
    log_cb: Optional[LogCb] = None,
) -> Path:
    cdir = Path(cache_dir) if cache_dir else default_ssh_cache_dir()
    lock = load_entware_lock()
    for idx, pkg in enumerate(lock["packages"], 1):
        target = cdir / pkg["filename"]
        cached = target.is_file() and _sha256_hex(target.read_bytes()) == pkg["sha256"]
        if log_cb:
            log_cb("INFO", f"[{idx}/{len(lock['packages'])}] {'命中离线缓存' if cached else '正在下载校验'}: {pkg['filename']}")
        fetch_pinned_package(pkg, lock["base_url"], cdir)
    if log_cb:
        log_cb("PASS", f"全部 {len(lock['packages'])} 个 SSH 组件包 SHA256 校验就绪: {cdir}")
    return cdir


def extract_ipk_allowlist(ipk_bytes: bytes) -> dict[str, bytes]:
    selected: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(ipk_bytes), mode="r:gz") as ipk:
        data_members = [m for m in ipk.getmembers() if m.name.lstrip("./") == "data.tar.gz"]
        if len(data_members) != 1 or not data_members[0].isfile():
            raise ValueError("Unsupported IPK container (missing data.tar.gz)")
        with tarfile.open(fileobj=ipk.extractfile(data_members[0]), mode="r:gz") as payload:
            for member in payload:
                name = member.name.removeprefix("./")
                target = None
                if name == "opt/sbin/dropbear":
                    target = "sbin/dropbear"
                elif name in {"opt/lib/" + f for f in LIB_FILES}:
                    target = "lib/" + PurePosixPath(name).name
                if target is not None:
                    if not member.isfile() or member.size > 4 * 1024 * 1024 or target in selected:
                        raise ValueError(f"Unexpected runtime archive member: {name}")
                    selected[target] = payload.extractfile(member).read()
    return selected


def relocate_pinned_elf(name: str, data: bytes) -> bytes:
    expected_sha, lib_cnt, etc_cnt = RELOCATION_PATCHES[name]
    if _sha256_hex(data) != expected_sha:
        raise ValueError(f"Upstream binary SHA256 mismatch for {name}")
    if data.count(b"/opt/lib") != lib_cnt or data.count(b"/opt/etc") != etc_cnt:
        raise ValueError(f"Unexpected relocation counts for {name}")
    out = data.replace(b"/opt/lib", b"/var/zsl").replace(b"/opt/etc", b"/var/zse")
    if name == "lib/libc-2.27.so":
        for orig, repl, count in ((b"/dev/ptmx", b"/var/ptmx", 1), (b"/dev/pts", b"/var/pts", 2)):
            if out.count(orig) != count:
                raise ValueError("Unexpected libc PTY string count")
            out = out.replace(orig, repl)
    if len(out) != len(data):
        raise ValueError("Equal-length binary relocation failed")
    return out


def generate_router_scripts(base_dir: str, mode: str) -> dict[str, bytes]:
    """Generate POSIX /bin/sh lifecycle scripts parameterized for RAM or /Plugin BASE."""
    if mode == "ram":
        storage_check = (
            '[ -d /var ] && [ -w /var ] || { echo "/var is not writable" >&2; exit 1; }\n'
            'available=$(df -k /var | awk \'END {print $4}\')\n'
            'case "$available" in \'\'|*[!0-9]*) echo "Cannot determine /var free space" >&2; exit 1;; esac\n'
            '[ "$available" -ge 5120 ] || { echo "At least 5 MiB free in /var is required" >&2; exit 1; }\n'
        )
        mode_note = "RAM SSH runtime installed in $BASE (zero NAND writes)"
    else:
        storage_check = (
            '[ -d /Plugin ] && [ -w /Plugin ] || { echo "/Plugin is not writable" >&2; exit 1; }\n'
            'available=$(df -k /Plugin | awk \'END {print $4}\')\n'
            'case "$available" in \'\'|*[!0-9]*) echo "Cannot determine /Plugin free space" >&2; exit 1;; esac\n'
            '[ "$available" -ge 8192 ] || { echo "At least 8 MiB free in /Plugin is required" >&2; exit 1; }\n'
        )
        mode_note = "Persistent SSH runtime installed in $BASE; autostart remains disabled"

    install_sh = (
        "#!/bin/sh\n"
        "set -eu\n"
        "umask 077\n"
        f"BASE={base_dir}\n"
        '[ "$(id -u)" = 0 ] || { echo "A root Telnet shell is required" >&2; exit 1; }\n'
        '[ "$(uname -m)" = aarch64 ] || { echo "Only aarch64 is supported" >&2; exit 1; }\n'
        f"{storage_check}"
        '[ ! -e "$BASE" ] && [ ! -L "$BASE" ] || { echo "$BASE already exists; refusing to overwrite" >&2; exit 1; }\n'
        "for command in ip mount hexdump cmp tar awk readlink grep tr; do\n"
        '    command -v "$command" >/dev/null || { echo "Missing command: $command" >&2; exit 1; }\n'
        "done\n"
        "if [ -e /var/zsl ] || [ -L /var/zsl ]; then\n"
        '    [ -L /var/zsl ] && [ "$(readlink /var/zsl)" = "$BASE/lib" ] || {\n'
        '        echo "/var/zsl is used by another installation" >&2; exit 1;\n'
        "    }\n"
        "fi\n"
        "if [ -e /var/zse ] || [ -L /var/zse ]; then\n"
        '    if [ -L /var/zse ]; then\n'
        '        [ "$(readlink /var/zse)" = /etc ] || {\n'
        '            echo "/var/zse conflicts with this installation" >&2; exit 1;\n'
        "        }\n"
        '    elif [ ! -d /var/zse ] || [ ! -f /var/zse/.zte-ssh-owned ]; then\n'
        '        echo "/var/zse conflicts with this installation" >&2; exit 1;\n'
        "    fi\n"
        "fi\n"
        "[ -s authorized_keys ] && [ -s settings.conf ] && [ -f VERSION ] || {\n"
        '    echo "Incomplete installation bundle" >&2; exit 1;\n'
        "}\n"
        'mkdir -p -m 700 "$BASE"\n'
        'cp -a . "$BASE/"\n'
        'chmod 700 "$BASE" "$BASE/"*.sh "$BASE/sbin/dropbear"\n'
        'for _libf in "$BASE/lib/"*; do\n'
        '    [ -L "$_libf" ] || chmod 755 "$_libf"\n'
        "done\n"
        'chmod 600 "$BASE/authorized_keys" "$BASE/settings.conf"\n'
        'if ! "$BASE/start.sh"; then\n'
        f'    [ ! -s "{RUN_DIR}/keygen.log" ] || {{ echo "--- keygen.log ---" >&2; cat "{RUN_DIR}/keygen.log" >&2 || true; }}\n'
        f'    [ ! -s "{RUN_DIR}/ssh.log" ] || {{ echo "--- ssh.log ---" >&2; cat "{RUN_DIR}/ssh.log" >&2 || true; }}\n'
        '    echo "Files retained for diagnosis. Autostart was NOT enabled." >&2\n'
        "    exit 1\n"
        "fi\n"
        f'echo "{mode_note}"\n'
    )

    start_sh = (
        "#!/bin/sh\n"
        "# Dedicated runtime only. Never change the firmware libc, /etc/passwd or /dev.\n"
        "set -eu\n"
        "umask 077\n"
        f"BASE={base_dir}\n"
        f"RUN={RUN_DIR}\n"
        'mkdir -p "$RUN"\n'
        '[ -f "$BASE/settings.conf" ] || { echo "Missing settings.conf" >&2; exit 1; }\n'
        '. "$BASE/settings.conf"\n'
        'case "$SSH_PORT" in \'\'|*[!0-9]*) exit 1;; esac\n'
        'mkdir "$RUN/start.lock" 2>/dev/null || {\n'
        '    echo "Startup lock active: $RUN/start.lock" >&2; exit 1;\n'
        "}\n"
        'trap \'rmdir "$RUN/start.lock"\' EXIT\n'
        "link_checked() {\n"
        "    target=$1\n"
        "    link=$2\n"
        '    if [ -L "$link" ]; then\n'
        '        [ "$(readlink "$link")" = "$target" ] || { echo "Conflicting runtime link: $link" >&2; exit 1; }\n'
        '    elif [ -e "$link" ]; then\n'
        '        echo "Existing path conflicts with runtime: $link" >&2; exit 1;\n'
        "    else\n"
        '        ln -s "$target" "$link"\n'
        "    fi\n"
        "}\n"
        "prepare_zse() {\n"
        "    if [ -L /var/zse ]; then\n"
        '        [ "$(readlink /var/zse)" = /etc ] || { echo "Conflicting runtime link: /var/zse" >&2; exit 1; }\n'
        "        rm -f /var/zse\n"
        "    elif [ -e /var/zse ] && [ ! -f /var/zse/.zte-ssh-owned ]; then\n"
        '        echo "Existing path conflicts with runtime: /var/zse" >&2; exit 1;\n'
        "    fi\n"
        "    mkdir -p /var/zse\n"
        "    chmod 755 /var/zse\n"
        "    : > /var/zse/.zte-ssh-owned\n"
        "    for _ef in group gshadow localtime hosts resolv.conf protocols services; do\n"
        '        if [ -e "/etc/$_ef" ] || [ -L "/etc/$_ef" ]; then\n'
        '            rm -f "/var/zse/$_ef"\n'
        '            ln -s "/etc/$_ef" "/var/zse/$_ef"\n'
        "        fi\n"
        "    done\n"
        "    if [ -f /etc/passwd ]; then\n"
        "        cp /etc/passwd /var/zse/passwd\n"
        "        if ! grep -q '^root:' /var/zse/passwd 2>/dev/null; then\n"
        "            _u0_home=$(awk -F: '$3 == 0 {print ($6 != \"\" ? $6 : \"/tmp\"); exit}' /etc/passwd 2>/dev/null || echo /tmp)\n"
        "            _u0_sh=$(awk -F: '$3 == 0 {print ($7 != \"\" ? $7 : \"/bin/sh\"); exit}' /etc/passwd 2>/dev/null || echo /bin/sh)\n"
        "            printf 'root:x:0:0:root:%s:%s\\n' \"${_u0_home:-/tmp}\" \"${_u0_sh:-/bin/sh}\" >> /var/zse/passwd\n"
        "        fi\n"
        "        chmod 644 /var/zse/passwd\n"
        "    fi\n"
        "    if [ -f /etc/shadow ]; then\n"
        "        cp /etc/shadow /var/zse/shadow\n"
        "        if ! grep -q '^root:' /var/zse/shadow 2>/dev/null; then\n"
        "            _u0_pw=$(awk -F: '$3 == 0 {print $2; exit}' /etc/shadow 2>/dev/null || echo '*')\n"
        "            printf 'root:%s:0:0:99999:7:::\\n' \"${_u0_pw:-*}\" >> /var/zse/shadow\n"
        "        fi\n"
        "        chmod 600 /var/zse/shadow\n"
        "    fi\n"
        "    printf 'passwd: files\\ngroup: files\\nshadow: files\\nhosts: files dns\\n' > /var/zse/nsswitch.conf\n"
        "    chmod 644 /var/zse/nsswitch.conf\n"
        "    {\n"
        "        echo /bin/sh\n"
        "        echo /bin/ash\n"
        "        [ ! -f /etc/shells ] || cat /etc/shells\n"
        "        awk -F: '$3 == 0 && $7 != \"\" {print $7}' /etc/passwd 2>/dev/null || true\n"
        "    } | awk 'NF && !seen[$0]++' > /var/zse/shells\n"
        "    chmod 644 /var/zse/shells\n"
        "    mkdir -p /var/zse/dropbear\n"
        "    chmod 700 /var/zse/dropbear\n"
        '    cp "$BASE/authorized_keys" /var/zse/dropbear/authorized_keys\n'
        "    chmod 600 /var/zse/dropbear/authorized_keys\n"
        "}\n"
        "mkdir -p /var/pts\n"
        "if ! grep -q ' /var/pts devpts ' /proc/mounts; then\n"
        "    mount -t devpts -o newinstance,ptmxmode=0666,mode=0620,gid=0 devpts /var/pts\n"
        "fi\n"
        "link_checked /var/pts/ptmx /var/ptmx\n"
        'link_checked "$BASE/lib" /var/zsl\n'
        "prepare_zse\n"
        'if [ -f "$RUN/dropbear.pid" ]; then\n'
        '    pid=$(cat "$RUN/dropbear.pid")\n'
        '    case "$pid" in \'\'|*[!0-9]*) echo "Invalid PID file" >&2; exit 1;; esac\n'
        '    if kill -0 "$pid" 2>/dev/null; then\n'
        '        tr \'\\000\' \' \' < "/proc/$pid/cmdline" | grep -Fq "$BASE/sbin/dropbear" || {\n'
        '            echo "PID file belongs to another process" >&2; exit 1;\n'
        "        }\n"
        "        exit 0\n"
        "    fi\n"
        '    rm -f "$RUN/dropbear.pid"\n'
        "fi\n"
        "attempt=0\n"
        'until ip -4 addr show br0 2>/dev/null | grep -Fq "inet $SSH_LAN_IP/"; do\n'
        "    attempt=$((attempt + 1))\n"
        '    [ "$attempt" -lt 120 ] || { echo "LAN address not ready" >&2; exit 1; }\n'
        "    sleep 1\n"
        "done\n"
        'if [ ! -s "$BASE/dropbear_ed25519_host_key" ]; then\n'
        '    if ! "$BASE/sbin/dropbearkey" -t ed25519 -f "$BASE/dropbear_ed25519_host_key" > "$RUN/keygen.log" 2>&1; then\n'
        '        echo "dropbearkey failed:" >&2\n'
        '        cat "$RUN/keygen.log" >&2 || true\n'
        "        exit 1\n"
        "    fi\n"
        "fi\n"
        'chmod 600 "$BASE/dropbear_ed25519_host_key" "$BASE/authorized_keys"\n'
        '(trap \'\' HUP; exec "$BASE/sbin/dropbear" -F -E -s -D /var/zse/dropbear \\\n'
        '    -r "$BASE/dropbear_ed25519_host_key" \\\n'
        '    -p "$SSH_LAN_IP:$SSH_PORT" -p "127.0.0.1:$SSH_PORT" \\\n'
        '    -P "$RUN/dropbear.pid") </dev/null > "$RUN/ssh.log" 2>&1 &\n'
        "attempt=0\n"
        'until [ -s "$RUN/dropbear.pid" ]; do\n'
        "    attempt=$((attempt + 1))\n"
        '    if [ "$attempt" -ge 10 ]; then\n'
        '        echo "SSH did not start; inspect $RUN/ssh.log" >&2\n'
        '        cat "$RUN/ssh.log" >&2 || true\n'
        "        exit 1\n"
        "    fi\n"
        "    sleep 1\n"
        "done\n"
        'pid=$(cat "$RUN/dropbear.pid")\n'
        'if ! kill -0 "$pid" 2>/dev/null; then\n'
        '    echo "Dropbear exited immediately:" >&2\n'
        '    cat "$RUN/ssh.log" >&2 || true\n'
        "    exit 1\n"
        "fi\n"
    )

    stop_sh = (
        "#!/bin/sh\n"
        "set -eu\n"
        f"PIDFILE={RUN_DIR}/dropbear.pid\n"
        f"BASE={base_dir}\n"
        '[ -f "$PIDFILE" ] || exit 0\n'
        'pid=$(cat "$PIDFILE")\n'
        'case "$pid" in \'\'|*[!0-9]*) echo "Invalid PID file" >&2; exit 1;; esac\n'
        'if kill -0 "$pid" 2>/dev/null; then\n'
        '    tr \'\\000\' \' \' < "/proc/$pid/cmdline" | grep -Fq "$BASE/sbin/dropbear" || {\n'
        '        echo "Refusing to stop unrelated process" >&2; exit 1;\n'
        "    }\n"
        '    kill "$pid"\n'
        "    attempt=0\n"
        '    while kill -0 "$pid" 2>/dev/null; do\n'
        "        attempt=$((attempt + 1))\n"
        '        [ "$attempt" -lt 10 ] || { echo "SSH process is still running" >&2; exit 1; }\n'
        "        sleep 1\n"
        "    done\n"
        "fi\n"
        'rm -f "$PIDFILE"\n'
    )

    boot_sh = (
        "#!/bin/sh\n"
        "set -eu\n"
        "umask 077\n"
        f"BASE={base_dir}\n"
        "STOCK=/etc/dlspeed_rt.tar.gz\n"
        "OVERRIDE=/Plugin/apps/dlspeed_rt.tar.gz\n"
        'STATE="$BASE/boot-created.tar.gz"\n'
        "action=status\n"
        '[ "$#" -eq 0 ] || action=$1\n'
        'case "$BASE" in /Plugin/*) ;; *) echo "Autostart requires /Plugin persistent SSH mode" >&2; exit 1;; esac\n'
        "verify_owned() {\n"
        '    [ -f "$STATE" ] && [ -f "$OVERRIDE" ] && [ ! -L "$OVERRIDE" ] && cmp -s "$OVERRIDE" "$STATE"\n'
        "}\n"
        'case "$action" in\n'
        "enable)\n"
        '    [ "$(id -u)" = 0 ] && [ -f "$BASE/VERSION" ] || exit 1\n'
        '    if [ -f "$STATE" ]; then\n'
        '        verify_owned || { echo "Boot bundle changed; refusing to overwrite it" >&2; exit 1; }\n'
        '        touch "$BASE/autostart.enabled"\n'
        '        echo "Autostart already configured"\n'
        "        exit 0\n"
        "    fi\n"
        '    [ "$#" -eq 2 ] || { echo "Missing setup staging directory" >&2; exit 1; }\n'
        "    source_dir=$2\n"
        '    case "$source_dir" in /var/ztet-setup-*) ;; *) exit 1;; esac\n'
        '    [ ! -e "$OVERRIDE" ] && [ ! -L "$OVERRIDE" ] || {\n'
        '        echo "An existing override belongs to another installation; left untouched" >&2; exit 1;\n'
        "    }\n"
        '    if [ ! -f "$STOCK" ] || [ -L "$STOCK" ] || ! cmp -s "$STOCK" "$source_dir/stock.tar.gz"; then\n'
        '        echo "Stock component changed after host validation" >&2; exit 1;\n'
        "    fi\n"
        "    grep -Fq '/apps/apps/dlspeed_rt.tar.gz' /etc/init.norm && [ \"$(readlink /apps)\" = /Plugin ] || {\n"
        '        echo "Expected vendor startup override was not found" >&2; exit 1;\n'
        "    }\n"
        '    [ -s "$source_dir/override.tar.gz" ] || exit 1\n'
        "    available=$(df -k /Plugin | awk 'END {print $4}')\n"
        "    case \"$available\" in ''|*[!0-9]*) exit 1;; esac\n"
        '    [ "$available" -ge 4096 ] || { echo "At least 4 MiB free space is required" >&2; exit 1; }\n'
        "    mkdir -p /Plugin/apps\n"
        '    [ ! -e "$OVERRIDE.new" ] && [ ! -L "$OVERRIDE.new" ] || exit 1\n'
        '    cp -p "$STOCK" "$BASE/stock-dlspeed_rt.tar.gz"\n'
        '    cp "$source_dir/override.tar.gz" "$STATE"\n'
        '    cp "$STATE" "$OVERRIDE.new"\n'
        '    chmod 600 "$OVERRIDE.new"\n'
        '    mv "$OVERRIDE.new" "$OVERRIDE"\n'
        '    touch "$BASE/autostart.enabled"\n'
        '    echo "Autostart enabled; reboot separately when ready"\n'
        "    ;;\n"
        "disable)\n"
        '    rm -f "$BASE/autostart.enabled"\n'
        '    if [ -f "$STATE" ]; then\n'
        '        if [ ! -e "$OVERRIDE" ] && [ ! -L "$OVERRIDE" ]; then\n'
        '            rm -f "$STATE"\n'
        "        else\n"
        '            verify_owned || { echo "Override changed; flag disabled, archive left untouched" >&2; exit 1; }\n'
        '            rm -f "$OVERRIDE" "$STATE"\n'
        "        fi\n"
        "    fi\n"
        '    echo "Autostart disabled"\n'
        "    ;;\n"
        "status)\n"
        '    if [ -f "$BASE/autostart.enabled" ] && verify_owned; then\n'
        '        echo "Autostart enabled"\n'
        "    else\n"
        '        echo "Autostart disabled or bundle changed"\n'
        "    fi\n"
        "    ;;\n"
        '*)\n'
        '    echo "Usage: boot.sh enable|disable|status" >&2; exit 2;;\n'
        "esac\n"
    )

    uninstall_sh = (
        "#!/bin/sh\n"
        "set -eu\n"
        f"BASE={base_dir}\n"
        '[ "$(id -u)" = 0 ] && [ -f "$BASE/VERSION" ] && [ ! -L "$BASE" ] || exit 1\n'
        'case "$BASE" in /Plugin/*) "$BASE/boot.sh" disable ;; esac\n'
        '"$BASE/stop.sh"\n'
        'if [ -L /var/zsl ] && [ "$(readlink /var/zsl)" = "$BASE/lib" ]; then\n'
        "    rm -f /var/zsl\n"
        "fi\n"
        "if [ -L /var/zse ] && [ \"$(readlink /var/zse)\" = /etc ]; then\n"
        "    rm -f /var/zse\n"
        "elif [ -d /var/zse ] && [ -f /var/zse/.zte-ssh-owned ]; then\n"
        "    rm -rf /var/zse\n"
        "fi\n"
        'rm -rf "$BASE"\n'
        'echo "SSH removed. RAM PTY mount remains until reboot. Telnet settings are unchanged."\n'
    )

    return {
        "install.sh": install_sh.encode("utf-8"),
        "start.sh": start_sh.encode("utf-8"),
        "stop.sh": stop_sh.encode("utf-8"),
        "boot.sh": boot_sh.encode("utf-8"),
        "uninstall.sh": uninstall_sh.encode("utf-8"),
    }


def write_deterministic_tar_gz(files: dict[str, bytes], links: dict[str, str]) -> bytes:
    """Build deterministic USTAR tar.gz with uid=0/gid=0/mtime=0."""
    raw = io.BytesIO()
    with gzip.GzipFile(fileobj=raw, mode="wb", mtime=0, filename="") as gz:
        with tarfile.open(fileobj=gz, mode="w", format=tarfile.USTAR_FORMAT) as archive:
            for name, data in sorted(files.items()):
                info = tarfile.TarInfo(name)
                info.size = len(data)
                if name.startswith(("sbin/", "lib/")) or name.endswith(".sh"):
                    info.mode = 0o755
                elif name in ("authorized_keys", "settings.conf"):
                    info.mode = 0o600
                else:
                    info.mode = 0o644
                archive.addfile(info, io.BytesIO(data))
            for name, target in sorted(links.items()):
                info = tarfile.TarInfo(name)
                info.type, info.linkname, info.mode = tarfile.SYMTYPE, target, 0o777
                archive.addfile(info)
    return raw.getvalue()


def build_ssh_runtime_bytes(
    *,
    mode: str,
    base_dir: str,
    authorized_key_bytes: bytes,
    lan_ip: str,
    ssh_port: int,
    cache_dir: Optional[Path] = None,
) -> bytes:
    if mode not in ("ram", "plugin"):
        raise ValueError(f"Unsupported SSH mode: {mode}")
    cdir = Path(cache_dir) if cache_dir else default_ssh_cache_dir()
    lock = load_entware_lock()
    files: dict[str, bytes] = {}
    for pkg in lock["packages"]:
        contents = extract_ipk_allowlist(fetch_pinned_package(pkg, lock["base_url"], cdir))
        if files.keys() & contents.keys():
            raise ValueError("Duplicate runtime binary path across packages")
        files.update(contents)
    expected = {"sbin/dropbear"} | {"lib/" + f for f in LIB_FILES}
    if set(files) != expected:
        raise ValueError("Incomplete Entware SSH runtime")
    for name in RELOCATION_PATCHES:
        files[name] = relocate_pinned_elf(name, files[name])
    binary = files["sbin/dropbear"]
    if binary[:6] != b"\x7fELF\x02\x01" or binary[18:20] != b"\xb7\x00":
        raise ValueError("Expected AArch64 ELF64 binary")

    files.update(generate_router_scripts(base_dir, mode))
    files["VERSION"] = f"{TOOLKIT_VERSION_PREFIX}-{mode}\n".encode("utf-8")
    files["authorized_keys"] = authorized_key_bytes
    files["settings.conf"] = f"SSH_LAN_IP='{lan_ip}'\nSSH_PORT='{int(ssh_port)}'\n".encode("utf-8")

    links = {"lib/" + name: target for name, target in LIB_LINKS.items()}
    links["sbin/dropbearkey"] = "dropbear"
    return write_deterministic_tar_gz(files, links)


# ---------------------------------------------------------------------------
# SSH Keypair Management (zero external ssh-keygen.exe dependency)
# ---------------------------------------------------------------------------
def _parse_public_key_line(raw: str) -> bytes:
    parts = raw.strip().split()
    if len(parts) < 2 or parts[0] != "ssh-ed25519" or not re.fullmatch(r"[A-Za-z0-9+/]+=*", parts[1]):
        raise ValueError("请提供合法的 OpenSSH Ed25519 公钥 (.pub，且不要误选私钥)")
    return (parts[0] + " " + parts[1] + "\n").encode("utf-8")


def _private_write_file(path: Path, data: bytes) -> None:
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
    if os.name == "posix":
        os.chmod(path, 0o600)


def generate_openssh_ed25519_keypair(priv_path: Path, pub_path: Path) -> tuple[Path, Path, bytes]:
    if not _HAS_CRYPTOGRAPHY:
        raise RuntimeError("请先安装 cryptography 库以生成 Ed25519 SSH 密钥对")
    priv = ed25519.Ed25519PrivateKey.generate()
    priv_pem = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.OpenSSH,
        encryption_algorithm=serialization.NoEncryption(),
    )
    pub_line = priv.public_key().public_bytes(
        encoding=serialization.Encoding.OpenSSH,
        format=serialization.PublicFormat.OpenSSH,
    ).decode("ascii")
    clean_pub = _parse_public_key_line(pub_line)
    priv_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _private_write_file(priv_path, priv_pem)
    _private_write_file(pub_path, clean_pub)
    return priv_path, pub_path, clean_pub


def ensure_ed25519_client_keypair(
    client_dir: Path,
    public_key_path: Optional[Path] = None,
    identity_path: Optional[Path] = None,
) -> tuple[Path, bytes]:
    client_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name == "posix":
        os.chmod(client_dir, 0o700)
    if public_key_path:
        pub_bytes = _parse_public_key_line(Path(public_key_path).read_text(encoding="utf-8"))
        ident = Path(identity_path) if identity_path else Path(str(public_key_path).removesuffix(".pub"))
        if not ident.is_file():
            raise ValueError(f"未找到匹配的私钥文件: {ident}（请指定 --identity）")
        if paramiko is not None:
            try:
                paramiko.Ed25519Key.from_private_key_file(str(ident))
            except paramiko.PasswordRequiredException as exc:
                raise ValueError(
                    "所选私钥设置了口令密码；请清空「公钥(.pub可选)」栏由工具自动生成免密专用密钥，"
                    "或改用无口令的 Ed25519 私钥"
                ) from exc
        return ident.resolve(), pub_bytes

    priv_p = client_dir / "id_ed25519"
    pub_p = client_dir / "id_ed25519.pub"
    if priv_p.is_file() and pub_p.is_file():
        return priv_p.resolve(), _parse_public_key_line(pub_p.read_text(encoding="utf-8"))
    if priv_p.exists() or pub_p.exists():
        raise ValueError(f"目标目录 {client_dir} 已存在不完整密钥文件，请先指定新目录或补充 .pub")
    priv_out, _, pub_bytes = generate_openssh_ed25519_keypair(priv_p, pub_p)
    return priv_out.resolve(), pub_bytes


def write_ssh_client_files(
    client_dir: Path,
    host: str,
    ssh_port: int,
    native_user: str,
    identity_path: Path,
    host_key_line: str,
) -> tuple[Path, Path]:
    client_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    cdir = client_dir.resolve()
    host_field = host if ssh_port == 22 else f"[{host}]:{ssh_port}"
    known_hosts_p = cdir / "known_hosts"
    ssh_cfg_p = cdir / "ssh_config"

    for p in (known_hosts_p, ssh_cfg_p):
        if p.exists():
            p.unlink()

    _private_write_file(known_hosts_p, f"{host_field} {host_key_line}\n".encode("utf-8"))
    ident_str = str(identity_path.resolve())
    kh_str = str(known_hosts_p)
    if any(c in ident_str + kh_str for c in '\n\r"'):
        raise ValueError("Unsupported characters in SSH file paths")

    cfg = (
        "Host sr-zte\n"
        f"    HostName {host}\n"
        f"    Port {ssh_port}\n"
        f"    User {native_user}\n"
        f'    IdentityFile "{ident_str}"\n'
        "    IdentitiesOnly yes\n"
        "    PasswordAuthentication no\n"
        f'    UserKnownHostsFile "{kh_str}"\n'
        "    StrictHostKeyChecking yes\n"
        "    ConnectTimeout 8\n"
    )
    _private_write_file(ssh_cfg_p, cfg.encode("utf-8"))
    return ssh_cfg_p, known_hosts_p


# ---------------------------------------------------------------------------
# Ephemeral LAN HTTP transfer with source-IP & random-token locking + hexdump check
# ---------------------------------------------------------------------------
@contextmanager
def ephemeral_payload_http(payload: bytes, bind_address: str, router_ip: str):
    token = "/" + secrets.token_urlsafe(24) + "/payload.tar.gz"

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != token or self.client_address[0] != router_ip:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    server = HTTPServer((bind_address, 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield f"http://{bind_address}:{server.server_port}{token}"
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=3)


def transfer_payload_via_http(
    shell: ZteTelnetShell,
    router_ip: str,
    bind_address: str,
    payload: bytes,
    remote_target: str,
) -> None:
    with ephemeral_payload_http(payload, bind_address, router_ip) as url:
        shell.run("wget -q -O " + shlex.quote(remote_target) + " " + shlex.quote(url), timeout=60)
    if shell.read_file(remote_target) != payload:
        raise RemoteError("路由器下载的载荷与本机 SHA256/逐字节回读不一致，已中止解包！")


@contextmanager
def remote_telnet_stage(shell: ZteTelnetShell):
    stage = "/var/ztet-setup-" + secrets.token_hex(8)
    shell.run("umask 077; mkdir " + shlex.quote(stage), timeout=15)
    try:
        yield stage
    finally:
        try:
            shell.run("rm -rf " + shlex.quote(stage), timeout=15)
        except (OSError, RemoteError, EOFError):
            pass


# ---------------------------------------------------------------------------
# Telnet Probe (Doctor), SSH Deployment & Verification, Boot Hook & Uninstall
# ---------------------------------------------------------------------------
@dataclasses.dataclass
class TelnetDoctorReport:
    host: str
    telnet_port: int
    arch: str
    lan_ip: str
    native_uid0_user: str
    hard_version: str
    soft_version: str
    var_free_kib: int
    plugin_writable: bool
    plugin_free_kib: int
    existing_base: str
    existing_ssh_running: bool
    recommended_plugin_base: str
    missing_commands: list[str] = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class DeploySSHResult:
    success: bool
    host: str
    ssh_port: int
    native_user: str
    mode: str
    base_dir: str
    identity_path: Path
    ssh_config_path: Path
    known_hosts_path: Path
    host_public_key: str
    verified_uid0: bool
    verified_pty: str
    doctor: TelnetDoctorReport


def _recommended_plugin_base(hard_ver: str, soft_ver: str) -> str:
    combined = (hard_ver + " " + soft_ver).upper()
    if "SR7410" in combined or "BE7200" in combined:
        return "/Plugin/sr7410-ssh"
    return "/Plugin/sr7110-ssh"


def detect_existing_ssh_base(shell: ZteTelnetShell) -> str:
    for cand in (*CANDIDATE_PLUGIN_BASES, RAM_BASE_DIR):
        res = shell.run(f'if test -f {shlex.quote(cand + "/VERSION")}; then echo FOUND; fi', timeout=10).strip()
        if res == "FOUND":
            return cand
    return ""


def probe_over_telnet(shell: ZteTelnetShell, host: str, telnet_port: int) -> TelnetDoctorReport:
    arch = shell.run("uname -m", timeout=10).strip()
    if arch != "aarch64":
        raise RemoteError(f"当前仅支持 aarch64 平台（检测到 {arch}）")
    lan = shell.run("ip -4 addr show br0 | awk '/inet / {print $2; exit}' | cut -d/ -f1", timeout=10).strip()
    validate_rfc1918_lan_ip(lan)
    native_user = shell.run("awk -F: '$3 == 0 {print $1; exit}' /etc/passwd", timeout=10).strip()
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", native_user):
        raise RemoteError("无法识别系统原生 UID 0 用户名")
    hard_ver = shell.run("cat /proc/zte/verinfo/hardVersion 2>/dev/null || true", timeout=10).strip()
    soft_ver = shell.run("cat /proc/zte/verinfo/softVersion 2>/dev/null || true", timeout=10).strip()
    var_kib_txt = shell.run("df -k /var | awk 'END {print $4}'", timeout=10).strip()
    var_kib = int(var_kib_txt) if var_kib_txt.isdigit() else 0

    plugin_ok_txt = shell.run("if test -d /Plugin && test -w /Plugin; then echo yes; else echo no; fi", timeout=10).strip()
    plugin_ok = plugin_ok_txt == "yes"
    plugin_kib = 0
    if plugin_ok:
        pk_txt = shell.run("df -k /Plugin | awk 'END {print $4}'", timeout=10).strip()
        plugin_kib = int(pk_txt) if pk_txt.isdigit() else 0

    missing_txt = shell.run(
        "for c in wget hexdump wc cmp tar ip mount awk cut readlink grep tr; do "
        'command -v "$c" >/dev/null || echo "$c"; done',
        timeout=10,
    ).strip()
    missing = [x.strip() for x in missing_txt.splitlines() if x.strip()]
    if missing:
        raise RemoteError(f"路由器缺少必要 BusyBox 命令: {', '.join(missing)}")

    existing_base = detect_existing_ssh_base(shell)
    running = shell.run(
        f'if test -f {RUN_DIR}/dropbear.pid && kill -0 "$(cat {RUN_DIR}/dropbear.pid)" 2>/dev/null; then echo yes; else echo no; fi',
        timeout=10,
    ).strip() == "yes"

    return TelnetDoctorReport(
        host=host,
        telnet_port=telnet_port,
        arch=arch,
        lan_ip=lan,
        native_uid0_user=native_user,
        hard_version=hard_ver,
        soft_version=soft_ver,
        var_free_kib=var_kib,
        plugin_writable=plugin_ok,
        plugin_free_kib=plugin_kib,
        existing_base=existing_base,
        existing_ssh_running=running,
        recommended_plugin_base=_recommended_plugin_base(hard_ver, soft_ver),
        missing_commands=missing,
    )


def verify_deployed_ssh(
    host: str,
    ssh_port: int,
    native_user: str,
    identity_path: Path,
    expected_host_key: str,
) -> tuple[bool, str]:
    """Verify UID 0 command execution AND /var/pts interactive PTY via Paramiko with strict host-key pinning."""
    if paramiko is None:
        raise RuntimeError("请先安装 paramiko 以验证部署后的 SSH 连接")

    parts = expected_host_key.strip().split()
    if len(parts) < 2 or parts[0] != "ssh-ed25519":
        raise ValueError("Invalid expected Ed25519 host key")
    expected_b64 = parts[1]

    client = paramiko.SSHClient()

    class PinnedPolicy(paramiko.MissingHostKeyPolicy):
        def missing_host_key(self, client_obj, hostname, key):
            if key.get_name() != "ssh-ed25519" or key.get_base64() != expected_b64:
                raise paramiko.SSHException(
                    f"SSH 主机公钥不匹配 (expected {expected_b64[:16]}..., got {key.get_base64()[:16]}...)"
                )

    client.set_missing_host_key_policy(PinnedPolicy())
    connect_kw = {
        "hostname": host,
        "port": int(ssh_port),
        "username": native_user,
        "key_filename": str(identity_path),
        "timeout": 12.0,
        "banner_timeout": 12.0,
        "auth_timeout": 12.0,
        "look_for_keys": False,
        "allow_agent": False,
    }
    sock = open_lan_tcp_socket(host, int(ssh_port), timeout=12.0)
    try:
        client.connect(sock=sock, **connect_kw)
    except paramiko.AuthenticationException:
        try:
            sock.close()
        except OSError:
            pass
        sock2 = open_lan_tcp_socket(host, int(ssh_port), timeout=12.0)
        try:
            connect_kw["disabled_algorithms"] = {"pubkeys": []}
            client.connect(sock=sock2, **connect_kw)
        except Exception:
            try:
                sock2.close()
            except OSError:
                pass
            raise
    except Exception:
        try:
            sock.close()
        except OSError:
            pass
        raise

    try:
        tr = client.get_transport()
        if not tr or not tr.is_active():
            raise RemoteError("SSH 握手后传输层未激活")
        remote_key = tr.get_remote_server_key()
        if remote_key.get_name() != "ssh-ed25519" or remote_key.get_base64() != expected_b64:
            raise RemoteError("SSH 服务器主机公钥与 Telnet 会话采集公钥不一致！")

        _, stdout, stderr = client.exec_command("id -u", timeout=15)
        uid_out = stdout.read().decode("utf-8", "replace").strip()
        if stdout.channel.recv_exit_status() != 0 or uid_out != "0":
            err_txt = stderr.read().decode("utf-8", "replace").strip()
            raise RemoteError(f"SSH 非交互命令验收失败 (uid={uid_out!r}, err={err_txt})")

        chan = tr.open_session(timeout=15)
        chan.get_pty(term="xterm", width=80, height=24)
        chan.exec_command("test -t 0 && readlink /proc/$$/fd/0 && id -u")
        pty_buf = bytearray()
        deadline = time.monotonic() + 15.0
        while not chan.exit_status_ready() and time.monotonic() < deadline:
            if chan.recv_ready():
                pty_buf.extend(chan.recv(4096))
            time.sleep(0.03)
        while chan.recv_ready():
            pty_buf.extend(chan.recv(4096))
        pty_rc = chan.recv_exit_status() if chan.exit_status_ready() else -1
        chan.close()
        lines = [ln.strip() for ln in pty_buf.decode("utf-8", "replace").replace("\r", "").splitlines() if ln.strip()]
        pts_line = next((ln for ln in lines if ln.startswith("/var/pts/")), "")
        if pty_rc != 0 or not pts_line or "0" not in lines:
            raise RemoteError(f"SSH PTY 终端分配验收失败 (rc={pty_rc}, lines={lines})")
        return True, pts_line
    finally:
        client.close()


def deploy_ssh_over_telnet(
    *,
    host: str,
    telnet_port: int,
    telnet_user: str,
    telnet_password: str,
    ssh_port: int = 22,
    mode: str = "ram",
    client_dir: Path,
    cache_dir: Optional[Path] = None,
    public_key_path: Optional[Path] = None,
    identity_path: Optional[Path] = None,
    bind_address: Optional[str] = None,
    log_cb: Optional[LogCb] = None,
) -> DeploySSHResult:
    """Connect over Telnet, build & push isolated Dropbear runtime, pin host key & verify PTY SSH."""
    host = validate_rfc1918_lan_ip(host)
    telnet_port = validate_port(telnet_port)
    ssh_port = validate_port(ssh_port)
    if bind_address:
        bind_address = validate_rfc1918_lan_ip(bind_address)
    if mode not in ("ram", "plugin"):
        raise ValueError(f"不支持的部署模式: {mode}")

    def log(lvl: str, msg: str) -> None:
        if log_cb:
            log_cb(lvl, msg)

    cdir = Path(cache_dir) if cache_dir else default_ssh_cache_dir()
    client_dir = Path(client_dir)
    identity, pub_bytes = ensure_ed25519_client_keypair(client_dir, public_key_path, identity_path)
    log("INFO", f"已就绪本地 Ed25519 SSH 密钥对: {identity}")

    log("CMD", f"正在连接 Telnet {telnet_user}@{host}:{telnet_port} ...")
    with ZteTelnetShell(host, telnet_port, telnet_user, telnet_password) as shell:
        doctor = probe_over_telnet(shell, host, telnet_port)
        log("PASS", f"Telnet 只读体检通过: aarch64 | br0={doctor.lan_ip} | UID0={doctor.native_uid0_user}")

        base_dir = RAM_BASE_DIR if mode == "ram" else doctor.recommended_plugin_base
        if mode == "plugin" and not doctor.plugin_writable:
            raise RemoteError("/Plugin 分区不可写，请改用「内存无痕模式 (/var)」")

        # Self-heal older running toolkit versions (e.g. v2 -> v3) or RAM -> Plugin transition cleanly.
        want_version = f"{TOOLKIT_VERSION_PREFIX}-{mode}"
        if doctor.existing_ssh_running and doctor.existing_base:
            cur_ver = shell.run(f'cat {shlex.quote(doctor.existing_base + "/VERSION")} 2>/dev/null || true', timeout=10).strip()
            has_autostart = shell.run(
                f'if test -f {shlex.quote(doctor.existing_base + "/autostart.enabled")}; then echo yes; else echo no; fi',
                timeout=10,
            ).strip() == "yes"
            if (doctor.existing_base == RAM_BASE_DIR and base_dir != RAM_BASE_DIR) or (
                cur_ver.startswith("sr7110-ssh-toolkit-") and cur_ver != want_version and not has_autostart
            ):
                log("INFO", f"正在升级/替换旧版隔离 SSH ({doctor.existing_base}, {cur_ver or 'legacy'}) ...")
                shell.run(f"sh {shlex.quote(doctor.existing_base + '/uninstall.sh')}", timeout=30)
                doctor.existing_base = ""
                doctor.existing_ssh_running = False

        if not doctor.existing_ssh_running:
            bases_quoted = " ".join(shlex.quote(b) for b in ALL_TOOLKIT_BASES)
            cleanup_script = (
                f"for _b in {bases_quoted}; do "
                'if [ -f "$_b/VERSION" ] && grep -q "^sr7110-ssh-toolkit-" "$_b/VERSION" 2>/dev/null '
                '&& [ ! -f "$_b/autostart.enabled" ]; then '
                'if [ -L /var/zsl ] && [ "$(readlink /var/zsl)" = "$_b/lib" ]; then rm -f /var/zsl; fi; '
                'rm -rf "$_b"; '
                "fi; "
                "done; "
                f"for _b in {bases_quoted}; do "
                'if [ -L /var/zsl ] && [ "$(readlink /var/zsl)" = "$_b/lib" ] && [ ! -e "$_b/lib" ]; then '
                "rm -f /var/zsl; "
                "fi; "
                "done; "
                'if [ -L /var/zse ] && [ "$(readlink /var/zse)" = /etc ]; then rm -f /var/zse; '
                'elif [ -d /var/zse ] && [ -f /var/zse/.zte-ssh-owned ]; then rm -rf /var/zse; fi; '
                f"rm -rf {shlex.quote(RUN_DIR + '/start.lock')} {shlex.quote(RUN_DIR + '/dropbear.pid')}"
            )
            shell.run(cleanup_script, timeout=20)
            doctor.existing_base = detect_existing_ssh_base(shell)

        # Check TCP port collision and handle idempotent existing instance cleanly.
        existing_same = False
        if doctor.existing_base == base_dir and doctor.existing_ssh_running:
            log("WARN", f"检测到同版本隔离 SSH Runtime ({base_dir})，将刷新授权公钥并校验现存实例...")
            existing_same = True
        elif doctor.existing_base and doctor.existing_base != base_dir:
            log("WARN", f"检测到先前安装在 {doctor.existing_base}，若需更换模式请先卸载旧实例")

        if existing_same:
            shell.run(f'cat {shlex.quote(base_dir + "/VERSION")}', timeout=10)
            pub_line = pub_bytes.decode("utf-8").strip()
            shell.run(
                f"if ! grep -Fqx {shlex.quote(pub_line)} {shlex.quote(base_dir + '/authorized_keys')} 2>/dev/null; then "
                f"printf '%s\\n' {shlex.quote(pub_line)} >> {shlex.quote(base_dir + '/authorized_keys')} && "
                f"chmod 600 {shlex.quote(base_dir + '/authorized_keys')}; fi && "
                f"mkdir -p /var/zse/dropbear && chmod 700 /var/zse/dropbear && "
                f"cp {shlex.quote(base_dir + '/authorized_keys')} /var/zse/dropbear/authorized_keys && "
                f"chmod 600 /var/zse/dropbear/authorized_keys",
                timeout=10,
            )
            key_out = shell.run(
                f"{shlex.quote(base_dir + '/sbin/dropbearkey')} -y -f {shlex.quote(base_dir + '/dropbear_ed25519_host_key')}",
                timeout=15,
            )
        else:
            try:
                probe_sock = open_lan_tcp_socket(host, ssh_port, timeout=2.0)
            except (ConnectionRefusedError, TimeoutError, socket.timeout, OSError):
                pass
            else:
                probe_sock.close()
                raise ValueError(f"目标路由器端口 {ssh_port} 已被占用，请更换 --ssh-port 或直接连接现有 SSH 服务")

            if doctor.existing_base == base_dir:
                log("INFO", f"清理未运行的残留目录 {base_dir} ...")
                shell.run(f"rm -rf {shlex.quote(base_dir)}", timeout=15)

            runtime_bytes = build_ssh_runtime_bytes(
                mode=mode,
                base_dir=base_dir,
                authorized_key_bytes=pub_bytes,
                lan_ip=doctor.lan_ip,
                ssh_port=ssh_port,
                cache_dir=cdir,
            )
            local_ip = bind_address or detect_local_bind_ip(host, telnet_port)
            log("INFO", f"已构建确定性 AArch64 Dropbear 运行包 ({len(runtime_bytes) // 1024} KiB)，正在通过 LAN HTTP ({local_ip}) 推送...")
            with remote_telnet_stage(shell) as stage:
                transfer_payload_via_http(shell, host, local_ip, runtime_bytes, stage + "/payload.tar.gz")
                log("PASS", "路由器下载并逐字节 hexdump 回读校验一致，正在启动隔离 Dropbear SSH...")
                shell.run(
                    f"mkdir {shlex.quote(stage + '/payload')} && "
                    f"tar -xzf {shlex.quote(stage + '/payload.tar.gz')} -C {shlex.quote(stage + '/payload')}",
                    timeout=30,
                )
                out = shell.run(f"cd {shlex.quote(stage + '/payload')} && sh install.sh", timeout=150)
                if out.strip():
                    log("INFO", out.strip())

            key_out = shell.run(
                f"{shlex.quote(base_dir + '/sbin/dropbearkey')} -y -f {shlex.quote(base_dir + '/dropbear_ed25519_host_key')}",
                timeout=15,
            )

        matches = re.findall(r"(?m)^ssh-ed25519 ([A-Za-z0-9+/]+=*)(?:\s|$)", key_out)
        if len(matches) != 1:
            raise RemoteError("无法从受信任 Telnet 会话读取路由器 SSH Ed25519 主机公钥")
        host_key_line = "ssh-ed25519 " + matches[0]

    ssh_cfg_p, known_hosts_p = write_ssh_client_files(
        client_dir, host, ssh_port, doctor.native_uid0_user, identity, host_key_line
    )
    log("INFO", "正在通过 SSH 公钥与强制 PTY 进行端到端验收...")
    try:
        verified_uid0, pts_dev = verify_deployed_ssh(host, ssh_port, doctor.native_uid0_user, identity, host_key_line)
    except Exception as exc:
        ssh_log = ""
        try:
            with ZteTelnetShell(host, telnet_port, telnet_user, telnet_password) as diag_sh:
                ssh_log = diag_sh.run(
                    f"tail -n 25 {shlex.quote(RUN_DIR + '/ssh.log')} 2>/dev/null || "
                    f"cat {shlex.quote(RUN_DIR + '/ssh.log')} 2>/dev/null || true",
                    timeout=10,
                ).strip()
        except Exception:
            pass
        if ssh_log:
            raise RemoteError(f"{exc}\n--- 路由器 Dropbear 日志 ({RUN_DIR}/ssh.log) ---\n{ssh_log}") from exc
        raise
    log("PASS", f"SSH 验收全部通过！UID=0 | 交互终端={pts_dev} | 模式={mode}")

    return DeploySSHResult(
        success=True,
        host=host,
        ssh_port=ssh_port,
        native_user=doctor.native_uid0_user,
        mode=mode,
        base_dir=base_dir,
        identity_path=identity,
        ssh_config_path=ssh_cfg_p,
        known_hosts_path=known_hosts_p,
        host_public_key=host_key_line,
        verified_uid0=verified_uid0,
        verified_pty=pts_dev,
        doctor=doctor,
    )


# ---------------------------------------------------------------------------
# /Plugin persistent SSH autostart (dlspeed_rt hook) & safe uninstall
# ---------------------------------------------------------------------------
def make_dlspeed_boot_bundle(
    stock_bytes: bytes,
    base_dir: str,
    allow_untested_stock: bool = False,
) -> bytes:
    """Inject non-destructive SSH autostart hook into stock /etc/dlspeed_rt.tar.gz."""
    digest = _sha256_hex(stock_bytes)
    if not allow_untested_stock and digest not in STOCK_DLSPEED_SHA256S:
        raise ValueError(
            f"原厂 /etc/dlspeed_rt.tar.gz SHA256 ({digest}) 不在已验证白名单中，保守拒绝。"
            "若您确认该机型同样支持 /Plugin/apps/dlspeed_rt.tar.gz 覆盖入口，可勾选允许兼容未收录原厂组件版本。"
        )
    hook = (
        "#!/bin/sh\n"
        "# BEGIN ZTE SSH AUTOSTART\n"
        f"if [ -f {base_dir}/autostart.enabled ]; then\n"
        f"    {base_dir}/start.sh >/var/zte-ssh-boot.log 2>&1 &\n"
        "fi\n"
        "# END ZTE SSH AUTOSTART\n"
    ).encode("utf-8")

    out = io.BytesIO()
    seen: set[str] = set()
    monitor_count = 0
    with tarfile.open(fileobj=io.BytesIO(stock_bytes), mode="r:gz") as source:
        with gzip.GzipFile(fileobj=out, mode="wb", mtime=0, filename="") as gz:
            with tarfile.open(fileobj=gz, mode="w", format=tarfile.GNU_FORMAT) as dest:
                for original in source:
                    member = copy.copy(original)
                    name = member.name.removeprefix("./")
                    p = PurePosixPath(name)
                    if p.is_absolute() or ".." in p.parts or not p.parts or p.parts[0] != "dlspeed_rt":
                        raise ValueError(f"原厂归档包含非预期路径: {name}")
                    if name in seen:
                        raise ValueError(f"原厂归档存在重复成员: {name}")
                    seen.add(name)
                    data = source.extractfile(original).read() if original.isfile() else None
                    if name == DLSPEED_MONITOR_MEMBER:
                        if data is None or not data.startswith(b"#!/bin/sh") or b"ZTE SSH AUTOSTART" in data:
                            raise ValueError("Unexpected dlspeed_monitor.sh content")
                        data = hook + data
                        member.size = len(data)
                        monitor_count += 1
                    dest.addfile(member, io.BytesIO(data) if data is not None else None)
    if monitor_count != 1:
        raise ValueError("Expected exactly one dlspeed_rt/dlspeed_monitor.sh")
    return out.getvalue()


def manage_ssh_over_telnet(
    *,
    action: str,
    host: str,
    telnet_port: int,
    telnet_user: str,
    telnet_password: str,
    allow_untested_boot: bool = False,
    bind_address: Optional[str] = None,
) -> str:
    """Manage installed SSH runtime: 'status' | 'enable-autostart' | 'disable-autostart' | 'uninstall'."""
    host = validate_rfc1918_lan_ip(host)
    telnet_port = validate_port(telnet_port)
    if bind_address:
        bind_address = validate_rfc1918_lan_ip(bind_address)

    with ZteTelnetShell(host, telnet_port, telnet_user, telnet_password) as shell:
        base_dir = detect_existing_ssh_base(shell)
        if not base_dir:
            raise RemoteError("路由器上未检测到已安装的隔离 SSH Runtime (/Plugin/*-ssh 或 /var/zte-ssh)")

        if action == "status":
            boot_msg = shell.run(f"{shlex.quote(base_dir + '/boot.sh')} status 2>&1 || true", timeout=15).strip()
            pid_msg = shell.run(
                f"if test -f {RUN_DIR}/dropbear.pid && kill -0 \"$(cat {RUN_DIR}/dropbear.pid)\" 2>/dev/null; "
                "then echo 'SSH running'; else echo 'SSH stopped'; fi",
                timeout=10,
            ).strip()
            return f"目录: {base_dir}\n运行状态: {pid_msg}\n自启状态: {boot_msg}"

        if action == "disable-autostart":
            return shell.run(f"{shlex.quote(base_dir + '/boot.sh')} disable", timeout=15).strip()

        if action == "uninstall":
            return shell.run(f"{shlex.quote(base_dir + '/uninstall.sh')}", timeout=30).strip()

        if action == "enable-autostart":
            if not base_dir.startswith("/Plugin/"):
                raise RemoteError(f"当前运行在 {base_dir}（内存模式）；开机自启仅支持「/Plugin 持久化安装模式」")
            owned = shell.run(
                f"if test -f {shlex.quote(base_dir + '/boot-created.tar.gz')}; then echo yes; else echo no; fi",
                timeout=10,
            ).strip()
            if owned == "yes":
                return shell.run(f"{shlex.quote(base_dir + '/boot.sh')} enable", timeout=20).strip()

            shell.run("test ! -e /Plugin/apps/dlspeed_rt.tar.gz && test ! -L /Plugin/apps/dlspeed_rt.tar.gz", timeout=10)
            stock = shell.read_file("/etc/dlspeed_rt.tar.gz")
            override = make_dlspeed_boot_bundle(stock, base_dir, allow_untested_stock=allow_untested_boot)
            local_ip = bind_address or detect_local_bind_ip(host, telnet_port)
            with remote_telnet_stage(shell) as stage:
                for name, data in (("stock.tar.gz", stock), ("override.tar.gz", override)):
                    transfer_payload_via_http(shell, host, local_ip, data, stage + "/" + name)
                return shell.run(f"{shlex.quote(base_dir + '/boot.sh')} enable {shlex.quote(stage)}", timeout=30).strip()

        raise ValueError(f"Unsupported action: {action}")
