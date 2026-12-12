# SPDX-License-Identifier: GPL-2.0-only
#
# Makefile for the ZTE ZX279133 NPPT Ethernet, native conduit, and GEPHY drivers.
# Note: CONFIG_ZTE_ZX279133_ETH must be built-in (=y) for SR7110 native mixed-port mode.
#

obj-$(CONFIG_ZTE_ZX279133_ETH) += zx279133.o
zx279133-y := \
	zx279133-main.o \
	zx279133-netdev.o \
	zx279133-idm.o \
	zx279133-mac.o \
	zx279133-native-xpcs.o \
	zx279133-np.o \
	zx279133-offload.o \
	zx279133-ptp.o \
	zx279133-tm.o

obj-$(CONFIG_ZTE_ZX279133_LAN_CONDUIT) += zx279133-lan-conduit.o
obj-$(CONFIG_ZTE_ZX279133_GEPHY) += zx279133-gephy.o
obj-$(CONFIG_ZTE_SR7110_NATIVE_GEPHY) += sr7110-native-gephy.o
obj-$(CONFIG_NET_DSA_ZX279133_RTL8372N) += zx279133-rtl8372n.o
