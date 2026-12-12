// SPDX-License-Identifier: GPL-2.0-only
/*
 * ZTE ZX279133 PCIe0 Gen3 x2 DesignWare Root Complex host driver
 * for ZTE SR7110 / SR7115 (BE5100 Pro+, MediaTek MT7992 Wi-Fi 7).
 *
 * Recovered from vendor zx_pcie_probe(), zx133_pcie_controller_setup(),
 * and zx_pcie_setup_rc() x2 branch. Uses legacy INTx routing via DT
 * interrupt-map (GIC SPIs 0x71/0x70/0x6f/0x6e); DWC internal MSI receiver
 * is explicitly masked so endpoints (such as mt7996e) fall back cleanly to INTx.
 */
#include <linux/clk.h>
#include <linux/delay.h>
#include <linux/gpio/consumer.h>
#include <linux/iopoll.h>
#include <linux/mfd/syscon.h>
#include <linux/module.h>
#include <linux/of.h>
#include <linux/pci.h>
#include <linux/platform_device.h>
#include <linux/regmap.h>
#include <linux/reset.h>
#include <linux/version.h>

#include "pcie-designware.h"
#include "zx279133-phy.h"

struct zx279133_pcie {
	struct dw_pcie pci;
	void __iomem *csr;
	void __iomem *phy;
	void __iomem *irq_mode;
	struct regmap *sys;
	struct reset_control *reset;
	struct clk_bulk_data clocks[2];
	struct gpio_descs *power;
	bool link_started;
};

static struct zx279133_pcie *to_zx(struct dw_pcie *pci)
{
	return container_of(pci, struct zx279133_pcie, pci);
}

static int zx279133_power_sequence(struct zx279133_pcie *zx)
{
	unsigned int i;
	int ret;

	/* DT order is vendor GPIO 18, 37, 7, 8, 38 (raw active levels). */
	for (i = 0; i < 5; i++) {
		ret = gpiod_direction_output_raw(zx->power->desc[i], 0);
		if (ret)
			return ret;
	}
	gpiod_set_raw_value_cansleep(zx->power->desc[0], 1);
	usleep_range(3000, 3500);
	gpiod_set_raw_value_cansleep(zx->power->desc[1], 1);
	usleep_range(3000, 3500);
	gpiod_set_raw_value_cansleep(zx->power->desc[2], 1);
	msleep(18);
	gpiod_set_raw_value_cansleep(zx->power->desc[3], 1);
	msleep(500);
	gpiod_set_raw_value_cansleep(zx->power->desc[4], 1);
	return 0;
}

static int zx279133_host_init(struct dw_pcie_rp *pp)
{
	struct dw_pcie *pci = to_dw_pcie_from_pp(pp);
	struct zx279133_pcie *zx = to_zx(pci);
	int ret;

	ret = clk_bulk_prepare_enable(ARRAY_SIZE(zx->clocks), zx->clocks);
	if (ret)
		return ret;
	ret = zx279133_power_sequence(zx);
	if (ret)
		goto clocks_off;
	ret = regmap_update_bits(zx->sys, 0x40, BIT(0), 0);
	if (ret)
		goto clocks_off;
	ret = regmap_update_bits(zx->sys, 0x48, BIT(0), 0);
	if (ret)
		goto clocks_off;
	ret = reset_control_assert(zx->reset);
	if (ret)
		goto clocks_off;
	udelay(500);
	ret = reset_control_deassert(zx->reset);
	if (ret)
		goto clocks_off;
	udelay(500);

	zx279133_pcie_phy_program_x2(zx->phy);
	ret = zx279133_pcie_phy_wait_x2(zx->csr);
	if (ret)
		goto clocks_off;

	ret = regmap_update_bits(zx->sys, 0x40, BIT(0), BIT(0));
	if (ret)
		goto clocks_off;
	ret = regmap_update_bits(zx->sys, 0x48, BIT(0), BIT(0));
	if (ret)
		goto clocks_off;

	/* ZX279133 (vendor current_cputype=8) 2-lane DBI link width setup. */
	dw_pcie_dbi_ro_wr_en(pci);
	dw_pcie_writel_dbi(pci, 0x708, 0x00400004);
	dw_pcie_writel_dbi(pci, 0x8a8,
		(dw_pcie_readl_dbi(pci, 0x8a8) & 0xff0000ff) | 0x2200);
	dw_pcie_dbi_ro_wr_dis(pci);

	/* Ensure stale vendor DWC MSI receiver state is disabled and masked. */
	dw_pcie_writel_dbi(pci, PCIE_MSI_INTR0_ENABLE, 0);
	dw_pcie_writel_dbi(pci, PCIE_MSI_INTR0_MASK, ~0U);
	return 0;

clocks_off:
	clk_bulk_disable_unprepare(ARRAY_SIZE(zx->clocks), zx->clocks);
	return ret;
}

