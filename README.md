# ZTE SR7110 · ImmortalWrt 25.12.1 · V1R5

**[iStoreOS 25.12 与 ZX279133 NPU 移植](istoreos/README.md)** · 已完成 SR7110 3B7 实机 B 槽冷启动验收：可写 `/overlay/.isto`、简体中文 Argon LuCI、iStore、2.5G LAN1、MT7992 Wi-Fi 7（2.4G/5G AP 与 5G 中继）、ROM 预集成 Nikki、ZX279133 PPU 探测与代理/无有线 WAN 防护策略均已实测通过；仅接入有线 WAN 并关闭代理下的 `hw_packets` 包计数待单独复测。V1R5 仍是历史基线。

适用于中兴巡天 BE5100 Pro+（SR7110，3B7）的板级适配源码快照。基于 [zte-5100pro-](https://github.com/nanami233333/zte-5100pro-/tree/e4457576d95c33e7b7a55bf8d12b18653bbd48b1) 及本地 V1R5 修改，实机内核为 Linux 6.18.38+。

**[完整刷写教程 · 原厂首次适配、旧版升级、回退与故障处理](docs/FLASHING-GUIDE.md)**

刷机前请先准备配套工具和本机校准的 `SR71WEB1` 固件。Release 中的 APK 仅用于安装 Nikki 核心。已在 V1R5 的设备无需为安装 Nikki 重新刷机。

[下载 Nikki 压缩核心](https://github.com/nanami233333/sr7110-immortalwrt-v1r5/releases/tag/v1r5) · [安装与重建](nikki/README.md) · [许可说明](LICENSE)

## 实机记录

|物理接口|Linux 设备|V1R5 验证范围|
|---|---|---|
|WAN|`lan1`|用户确认可识别，未独立测试有线上网|
|LAN1|`eth0`|2.5 Gbps 协商，有线管理和文件传输成功|
|LAN2|`lan-cpu2`|1 Gbps 协商，双向收发成功|
|LAN3|`lan-cpu0`|旧版实测正常，V1R5 未单独复测|

- GPIO 10、11 固定为高电平，避免状态灯触发器干扰外置 PHY。移除要求预先完成铜缆协商的启动检查。启动日志中仍出现过 2.5G PLL 告警，尚未进行长期满载测试。
- 5 GHz AP 默认使用 CN 149、EHT80。实机改用 5 GHz 上联后，STA 和 AP 同用信道 157，2.4 GHz AP 保留。866.7 Mbps 为一次上联协商速率。
- 复现中继时，在 LuCI 的「网络 → 无线」中使用 5 GHz 无线电加入上级网络，使用 `wwan` 并加入 WAN 防火墙区域。保留本地 AP，确认上联和默认路由后再停用旧 2.4 GHz STA。信道按上级实际配置选择。

## 源码范围

`kernel-sources/` 提供驱动，`dts/` 提供设备树模板，`wireless/` 包含 MT7992 补丁。`configs/`、`files/` 和 `scripts/` 提供构建配置、系统覆盖文件和检查工具。`tools/` 仅保留原生 B 槽工具源码供审阅。

本仓库未包含完整 ImmortalWrt 构建树、原厂微码、引导程序、完整刷机工具、逐机校准数据或可直接刷写的固件。请勿将设备树模板直接写入设备。不要使用其他路由器的 EEPROM、分区备份或密钥。

## 在 Linux / WSL 检查

```sh
python3 scripts/check_port.py
PYTHONPATH=scripts python3 -m unittest scripts/test_port.py
stage=$(mktemp -d)
sh scripts/apply_overlay.sh "$stage"
```

使用 Python 3.10+、GCC、Git、dtc。部分检查需要 Node.js 和 ucode。请使用上面的脚本生成覆盖目录，每次执行会生成随机无线密码并替换四处模板值。直接复制 `files/` 会留下固定占位符。生成目录含明文密码，须保存在仓库外。实机配置、订阅、SSH 密钥和历史备份均未导出。
