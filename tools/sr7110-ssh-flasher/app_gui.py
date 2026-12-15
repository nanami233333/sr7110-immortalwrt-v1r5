"""SR7110 / SR7115 (BE5100 Pro+) One-Click SSH Flashing & Packaging Desktop GUI."""
from __future__ import annotations

import os
import queue
import subprocess
import sys
import threading
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox
from typing import Optional

import customtkinter as ctk

from firmware_engine import (
    FirmwareBundle,
    ValidationReport,
    discover_firmware_bundles,
    find_default_release_dir,
    validate_bundle,
)
from fit_packager import extract_templates_from_collect_zip, pack_sr7110_all_in_one
from ssh_flasher import (
    DeviceProbeResult,
    FlashOptions,
    FlashResult,
    SR7110SSHClient,
    find_matching_web_uboot,
)
from stock_collector import CollectOptions, CollectResult, collect_stock_profile
from telnet_unlock import (
    RAM_BASE_DIR,
    ZteTelnetShell,
    check_ssh_cache_status,
    default_ssh_cache_dir,
    deploy_ssh_over_telnet,
    manage_ssh_over_telnet,
    prefetch_ssh_packages,
    probe_over_telnet,
    validate_port,
    validate_rfc1918_lan_ip,
)
from zte_config_unlock import unlock_config_file

FONT_FAMILY = "Microsoft YaHei UI"
FONT_MONO = "Consolas"

COLOR_PRIMARY = "#2563EB"
COLOR_PRIMARY_HOVER = "#1D4ED8"
COLOR_SUCCESS = "#10B981"
COLOR_SUCCESS_HOVER = "#059669"
COLOR_WARN = "#F59E0B"
COLOR_WARN_HOVER = "#D97706"
COLOR_DANGER = "#EF4444"
COLOR_MUTED = "#94A3B8"


def get_app_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def get_asset_path(rel: str) -> Optional[Path]:
    cands = []
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        cands.append(Path(sys._MEIPASS) / "assets" / rel)
    cands.append(Path(__file__).resolve().parent / "assets" / rel)
    for p in cands:
        if p.is_file():
            return p
    return None


class ConfirmFlashDialog(ctk.CTkToplevel):
    def __init__(self, parent: ctk.CTk, summary_lines: list[tuple[str, str]], dry_run: bool):
        super().__init__(parent)
        self.confirmed = False
        self.title("安全刷写二次确认" if not dry_run else "干跑预演确认")
        self.geometry("620x480")
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()

        banner = ctk.CTkFrame(self, fg_color=COLOR_WARN if dry_run else COLOR_PRIMARY, corner_radius=0, height=56)
        banner.pack(fill="x")
        banner.pack_propagate(False)
        ctk.CTkLabel(
            banner,
            text="🧪 干跑预演模式（仅上传与门禁检测，不写入闪存）" if dry_run else "⚡ 即将执行 SR7110 B 槽 Header-Last 原子刷写",
            font=(FONT_FAMILY, 14, "bold"),
            text_color="white",
        ).pack(side="left", padx=18)

        body = ctk.CTkFrame(self, fg_color="transparent")
        body.pack(fill="both", expand=True, padx=20, pady=14)

        info_box = ctk.CTkFrame(body, corner_radius=10)
        info_box.pack(fill="x", pady=(0, 12))
        for k, v in summary_lines:
            row = ctk.CTkFrame(info_box, fg_color="transparent")
            row.pack(fill="x", padx=12, pady=3)
            ctk.CTkLabel(row, text=k, font=(FONT_FAMILY, 12, "bold"), width=124, anchor="w").pack(side="left")
            ctk.CTkLabel(row, text=v, font=(FONT_MONO, 11), anchor="w", wraplength=430, justify="left").pack(
                side="left", fill="x", expand=True
            )

        guard = ctk.CTkFrame(body, corner_radius=10, border_width=1, border_color=COLOR_SUCCESS)
        guard.pack(fill="x", pady=(0, 12))
        ctk.CTkLabel(
            guard,
            text=(
                "128MiB SPI-NAND 安全护栏声明：\n"
                "• 原厂 A 槽 [0x800000, 0x3500000) 及 bootloader/tags/wifi/B 前缀全程只读保护；\n"
                "• 保留 0x314 字节 RootFS 封装与保留区 [0x60c0000, 0x60e0000)；\n"
                "• 严格执行「擦旧 B 头 → 写内核/RootFS → SHA256 回读 → 最后提交 B 头」；\n"
                "• 独立 Plugin (30MiB @ 0x6200000) 默认保留；完成后请断电 8~10 秒冷启动。"
            ),
            font=(FONT_FAMILY, 11),
            justify="left",
            anchor="w",
        ).pack(fill="x", padx=12, pady=10)

        btn_row = ctk.CTkFrame(body, fg_color="transparent")
        btn_row.pack(fill="x", side="bottom")
        ctk.CTkButton(btn_row, text="取消", width=120, height=38, fg_color="gray40", command=self._cancel).pack(side="left")
        ctk.CTkButton(
            btn_row,
            text="确认开始预演" if dry_run else "我已核对设备与固件，开始安全刷写",
            height=38,
            fg_color=COLOR_WARN if dry_run else COLOR_SUCCESS,
            hover_color=COLOR_WARN_HOVER if dry_run else COLOR_SUCCESS_HOVER,
            font=(FONT_FAMILY, 13, "bold"),
            command=self._ok,
        ).pack(side="right", fill="x", expand=True, padx=(12, 0))

        self.update_idletasks()
        px = parent.winfo_rootx() + (parent.winfo_width() - self.winfo_width()) // 2
        py = parent.winfo_rooty() + (parent.winfo_height() - self.winfo_height()) // 2
        self.geometry(f"+{max(0, px)}+{max(0, py)}")

    def _ok(self) -> None:
        self.confirmed = True
        self.destroy()

    def _cancel(self) -> None:
        self.confirmed = False
        self.destroy()


class ColdBootDialog(ctk.CTkToplevel):
    def __init__(self, parent: ctk.CTk, result: FlashResult):
        super().__init__(parent)
        self.title("刷写完成 — 请断电冷启动" if not result.dry_run else "干跑预演通过")
        self.geometry("560x360")
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()

        banner = ctk.CTkFrame(self, fg_color=COLOR_SUCCESS, corner_radius=0, height=56)
        banner.pack(fill="x")
        banner.pack_propagate(False)
        ctk.CTkLabel(
            banner,
            text="✅ B 槽原子刷写与全段 SHA256 回读 PASS！" if not result.dry_run else "✅ 干跑预演门禁全部通过（未写闪存）",
            font=(FONT_FAMILY, 14, "bold"),
            text_color="white",
        ).pack(side="left", padx=18)

        body = ctk.CTkFrame(self, fg_color="transparent")
        body.pack(fill="both", expand=True, padx=20, pady=16)
        if result.dry_run:
            guide = (
                f"预演耗时: {result.elapsed_sec:.1f} 秒\n\n"
                "设备 128MiB MTD 布局、Active=A 槽、B 槽前缀 CRC32、零坏块扫描、\n"
                "本地与远端上传校验均已全部通过。\n\n"
                "如需正式写入 B 槽，请取消勾选「干跑预演模式」后再次执行。"
            )
        else:
            guide = (
                f"刷写耗时: {result.elapsed_sec:.1f} 秒（原厂 A 槽与 B 前缀完好保留）\n\n"
                "后续步骤：\n"
                "1. 拔掉路由器电源线，等待 8 ~ 10 秒后重新插电完成冷启动（复位 PCIe MT7992）；\n"
                "2. 等待约 2 ~ 3 分钟完成首次初始化；\n"
                "3. 网线接入 LAN 口，打开 http://192.168.5.1 （或 http://sr7110.lan）；\n"
                "4. 如需回退原厂 A 系统，可在 LuCI「系统 → 切回原厂系统」或本工具安全工具箱切回。"
            )
        if result.backup_dir:
            guide += f"\n\n本地备份目录:\n{result.backup_dir}"

        ctk.CTkLabel(body, text=guide, font=(FONT_FAMILY, 12), justify="left", anchor="nw", wraplength=510).pack(
            fill="both", expand=True
        )
        ctk.CTkButton(body, text="我知道了", width=150, height=36, fg_color=COLOR_PRIMARY, command=self.destroy).pack(
            side="bottom", anchor="e"
        )

        self.update_idletasks()
        px = parent.winfo_rootx() + (parent.winfo_width() - self.winfo_width()) // 2
        py = parent.winfo_rooty() + (parent.winfo_height() - self.winfo_height()) // 2
        self.geometry(f"+{max(0, px)}+{max(0, py)}")


