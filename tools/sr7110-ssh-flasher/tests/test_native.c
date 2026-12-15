/* Include production parsers/guards directly; never open an MTD device. */
#define main flasher_main
#include "../native/sr7110_flash_b.c"
#undef main
#include <assert.h>

static void repair(uint8_t *h) {
    wr32(h + 0xa4, crc32_update(0, h, 0xa4));
    wr32(h + 0x1fc, crc32_update(0, h, 0x1fc));
}

int main(void) {
    assert(PRODUCTION_QUALIFIED == 0);
    assert(crc32_update(0, (const uint8_t *)"123456789", 9) == 0xcbf43926u);

    uint8_t sha[32];
    Sha s;
    sha_init(&s);
    sha_update(&s, (const uint8_t *)"abc", 3);
    sha_final(&s, sha);
    static const uint8_t expected[32] = {
        0xba,0x78,0x16,0xbf,0x8f,0x01,0xcf,0xea,0x41,0x41,0x40,0xde,0x5d,0xae,0x22,0x23,
        0xb0,0x03,0x61,0xa3,0x96,0x17,0x7a,0x9c,0xb4,0x10,0xff,0x61,0xf2,0x00,0x15,0xad
    };
    assert(!memcmp(sha, expected, 32));

    /* SHA256 across block boundaries, known 1,000,000 'a' vector. */
    uint8_t chunk[1000];
    memset(chunk, 'a', sizeof(chunk));
    sha_init(&s);
    for (unsigned i = 0; i < 1000; i++) sha_update(&s, chunk, sizeof(chunk));
    sha_final(&s, sha);
    static const uint8_t million[32] = {
        0xcd,0xc7,0x6e,0x5c,0x99,0x14,0xfb,0x92,0x81,0xa1,0xc7,0xe2,0x84,0xd7,0x3e,0x67,
        0xf1,0x80,0x9a,0x48,0xa4,0x97,0x20,0x0e,0x04,0x6d,0x39,0xcc,0xc7,0x11,0x2c,0xd0
    };
    assert(!memcmp(sha, million, 32));

    /* Shuffled MTD layout with explicit offsets */
    Layout l;
    const char *mtd = "dev: size erasesize name\n"
        "mtd13: 00800000 00020000 \"bootloader\"\n"
        "mtd2: 02d00000 00020000 \"kernel1\"\n"
        "mtd19: 02d00000 00020000 \"kernel2\"\n"
        "mtd4: 01e00000 00020000 \"Plugin\"\n";
    assert(parse_mtd(mtd, &l) == 0);
    l.parts[0].offset = 0; l.a->offset = A_BASE; l.b->offset = B_BASE; l.plugin->offset = PLUGIN_BASE;
    assert(layout_geometry(&l) == 0);
    assert(!strcmp(l.b->dev, "/dev/mtd19"));
    l.plugin->offset -= EB_SIZE; assert(layout_geometry(&l) != 0); l.plugin->offset = PLUGIN_BASE;
    l.b->size += EB_SIZE; assert(layout_geometry(&l) != 0); l.b->size = SLOT_SIZE;
    assert(parse_mtd("mtd2: 02d00000 00020000 \"kernel2\"\nmtd3: 02d00000 00020000 \"kernel2\"\n", &l) != 0);

    /* Whole-flash master alias + contiguous offset derivation (stock ZTE Linux kernels) */
    const char *mtd_stock = "dev: size erasesize name\n"
        "mtd0: 08000000 00020000 \"whole_flash\"\n"
        "mtd1: 00100000 00020000 \"bootloader\"\n"
        "mtd2: 00100000 00020000 \"tags\"\n"
        "mtd3: 00200000 00020000 \"wifi\"\n"
        "mtd4: 00200000 00020000 \"usercfg\"\n"
        "mtd5: 00200000 00020000 \"defcfg\"\n"
        "mtd6: 02d00000 00020000 \"kernel1\"\n"
        "mtd7: 02d00000 00020000 \"kernel2\"\n"
        "mtd8: 01e00000 00020000 \"Plugin\"\n";
    assert(parse_mtd(mtd_stock, &l) == 0);
    assert(l.parts[0].is_master == 1);
    assert(l.tags && !strcmp(l.tags->dev, "/dev/mtd2"));
    assert(l.wifi && !strcmp(l.wifi->dev, "/dev/mtd3"));
    assert(derive_contiguous_offsets(&l) == 0);
    assert(layout_geometry(&l) == 0);
    assert(l.a->offset == A_BASE && l.b->offset == B_BASE && l.plugin->offset == PLUGIN_BASE);

    const char *a = "curverBootStartPhyAddr: 0x800000\ncurrentverphyaddr: 0x980000\ncurverheaderaddr: 0x33e0000\n";
    assert(active_slot(a) == 1);
    assert(active_slot("curverBootStartPhyAddr: 0x800000\ncurrentverphyaddr: 0x3680000\ncurverheaderaddr: 0x33e0000\n") == 0);
    assert(active_slot("curverheaderaddr: 0x33e0000\n") == 0);
    assert(active_slot("curverBootStartPhyAddr: 0x3500000\ncurrentverphyaddr: 0x3680000\ncurverheaderaddr: 0x60e0000\n") == 2);

    assert(!writable_span(0, LEN_PREFIX));
    assert(prefix_block_span(0, EB_SIZE));
    assert(prefix_block_span(LEN_PREFIX - EB_SIZE, EB_SIZE));
    assert(!prefix_block_span(LEN_PREFIX, EB_SIZE));
    assert(writable_span(OFF_KERNEL, LEN_KERNEL));
    assert(writable_span(OFF_ROOT, LEN_ROOT));
    assert(writable_span(OFF_HEADER, LEN_HEADER));
    assert(!writable_span(OFF_ROOT + LEN_ROOT, EB_SIZE));
    assert(!writable_span(OFF_HEADER + LEN_HEADER, EB_SIZE));
    assert(!writable_span(PLUGIN_BASE - B_BASE, PLUGIN_SIZE));
    assert(!writable_span(OFF_KERNEL, UINT32_MAX));

    uint8_t h[LEN_HEADER] = {0}, root[EB_SIZE];
    memset(root, 0xff, sizeof(root));
#if ROOT_ENVELOPE > 0
    memset(root, 0xa5, ROOT_ENVELOPE);
#endif
    memcpy(h + 0x6c, "ZXSLC SR7115", 12);
    wr32(h + 0x30, OFF_HEADER);
    wr32(h + 0x34, 128);
    wr32(h + 0x38, HDR_KERNEL_OFF);
    memcpy(root + ROOT_ENVELOPE, "hsqssynthetic", 13);
    wr32(h + 0x40, 13);
    wr32(h + 0x44, HDR_ROOTFS_OFF);
    wr32(h + 0x48, crc32_update(0, root + ROOT_ENVELOPE, 13));
    wr32(h + 0x98, 0x12345678);
    repair(h);
    assert(header_valid(h));
    assert(root_valid(root, sizeof(root), h));
    root[sizeof(root) - 1] ^= 1; assert(!root_valid(root, sizeof(root), h)); root[sizeof(root) - 1] ^= 1;
    root[ROOT_ENVELOPE + 5] ^= 1; assert(!root_valid(root, sizeof(root), h)); root[ROOT_ENVELOPE + 5] ^= 1;
    wr32(h + 0x40, EB_SIZE); repair(h); assert(!root_valid(root, sizeof(root), h));
    wr32(h + 0x40, 13); wr32(h + 0x44, OFF_ROOT); repair(h); assert(!header_valid(h));
    wr32(h + 0x44, HDR_ROOTFS_OFF); memcpy(h + 0x6c, "ZXSLC SR9999", 12); repair(h); assert(!header_valid(h));

    /* Encrypted vs plain FIT kernel check */
    uint8_t *kern = malloc(LEN_KERNEL);
    assert(kern);
    memset(kern, 0xff, LEN_KERNEL);
    static const uint8_t kmagic[16] = {0x33,0x33,0x33,0x33,0xcc,0xcc,0xcc,0xcc,0x88,0x88,0x88,0x88,0xdd,0xdd,0xdd,0xdd};
    memcpy(kern, kmagic, 16);
    memset(kern + 16, 0, 16);
    memset(kern + 0x20, 0x55, 128);
    memcpy(h + 0x6c, "ZXSLC SR7110", 12);
    wr32(h + 0x3c, crc32_update(0, kern + 0x20, 128));
    repair(h);
    assert(!kernel_crc_valid(kern, LEN_KERNEL, h));
    assert(kernel_crc_valid_ex(kern, LEN_KERNEL, h, 1));
    memcpy(kern + 0x20, "\xd0\x0d\xfe\xed", 4);
    wr32(h + 0x3c, crc32_update(0, kern + 0x20, 128));
    repair(h);
    assert(kernel_crc_valid(kern, LEN_KERNEL, h));
    free(kern);

    /* Real V1.0.0.3B7.8000 /proc/mtd with "whole flash" + overlapping rootfs1/rootfs2 aliases */
    const char *mtd_3b7 = "dev:    size   erasesize  name\n"
        "mtd0: 08000000 00020000 \"whole flash\"\n"
        "mtd1: 00100000 00020000 \"bootloader\"\n"
        "mtd2: 00100000 00020000 \"tags\"\n"
        "mtd3: 00200000 00020000 \"wifi\"\n"
        "mtd4: 00200000 00020000 \"usercfg\"\n"
        "mtd5: 00200000 00020000 \"defcfg\"\n"
        "mtd6: 02d00000 00020000 \"kernel1\"\n"
        "mtd7: 02d00000 00020000 \"kernel2\"\n"
        "mtd8: 01ca0000 00020000 \"rootfs1\"\n"
        "mtd9: 02d00000 00020000 \"rootfs2\"\n"
        "mtd10: 01e00000 00020000 \"Plugin\"\n";
    assert(parse_mtd(mtd_3b7, &l) == 0);
    assert(l.parts[0].is_master == 1);
    assert(l.parts[8].is_slot_alias == 1 && l.parts[9].is_slot_alias == 1);
    l.parts[0].offset = 0; l.parts[0].has_offset = 1;
    l.parts[1].offset = 0x0000000; l.parts[1].has_offset = 1;
    l.parts[2].offset = 0x0100000; l.parts[2].has_offset = 1;
    l.parts[3].offset = 0x0200000; l.parts[3].has_offset = 1;
    l.parts[4].offset = 0x0400000; l.parts[4].has_offset = 1;
    l.parts[5].offset = 0x0600000; l.parts[5].has_offset = 1;
    l.parts[6].offset = A_BASE;    l.parts[6].has_offset = 1;
    l.parts[7].offset = B_BASE;    l.parts[7].has_offset = 1;
    l.parts[8].offset = 0x0e40000; l.parts[8].has_offset = 1;
    l.parts[9].offset = B_BASE;    l.parts[9].has_offset = 1;
    l.parts[10].offset = PLUGIN_BASE; l.parts[10].has_offset = 1;
    assert(layout_geometry(&l) == 0);
    /* Slot alias escaping slot bounds must still be rejected */
    l.parts[8].offset = B_BASE; assert(layout_geometry(&l) != 0); l.parts[8].offset = 0x0e40000;
    assert(derive_contiguous_offsets(&l) == 0);
    assert(layout_geometry(&l) == 0);

    /* Real V1.0.0.3B7.8000 versionstates with +0x022e0000 header offset & stock_header_valid */
    uint32_t cphy = 0, chdr = 0, a_off = 0, b_off = 0;
    const char *vs_3b7 =
        "curverBootStartPhyAddr: 0x00800000\n"
        "currentverphyaddr: 0x00980000\n"
        "curverheaderaddr: 0x02ae0000\n"
        "backverphyaddr: 0x03680000\n"
        "backverheaderaddr: 0x057e0000\n";
    assert(active_slot_info_ex(vs_3b7, &cphy, &chdr, &a_off, &b_off) == 1);
    assert(a_off == 0x022e0000u && b_off == 0x022e0000u);

    /* When B header was erased via sr7110-switch-stock, Stock A reports backverheaderaddr: 0x00000000 */
    const char *vs_3b7_no_b =
        "curverBootStartPhyAddr: 0x00800000\n"
        "currentverphyaddr: 0x00980000\n"
        "curverheaderaddr: 0x02ae0000\n"
        "backverphyaddr: 0x00000000\n"
        "backverheaderaddr: 0x00000000\n";
    assert(active_slot_info_ex(vs_3b7_no_b, &cphy, &chdr, &a_off, &b_off) == 1);
    assert(a_off == 0x022e0000u && b_off == OFF_HEADER);

    uint8_t sh[LEN_HEADER] = {0};
    memcpy(sh + 0x6c, "ZXSLC SR7110", 12);
    wr32(sh + 0x34, 0x004a8c70u);
    wr32(sh + 0x38, 0x00180334u);
    wr32(sh + 0x40, 0x01ca0000u);
    wr32(sh + 0x44, 0x00640314u);
    wr32(sh + 0x98, 0x805b36c3u);
    repair(sh);
    assert(stock_header_valid(sh));
    assert(!header_valid(sh)); /* Candidate flasher still rejects stock roff != 0x780314 */

    puts("Native offline parser, SHA256, root descriptor, master alias and write-guard tests passed");
    return 0;
}
