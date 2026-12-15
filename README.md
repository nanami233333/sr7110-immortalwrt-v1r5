# ZTE 巡天 BE5100 Pro+（SR7110 / 3B7）· iStoreOS 25.12 + NPU / ImmortalWrt 25.12 板级移植

[项目概览](#项目概览与版本定位) · [硬件规格与验证状态](#硬件规格与实机验证矩阵) · [架构与技术说明](#系统架构与核心技术说明) · [目录结构](#仓库目录结构与分发边界) · [完整教程](#完整端到端教程) · [故障排查](#工程质量门禁与故障排查) · [许可说明](LICENSE)

**专题文档**：[iStoreOS 25.12 + ZX279133 NPU 构建指南](istoreos/README.md) · [安全刷写与回退教程](docs/FLASHING-GUIDE.md) · [Nikki 1.27.0 与压缩核心指南](nikki/README.md) · [下载固件与刷机工具 (Releases)](https://github.com/nanami233333/sr7110-immortalwrt-v1r5/releases/latest)

面向 **中兴巡天 BE5100 Pro+（`ZXSLC SR7110`，硬件版本 `3B7`，SoC `ZX279133`，128 MiB SPI-NAND）** 的完整板级源码、设备树、驱动补丁、预集成套件与自动化验证仓库。基于 [zte-5100pro-](https://github.com/nanami233333/zte-5100pro-/tree/e4457576d95c33e7b7a55bf8d12b18653bbd48b1) 与本地演进构建，内核为 **Linux 6.18.38**，采用 **原厂 A 槽保留 + B 槽双系统 + 共享 `rootfs_data` 子目录隔离** 架构，同时支持：

- **iStoreOS 25.12 + ZX279133 NPU（推荐主线）**：简体中文 Argon LuCI、iStore 应用商店、ZX279133 NPU 硬件流表卸载与统一冲突防护策略、ROM 只读预集成 Nikki 1.27.0 / Mihomo Meta v1.19.35（不占用 30 MiB `/overlay`）。
- **ImmortalWrt 25.12.1 V1R5（历史基线）**：早期实机基线，与 iStoreOS 共享大部分内核驱动、设备树和板级脚本，通过独立 `/overlay/.owrt` 目录与 iStoreOS（`/overlay/.isto`）隔离。

> [!WARNING]
> **硬件范围与安全红线**：
> 1. 仅适用于已核实的 **SR7110 / 硬件版本 3B7 / 128 MiB SPI-NAND** 分区布局；**SR7115** 或其他硬件版本请勿套用。
> 2. 本仓库**Git 源码树仅分发代码、设备树模板、补丁与验证脚本**；面向 `SR7110 / 3B7`（匹配 Web B 前缀 `805b36c3`）的预编译 B 槽整机包（`SR7110-WEB-3B7-iStoreOS-25.12-NPU-V1R4.bin` / `SR7110-WEB-3B7-ImmortalWrt-25.12.1-V1R5.bin`）、Windows 一键刷机工具 `SR7110-SSH-Flasher.exe` 与 Nikki 压缩核心 APK 在 [GitHub Releases](https://github.com/nanami233333/sr7110-immortalwrt-v1r5/releases/latest) 独立分发（已清零个人配置且首次启动随机生成无线密码，不含原厂 PPU 微码或任何本机备份）。
> 3. **严禁**将裸 `Image`、`rootfs.bin`、设备树模板、APK 或普通 OpenWrt `sysupgrade` 包交给原厂网页升级或 LuCI 系统升级；**严禁**混用其他路由器的 `wifi` 校准分区、EEPROM、密钥或分区备份。

---

## 项目概览与版本定位

| 对比维度 | iStoreOS 25.12 + ZX279133 NPU（推荐） | ImmortalWrt 25.12.1 V1R5（历史基线） |
|---|---|---|
| 上游基线 | iStoreOS `d981564d7e2fd77612a948f983dc4815c374f888` + Linux `6.18.38` | ImmortalWrt 25.12.1 + Linux `6.18.38+` |
| 包管理器 | `apk`（`CONFIG_USE_APK=y`） | `apk` |
| Web 界面 | 默认简体中文 **Argon LuCI** + **iStore** 商店 | 标准 LuCI |
| 持久化目录（`mtd8` 30 MiB） | `/overlay/.isto`（与原厂 `Plugin` 和 `.owrt` 隔离共存） | `/overlay/.owrt`（与原厂 `Plugin` 和 `.isto` 隔离共存） |
| NPU 硬件卸载 | 完整内核流表卸载 + `sr7110-feature-guard` 策略护栏 + LuCI 遥测卡片 | 基础驱动与硬件遥测 |
| Nikki / Mihomo 代理 | **ROM 只读预集成**（4K 对齐 XZ SquashFS，占 `0` B `/overlay`，默认禁用） | 需手动通过 Release APK 安装（占约 `14.3 MiB` `/overlay`） |
| 专题文档 | [istoreos/README.md](istoreos/README.md) | [docs/FLASHING-GUIDE.md](docs/FLASHING-GUIDE.md) · [nikki/README.md](nikki/README.md) |

---

## 硬件规格与实机验证矩阵

### 平台硬件规格

| 子系统 | 规格与内核实现 |
|---|---|
| **SoC / CPU** | ZTE ZX279133，双核 ARMv8 Cortex-A53（`aarch64_cortex-a53`），4 档 OPP（`500 / 688 / 900 / 1000 MHz`），PWM 调压（`vcc0v8_a53`），PSCI SMC 唤醒，片内 PVT 温度传感器 |
| **内存（DDR3）** | 512 MiB（`0x80000000–0x9fffffff`），无 CMA 预留，Linux 可用约 `450–460 MiB`；顶端 `41 MiB`（`0x9d700000–0xa0000000`）划归 NPU 专用 `no-map` 保留区 |
| **闪存（SPI-NAND）** | 128 MiB（`spi@10d0f000`，`erasesize = 128 KiB`），9 个固定 MTD 分区，原厂 A 槽与自定义 B 槽物理分离 |
| **有线网络** | ZX279133 NPPT 混合 4 口：`2× 2.5G XMAC`（外置 Realtek RTL8221B-VB-CG `0x001cc849`）+ `2× 1G SMAC`（内置 GEPHY `0x84b95032`） |
| **无线网络（Wi-Fi 7）** | MediaTek MT7992（`14c3:7992`，PCIe Gen3 ×2 `15200000.pcie`，`mt7996e` 驱动），BE5100（2.4 GHz 2T2R + 5 GHz 3T3R，支持 EHT80/160，默认 5 GHz CN 149 / EHT80） |
| **指示灯与按键** | 前面板白色状态灯（`gpio1:1`）+ LAN1–3 网络触发灯 + 复位键（`gpio0:0`）；`gpio1:10/11` 锁定为 `external-phy-enable` 高电平防误触 |

### 网口物理映射与硬件链路

| 机身丝印 | 默认角色 | Linux 网卡 | MAC / PPU 引擎 | PCS / SerDes | MDIO 总线与 PHY ID |
|---|---|---|---|---|---|
| **WAN (2.5G)** | `wan` | `lan1` | `XMAC0` / `PPU5` (`rx-spa 5`) | `xpcs_lan @ 1a000000` / `uni_serdes @ 16100000` | `mdio@14f01000:01` · RTL8221B (`0x001cc849`, `2500base-x`) |
| **LAN1 (2.5G)** | `br-lan` | `eth0` | 根网口 `ethernet@19000000` | `xpcs_wan @ 1b000000` / `pon_serdes @ 16000000` | `mdio@14f02000:01` · RTL8221B (`0x001cc849`, `2500base-x`) |
| **LAN2 (1G)** | `br-lan` | `lan-cpu2` | `SMAC1` / `PPU2` (`rx-spa 2`) | 内置 (`internal`) | `mdio@14f01000:0b` · 内置 GEPHY (`0x84b95032`) |
| **LAN3 (1G)** | `br-lan` | `lan-cpu0` | `SMAC2` / `PPU3` (`rx-spa 3`) | 内置 (`internal`) | `mdio@14f01000:0c` · 内置 GEPHY (`0x84b95032`) |

> [!NOTE]
> 默认管理地址为 `192.168.5.1/24`，由 [files/etc/board.json](files/etc/board.json)、[files/etc/board.d/99-z-sr7110-physical-ports](files/etc/board.d/99-z-sr7110-physical-ports) 与 [files/etc/uci-defaults/98-sr7110-v1r5-ports](files/etc/uci-defaults/98-sr7110-v1r5-ports) 统一声明并在版本升级时强制从 `/rom` 同步，避免旧覆盖文件引起网口错位。

### 实机验证边界（SR7110 3B7）

| 测试项 | 状态 | 说明与边界 |
|---|---|---|
| 原厂 A → B 槽刷写、冷启动进入 iStoreOS 25.12.6（Linux 6.18.38） | **已实机验证** | B 槽冷启动成功，保留原厂 A 槽可回退 |
| 共享 `mtd8`（30 MiB JFFS2）挂载可写 `/overlay/.isto` | **已实机验证** | 与原厂 `Plugin` 及 `.owrt` 共存不格式化，修复 `/usr/sbin/mount_root` 遮蔽问题 |
| 简体中文 Argon LuCI、iStore 商店后端、Dropbear SSH | **已实机验证** | 首次启动默认中文 Argon，配置提交与服务重启正常 |
| 有线网口：LAN1 `eth0`（2.5G）、LAN2 `lan-cpu2`（1G）、WAN `lan1` 识别 | **已实机验证** | LAN1 2.5G / LAN2 1G 双向通信与传输通过；LAN3 `lan-cpu0` 于旧版实测通过 |
| MT7992 Wi-Fi 7（2.4G/5G AP EHT80 + 5 GHz `wwan` 无线中继） | **已实机验证** | 本机 7,680 B 工厂校准 EEPROM 加载正常；5 GHz STA/AP 同信道中继实测协商 866.7 Mbps |
| ROM 预集成 Nikki 1.27.0 + Mihomo Meta v1.19.35 | **已实机验证** | 4K 对齐 `core.sqfs` 只读挂载成功，直连/代理转发 0 警告，`/overlay` 零增长 |
| ZX279133 PPU 微码、`zx279133-flow-ports` 探测、`luci.sr7110-hw` 与 `sr7110-feature-guard` | **已实机验证** | 实机 `native 1 probe 1 fault 0 prepared 1`；无有线 WAN 与开启代理保护策略已核实 |
| 有线 `lan1` WAN 持续转发下的 NPU `hw_packets` 计数增长 | **待独立复测** | 需接入独立有线 WAN 且关闭代理/SQM 后按[教程 5](#教程-5zx279133-npu-硬件流表卸载验收)复测（含 PPPoE / IPv6） |
| `factoryreset` / 通用 `sysupgrade` / 第三方商店 `kmod` ABI 兼容性 | **明确不支持 / 未验证** | 固件内已主动拦截 `sysupgrade` 与块设备 `dd` 擦除型 `factoryreset`；仅可安装匹配本次内核 ABI 的软件包 |

---

## 系统架构与核心技术说明

### 1. 128 MiB SPI-NAND A/B 双系统与共享 `rootfs_data` 隔离

为了在不破坏原厂 A 系统和原厂业务数据的前提下安全运行双系统，本移植在设备树、启动早期（`preinit`）和 `fstools` 三层同时施加硬约束：

```mermaid
flowchart LR
    BL["U-Boot 引导程序 (mtd0 RO)"] --> BH{"b_header (mtd7 RW) 校验"}
    BH -->|"头无效或已擦除"| SLOTA["原厂 A 槽 kernel1 (mtd4 RO)"]
    BH -->|"头有效且签名匹配"| SLOTB["自定义 B 槽 kernel2 + rootfs (mtd5/mtd6 RO)"]
    SLOTB --> GATE["preinit 准入检查 80_mount_root"]
    GATE -->|"9 分区偏移与写保护全部匹配"| MNT["/sbin/mount_root (fstools 共享补丁)"]
    GATE -->|"RAM 测试或布局异常"| ABORT["拒绝挂载 /overlay"]
    MNT --> ISTO["/overlay/.isto (iStoreOS 25.12)"]
    MNT --> OWRT["/overlay/.owrt (ImmortalWrt V1R5)"]
    SLOTA --> PLUG["Plugin 原厂数据 (datainfo.json / owdpts / ybb)"]
    ISTO --- MTD8["共享 mtd8 rootfs_data (30 MiB JFFS2)"]
    OWRT --- MTD8
    PLUG --- MTD8
```

#### 固定 9 分区 MTD 表（[dts/sr7110-persistent-bdata.dts](dts/sr7110-persistent-bdata.dts)）

| MTD | 分区名 | 起始偏移 | 大小 | 权限 | 用途说明 |
|---|---|---|---|---|---|
| `mtd0` | `bootloader` | `0x00000000` | `0x00100000`（1 MiB） | 只读 | 原厂引导程序（绝不写入） |
| `mtd1` | `tags` | `0x00100000` | `0x00100000`（1 MiB） | 只读 | 设备标识与 MAC 地址（`zte,sr1010-tags` NVMEM） |
| `mtd2` | `wifi` | `0x00200000` | `0x00200000`（2 MiB） | 只读 | 本机 MT7992 工厂射频校准 EEPROM（绝不写入） |
| `mtd3` | `oem_cfg` | `0x00400000` | `0x00400000`（4 MiB） | 只读 | 原厂出厂配置区 |
| `mtd4` | `kernel1` | `0x00800000` | `0x02d00000`（45 MiB） | 只读 | **原厂 A 槽完整系统**（全程只读保护与回读比对） |
| `mtd5` | `kernel2` | `0x03500000` | `0x00780000`（7.5 MiB） | 只读 | B 槽前缀（`1.5 MiB` `0x03500000–0x03680000`）+ 加密 LZMA FIT 内核（`6 MiB` `0x03680000–0x03c80000`） |
| `mtd6` | `rootfs` | `0x03c80000` | `0x02440000`（36.25 MiB） | 只读 | B 槽 SquashFS 根文件系统（保留 `0x314` 字节 ZTE 封装头窗口） |
| `mtd7` | `b_header` | `0x060e0000` | `0x00020000`（128 KiB） | **可写** | B 槽激活头；刷写时最后提交，擦除该块即可安全回退原厂 A |
| `mtd8` | `rootfs_data` | `0x06200000` | `0x01e00000`（30 MiB） | **可写** | 共享 JFFS2 持久分区：原厂 `Plugin`、`.owrt` 与 `.isto` 共存 |

> 闪存 `0x060c0000–0x060e0000` 与 `0x06100000–0x06200000` 为原厂保留间隔区，刷写工具与内核均不触碰。

#### 关键安全护栏实现

1. **Preinit 准入校验（[files/lib/preinit/80_mount_root](files/lib/preinit/80_mount_root)）**：挂载可写 `/overlay` 前，`sr7110_bdata_admit()` 逐一校验全部 9 个 MTD 分区的名称、绝对偏移、大小、`erasesize == 131072`、写保护位（仅 `b_header` 与 `rootfs_data` 允许 `MTD_WRITEABLE` `0x400`）以及 `/` 是否确为只读 SquashFS `mtd6`。若检测到 RAM 测试节点 `/proc/device-tree/chosen/zte,sr7110-ram-test`，跳过挂载以防误改闪存。
2. **修复 iStoreOS 上游 `/usr/sbin/mount_root` 遮蔽**：上游 iStoreOS 默认携带面向 x86/eMMC ext4 磁盘的 `/usr/sbin/mount_root` 脚本，且 `$PATH` 中 `/usr/sbin` 优先于 `/sbin`，导致 OpenWrt 原生 `/sbin/mount_root` 被遮蔽、系统以只读 SquashFS 启动。[istoreos/prepare.sh](istoreos/prepare.sh) 删除该脚本，[istoreos/stage.sh](istoreos/stage.sh) 将 `80_mount_root` 与 `etc/init.d/done` 显式锁定为 `/sbin/mount_root`。
3. **共享分区防格式化与通用升级拦截**：[istoreos/prepare.sh](istoreos/prepare.sh) 用保护脚本替换会对 `rootfs_data` 执行块擦除的 `/sbin/factoryreset` 与 `/sbin/firstboot`，并在 `lib/upgrade/platform.sh` 中使 `platform_check_image()` / `platform_do_upgrade()` 固定返回 `1`，彻底阻止误用通用 `sysupgrade`。

---

### 2. 512 MiB DDR3 内存布局与加密 LZMA FIT 约束

[scripts/mkfit_lzma.py](scripts/mkfit_lzma.py) 与 [scripts/validate_fit.py](scripts/validate_fit.py) 针对原厂 U-Boot（`0x840000` malloc 池）与 ZX279133 512 MiB DDR3 强制实施零重叠地址布局：

| 物理地址范围 | 大小 / 上限 | 角色与硬约束 |
|---|---|---|
| `0x80000000–0x9d700000` | `471 MiB` 地址空间 | Linux 可用内存空间（实机可用约 `450–460 MiB`，无 CMA 预留） |
| `0x87000000` | ~`16 KiB` | `fdt-1` 设备树加载地址 |
| `0x88000000` | `≤ 0x5FFFDF`（`6,291,423 B`） | FIT 镜像源缓冲地址（适配 6 MiB B-kernel 扣除 32 B ZTE 头） |
| `0x89000000` | 可选 | `ramdisk-1`（仅 RAM 首发验证路径使用） |
| `0x8b000000` | 运行时尾地址 `≤ 0x9d700000` | `kernel-1` 解压后 ARM64 `Image` 加载与运行区 |
| `0x9d700000–0x9e100000` | `10 MiB`（`no-map`） | NPU `idm_mem` 缓冲池 |
| `0x9e100000–0x9f100000` | `16 MiB`（`no-map`） | NPU `se_hash_mem` 流表哈希区 |
| `0x9f100000–0xa0000000` | `15 MiB`（`no-map`） | NPU `bmu_mem` 报文缓冲管理区 |

`validate_fit.py` 独立解析 FDT 令牌树并强制验证：无区间重叠、512 MiB `memory@80000000`、`stdout-path = "serial0:115200n8"`、`watchdog@14f09000` 禁用、兼容串 `zte,zx279133-sr7110` 存在。

---

### 3. ZX279133 以太网、外置 2.5G PHY 与 NPU 硬件流表卸载

1. **外置 2.5G PHY 电源/复位防误触**：两颗 RTL8221B-VB-CG（`0x001cc849`）的控制引脚位于 `gpio@10d10040` 的 `GPIO 10` 与 `GPIO 11`。设备树通过 `gpio-hog` 节点 `external-phy-enable` 将其永久拉高（`output-high`），防止 LED 触发器闪烁导致 2.5G 网口断链；同时驱动中移除了要求开机前预先完成铜缆协商的阻塞检查。
2. **NPU 内核驱动与 Linux 6.18.38 补丁**：
   - `kernel-sources/drivers/net/ethernet/zte/` 包含 ZX279133 NPPT/PPS/IDM/TM/PPU 微码加载与 `zx279133-offload.c` 硬件流表驱动。
   - [istoreos/linux-6.18.38.patch](istoreos/linux-6.18.38.patch) 修复了 `net/netfilter/nf_flow_table_offload.c` 统计计数循环上界（`dir <= FLOW_OFFLOAD_DIR_REPLY`）并清理 `phy-zx279133-pon-serdes.c` 未使用标签以保持零告警编译。
   - [files/usr/libexec/zx279133-wan-ports](files/usr/libexec/zx279133-wan-ports) 根据防火墙 WAN 区域动态将物理网口写入 `/sys/devices/platform/soc/19000000.ethernet/wan_ports`（先清旧口再置新口，遵守硬件最多 3 个 WAN 引擎的限制）。
3. **统一策略护栏（[files/etc/init.d/sr7110-feature-guard](files/etc/init.d/sr7110-feature-guard) + `97-sr7110-offload`）**：

| 触发条件 / 冲突服务 | 软件卸载 (`flow_offloading`) | 硬件卸载 (`flow_offloading_hw`) | 保护逻辑说明 |
|---|---|---|---|
| 默认出厂状态 | 按 `turboacc`（默认 `0`） | `0`（默认关闭） | 需用户在「网络 → Turbo ACC / NPU」显式开启 |
| 有线 WAN 未连接（`carrier != 1`）或驱动未就绪 | 允许（若 `sw_flow=1`） | **强制 `0`** | 校验 `zx279133-flow-ports` 为 `native 1 probe 1 fault 0 prepared 1` 且至少一个 WAN PPU 端口有载波 |
| 启用 **Nikki** | **强制 `0`** | **强制 `0`** | 避免流表绕过 TProxy/TUN 规则链 |
| 启用 **OpenClash**（Redir / Fake-IP） | 保留 | **强制 `0`** | 关闭硬件卸载，防止绕过透明代理 |
| 启用 **OpenClash**（TUN 模式） | **强制 `0`** | **强制 `0`** | TUN 模式同时关闭软硬件卸载 |
| 启用 **SQM / QoS / EQoS / mwan3** | **强制 `0`** | **强制 `0`** | 避免流表快路径绕过队列整形与多线策略路由 |
| 存在未提交的防火墙草稿（`uci changes firewall` 非空） | 不修改 | 不修改 | 绝不私自提交管理员尚未保存的防火墙变更 |

4. **硬件状态遥测（`ubus call luci.sr7110-hw status`）**：
   - [files/usr/share/rpcd/ucode/sr7110_hw](files/usr/share/rpcd/ucode/sr7110_hw) 与 [files/www/luci-static/resources/view/status/include/15_sr7110_hw.js](files/www/luci-static/resources/view/status/include/15_sr7110_hw.js) 实时汇总 CPU 温度/频率、MT7992 射频（`iw` + `iwinfo` 噪声与模式）、4 个物理网口速率及 NPU 流表状态，全部正则兼容 musl POSIX ERE。
   - NPU 状态机共有 10 个明确状态：`active`（当前表项存在硬件包计数增长）、`installed`（已下发表项尚无计数证据）、`standby`（待命等待可卸载转发流）、`bypassed`（仅开软卸载）、`disabled`（未启用 fw4 流表）、`proxy`（Nikki 代理接管，已合规关闭卸载）、`conflict`（Nikki 开启但仍检测到 fw4 流表）、`waiting`（等待驱动准备）、`error`（驱动报告硬件故障）、`unknown`（debugfs 不可读）。

---

### 4. MT7992 Wi-Fi 7（BE5100）射频与逐机 EEPROM 强校验

- 设备树 `pcie0 @ 15200000` 以 PCIe Gen3 ×2 挂载 MediaTek MT7992（`compatible = "pci14c3,7992"`），绑定 `mediatek,mtd-eeprom = <&mtd_wifi 0x00>`。
- [wireless/patches/100-sr7110-mt7992-eeprom.patch](wireless/patches/100-sr7110-mt7992-eeprom.patch) 在内核驱动层实施三重硬拦截：
  1. 要求设备树必须声明 `mediatek,mtd-eeprom` / `mediatek,eeprom-data` / `nvmem-cells` 绑定；
  2. 强制核对前 2 字节芯片 ID 必须等于 `0x7992`（`MT7992_DEVICE_ID`）；
  3. 校准失败或尺寸不足时直接返回 `-EINVAL`，**彻底禁止回退到通用未校准默认 EEPROM**，避免射频功放损坏或频偏超标。
- [istoreos/500-fix-sockwq-enum-macro-clobber.patch](istoreos/500-fix-sockwq-enum-macro-clobber.patch) 修复 `mac80211` backports 在 Linux 6.18 下宏覆盖 `SOCKWQ_ASYNC_*` 枚举的问题。

---

### 5. ROM 预集成 Nikki 1.27.0 + Mihomo Meta v1.19.35 与 JFFS2 优化

SR7110 的可写持久化分区 `mtd8` 仅 30 MiB 且与原厂 `Plugin` 共用，而 Mihomo Meta v1.19.35 原始 ARM64 二进制高达 **57,139,464 字节**（约 54.5 MiB）。本仓库通过 [istoreos/sr7110-nikki.mk](istoreos/sr7110-nikki.mk)、[istoreos/mihomo-wrapper.sh](istoreos/mihomo-wrapper.sh) 与 [istoreos/patch-nikki.py](istoreos/patch-nikki.py) 从根本上解决空间与 JFFS2 I/O 瓶颈：

1. **4K 对齐 XZ SquashFS 压缩核心**：构建时从官方发布包提取并校验原始 ELF SHA256，使用 `mksquashfs4 -comp xz -b 1024k`（不带 `-nopad`，保证 `size % 4096 == 0` 避免内核 `loop` 挂载报 `EINVAL`）压缩为约 **14.3 MiB** 的 `/usr/lib/sr7110-mihomo/core.sqfs` 并打包进只读 ROM（占用 `0` 字节 `/overlay`）。
2. **按需并发安全挂载**：`/usr/bin/mihomo` 为轻量封装脚本，首次执行时通过 `flock -x` 加锁并以 `mount -t squashfs -o loop,ro,nodev,nosuid` 按需挂载到 `/usr/lib/sr7110-mihomo/core`，随后 `exec` 移交进程。
3. **30 MiB SPI-NAND JFFS2 专项补丁**：
   - 将 `/etc/nikki/run/cache.db` 与 `/etc/nikki/run/ui` 自动软链到内存文件系统 `/tmp/nikki-run`，启动前自动清理残留 `downloadUI.tmp`，消除 `bbolt` 同步刷盘阻塞；
   - 默认设置 `fake_ip_cache='0'`、`enabled='0'`；
   - 将启动前的 `-t` 配置校验隔离到临时目录 `/var/run/nikki/test`（排除 `cache.db`），根除 `[CacheFile] can't open cache file: timeout` 锁冲突；
   - 自动剥离新版内核已弃用的 `global-client-fingerprint` 与 `dns.fallback-filter`。

---

## 仓库目录结构与分发边界

| 目录 / 文件 | 作用与内容说明 |
|---|---|
| [istoreos/](istoreos/) | iStoreOS 25.12 + NPU 完整构建脚本（`prepare.sh`、`stage.sh`、`verify.sh`、`feeds.conf`、`profile`、`image.mk`、内核/symvers/mac80211 补丁、`sr7110-nikki` 预集成套件） |
| [dts/](dts/) | 3 份 0 警告设备树源码：`sr7110.dts`、`sr7110-persistent-bdata.dts`（持久化 B 槽模板）、`sr7110-qualified-ram.dts`（只读 RAM 测试模板） |
| [kernel-sources/](kernel-sources/) | ZX279133 时钟、PinCtrl、PCIe DWC/PHY、PON/UNI SerDes PHY、Realtek PHY 与 ZTE NPPT/NPU/Offload/GEPHY 以太网驱动源码 |
| [wireless/](wireless/) | MT7992 逐机 EEPROM 强校验内核补丁（`100-sr7110-mt7992-eeprom.patch`） |
| [configs/](configs/) | 内核、软件包与无线 backports 参考配置（`sr7110-kernel.config`、`sr7110-packages.config`、`sr7110-backports.config`） |
| [files/](files/) | 系统根文件系统覆盖层：preinit 准入守卫、网口/无线/防火墙/TurboACC 配置、hotplug、init 服务、CLI 工具、LuCI ucode RPC 与前端视图 |
| [nikki/](nikki/) | 面向 V1R5 现有设备的 Nikki 1.27.0 压缩核心安装指南与重打包脚本（`build-core.sh`） |
| [scripts/](scripts/) | 本地静态审计（`check_port.py`）、覆盖层安全部署（`apply_overlay.sh`）、LZMA FIT 封装与地址校验（`mkfit_lzma.py`、`validate_fit.py`）、单元测试（`test_port.py`、`test_npu.py`） |
| [src/ledgpio/](src/ledgpio/) | 原厂风格 GPIO 指示灯工具源码（`ledgpio.c`） |
| [tools/sr7110-ssh-flasher/](tools/sr7110-ssh-flasher/) | 完整桌面/CLI 一键解锁、采集、封装与 B 槽写入工具源码（`app_gui.py`、`cli.py`、`native/sr7110_flash_b.c`、35 项单元测试）；Windows 独立单文件 `SR7110-SSH-Flasher.exe` 于 [GitHub Releases](https://github.com/nanami233333/sr7110-immortalwrt-v1r5/releases/latest) 分发 |
| [tools/taier-speedtest/](tools/taier-speedtest/) | 纯 Go 实现的中国信通院全球网测客户端源码（供 `sr7110-speedtest` 交叉编译使用） |
| [docs/](docs/) | 完整端到端刷写、备份、切槽与故障处理手册（[FLASHING-GUIDE.md](docs/FLASHING-GUIDE.md)） |

**Git 源码库明确不包含（且严禁提交）的内容**：完整上游 iStoreOS / ImmortalWrt 构建树、已编译的 `.bin` / `.exe` / `.apk` 二进制文件（其中针对 `3B7` 的预编译 `SR71WEB1` B 槽整机包、`SR7110-SSH-Flasher.exe` 与压缩核心 APK 在 [GitHub Releases](https://github.com/nanami233333/sr7110-immortalwrt-v1r5/releases/latest) 独立分发）、原厂 PPU 微码（`mcode_mtk7992.bin` / `mcode_intel.bin`）、逐机 `wifi` 分区备份、任何路由器密码/无线密钥/SSH 私钥/代理订阅节点信息。

---

## 完整端到端教程

### 教程 1：本地源码静态检查与回归测试（Linux / WSL）

修改设备树、脚本、LuCI 视图或打包规则后，先在 Linux / WSL 中运行全量门禁（依赖 `Python 3.10+`、`gcc`、`git`、`dtc`，完整检查另需 `node` 与带 `fs`/`uci` 扩展的 `ucode`）：

```sh
# 1. 全仓库 8 类静态审计（补丁/Python/Shell/JSON/JS/C/DTS 零警告/ucode RPC）
python3 scripts/check_port.py

# 2. 端口约束与 NPU 策略/遥测单元测试（共 12 项）
PYTHONPATH=scripts python3 -m unittest scripts.test_port scripts.test_npu

# 3. 验证安全覆盖层部署（必须放到仓库外部目录；每次自动生成随机 32 位十六进制无线密钥）
stage=$(mktemp -d)
sh scripts/apply_overlay.sh "$stage"
rm -rf "$stage"
```

> [!IMPORTANT]
> **切勿直接复制 `files/` 到目标根文件系统**：直接复制会保留 `__SR7110_WIFI_KEY__` 模板占位符并可能破坏文件权限。`apply_overlay.sh` 每次运行会自动生成随机密钥替换全部 4 处占位符，并清零所有组/其他写权限（防止 `rpcd/ucode.so` 拒载脚本）。生成的临时目录包含明文密钥，必须存放在仓库之外。

---

### 教程 2：从零构建 iStoreOS 25.12 + ZX279133 NPU 固件组件

在 Linux 原生文件系统（非 `/mnt/c` 且路径不含空格）中准备以下三个本地只读/独立输入，详细参数见 [istoreos/README.md](istoreos/README.md)：

- `PORT`：本仓库路径。
- `BASE`：已就绪的 V1R5 ImmortalWrt 构建树（只读引用 ZTE 6.18 配置、`crypto.mk`/`lib.mk`、本地提取的两份 PPU 微码及 `fstools` 共享分区补丁 `100`、`200–205`）。
- `KERNEL`：独立、干净的 ZX279133 Linux `6.18.38` 内核源码副本（禁止指向 V1R5 正在使用的内核目录）。

```sh
export PORT=/path/to/sr7110-immortalwrt-v1r5
export BASE=/path/to/prepared-immortalwrt
export KERNEL=/path/to/clean-zx279133-linux-6.18.38

git clone https://github.com/istoreos/istoreos.git istoreos-sr7110
cd istoreos-sr7110
git checkout --detach d981564d7e2fd77612a948f983dc4815c374f888

cp "$PORT/istoreos/feeds.conf" .
./scripts/feeds update -a
./scripts/feeds install -a

# 准备内核补丁、共享 .isto fstools、ROM Nikki 套件与安全护栏（0 defconfig 警告）
bash "$PORT/istoreos/prepare.sh" "$BASE" "$KERNEL"

# 按白名单暂存板级文件、默认中文 Argon LuCI 与随机无线密码
bash "$PORT/istoreos/stage.sh"

# 下载源码并编译
make -j8 download
make -j8 V=s

# 离线解包与完整性校验，并导出带 SHA256SUMS 的离线组件（含双 FIT 校验）
COMPONENT_DIR="$HOME/sr7110-offline-only" bash "$PORT/istoreos/verify.sh"
(cd "$HOME/sr7110-offline-only" && sha256sum -c SHA256SUMS)
```

#### 已验证的离线构建产物基准（固定上游 `d981564d7e` / Linux `6.18.38`）

| 构建产物 | 实测大小 | 窗口上限 | 剩余安全余量 | 验证要点 |
|---|---|---|---|---|
| ARM64 Kernel `Image` | `19,294,216 B` | 运行时 `≤ 0x9d700000` | — | 含 `zx279133_flow_offload_init`、`zx279133_flows_show`、`zx279133_flow_ports_show` 符号 |
| 持久化 B 槽 DTB | `15,992 B` | — | — | `dtc` 编译 `0` 警告 |
| 离线 FIT (`offline.itb`) | `5,697,704 B` | `0x5FFFDF`（`6,291,423 B`） | **`593,719 B`** | `validate_fit.py` 全项通过 |
| RAM 校验 FIT (`ram-qualify.itb`) | `5,697,964 B` | `0x5FFFDF`（`6,291,423 B`） | **`593,459 B`** | `ram_test: true` 校验通过 |
| SquashFS RootFS | `32,268,150 B` | `0x2440000 - 0x314` | **`5,741,942 B`** | 含 iStore、Argon、`iwinfo`、MT7992 固件、4K 对齐 `core.sqfs`、`/.isto` `libfstools.so` |

> [!CAUTION]
> 导出的离线组件目录包含本地 PPU 微码与随机无线密钥，属于**未封装的私有中间产物**，禁止直接刷入设备，也禁止上传至公开仓库。

---

### 教程 3：逐机封装 `SR71WEB1` 与原厂 A → B 槽安全刷写

所有正式刷写均必须遵守 **「离线验包 → LAN2 直连 → B→A 回退（如已在旧 B 槽）→ 原厂 A 体检与关键分区备份 → Dry-Run 预演 → 原子写入并回读 → 断电冷启动」** 流程。

完整的 Windows PowerShell 逐条命令、备份哈希复核脚本、首次适配封装说明与异常处理，请直接阅读 **[完整刷写与回退教程（docs/FLASHING-GUIDE.md）](docs/FLASHING-GUIDE.md)**。核心原则摘要：

1. **绝不在运行中的 B 槽覆盖 B**：若当前运行旧版 ImmortalWrt / iStoreOS B 槽，先在 LuCI 导出配置，核实 `sr7110-switch-stock --check` 后执行 `sr7110-switch-stock --confirm` 回到原厂 A。
2. **必须通过原厂 A 体检**：确认 `os_mode=stock_a`、`active_slot=A`、`can_flash_b=true`、`kernel2_geometry_ok=true`、`kernel2_bad_blocks=0`、`best_work_free_mib >= 45` 且 `b_prefix_crc32` 匹配。
3. **本机校准不可省略**：正式 `SR71WEB1` 整机包必须注入**本机** `wifi` 分区提取的 7,680 B `mt7992-eeprom.bin` 与本机采集模板，并通过 `cli.py validate` 离线复核。
4. **先 Dry-Run 再正式写 B**：正式写入按「使旧 B 头失效 → 写 Kernel 并回读 → 写 RootFS 并回读 → 核对受保护区域 → 最后提交并回读 `b_header`」执行；**仅在出现 `FLASH_COMPLETE` 且正常退出后**再拔电 8～10 秒冷启动。

---

### 教程 4：首次启动初始化、5 GHz 无线中继与 Nikki 调优

#### 1. 首次启动核查

冷启动约 2～3 分钟后，电脑保持有线连接 **LAN2**（或 **LAN1**）并访问 `http://192.168.5.1/`：

1. **设置强管理员密码**，确认界面为简体中文 Argon 主题（iStoreOS 端口）。
2. 在「网络 → 无线」为 2.4 GHz / 5 GHz AP 设置独立强密码（首次构建使用随机密钥）。
3. 通过 SSH 登录路由器执行基础健康体检：

```sh
uname -r                                            # 应为 6.18.38
mount | grep -E 'overlay|rootfs_data'               # iStoreOS 应见 /overlay/.isto，可写 rw
df -h /overlay                                      # 核实 30 MiB 共享分区剩余空间
ls -d /proc/device-tree/soc/gpio@10d10040/external-phy-enable
ip -br link                                         # 核对 lan1 / eth0 / lan-cpu2 / lan-cpu0
ubus call luci.sr7110-hw status                     # 一次性核对 CPU/Wi-Fi/网口/NPU 状态
```

#### 2. 配置 5 GHz 无线中继（上游 Wi-Fi 中继模式）

1. 在 LuCI 进入「网络 → 无线」，于 **5 GHz 无线电（`radio1`）** 点击「扫描」并加入上级 5 GHz Wi-Fi。
2. 新建接口命名为 `wwan`，防火墙区域分配至 **`wan`**；**保留**本地 5 GHz 与 2.4 GHz AP（中继成功后本地 5 GHz AP 会自动跟随上级信道，例如信道 157）。
3. 在终端确认上联与默认路由生效后，再停用旧的 2.4 GHz 中继接口（如有）：

```sh
ifstatus wwan
ip route show default
nslookup openwrt.org
```

#### 3. Nikki 代理配置与 0 警告调优

- **iStoreOS 25.12 端口**：Nikki 1.27.0 与压缩核心已预装在只读 ROM 中，入口为 **「服务 → Nikki」**，默认关闭。
- **ImmortalWrt V1R5 设备**：无需重刷固件，按 [nikki/README.md](nikki/README.md) 安装 Release 中的压缩核心 APK 与官方包。
- 导入自己的订阅或配置文件后，推荐配置与排查要点：
  1. 保持 `fake_ip_cache='0'`，避免 30 MiB JFFS2 写入阻塞（iStoreOS 端口已自动将 `cache.db` 与 `ui` 软链到 `/tmp/nikki-run` 并隔离 `-t` 校验目录）。
  2. 若日志出现大量 `dial ... 1.0.0.1:853 / 8.8.8.8:53 ... operation was canceled` 告警，启用 DNS 覆写并**移除海外 `dns.fallback` / `fallback-filter`**；配置国内直连 DNS 前，先在路由器用 `nslookup` 实测上游网络可达性（部分运营商或上级路由会拦截特定公共 DNS 如 `223.5.5.5` / `119.29.29.29`，可改用实测可达的 `180.76.76.76`、`114.114.114.114` 或上级网关 DNS）：
     ```sh
     nslookup baidu.com 180.76.76.76
     nslookup baidu.com 114.114.114.114
     ```
  3. 开启 Nikki 后，`sr7110-feature-guard` 会自动关闭软硬件流表卸载以防流量绕过代理（LuCI 硬件状态卡显示 `proxy` 属正常保护状态）。

---

### 教程 5：ZX279133 NPU 硬件流表卸载验收

> [!NOTE]
> 仅当接入**独立有线 WAN（`lan1`）**且**关闭 Nikki / SQM / QoS / EQoS / mwan3** 时才具备启用 NPU 硬件流表卸载的条件。无线中继上联（无有线 WAN 载波）或开启透明代理时，策略护栏会主动将硬件卸载保持关闭。

1. 将上级网线接入机身 **WAN（2.5G，`lan1`）**，确认 `lan1` 载波为 `1` 且有线 WAN 已拿到地址与默认路由。
2. 进入 LuCI **「网络 → Turbo ACC / NPU」**，同时开启 **软件流量卸载（`sw_flow`）** 与 **硬件流量卸载（`hw_flow`）** 并保存应用（保留软件卸载作为回退路径）。
3. 由 LAN 侧终端向 WAN 侧对端发起持续双向转发流量（路由器本机下载或单纯的无线协商速率**不能**证明 NPU 转发），间隔数秒多次执行以下只读观测命令：

```sh
nft list flowtable inet fw4 ft
ubus call luci.sr7110-hw status
cat /sys/kernel/debug/zx279133-flow-ports
cat /sys/kernel/debug/zx279133-flows
```

4. 判读关键指标：
   - `zx279133-flow-ports` 首行须为 `R2257 native 1 probe 1 fault 0 prepared 1 ...`，且有线 WAN 端口处于 `engine WAN` 就绪状态。
   - `hw_flag_live: true` 表示 `fw4` 已向内核流表下发 `flags offload`。
   - `active_flows` 为当前已装入硬件流表的条目数（`refused` 单列被拒绝的 PPPoE 条目）。
   - **`hits > 0` 且 `hw_packets` / `hw_bytes` 随持续转发递增**，方为硬件卸载生效证据（计数器仅合计当前未过期条目，连接空闲老化后数值回落属正常；驱动未暴露硬件忙碌周期，故不虚构“NPU 利用率百分比”）。

---

### 教程 6：安全切回原厂 A 槽

如需随时退回原厂系统，可通过 LuCI **「系统 → 切回原厂系统」** 或 SSH 终端执行（仅擦除 `mtd7` `b_header` 128 KiB，不触碰原厂 A 槽与 `rootfs_data`）：

```sh
# 1. 只读布局与写保护核查（须输出 OK: qualified target layout...）
sr7110-switch-stock --check

# 2. 确认回退：擦除 B 槽激活头并自动重启进入原厂 A 槽
sr7110-switch-stock --confirm
```

> [!CAUTION]
> 执行 `--confirm` 会立即使 B 槽失效并重启进入原厂 A。后续若需再次使用 B 槽系统，须在原厂 A 下通过配套工具重新完整写入。

---

## 工程质量门禁与故障排查

### 已通过的自动化质量门禁

- **设备树零告警**：`dts/` 全部 3 份设备树经 `dtc` 编译 `0` 警告。
- **补丁与配置零告警**：内核、`mac80211`、`mt76`、`fstools` 补丁 `0` fuzz、`0` offset；`make defconfig` `0` 警告。
- **静态审计与单元测试**：`scripts/check_port.py` 8 大类检查（`patch_syntax`、`python_syntax`、`shell`、`json`、`javascript`、`c_syntax`、`device_tree`、`rpc_ucode`）全数通过；`scripts.test_port` 与 `scripts.test_npu` 共 **12/12** 项单元测试通过。
- **解包与双校验**：`istoreos/verify.sh` 离线解包 RootFS 强制校验符号、内核模块 `vermagic`、4K 对齐 `core.sqfs`、`/.isto` `libfstools.so`、`/sbin/mount_root` 与安全守卫；整机 `SR71WEB1` 经 Python 与原生 C 校验器双通过。

### 常见故障速查

| 故障现象 | 根因分析 | 排查与解决方法 |
|---|---|---|
| 刷入 iStoreOS 后 LuCI 404 / 全英文界面 / 保存报 `Apply request failed with status Unknown error` / SSH 无法连接 | 旧版构建未删除上游 `/usr/sbin/mount_root`，遮蔽 `/sbin/mount_root` 导致系统以只读 SquashFS 运行，`/overlay` 未挂载 | 执行 `mount \| grep overlay` 核查；使用本仓库最新构建（已移除 `/usr/sbin/mount_root` 并显式调用 `/sbin/mount_root`），刷前无需格式化 `mtd8` |
| Nikki 报错 `[CacheFile] can't open cache file: timeout` 或 `/overlay` 使用率飙升至 99% | `fake_ip_cache='1'` 触发 `bbolt` 在 30 MiB JFFS2 上高频刷盘、残留 `downloadUI.tmp` 或 `-t` 测试与运行进程争抢 `cache.db` 锁 | 保持 `fake_ip_cache='0'`；确保 `/etc/nikki/run/{cache.db,ui}` 软链到 `/tmp/nikki-run` 并清理 `downloadUI.tmp`；使用 [istoreos/patch-nikki.py](istoreos/patch-nikki.py) 隔离 `-t` 校验目录 |
| Nikki 日志刷屏 `dial ... 1.0.0.1:853 / 8.8.8.8:53 ... operation was canceled` | 订阅自带海外 `dns.fallback` 与国内 DNS 竞速取消，或所填国内 DNS 被上级网络屏蔽 | 启用 DNS 覆写并删去 `dns.fallback` / `fallback-filter`；在路由器用 `nslookup` 实测选择真正可达的国内 DNS（如 `180.76.76.76`、`114.114.114.114` 或上级网关） |
| LuCI 硬件卡片中 NPU 显示 `proxy` / `bypassed` / `standby` / `conflict` | `proxy` 表示已开启 Nikki 由策略自动关闭卸载；`bypassed` 表示未开硬卸载或无有线 WAN 载波；`conflict` 表示开启代理后仍有残留 fw4 流表 | 开启代理时显示 `proxy` 属正常；测试 NPU 时请关闭代理并接入有线 `lan1` WAN；出现 `conflict` 时检查 `uci changes firewall` 并重载 `/etc/init.d/sr7110-feature-guard reload` |
| 2.5G 网口断链/无收发，或 5 GHz Wi-Fi 未起效 | 误将 `gpio1:10/11` 改为灯效触发，或固件中缺少本机 MT7992 工厂 EEPROM 校准 | 检查 `/proc/device-tree/soc/gpio@10d10040/external-phy-enable` 与 `dmesg \| grep -i mt7996`；确认物理 WAN=`lan1`、LAN1=`eth0`，且整机包注入了本机校准 EEPROM |
| 刷写过程中断、未见 `FLASH_COMPLETE` 或冷启动仍进原厂 A | 中途断链、预演未过或 B 槽头未提交 | **保持供电与网线**，保存日志并参考 [docs/FLASHING-GUIDE.md#故障处理](docs/FLASHING-GUIDE.md#故障处理) 逐项处置，切勿并行重刷或手动擦写分区 |

---

## 上游致谢与许可说明

- 本仓库源码基于 [zte-5100pro-](https://github.com/nanami233333/zte-5100pro-/tree/e4457576d95c33e7b7a55bf8d12b18653bbd48b1) 适配演进，结合 [iStoreOS](https://github.com/istoreos/istoreos)、[ImmortalWrt](https://github.com/immortalwrt/immortalwrt) 与 [OpenWrt](https://github.com/openwrt/openwrt) 构建体系。
- Nikki 集成引用上游 [OpenWrt-nikki v1.27.0](https://github.com/nikkinikki-org/OpenWrt-nikki/tree/v1.27.0) 与 [Mihomo Meta v1.19.35](https://github.com/MetaCubeX/mihomo/tree/v1.19.35)（`GPL-3.0-or-later`）。
- 除单个文件头另有声明外，本仓库源码采用 **GNU General Public License v2.0（`GPL-2.0-only`）** 开源许可，详见 [LICENSE](LICENSE)。
