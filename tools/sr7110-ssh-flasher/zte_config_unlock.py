"""Offline ZTE config.bin decryptor, validator, and LAN-only Telnet unlocker.

Reference & attribution:
  - OwnDing/zte-sr7410 (MIT License): strict byte-preserving TelnetCfg patching,
    round-trip verification, and exclusive private output guarantees.
  - mkst/zte-config-utility (MIT License): ZTE Type 0/2/3/4 payload formats
    and public model Key/IV parameters (SR7110, SR7410, signature suffixes).

Supports ZXSLC SR7110 / SR7115 (BE5100 Pro+) and ZXSLC SR7410 (BE7200 Pro+)
as well as signature-derived / custom Key/IV Type-4 configurations without
requiring external CLI tools.
"""
from __future__ import annotations

import dataclasses
import hashlib
import io
import json
import os
import re
import stat
import struct
import xml.etree.ElementTree as ET
import zlib
from pathlib import Path
from typing import Optional

try:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    _HAS_CRYPTOGRAPHY = True
except ModuleNotFoundError:
    _HAS_CRYPTOGRAPHY = False

PAYLOAD_MAGIC = 0x01020304
SIGNATURE_MAGIC = 0x04030201
ZTE_MAGIC = (0x99999999, 0x44444444, 0x55555555, 0xAAAAAAAA)
MAX_CONFIG_BYTES = 16 * 1024 * 1024

# Public upstream model parameters from mkst/zte-config-utility (NOT router passwords).
MODEL_PROFILES: dict[str, dict[str, object]] = {
    "sr7110": {
        "label": "ZXSLC SR7110 / SR7115 (BE5100 Pro+)",
        "key": "SR7110Key80718010",
        "iv": "SR7110Iv80718010",
        "payload_type": 4,
    },
    "sr7115_alt": {
        "label": "ZXSLC SR7115 (备用平台参数)",
        "key": "SR7115Key80718015",
        "iv": "SR7115Iv80718015",
        "payload_type": 4,
    },
    "sr7410": {
        "label": "ZXSLC SR7410 (BE7200 Pro+)",
        "key": "SR7410Key80748010",
        "iv": "SR7410Iv80748010",
        "payload_type": 4,
    },
}

SIGNATURE_SUFFIX_CANDIDATES = (
    ("Key02721401", "Iv02721401"),
    ("Key02710010", "Iv02710010"),
    ("Key02710001", "Iv02710001"),
    ("Key02670001", "Iv02670001"),
    ("Key02660004", "Iv02660004"),
    ("8cc72b05705d5c46f412af8cbed55aa", "667b02a85c61c786def4521b060265e"),
)


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


# ---------------------------------------------------------------------------
# AES-128/256 ECB/CBC backend (cryptography fast path + pure-Python fallback)
# ---------------------------------------------------------------------------
_SBOX = (
    0x63, 0x7C, 0x77, 0x7B, 0xF2, 0x6B, 0x6F, 0xC5, 0x30, 0x01, 0x67, 0x2B, 0xFE, 0xD7, 0xAB, 0x76,
    0xCA, 0x82, 0xC9, 0x7D, 0xFA, 0x59, 0x47, 0xF0, 0xAD, 0xD4, 0xA2, 0xAF, 0x9C, 0xA4, 0x72, 0xC0,
    0xB7, 0xFD, 0x93, 0x26, 0x36, 0x3F, 0xF7, 0xCC, 0x34, 0xA5, 0xE5, 0xF1, 0x71, 0xD8, 0x31, 0x15,
    0x04, 0xC7, 0x23, 0xC3, 0x18, 0x96, 0x05, 0x9A, 0x07, 0x12, 0x80, 0xE2, 0xEB, 0x27, 0xB2, 0x75,
    0x09, 0x83, 0x2C, 0x1A, 0x1B, 0x6E, 0x5A, 0xA0, 0x52, 0x3B, 0xD6, 0xB3, 0x29, 0xE3, 0x2F, 0x84,
    0x53, 0xD1, 0x00, 0xED, 0x20, 0xFC, 0xB1, 0x5B, 0x6A, 0xCB, 0xBE, 0x39, 0x4A, 0x4C, 0x58, 0xCF,
    0xD0, 0xEF, 0xAA, 0xFB, 0x43, 0x4D, 0x33, 0x85, 0x45, 0xF9, 0x02, 0x7F, 0x50, 0x3C, 0x9F, 0xA8,
    0x51, 0xA3, 0x40, 0x8F, 0x92, 0x9D, 0x38, 0xF5, 0xBC, 0xB6, 0xDA, 0x21, 0x10, 0xFF, 0xF3, 0xD2,
    0xCD, 0x0C, 0x13, 0xEC, 0x5F, 0x97, 0x44, 0x17, 0xC4, 0xA7, 0x7E, 0x3D, 0x64, 0x5D, 0x19, 0x73,
    0x60, 0x81, 0x4F, 0xDC, 0x22, 0x2A, 0x90, 0x88, 0x46, 0xEE, 0xB8, 0x14, 0xDE, 0x5E, 0x0B, 0xDB,
    0xE0, 0x32, 0x3A, 0x0A, 0x49, 0x06, 0x24, 0x5C, 0xC2, 0xD3, 0xAC, 0x62, 0x91, 0x95, 0xE4, 0x79,
    0xE7, 0xC8, 0x37, 0x6D, 0x8D, 0xD5, 0x4E, 0xA9, 0x6C, 0x56, 0xF4, 0xEA, 0x65, 0x7A, 0xAE, 0x08,
    0xBA, 0x78, 0x25, 0x2E, 0x1C, 0xA6, 0xB4, 0xC6, 0xE8, 0xDD, 0x74, 0x1F, 0x4B, 0xBD, 0x8B, 0x8A,
    0x70, 0x3E, 0xB5, 0x66, 0x48, 0x03, 0xF6, 0x0E, 0x61, 0x35, 0x57, 0xB9, 0x86, 0xC1, 0x1D, 0x9E,
    0xE1, 0xF8, 0x98, 0x11, 0x69, 0xD9, 0x8E, 0x94, 0x9B, 0x1E, 0x87, 0xE9, 0xCE, 0x55, 0x28, 0xDF,
    0x8C, 0xA1, 0x89, 0x0D, 0xBF, 0xE6, 0x42, 0x68, 0x41, 0x99, 0x2D, 0x0F, 0xB0, 0x54, 0xBB, 0x16,
)
_INV_SBOX = tuple(_SBOX.index(i) for i in range(256))
_RCON = (0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36)


