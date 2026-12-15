# SR7110 / SR7115 一键刷写与固件封装系统

面向 **中兴巡天 BE5100 Pro+ (`ZXSLC SR7110`)** 与 **晴天 BE5100 Pro+ (`ZXSLC SR7115`)**（128 MiB SPI-NAND / 512 MiB DDR3）的一键刷写桌面工具（`SR7110-SSH-Flasher.exe`）与无头命令行（`cli.py`）。

## 核心功能

0. **傻瓜式一键解锁 Telnet & 开启 Root SSH (`zte_config_unlock.py` + `telnet_unlock.py`)**：
   - 参考 `OwnDing/zte-sr7410` 与 `mkst/zte-config-utility`（MIT），内置支持 `SR7110` / `SR7115` (`BE5100 Pro+`) 与 `SR7410` (`BE7200 Pro+`) 的 `config.bin` 离线解码、逐字节往返校验、`TelnetCfg`（仅开启 LAN、强制保持 WAN 关闭）改写与账号密码自动提取；
   - 原生 Socket Telnet（兼容 Python 3.10~3.15+）一键部署独立隔离 Dropbear SSH（支持 **内存无痕 `/var` 模式** 与 **`/Plugin` 持久化 + `dlspeed_rt` 可选开机自启**），自动完成 `hexdump` 回读与 `/var/pts` PTY 验收后无缝连入刷机工作流。
1. **原厂只读采集 (`stock_collector.py`)**：
   - 自动按 `/proc/mtd` 分区名识别布局，兼容无 `/sys/class/mtd/mtdN/offset` 与整片别名（如 `whole_flash`）的原厂 ZTE 内核；
   - 采集 A/B 校验头、1.5 MiB U-Boot 前缀、内核头样本、+`0x314` RootFS 封装头模板与 `/sys/firmware/fdt`，**绝不上传或外泄 `tags`/`wifi`/`oem_cfg`/`Plugin` 等敏感分区**。
2. **一键固件封装工作台 (`fit_packager.py`)**：
   - 支持直接读取 `SR7110_StockCollect_*.zip` 自动提取模板，校验 512 MiB DRAM 边界（FDT `0x87000000` / FIT `0x88000000 <= 0x5fffdf` / Kernel `0x8b000000 <= 0x9d700000`）后，一键输出三件套（`B-kernel` / `B-root` / `B-header-LAST`）、`SR71WEB1` 单文件包（80 字节包头）、`45 MiB .raw` 与 `MANIFEST.json`。
3. **Header-Last 原子刷写与 Web U-Boot 安装 (`ssh_flasher.py` + `native/sr7110_flash_b.c`)**：
   - 内置静态 AArch64 二进制 `assets/sr7110_flash_b`（支持实时 `PROGRESS|...` 进度条、SHA256 全段回读、受保护 A 槽与 B 前缀 SHA256 零漂移校验）；
   - 默认保留独立 30 MiB `Plugin` / `rootfs_data` 分区（`@0x6200000`），且支持干跑预演（`--dry-run`）与明确二次确认后执行写入（`--confirm-qualified`）。

## 128 MiB SPI-NAND 目标布局

| 区域 | 物理起点 | 长度 | 策略 |
| --- | --- | --- | --- |
| `bootloader/tags/wifi/oem_cfg` | `0x0000000` | `0x800000` (8 MiB) | 永久只读 |
| `kernel1` (原厂 A 槽) | `0x0800000` | `0x2d00000` (45 MiB) | 永久只读保底；A Header @ `0x33e0000` |
| `kernel2` B 前缀 | `0x3500000` | `0x180000` (1.5 MiB) | 固件刷写时保护；仅 `install-web-uboot` 改写变更块且保持 CRC32 一致 |
| `kernel2` B 内核 | `0x3680000` | `0x600000` (6 MiB) | 32B ZTE 魔数封装 + FIT/加密载荷（`<= 0x5fffdf`） |
| `kernel2` B RootFS | `0x3c80000` | 最大 `0x2440000` (36.25 MiB) | 保留 `0x314` 字节封装，SquashFS `hsqs` 从 `0x3c80314` 开始 |
| 保留间隙 / B Header / 保留尾 | `0x60c0000..0x6200000` | `128K + 128K + 1M` | 仅擦写 B Header (`0x60e0000`) |
| `Plugin` / `rootfs_data` | `0x6200000` | `0x1e00000` (30 MiB) | 默认无损保留；仅勾选/传 `--reset-plugin` 时擦除 |

## 运行与打包

```powershell
python -m pip install customtkinter paramiko cryptography ziglang pyinstaller
.\build.ps1
```

- 图形界面：`python main.py` 或直接运行 `dist\SR7110-SSH-Flasher.exe`
- 命令行：`python main.py --cli --help`
- 单元测试：`python -m unittest discover -s tests -p "test_*.py" -v`