#if LINUX_VERSION_CODE >= KERNEL_VERSION(6, 13, 0)
static bool zx279133_link_up(struct dw_pcie *pci)
#else
static int zx279133_link_up(struct dw_pcie *pci)
#endif
{
	/* Force post-setup quirks even if firmware left a stale link-up bit. */
	return to_zx(pci)->link_started &&
	       !!(readl(to_zx(pci)->csr + 0x1100) & BIT(0));
}

static int zx279133_start_link(struct dw_pcie *pci)
{
	struct zx279133_pcie *zx = to_zx(pci);
	u32 status;
	int ret;

	dw_pcie_dbi_ro_wr_en(pci);
	dw_pcie_writel_dbi(pci, 0x890, dw_pcie_readl_dbi(pci, 0x890) & ~BIT(16));
	msleep(10);
	dw_pcie_writel_dbi(pci, 0x154, 0xff52ff52);
	dw_pcie_writel_dbi(pci, 0x8c4, dw_pcie_readl_dbi(pci, 0x8c4) & ~0xff);
	msleep(100);
	dw_pcie_dbi_ro_wr_dis(pci);

	writel(readl(zx->csr + 0x1008) | BIT(11), zx->csr + 0x1008);
	msleep(200);
	writel(readl(zx->irq_mode) | (3 << 18), zx->irq_mode);
	msleep(100);

	ret = readl_poll_timeout(zx->csr + 0x1100, status,
				 status & BIT(0), 20000, 4000000);
	if (ret) {
		dev_err(pci->dev, "PCIe0 Gen3 x2 link did not come up\n");
		return ret;
	}

	/* PCIe Base Spec 6.6.1: wait >=100 ms after >5 GT/s Link Active before Config Read. */
	msleep(150);
	zx->link_started = true;
	return 0;
}

static void zx279133_stop_link(struct dw_pcie *pci)
{
	struct zx279133_pcie *zx = to_zx(pci);

	zx->link_started = false;
	writel(readl(zx->csr + 0x1008) & ~BIT(11), zx->csr + 0x1008);
}

static void zx279133_host_deinit(struct dw_pcie_rp *pp)
{
	struct zx279133_pcie *zx = to_zx(to_dw_pcie_from_pp(pp));

	clk_bulk_disable_unprepare(ARRAY_SIZE(zx->clocks), zx->clocks);
}

static int zx279133_intx_only(struct dw_pcie_rp *pp)
{
	/* Do not instantiate the generic DWC MSI domain: ZX279133 routes PCIe0
	 * legacy INTx directly through the explicit DT interrupt-map.
	 */
	return 0;
}

static const struct dw_pcie_ops zx279133_ops = {
	.link_up = zx279133_link_up,
	.start_link = zx279133_start_link,
	.stop_link = zx279133_stop_link,
};

static const struct dw_pcie_host_ops zx279133_host_ops = {
	.init = zx279133_host_init,
	.deinit = zx279133_host_deinit,
	.msi_init = zx279133_intx_only,
};

