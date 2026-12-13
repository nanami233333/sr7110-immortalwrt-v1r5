include $(TOPDIR)/rules.mk

PKG_NAME:=sr7110-nikki
PKG_VERSION:=1.27.0
PKG_RELEASE:=1

PKG_SOURCE:=nikki_aarch64_cortex-a53-openwrt-25.12.tar.gz
PKG_SOURCE_URL:=https://github.com/nikkinikki-org/OpenWrt-nikki/releases/download/v1.27.0/
PKG_HASH:=b0f7eea3d7a526672640ac56be4bd02df012080eae5fd1e69692d83aea3e03a1

PKG_BUILD_DIR:=$(BUILD_DIR)/$(PKG_NAME)-$(PKG_VERSION)

STRIP:=:
RSTRIP:=:

include $(INCLUDE_DIR)/package.mk

define Package/sr7110-mihomo-squashfs
  SECTION:=net
  CATEGORY:=Network
  TITLE:=Official Mihomo Meta core on read-only SquashFS for SR7110
  LICENSE:=GPL-3.0-or-later
  DEPENDS:=+ca-bundle +ip-full +kmod-inet-diag +kmod-tun
  PROVIDES:=mihomo
endef

define Package/nikki
  SECTION:=net
  CATEGORY:=Network
  TITLE:=Transparent Proxy with Mihomo on OpenWrt
  LICENSE:=GPL-3.0-or-later
  DEPENDS:=+ca-bundle +curl +firewall4 +ip-full +kmod-dummy +kmod-inet-diag +kmod-nft-socket +kmod-nft-tproxy +kmod-tun +yq +sr7110-mihomo-squashfs
endef

define Package/nikki/conffiles
/etc/config/nikki
/etc/nikki/mixin.yaml
endef

define Package/luci-app-nikki
  SECTION:=luci
  CATEGORY:=LuCI
  SUBMENU:=3. Applications
  TITLE:=LuCI Support for nikki
  PKGARCH:=all
  DEPENDS:=+luci-base +nikki
endef

define Package/luci-i18n-nikki-zh-cn
  SECTION:=luci
  CATEGORY:=LuCI
  SUBMENU:=3. Applications
  TITLE:=Translation for luci-app-nikki - Simplified Chinese
  PKGARCH:=all
  DEPENDS:=+luci-app-nikki
endef

define Build/Prepare
	rm -rf $(PKG_BUILD_DIR)
	mkdir -p $(PKG_BUILD_DIR)
	tar -xzf $(DL_DIR)/$(PKG_SOURCE) -C $(PKG_BUILD_DIR)
endef

define Build/Compile
	rm -rf $(PKG_BUILD_DIR)/mcore $(PKG_BUILD_DIR)/core.sqfs $(PKG_BUILD_DIR)/extracted
	mkdir -p $(PKG_BUILD_DIR)/mcore $(PKG_BUILD_DIR)/extracted/nikki $(PKG_BUILD_DIR)/extracted/app $(PKG_BUILD_DIR)/extracted/i18n
	python3 -c "import hashlib, pathlib, zlib; apk = pathlib.Path('$(PKG_BUILD_DIR)/mihomo-meta-1.19.35.apk').read_bytes(); assert apk.startswith(b'ADBd'); raw = zlib.decompress(apk[4:], -15); start = raw.index(b'\x7fELF'); core = raw[start:start+57139464]; assert hashlib.sha256(core).hexdigest() == '1cf2020849ec9edac201f7f1fb62e82159e1a9412b2eee5b9e96179dee84e5c5'; out = pathlib.Path('$(PKG_BUILD_DIR)/mcore/mihomo'); out.write_bytes(core); out.chmod(0o755)"
	$(STAGING_DIR_HOST)/bin/mksquashfs4 $(PKG_BUILD_DIR)/mcore $(PKG_BUILD_DIR)/core.sqfs -noappend -all-root -comp xz -b 1024k -nopad
	$(STAGING_DIR_HOST)/bin/apk extract --allow-untrusted --no-chown --destination $(PKG_BUILD_DIR)/extracted/nikki $(PKG_BUILD_DIR)/nikki-2026.12.12-r1.apk
	$(STAGING_DIR_HOST)/bin/apk extract --allow-untrusted --no-chown --destination $(PKG_BUILD_DIR)/extracted/app $(PKG_BUILD_DIR)/luci-app-nikki-1.27.0-r1.apk
	$(STAGING_DIR_HOST)/bin/apk extract --allow-untrusted --no-chown --destination $(PKG_BUILD_DIR)/extracted/i18n $(PKG_BUILD_DIR)/luci-i18n-nikki-zh-cn-*.apk
	rm -rf $(PKG_BUILD_DIR)/extracted/nikki/lib/apk $(PKG_BUILD_DIR)/extracted/app/lib $(PKG_BUILD_DIR)/extracted/i18n/lib
	python3 ./patch-nikki.py "$(PKG_BUILD_DIR)/extracted/nikki"
	sh -n $(PKG_BUILD_DIR)/extracted/nikki/etc/nikki/scripts/include.sh
	sh -n $(PKG_BUILD_DIR)/extracted/nikki/etc/init.d/nikki
	grep -q "option 'enabled' '0'" $(PKG_BUILD_DIR)/extracted/nikki/etc/config/nikki
	grep -q "option 'fake_ip_cache' '0'" $(PKG_BUILD_DIR)/extracted/nikki/etc/config/nikki
endef

define Package/sr7110-mihomo-squashfs/install
	$(INSTALL_DIR) $(1)/usr/bin $(1)/usr/lib/sr7110-mihomo/core $(1)/usr/libexec
	$(INSTALL_DATA) $(PKG_BUILD_DIR)/core.sqfs $(1)/usr/lib/sr7110-mihomo/core.sqfs
	printf '%s\n' \
		'#!/bin/sh' \
		'set -eu' \
		'base=/usr/lib/sr7110-mihomo' \
		'if [ ! -x "$$base/core/mihomo" ]; then' \
		'  (' \
		'    flock -x 9 || exit 1' \
		'    if [ ! -x "$$base/core/mihomo" ]; then' \
		'      mount -t squashfs -o loop,ro,nodev,nosuid "$$base/core.sqfs" "$$base/core"' \
		'    fi' \
		'  ) 9<"$$base/core.sqfs"' \
		'fi' \
		'exec "$$base/core/mihomo" "$$@"' > $(1)/usr/bin/mihomo
	chmod 0755 $(1)/usr/bin/mihomo
	$(LN) ../bin/mihomo $(1)/usr/libexec/mihomo
endef

define Package/nikki/install
	$(CP) $(PKG_BUILD_DIR)/extracted/nikki/. $(1)/
endef

define Package/luci-app-nikki/install
	$(CP) $(PKG_BUILD_DIR)/extracted/app/. $(1)/
endef

define Package/luci-i18n-nikki-zh-cn/install
	$(CP) $(PKG_BUILD_DIR)/extracted/i18n/. $(1)/
endef

$(eval $(call BuildPackage,sr7110-mihomo-squashfs))
$(eval $(call BuildPackage,nikki))
$(eval $(call BuildPackage,luci-app-nikki))
$(eval $(call BuildPackage,luci-i18n-nikki-zh-cn))
