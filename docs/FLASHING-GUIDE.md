# 中兴巡天 BE5100 Pro+（SR7110 / 3B7）B 槽刷写与回退教程

[返回首页](../README.md) · [iStoreOS 移植](../istoreos/README.md) · [Nikki 指南](../nikki/README.md) · [准备材料](#准备材料) · [连接电脑](#连接电脑) · [备份与切槽](#备份与切槽) · [原厂体检](#原厂体检) · [写入与回读](#写入与回读) · [冷启动验收](#冷启动验收) · [故障处理](#故障处理)

目标是保留原厂 A 槽，从原厂 A 运行配套 SSH 工具，将本机校准封装的 **iStoreOS 25.12 + ZX279133 NPU** 或 **ImmortalWrt 25.12.1 V1R5** 单文件整机包（`SR71WEB1`）写入 B 槽。实机已验证路径包括「旧版 B 槽 → 原厂 A → V1R5 B 槽」以及「V1R5 B 槽 → 原厂 A → iStoreOS 25.12 NPU B 槽」，设备均具备匹配的 B 前缀。全新原厂机还要完成首次适配检查。

> [!WARNING]
> 只适用于已确认的 **SR7110、3B7、128 MiB SPI-NAND** 布局。SR7115 或其他硬件版本请停止。写入可能导致设备无法启动。请先看完全文并准备恢复途径。不要在正在运行的 B 槽上覆盖 B，也不要把本教程的单文件包交给原厂升级页或 LuCI 的系统升级功能。

## 先选路线

| 当前状态 | 下一步 |
|---|---|
| 全新原厂机或原厂 A | 准备材料和有线连接，导出原厂配置，执行原厂体检和首次适配检查。无需执行 ImmortalWrt 回退命令。 |
| 原厂 B | 用配套工具确认 `stock_b`，先按原厂支持的方式切回有效 A，再重新体检。 |
| 旧版 B 槽（ImmortalWrt / iStoreOS）升级或互切 | **先离线验包并确认能重新登录原厂**，备份旧系统，再执行下文的 B → A 回退。注意 V1R5（`/overlay/.owrt`）与 iStoreOS（`/overlay/.isto`）共用 30 MiB `rootfs_data`，切换前请先核实剩余空间。 |
| 已在 V1R5，只想安装 Nikki | 无需刷机。直接看 [Nikki 安装指南](../nikki/README.md)（iStoreOS 25.12 端口已在 ROM 中预集成 Nikki）。 |
| 只想回原厂 | 完成备份和 B → A 回退，确认原厂 A 正常后停止。此操作不会恢复出厂设置或重建原厂 B。 |
| 设备不启动、槽位未知、检测失败 | 跳到[故障处理](#故障处理)，不要尝试写入。 |

## 准备材料

1. 准备稳定电源、Windows 电脑、网线、足够的本地备份空间。记录机身型号、硬件版本、原厂软件和 Boot 版本。确认有本机原厂管理权限、合法的管理员 SSH 登录方式和经过验证的恢复方案。只有网页登录权限时，先向设备管理员或厂商取得支持的维护方式。
2. 准备完整配套 `SR7110-SSH-Flasher` 工具：
   - **Windows 桌面 / 单文件免安装版（推荐）**：前往 [GitHub Releases](https://github.com/nanami233333/sr7110-immortalwrt-v1r5/releases/latest) 下载 **`SR7110-SSH-Flasher.exe`**（`18,411,812` 字节，SHA256: `04d4eccbedf3c8afc05d7aba8351e3d36bbb6f456766788376bc0b2b1af0fc85`），下载后务必用 `Get-FileHash -Algorithm SHA256 .\SR7110-SSH-Flasher.exe` 核对一致。下文所有 `python .\cli.py ...` 命令行示例同样可直接替换为 `.\SR7110-SSH-Flasher.exe --cli ...` 执行。
   - **源码运行 / 自行打包**：详见仓库 [工具源码目录](../tools/sr7110-ssh-flasher/README.md)（`app_gui.py`、`cli.py`、`build.ps1`；旧版工具缺少下述命令或校验时请停止）。
3. 准备针对 `SR7110 / 3B7` 已验证的 `SR71WEB1` 单文件包，保留配套清单、原始 B 前缀和可恢复的旧版包。可以直接从 [GitHub Releases](https://github.com/nanami233333/sr7110-immortalwrt-v1r5/releases/latest) 下载已通过验包的预编译固件：
   - **iStoreOS 25.12 + NPU（推荐，V1R4）**：`SR7110-WEB-3B7-iStoreOS-25.12-NPU-V1R4.bin`（`38,797,392` 字节，SHA256: `905ba607f0c5af05a4c4cf1e63782114d150a63984b377a050b74aed7c213bba`，首次启动 `root` 空密码且无线密码随机生成，请冷启动后用网线连 LAN1/LAN2 登录 `http://192.168.5.1/` 设置密码）
   - **ImmortalWrt 25.12.1（历史基线，V1R5）**：`SR7110-WEB-3B7-ImmortalWrt-25.12.1-V1R5.bin`（`26,476,624` 字节，SHA256: `eb7490dd5e688a215cc84dff56b62d79cba32f149f565c107e9e61763a661395`）
   - 若自行从源码编译封装，请仅使用本机校准包并核对自建清单。GitHub 自动生成的源码压缩包、APK、裸 `Image`、DTB、`.raw` 和单独的 B Header 均不能代替这里的 `SR71WEB1` 单文件包；**严禁将任何 `SR71WEB1` `.bin` 交给原厂网页升级或 LuCI `sysupgrade`**。
4. 若只有源码，先看[首次适配与封装](#首次适配与封装)。没有本机校准数据、匹配包或完整工具时，**不要先擦掉正在工作的 B 槽头**。

### 离线验包

以下命令在 Windows PowerShell 中运行。先进入完整工具目录 `tools\sr7110-ssh-flasher`。本次构建文件位于该目录的 `dist\final-release`。整篇命令分步执行，不要把全部代码块串成无人值守脚本。

```powershell
# 若使用独立下载的 EXE，可将 python .\cli.py 替换为 .\SR7110-SSH-Flasher.exe --cli
python .\cli.py --help
python .\cli.py flash --help
# 以 iStoreOS 25.12 NPU V1R4 为例（若刷 V1R5 请改对应文件名）
$Bundle = (Resolve-Path '.\SR7110-WEB-3B7-iStoreOS-25.12-NPU-V1R4.bin' -ErrorAction Stop).Path
(Get-Item $Bundle).Length
Get-FileHash -Algorithm SHA256 $Bundle
python .\cli.py validate --web-bundle $Bundle
if ($LASTEXITCODE -ne 0) { throw '固件校验失败，停止操作' }
```

Release 中预编译包的权威校验摘要如下（均匹配 `SR7110 / 3B7` Web B 前缀 CRC32 `805b36c3`）：
- `SR7110-WEB-3B7-iStoreOS-25.12-NPU-V1R4.bin`：**38,797,392 字节**，SHA256: `905ba607f0c5af05a4c4cf1e63782114d150a63984b377a050b74aed7c213bba`
- `SR7110-WEB-3B7-ImmortalWrt-25.12.1-V1R5.bin`：**26,476,624 字节**，SHA256: `eb7490dd5e688a215cc84dff56b62d79cba32f149f565c107e9e61763a661395`

自行构建时请改用自己的路径及可信构建清单，逐机校准数据与构建时随机无线密码都会改变摘要。不要用别人的逐机镜像来凑出同一哈希。

检查 `ok`、`kernel_match`、`rootfs_match` 均为 `true`，`errors` 为空，`profile_id` 为 `SR7110`。若加密内核无法验证，须先解决密钥或封装问题。不要放宽校验，也不要用自动搜索目录代替明确选包。

## 连接电脑

1. 电脑直连路由器 **LAN2**，拔下 WAN 和其他非必要网线。关闭会抢占管理网段的其他路由、无线连接或 VPN 前，确认不会切断自己的远程会话。刷写期间保持网线、电脑供电和路由器供电稳定，禁止电脑休眠。
2. 先用自动获取地址。原厂地址以本机管理页或已知网关为准。本机为 `192.168.5.1/24`。若电脑只拿到 `169.254.*`，且确认原厂地址为 `192.168.5.1`，可以临时配置空闲的 `192.168.5.2/24`，网关和 DNS 留空。先记录原设置，确认网卡名称正确。

```powershell
Get-NetAdapter -Physical | Format-Table Name,Status,LinkSpeed
Get-NetIPConfiguration -InterfaceAlias '以太网'
```

仅在需要临时静态地址时，以管理员身份运行下面的 `netsh`。实际使用其他网卡名或网段时同步调整。若使用 DHCP，下面 `ping` 的源地址改为实际有线地址。

```powershell
netsh interface ipv4 set address name="以太网" source=static address=192.168.5.2 mask=255.255.255.0 gateway=none store=active
Get-NetIPAddress -InterfaceAlias '以太网' -AddressFamily IPv4
ping.exe -4 -S 192.168.5.2 -n 4 192.168.5.1
```

确认地址状态为 `Preferred`，回应来自 **192.168.5.1**。电脑自身返回「无法访问目标主机」也可能计入已接收。通过设备信息和已知 SSH 主机指纹再核实目标，单靠 ping 无法确认型号或槽位。

## 备份与切槽

### 当前是原厂系统

登录原厂后台，导出原始配置并单独保管。继续[原厂体检](#原厂体检)。不要在原厂系统执行下一节的命令。

### 当前是 B 槽系统（iStoreOS / ImmortalWrt）

1. 在 LuCI 的「系统 → 备份与升级」生成并下载配置备份，并先用 `df -h /overlay` 核实 30 MiB 共享分区剩余空间（iStoreOS 使用 `/overlay/.isto`，V1R5 使用 `/overlay/.owrt`）。检查压缩包可打开，包含网络、无线、防火墙和 DHCP 等配置。另存自定义脚本、订阅、证书及其他未列入备份的文件，保留本机原始 B Header、前缀和旧版固件。将备份加密保存在电脑，禁止上传到 GitHub。
2. 确认原厂 A 完好且本机引导器已验证能在 B Header 无效时回退 A。检查原厂地址、原厂凭据和回退后的管理方式。运行在内存中的 SSH 服务会随重启消失。
3. 以下命令仅在 **B 槽路由器终端（iStoreOS / ImmortalWrt）** 执行。先运行只读检查。

```sh
cat /proc/mtd
sr7110-switch-stock --check
```

应显示 `OK: qualified target layout; only B-header may be invalidated`。该检查只核对布局和写保护，无法证明原厂 A 一定可启动。工具缺失、返回错误、布局不符或无法确认 A 可用时停止。

> [!CAUTION]
> 下一条命令会**擦除 B 启动头并重启**。原来的 B 系统将不能直接启动。要重新使用 B，需在 A 中重新完整刷写。仅为查看原厂界面时请勿执行。

```sh
sr7110-switch-stock --confirm
```

执行一次后等待原厂启动。不要重复执行，也不要手动擦写分区。按[连接电脑](#连接电脑)恢复有线访问，用原厂凭据重新连接。此时备份出的 B Header 可能已经为空，不能替代回退前的原始备份。

## 原厂体检

图形版点击「连接并安全体检」，命令行版在刚才的 PowerShell 窗口准备连接参数。只使用已获授权的原厂账号与私钥。不要在命令行、截图或工单中粘贴密码。SSH 主机指纹异常时先停止并通过可信渠道核实。

```powershell
$Router = '192.168.5.1'
$Login = Read-Host '原厂 SSH 用户名'
$KeyFile = (Resolve-Path -LiteralPath (Read-Host '本机 SSH 私钥完整路径') -ErrorAction Stop).Path
$Conn = @('--host', $Router, '--port', '22', '--user', $Login, '--key', $KeyFile)
$Save = Join-Path $env:USERPROFILE ('SR7110-backups\' + (Get-Date -Format 'yyyyMMdd-HHmmss'))
New-Item -ItemType Directory -Path $Save -ErrorAction Stop | Out-Null
python .\cli.py probe @Conn
```

**必须看输出字段**。工具识别出运行中的 B 槽时也可能返回退出码 0。

| 检查 | 允许继续的结果 |
|---|---|
| 系统与槽位 | `os_mode=stock_a`，`active_slot=A`，`can_flash_b=true` |
| 平台 | `profile_id=SR7110`，已核对 3B7，`uid=0`，`arch=aarch64` |
| 闪存 | `kernel2_geometry_ok=true`，`a_header_valid=true`，`kernel2_bad_blocks=0` |
| 可用临时空间 | `best_work_free_mib` 至少 45 MiB。此项指原厂临时工作目录，和 30 MiB 的持久化分区不同。 |
| B 前缀 | `b_prefix_crc32` 与待写包头要求一致。即使体检允许写入，也必须通过选包后的预演。 |

如显示 `stock_b`，先确认原厂 A 有效并保存原厂配置。仅当该原厂版本支持切槽且确认当前是原厂 B 时，才用配套工具的原厂 B → A 功能。命令行等价操作为 `python .\cli.py switch-slot @Conn --confirm-qualified`。按原厂提示完成重启后重新登录并执行 `probe`，不得依据切换命令返回值推断当前槽。`immortalwrt_b` 请回到上一节。其他失败均按 `block_reason` 排查。

### 采集模板和备份关键分区

原厂 A 体检通过后，在「原厂版本采集」保留前缀与 `0x314` RootFS 封装模板。另行备份关键分区。命令行示例如下。

```powershell
python .\cli.py collect @Conn --out-dir $Save
if ($LASTEXITCODE -ne 0) { throw '采集失败' }
python .\cli.py backup @Conn --out-dir $Save
if ($LASTEXITCODE -ne 0) { throw '备份失败' }
```

检查 `COLLECT_OK` 和 `BACKUP_OK`。采集 ZIP 用于封装，关键分区备份包含设备标识和无线校准，两者都要保留。下面的 PowerShell 在本机逐个复核本次备份，出现异常就停止。

```powershell
$Manifests = @(Get-ChildItem -LiteralPath $Save -Recurse -Filter BACKUP-MANIFEST.json)
if ($Manifests.Count -ne 1) { throw '请核对本次唯一的备份目录' }
$Manifest = $Manifests[0]
$Files = (Get-Content -LiteralPath $Manifest.FullName -Raw -Encoding UTF8 | ConvertFrom-Json).files
foreach ($Name in 'tags.bin','wifi.bin','slotA-header.bin','orig-b-prefix.bin','orig-b-header.bin') {
    $File = Get-Item -LiteralPath (Join-Path $Manifest.DirectoryName $Name) -ErrorAction Stop
    $Entry = $Files.$Name
    if (!$Entry -or $File.Length -ne $Entry.bytes -or (Get-FileHash -LiteralPath $File.FullName -Algorithm SHA256).Hash -ne $Entry.sha256) {
        throw "备份校验失败 $Name"
    }
    Write-Output "OK $Name"
}
```

此备份不等同于整片 NAND 镜像，也不含完整的 A 系统、Plugin 数据或 LuCI 配置。若只为回原厂，到这里确认原厂后台和上网正常后即可停止。

## 首次适配与封装

已有匹配本机的合格包、已验证启动路径且前缀匹配时，直接进入[写入与回读](#写入与回读)。以下是初次适配的前置工作，不能凭同型号跳过。

1. 使用与本机硬件和原厂引导程序相符的完整构建环境。以本机 EEPROM 校准 MT7992。首次适配先使用只读 RAM 设备树、独立 initramfs 和该机已验证的 RAM 启动路径，确认内存、串口恢复、网络和无线可用。仓库中的 `scripts/mkfit_lzma.py` 和 `scripts/validate_fit.py` 用于离线生成和检查 FIT。加载地址、启动命令和加密要求随原厂引导版本变化，未确认时不要试写。
2. 正式包使用 ARM64 `Image`、**本机校准的持久化 DTB** 和 `root.squashfs`。RAM 测试 DTB 不能混入正式包。使用「一键固件封装工作台」载入本机采集 ZIP，核对原始有效头模板、实际 B 前缀、Kernel 和 RootFS 封装参数。回退后若 B 头已失效，使用此前保存的本机有效模板。保留原厂要求的加密方式。
3. 生成 `SR71WEB1` 包和清单，并重新执行离线验包。首次装机时检查当前 B 前缀是否符合该构建的引导要求。**前缀不匹配就停止**，不要替换成别台设备的前缀或改写清单。安装增强 Web 引导是独立的高风险流程，依赖逐版本符号和恢复验证。本教程的正常 B 槽更新不写引导程序，也无需重复安装 Web 前缀。

## 写入与回读

图形界面和命令行二选一，切勿先后各刷一次。图形版进入「固件选择与一键刷写」，指定已校验的 `SR71WEB1` 单文件包，选择完整写入、保留 Plugin、启用刷前备份。先勾选 Dry-Run，确认预演成功后再取消勾选并正式确认。命令行按下面两段分步执行。

### 第一步，只做预演

```powershell
$FlashArgs = @('--web-bundle', $Bundle, '--mode', 'full', '--backup-dir', $Save, '--confirm-qualified')
python .\cli.py flash @Conn @FlashArgs --dry-run
if ($LASTEXITCODE -ne 0) { throw '预演失败，不可正式写入' }
```

必须同时看到 `GATE_PASS` 和 `DRYRUN_OK`。本版本上层工具在预演时也要求 `--confirm-qualified`，真正禁止写入的是 `--dry-run`。预演会上传临时文件并做备份。确认期间未更换设备、固件、密钥或网络。预演与正式写入不共用同一秒的备份目录。

### 第二步，正式写 B

> [!WARNING]
> 下面的命令会修改闪存。先确认备份可读、预演通过、电脑不会睡眠。写入过程中不要断电、拔网线、关闭程序或启动第二个刷写任务。

```powershell
python .\cli.py flash @Conn @FlashArgs
if ($LASTEXITCODE -ne 0) { throw '未确认刷写成功，保持供电并检查日志' }
```

本流程不使用跳过备份、重置 Plugin、忽略加密校验、仅写 RootFS 或仅激活 Header 等选项。正常顺序为检查型号及分区 → 使旧 B 头失效 → 写内核并回读 → 写根文件系统并回读 → 核对受保护区域 → 最后提交并回读 B Header → 再次比对 A 与前缀。

**仅在出现 `FLASH_COMPLETE`、工具报告回读成功且正常退出后冷启动。** `GATE_PASS`、上传完成、进度 100% 或 SSH 断开都不能单独证明成功。

## 冷启动验收

1. 保持 LAN2 连接，拔掉路由器电源 **8～10 秒**，松开所有按键后重新上电。等 2～3 分钟。首次初始化期间网卡可能短暂断开再协商，先不要恢复出厂设置。
2. 在电脑访问 [LuCI 管理页](http://192.168.5.1/)。若保留了旧配置，以原管理地址为准。设置强管理员密码，核对无线加密和密码。只恢复缺失的配置，避免用旧备份整包覆盖新版网口和无线配置。保留 Plugin 不能保证所有应用和设置都能自动沿用。
3. 在路由器终端执行下列只读检查。内核版本本身不足以判断是否启动了预期 B 槽版本，应同时核对挂载路径（iStoreOS 为 `/overlay/.isto`、V1R5 为 `/overlay/.owrt`）、ROM 迁移文件、设备树节点与硬件遥测接口。

```sh
uname -r
mount | grep -E 'overlay|rootfs_data'
ls /rom/etc/uci-defaults/98-sr7110-v1r5-ports
ls -d /proc/device-tree/soc/gpio@10d10040/external-phy-enable
ls /sys/class/net/br-lan/brif
uci get network.wan.device
ip -br link
iw dev
ubus call hostapd.phy0.0-ap0 get_status
ubus call hostapd.phy0.1-ap0 get_status
ubus call luci.sr7110-hw status
df -h /overlay
dmesg | grep -Ei 'NETDEV WATCHDOG|R891_COPPER|bmcr=0xffff|PLL status|CDR lock'
```

4. 若原来使用 DHCP，先在管理员 PowerShell 中恢复自动获取。原先使用固定地址的电脑按原记录还原。只对之前改动过的网卡执行。

```powershell
netsh interface ipv4 set address name="以太网" source=dhcp
netsh interface ipv4 set dnsservers name="以太网" source=dhcp
ipconfig.exe /renew "以太网"
Get-NetIPConfiguration -InterfaceAlias '以太网'
```

5. 逐口换线测试。LAN1 对应 `eth0`，LAN2 对应 `lan-cpu2`，LAN3 对应 `lan-cpu0`。每次确认电脑能获取地址、以有线地址为源 ping 通网关并实际传输文件。路由器上用 `ip -s link show dev eth0` 等检查收发计数是否增加。2.5 Gbps 协商值不代表实际吞吐。物理 WAN 对应 `lan1`，应接独立上级网络，确认 WAN 获得地址且默认路由确实经有线 WAN，避免把无线中继的联网结果当成 WAN 通过。
6. 确认两个 AP 均为 `ENABLED`。默认 5 GHz 为 CN 149、80 MHz。设置 5 GHz 中继后 AP 信道会跟随上级，本机实测为 157。复核 `ifstatus wwan`、`ip route show default`、`nslookup openwrt.org`，再从客户端验证上网。iStoreOS 端口已预装简体中文 Argon 与 Nikki（默认关闭），可按需启用并参考 [Nikki 指南](../nikki/README.md) 与 [NPU 验收步骤](../istoreos/README.md#npu-验收)；V1R5 现有设备如需安装 Nikki，直接参考 [Nikki 安装指南](../nikki/README.md)。

## 故障处理

| 现象 | 处理 |
|---|---|
| LAN2 有链路却拿不到地址 | 等启动完成，检查静态地址、网段、实际管理地址及有线源地址。未在刷写时可换线或试 LAN3。 |
| SSH 连接失败或指纹变化 | 确认当前系统是原厂还是 ImmortalWrt。两者账号和主机密钥可能不同。核实真实设备后重新建立授权会话。 |
| `can_flash_b=false`、坏块、空间不足、前缀不符 | 按 `block_reason` 修复前置条件。不要强制通过或改分区偏移。 |
| 写入后掉线、出现 `ABORT` 或没有 `FLASH_COMPLETE` | 保持电源和网线，保存最后日志。确认原进程已终止、设备当前槽位和受保护区域状态后再决定如何恢复。不要并行重刷、手工补头或立刻断电。 |
| 冷启动后仍进原厂 | 先用只读 `probe` 确认槽位，复核 B Header、包版本、引导兼容性及启动日志。不要再次执行 B → A。 |
| 两套系统都无法进入 | 仅使用此前在该设备上验证过的厂商恢复方式、增强 Web 恢复或串口只读诊断。无法确定引导版本时联系维护人员。普通原厂系统不保证具备增强恢复页。 |
| 5 GHz 不广播或网口有速率无收发 | 核对 AP 启用状态、国家码、信道宽度、旧配置覆盖和上联状态。检查桥成员、收发计数与驱动日志。不要把外置 PHY 控制 GPIO 重新配置为闪烁灯。 |

### 分区复核参考

以下均为本机闪存绝对偏移，区间右端不包含在内。仅用于核对工具报告，禁止据此手工写分区。

| 区域 | 范围 | 完整更新行为 |
|---|---|---|
| 原厂 A | `0x00800000–0x03500000` | 保护并比对 |
| B 前缀 | `0x03500000–0x03680000` | 保护并比对 |
| B Kernel | `0x03680000–0x03c80000` | 写入并回读 |
| B RootFS | `0x03c80000–0x060c0000` | 保留 `0x314` 封装格式，写入并回读 |
| 保留区 | `0x060c0000–0x060e0000` | 不写 |
| B Header | `0x060e0000–0x06100000` | 最后提交，128 KiB |
| 保留区 | `0x06100000–0x06200000` | 不写 |
| Plugin / rootfs_data | `0x06200000–0x08000000` | 默认保留，30 MiB |

可对照本仓库的[原生写入与回读实现](../tools/sr7110-ssh-flasher/native/sr7110_flash_b.c)、[原厂回退脚本](../files/usr/sbin/sr7110-switch-stock)和[持久化设备树模板](../dts/sr7110-persistent-bdata.dts)。