def _xtime(a: int) -> int:
    return ((a << 1) ^ 0x1B) & 0xFF if (a & 0x80) else (a << 1)


def _gmul(a: int, b: int) -> int:
    p = 0
    for _ in range(8):
        if b & 1:
            p ^= a
        a = _xtime(a)
        b >>= 1
    return p


def _expand_aes_key(key: bytes) -> list[list[int]]:
    nk = len(key) // 4
    if nk not in (4, 6, 8):
        raise ValueError(f"Unsupported AES key size: {len(key)}")
    nr = nk + 6
    words = [list(key[4 * i : 4 * i + 4]) for i in range(nk)]
    for i in range(nk, 4 * (nr + 1)):
        temp = list(words[i - 1])
        if i % nk == 0:
            temp = [_SBOX[temp[(j + 1) % 4]] for j in range(4)]
            temp[0] ^= _RCON[i // nk - 1]
        elif nk > 6 and i % nk == 4:
            temp = [_SBOX[x] for x in temp]
        words.append([words[i - nk][j] ^ temp[j] for j in range(4)])
    return words


def _aes_encrypt_block(block: bytes, words: list[list[int]]) -> bytes:
    nr = len(words) // 4 - 1
    s = list(block)
    for c in range(4):
        w = words[c]
        for r in range(4):
            s[4 * c + r] ^= w[r]
    for rnd in range(1, nr + 1):
        s = [_SBOX[x] for x in s]
        s = [
            s[0], s[5], s[10], s[15],
            s[4], s[9], s[14], s[3],
            s[8], s[13], s[2], s[7],
            s[12], s[1], s[6], s[11],
        ]
        if rnd < nr:
            for c in range(4):
                a0, a1, a2, a3 = s[4 * c : 4 * c + 4]
                s[4 * c] = _gmul(a0, 2) ^ _gmul(a1, 3) ^ a2 ^ a3
                s[4 * c + 1] = a0 ^ _gmul(a1, 2) ^ _gmul(a2, 3) ^ a3
                s[4 * c + 2] = a0 ^ a1 ^ _gmul(a2, 2) ^ _gmul(a3, 3)
                s[4 * c + 3] = _gmul(a0, 3) ^ a1 ^ a2 ^ _gmul(a3, 2)
        for c in range(4):
            w = words[4 * rnd + c]
            for r in range(4):
                s[4 * c + r] ^= w[r]
    return bytes(s)


def _aes_decrypt_block(block: bytes, words: list[list[int]]) -> bytes:
    nr = len(words) // 4 - 1
    s = list(block)
    for c in range(4):
        w = words[4 * nr + c]
        for r in range(4):
            s[4 * c + r] ^= w[r]
    for rnd in range(nr - 1, -1, -1):
        s = [
            s[0], s[13], s[10], s[7],
            s[4], s[1], s[14], s[11],
            s[8], s[5], s[2], s[15],
            s[12], s[9], s[6], s[3],
        ]
        s = [_INV_SBOX[x] for x in s]
        for c in range(4):
            w = words[4 * rnd + c]
            for r in range(4):
                s[4 * c + r] ^= w[r]
        if rnd > 0:
            for c in range(4):
                a0, a1, a2, a3 = s[4 * c : 4 * c + 4]
                s[4 * c] = _gmul(a0, 14) ^ _gmul(a1, 11) ^ _gmul(a2, 13) ^ _gmul(a3, 9)
                s[4 * c + 1] = _gmul(a0, 9) ^ _gmul(a1, 14) ^ _gmul(a2, 11) ^ _gmul(a3, 13)
                s[4 * c + 2] = _gmul(a0, 13) ^ _gmul(a1, 9) ^ _gmul(a2, 14) ^ _gmul(a3, 11)
                s[4 * c + 3] = _gmul(a0, 11) ^ _gmul(a1, 13) ^ _gmul(a2, 9) ^ _gmul(a3, 14)
    return bytes(s)


def _aes_cbc_decrypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    if len(data) % 16 != 0:
        raise ValueError("AES-CBC ciphertext must be 16-byte aligned")
    if _HAS_CRYPTOGRAPHY:
        dec = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
        return dec.update(data) + dec.finalize()
    words = _expand_aes_key(key)
    out = bytearray(len(data))
    prev = iv
    for off in range(0, len(data), 16):
        blk = data[off : off + 16]
        plain = _aes_decrypt_block(blk, words)
        for i in range(16):
            out[off + i] = plain[i] ^ prev[i]
        prev = blk
    return bytes(out)


def _aes_cbc_encrypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    if len(data) % 16 != 0:
        raise ValueError("AES-CBC plaintext must be 16-byte aligned")
    if _HAS_CRYPTOGRAPHY:
        enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
        return enc.update(data) + enc.finalize()
    words = _expand_aes_key(key)
    out = bytearray(len(data))
    prev = iv
    for off in range(0, len(data), 16):
        xored = bytes(data[off + i] ^ prev[i] for i in range(16))
        blk = _aes_encrypt_block(xored, words)
        out[off : off + 16] = blk
        prev = blk
    return bytes(out)


def _aes_ecb_decrypt(key: bytes, data: bytes) -> bytes:
    if len(data) % 16 != 0:
        raise ValueError("AES-ECB ciphertext must be 16-byte aligned")
    if _HAS_CRYPTOGRAPHY:
        dec = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
        return dec.update(data) + dec.finalize()
    words = _expand_aes_key(key)
    out = bytearray(len(data))
    for off in range(0, len(data), 16):
        out[off : off + 16] = _aes_decrypt_block(data[off : off + 16], words)
    return bytes(out)


def _aes_ecb_encrypt(key: bytes, data: bytes) -> bytes:
    if len(data) % 16 != 0:
        raise ValueError("AES-ECB plaintext must be 16-byte aligned")
    if _HAS_CRYPTOGRAPHY:
        enc = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
        return enc.update(data) + enc.finalize()
    words = _expand_aes_key(key)
    out = bytearray(len(data))
    for off in range(0, len(data), 16):
        out[off : off + 16] = _aes_encrypt_block(data[off : off + 16], words)
    return bytes(out)


# ---------------------------------------------------------------------------
# ZTE binary container & compression layer
# ---------------------------------------------------------------------------
@dataclasses.dataclass
class ZteConfigMeta:
    profile_id: str
    profile_label: str
    payload_type: int
    key_str: str
    iv_str: str
    signature: bytes = b""
    include_outer_header: bool = False
    outer_little_endian: bool = False
    outer_version: int = 0
    include_unencrypted_length: bool = False
    chunk_size: int = 65536
    zlib_level: int = zlib.Z_BEST_COMPRESSION
    incorrect_compressed_size: bool = False


@dataclasses.dataclass
class TelnetInfo:
    ts_enable: str
    lan_enable: str
    wan_enable: str
    username: str
    password: str
    port: int
    lan_ip_hint: str = ""
    product_hint: str = ""


@dataclasses.dataclass
class UnlockConfigResult:
    output_dir: Path
    original_bin: Path
    original_xml: Path
    unlocked_xml: Path
    unlocked_bin: Path
    report_path: Path
    meta: ZteConfigMeta
    telnet_before: TelnetInfo
    telnet_after: TelnetInfo
    changes: list[dict]
    report: dict


def _detect_zlib_level(compressed_chunk: bytes) -> int:
    if len(compressed_chunk) < 2:
        return zlib.Z_BEST_COMPRESSION
    cmf, flg = compressed_chunk[0], compressed_chunk[1]
    if (cmf & 0x0F) != 8:
        return zlib.Z_BEST_COMPRESSION
    flevel = (flg >> 6) & 0x03
    return {3: 9, 2: 6, 1: 5, 0: 1}.get(flevel, 9)


def _compress_zte_zlib(
    xml: bytes,
    chunk_size: int = 65536,
    zlib_level: int = 9,
    incorrect_compressed_size: bool = False,
) -> bytes:
    _require(chunk_size > 0, "Invalid zlib chunk size")
    cumulative = 60
    crc = 0
    chunks_buf = io.BytesIO()
    last_packed_len = 0
    for offset in range(0, len(xml), chunk_size):
        block = xml[offset : offset + chunk_size]
        packed = zlib.compress(block, zlib_level)
        crc = zlib.crc32(packed, crc) & 0xFFFFFFFF
        last_packed_len = len(packed)
        if len(block) < chunk_size:
            more = 0
        else:
            cumulative += len(packed) + 12
            more = cumulative
        chunks_buf.write(struct.pack(">3I", len(block), len(packed), more))
        chunks_buf.write(packed)
    if incorrect_compressed_size and last_packed_len:
        cumulative += last_packed_len + 12

    hdr_prefix = struct.pack(">6I", PAYLOAD_MAGIC, 0, len(xml), cumulative, chunk_size, crc)
    hdr_crc = zlib.crc32(hdr_prefix) & 0xFFFFFFFF
    return hdr_prefix + struct.pack(">9I", hdr_crc, 0, 0, 0, 0, 0, 0, 0, 0) + chunks_buf.getvalue()


def _decompress_zte_zlib(compressed: bytes, *, allow_aes_padding: bool = False) -> tuple[bytes, int, int, bool]:
    _require(len(compressed) >= 60, "Compressed payload header is truncated")
    inner = struct.unpack(">15I", compressed[:60])
    _require(
        inner[0:2] == (PAYLOAD_MAGIC, 0) and inner[7:] == (0,) * 8,
        "Unsupported compression format",
    )
    uncompressed_len, cumulative_len, chunk_size, data_crc, hdr_crc = inner[2:7]
    _require(
        0 < uncompressed_len <= MAX_CONFIG_BYTES and 1024 <= chunk_size <= 1024 * 1024,
        "Unsupported XML size or compression chunk size",
    )
    _require(hdr_crc == (zlib.crc32(compressed[:24]) & 0xFFFFFFFF), "Compression header CRC mismatch")

    cursor = 60
    total = bytearray()
    crc = 0
    detected_level = zlib.Z_BEST_COMPRESSION
    incorrect_cum = False
    while True:
        _require(cursor + 12 <= len(compressed), "Missing compression block")
        size, packed_size, next_block = struct.unpack(">3I", compressed[cursor : cursor + 12])
        cursor += 12
        _require(0 < size <= chunk_size and 0 < packed_size <= len(compressed) - cursor, "Invalid compression block size")
        packed = compressed[cursor : cursor + packed_size]
        if len(total) == 0:
            detected_level = _detect_zlib_level(packed)
        cursor += packed_size
        inflater = zlib.decompressobj()
        chunk = inflater.decompress(packed, size + 1)
        _require(
            len(chunk) == size and inflater.eof and not inflater.unused_data and not inflater.unconsumed_tail,
            "Invalid compressed block",
        )
        total.extend(chunk)
        _require(len(total) <= MAX_CONFIG_BYTES, "Decompressed configuration is too large")
        crc = zlib.crc32(packed, crc) & 0xFFFFFFFF
        if not next_block:
            if cumulative_len == cursor:
                incorrect_cum = True
            else:
                _require(cumulative_len == cursor - packed_size - 12, "Compression cumulative length mismatch")
            break
        _require(next_block == cursor, "Compression block offset mismatch")

    if allow_aes_padding:
        pad = compressed[cursor:]
        _require(len(pad) < 16 and pad == b"\x00" * len(pad), "Unexpected trailing data after zlib stream")
    else:
        _require(cursor == len(compressed), "Compression trailing bytes mismatch")
    _require(len(total) == uncompressed_len and crc == data_crc, "Compression data CRC/length mismatch")
    return bytes(total), chunk_size, detected_level, incorrect_cum


def _parse_outer_envelope(binary: bytes) -> tuple[int, bool, bool, int, bytes, int]:
    _require(4 <= len(binary) <= MAX_CONFIG_BYTES, "Unsupported configuration size")
    _require(not binary.startswith(b"BAMC"), "检测到 BAMC (Base64) 格式配置，请使用原厂网页导出的二进制 config.bin")

    pos = 0
    include_outer = False
    outer_le = False
    outer_ver = 0
    if len(binary) >= 128 and struct.unpack(">4I", binary[:16]) == ZTE_MAGIC:
        include_outer = True
        hdr_be = struct.unpack(">28I", binary[16:128])
        if hdr_be[2] == 0x4000000:
            outer_le = True
            hdr = struct.unpack("<28I", binary[16:128])
        else:
            hdr = hdr_be
        _require(hdr[2] == 4, f"Unsupported outer ZTE header tag: 0x{hdr[2]:x}")
        outer_ver = hdr[12]
        hdr_len, signed_size = hdr[13], hdr[14]
        _require(hdr_len == 128 and hdr_len + signed_size == len(binary), "Outer ZTE header size mismatch")
        pos = 128

    sig = b""
    if pos + 12 <= len(binary) and struct.unpack(">I", binary[pos : pos + 4])[0] == SIGNATURE_MAGIC:
        _, _, sig_len = struct.unpack(">3I", binary[pos : pos + 12])
        _require(sig_len <= 1024 and pos + 12 + sig_len + 60 <= len(binary), "Invalid configuration signature block")
        sig = binary[pos + 12 : pos + 12 + sig_len]
        pos += 12 + sig_len

    return pos, include_outer, outer_le, outer_ver, sig, 0


def _candidate_credentials(
    payload_type: int,
    signature: bytes,
    model: str = "auto",
    key: Optional[str] = None,
    iv: Optional[str] = None,
) -> list[tuple[str, str, str, str]]:
    """Return list of (profile_id, profile_label, key_str, iv_str)."""
    if model == "custom" or (key is not None and key != ""):
        _require(bool(key), "自定义模式必须提供 Key")
        iv_eff = iv if (iv is not None and iv != "") else key
        return [("custom", f"自定义 Key ({key[:4]}...)", key, iv_eff)]

    cands: list[tuple[str, str, str, str]] = []
    if model != "auto":
        prof = MODEL_PROFILES.get(model)
        _require(prof is not None, f"未知配置模型: {model}")
        cands.append((model, str(prof["label"]), str(prof["key"]), str(prof["iv"])))
        if model == "sr7110":
            alt = MODEL_PROFILES["sr7115_alt"]
            cands.append(("sr7115_alt", str(alt["label"]), str(alt["key"]), str(alt["iv"])))
        return cands

    if payload_type == 0:
        return [("plain", "明文 ZLIB (Type 0)", "", "")]

    for pid, prof in MODEL_PROFILES.items():
        cands.append((pid, str(prof["label"]), str(prof["key"]), str(prof["iv"])))

    if signature:
        sig_text = signature.decode("ascii", errors="ignore").strip("\x00 ")
        if sig_text:
            for base_sig in dict.fromkeys((sig_text, sig_text.replace(" ", ""))):
                for ks, ivs in SIGNATURE_SUFFIX_CANDIDATES:
                    cands.append((
                        f"sig:{base_sig}",
                        f"签名派生 ({base_sig})",
                        f"{base_sig}{ks}",
                        f"{base_sig}{ivs}" if payload_type != 3 else f"{base_sig}{ks}",
                    ))
    return cands


def _decrypt_payload_body(payload: bytes, payload_type: int, key_str: str, iv_str: str) -> bytes:
    if payload_type == 0:
        return payload
    _require(len(payload) >= 72, "Encrypted payload truncated")
    body = payload[60:]
    encrypted_buf = io.BytesIO()
    cursor = 0
    total_dec = 0
    while True:
        _require(cursor + 12 <= len(body), "Missing AES chunk header")
        c0, c1, more = struct.unpack(">3I", body[cursor : cursor + 12])
        cursor += 12
        if payload_type == 2:
            enc_len, dec_len = c0, c1
        else:
            dec_len, enc_len = c0, c1
        _require(enc_len > 0 and enc_len % 16 == 0 and enc_len <= len(body) - cursor, "Invalid AES payload lengths")
        _require(dec_len <= enc_len and enc_len - dec_len < 16, "Invalid AES decrypted length")
        encrypted_buf.write(body[cursor : cursor + enc_len])
        cursor += enc_len
        total_dec += dec_len
        if more == 0:
            break
    _require(cursor == len(body), "Trailing bytes after AES payload")
    cipher_data = encrypted_buf.getvalue()
    if payload_type == 2:
        aes_key = key_str.encode("utf-8").ljust(16, b"\0")[:16]
        return _aes_ecb_decrypt(aes_key, cipher_data)[:total_dec]
    if payload_type in (3, 4):
        aes_key = hashlib.sha256(key_str.encode("utf-8")).digest()
        iv_src = key_str if payload_type == 3 else iv_str
        aes_iv = hashlib.sha256(iv_src.encode("utf-8")).digest()[:16]
        return _aes_cbc_decrypt(aes_key, aes_iv, cipher_data)[:total_dec]
    raise ValueError(f"Unsupported ZTE payload type: {payload_type}")


def decode_zte_config(
    binary: bytes,
    model: str = "auto",
    key: Optional[str] = None,
    iv: Optional[str] = None,
) -> tuple[bytes, ZteConfigMeta]:
    """Decode and validate a ZTE config.bin into raw XML bytes + encoding metadata."""
    pos, include_outer, outer_le, outer_ver, sig, _ = _parse_outer_envelope(binary)
    payload = binary[pos:]
    _require(len(payload) >= 60, "Unsupported configuration payload size")
    header = struct.unpack(">15I", payload[:60])
    _require(header[0] == PAYLOAD_MAGIC, "Unsupported outer format: invalid ZTE payload magic")
    payload_type = header[1]
    _require(payload_type in (0, 2, 3, 4), f"Unsupported ZTE payload type: {payload_type}")

    if payload_type in (3, 4):
        _require(header[3:] == (0,) * 12, "Unsupported outer payload header fields")
    elif payload_type == 2:
        _require(header[5:] == (0,) * 10, "Unsupported Type-2 outer payload header fields")

    include_unenc_len = header[2] != 0
    candidates = _candidate_credentials(payload_type, sig, model=model, key=key, iv=iv)

    last_err: Optional[Exception] = None
    for pid, plabel, kstr, istr in candidates:
        try:
            compressed = _decrypt_payload_body(payload, payload_type, kstr, istr)
            xml, chunk_size, zlib_level, incorrect_cum = _decompress_zte_zlib(
                compressed, allow_aes_padding=(payload_type == 2)
            )
        except (ValueError, struct.error, zlib.error) as exc:
            last_err = exc
            if len(candidates) == 1:
                raise ValueError(str(exc)) from exc
            continue

        # Key and zlib CRC matched; any XML/DTD violation must surface directly.
        _require(
            b"<!DOCTYPE" not in xml.upper() and b"<!ENTITY" not in xml.upper(),
            "XML entities/DTD are not supported",
        )
        ET.fromstring(xml)
        meta = ZteConfigMeta(
            profile_id=pid,
            profile_label=plabel,
            payload_type=payload_type,
            key_str=kstr,
            iv_str=istr if payload_type != 3 else kstr,
            signature=sig,
            include_outer_header=include_outer,
            outer_little_endian=outer_le,
            outer_version=outer_ver,
            include_unencrypted_length=include_unenc_len,
            chunk_size=chunk_size,
            zlib_level=zlib_level,
            incorrect_compressed_size=incorrect_cum,
        )
        return xml, meta

    raise ValueError(
        "无法解密或校验 config.bin（已尝试 SR7110 / SR7115 / SR7410 及签名参数）。"
        f"最后错误: {last_err}"
    )


def encode_zte_config(xml: bytes, meta: ZteConfigMeta) -> bytes:
    """Re-encode XML using exact ZteConfigMeta parameters."""
    compressed = _compress_zte_zlib(
        xml,
        chunk_size=meta.chunk_size,
        zlib_level=meta.zlib_level,
        incorrect_compressed_size=meta.incorrect_compressed_size,
    )
    if meta.payload_type == 0:
        payload = compressed
    else:
        plain_len = len(compressed)
        padded = compressed + ((16 - (plain_len % 16)) % 16) * b"\0"
        if meta.payload_type == 2:
            aes_key = meta.key_str.encode("utf-8").ljust(16, b"\0")[:16]
            encrypted = _aes_ecb_encrypt(aes_key, padded)
            hdr = struct.pack(
                ">6I",
                PAYLOAD_MAGIC,
                2,
                len(encrypted) if meta.include_unencrypted_length else 0,
                len(encrypted) + 60 + 12,
                meta.chunk_size,
                0,
            )
            aes_hdr = struct.pack(">3I", len(encrypted), len(encrypted), 0)
        elif meta.payload_type in (3, 4):
            aes_key = hashlib.sha256(meta.key_str.encode("utf-8")).digest()
            iv_src = meta.key_str if meta.payload_type == 3 else meta.iv_str
            aes_iv = hashlib.sha256(iv_src.encode("utf-8")).digest()[:16]
            encrypted = _aes_cbc_encrypt(aes_key, aes_iv, padded)
            hdr = struct.pack(
                ">6I",
                PAYLOAD_MAGIC,
                meta.payload_type,
                len(encrypted) if meta.include_unencrypted_length else 0,
                0,
                0,
                0,
            )
            aes_hdr = struct.pack(">3I", plain_len, len(encrypted), 0)
        else:
            raise ValueError(f"Unsupported payload type: {meta.payload_type}")
        payload = hdr + struct.pack(">9I", *([0] * 9)) + aes_hdr + encrypted

    prefix = bytearray()
    sig_block = b""
    if meta.signature:
        sig_block = struct.pack(">3I", SIGNATURE_MAGIC, 0, len(meta.signature)) + meta.signature
    if meta.include_outer_header:
        full_len = len(payload) + len(sig_block)
        prefix.extend(struct.pack(">4I", *ZTE_MAGIC))
        outer_vals = [
            0, 0, 4, 0, 0, 0, 0, 0, 0, 0, 0, 64, meta.outer_version, 128, full_len,
            0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0,
        ]
        fmt = f'{"<" if meta.outer_little_endian else ">"}28I'
        prefix.extend(struct.pack(fmt, *outer_vals))
    return bytes(prefix) + sig_block + payload


def _verify_exact_roundtrip(binary: bytes, xml: bytes, meta: ZteConfigMeta) -> ZteConfigMeta:
    """Ensure re-encoding produces byte-for-byte identical binary before patching."""
    if encode_zte_config(xml, meta) == binary:
        return meta
    for lvl in (9, 6, 5, 1):
        cand = dataclasses.replace(meta, zlib_level=lvl)
        if encode_zte_config(xml, cand) == binary:
            return cand
    raise ValueError("Original encode/decode round trip differs: STOP, do not import")


# ---------------------------------------------------------------------------
# XML inspection & byte-preserving TelnetCfg patch
# ---------------------------------------------------------------------------
def _telnet_row_dict(xml: bytes) -> dict[str, str]:
    root = ET.fromstring(xml)
    tables = [t for t in root.iter("Tbl") if t.get("name") == "TelnetCfg"]
    _require(len(tables) == 1, "Expected exactly one TelnetCfg table")
    rows = tables[0].findall("Row")
    _require(len(rows) == 1 and rows[0].get("No") == "0", "Expected exactly one TelnetCfg Row 0")
    fields = rows[0].findall("DM")
    _require(len({f.get("name") for f in fields}) == len(fields), "Duplicate TelnetCfg fields")
    values = {str(f.get("name")): str(f.get("val", "")) for f in fields}
    _require(
        all(k in values for k in ("TS_Enable", "Lan_Enable", "Wan_Enable", "TS_UName", "TS_UPwd", "TS_Port")),
        "Required TelnetCfg fields missing",
    )
    return values


def extract_telnet_info(xml: bytes) -> TelnetInfo:
    values = _telnet_row_dict(xml)
    port_txt = values["TS_Port"].strip()
    _require(port_txt.isdigit() and 1 <= int(port_txt) <= 65535, f"Invalid TS_Port: {port_txt!r}")

    lan_ip = ""
    product_hint = ""
    try:
        root = ET.fromstring(xml)
        for tbl in root.iter("Tbl"):
            tname = tbl.get("name", "")
            for dm in tbl.iter("DM"):
                name = dm.get("name", "")
                val = (dm.get("val") or "").strip()
                if not lan_ip and tname in ("BrInfo", "ETH", "Br0", "LAN", "IPv4Addr") and name in ("IPAddr", "LocalIP", "IpAddress"):
                    if re.fullmatch(r"192\.168\.\d+\.\d+|10\.\d+\.\d+\.\d+|172\.\d+\.\d+\.\d+", val):
                        lan_ip = val
                if not product_hint and name in ("ProductName", "ModelName", "SoftwareVer") and val:
                    product_hint = val
    except Exception:
        pass

    return TelnetInfo(
        ts_enable=values["TS_Enable"],
        lan_enable=values["Lan_Enable"],
        wan_enable=values["Wan_Enable"],
        username=values["TS_UName"],
        password=values["TS_UPwd"],
        port=int(port_txt),
        lan_ip_hint=lan_ip,
        product_hint=product_hint,
    )


def patch_telnet_lan_only(xml: bytes) -> tuple[bytes, list[dict]]:
    """Surgically flip only TelnetCfg Row 0 TS_Enable and Lan_Enable to 1, refusing WAN Telnet."""
    fields = _telnet_row_dict(xml)
    _require(fields["Wan_Enable"] == "0", "WAN Telnet must already be disabled (Wan_Enable=0); refusing")
    _require(
        fields["TS_Enable"] in ("0", "1") and fields["Lan_Enable"] in ("0", "1"),
        "Unsupported Telnet switch values",
    )
    tables = list(re.finditer(rb'<Tbl\b(?=[^>]*\bname="TelnetCfg")[^>]*>.*?</Tbl>', xml, re.S))
    _require(len(tables) == 1, "Unsupported XML layout for TelnetCfg")
    match = tables[0]
    table, changes = match.group(), []
    for field in ("TS_Enable", "Lan_Enable"):
        pattern = rb'(<DM\b(?=[^>]*\bname="' + field.encode() + rb'")[^>]*\bval=")([01])(")'
        hits = list(re.finditer(pattern, table))
        _require(len(hits) == 1, f"Unsupported XML layout for field {field}")
        if fields[field] == "0":
            table = re.sub(pattern, rb"\g<1>1\3", table)
            changes.append({"table": "TelnetCfg", "row": "0", "field": field, "before": "0", "after": "1"})

    modified = xml[: match.start()] + table + xml[match.end() :]
    expected = dict(fields, TS_Enable="1", Lan_Enable="1")
    _require(_telnet_row_dict(modified) == expected, "Unexpected Telnet field changes")
    return modified, changes


def _private_write(path: Path, data: bytes) -> None:
    """Create a new private file without overwriting or following symlinks."""
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
    if os.name == "posix":
        os.chmod(path, 0o600)


def unlock_config_file(
    source_path: Path,
    output_dir: Path,
    *,
    model: str = "auto",
    key: Optional[str] = None,
    iv: Optional[str] = None,
) -> UnlockConfigResult:
    """Decrypt source config.bin, verify byte-exact round-trip, enable LAN Telnet, and write outputs."""
    binary = source_path.read_bytes()
    xml, meta = decode_zte_config(binary, model=model, key=key, iv=iv)
    meta = _verify_exact_roundtrip(binary, xml, meta)

    before_info = extract_telnet_info(xml)
    modified_xml, changes = patch_telnet_lan_only(xml)
    after_info = extract_telnet_info(modified_xml)
    unlocked_bin = encode_zte_config(modified_xml, meta)

    check_xml, _ = decode_zte_config(unlocked_bin, model=model if model != "auto" else "custom",
                                     key=meta.key_str if meta.payload_type else None,
                                     iv=meta.iv_str if meta.payload_type else None) if meta.payload_type else decode_zte_config(unlocked_bin, model="auto")
    _require(check_xml == modified_xml, "Modified configuration round trip failed")

    output_dir.mkdir(mode=0o700, parents=True, exist_ok=False)
    if os.name == "posix":
        os.chmod(output_dir, 0o700)

    orig_bin_p = output_dir / "config-original.bin"
    orig_xml_p = output_dir / "config-original.xml"
    mod_xml_p = output_dir / "config-telnet-lan-only.xml"
    mod_bin_p = output_dir / "config-telnet-lan-only.bin"
    rep_p = output_dir / "report.json"

    for p, data in (
        (orig_bin_p, binary),
        (orig_xml_p, xml),
        (mod_xml_p, modified_xml),
        (mod_bin_p, unlocked_bin),
    ):
        _private_write(p, data)

    # Deliberately omit TS_UPwd or any credentials/Wi-Fi secrets from report.json.
    report = {
        "profile_id": meta.profile_id,
        "profile_label": meta.profile_label,
        "payload_type": meta.payload_type,
        "include_outer_header": meta.include_outer_header,
        "chunk_size": meta.chunk_size,
        "changes": changes,
        "wan_telnet_enabled": False,
        "telnet_port": after_info.port,
        "credentials_preserved": True,
        "original_roundtrip_identical": True,
        "modified_roundtrip_identical": True,
        "original_sha256": hashlib.sha256(binary).hexdigest(),
        "modified_sha256": hashlib.sha256(unlocked_bin).hexdigest(),
    }
    _private_write(rep_p, (json.dumps(report, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))

    return UnlockConfigResult(
        output_dir=output_dir,
        original_bin=orig_bin_p,
        original_xml=orig_xml_p,
        unlocked_xml=mod_xml_p,
        unlocked_bin=mod_bin_p,
        report_path=rep_p,
        meta=meta,
        telnet_before=before_info,
        telnet_after=after_info,
        changes=changes,
        report=report,
    )