static int zx279133_pcie_probe(struct platform_device *pdev)
{
	struct device *dev = &pdev->dev;
	struct zx279133_pcie *zx;
	u32 lanes, domain;
	int ret;

	if (of_property_read_u32(dev->of_node, "num-lanes", &lanes) || lanes != 2 ||
	    of_property_read_u32(dev->of_node, "linux,pci-domain", &domain) || domain)
		return dev_err_probe(dev, -EINVAL, "SR7110 requires PCIe0 domain 0 num-lanes=2\n");

	zx = devm_kzalloc(dev, sizeof(*zx), GFP_KERNEL);
	if (!zx)
		return -ENOMEM;

	zx->pci.dev = dev;
	zx->pci.ops = &zx279133_ops;
	zx->pci.pp.ops = &zx279133_host_ops;

	zx->csr = devm_platform_ioremap_resource_byname(pdev, "csr");
	if (IS_ERR(zx->csr))
		return PTR_ERR(zx->csr);
	zx->phy = devm_platform_ioremap_resource_byname(pdev, "phy");
	if (IS_ERR(zx->phy))
		return PTR_ERR(zx->phy);
	zx->irq_mode = devm_platform_ioremap_resource_byname(pdev, "irq-mode");
	if (IS_ERR(zx->irq_mode))
		return PTR_ERR(zx->irq_mode);

	zx->sys = syscon_regmap_lookup_by_phandle(dev->of_node, "zte,syscon");
	if (IS_ERR(zx->sys))
		return dev_err_probe(dev, PTR_ERR(zx->sys), "missing PCIe syscon\n");

	zx->reset = devm_reset_control_get_exclusive(dev, "core");
	if (IS_ERR(zx->reset))
		return dev_err_probe(dev, PTR_ERR(zx->reset), "missing core reset\n");

	zx->clocks[0].id = "pclk";
	zx->clocks[1].id = "cci";
	ret = devm_clk_bulk_get(dev, ARRAY_SIZE(zx->clocks), zx->clocks);
	if (ret)
		return dev_err_probe(dev, ret, "missing PCIe clocks\n");

	zx->power = devm_gpiod_get_array(dev, "vendor-power", GPIOD_ASIS);
	if (IS_ERR(zx->power))
		return dev_err_probe(dev, PTR_ERR(zx->power), "missing board power sequence\n");
	if (zx->power->ndescs != 5)
		return dev_err_probe(dev, -EINVAL, "expected five board power GPIOs\n");

	platform_set_drvdata(pdev, zx);
	ret = dw_pcie_host_init(&zx->pci.pp);
	if (!ret && zx->pci.pp.bridge && zx->pci.pp.bridge->bus) {
		struct pci_bus *root_bus = zx->pci.pp.bridge->bus;
		struct pci_bus *child = NULL;
		struct pci_dev *rp = NULL, *ep = NULL;
		int attempt;

		for (attempt = 0; attempt < 2; attempt++) {
			child = list_first_entry_or_null(&root_bus->children, struct pci_bus, node);
			if (child && !list_empty(&child->devices))
				break;
			dev_info(dev, "PCIe0 endpoint not ready on initial scan, rescanning (%d/2)\n",
				 attempt + 1);
			msleep(250);
			pci_lock_rescan_remove();
			pci_rescan_bus(root_bus);
			pci_unlock_rescan_remove();
		}
		child = list_first_entry_or_null(&root_bus->children, struct pci_bus, node);
		rp = list_first_entry_or_null(&root_bus->devices, struct pci_dev, bus_list);
		if (child)
			ep = list_first_entry_or_null(&child->devices, struct pci_dev, bus_list);
		if (rp && ep && pci_is_pcie(rp) && pci_is_pcie(ep)) {
			int mps = min(128 << rp->pcie_mpss, 128 << ep->pcie_mpss);

			if (mps >= 256) {
				pcie_set_mps(rp, 256);
				pcie_set_mps(ep, 256);
				pcie_set_readrq(ep, 512);
				dev_info(dev, "PCIe0 tuned MPS=%d MRRS=%d\n",
					 pcie_get_mps(ep), pcie_get_readrq(ep));
			}
		}
	}
	return ret;
}

static const struct of_device_id zx279133_pcie_of_match[] = {
	{ .compatible = "zte,zx279133-pcie" },
	{ }
};

static struct platform_driver zx279133_pcie_driver = {
	.probe = zx279133_pcie_probe,
	.driver = {
		.name = "zx279133-pcie",
		.of_match_table = zx279133_pcie_of_match,
		.suppress_bind_attrs = true,
	},
};
builtin_platform_driver(zx279133_pcie_driver);

MODULE_DESCRIPTION("ZTE ZX279133 PCIe0 Gen3 x2 Root Complex host controller");
MODULE_LICENSE("GPL");
