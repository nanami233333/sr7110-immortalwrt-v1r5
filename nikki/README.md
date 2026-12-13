# Nikki 1.27.0 与 Mihomo Meta 1.19.35

[返回首页](../README.md) · [iStoreOS 移植](../istoreos/README.md) · [刷写与回退教程](../docs/FLASHING-GUIDE.md)

实机可写分区仅有 30 MiB。原始核心 57,139,464 字节，使用 4 KiB 块对齐的 1 MiB XZ SquashFS 压缩后约 14.3 MiB（构建时不加 `-nopad`，保证 `size % 4096 == 0` 以适配内核 `loop` 挂载）。`/usr/bin/mihomo` 封装脚本（[mihomo-wrapper.sh](../istoreos/mihomo-wrapper.sh)）在首次运行时通过 `flock -x` 并发加锁并将核心以 `loop,ro,nodev,nosuid` 只读挂载，再 `exec` 执行原始二进制。需要内核支持 loop、SquashFS XZ 和 `flock`。

- **iStoreOS 25.12 端口**：已在只读 ROM 中预集成 `sr7110-mihomo-squashfs`、`nikki`、`luci-app-nikki`、`luci-i18n-nikki-zh-cn` 与 `yq`（不占用 30 MiB `/overlay` 空间），默认关闭以待用户导入配置后再启用。
- **V1R5 现有设备**：安装后实机剩余约 10.7 MiB，订阅、Web UI 与规则库也会占用 `/overlay`，请参考文末 JFFS2 与 DNS 优化建议。

## 安装到相同签名的 V1R5

1. 从本仓库 Release 下载 `sr7110-mihomo-squashfs-1.19.35-r1.apk`。SHA256 为 `c87ffc708bcdd25abd2d75b8f44da8e1c3f4e43db3094a1e6d0d8e6ace0cee23`。
2. 下载 [Nikki 官方 25.12 aarch64_cortex-a53 发布包](https://github.com/nikkinikki-org/OpenWrt-nikki/releases/download/v1.27.0/nikki_aarch64_cortex-a53-openwrt-25.12.tar.gz)。SHA256 为 `b0f7eea3d7a526672640ac56be4bd02df012080eae5fd1e69692d83aea3e03a1`。在电脑校验并解压。把 `packages.adb`、`nikki-*.apk`、`luci-app-nikki-*.apk`、`luci-i18n-nikki-zh-cn-*.apk` 和压缩核心放到路由器独立临时目录，不要复制两个原版大核心。
3. 进入该目录，以管理员身份执行以下命令。公钥仅在临时目录使用。先检查模拟输出，预期只新增四个包。若缺少依赖、签名不符或已有其他核心，先停止。

```sh
set -eu
mkdir -p keys
cp /etc/apk/keys/public-key.pem keys/
curl -fsSL https://nikkinikki.pages.dev/public-key.pem -o keys/nikki.pem
apk verify sr7110-mihomo-squashfs-1.19.35-r1.apk
apk --keys-dir "$PWD/keys" verify packages.adb
apk --keys-dir "$PWD/keys" --repositories-file /dev/null -X "$PWD/packages.adb" add --simulate ./sr7110-mihomo-squashfs-1.19.35-r1.apk nikki luci-app-nikki luci-i18n-nikki-zh-cn
```

确认后执行安装并检查版本。LuCI 入口为「服务 → Nikki」。自行导入配置并测试后再开启代理。不要直接安装完整大小的上游核心更新。

```sh
apk --keys-dir "$PWD/keys" --repositories-file /dev/null -X "$PWD/packages.adb" add ./sr7110-mihomo-squashfs-1.19.35-r1.apk nikki luci-app-nikki luci-i18n-nikki-zh-cn
mihomo -v
df -h /overlay
```

## 重新打包

Linux / WSL 需要 Python 3、squashfs-tools 和已完成构建的 ImmortalWrt 源码树。脚本使用该树本地的 APK 签名密钥。使用自己的固件时请重新签包，私钥始终留在本地。脚本锁定上述发布包和核心 SHA256，只适用于该版本。

```sh
OPENWRT_DIR=/path/to/immortalwrt sh nikki/build-core.sh /path/to/nikki_aarch64_cortex-a53-openwrt-25.12.tar.gz
```

核心来自 [Mihomo v1.19.35](https://github.com/MetaCubeX/mihomo/tree/v1.19.35)，使用 [GPL-3.0](https://github.com/MetaCubeX/mihomo/blob/v1.19.35/LICENSE)。[Nikki 上游源码和打包规则](https://github.com/nikkinikki-org/OpenWrt-nikki/tree/v1.27.0)。压缩包保留原始 ELF 内容。首次安装无须设置开机挂载任务，启动脚本按需挂载。卸载前请先停止 Nikki，确认没有使用核心的进程后卸载 `/usr/lib/sr7110-mihomo/core` 挂载点。

## 常见告警与 30 MiB JFFS2 优化

1. **`[CacheFile] can't open cache file: timeout` 与 JFFS2 写入阻塞**：
   - **原因**：开启 `fake_ip_cache` 时，`bbolt` 每次查询都会在 30 MiB SPI-NAND JFFS2 上同步刷盘 `cache.db`；在 `/overlay` 接近写满或在线下载 Web UI 产生残留 `downloadUI.tmp` 时极易阻塞。同时默认 `-t` 检查直接指向运行中的 `cache.db` 目录会触发文件锁等待。
   - **解决**：保持 `fake_ip_cache='0'`，将 `/etc/nikki/run/cache.db` 与 `/etc/nikki/run/ui` 软链到内存 `/tmp/nikki-run`（启动前清理 `downloadUI.tmp`），并将配置校验 `-t` 隔离到 `/var/run/nikki/test`（iStoreOS 端口的 `sr7110-nikki` 打包已默认集成该优化）。
2. **`dial ... 1.0.0.1:853 / 8.8.8.8:53 ... operation was canceled`**：
   - **原因**：订阅自带并发的 `dns.fallback` 与海外 DNS IP，配合 `fake-ip` + `respect-rules` 时，国内 DNS（约 20 ms）先返回后取消仍在经代理拨号的海外 DNS 请求；或所配国内公共 DNS 被上级路由/运营商屏蔽导致回退。
   - **解决**：启用 DNS 覆写，移除 `dns.fallback`、`dns.fallback-filter` 与已废弃的 `global-client-fingerprint`，并仅保留**在路由器上经 `nslookup` 实测可达**的国内直连 DNS（部分网络会屏蔽 `223.5.5.5` 或 `119.29.29.29`，实测可选用 `180.76.76.76`、`114.114.114.114` 或上级网关 DNS）。若配置未使用 `geosite` 数据库，保持 `dns_nameserver_policy='0'`。