class SR7110FlasherApp(ctk.CTk):
    def __init__(self) -> None:
        super().__init__()
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")

        self.title("中兴巡天/晴天 BE5100 Pro+ (SR7110 / SR7115) 一键刷写系统 v2.0")
        try:
            scale = float(self._get_window_scaling())
        except Exception:
            scale = 1.0
        scr_w = int(self.winfo_screenwidth() / max(scale, 0.5))
        scr_h = int(self.winfo_screenheight() / max(scale, 0.5))
        init_w = max(920, min(1280, scr_w - 60))
        init_h = max(600, min(840, scr_h - 80))
        self.geometry(f"{init_w}x{init_h}+{max(0, (scr_w - init_w) // 2)}+{max(0, (scr_h - init_h) // 2)}")
        self.minsize(880, 560)

        ico = get_asset_path("app.ico")
        if ico:
            try:
                self.iconbitmap(str(ico))
            except Exception:
                pass

        self.ssh = SR7110SSHClient(log_cb=self._threadsafe_log)
        self.probe_res: Optional[DeviceProbeResult] = None
        self.discovered_bundles: list[FirmwareBundle] = []
        self.current_bundle: Optional[FirmwareBundle] = None
        self.current_validation: Optional[ValidationReport] = None
        self.busy = False
        self._closing = False
        self._ui_queue: "queue.Queue" = queue.Queue()
        self.backup_root = get_app_base_dir() / "backups"
        self.collect_root = get_app_base_dir() / "collections"
        self.release_root = get_app_base_dir() / "final-release"
        self.unlock_root = get_app_base_dir() / "telnet-unlocks"
        self.ssh_client_root = get_app_base_dir() / "ssh-keys"
        self.ssh_cache_dir = default_ssh_cache_dir(get_app_base_dir())
        self._last_backup_dir: Optional[Path] = None
        self._last_collect_zip: Optional[Path] = None
        self._last_collect_report: str = ""
        self._last_unlock_dir: Optional[Path] = None
        self._last_unlocked_bin: Optional[Path] = None
        self._expected_host_key: Optional[str] = None

        # SSH vars
        self.var_host = ctk.StringVar(value="192.168.5.1")
        self.var_port = ctk.StringVar(value="22")
        self.var_user = ctk.StringVar(value="root")
        self.var_pass = ctk.StringVar(value="")
        self.var_auth_mode = ctk.StringVar(value="密码")
        self.var_key_path = ctk.StringVar(value="")
        self.var_show_pass = ctk.BooleanVar(value=False)

        # Flash vars
        self.var_web_uboot_path = ctk.StringVar(value="")
        self.var_fw_source = ctk.StringVar(value="自动识别目录")
        self.var_release_dir = ctk.StringVar(value="")
        self.var_selected_bundle = ctk.StringVar(value="")
        self.var_web_file = ctk.StringVar(value="")
        self.var_raw_file = ctk.StringVar(value="")
        self.var_manual_k = ctk.StringVar(value="")
        self.var_manual_r = ctk.StringVar(value="")
        self.var_manual_h = ctk.StringVar(value="")
        self.var_aes_key = ctk.StringVar(value="")

        self.var_flash_mode = ctk.StringVar(value="full")
        self.var_backup = ctk.BooleanVar(value=True)
        self.var_reset_plugin = ctk.BooleanVar(value=False)
        self.var_allow_enc = ctk.BooleanVar(value=False)
        self.var_dry_run = ctk.BooleanVar(value=True)

        # Packager vars
        self.var_pkg_zip = ctk.StringVar(value="")
        self.var_pkg_hdr = ctk.StringVar(value="")
        self.var_pkg_pfx = ctk.StringVar(value="")
        self.var_pkg_renv = ctk.StringVar(value="")
        self.var_pkg_image = ctk.StringVar(value="")
        self.var_pkg_dtb = ctk.StringVar(value="")
        self.var_pkg_fit = ctk.StringVar(value="")
        self.var_pkg_sqfs = ctk.StringVar(value="")
        self.var_pkg_aes = ctk.StringVar(value="")
        self.var_pkg_tag = ctk.StringVar(value="V1R1-SR7110")
        self.var_pkg_out = ctk.StringVar(value=str(self.release_root))

        # Collector vars
        self.var_collect_dir = ctk.StringVar(value=str(self.collect_root))
        self.var_collect_note = ctk.StringVar(value="")
        self.var_collect_prefixes = ctk.BooleanVar(value=True)
        self.var_collect_khead = ctk.BooleanVar(value=True)
        self.var_collect_renv = ctk.BooleanVar(value=True)
        self.var_collect_fdt = ctk.BooleanVar(value=True)
        self.var_collect_bl = ctk.BooleanVar(value=False)

        # Foolproof Telnet / SSH unlock vars
        self.var_cfg_in = ctk.StringVar(value="")
        self.var_cfg_model = ctk.StringVar(value="自动识别 (SR7110/SR7115/SR7410)")
        self.var_cfg_key = ctk.StringVar(value="")
        self.var_cfg_iv = ctk.StringVar(value="")
        self.var_cfg_out = ctk.StringVar(value=str(self.unlock_root))

        self.var_telnet_port = ctk.StringVar(value="23")
        self.var_telnet_user = ctk.StringVar(value="")
        self.var_telnet_pass = ctk.StringVar(value="")
        self.var_show_telnet_pass = ctk.BooleanVar(value=False)
        self.var_ssh_deploy_port = ctk.StringVar(value="22")
        self.var_ssh_bind_ip = ctk.StringVar(value="")
        self.var_ssh_deploy_mode = ctk.StringVar(value="ram")
        self.var_ssh_pubkey = ctk.StringVar(value="")
        self.var_ssh_privkey = ctk.StringVar(value="")
        self.var_allow_untested_boot = ctk.BooleanVar(value=False)

        self._build_ui()
        self._init_default_firmware_dir()
        self._refresh_ssh_cache_badge()
        self._autoload_saved_ssh_credentials(self.var_host.get().strip())
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(30, self._drain_ui_queue)

    def _build_ui(self) -> None:
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(1, weight=1)

        top = ctk.CTkFrame(self, height=62, corner_radius=0)
        top.grid(row=0, column=0, columnspan=2, sticky="ew")
        top.grid_propagate(False)
        top.grid_columnconfigure(1, weight=1)

        tw = ctk.CTkFrame(top, fg_color="transparent")
        tw.grid(row=0, column=0, padx=18, pady=8, sticky="w")
        ctk.CTkLabel(tw, text="ZTE BE5100 Pro+ (SR7110 / SR7115) 一键刷写系统", font=(FONT_FAMILY, 16, "bold")).pack(anchor="w")
        ctk.CTkLabel(
            tw,
            text="128MiB SPI-NAND · 512MiB DDR3 · 原厂 A 槽只读保护 · +0x314 封装保留 · SR71WEB1 & Header-Last",
            font=(FONT_FAMILY, 11),
            text_color=COLOR_MUTED,
        ).pack(anchor="w")

        rh = ctk.CTkFrame(top, fg_color="transparent")
        rh.grid(row=0, column=2, padx=18, pady=10, sticky="e")
        self.lbl_conn_pill = ctk.CTkLabel(
            rh, text="● 未连接", font=(FONT_FAMILY, 12, "bold"),
            fg_color="#334155", text_color="#E2E8F0", corner_radius=14, padx=12, pady=4
        )
        self.lbl_conn_pill.pack(side="left", padx=(0, 10))
        ctk.CTkButton(
            rh, text="安全红线", width=80, height=30, fg_color="transparent", border_width=1,
            border_color="#64748B", font=(FONT_FAMILY, 12), command=self._show_safety_guide
        ).pack(side="left", padx=(0, 8))
        self.btn_theme = ctk.CTkButton(
            rh, text="浅色模式", width=80, height=30, fg_color="transparent", border_width=1,
            border_color="#64748B", font=(FONT_FAMILY, 12), command=self._toggle_theme
        )
        self.btn_theme.pack(side="left")

        left = ctk.CTkScrollableFrame(self, width=342, fg_color="transparent", corner_radius=0)
        left.grid(row=1, column=0, sticky="nsew", padx=(8, 4), pady=8)
        self._build_sidebar(left)

        self.tabs = ctk.CTkTabview(self, corner_radius=12)
        self.tabs.grid(row=1, column=1, sticky="nsew", padx=(6, 10), pady=10)
        self._build_tab_flash(self.tabs.add("固件选择与一键刷写"))
        self._build_tab_unlock(self.tabs.add("傻瓜解锁 Telnet/SSH"))
        self._build_tab_packager(self.tabs.add("一键固件封装工作台"))
        self._build_tab_collect(self.tabs.add("原厂版本采集"))
        self._build_tab_nand(self.tabs.add("128MiB 分区图与安全护栏"))
        self._build_tab_log(self.tabs.add("实时终端与详细日志"))

    def _build_sidebar(self, parent: ctk.CTkFrame) -> None:
        c1 = ctk.CTkFrame(parent, corner_radius=12)
        c1.pack(fill="x", pady=(0, 8))
        ctk.CTkLabel(c1, text="① SSH 路由器连接", font=(FONT_FAMILY, 14, "bold")).pack(anchor="w", padx=14, pady=(9, 6))

        r_ip = ctk.CTkFrame(c1, fg_color="transparent")
        r_ip.pack(fill="x", padx=14, pady=3)
        ctk.CTkLabel(r_ip, text="IP 地址", width=56, anchor="w", font=(FONT_FAMILY, 12)).pack(side="left")
        ctk.CTkEntry(r_ip, textvariable=self.var_host, font=(FONT_MONO, 12), height=29).pack(side="left", fill="x", expand=True)

        r_quick = ctk.CTkFrame(c1, fg_color="transparent")
        r_quick.pack(fill="x", padx=14, pady=(0, 4))
        ctk.CTkLabel(r_quick, text="快捷:", width=56, anchor="w", font=(FONT_FAMILY, 11), text_color=COLOR_MUTED).pack(side="left")
        for ip_txt in ("192.168.5.1", "192.168.1.1"):
            ctk.CTkButton(
                r_quick, text=ip_txt, width=90, height=22, font=(FONT_MONO, 10),
                fg_color="#334155", hover_color="#475569", command=lambda v=ip_txt: self._select_quick_host(v)
            ).pack(side="left", padx=(0, 6))

        r_pu = ctk.CTkFrame(c1, fg_color="transparent")
        r_pu.pack(fill="x", padx=14, pady=3)
        ctk.CTkLabel(r_pu, text="端口", width=56, anchor="w", font=(FONT_FAMILY, 12)).pack(side="left")
        ctk.CTkEntry(r_pu, textvariable=self.var_port, width=60, font=(FONT_MONO, 12), height=30).pack(side="left")
        ctk.CTkLabel(r_pu, text="用户", width=40, anchor="e", font=(FONT_FAMILY, 12)).pack(side="left", padx=(8, 6))
        ctk.CTkEntry(r_pu, textvariable=self.var_user, font=(FONT_MONO, 12), height=30).pack(side="left", fill="x", expand=True)

        self.seg_auth = ctk.CTkSegmentedButton(
            c1, values=["密码", "私钥"], variable=self.var_auth_mode, font=(FONT_FAMILY, 12), command=self._on_auth_mode_change
        )
        self.seg_auth.pack(fill="x", padx=14, pady=(8, 6))

        self.frm_pass = ctk.CTkFrame(c1, fg_color="transparent")
        self.frm_pass.pack(fill="x", padx=14, pady=2)
        ctk.CTkLabel(self.frm_pass, text="密码", width=56, anchor="w", font=(FONT_FAMILY, 12)).pack(side="left")
        self.ent_pass = ctk.CTkEntry(self.frm_pass, textvariable=self.var_pass, show="*", font=(FONT_MONO, 12), height=30)
        self.ent_pass.pack(side="left", fill="x", expand=True)
        ctk.CTkCheckBox(
            self.frm_pass, text="显示", variable=self.var_show_pass, width=48, font=(FONT_FAMILY, 11),
            command=lambda: self.ent_pass.configure(show="" if self.var_show_pass.get() else "*")
        ).pack(side="left", padx=(6, 0))

        self.frm_key = ctk.CTkFrame(c1, fg_color="transparent")
        ctk.CTkLabel(self.frm_key, text="私钥", width=56, anchor="w", font=(FONT_FAMILY, 12)).pack(side="left")
        ctk.CTkEntry(self.frm_key, textvariable=self.var_key_path, font=(FONT_MONO, 11), height=30).pack(side="left", fill="x", expand=True)
        ctk.CTkButton(self.frm_key, text="浏览", width=48, height=30, font=(FONT_FAMILY, 11), command=self._browse_key).pack(side="left", padx=(6, 0))

        r_cbtn = ctk.CTkFrame(c1, fg_color="transparent")
        r_cbtn.pack(fill="x", padx=14, pady=(8, 4))
        self.btn_connect = ctk.CTkButton(
            r_cbtn, text="连接并安全体检", height=34, fg_color=COLOR_PRIMARY, hover_color=COLOR_PRIMARY_HOVER,
            font=(FONT_FAMILY, 13, "bold"), command=self._on_connect_click
        )
        self.btn_connect.pack(side="left", fill="x", expand=True)
        self.btn_reprobe = ctk.CTkButton(
            r_cbtn, text="重检", width=54, height=34, fg_color="#334155", state="disabled", command=self._on_reprobe_click
        )
        self.btn_reprobe.pack(side="left", padx=(8, 0))
        ctk.CTkButton(
            c1,
            text="🔓 原厂未开 SSH？点此傻瓜式解锁",
            height=28,
            fg_color="#0F766E",
            hover_color="#115E59",
            font=(FONT_FAMILY, 11, "bold"),
            command=lambda: self.tabs.set("傻瓜解锁 Telnet/SSH"),
        ).pack(fill="x", padx=14, pady=(2, 9))

        c2 = ctk.CTkFrame(parent, corner_radius=12)
        c2.pack(fill="x", pady=(0, 8))
        ctk.CTkLabel(c2, text="② 设备安全体检状态", font=(FONT_FAMILY, 14, "bold")).pack(anchor="w", padx=14, pady=(10, 6))
        self.probe_labels: dict[str, ctk.CTkLabel] = {}
        for key, label_txt in (
            ("os", "识别系统"),
            ("slot", "当前运行槽"),
            ("mtd", "128M 布局"),
            ("prefix", "B 槽前缀"),
            ("bad", "坏块扫描"),
            ("serial", "A / B 序号"),
            ("tmp", "暂存空间"),
        ):
            row = ctk.CTkFrame(c2, fg_color="transparent")
            row.pack(fill="x", padx=14, pady=1)
            ctk.CTkLabel(row, text=label_txt, width=80, anchor="w", font=(FONT_FAMILY, 11), text_color=COLOR_MUTED).pack(side="left")
            lbl = ctk.CTkLabel(row, text="—", anchor="w", font=(FONT_MONO, 11), wraplength=232, justify="left")
            lbl.pack(side="left", fill="x", expand=True)
            self.probe_labels[key] = lbl

        self.lbl_gate_banner = ctk.CTkLabel(
            c2, text="请先通过 SSH 连接路由器以执行 128MiB 硬件体检。", font=(FONT_FAMILY, 11),
            fg_color="#1E293B", text_color="#CBD5E1", corner_radius=8, wraplength=296, justify="left", padx=10, pady=8
        )
        self.lbl_gate_banner.pack(fill="x", padx=14, pady=(6, 8))

        c3 = ctk.CTkFrame(parent, corner_radius=12)
        c3.pack(fill="x", pady=(0, 4))
        ctk.CTkLabel(c3, text="③ 安全工具箱", font=(FONT_FAMILY, 14, "bold")).pack(anchor="w", padx=14, pady=(8, 5))
        self.btn_backup_now = ctk.CTkButton(
            c3, text="备份关键分区到本地 (tags/wifi/A/B头)", height=30,
            fg_color="#334155", state="disabled", command=self._on_backup_now
        )
        self.btn_backup_now.pack(fill="x", padx=14, pady=(0, 6))
        self.btn_switch_slot = ctk.CTkButton(
            c3, text="切回原厂 A 槽 (仅 B 槽可用)", height=32, fg_color=COLOR_WARN, text_color="#0F172A",
            font=(FONT_FAMILY, 12, "bold"), state="disabled", command=self._on_switch_slot_click
        )
        self.btn_switch_slot.pack(fill="x", padx=14, pady=(0, 6))
        ctk.CTkButton(
            c3, text="打开本地备份目录", height=28, fg_color="transparent", border_width=1,
            border_color="#475569", command=self._open_backup_dir
        ).pack(fill="x", padx=14, pady=(0, 8))

    def _build_tab_flash(self, parent: ctk.CTkFrame) -> None:
        scroll = ctk.CTkScrollableFrame(parent, fg_color="transparent", corner_radius=0)
        scroll.pack(fill="both", expand=True, padx=2, pady=2)

        ub = ctk.CTkFrame(scroll, corner_radius=12, border_width=1, border_color="#0284C7")
        ub.pack(fill="x", pady=(0, 8))
        ctk.CTkLabel(ub, text="⭐ 不死 Web U-Boot 刷入与管理 (B 槽前缀 [0..0x180000))", font=(FONT_FAMILY, 14, "bold"), text_color="#38BDF8").pack(
            anchor="w", padx=14, pady=(10, 4)
        )
        ctk.CTkLabel(
            ub,
            text="仅改写变更的 128KiB 块并校验实机 B 前缀 CRC32 + SR71WEB1 标识，绝不触碰 mtd0 与原厂 A 槽。",
            font=(FONT_FAMILY, 11), text_color="#CBD5E1", justify="left", wraplength=760
        ).pack(anchor="w", padx=14, pady=(0, 6))
        ub_file = ctk.CTkFrame(ub, fg_color="transparent")
        ub_file.pack(fill="x", padx=14, pady=(0, 6))
        ctk.CTkLabel(ub_file, text="Web U-Boot", width=82, anchor="w", font=(FONT_FAMILY, 11)).pack(side="left")
        ctk.CTkEntry(ub_file, textvariable=self.var_web_uboot_path, placeholder_text="自动匹配 assets/UBOOT-B-PREFIX-WEB-*.bin 或手动选择", font=(FONT_MONO, 11), height=29).pack(
            side="left", fill="x", expand=True
        )
        ctk.CTkButton(ub_file, text="浏览", width=62, height=29, command=self._browse_web_uboot).pack(side="left", padx=(6, 0))
        ub_btns = ctk.CTkFrame(ub, fg_color="transparent")
        ub_btns.pack(fill="x", padx=14, pady=(0, 10))
        self.btn_install_web_uboot = ctk.CTkButton(
            ub_btns, text="一键刷入不死 Web U-Boot（需先连接原厂 A 槽）", height=34, fg_color="#0284C7",
            font=(FONT_FAMILY, 12, "bold"), state="disabled", command=lambda: self._on_install_web_uboot_click(False)
        )
        self.btn_install_web_uboot.pack(side="left", fill="x", expand=True, padx=(0, 8))
        self.btn_dryrun_web_uboot = ctk.CTkButton(
            ub_btns, text="模拟校验 (Dry-Run)", width=140, height=34, fg_color="#334155",
            state="disabled", command=lambda: self._on_install_web_uboot_click(True)
        )
        self.btn_dryrun_web_uboot.pack(side="left")

        f_card = ctk.CTkFrame(scroll, corner_radius=12)
        f_card.pack(fill="x", pady=(0, 7))
        hdr = ctk.CTkFrame(f_card, fg_color="transparent")
        hdr.pack(fill="x", padx=14, pady=(9, 6))
        ctk.CTkLabel(hdr, text="1. 选择固件来源", font=(FONT_FAMILY, 14, "bold")).pack(side="left")
        ctk.CTkSegmentedButton(
            hdr,
            values=["自动识别目录", "Web 单文件 (.bin)", "45MiB 整槽 (.raw)", "手动选三件套"],
            variable=self.var_fw_source, font=(FONT_FAMILY, 11), command=self._on_fw_source_change
        ).pack(side="right")

        self.frm_fw_dir = ctk.CTkFrame(f_card, fg_color="transparent")
        self.frm_fw_dir.pack(fill="x", padx=16, pady=(0, 10))
        r_dir = ctk.CTkFrame(self.frm_fw_dir, fg_color="transparent")
        r_dir.pack(fill="x", pady=3)
        ctk.CTkLabel(r_dir, text="固件目录", width=78, anchor="w").pack(side="left")
        ctk.CTkEntry(r_dir, textvariable=self.var_release_dir, font=(FONT_MONO, 11), height=30).pack(side="left", fill="x", expand=True)
        ctk.CTkButton(r_dir, text="浏览", width=60, height=30, command=self._browse_release_dir).pack(side="left", padx=(6, 0))
        ctk.CTkButton(r_dir, text="扫描", width=60, height=30, fg_color="#334155", command=self._scan_release_dir).pack(side="left", padx=(6, 0))
        r_ver = ctk.CTkFrame(self.frm_fw_dir, fg_color="transparent")
        r_ver.pack(fill="x", pady=(5, 2))
        ctk.CTkLabel(r_ver, text="选择版本", width=78, anchor="w").pack(side="left")
        self.opt_bundle = ctk.CTkOptionMenu(
            r_ver, values=["(请先选择或通过工作台生成固件)"], variable=self.var_selected_bundle,
            height=32, command=self._on_bundle_selected
        )
        self.opt_bundle.pack(side="left", fill="x", expand=True)

        self.frm_fw_web = ctk.CTkFrame(f_card, fg_color="transparent")
        r_web = ctk.CTkFrame(self.frm_fw_web, fg_color="transparent")
        r_web.pack(fill="x", pady=4)
        ctk.CTkLabel(r_web, text="SR71WEB1", width=78, anchor="w").pack(side="left")
        ctk.CTkEntry(r_web, textvariable=self.var_web_file, font=(FONT_MONO, 11), height=30).pack(side="left", fill="x", expand=True)
        ctk.CTkButton(r_web, text="浏览", width=70, height=30, command=self._browse_web_bundle).pack(side="left", padx=(6, 0))

        self.frm_fw_raw = ctk.CTkFrame(f_card, fg_color="transparent")
        r_raw = ctk.CTkFrame(self.frm_fw_raw, fg_color="transparent")
        r_raw.pack(fill="x", pady=4)
        ctk.CTkLabel(r_raw, text="45MiB raw", width=78, anchor="w").pack(side="left")
        ctk.CTkEntry(r_raw, textvariable=self.var_raw_file, font=(FONT_MONO, 11), height=30).pack(side="left", fill="x", expand=True)
        ctk.CTkButton(r_raw, text="浏览", width=70, height=30, command=self._browse_raw).pack(side="left", padx=(6, 0))

        self.frm_fw_manual = ctk.CTkFrame(f_card, fg_color="transparent")
        for lbl, var, kind in (("Kernel", self.var_manual_k, "kernel"), ("RootFS", self.var_manual_r, "root"), ("Header", self.var_manual_h, "header")):
            rm = ctk.CTkFrame(self.frm_fw_manual, fg_color="transparent")
            rm.pack(fill="x", pady=2)
            ctk.CTkLabel(rm, text=lbl, width=78, anchor="w").pack(side="left")
            ctk.CTkEntry(rm, textvariable=var, font=(FONT_MONO, 11), height=28).pack(side="left", fill="x", expand=True)
            ctk.CTkButton(rm, text="浏览", width=60, height=28, command=lambda k=kind: self._browse_manual_part(k)).pack(side="left", padx=(6, 0))

        r_aes = ctk.CTkFrame(f_card, fg_color="transparent")
        r_aes.pack(fill="x", padx=16, pady=(0, 10))
        ctk.CTkLabel(r_aes, text="AES密钥(可选)", width=86, anchor="w", font=(FONT_FAMILY, 11), text_color=COLOR_MUTED).pack(side="left")
        ctk.CTkEntry(r_aes, textvariable=self.var_aes_key, placeholder_text="若校验原厂加密内核，输入 32 位十六进制 AES-128 密钥", font=(FONT_MONO, 11), height=28).pack(
            side="left", fill="x", expand=True
        )
        ctk.CTkButton(r_aes, text="重验", width=56, height=28, fg_color="#334155", command=self._trigger_validation_async).pack(side="left", padx=(6, 0))

        v_card = ctk.CTkFrame(scroll, corner_radius=12)
        v_card.pack(fill="x", pady=(0, 7))
        vh = ctk.CTkFrame(v_card, fg_color="transparent")
        vh.pack(fill="x", padx=14, pady=(9, 4))
        ctk.CTkLabel(vh, text="2. 本地固件完整性与前缀交叉校验", font=(FONT_FAMILY, 14, "bold")).pack(side="left")
        self.lbl_val_badge = ctk.CTkLabel(vh, text="等待选择固件", font=(FONT_FAMILY, 12, "bold"), fg_color="#334155", corner_radius=10, padx=10, pady=3)
        self.lbl_val_badge.pack(side="right")

        self.val_rows: dict[str, ctk.CTkLabel] = {}
        for k, title in (("header", "校验头 Header"), ("kernel", "内核 Kernel"), ("rootfs", "RootFS (+0x314)"), ("detail", "匹配详情")):
            row = ctk.CTkFrame(v_card, fg_color="transparent")
            row.pack(fill="x", padx=16, pady=2)
            ctk.CTkLabel(row, text=title, width=116, anchor="w", font=(FONT_FAMILY, 11, "bold"), text_color=COLOR_MUTED).pack(side="left")
            lbl = ctk.CTkLabel(row, text="—", anchor="w", font=(FONT_MONO, 11), wraplength=640, justify="left")
            lbl.pack(side="left", fill="x", expand=True)
            self.val_rows[k] = lbl
        ctk.CTkFrame(v_card, height=6, fg_color="transparent").pack()

        o_card = ctk.CTkFrame(scroll, corner_radius=12)
        o_card.pack(fill="x", pady=(0, 7))
        ctk.CTkLabel(o_card, text="3. 刷写模式与安全策略", font=(FONT_FAMILY, 14, "bold")).pack(anchor="w", padx=14, pady=(9, 4))
        mr = ctk.CTkFrame(o_card, fg_color="transparent")
        mr.pack(fill="x", padx=14)
        for val, txt in (
            ("full", "完整刷入 B 槽（Kernel + RootFS + Header · 推荐）"),
            ("rootfs_only", "仅更新 RootFS + Header（保留现存同版本内核）"),
            ("header_only", "仅写回 B 槽校验头（2 秒快速恢复 B 槽启动）"),
        ):
            ctk.CTkRadioButton(mr, text=txt, variable=self.var_flash_mode, value=val, command=self._on_flash_mode_change).pack(anchor="w", pady=2)

        cr = ctk.CTkFrame(o_card, fg_color="transparent")
        cr.pack(fill="x", padx=14, pady=(4, 8))
        ctk.CTkCheckBox(cr, text="刷前自动备份 tags/wifi/A头/B前缀/B头 到本地 backups/", variable=self.var_backup).pack(anchor="w", pady=2)
        self.chk_plugin = ctk.CTkCheckBox(
            cr, text="重置独立 Plugin / Overlay 分区 (30MiB @ 0x6200000，默认不擦除)", variable=self.var_reset_plugin
        )
        self.chk_plugin.pack(anchor="w", pady=2)
        ctk.CTkCheckBox(
            cr, text="允许刷入原厂加密内核载荷 (未提供 AES 密钥时仍核验封装 CRC32)",
            variable=self.var_allow_enc, command=self._trigger_validation_async
        ).pack(anchor="w", pady=2)
        ctk.CTkCheckBox(
            cr, text="干跑预演模式 (Dry-Run：仅上传与全门禁检测，绝不擦写闪存 · 建议首次先跑)",
            variable=self.var_dry_run, text_color=COLOR_WARN, command=self._refresh_action_button
        ).pack(anchor="w", pady=2)

        p_card = ctk.CTkFrame(scroll, corner_radius=12)
        p_card.pack(fill="x", pady=(0, 2))
        sr = ctk.CTkFrame(p_card, fg_color="transparent")
        sr.pack(fill="x", padx=14, pady=(10, 8))
        self.step_pills: dict[str, ctk.CTkLabel] = {}
        for skey, sname in (
            ("verify_local", "① 本地校验"),
            ("backup", "② 分区备份"),
            ("upload", "③ 上传核验"),
            ("flash", "④ 擦写闪存"),
            ("commit", "⑤ 提交校验头"),
            ("done", "⑥ 冷启动"),
        ):
            pill = ctk.CTkLabel(sr, text=sname, font=(FONT_FAMILY, 11, "bold"), fg_color="#1E293B", text_color="#94A3B8", corner_radius=8, padx=8, pady=5)
            pill.pack(side="left", expand=True, fill="x", padx=3)
            self.step_pills[skey] = pill

        self.progress_bar = ctk.CTkProgressBar(p_card, height=14, corner_radius=7)
        self.progress_bar.set(0)
        self.progress_bar.pack(fill="x", padx=16, pady=(0, 6))
        self.lbl_progress_text = ctk.CTkLabel(p_card, text="就绪：请先连接 SSH 并选择已通过校验的固件。", text_color=COLOR_MUTED, anchor="w")
        self.lbl_progress_text.pack(fill="x", padx=14, pady=(0, 8))
        self.btn_start_flash = ctk.CTkButton(
            p_card, text="开始安全刷入 B 槽", height=40, fg_color=COLOR_SUCCESS, font=(FONT_FAMILY, 14, "bold"),
            state="disabled", command=self._on_start_flash_click
        )
        self.btn_start_flash.pack(fill="x", padx=14, pady=(0, 10))

    def _build_tab_unlock(self, parent: ctk.CTkFrame) -> None:
        scroll = ctk.CTkScrollableFrame(parent, fg_color="transparent", corner_radius=0)
        scroll.pack(fill="both", expand=True, padx=2, pady=2)

        # Card 1: Step 1 - Offline config.bin Telnet Enabler
        c1 = ctk.CTkFrame(scroll, corner_radius=12, border_width=1, border_color="#0F766E")
        c1.pack(fill="x", pady=(0, 8))
        ctk.CTkLabel(
            c1,
            text="第一步：离线解锁原厂 config.bin 局域网 Telnet（支持 SR7110 / SR7115 / SR7410）",
            font=(FONT_FAMILY, 14, "bold"),
            text_color="#2DD4BF",
        ).pack(anchor="w", padx=14, pady=(10, 4))
        ctk.CTkLabel(
            c1,
            text=(
                "操作向导：1. 浏览器登录路由器后台 → 系统 → 备份配置 → 导出「用户配置 config.bin」；  "
                "2. 下方选择该文件一键生成「config-telnet-lan-only.bin」；  "
                "3. 回到路由器后台「恢复用户配置」导入生成的文件并等待设备重启即可。"
            ),
            font=(FONT_FAMILY, 11),
            text_color="#CBD5E1",
            justify="left",
            wraplength=760,
        ).pack(anchor="w", padx=14, pady=(0, 8))

        r_in = ctk.CTkFrame(c1, fg_color="transparent")
        r_in.pack(fill="x", padx=14, pady=3)
        ctk.CTkLabel(r_in, text="原厂 config.bin", width=110, anchor="w", font=(FONT_FAMILY, 11)).pack(side="left")
        ctk.CTkEntry(
            r_in,
            textvariable=self.var_cfg_in,
            placeholder_text="选择从路由器后台导出的 config.bin 备份文件",
            font=(FONT_MONO, 11),
            height=29,
        ).pack(side="left", fill="x", expand=True)
        ctk.CTkButton(
            r_in,
            text="浏览",
            width=64,
            height=29,
            command=lambda: self._browse_generic(self.var_cfg_in, False, "选择原厂 config.bin"),
        ).pack(side="left", padx=(6, 0))

        r_mdl = ctk.CTkFrame(c1, fg_color="transparent")
        r_mdl.pack(fill="x", padx=14, pady=3)
        ctk.CTkLabel(r_mdl, text="机型配置格式", width=110, anchor="w", font=(FONT_FAMILY, 11)).pack(side="left")
        self.opt_cfg_model = ctk.CTkOptionMenu(
            r_mdl,
            values=[
                "自动识别 (SR7110/SR7115/SR7410)",
                "SR7110 / SR7115 (BE5100 Pro+)",
                "SR7410 (BE7200 Pro+)",
                "自定义 Key/IV",
            ],
            variable=self.var_cfg_model,
            height=29,
            command=self._on_cfg_model_change,
        )
        self.opt_cfg_model.pack(side="left", fill="x", expand=True)

        self.frm_cfg_custom = ctk.CTkFrame(c1, fg_color="transparent")
        ctk.CTkLabel(self.frm_cfg_custom, text="自定义 Key", width=80, anchor="w", font=(FONT_FAMILY, 11)).pack(side="left")
        ctk.CTkEntry(self.frm_cfg_custom, textvariable=self.var_cfg_key, font=(FONT_MONO, 11), height=28).pack(
            side="left", fill="x", expand=True, padx=(0, 8)
        )
        ctk.CTkLabel(self.frm_cfg_custom, text="IV", width=26, anchor="w", font=(FONT_FAMILY, 11)).pack(side="left")
        ctk.CTkEntry(self.frm_cfg_custom, textvariable=self.var_cfg_iv, font=(FONT_MONO, 11), height=28).pack(
            side="left", fill="x", expand=True
        )

        r_out = ctk.CTkFrame(c1, fg_color="transparent")
        r_out.pack(fill="x", padx=14, pady=3)
        ctk.CTkLabel(r_out, text="输出目录", width=110, anchor="w", font=(FONT_FAMILY, 11)).pack(side="left")
        ctk.CTkEntry(r_out, textvariable=self.var_cfg_out, font=(FONT_MONO, 11), height=28).pack(
            side="left", fill="x", expand=True
        )
        ctk.CTkButton(
            r_out,
            text="浏览",
            width=64,
            height=28,
            command=lambda: self._browse_generic(self.var_cfg_out, True, "选择 Telnet 配置输出父目录"),
        ).pack(side="left", padx=(6, 0))

        r_c1_btns = ctk.CTkFrame(c1, fg_color="transparent")
        r_c1_btns.pack(fill="x", padx=14, pady=(6, 4))
        self.btn_unlock_cfg = ctk.CTkButton(
            r_c1_btns,
            text="✨ 一键解密并生成 LAN Telnet 配置 (保持 WAN 关闭 + 账号密码不变)",
            height=34,
            fg_color="#0F766E",
            hover_color="#115E59",
            font=(FONT_FAMILY, 12, "bold"),
            command=self._on_unlock_config_click,
        )
        self.btn_unlock_cfg.pack(side="left", fill="x", expand=True)
        self.btn_open_unlock_dir = ctk.CTkButton(
            r_c1_btns,
            text="📂 打开输出目录",
            width=120,
            height=34,
            fg_color="#334155",
            command=self._open_unlock_dir,
        )
        self.btn_open_unlock_dir.pack(side="left", padx=(8, 0))

        self.lbl_cfg_status = ctk.CTkLabel(
            c1,
            text="提示：生成后工具会自动读取您的 TS_UName / TS_UPwd 填入下方第二步（密码不会写入任何报告文件）。",
            font=(FONT_FAMILY, 11),
            text_color="#94A3B8",
            anchor="w",
            justify="left",
            wraplength=760,
        )
        self.lbl_cfg_status.pack(fill="x", padx=14, pady=(2, 10))

        # Card 2: Step 2 - Telnet -> Root Dropbear SSH + Auto-Handoff
        c2 = ctk.CTkFrame(scroll, corner_radius=12, border_width=1, border_color="#1D4ED8")
        c2.pack(fill="x", pady=(0, 8))
        ctk.CTkLabel(
            c2,
            text="第二步：Telnet 一键开启 Root SSH（免命令行，部署后自动连入右侧体检）",
            font=(FONT_FAMILY, 14, "bold"),
            text_color="#60A5FA",
        ).pack(anchor="w", padx=14, pady=(10, 4))

        cache_bar = ctk.CTkFrame(c2, corner_radius=8, fg_color="#1E293B")
        cache_bar.pack(fill="x", padx=14, pady=(2, 8))
        self.lbl_ssh_cache = ctk.CTkLabel(
            cache_bar,
            text="正在检测离线 SSH 组件包缓存...",
            font=(FONT_FAMILY, 11, "bold"),
            anchor="w",
        )
        self.lbl_ssh_cache.pack(side="left", fill="x", expand=True, padx=10, pady=6)
        self.btn_prefetch_ssh = ctk.CTkButton(
            cache_bar,
            text="📥 预下载离线 SSH 组件包 (6/6 IPK)",
            width=210,
            height=28,
            fg_color="#334155",
            hover_color="#475569",
            font=(FONT_FAMILY, 11),
            command=self._on_prefetch_ssh_click,
        )
        self.btn_prefetch_ssh.pack(side="right", padx=8, pady=5)

        r_t1 = ctk.CTkFrame(c2, fg_color="transparent")
        r_t1.pack(fill="x", padx=14, pady=3)
        ctk.CTkLabel(r_t1, text="路由器 IP", width=86, anchor="w", font=(FONT_FAMILY, 11)).pack(side="left")
        ctk.CTkEntry(r_t1, textvariable=self.var_host, width=140, font=(FONT_MONO, 11), height=28).pack(side="left")
        ctk.CTkLabel(r_t1, text="Telnet端口", width=74, anchor="e", font=(FONT_FAMILY, 11)).pack(side="left", padx=(8, 4))
        ctk.CTkEntry(r_t1, textvariable=self.var_telnet_port, width=64, font=(FONT_MONO, 11), height=28).pack(side="left")
        ctk.CTkLabel(r_t1, text="SSH端口", width=66, anchor="e", font=(FONT_FAMILY, 11)).pack(side="left", padx=(8, 4))
        ctk.CTkEntry(r_t1, textvariable=self.var_ssh_deploy_port, width=64, font=(FONT_MONO, 11), height=28).pack(side="left")
        ctk.CTkLabel(r_t1, text="本机网卡IP", width=76, anchor="e", font=(FONT_FAMILY, 11)).pack(side="left", padx=(8, 4))
        ctk.CTkEntry(
            r_t1, textvariable=self.var_ssh_bind_ip, placeholder_text="留空自动", font=(FONT_MONO, 11), height=28
        ).pack(side="left", fill="x", expand=True)

        r_t2 = ctk.CTkFrame(c2, fg_color="transparent")
        r_t2.pack(fill="x", padx=14, pady=3)
        ctk.CTkLabel(r_t2, text="Telnet 账号", width=86, anchor="w", font=(FONT_FAMILY, 11)).pack(side="left")
        ctk.CTkEntry(r_t2, textvariable=self.var_telnet_user, width=150, font=(FONT_MONO, 11), height=28).pack(side="left")
        ctk.CTkLabel(r_t2, text="Telnet 密码", width=80, anchor="e", font=(FONT_FAMILY, 11)).pack(side="left", padx=(8, 4))
        self.ent_telnet_pass = ctk.CTkEntry(
            r_t2, textvariable=self.var_telnet_pass, show="*", font=(FONT_MONO, 11), height=28
        )
        self.ent_telnet_pass.pack(side="left", fill="x", expand=True)
        ctk.CTkCheckBox(
            r_t2,
            text="显示",
            variable=self.var_show_telnet_pass,
            width=50,
            font=(FONT_FAMILY, 11),
            command=lambda: self.ent_telnet_pass.configure(show="" if self.var_show_telnet_pass.get() else "*"),
        ).pack(side="left", padx=(6, 0))

        r_mode = ctk.CTkFrame(c2, fg_color="transparent")
        r_mode.pack(fill="x", padx=14, pady=(6, 2))
        ctk.CTkLabel(r_mode, text="SSH 部署模式", width=86, anchor="w", font=(FONT_FAMILY, 11, "bold")).pack(side="left")
        ctk.CTkRadioButton(
            r_mode,
            text="⚡ 内存无痕模式 (/var 临时开启 · 零闪存写入 · 采集/刷机强烈推荐)",
            variable=self.var_ssh_deploy_mode,
            value="ram",
            font=(FONT_FAMILY, 11),
        ).pack(side="left", padx=(0, 14))
        ctk.CTkRadioButton(
            r_mode,
            text="💾 /Plugin 持久化模式 (原厂长期保留)",
            variable=self.var_ssh_deploy_mode,
            value="plugin",
            font=(FONT_FAMILY, 11),
        ).pack(side="left")

        r_key = ctk.CTkFrame(c2, fg_color="transparent")
        r_key.pack(fill="x", padx=14, pady=(4, 4))
        ctk.CTkLabel(r_key, text="公钥(.pub可选)", width=86, anchor="w", font=(FONT_FAMILY, 11)).pack(side="left")
        ctk.CTkEntry(
            r_key,
            textvariable=self.var_ssh_pubkey,
            placeholder_text="留空自动生成专用 Ed25519 密钥对（私钥仅保存在本地 ssh-keys/）",
            font=(FONT_MONO, 11),
            height=28,
        ).pack(side="left", fill="x", expand=True)
        ctk.CTkButton(
            r_key,
            text="浏览",
            width=60,
            height=28,
            command=lambda: self._browse_generic(self.var_ssh_pubkey, False, "选择 OpenSSH Ed25519 .pub 公钥"),
        ).pack(side="left", padx=(6, 0))

        r_tbtns = ctk.CTkFrame(c2, fg_color="transparent")
        r_tbtns.pack(fill="x", padx=14, pady=(6, 4))
        self.btn_telnet_doctor = ctk.CTkButton(
            r_tbtns,
            text="🩺 1. Telnet 只读体检",
            width=180,
            height=36,
            fg_color="#334155",
            hover_color="#475569",
            font=(FONT_FAMILY, 12, "bold"),
            command=self._on_telnet_doctor_click,
        )
        self.btn_telnet_doctor.pack(side="left")
        self.btn_deploy_ssh = ctk.CTkButton(
            r_tbtns,
            text="🚀 2. 一键开启 Root SSH 并自动连入刷机体检",
            height=36,
            fg_color=COLOR_PRIMARY,
            hover_color=COLOR_PRIMARY_HOVER,
            font=(FONT_FAMILY, 13, "bold"),
            command=self._on_deploy_ssh_click,
        )
        self.btn_deploy_ssh.pack(side="left", fill="x", expand=True, padx=(8, 0))

        self.lbl_telnet_status = ctk.CTkLabel(
            c2,
            text="就绪：路由器重启后，点击「Telnet 只读体检」或直接点击「一键开启 Root SSH」。",
            font=(FONT_FAMILY, 11),
            text_color="#94A3B8",
            anchor="w",
            justify="left",
            wraplength=760,
        )
        self.lbl_telnet_status.pack(fill="x", padx=14, pady=(2, 10))

        # Card 3: Optional /Plugin maintenance & clean rollback
        c3 = ctk.CTkFrame(scroll, corner_radius=12)
        c3.pack(fill="x", pady=(0, 4))
        ctk.CTkLabel(
            c3,
            text="第三步（可选 · /Plugin 持久化模式）：自启管理与无损卸载",
            font=(FONT_FAMILY, 13, "bold"),
        ).pack(anchor="w", padx=14, pady=(9, 4))
        ctk.CTkCheckBox(
            c3,
            text="允许在未收录哈希的 /etc/dlspeed_rt.tar.gz 原厂组件上注入自启钩子（先备份，不自动重启）",
            variable=self.var_allow_untested_boot,
            font=(FONT_FAMILY, 11),
        ).pack(anchor="w", padx=14, pady=(0, 6))
        r_mbtns = ctk.CTkFrame(c3, fg_color="transparent")
        r_mbtns.pack(fill="x", padx=14, pady=(0, 10))
        self.btn_ssh_status = ctk.CTkButton(
            r_mbtns, text="查询状态", height=30, fg_color="#334155", command=lambda: self._on_manage_ssh_click("status")
        )
        self.btn_ssh_status.pack(side="left", fill="x", expand=True, padx=(0, 6))
        self.btn_ssh_boot_on = ctk.CTkButton(
            r_mbtns, text="开启开机自启", height=30, fg_color="#0F766E", command=lambda: self._on_manage_ssh_click("enable-autostart")
        )
        self.btn_ssh_boot_on.pack(side="left", fill="x", expand=True, padx=(0, 6))
        self.btn_ssh_boot_off = ctk.CTkButton(
            r_mbtns, text="关闭开机自启", height=30, fg_color="#475569", command=lambda: self._on_manage_ssh_click("disable-autostart")
        )
        self.btn_ssh_boot_off.pack(side="left", fill="x", expand=True, padx=(0, 6))
        self.btn_ssh_uninstall = ctk.CTkButton(
            r_mbtns, text="彻底卸载隔离 SSH", height=30, fg_color="#991B1B", hover_color="#7F1D1D",
            command=lambda: self._on_manage_ssh_click("uninstall")
        )
        self.btn_ssh_uninstall.pack(side="left", fill="x", expand=True)

    def _build_tab_packager(self, parent: ctk.CTkFrame) -> None:
        scroll = ctk.CTkScrollableFrame(parent, fg_color="transparent", corner_radius=0)
        scroll.pack(fill="both", expand=True, padx=2, pady=2)

        info = ctk.CTkFrame(scroll, corner_radius=12, border_width=1, border_color="#334155")
        info.pack(fill="x", pady=(0, 8))
        ctk.CTkLabel(info, text="一键固件封装工作台 (Image + DTB + SquashFS + 原厂采集包 → 全套可刷制品)", font=(FONT_FAMILY, 14, "bold")).pack(
            anchor="w", padx=14, pady=(9, 4)
        )
        ctk.CTkLabel(
            info,
            text="自动从 SR7110_StockCollect_*.zip 提取本机 Header 模板、1.5MiB B 前缀与 +0x314 RootFS 封装头，校验 512MiB RAM 边界并输出三件套、SR71WEB1 单文件包、45MiB .raw 与 MANIFEST.json。",
            font=(FONT_FAMILY, 11), text_color="#CBD5E1", justify="left", wraplength=760
        ).pack(anchor="w", padx=14, pady=(0, 9))

        form = ctk.CTkFrame(scroll, corner_radius=12)
        form.pack(fill="x", pady=(0, 8))
        rows = [
            ("原厂采集ZIP", self.var_pkg_zip, True, False),
            ("Header模板(可选)", self.var_pkg_hdr, True, False),
            ("B前缀(可选)", self.var_pkg_pfx, True, False),
            ("0x314封装(可选)", self.var_pkg_renv, True, False),
            ("ARM64 Image", self.var_pkg_image, True, False),
            ("持久化 DTB", self.var_pkg_dtb, True, False),
            ("预编译 FIT(可选)", self.var_pkg_fit, True, False),
            ("SquashFS Root", self.var_pkg_sqfs, True, False),
            ("AES密钥(32hex)", self.var_pkg_aes, False, False),
            ("版本标签 Tag", self.var_pkg_tag, False, False),
            ("输出目录", self.var_pkg_out, True, True),
        ]
        for lbl, var, browse, is_dir in rows:
            r = ctk.CTkFrame(form, fg_color="transparent")
            r.pack(fill="x", padx=14, pady=3)
            ctk.CTkLabel(r, text=lbl, width=116, anchor="w", font=(FONT_FAMILY, 11)).pack(side="left")
            ctk.CTkEntry(r, textvariable=var, font=(FONT_MONO, 11), height=28).pack(side="left", fill="x", expand=True)
            if browse:
                ctk.CTkButton(
                    r, text="浏览", width=60, height=28,
                    command=lambda v=var, d=is_dir, t=lbl: self._browse_generic(v, d, t)
                ).pack(side="left", padx=(6, 0))

        self.btn_pack = ctk.CTkButton(
            scroll, text="⚡ 一键校验 512MiB 边界并生成全套刷机包", height=38,
            fg_color=COLOR_PRIMARY, hover_color=COLOR_PRIMARY_HOVER, font=(FONT_FAMILY, 13, "bold"),
            command=self._on_pack_click
        )
        self.btn_pack.pack(fill="x", pady=(0, 8))
        self.txt_pack_out = ctk.CTkTextbox(scroll, height=190, font=(FONT_MONO, 11), wrap="word")
        self.txt_pack_out.pack(fill="both", expand=True)
        self.txt_pack_out.insert("1.0", "（封装完成后将在此显示所有生成文件的大小、CRC32 与 SHA256，并自动加载到首页固件列表。）")
        self.txt_pack_out.configure(state="disabled")

    def _build_tab_collect(self, parent: ctk.CTkFrame) -> None:
        wrap = ctk.CTkScrollableFrame(parent, fg_color="transparent", corner_radius=0)
        wrap.pack(fill="both", expand=True, padx=2, pady=2)

        info = ctk.CTkFrame(wrap, corner_radius=12, border_width=1, border_color="#334155")
        info.pack(fill="x", pady=(0, 7))
        ctk.CTkLabel(info, text="1. SR7110 / SR7115 原厂只读信息与封装模板采集", font=(FONT_FAMILY, 14, "bold")).pack(anchor="w", padx=14, pady=(9, 4))
        ctk.CTkLabel(
            info,
            text="100% 只读采集，绝不读取 tags / wifi / oem_cfg / usercfg / defcfg / Plugin 等隐私分区。支持兼容旧版 ZTE 内核无 sysfs offset 及 whole_flash 别名。",
            font=(FONT_FAMILY, 11), text_color="#CBD5E1", justify="left", wraplength=760
        ).pack(anchor="w", padx=14, pady=(0, 9))

        opt = ctk.CTkFrame(wrap, corner_radius=12)
        opt.pack(fill="x", pady=(0, 7))
        r1 = ctk.CTkFrame(opt, fg_color="transparent")
        r1.pack(fill="x", padx=14, pady=(9, 3))
        ctk.CTkLabel(r1, text="导出目录", width=74, anchor="w").pack(side="left")
        ctk.CTkEntry(r1, textvariable=self.var_collect_dir, font=(FONT_MONO, 11), height=28).pack(side="left", fill="x", expand=True)
        ctk.CTkButton(r1, text="浏览", width=60, height=28, command=lambda: self._browse_generic(self.var_collect_dir, True, "选择采集目录")).pack(side="left", padx=(6, 0))

        r2 = ctk.CTkFrame(opt, fg_color="transparent")
        r2.pack(fill="x", padx=14, pady=3)
        ctk.CTkLabel(r2, text="设备备注", width=74, anchor="w").pack(side="left")
        ctk.CTkEntry(r2, textvariable=self.var_collect_note, placeholder_text="例如：巡天 BE5100 Pro+ 原厂版本号", height=28).pack(side="left", fill="x", expand=True)

        cg = ctk.CTkFrame(opt, fg_color="transparent")
        cg.pack(fill="x", padx=14, pady=(4, 9))
        cg.grid_columnconfigure(0, weight=1)
        cg.grid_columnconfigure(1, weight=1)
        ctk.CTkCheckBox(cg, text="包含 A/B 1.5MiB U-Boot 前缀", variable=self.var_collect_prefixes).grid(row=0, column=0, sticky="w", pady=2)
        ctk.CTkCheckBox(cg, text="包含内核头部 128KiB 样本", variable=self.var_collect_khead).grid(row=0, column=1, sticky="w", pady=2)
        ctk.CTkCheckBox(cg, text="包含 0x314 RootFS 封装头模板", variable=self.var_collect_renv).grid(row=1, column=0, sticky="w", pady=2)
        ctk.CTkCheckBox(cg, text="包含 /sys/firmware/fdt 设备树", variable=self.var_collect_fdt).grid(row=1, column=1, sticky="w", pady=2)
        ctk.CTkCheckBox(cg, text="包含 Bootloader 样本 (1MiB)", variable=self.var_collect_bl).grid(row=2, column=0, sticky="w", pady=2)

        act = ctk.CTkFrame(wrap, corner_radius=12)
        act.pack(fill="x", pady=(0, 7))
        self.collect_progress = ctk.CTkProgressBar(act, height=12)
        self.collect_progress.set(0)
        self.collect_progress.pack(fill="x", padx=14, pady=(10, 5))
        self.lbl_collect_status = ctk.CTkLabel(act, text="就绪：连接 SSH 后即可一键只读采集。", text_color=COLOR_MUTED, anchor="w")
        self.lbl_collect_status.pack(fill="x", padx=14, pady=(0, 6))
        br = ctk.CTkFrame(act, fg_color="transparent")
        br.pack(fill="x", padx=14, pady=(0, 10))
        self.btn_start_collect = ctk.CTkButton(br, text="开始只读采集并导出 ZIP", height=36, fg_color=COLOR_PRIMARY, state="disabled", command=self._on_start_collect_click)
        self.btn_start_collect.pack(side="left", fill="x", expand=True)
        ctk.CTkButton(br, text="打开目录", width=96, height=36, fg_color="#334155", command=self._open_collect_dir).pack(side="left", padx=(8, 0))
        self.btn_copy_report = ctk.CTkButton(br, text="复制报告", width=96, height=36, fg_color="#334155", state="disabled", command=self._copy_collect_report)
        self.btn_copy_report.pack(side="left", padx=(8, 0))

        rep = ctk.CTkFrame(wrap, corner_radius=12)
        rep.pack(fill="both", expand=True)
        ctk.CTkLabel(rep, text="采集报告预览 (REPORT.md)", font=(FONT_FAMILY, 13, "bold")).pack(anchor="w", padx=14, pady=(8, 4))
        self.txt_collect_report = ctk.CTkTextbox(rep, height=220, font=(FONT_MONO, 11), wrap="word")
        self.txt_collect_report.pack(fill="both", expand=True, padx=12, pady=(0, 10))
        self.txt_collect_report.configure(state="disabled")

    def _build_tab_nand(self, parent: ctk.CTkFrame) -> None:
        scroll = ctk.CTkScrollableFrame(parent, fg_color="transparent", corner_radius=0)
        scroll.pack(fill="both", expand=True, padx=2, pady=2)
        ctk.CTkLabel(scroll, text="SR7110 / SR7115 128MiB SPI-NAND 物理布局与护栏 (擦除块 0x20000)", font=(FONT_FAMILY, 14, "bold")).pack(
            anchor="w", padx=6, pady=(4, 8)
        )
        parts = [
            ("0x0000000..0x0800000", "8 MiB", "bootloader / tags / wifi / oem_cfg", "🔒 永久只读保护", "#334155"),
            ("0x0800000..0x3500000", "45 MiB", "kernel1 (原厂 A 槽，A Header @ 0x33e0000)", "🔒 永久只读保底", "#065F46"),
            ("0x3500000..0x3680000", "1.5 MiB", "kernel2 B 槽 U-Boot 前缀", "🔒 刷机时保护不擦写", "#334155"),
            ("0x3680000..0x3C80000", "6 MiB", "B 槽 Kernel (32B 封装 + FIT/加密载荷)", "✏ 原子擦写 + SHA256 回读", "#1E40AF"),
            ("0x3C80000..0x60C0000", "36.25 MiB", "B 槽 RootFS (保留 +0x314 封装，hsqs @ 0x3c80314)", "✏ 原子擦写 + SHA256 回读", "#1D4ED8"),
            ("0x60C0000..0x60E0000", "128 KiB", "保留间隙", "🔒 严禁越界擦写", "#475569"),
            ("0x60E0000..0x6100000", "128 KiB", "B 槽校验头 b_header (Header-Last 提交点)", "⚡ 最后写入 + 序号递增", "#B45309"),
            ("0x6100000..0x6200000", "1 MiB", "保留尾部", "🔒 严禁越界擦写", "#475569"),
            ("0x6200000..0x8000000", "30 MiB", "独立 Plugin / rootfs_data 分区", "♻ 默认保留，按需重置", "#4338CA"),
        ]
        for addr, size, desc, policy, color in parts:
            row = ctk.CTkFrame(scroll, corner_radius=8, fg_color=color)
            row.pack(fill="x", padx=6, pady=2)
            ctk.CTkLabel(row, text=addr, width=175, anchor="w", font=(FONT_MONO, 11), text_color="#E2E8F0").pack(side="left", padx=(10, 4), pady=7)
            ctk.CTkLabel(row, text=size, width=78, anchor="w", font=(FONT_MONO, 11, "bold"), text_color="#F8FAFC").pack(side="left", padx=4)
            ctk.CTkLabel(row, text=desc, anchor="w", font=(FONT_FAMILY, 11), text_color="#F1F5F9").pack(side="left", fill="x", expand=True, padx=4)
            ctk.CTkLabel(row, text=policy, width=185, anchor="e", font=(FONT_FAMILY, 11, "bold"), text_color="#FEF08A").pack(side="right", padx=10)

        ctk.CTkLabel(scroll, text="实时设备 /proc/mtd 与 versionstates 输出", font=(FONT_FAMILY, 13, "bold")).pack(anchor="w", padx=6, pady=(12, 6))
        self.txt_live_mtd = ctk.CTkTextbox(scroll, height=200, font=(FONT_MONO, 11))
        self.txt_live_mtd.pack(fill="both", expand=True, padx=6, pady=(0, 6))
        self.txt_live_mtd.insert("1.0", "（连接路由器后自动显示实时 /proc/mtd 与 versionstates）")
        self.txt_live_mtd.configure(state="disabled")

    def _build_tab_log(self, parent: ctk.CTkFrame) -> None:
        bar = ctk.CTkFrame(parent, fg_color="transparent")
        bar.pack(fill="x", pady=(0, 8))
        for txt, cmd_str in (
            ("查看 /proc/mtd", "cat /proc/mtd; for p in /sys/class/mtd/mtd[0-9]*; do echo -n \"${p##*/} off=\"; cat $p/offset 2>/dev/null || echo MISSING; done"),
            ("查看 versionstates", "cat /proc/zte/verinfo/versionstates 2>/dev/null || echo '无 versionstates'"),
            ("查看内存/空间", "free -m 2>/dev/null; df -h /tmp"),
            ("ImmortalWrt 体检", "uname -a; /usr/sbin/sr7110-switch-stock --check 2>&1; iwinfo 2>/dev/null | head -n 12"),
        ):
            ctk.CTkButton(bar, text=txt, height=28, fg_color="#334155", font=(FONT_FAMILY, 11), command=lambda c=cmd_str: self._run_quick_diag(c)).pack(
                side="left", padx=(0, 6)
            )
        ctk.CTkButton(bar, text="导出日志", width=80, height=28, fg_color=COLOR_PRIMARY, command=self._export_log).pack(side="right")
        ctk.CTkButton(bar, text="清空", width=60, height=28, fg_color="gray35", command=self._clear_log).pack(side="right", padx=(0, 6))

        self.txt_log = ctk.CTkTextbox(parent, font=(FONT_MONO, 11), wrap="word")
        self.txt_log.pack(fill="both", expand=True)
        for tag, col in (("INFO", "#CBD5E1"), ("PASS", "#34D399"), ("WARN", "#FBBF24"), ("ERROR", "#F87171"), ("CMD", "#60A5FA")):
            self.txt_log.tag_config(tag, foreground=col)
        self.txt_log.configure(state="disabled")

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _ui_call(self, fn) -> None:
        if not self._closing:
            self._ui_queue.put(fn)

    def _drain_ui_queue(self) -> None:
        if self._closing:
            return
        try:
            while True:
                fn = self._ui_queue.get_nowait()
                try:
                    fn()
                except Exception:
                    pass
        except queue.Empty:
            pass
        if not self._closing:
            self.after(30, self._drain_ui_queue)

    def _threadsafe_log(self, level: str, msg: str) -> None:
        self._ui_call(lambda: self._append_log(level, msg))

    def _append_log(self, level: str, msg: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        tag = level if level in ("INFO", "PASS", "WARN", "ERROR", "CMD") else "INFO"
        self.txt_log.configure(state="normal")
        self.txt_log.insert("end", f"[{ts}] [{tag:<5}] {msg}\n", tag)
        self.txt_log.see("end")
        self.txt_log.configure(state="disabled")

    def _clear_log(self) -> None:
        self.txt_log.configure(state="normal")
        self.txt_log.delete("1.0", "end")
        self.txt_log.configure(state="disabled")

    def _export_log(self) -> None:
        p = filedialog.asksaveasfilename(defaultextension=".log", initialfile=f"sr7110_flash_{datetime.now():%Y%m%d_%H%M%S}.log")
        if p:
            Path(p).write_text(self.txt_log.get("1.0", "end"), encoding="utf-8")

    def _toggle_theme(self) -> None:
        if ctk.get_appearance_mode().lower() == "dark":
            ctk.set_appearance_mode("light")
            self.btn_theme.configure(text="深色模式")
        else:
            ctk.set_appearance_mode("dark")
            self.btn_theme.configure(text="浅色模式")

    def _show_safety_guide(self) -> None:
        messagebox.showinfo(
            "SR7110 / SR7115 安全红线",
            "1. 原厂 A 槽 [0x800000, 0x3500000) 及 bootloader/tags/wifi/B 前缀全程只读；\n"
            "2. RootFS 必须保留 0x314 字节封装且 SquashFS 从 +0x314 开始，禁止剥离；\n"
            "3. 写入前必须通过 128MiB MTD 布局、Active=A 槽、零坏块及 B 前缀 CRC32 校验；\n"
            "4. 独立 Plugin (30MiB @ 0x6200000) 默认不擦除，首次全新刷入如需清空可单独勾选；\n"
            "5. 刷入后务必拔电 8~10 秒冷启动确保双频 MT7992 复位。",
        )

    def _browse_generic(self, var: ctk.StringVar, is_dir: bool, title: str) -> None:
        p = filedialog.askdirectory(title=title) if is_dir else filedialog.askopenfilename(title=title)
        if p:
            var.set(p)

    def _select_quick_host(self, host: str) -> None:
        self.var_host.set(host)
        self._autoload_saved_ssh_credentials(host)

    def _autoload_saved_ssh_credentials(self, host: str) -> bool:
        clean_host = host.strip()
        if not clean_host or (self.var_pass.get() and self.var_auth_mode.get() == "密码"):
            return False
        slug = clean_host.replace(".", "_")
        for mode in ("plugin", "ram"):
            cdir = self.ssh_client_root / f"{slug}_{mode}"
            priv = cdir / "id_ed25519"
            cfg = cdir / "ssh_config"
            kh = cdir / "known_hosts"
            if not priv.is_file():
                continue
            saved_user = ""
            if cfg.is_file():
                try:
                    m_u = re.search(r"(?m)^\s*User\s+(\S+)\s*$", cfg.read_text(encoding="utf-8"))
                    if m_u:
                        saved_user = m_u.group(1).strip()
                except OSError:
                    pass
            saved_hk: Optional[str] = None
            if kh.is_file():
                try:
                    for ln in kh.read_text(encoding="utf-8").splitlines():
                        parts = ln.strip().split(None, 2)
                        if len(parts) == 3 and parts[1].startswith("ssh-"):
                            saved_hk = f"{parts[1]} {parts[2]}"
                            break
                except OSError:
                    pass
            if saved_user:
                self.var_user.set(saved_user)
            self.var_auth_mode.set("私钥")
            self._on_auth_mode_change("私钥")
            self.var_key_path.set(str(priv))
            self._expected_host_key = saved_hk
            return True
        return False

    def _on_auth_mode_change(self, val: str) -> None:
        if val == "密码":
            self.frm_key.pack_forget()
            self.frm_pass.pack(fill="x", padx=14, pady=2, after=self.seg_auth)
        else:
            self.frm_pass.pack_forget()
            self.frm_key.pack(fill="x", padx=14, pady=2, after=self.seg_auth)

    def _browse_key(self) -> None:
        p = filedialog.askopenfilename(title="选择 SSH 私钥")
        if p:
            self._expected_host_key = None
            self.var_key_path.set(p)

    def _open_backup_dir(self) -> None:
        target = self._last_backup_dir or self.backup_root
        target.mkdir(parents=True, exist_ok=True)
        os.startfile(str(target))

    def _open_collect_dir(self) -> None:
        if self._last_collect_zip and self._last_collect_zip.is_file():
            subprocess.Popen(["explorer", "/select,", str(self._last_collect_zip)])
            return
        target = Path(self.var_collect_dir.get().strip() or str(self.collect_root))
        target.mkdir(parents=True, exist_ok=True)
        os.startfile(str(target))

    def _copy_collect_report(self) -> None:
        if self._last_collect_report:
            self.clipboard_clear()
            self.clipboard_append(self._last_collect_report)
            self.lbl_collect_status.configure(text="✓ 已复制采集报告摘要到剪贴板！", text_color="#34D399")

    # ------------------------------------------------------------------
    # Firmware Discovery & Validation
    # ------------------------------------------------------------------
    def _init_default_firmware_dir(self) -> None:
        d = find_default_release_dir(get_app_base_dir())
        if d:
            self.var_release_dir.set(str(d))
            self._scan_release_dir()

    def _on_fw_source_change(self, val: str) -> None:
        for frm in (self.frm_fw_dir, self.frm_fw_web, self.frm_fw_raw, self.frm_fw_manual):
            frm.pack_forget()
        if val == "自动识别目录":
            self.frm_fw_dir.pack(fill="x", padx=16, pady=(0, 10))
            self._on_bundle_selected(self.var_selected_bundle.get())
        elif val == "Web 单文件 (.bin)":
            self.frm_fw_web.pack(fill="x", padx=16, pady=(0, 10))
            self._build_web_bundle_and_validate()
        elif val == "45MiB 整槽 (.raw)":
            self.frm_fw_raw.pack(fill="x", padx=16, pady=(0, 10))
            self._build_raw_bundle_and_validate()
        else:
            self.frm_fw_manual.pack(fill="x", padx=16, pady=(0, 10))
            self._build_manual_bundle_and_validate()

    def _browse_release_dir(self) -> None:
        d = filedialog.askdirectory(title="选择固件输出目录")
        if d:
            self.var_release_dir.set(d)
            self._scan_release_dir()

    def _scan_release_dir(self) -> None:
        d = Path(self.var_release_dir.get().strip())
        self.discovered_bundles = discover_firmware_bundles(d)
        if not self.discovered_bundles:
            self.opt_bundle.configure(values=["(目录内暂无有效 SR7110/SR7115 固件)"])
            self.var_selected_bundle.set("(目录内暂无有效 SR7110/SR7115 固件)")
            self.current_bundle = None
            self.current_validation = None
            self._render_validation(None)
            self._refresh_action_button()
            return
        labels = [b.display_label() for b in self.discovered_bundles]
        self.opt_bundle.configure(values=labels)
        self.var_selected_bundle.set(labels[0])
        self._on_bundle_selected(labels[0])

    def _on_bundle_selected(self, label: str) -> None:
        self.current_bundle = next((b for b in self.discovered_bundles if b.display_label() == label), None)
        self._trigger_validation_async()

    def _browse_web_uboot(self) -> None:
        p = filedialog.askopenfilename(title="选择 1.5MiB Web U-Boot 前缀", filetypes=[("Binary", "*.bin"), ("All", "*.*")])
        if p:
            self.var_web_uboot_path.set(p)
            self._refresh_action_button()

    def _browse_web_bundle(self) -> None:
        p = filedialog.askopenfilename(title="选择 SR71WEB1 单文件刷机包", filetypes=[("SR71WEB1", "*.bin;*.web"), ("All", "*.*")])
        if p:
            self.var_web_file.set(p)
            self._build_web_bundle_and_validate()

    def _build_web_bundle_and_validate(self) -> None:
        p = Path(self.var_web_file.get().strip()) if self.var_web_file.get().strip() else None
        if not p or not p.is_file():
            self.current_bundle = None
            self._render_validation(None)
            self._refresh_action_button()
            return
        self.current_bundle = FirmwareBundle(name=p.name, source_kind="web_bundle", version_tag=p.stem, web_path=p)
        self._trigger_validation_async()

    def _browse_raw(self) -> None:
        p = filedialog.askopenfilename(title="选择 45MiB 整槽镜像 (.raw)", filetypes=[("Raw slot", "*.raw"), ("All", "*.*")])
        if p:
            self.var_raw_file.set(p)
            self._build_raw_bundle_and_validate()

    def _build_raw_bundle_and_validate(self) -> None:
        p = Path(self.var_raw_file.get().strip()) if self.var_raw_file.get().strip() else None
        if not p or not p.is_file():
            self.current_bundle = None
            self._render_validation(None)
            self._refresh_action_button()
            return
        self.current_bundle = FirmwareBundle(name=p.name, source_kind="raw45", version_tag=p.stem, raw_path=p)
        self._trigger_validation_async()

    def _browse_manual_part(self, kind: str) -> None:
        p = filedialog.askopenfilename(title=f"选择 {kind}", filetypes=[("Binary", "*.bin"), ("All", "*.*")])
        if p:
            {"kernel": self.var_manual_k, "root": self.var_manual_r, "header": self.var_manual_h}[kind].set(p)
            self._build_manual_bundle_and_validate()

    def _build_manual_bundle_and_validate(self) -> None:
        kp = Path(self.var_manual_k.get().strip()) if self.var_manual_k.get().strip() else None
        rp = Path(self.var_manual_r.get().strip()) if self.var_manual_r.get().strip() else None
        hp = Path(self.var_manual_h.get().strip()) if self.var_manual_h.get().strip() else None
        if not hp or not hp.is_file():
            self.current_bundle = None
            self._render_validation(None)
            self._refresh_action_button()
            return
        self.current_bundle = FirmwareBundle(
            name="手动三件套",
            source_kind="manual",
            version_tag=hp.stem.replace("B-header-LAST-", ""),
            kernel_path=kp if (kp and kp.is_file()) else None,
            root_path=rp if (rp and rp.is_file()) else None,
            header_path=hp,
        )
        self._trigger_validation_async()

    def _on_flash_mode_change(self) -> None:
        if self.var_flash_mode.get() == "header_only":
            self.var_reset_plugin.set(False)
            self.chk_plugin.configure(state="disabled")
        else:
            self.chk_plugin.configure(state="normal")
        self._trigger_validation_async()

    def _parsed_aes_key(self, var: ctk.StringVar) -> Optional[bytes]:
        raw = var.get().strip()
        if not raw:
            return None
        return bytes.fromhex(raw)

    def _trigger_validation_async(self) -> None:
        bundle = self.current_bundle
        if not bundle:
            self.current_validation = None
            self._render_validation(None)
            self._refresh_action_button()
            return
        mode = self.var_flash_mode.get()
        req_k = mode == "full"
        req_r = mode in ("full", "rootfs_only")
        allow_enc = self.var_allow_enc.get()
        try:
            aes_key = self._parsed_aes_key(self.var_aes_key)
        except ValueError:
            self.lbl_val_badge.configure(text="✗ AES 密钥格式错误", fg_color=COLOR_DANGER)
            return
        self.lbl_val_badge.configure(text="正在计算 CRC32/SHA256...", fg_color="#334155")

        def _worker() -> None:
            rep = validate_bundle(bundle, require_kernel=req_k, require_rootfs=req_r, aes_key=aes_key, allow_unverified_encrypted=allow_enc)
            self._ui_call(lambda: self._on_validation_done(bundle, rep))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_validation_done(self, bundle: FirmwareBundle, rep: ValidationReport) -> None:
        if bundle is not self.current_bundle:
            return
        self.current_validation = rep
        self._render_validation(rep)
        self._refresh_action_button()

    def _render_validation(self, rep: Optional[ValidationReport]) -> None:
        if rep is None:
            self.lbl_val_badge.configure(text="等待选择固件", fg_color="#334155", text_color="white")
            for lbl in self.val_rows.values():
                lbl.configure(text="—", text_color="#CBD5E1")
            return
        self.lbl_val_badge.configure(
            text="✓ 数学交叉校验 PASS" if rep.ok else "✗ 校验失败",
            fg_color=COLOR_SUCCESS if rep.ok else COLOR_DANGER,
            text_color="white",
        )
        if rep.header_info:
            hi = rep.header_info
            self.val_rows["header"].configure(
                text=f"[{hi.profile_id}] {hi.board_magic} | Serial={hi.version_serial} | PrefixCRC={hi.uboot_prefix_crc32:08x}",
                text_color="#34D399" if hi.is_valid else "#F87171",
            )
        else:
            self.val_rows["header"].configure(text="未解析", text_color="#F87171")

        if rep.kernel_size > 0:
            enc_tag = " [加密载荷]" if rep.kernel_encrypted else " [明文FIT]"
            self.val_rows["kernel"].configure(
                text=f"{rep.kernel_size / 1048576:.2f} MiB{enc_tag} | PayloadCRC={rep.kernel_payload_crc32:08x} | {'MATCH' if rep.kernel_match else 'MISMATCH'}",
                text_color="#34D399" if rep.kernel_match else "#F87171",
            )
        else:
            self.val_rows["kernel"].configure(text="（当前模式不写入内核）", text_color=COLOR_MUTED)

        if rep.rootfs_size > 0:
            self.val_rows["rootfs"].configure(
                text=f"{rep.rootfs_size / 1048576:.2f} MiB | DescCRC={rep.rootfs_descriptor_crc32:08x} | {'MATCH' if rep.rootfs_match else 'MISMATCH'}",
                text_color="#34D399" if rep.rootfs_match else "#F87171",
            )
        else:
            self.val_rows["rootfs"].configure(text="（当前模式不写入 RootFS）", text_color=COLOR_MUTED)

        if rep.errors:
            self.val_rows["detail"].configure(text="错误: " + " ; ".join(rep.errors), text_color="#F87171")
        else:
            self.val_rows["detail"].configure(
                text="Header、Kernel、RootFS (+0x314) 数学交叉比对完全一致。", text_color="#34D399"
            )

    # ------------------------------------------------------------------
    # SSH Connection, Collect, Backup, Pack, Flash
    # ------------------------------------------------------------------
    def _on_connect_click(self) -> None:
        if self.busy:
            return
        if self.ssh.is_connected:
            self.ssh.disconnect()
            self.probe_res = None
            self._render_probe(None)
            self._refresh_action_button()
            return
        host = self.var_host.get().strip()
        if not host:
            messagebox.showwarning("参数缺失", "请输入路由器 IP")
            return
        try:
            port = int(self.var_port.get().strip())
        except ValueError:
            messagebox.showwarning("参数错误", "端口必须是数字")
            return
        user = self.var_user.get().strip() or "root"
        use_key = self.var_auth_mode.get() == "私钥"
        key_path = self.var_key_path.get().strip() if use_key else None
        pwd = self.var_pass.get() if not use_key else None
        pinned_host_key = self._expected_host_key if use_key else None
        self._set_busy(True, "正在连接 SSH 并执行 128MiB 硬件体检...")

        def _worker() -> None:
            try:
                self.ssh.connect(
                    host=host,
                    port=port,
                    username=user,
                    password=pwd,
                    key_filename=key_path,
                    expected_host_key=pinned_host_key,
                )
                probe = self.ssh.probe_device()
                self._ui_call(lambda: self._on_connect_done(probe, None))
            except Exception as exc:
                self.ssh.disconnect()
                self._ui_call(lambda e=str(exc): self._on_connect_done(None, e))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_reprobe_click(self) -> None:
        if self.busy or not self.ssh.is_connected:
            return
        self._set_busy(True, "正在重新体检...")

        def _worker() -> None:
            try:
                probe = self.ssh.probe_device()
                self._ui_call(lambda: self._on_connect_done(probe, None))
            except Exception as exc:
                self._ui_call(lambda e=str(exc): self._on_connect_done(None, e))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_connect_done(self, probe: Optional[DeviceProbeResult], err: Optional[str]) -> None:
        self._set_busy(False)
        if err:
            self._append_log("ERROR", f"连接失败: {err}")
            messagebox.showerror("SSH 连接失败", err)
            self.probe_res = None
            self._render_probe(None)
            self._refresh_action_button()
            return
        self.probe_res = probe
        self._render_probe(probe)
        if probe and probe.profile_id and probe.b_prefix_crc32 and not self.var_web_uboot_path.get().strip():
            matched_ub = find_matching_web_uboot(probe.profile_id, probe.b_prefix_crc32)
            if matched_ub:
                self.var_web_uboot_path.set(str(matched_ub))
        self._refresh_action_button()

    def _render_probe(self, p: Optional[DeviceProbeResult]) -> None:
        if p is None or not p.connected:
            self.btn_connect.configure(text="连接并安全体检", fg_color=COLOR_PRIMARY)
            self.btn_reprobe.configure(state="disabled")
            self.btn_backup_now.configure(state="disabled")
            self.btn_switch_slot.configure(state="disabled", text="切回原厂 A 槽 (仅 B 槽可用)")
            self.lbl_conn_pill.configure(text="● 未连接", fg_color="#334155", text_color="#E2E8F0")
            for lbl in self.probe_labels.values():
                lbl.configure(text="—", text_color="#CBD5E1")
            self.lbl_gate_banner.configure(text="请先通过 SSH 连接路由器以执行硬件体检。", fg_color="#1E293B", text_color="#CBD5E1")
            return

        self.btn_connect.configure(text="断开 SSH", fg_color="#475569")
        self.btn_reprobe.configure(state="normal")
        self.btn_backup_now.configure(state="normal" if p.kernel2_geometry_ok else "disabled")
        self.probe_labels["os"].configure(text=p.os_summary or p.os_mode)
        self.probe_labels["slot"].configure(text=f"{p.active_slot} 槽 ({p.cur_phy or 'live'})", text_color="#34D399" if p.active_slot == "A" else "#FBBF24")

        if p.os_mode == "immortalwrt_b":
            self.lbl_conn_pill.configure(text="● ImmortalWrt B 槽", fg_color="#0284C7", text_color="white")
            self.probe_labels["mtd"].configure(text="只读 rootfs + rootfs_data(30M)", text_color="#60A5FA")
            self.probe_labels["prefix"].configure(text="ImmortalWrt 保护中", text_color="#60A5FA")
            self.probe_labels["bad"].configure(text="—")
            self.probe_labels["serial"].configure(text="b_header 就绪" if p.immortal_switch_ready else "受保护")
            self.probe_labels["tmp"].configure(text=f"{p.tmp_free_mib} MiB")
            self.lbl_gate_banner.configure(text=p.block_reason, fg_color="#1E3A5F", text_color="#BAE6FD")
            self.btn_switch_slot.configure(state="normal", text="一键切回原厂 A 槽 (sr7110-switch-stock)")
        elif p.os_mode == "stock_b":
            self.lbl_conn_pill.configure(text="● 原厂 B 槽 (禁止原地刷)", fg_color=COLOR_WARN, text_color="#0F172A")
            self.probe_labels["mtd"].configure(text="128MiB OK" if p.kernel2_geometry_ok else "异常")
            self.probe_labels["prefix"].configure(text=p.b_prefix_crc32 or "—")
            self.probe_labels["bad"].configure(text=f"{p.kernel2_bad_blocks} 块")
            self.probe_labels["serial"].configure(text=f"A={p.a_serial} | B={p.b_serial}")
            self.probe_labels["tmp"].configure(text=f"{p.best_work_dir}: {p.best_work_free_mib} MiB")
            self.lbl_gate_banner.configure(text=p.block_reason, fg_color="#78350F", text_color="#FDE68A")
            self.btn_switch_slot.configure(state="normal", text="原厂切回 A 槽 (fw_flashing switch)")
        elif p.os_mode == "stock_a" and p.can_flash_b:
            self.lbl_conn_pill.configure(text=f"● 原厂 A 槽 ({p.profile_id}) · 体检 PASS", fg_color=COLOR_SUCCESS, text_color="white")
            self.probe_labels["mtd"].configure(text=f"PASS (128MiB · 头+0x{p.off_header:x})", text_color="#34D399")
            self.probe_labels["prefix"].configure(text=f"PASS ({p.b_prefix_crc32})", text_color="#34D399")
            self.probe_labels["bad"].configure(text="PASS (0 坏块)", text_color="#34D399")
            self.probe_labels["serial"].configure(text=f"A={p.a_serial} | B={p.b_serial}")
            self.probe_labels["tmp"].configure(text=f"{p.best_work_dir}: {p.best_work_free_mib} MiB", text_color="#34D399")
            enc_hint = "（检测到原厂内核加密，打包请确认解密/加密格式）" if p.a_kernel_encrypted else ""
            self.lbl_gate_banner.configure(
                text=f"✓ 128MiB 硬件门禁全部通过 ({p.profile_id} · Header=+0x{p.off_header:08x})！{enc_hint}",
                fg_color="#064E3B", text_color="#A7F3D0"
            )
            self.btn_switch_slot.configure(state="disabled", text="当前已在原厂 A 槽")
        else:
            self.lbl_conn_pill.configure(text="● 门禁拦截", fg_color=COLOR_DANGER, text_color="white")
            self.probe_labels["mtd"].configure(text="PASS" if p.kernel2_geometry_ok else "FAIL")
            self.probe_labels["prefix"].configure(text=p.b_prefix_crc32 or "—")
            self.probe_labels["bad"].configure(text=str(p.kernel2_bad_blocks))
            self.probe_labels["serial"].configure(text=f"A={p.a_serial} | B={p.b_serial}")
            self.probe_labels["tmp"].configure(text=f"{p.best_work_free_mib} MiB")
            self.lbl_gate_banner.configure(text=f"✗ {p.block_reason}", fg_color="#7F1D1D", text_color="#FECACA")
            self.btn_switch_slot.configure(state="disabled", text="切回原厂 A 槽 (不可用)")

        self.txt_live_mtd.configure(state="normal")
        self.txt_live_mtd.delete("1.0", "end")
        self.txt_live_mtd.insert("1.0", f"=== uname ===\n{p.uname}\n\n=== /proc/mtd ===\n{p.proc_mtd}\n\n=== versionstates ===\n{p.raw_versionstates}\n")
        self.txt_live_mtd.configure(state="disabled")

    def _on_backup_now(self) -> None:
        if self.busy or not self.ssh.is_connected or not self.probe_res:
            return
        self._set_busy(True, "正在流式备份关键分区到本地...")

        def _worker() -> None:
            try:
                out_dir = self.ssh.backup_critical_partitions(self.probe_res, self.backup_root, progress_cb=self._threadsafe_progress)
                self._last_backup_dir = out_dir
                self._ui_call(lambda: self._on_simple_done(f"关键分区已完整备份到:\n{out_dir}", None))
            except Exception as exc:
                self._ui_call(lambda e=str(exc): self._on_simple_done(None, e))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_simple_done(self, ok_msg: Optional[str], err_msg: Optional[str]) -> None:
        self._set_busy(False)
        if err_msg:
            messagebox.showerror("操作失败", err_msg)
        else:
            messagebox.showinfo("操作成功", ok_msg or "完成")

    def _on_switch_slot_click(self) -> None:
        if self.busy or not self.ssh.is_connected or not self.probe_res:
            return
        if self.probe_res.os_mode == "immortalwrt_b":
            if not messagebox.askyesno("确认切回原厂 A 槽", "确定擦除 b_header 并重启回到原厂 A 槽吗？"):
                return
            self._set_busy(True, "正在切回原厂 A 槽...")

            def _worker() -> None:
                succ, msg = self.ssh.switch_immortalwrt_to_stock(confirm_qualified=True)
                self.ssh.disconnect()
                self._ui_call(lambda: self._on_switch_done(succ, msg))

            threading.Thread(target=_worker, daemon=True).start()
        elif self.probe_res.os_mode == "stock_b":
            if not messagebox.askyesno("确认原厂切槽", "确定执行 fw_flashing switch 切换为 A 槽启动吗？"):
                return
            self._set_busy(True, "正在执行 fw_flashing switch...")

            def _worker2() -> None:
                succ, msg = self.ssh.switch_stock_b_to_a(confirm_qualified=True)
                self._ui_call(lambda: self._on_switch_done(succ, msg))

            threading.Thread(target=_worker2, daemon=True).start()

    def _on_switch_done(self, succ: bool, msg: str) -> None:
        self._set_busy(False)
        if not self.ssh.is_connected:
            self.probe_res = None
            self._render_probe(None)
        self._refresh_action_button()
        (messagebox.showinfo if succ else messagebox.showerror)("切槽结果", msg)

    def _on_start_collect_click(self) -> None:
        if self.busy or not self.ssh.is_connected:
            return
        out_dir = Path(self.var_collect_dir.get().strip() or str(self.collect_root))
        opts = CollectOptions(
            include_prefixes=self.var_collect_prefixes.get(),
            include_kernel_head=self.var_collect_khead.get(),
            include_rootfs_envelope=self.var_collect_renv.get(),
            include_fdt=self.var_collect_fdt.get(),
            include_bootloader=self.var_collect_bl.get(),
            note=self.var_collect_note.get(),
        )
        self.collect_progress.set(0.02)
        self._set_busy(True, "正在只读采集原厂信息...")

        def _worker() -> None:
            res = collect_stock_profile(
                self.ssh,
                out_dir,
                opts=opts,
                progress_cb=lambda f, m: self._ui_call(lambda fr=f, ms=m: self._on_collect_prog(fr, ms)),
            )
            self._ui_call(lambda r=res: self._on_collect_done(r))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_collect_prog(self, frac: float, msg: str) -> None:
        self.collect_progress.set(max(0.0, min(1.0, frac)))
        self.lbl_collect_status.configure(text=f"[{int(frac * 100)}%] {msg}", text_color="#E2E8F0")

    def _on_collect_done(self, res: CollectResult) -> None:
        self._set_busy(False)
        if not res.success:
            self.lbl_collect_status.configure(text=f"采集失败: {res.error}", text_color="#F87171")
            messagebox.showerror("采集失败", res.error)
            return
        self._last_collect_zip = res.zip_path
        self._last_collect_report = res.report_md
        if res.zip_path:
            self.var_pkg_zip.set(str(res.zip_path))
        self.collect_progress.set(1.0)
        self.lbl_collect_status.configure(text=f"✓ 采集完成: {res.zip_path} (已自动填入封装工作台)", text_color="#34D399")
        self.btn_copy_report.configure(state="normal")
        self.txt_collect_report.configure(state="normal")
        self.txt_collect_report.delete("1.0", "end")
        self.txt_collect_report.insert("1.0", res.report_md)
        self.txt_collect_report.configure(state="disabled")
        messagebox.showinfo("采集完成", f"已导出原厂只读适配包:\n{res.zip_path}")

    def _on_pack_click(self) -> None:
        if self.busy:
            return
        try:
            aes_key = self._parsed_aes_key(self.var_pkg_aes)
        except ValueError:
            messagebox.showerror("参数错误", "AES 密钥必须是 32 位十六进制字符")
            return
        zpath = Path(self.var_pkg_zip.get().strip()) if self.var_pkg_zip.get().strip() else None
        hpath = Path(self.var_pkg_hdr.get().strip()) if self.var_pkg_hdr.get().strip() else None
        ppath = Path(self.var_pkg_pfx.get().strip()) if self.var_pkg_pfx.get().strip() else None
        r_env_path = Path(self.var_pkg_renv.get().strip()) if self.var_pkg_renv.get().strip() else None
        ipath = Path(self.var_pkg_image.get().strip()) if self.var_pkg_image.get().strip() else None
        dpath = Path(self.var_pkg_dtb.get().strip()) if self.var_pkg_dtb.get().strip() else None
        fpath = Path(self.var_pkg_fit.get().strip()) if self.var_pkg_fit.get().strip() else None
        spath = Path(self.var_pkg_sqfs.get().strip()) if self.var_pkg_sqfs.get().strip() else None
        tag = self.var_pkg_tag.get().strip() or "V1R1-SR7110"
        out_dir = Path(self.var_pkg_out.get().strip() or str(self.release_root))

        self._set_busy(True, "正在一键构建三件套 + SR71WEB1 + Manifest...")

        def _worker() -> None:
            try:
                kenv = None
                renv = r_env_path.read_bytes()[:0x314] if (r_env_path and r_env_path.is_file()) else None
                if zpath and zpath.is_file():
                    tpl = extract_templates_from_collect_zip(zpath)
                    hdr = hpath.read_bytes() if (hpath and hpath.is_file()) else tpl.header_template
                    pfx = ppath.read_bytes() if (ppath and ppath.is_file()) else tpl.uboot_prefix
                    kenv = tpl.kernel_envelope_32b
                    renv = renv or tpl.rootfs_envelope_0x314
                else:
                    if not (hpath and hpath.is_file() and ppath and ppath.is_file()):
                        raise ValueError("请提供原厂采集 ZIP 包，或同时选择 Header 模板与 1.5MiB B 前缀")
                    hdr = hpath.read_bytes()
                    pfx = ppath.read_bytes()
                res = pack_sr7110_all_in_one(
                    tag=tag,
                    header_template=hdr,
                    uboot_prefix=pfx,
                    out_dir=out_dir,
                    image_bytes=ipath.read_bytes() if (ipath and ipath.is_file()) else None,
                    dtb_bytes=dpath.read_bytes() if (dpath and dpath.is_file()) else None,
                    fit_bytes=fpath.read_bytes() if (fpath and fpath.is_file()) else None,
                    squashfs_bytes=spath.read_bytes() if (spath and spath.is_file()) else None,
                    kernel_envelope_32b=kenv,
                    rootfs_envelope_0x314=renv,
                    aes_key=aes_key,
                    overwrite=True,
                )
                summary = (
                    f"✓ 一键封装全部完成 ({res.board} | 前缀CRC={res.prefix_crc32})\n"
                    f"- {res.kernel_path}\n- {res.root_path}\n- {res.header_path}\n"
                    f"- {res.web_path}\n- {res.raw_path}\n- {res.manifest_path}\n"
                )
                self._ui_call(lambda: self._on_pack_done(out_dir, summary, None))
            except Exception as exc:
                self._ui_call(lambda e=str(exc): self._on_pack_done(out_dir, None, e))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_pack_done(self, out_dir: Path, summary: Optional[str], err: Optional[str]) -> None:
        self._set_busy(False)
        if err:
            messagebox.showerror("封装失败", err)
            return
        self.txt_pack_out.configure(state="normal")
        self.txt_pack_out.delete("1.0", "end")
        self.txt_pack_out.insert("1.0", summary or "")
        self.txt_pack_out.configure(state="disabled")
        self.var_release_dir.set(str(out_dir))
        self._scan_release_dir()
        messagebox.showinfo("封装成功", "已生成全套三件套、SR71WEB1 单文件包与 Manifest，并加载到首页！")

    def _on_install_web_uboot_click(self, dry_run: bool) -> None:
        if self.busy or not self.ssh.is_connected or not self.probe_res or not self.probe_res.can_flash_b:
            return
        pfx_str = self.var_web_uboot_path.get().strip()
        pfx_path = Path(pfx_str) if pfx_str else None
        if not dry_run and not messagebox.askyesno(
            "确认刷入不死 Web U-Boot",
            "即将原子写入 B 槽前 1.5MiB 中变更的块并保持前缀 CRC32 一致。\n确认已备份并继续吗？",
        ):
            return
        self._set_busy(True, "正在处理 Web U-Boot...")

        def _worker() -> None:
            res = self.ssh.install_web_uboot(
                self.probe_res,
                dry_run=dry_run,
                prefix_path=pfx_path,
                confirm_qualified=True,
                backup_root_dir=None if dry_run else self.backup_root,
                progress_cb=self._threadsafe_progress,
            )
            self._ui_call(lambda r=res: self._on_simple_done(r.message if r.success else None, None if r.success else r.message))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_start_flash_click(self) -> None:
        if self.busy or not self.ssh.is_connected or not self.probe_res or not self.current_bundle or not self.current_validation:
            return
        if not self.probe_res.can_flash_b or not self.current_validation.ok:
            return
        try:
            aes_key = self._parsed_aes_key(self.var_aes_key)
        except ValueError:
            messagebox.showerror("参数错误", "AES 密钥格式无效")
            return
        mode = self.var_flash_mode.get()
        dry = self.var_dry_run.get()
        hi = self.current_validation.header_info
        next_serial = max(self.probe_res.a_serial + 1, hi.version_serial if hi else 4)
        summary = [
            ("目标路由器", f"{self.ssh.username}@{self.ssh.host}:{self.ssh.port} ({self.probe_res.os_summary})"),
            ("目标固件", f"{self.current_bundle.version_tag} ({self.current_bundle.source_kind})"),
            ("刷写模式", mode),
            ("Prefix CRC32", f"设备={self.probe_res.b_prefix_crc32} | 固件={hi.uboot_prefix_crc32:08x}" if hi else "—"),
            ("序号递增", f"A={self.probe_res.a_serial} -> B={next_serial}"),
            ("Plugin 分区", "保留不擦除 (默认)" if not self.var_reset_plugin.get() else "擦除重置 30MiB @ 0x6200000"),
        ]
        dlg = ConfirmFlashDialog(self, summary, dry_run=dry)
        self.wait_window(dlg)
        if not dlg.confirmed:
            return

        opts = FlashOptions(
            mode=mode,
            backup_before_flash=self.var_backup.get(),
            reset_plugin=self.var_reset_plugin.get(),
            allow_encrypted=self.var_allow_enc.get(),
            dry_run=dry,
            confirm_qualified=True,
            aes_key=aes_key,
            backup_root_dir=self.backup_root,
        )
        self._reset_stepper()
        self._set_busy(True, "正在启动 Header-Last 原子刷写事务...")

        def _worker() -> None:
            res = self.ssh.execute_flash(self.current_bundle, self.probe_res, opts, progress_cb=self._threadsafe_progress)
            if res.backup_dir:
                self._last_backup_dir = res.backup_dir
            self._ui_call(lambda r=res: self._on_flash_finished(r))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_flash_finished(self, res: FlashResult) -> None:
        self._set_busy(False)
        if res.success:
            self._mark_step("done", "done")
            self.progress_bar.set(1.0)
            self.lbl_progress_text.configure(text=res.message, text_color="#34D399")
            ColdBootDialog(self, res)
        else:
            self.lbl_progress_text.configure(text=f"失败: {res.message}", text_color="#F87171")
            messagebox.showerror("刷写未完成", res.message)
        self._refresh_action_button()

    def _run_quick_diag(self, cmd: str) -> None:
        if not self.ssh.is_connected:
            return
        self._append_log("CMD", cmd)

        def _worker() -> None:
            try:
                rc, out, err = self.ssh.exec_cmd(cmd, timeout=15)
                self._threadsafe_log("INFO" if rc == 0 else "WARN", f"(rc={rc})\n{(out + err).strip()}")
            except Exception as exc:
                self._threadsafe_log("ERROR", str(exc))

        threading.Thread(target=_worker, daemon=True).start()

    def _reset_stepper(self) -> None:
        for pill in self.step_pills.values():
            pill.configure(fg_color="#1E293B", text_color="#94A3B8")
        self.progress_bar.set(0)

    def _mark_step(self, active_key: str, status: str = "active") -> None:
        order = ["verify_local", "backup", "upload", "flash", "commit", "done"]
        idx = order.index(active_key) if active_key in order else -1
        for i, k in enumerate(order):
            pill = self.step_pills[k]
            if i < idx or (i == idx and status == "done"):
                pill.configure(fg_color=COLOR_SUCCESS, text_color="white")
            elif i == idx:
                pill.configure(fg_color=COLOR_PRIMARY, text_color="white")
            else:
                pill.configure(fg_color="#1E293B", text_color="#94A3B8")

    def _threadsafe_progress(self, stage_key: str, frac: float, detail: str) -> None:
        self._ui_call(lambda: self._update_progress_ui(stage_key, frac, detail))

    def _update_progress_ui(self, stage_key: str, frac: float, detail: str) -> None:
        self._mark_step(stage_key, "done" if stage_key == "done" else "active")
        weights = {
            "verify_local": (0.00, 0.05),
            "backup": (0.05, 0.18),
            "upload": (0.18, 0.45),
            "flash": (0.45, 0.92),
            "commit": (0.92, 0.99),
            "done": (1.00, 1.00),
        }
        lo, hi = weights.get(stage_key, (0.0, 1.0))
        overall = lo + (hi - lo) * max(0.0, min(1.0, frac))
        self.progress_bar.set(overall)
        self.lbl_progress_text.configure(text=f"[{int(overall * 100)}%] {detail}", text_color="#E2E8F0")

    def _on_cfg_model_change(self, val: str) -> None:
        if val == "自定义 Key/IV":
            self.frm_cfg_custom.pack(fill="x", padx=14, pady=3, after=self.opt_cfg_model.master)
        else:
            self.frm_cfg_custom.pack_forget()

    def _refresh_ssh_cache_badge(self) -> None:
        try:
            ready, cached, total, _ = check_ssh_cache_status(self.ssh_cache_dir)
            if ready:
                self.lbl_ssh_cache.configure(
                    text=f"🟢 离线 SSH 组件包已就绪 ({cached}/{total} IPK SHA256 已验证，可完全断网使用)",
                    text_color="#34D399",
                )
            else:
                self.lbl_ssh_cache.configure(
                    text=f"🟡 离线 SSH 组件包未完整缓存 ({cached}/{total})：请先在有网环境点右侧按钮预下载",
                    text_color="#FBBF24",
                )
        except Exception as exc:
            self.lbl_ssh_cache.configure(text=f"⚠ 缓存状态检测失败: {exc}", text_color="#F87171")

    def _open_unlock_dir(self) -> None:
        target = self._last_unlock_dir or self.unlock_root
        target.mkdir(parents=True, exist_ok=True)
        if self._last_unlocked_bin and self._last_unlocked_bin.is_file():
            try:
                subprocess.Popen(["explorer", "/select,", str(self._last_unlocked_bin)])
                return
            except Exception:
                pass
        os.startfile(str(target))

    def _on_unlock_config_click(self) -> None:
        if self.busy:
            return
        in_str = self.var_cfg_in.get().strip()
        if not in_str or not Path(in_str).is_file():
            messagebox.showwarning("未选择文件", "请先选择从路由器后台导出的 config.bin 文件")
            return
        model_map = {
            "自动识别 (SR7110/SR7115/SR7410)": "auto",
            "SR7110 / SR7115 (BE5100 Pro+)": "sr7110",
            "SR7410 (BE7200 Pro+)": "sr7410",
            "自定义 Key/IV": "custom",
        }
        model = model_map.get(self.var_cfg_model.get(), "auto")
        key = self.var_cfg_key.get().strip() if model == "custom" else None
        iv = self.var_cfg_iv.get().strip() if model == "custom" else None
        out_parent = Path(self.var_cfg_out.get().strip() or str(self.unlock_root))
        out_dir = out_parent / f"telnet_{datetime.now():%Y%m%d_%H%M%S}"
        self._set_busy(True, "正在离线解密与校验 config.bin...")

        def _worker() -> None:
            try:
                res = unlock_config_file(Path(in_str), out_dir, model=model, key=key, iv=iv)
                self._ui_call(lambda r=res: self._on_unlock_config_done(r, None))
            except Exception as exc:
                self._ui_call(lambda e=str(exc): self._on_unlock_config_done(None, e))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_unlock_config_done(self, res, err: Optional[str]) -> None:
        self._set_busy(False)
        if err or res is None:
            self._append_log("ERROR", f"config.bin 解锁失败: {err}")
            self.lbl_cfg_status.configure(text=f"✗ 解锁失败: {err}", text_color="#F87171")
            messagebox.showerror("config.bin 解锁失败", err or "未知错误")
            return

        self._last_unlock_dir = res.output_dir
        self._last_unlocked_bin = res.unlocked_bin
        self.var_telnet_user.set(res.telnet_after.username)
        self.var_telnet_pass.set(res.telnet_after.password)
        self.var_telnet_port.set(str(res.telnet_after.port))
        if res.telnet_after.lan_ip_hint:
            self.var_host.set(res.telnet_after.lan_ip_hint)

        msg = (
            f"✓ 已生成 LAN Telnet 解锁配置 ({res.meta.profile_label})！\n"
            f"请到路由器后台「恢复用户配置」导入: {res.unlocked_bin}\n"
            f"已自动提取 Telnet 账号 `{res.telnet_after.username}`（端口 {res.telnet_after.port}）与密码并填入第二步。"
        )
        self.lbl_cfg_status.configure(text=msg, text_color="#34D399")
        self._append_log("PASS", f"已离线生成 LAN Telnet 配置: {res.unlocked_bin} (变更 {len(res.changes)} 项)")
        messagebox.showinfo(
            "Telnet 解锁配置已就绪",
            f"校验通过（原始/修改前后均逐字节可逆，WAN Telnet 保持关闭）！\n\n"
            f"待导入路由器后台的文件：\n{res.unlocked_bin}\n\n"
            f"设备导入重启后，点击第二步「一键开启 Root SSH」即可自动连接。",
        )

    def _on_prefetch_ssh_click(self) -> None:
        if self.busy:
            return
        self._set_busy(True, "正在下载并校验固定 SSH 组件包...")

        def _worker() -> None:
            try:
                out = prefetch_ssh_packages(self.ssh_cache_dir, log_cb=self._threadsafe_log)
                self._ui_call(lambda p=out: self._on_prefetch_done(p, None))
            except Exception as exc:
                self._ui_call(lambda e=str(exc): self._on_prefetch_done(None, e))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_prefetch_done(self, cache_dir: Optional[Path], err: Optional[str]) -> None:
        self._set_busy(False)
        self._refresh_ssh_cache_badge()
        if err:
            messagebox.showerror("预下载失败", err)
        else:
            messagebox.showinfo("离线包已就绪", f"全部 6 个 AArch64 Dropbear/glibc 包已校验并缓存到：\n{cache_dir}")

    def _read_telnet_inputs(self) -> tuple[str, int, str, str]:
        host = validate_rfc1918_lan_ip(self.var_host.get())
        tport = validate_port(self.var_telnet_port.get().strip() or "23")
        tuser = self.var_telnet_user.get().strip()
        tpwd = self.var_telnet_pass.get()
        if not tuser:
            raise ValueError("请输入 Telnet 用户名 (TS_UName)")
        if not tpwd:
            raise ValueError("请输入 Telnet 密码 (TS_UPwd)")
        return host, tport, tuser, tpwd

    def _on_telnet_doctor_click(self) -> None:
        if self.busy:
            return
        try:
            host, tport, tuser, tpwd = self._read_telnet_inputs()
        except ValueError as exc:
            messagebox.showwarning("参数检查", str(exc))
            return
        self._set_busy(True, f"正在通过 Telnet 检查 {host}:{tport} ...")

        def _worker() -> None:
            try:
                with ZteTelnetShell(host, tport, tuser, tpwd) as shell:
                    rep = probe_over_telnet(shell, host, tport)
                self._ui_call(lambda r=rep: self._on_telnet_doctor_done(r, None))
            except Exception as exc:
                self._ui_call(lambda e=str(exc): self._on_telnet_doctor_done(None, e))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_telnet_doctor_done(self, rep, err: Optional[str]) -> None:
        self._set_busy(False)
        if err or rep is None:
            self._append_log("ERROR", f"Telnet 体检失败: {err}")
            self.lbl_telnet_status.configure(text=f"✗ Telnet 检查失败: {err}", text_color="#F87171")
            messagebox.showerror("Telnet 体检失败", err or "未知错误")
            return
        msg = (
            f"✓ Telnet 体检 PASS: {rep.arch} | br0={rep.lan_ip} | UID0={rep.native_uid0_user} | "
            f"/var可用={rep.var_free_kib // 1024}MiB | "
            f"/Plugin={'可写 ' + str(rep.plugin_free_kib // 1024) + 'MiB' if rep.plugin_writable else '不可写'}"
        )
        if rep.existing_base:
            msg += f" | 已安装={rep.existing_base} ({'运行中' if rep.existing_ssh_running else '未运行'})"
        self.lbl_telnet_status.configure(text=msg, text_color="#34D399")
        self._append_log("PASS", msg)

    def _on_deploy_ssh_click(self) -> None:
        if self.busy:
            return
        try:
            host, tport, tuser, tpwd = self._read_telnet_inputs()
            ssh_port = validate_port(self.var_ssh_deploy_port.get().strip() or "22")
            bind_ip = self.var_ssh_bind_ip.get().strip() or None
            if bind_ip:
                bind_ip = validate_rfc1918_lan_ip(bind_ip)
        except ValueError as exc:
            messagebox.showwarning("参数检查", str(exc))
            return

        mode = self.var_ssh_deploy_mode.get()
        pub_str = self.var_ssh_pubkey.get().strip()
        pub_path = Path(pub_str) if pub_str else None
        ident_str = self.var_ssh_privkey.get().strip()
        ident_path = Path(ident_str) if ident_str else None
        client_dir = self.ssh_client_root / f"{host.replace('.', '_')}_{mode}"

        self._set_busy(True, "正在通过 Telnet 部署隔离 Dropbear SSH 并验收 PTY...")

        def _worker() -> None:
            try:
                res = deploy_ssh_over_telnet(
                    host=host,
                    telnet_port=tport,
                    telnet_user=tuser,
                    telnet_password=tpwd,
                    ssh_port=ssh_port,
                    mode=mode,
                    client_dir=client_dir,
                    cache_dir=self.ssh_cache_dir,
                    public_key_path=pub_path,
                    identity_path=ident_path,
                    bind_address=bind_ip,
                    log_cb=self._threadsafe_log,
                )
                self._ui_call(lambda r=res: self._on_deploy_ssh_done(r, None))
            except Exception as exc:
                self._ui_call(lambda e=str(exc): self._on_deploy_ssh_done(None, e))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_deploy_ssh_done(self, res, err: Optional[str]) -> None:
        self._set_busy(False)
        self._refresh_ssh_cache_badge()
        if err or res is None:
            self._append_log("ERROR", f"开启 Root SSH 失败: {err}")
            self.lbl_telnet_status.configure(text=f"✗ 开启 SSH 失败: {err}", text_color="#F87171")
            messagebox.showerror("开启 Root SSH 失败", err or "未知错误")
            return

        msg = (
            f"✓ Root SSH 已就绪 ({res.base_dir})！UID0={res.native_user} | "
            f"PTY={res.verified_pty} | 私钥={res.identity_path}"
        )
        self.lbl_telnet_status.configure(text=msg, text_color="#34D399")

        # Auto-populate Left Sidebar SSH connection and connect immediately!
        self.var_host.set(res.host)
        self.var_port.set(str(res.ssh_port))
        self.var_user.set(res.native_user)
        self.var_auth_mode.set("私钥")
        self._on_auth_mode_change("私钥")
        self.var_key_path.set(str(res.identity_path))
        self._expected_host_key = res.host_public_key

        if self.ssh.is_connected:
            self.ssh.disconnect()
        self._on_connect_click()

    def _on_manage_ssh_click(self, action: str) -> None:
        if self.busy:
            return
        try:
            host, tport, tuser, tpwd = self._read_telnet_inputs()
            bind_ip = self.var_ssh_bind_ip.get().strip() or None
            if bind_ip:
                bind_ip = validate_rfc1918_lan_ip(bind_ip)
        except ValueError as exc:
            messagebox.showwarning("参数检查", str(exc))
            return

        if action == "uninstall" and not messagebox.askyesno(
            "确认卸载隔离 SSH",
            "将关闭 SSH 开机自启（如有）、停止当前隔离 Dropbear 进程并删除安装目录。\n原厂系统与 Telnet 设置保持不变。确定继续吗？",
        ):
            return

        allow_untested = self.var_allow_untested_boot.get()
        self._set_busy(True, f"正在执行 SSH 维护操作: {action} ...")

        def _worker() -> None:
            try:
                out = manage_ssh_over_telnet(
                    action=action,
                    host=host,
                    telnet_port=tport,
                    telnet_user=tuser,
                    telnet_password=tpwd,
                    allow_untested_boot=allow_untested,
                    bind_address=bind_ip,
                )
                self._ui_call(lambda s=out: self._on_manage_ssh_done(action, s, None))
            except Exception as exc:
                self._ui_call(lambda e=str(exc): self._on_manage_ssh_done(action, None, e))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_manage_ssh_done(self, action: str, out: Optional[str], err: Optional[str]) -> None:
        self._set_busy(False)
        if err:
            self._append_log("ERROR", f"{action} 失败: {err}")
            messagebox.showerror("操作失败", err)
            return
        self._append_log("PASS", f"[{action}] {out}")
        self.lbl_telnet_status.configure(text=out or "操作完成", text_color="#34D399")
        messagebox.showinfo("SSH 维护结果", out or "操作完成")

    def _set_busy(self, busy: bool, status_msg: Optional[str] = None) -> None:
        self.busy = busy
        state = "disabled" if busy else "normal"
        self.btn_connect.configure(state=state)
        self.btn_reprobe.configure(state="normal" if (not busy and self.ssh.is_connected) else "disabled")
        self.btn_pack.configure(state=state)
        for btn in (
            self.btn_unlock_cfg,
            self.btn_prefetch_ssh,
            self.btn_telnet_doctor,
            self.btn_deploy_ssh,
            self.btn_ssh_status,
            self.btn_ssh_boot_on,
            self.btn_ssh_boot_off,
            self.btn_ssh_uninstall,
        ):
            btn.configure(state=state)
        if status_msg:
            self.lbl_progress_text.configure(text=status_msg, text_color="#60A5FA")
        self._refresh_action_button()

    def _refresh_action_button(self) -> None:
        dry = self.var_dry_run.get()
        hi = self.current_validation.header_info if self.current_validation else None
        model_mismatch = (
            self.probe_res is not None
            and bool(self.probe_res.profile_id)
            and hi is not None
            and bool(hi.profile_id)
            and self.probe_res.profile_id != hi.profile_id
        )
        prefix_mismatch = False
        if self.probe_res and self.probe_res.b_prefix_crc32 and hi:
            try:
                prefix_mismatch = int(self.probe_res.b_prefix_crc32, 16) != hi.uboot_prefix_crc32
            except ValueError:
                prefix_mismatch = True

        ready = (
            not self.busy
            and self.ssh.is_connected
            and self.probe_res is not None
            and self.probe_res.can_flash_b
            and self.current_bundle is not None
            and self.current_validation is not None
            and self.current_validation.ok
            and not model_mismatch
            and not prefix_mismatch
        )
        if model_mismatch:
            txt, fg = f"禁止跨板型刷写: 设备={self.probe_res.profile_id}, 固件={hi.profile_id}", "#7F1D1D"
        elif prefix_mismatch:
            txt, fg = f"B 前缀 CRC 不匹配: 设备={self.probe_res.b_prefix_crc32}, Header={hi.uboot_prefix_crc32:08x}", "#7F1D1D"
        elif dry:
            txt, fg = "执行干跑预演 (Dry-Run · 仅门禁检测不写闪存)", COLOR_WARN if ready else "#475569"
        else:
            txt, fg = f"开始安全刷入 B 槽 [{self.probe_res.profile_id}] (Header-Last)", COLOR_SUCCESS if ready else "#334155"
        self.btn_start_flash.configure(
            text=txt,
            fg_color=fg,
            text_color="#0F172A" if (dry and ready) else ("white" if ready else "#94A3B8"),
            state="normal" if ready else "disabled",
        )

        has_ub = bool(self.var_web_uboot_path.get().strip() and Path(self.var_web_uboot_path.get().strip()).is_file())
        can_ub = not self.busy and self.ssh.is_connected and self.probe_res is not None and self.probe_res.can_flash_b and has_ub
        self.btn_install_web_uboot.configure(state="normal" if can_ub else "disabled", fg_color="#0284C7" if can_ub else "#334155")
        self.btn_dryrun_web_uboot.configure(state="normal" if can_ub else "disabled")
        self.btn_start_collect.configure(state="normal" if (not self.busy and self.ssh.is_connected) else "disabled")

    def _on_close(self) -> None:
        if self.busy and not messagebox.askyesno("任务进行中", "确定强制退出吗？"):
            return
        self._closing = True
        self.ssh.disconnect()
        self.destroy()
