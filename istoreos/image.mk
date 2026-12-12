include $(TOPDIR)/rules.mk
include $(INCLUDE_DIR)/image.mk

define Device/Default
  PROFILES := Default
  KERNEL_NAME := Image
  KERNEL := kernel-bin
  KERNEL_SUFFIX := .Image
endef

define Device/zte_zxslc-sr7110
  DEVICE_VENDOR := ZTE
  DEVICE_MODEL := ZXSLC SR7110
  DEVICE_DTS := sr7110-persistent-bdata
  DEVICE_DTS_DIR := $(TOPDIR)/target/linux/zte/dts
  SUPPORTED_DEVICES := zte,zx279133-sr7110
  FILESYSTEMS := squashfs
  IMAGES := rootfs.bin
  IMAGE/rootfs.bin := append-rootfs
endef
TARGET_DEVICES += zte_zxslc-sr7110
$(eval $(call BuildImage))
