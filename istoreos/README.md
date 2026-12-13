# SR7110 3B7 · iStoreOS 25.12 + ZX279133 NPU 移植

本目录包含 iStoreOS 25.12 与 ZX279133 NPU 端口的完整构建、验证及 ROM 预集成脚本。V1R5 仍是当前已上机基线；本仓库不分发可直接刷写的整机包，切勿将裸 `rootfs.bin`、`Image`、模板 DTB 或普通 OpenWrt sysupgrade 文件交给原厂升级程序。

## 准备

在 Linux 原生文件系统中使用独立目录，路径不要含空格。需要 OpenWrt 构建依赖、Bash、Python 3、Git 和 rsync。三个本地输入如下。

- `PORT` 指向这个仓库。iStoreOS 上游固定到 `d981564d7e2fd77612a948f983dc4815c374f888`，软件源版本见 [feeds.conf](feeds.conf)。
- `BASE` 指向已准备的 V1R5 ImmortalWrt 构建树，包含 ZTE 的 6.18 配置、适用于该版本的 crypto.mk 和 lib.mk 模块清单、两份本地 PPU 微码、共享卷 fstools 补丁 100 和 200–205。只读使用。原版上游检出不含这些板级输入。
- `KERNEL` 指向独立、干净的 ZX279133 Linux 6.18.38 源码副本，含厂商网卡、NPU、闪存和 PHY 驱动。禁止指向 V1R5 在用的源码目录。需要清理时仅在独立副本执行 `make ARCH=arm64 mrproper`。准备脚本会在 iStoreOS 树内复制本机微码，勿上传该目录。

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
bash "$PORT/istoreos/prepare.sh" "$BASE" "$KERNEL"
bash "$PORT/istoreos/stage.sh"
make -j8 download
make -j8 V=s
bash "$PORT/istoreos/verify.sh"
```

[准备脚本](prepare.sh) 只接受干净的编译树与未打补丁的内核源码副本。保留 iStoreOS 的 APK、LuCI、fw4、hostapd 和 PPP，卸载 15 个当前软件源中未使用的残缺可选扩展包使 `make defconfig` 实现零警告；`mac80211` 与 `mt76` 补丁均以零 fuzz、零 offset 应用。预集成 `sr7110-nikki`（[Makefile](sr7110-nikki.mk) + [patch-nikki.py](patch-nikki.py)）：在只读 ROM 中内置 `sr7110-mihomo-squashfs`（Mihomo Meta 1.19.35 1 MiB XZ 压缩核心）、`nikki` 1.27.0、`luci-app-nikki`、`luci-i18n-nikki-zh-cn` 与 `yq`（不占用 `/overlay`；默认禁用；将 `cache.db` 与 `ui` 软链至 `/tmp/nikki-run` 并隔离 `-t` 校验至 `/var/run/nikki/test`，避免 30 MiB JFFS2 阻塞与锁超时）。镜像模板使用 `mediatek,mtd-eeprom`，正式机打包须替换为本机校准 EEPROM，缺失校准时禁止回退到通用 EEPROM。

[板级文件](stage.sh) 使用白名单（含 `sr7110-switch-stock` 命令行及 LuCI 页面与 NAT/IPTV 工具）。默认 LAN 为 192.168.5.1，物理 LAN1 为 eth0，WAN 为 lan1。每次暂存生成随机无线密钥，首启用有线连接设置管理密码及无线密码。原机的上级 Wi-Fi 凭据、Nikki 订阅和软件包不会随源码迁移。固件、编译目录和日志按敏感数据保管。

iStoreOS 的写入目录为 `/overlay/.isto`，V1R5 为 `/overlay/.owrt`，二者共用 30 MiB rootfs_data。切换系统后先核实可用空间。不要格式化共享分区。保留 B 分区布局校验、RAM 启动保护和通用升级拒绝逻辑。未验证恢复出厂设置、系统升级和商店内核模块兼容性。只安装与本次内核 ABI、签名和架构匹配的包。

## 离线构建与双校验结果

在上述固定版本上完成完整构建，全流程设备树编译 `0` 警告、补丁 `0` fuzz、`make defconfig` `0` 警告：

- **ARM64 Kernel `Image`**：`19,294,216` 字节，包含 ZX279133 卸载初始化、流表和端口统计函数。
- **离线 FIT（`offline.itb`）**：`5,697,704` 字节，距 `0x5fffdf` 上限余 `593,719` 字节；含持久化 B 槽设备树（`15,992` 字节）。
- **RAM 校验 FIT（`ram-qualify.itb`）**：`5,697,964` 字节，距 `0x5fffdf` 上限余 `593,459` 字节，`ram_test: true` 校验通过。
- **SquashFS RootFS**：`32,328,920` 字节，计入 `0x314` 预留头后距 `0x2440000` B 槽窗口余 `5,681,172` 字节；解包检查通过（含 iStore、Argon、MT7992 固件、PPPoE、nftables 卸载模块与预集成 ROM 版 Nikki）。
- **本地回归与实机状态**：11 项单元测试与 8 类 `check_port.py` 静态检查全数通过；配合本机真实 `mt7992-eeprom.bin` 生成的 `SR71WEB1` B 槽单文件整机包已同时通过 Python `cli.py validate` 与原生 C U-Boot 校验器，实机上电启动与在线 NPU 包计数压测待切换刷写后执行。

在编译树中运行以下命令，可将本次验证的组件导出到一个尚不存在的私有目录。目录包含无线密钥和本地微码，请勿上传。

```sh
COMPONENT_DIR="$HOME/sr7110-offline-only" bash "$PORT/istoreos/verify.sh"
(cd "$HOME/sr7110-offline-only" && sha256sum -c SHA256SUMS)
```

## NPU 验收

1. 先在隔离环境运行 `PYTHONPATH=scripts python3 -m unittest scripts.test_port scripts.test_npu`。需要 `ucode` 和 fs、uci 扩展，另用 `python3 scripts/check_port.py` 检查设备树、脚本和界面。
2. 实机先备份并验证恢复路径。核实 B 槽内核封装不超过 6 MiB，根文件系统连同 0x314 字节头不超过 0x2440000。重新核实本机校准、签名、启动参数和坏块。这里的检查脚本只验构建组件，不能授权刷写。
3. 硬件卸载默认关闭。在有线 WAN 接通后，从「网络 → Turbo ACC / NPU」启用软件和硬件卸载。保留软件卸载作为回退。原生驱动必须已探测、准备完成、无故障，且有可用的有线 WAN 端口。Nikki、SQM、QoS、EQoS 或 mwan3 启用时策略关闭两种卸载。OpenClash 禁用硬卸载，TUN 模式同时禁用软卸载。若防火墙已有未提交修改，先处理修改再重载保护服务。
4. 用 LAN 客户端与 WAN 对端建立持续转发连接，间隔几秒多次执行下列只读命令。路由器本机下载和单纯的 5 GHz 协商速率不能证明 NPU 已转发。

```sh
nft list flowtable inet fw4 ft
ubus call luci.sr7110-hw status
cat /sys/kernel/debug/zx279133-flow-ports
```

5. `hw_flag_live` 表示 fw4 请求硬卸载。`active_flows` 表示已装入的条目，`refused` 单列被拒 PPPoE。`sampled` 表示可读计数器数，`hits` 表示至少记录过一个包的当前条目数。`hw_packets` 与 `hw_bytes` 只合计当前可读条目，条目过期会使总值下降。规则下发、端口归属和主机记录均不能代替包计数。驱动未提供 NPU 忙碌周期，无法给出利用率百分比。对比持续有线转发时计数是否增长，并分别验证 PPPoE、IPv6、断线重连、Nikki 代理和无线中继。若代理开启后仍显示冲突，停止加速测试并检查防火墙。
