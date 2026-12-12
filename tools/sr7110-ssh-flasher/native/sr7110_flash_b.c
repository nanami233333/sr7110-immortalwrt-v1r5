/* SR7110/SR7115 Header-last SPI-NAND B-slot flasher & Web U-Boot installer.
 *
 * SAFETY INVARIANTS:
 *   - Production writes require explicit --confirm-qualified (or compile-time
 *     PRODUCTION_QUALIFIED=1); unattended implicit writes fail closed.
 *   - NEVER opens bootloader, tags, wifi, oem_cfg, or kernel1 (Stock A) writable.
 *   - Resolves MTD devices dynamically by exact /proc/mtd partition name.
 *   - Handles real-world ZTE stock kernels (whole-flash master alias and
 *     missing /sys/class/mtd/mtdN/offset via deterministic contiguous layout).
 *   - Strict Header-Last transaction with per-block progress, SHA256 readback,
 *     and protected A-slot / B-prefix SHA256 zero-drift verification.
 *   - Plugin (30 MiB @ 0x6200000) is preserved by default unless --reset-plugin.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/stat.h>
#include <sys/statvfs.h>
#include <unistd.h>

struct erase_info_user {
    uint32_t start, length;
};
struct mtd_info_user {
    uint8_t type;
    uint32_t flags, size, erasesize, writesize, oobsize;
    uint64_t padding;
};

#define MEMGETINFO _IOR('M', 1, struct mtd_info_user)
#define MEMERASE _IOW('M', 2, struct erase_info_user)
#define MEMGETBADBLOCK _IOW('M', 11, int64_t)

#define EB_SIZE 0x20000u
#define NAND_SIZE 0x8000000u
#define SLOT_SIZE 0x2d00000u
#define A_BASE 0x800000u
#define B_BASE 0x3500000u
#define LEN_PREFIX 0x180000u
#define OFF_KERNEL 0x180000u
#define HDR_KERNEL_OFF 0x180334u
#define LEN_KERNEL 0x600000u
#define OFF_ROOT 0x780000u
#define LEN_ROOT 0x2440000u
#define ROOT_ENVELOPE 0u
#define HDR_ROOTFS_OFF 0x780314u
#define OFF_HEADER 0x2be0000u
#define LEN_HEADER EB_SIZE
#define A_HEADER 0x33e0000u
#define B_HEADER 0x60e0000u
#define PLUGIN_BASE 0x6200000u
#define PLUGIN_SIZE 0x1e00000u
#define PRODUCTION_QUALIFIED 0 /* No CLI env override; live write needs --confirm-qualified. */

static uint32_t rd32(const uint8_t *p) {
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) |
           ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}
static void wr32(uint8_t *p, uint32_t v) {
    for (unsigned i = 0; i < 4; i++) p[i] = (uint8_t)(v >> (8u * i));
}
static uint32_t crc32_update(uint32_t crc, const uint8_t *p, size_t n) {
    uint32_t c = ~crc;
    while (n--) {
        c ^= *p++;
        for (unsigned i = 0; i < 8; i++) c = (c >> 1) ^ ((0u - (c & 1u)) & 0xedb88320u);
    }
    return ~c;
}
static void emit_progress(const char *stage, uint32_t done, uint32_t total, const char *detail) {
    printf("PROGRESS|%s|%u|%u|%s\n", stage, done, total ? total : 1u, detail ? detail : "");
    fflush(stdout);
}
static int find_bytes(const uint8_t *hay, size_t hlen, const uint8_t *needle, size_t nlen) {
    if (!nlen || hlen < nlen) return 0;
    for (size_t i = 0; i <= hlen - nlen; i++) {
        if (hay[i] == needle[0] && memcmp(hay + i, needle, nlen) == 0) return 1;
    }
    return 0;
}

/* SHA256 for protected A/prefix snapshots and write readback verification. */
typedef struct {
    uint32_t s[8];
    uint64_t bytes;
    uint8_t block[64];
    size_t used;
} Sha;
static uint32_t rr(uint32_t x, unsigned n) { return (x >> n) | (x << (32 - n)); }
static void sha_block(Sha *s, const uint8_t *p) {
    static const uint32_t k[64] = {
        0x428a2f98,0x71374491,0xb5c0fbcf,0xe9b5dba5,0x3956c25b,0x59f111f1,0x923f82a4,0xab1c5ed5,
        0xd807aa98,0x12835b01,0x243185be,0x550c7dc3,0x72be5d74,0x80deb1fe,0x9bdc06a7,0xc19bf174,
        0xe49b69c1,0xefbe4786,0x0fc19dc6,0x240ca1cc,0x2de92c6f,0x4a7484aa,0x5cb0a9dc,0x76f988da,
        0x983e5152,0xa831c66d,0xb00327c8,0xbf597fc7,0xc6e00bf3,0xd5a79147,0x06ca6351,0x14292967,
        0x27b70a85,0x2e1b2138,0x4d2c6dfc,0x53380d13,0x650a7354,0x766a0abb,0x81c2c92e,0x92722c85,
        0xa2bfe8a1,0xa81a664b,0xc24b8b70,0xc76c51a3,0xd192e819,0xd6990624,0xf40e3585,0x106aa070,
        0x19a4c116,0x1e376c08,0x2748774c,0x34b0bcb5,0x391c0cb3,0x4ed8aa4a,0x5b9cca4f,0x682e6ff3,
        0x748f82ee,0x78a5636f,0x84c87814,0x8cc70208,0x90befffa,0xa4506ceb,0xbef9a3f7,0xc67178f2
    };
    uint32_t w[64];
    for (unsigned i = 0; i < 16; i++)
        w[i] = ((uint32_t)p[4 * i] << 24) | ((uint32_t)p[4 * i + 1] << 16) |
               ((uint32_t)p[4 * i + 2] << 8) | p[4 * i + 3];
    for (unsigned i = 16; i < 64; i++)
        w[i] = w[i - 16] + (rr(w[i - 15], 7) ^ rr(w[i - 15], 18) ^ (w[i - 15] >> 3)) +
               w[i - 7] + (rr(w[i - 2], 17) ^ rr(w[i - 2], 19) ^ (w[i - 2] >> 10));
    uint32_t a = s->s[0], b = s->s[1], c = s->s[2], d = s->s[3],
             e = s->s[4], f = s->s[5], g = s->s[6], h = s->s[7];
    for (unsigned i = 0; i < 64; i++) {
        uint32_t t = h + (rr(e, 6) ^ rr(e, 11) ^ rr(e, 25)) + ((e & f) ^ (~e & g)) + k[i] + w[i];
        uint32_t u = (rr(a, 2) ^ rr(a, 13) ^ rr(a, 22)) + ((a & b) ^ (a & c) ^ (b & c));
        h = g; g = f; f = e; e = d + t; d = c; c = b; b = a; a = t + u;
    }
    s->s[0] += a; s->s[1] += b; s->s[2] += c; s->s[3] += d;
    s->s[4] += e; s->s[5] += f; s->s[6] += g; s->s[7] += h;
}
static void sha_init(Sha *s) {
    *s = (Sha){.s = {0x6a09e667,0xbb67ae85,0x3c6ef372,0xa54ff53a,0x510e527f,0x9b05688c,0x1f83d9ab,0x5be0cd19}};
}
static void sha_update(Sha *s, const uint8_t *p, size_t n) {
    s->bytes += n;
    while (n) {
        size_t take = 64 - s->used;
        if (take > n) take = n;
        memcpy(s->block + s->used, p, take);
        p += take; n -= take; s->used += take;
        if (s->used == 64) { sha_block(s, s->block); s->used = 0; }
    }
}
static void sha_final(Sha *s, uint8_t out[32]) {
    uint64_t bits = s->bytes * 8;
    s->block[s->used++] = 0x80;
    if (s->used > 56) {
        memset(s->block + s->used, 0, 64 - s->used);
        sha_block(s, s->block);
        s->used = 0;
    }
    memset(s->block + s->used, 0, 56 - s->used);
    for (unsigned i = 0; i < 8; i++) s->block[63 - i] = (uint8_t)(bits >> (8u * i));
    sha_block(s, s->block);
    for (unsigned i = 0; i < 32; i++) out[i] = (uint8_t)(s->s[i / 4] >> (24u - 8u * (i % 4)));
}

static int pread_full(int fd, uint8_t *p, size_t n, uint32_t off) {
    while (n) {
        ssize_t got = pread(fd, p, n, (off_t)off);
        if (got < 0 && errno == EINTR) continue;
        if (got <= 0) return -1;
        p += got; n -= (size_t)got; off += (uint32_t)got;
    }
    return 0;
}
static int digest_region(int fd, uint32_t off, uint32_t len, uint32_t *crc, uint8_t sha[32]) {
    uint8_t buf[8192];
    Sha s;
    sha_init(&s);
    uint32_t c = 0;
    while (len) {
        size_t n = len > sizeof(buf) ? sizeof(buf) : len;
        if (pread_full(fd, buf, n, off)) return -1;
        c = crc32_update(c, buf, n);
        sha_update(&s, buf, n);
        off += (uint32_t)n;
        len -= (uint32_t)n;
    }
    if (crc) *crc = c;
    uint8_t discard[32];
    sha_final(&s, sha ? sha : discard);
    return 0;
}
static int text_file(const char *path, char *buf, size_t cap) {
    int fd = open(path, O_RDONLY);
    if (fd < 0) return -1;
    ssize_t n = read(fd, buf, cap - 1);
    close(fd);
    if (n < 0 || (size_t)n == cap - 1) return -1;
    buf[n] = 0;
    return 0;
}
static int number_file(const char *path, uint32_t *v) {
    char buf[128], *end;
    if (text_file(path, buf, sizeof(buf))) return -1;
    errno = 0;
    unsigned long x = strtoul(buf, &end, 0);
    if (end == buf || errno || x > UINT32_MAX) return -1;
    while (*end == '\n' || *end == ' ' || *end == '\r') end++;
    if (*end) return -1;
    *v = (uint32_t)x;
    return 0;
}
static int get_dir_free_mib(const char *path) {
    struct statvfs st;
    if (statvfs(path, &st) != 0) return 0;
    uint64_t avail = (uint64_t)st.f_bavail * (uint64_t)st.f_frsize;
    return (int)(avail / (1024ull * 1024ull));
}

typedef struct {
    unsigned index;
    uint32_t size, erase, offset;
    int is_master;
    int is_slot_alias;
    int is_virtual;
    int has_offset;
    char name[64], dev[32];
} Part;
typedef struct {
    Part parts[64];
    size_t n;
    Part *a, *b, *plugin, *tags, *wifi, *bootloader;
} Layout;

static int parse_mtd(const char *text, Layout *l) {
    memset(l, 0, sizeof(*l));
    int has_b_header = strstr(text, "\"b_header\"") != NULL;
    const char *p = text;
    while (*p) {
        const char *next = strchr(p, '\n');
        size_t len = next ? (size_t)(next - p) : strlen(p);
        char line[256];
        if (len >= sizeof(line)) return -1;
        memcpy(line, p, len);
        line[len] = 0;
        while (len > 0 && (line[len - 1] == '\r' || line[len - 1] == ' ' || line[len - 1] == '\t')) {
            line[--len] = 0;
        }
        if (strncmp(line, "mtd", 3) == 0) {
            if (l->n == 64) return -1;
            Part *v = &l->parts[l->n++];
            int used = 0;
            if (sscanf(line, "mtd%u: %x %x \"%63[^\"]\" %n", &v->index, &v->size, &v->erase, v->name, &used) != 4 ||
                !used || line[used])
                return -1;
            if (v->index > 4095 || !v->size || !v->erase) return -1;
            snprintf(v->dev, sizeof(v->dev), "/dev/mtd%u", v->index);
            for (size_t i = 0; i + 1 < l->n; i++) {
                if (l->parts[i].index == v->index || strcmp(l->parts[i].name, v->name) == 0) return -1;
            }
            if (strcmp(v->name, "rootfs1") == 0 || strcmp(v->name, "rootfs2") == 0 ||
                (!has_b_header && strcmp(v->name, "rootfs") == 0)) {
                v->is_slot_alias = 1;
            }
            if (!v->is_slot_alias && v->erase == EB_SIZE && (v->size % EB_SIZE) != 0) return -1;
            if (strcmp(v->name, "kernel1") == 0) l->a = v;
            else if (strcmp(v->name, "kernel2") == 0) l->b = v;
            else if (strcmp(v->name, "Plugin") == 0 || strcmp(v->name, "plugin") == 0 ||
                     strcmp(v->name, "rootfs_data") == 0) {
                if (!l->plugin || strcmp(v->name, "Plugin") == 0 ||
                    (strcmp(l->plugin->name, "Plugin") != 0 && strcmp(v->name, "plugin") == 0))
                    l->plugin = v;
            } else if (strcmp(v->name, "tags") == 0) l->tags = v;
            else if (strcmp(v->name, "wifi") == 0) l->wifi = v;
            else if (strcmp(v->name, "bootloader") == 0) l->bootloader = v;
            else if (v->size == NAND_SIZE && !v->is_slot_alias) v->is_master = 1;
        }
        if (!next) break;
        p = next + 1;
    }
    return (l->a && l->b && l->plugin) ? 0 : -1;
}

static int part_ignored_for_sum(const Part *p) {
    return p->is_master || p->is_slot_alias || p->is_virtual;
}

static int layout_geometry(const Layout *l) {
    if (!l->a || !l->b || !l->plugin ||
        l->a->offset != A_BASE || l->b->offset != B_BASE ||
        l->a->size != SLOT_SIZE || l->b->size != SLOT_SIZE ||
        l->plugin->offset != PLUGIN_BASE || l->plugin->size != PLUGIN_SIZE)
        return -1;
    uint64_t sum = 0;
    int masters = 0;
    for (size_t i = 0; i < l->n; i++) {
        const Part *a = &l->parts[i];
        if (a->is_master) {
            masters++;
            if (masters > 1 || a->offset != 0 || a->size != NAND_SIZE) return -1;
            continue;
        }
        if (a->is_virtual) continue;
        if (a->is_slot_alias) {
            if (a->has_offset) {
                uint64_t a_end = (uint64_t)a->offset + a->size;
                if (a_end > NAND_SIZE || (a->offset % EB_SIZE) != 0) return -1;
                if (strcmp(a->name, "rootfs1") == 0 &&
                    ((uint64_t)a->offset < A_BASE || a_end > A_BASE + SLOT_SIZE))
                    return -1;
                if (strcmp(a->name, "rootfs2") == 0 &&
                    ((uint64_t)a->offset < B_BASE || a_end > B_BASE + SLOT_SIZE))
                    return -1;
                if (strcmp(a->name, "rootfs") == 0 &&
                    !(((uint64_t)a->offset >= A_BASE && a_end <= A_BASE + SLOT_SIZE) ||
                      ((uint64_t)a->offset >= B_BASE && a_end <= B_BASE + SLOT_SIZE)))
                    return -1;
            }
            continue;
        }
        uint64_t end = (uint64_t)a->offset + a->size;
        if (a->erase != EB_SIZE || (a->offset % EB_SIZE) != 0 || (a->size % EB_SIZE) != 0 || end > NAND_SIZE) return -1;
        sum += a->size;
        for (size_t j = 0; j < i; j++) {
            const Part *b = &l->parts[j];
            if (part_ignored_for_sum(b)) continue;
            if (a->offset < (uint64_t)b->offset + b->size && b->offset < end) return -1;
        }
    }
    return sum == NAND_SIZE ? 0 : -1;
}

static int derive_contiguous_offsets(Layout *l) {
    size_t idx[64];
    size_t cnt = 0;
    for (size_t i = 0; i < l->n; i++) {
        if (l->parts[i].is_master) l->parts[i].offset = 0;
        else if (!part_ignored_for_sum(&l->parts[i])) idx[cnt++] = i;
    }
    for (size_t i = 0; i < cnt; i++) {
        for (size_t j = i + 1; j < cnt; j++) {
            if (l->parts[idx[j]].index < l->parts[idx[i]].index) {
                size_t t = idx[i]; idx[i] = idx[j]; idx[j] = t;
            }
        }
    }
    uint64_t cursor = 0;
    for (size_t i = 0; i < cnt; i++) {
        if (cursor > NAND_SIZE) return -1;
        l->parts[idx[i]].offset = (uint32_t)cursor;
        l->parts[idx[i]].has_offset = 1;
        cursor += l->parts[idx[i]].size;
    }
    return cursor == NAND_SIZE ? 0 : -1;
}

static int get_layout_reason(Layout *l, char *reason, size_t rcap) {
    char text[8192];
    if (text_file("/proc/mtd", text, sizeof(text))) {
        if (reason && rcap) snprintf(reason, rcap, "cannot read /proc/mtd");
        return -1;
    }
    if (parse_mtd(text, l)) {
        if (reason && rcap) snprintf(reason, rcap, "parse_mtd failed (missing kernel1/kernel2/Plugin or unsupported partition size)");
        return -1;
    }
    size_t have_off = 0, miss_off = 0, non_master = 0;
    for (size_t i = 0; i < l->n; i++) {
        Part *v = &l->parts[i];
        char path[128], typebuf[64] = {0};
        uint32_t size = 0, erase = 0;
        snprintf(path, sizeof(path), "/sys/class/mtd/mtd%u/type", v->index);
        if (text_file(path, typebuf, sizeof(typebuf)) == 0 && strncmp(typebuf, "ubi", 3) == 0) {
            v->is_virtual = 1;
        }
        snprintf(path, sizeof(path), "/sys/class/mtd/mtd%u/size", v->index);
        if (number_file(path, &size) || size != v->size) {
            if (reason && rcap) snprintf(reason, rcap, "%s sysfs size mismatch", v->dev);
            return -1;
        }
        snprintf(path, sizeof(path), "/sys/class/mtd/mtd%u/erasesize", v->index);
        if (number_file(path, &erase) || erase != v->erase) {
            if (reason && rcap) snprintf(reason, rcap, "%s sysfs erasesize mismatch", v->dev);
            return -1;
        }
        snprintf(path, sizeof(path), "/sys/class/mtd/mtd%u/offset", v->index);
        if (number_file(path, &v->offset) == 0) {
            v->has_offset = 1;
            if (!part_ignored_for_sum(v)) have_off++;
        } else {
            if (errno != ENOENT) {
                if (reason && rcap) snprintf(reason, rcap, "%s offset read error", v->dev);
                return -1;
            }
            if (!part_ignored_for_sum(v)) miss_off++;
            else v->offset = 0;
        }
        if (!part_ignored_for_sum(v)) non_master++;
    }
    if (l->plugin && l->plugin->is_virtual) {
        if (reason && rcap) snprintf(reason, rcap, "Plugin/rootfs_data resolved to virtual UBI MTD %s", l->plugin->dev);
        return -1;
    }
    if (miss_off > 0) {
        /* Fail closed if sysfs exposes partial offsets; derive only when all primary offsets are absent. */
        if (have_off != 0 || miss_off != non_master || derive_contiguous_offsets(l)) {
            if (reason && rcap) snprintf(reason, rcap, "incomplete/non-contiguous MTD offsets (have=%zu miss=%zu primary=%zu)",
                                         have_off, miss_off, non_master);
            return -1;
        }
    }
    if (layout_geometry(l)) {
        if (reason && rcap) snprintf(reason, rcap,
                                     "geometry check failed (a=0x%x+0x%x b=0x%x+0x%x plugin=0x%x+0x%x)",
                                     l->a->offset, l->a->size, l->b->offset, l->b->size,
                                     l->plugin->offset, l->plugin->size);
        return -1;
    }
    return 0;
}

static int get_layout(Layout *l) { return get_layout_reason(l, NULL, 0); }

static int header_valid(const uint8_t *h) {
    return ((memcmp(h + 0x6c, "ZXSLC SR7110", 12) == 0 || memcmp(h + 0x6c, "ZXSLC SR7115", 12) == 0) &&
            crc32_update(0, h, 0xa4) == rd32(h + 0xa4) &&
            crc32_update(0, h, 0x1fc) == rd32(h + 0x1fc) &&
            rd32(h + 0x30) == OFF_HEADER &&
            rd32(h + 0x34) > 0 && rd32(h + 0x34) <= LEN_KERNEL - 0x20 &&
            rd32(h + 0x38) == HDR_KERNEL_OFF &&
            rd32(h + 0x40) > 0 && rd32(h + 0x40) <= LEN_ROOT - ROOT_ENVELOPE &&
            rd32(h + 0x44) == HDR_ROOTFS_OFF);
}

static int stock_header_valid(const uint8_t *h) {
    uint32_t klen = rd32(h + 0x34), koff = rd32(h + 0x38);
    uint32_t rlen = rd32(h + 0x40), roff = rd32(h + 0x44);
    return ((memcmp(h + 0x6c, "ZXSLC SR7110", 12) == 0 || memcmp(h + 0x6c, "ZXSLC SR7115", 12) == 0) &&
            crc32_update(0, h, 0xa4) == rd32(h + 0xa4) &&
            crc32_update(0, h, 0x1fc) == rd32(h + 0x1fc) &&
            klen > 0 && koff >= OFF_KERNEL && koff < SLOT_SIZE &&
            (uint64_t)koff + klen <= SLOT_SIZE - LEN_HEADER &&
            rlen > 0 && roff >= OFF_KERNEL + 0x314u && roff < SLOT_SIZE &&
            ((roff - 0x314u) % EB_SIZE) == 0 &&
            (uint64_t)(roff - 0x314u) + rlen <= SLOT_SIZE - LEN_HEADER);
}

static int hex_field(const char *text, const char *key, uint32_t *out) {
    unsigned count = 0;
    const char *p = text;
    while (*p) {
        const char *next = strchr(p, '\n');
        if (strncmp(p, key, strlen(key)) == 0) {
            const char *q = p + strlen(key);
            while (*q == ' ' || *q == '\t') q++;
            if (*q != ':' && *q != '=') return -1;
            q++;
            while (*q == ' ' || *q == '\t') q++;
            char *end;
            errno = 0;
            unsigned long x = strtoul(q, &end, 0);
            if (end == q || errno || x > UINT32_MAX) return -1;
            while (*end == ' ' || *end == '\t' || *end == '\r') end++;
            if (*end && *end != '\n') return -1;
            *out = (uint32_t)x;
            count++;
        }
        if (!next) break;
        p = next + 1;
    }
    return count == 1 ? 0 : -1;
}

static int active_slot_info_ex(const char *vs, uint32_t *cur_phy_out, uint32_t *cur_hdr_out,
                               uint32_t *a_hdr_off_out, uint32_t *b_hdr_off_out) {
    uint32_t boot = 0, phy = 0, hdr = 0, back_hdr = 0;
    if (a_hdr_off_out) *a_hdr_off_out = OFF_HEADER;
    if (b_hdr_off_out) *b_hdr_off_out = OFF_HEADER;
    if (hex_field(vs, "curverBootStartPhyAddr", &boot) ||
        hex_field(vs, "currentverphyaddr", &phy) ||
        hex_field(vs, "curverheaderaddr", &hdr)) {
        if (cur_phy_out) *cur_phy_out = 0;
        if (cur_hdr_out) *cur_hdr_out = 0;
        return 0;
    }
    if (cur_phy_out) *cur_phy_out = phy;
    if (cur_hdr_out) *cur_hdr_out = hdr;
    int has_back_field = (hex_field(vs, "backverheaderaddr", &back_hdr) == 0);
    int back_absent = (has_back_field && (back_hdr == 0 || back_hdr == UINT32_MAX));
    int has_back_hdr = (has_back_field && !back_absent);
    if (boot == A_BASE && (phy == A_BASE || phy == A_BASE + LEN_PREFIX) &&
        hdr >= A_BASE + LEN_PREFIX + EB_SIZE && hdr <= A_HEADER && ((hdr - A_BASE) % EB_SIZE) == 0) {
        uint32_t off = hdr - A_BASE;
        if (has_back_hdr && (back_hdr < B_BASE + LEN_PREFIX + EB_SIZE || back_hdr > B_HEADER ||
                             ((back_hdr - B_BASE) % EB_SIZE) != 0))
            return 0;
        if (a_hdr_off_out) *a_hdr_off_out = off;
        if (b_hdr_off_out) *b_hdr_off_out = has_back_hdr ? (back_hdr - B_BASE) : (back_absent ? OFF_HEADER : off);
        return 1;
    }
    if (boot == B_BASE && (phy == B_BASE || phy == B_BASE + LEN_PREFIX) &&
        hdr >= B_BASE + LEN_PREFIX + EB_SIZE && hdr <= B_HEADER && ((hdr - B_BASE) % EB_SIZE) == 0) {
        uint32_t off = hdr - B_BASE;
        if (has_back_hdr && (back_hdr < A_BASE + LEN_PREFIX + EB_SIZE || back_hdr > A_HEADER ||
                             ((back_hdr - A_BASE) % EB_SIZE) != 0))
            return 0;
        if (b_hdr_off_out) *b_hdr_off_out = off;
        if (a_hdr_off_out) *a_hdr_off_out = has_back_hdr ? (back_hdr - A_BASE) : (back_absent ? OFF_HEADER : off);
        return 2;
    }
    return 0;
}

static int active_slot_info(const char *vs, uint32_t *cur_phy_out, uint32_t *cur_hdr_out) {
    return active_slot_info_ex(vs, cur_phy_out, cur_hdr_out, NULL, NULL);
}
#if defined(__GNUC__) || defined(__clang__)
#define MAYBE_UNUSED __attribute__((unused))
#else
#define MAYBE_UNUSED
#endif

static int MAYBE_UNUSED active_slot(const char *vs) { return active_slot_info(vs, NULL, NULL); }

static int mtd_geometry(int fd, uint32_t size) {
    struct stat st;
    struct mtd_info_user mi = {0};
    if (fstat(fd, &st) || !S_ISCHR(st.st_mode) || ioctl(fd, MEMGETINFO, &mi)) return -1;
    return ((mi.type == 4 || mi.type == 8) && mi.size == size && mi.erasesize == EB_SIZE &&
            mi.writesize && mi.writesize <= EB_SIZE && (EB_SIZE % mi.writesize) == 0) ? 0 : -1;
}
static int scan_bad_blocks(int fd, uint32_t len, uint32_t *first_bad) {
    int bad_cnt = 0;
    for (uint32_t off = 0; off < len; off += EB_SIZE) {
        int64_t pos = (int64_t)off;
        int rc = ioctl(fd, MEMGETBADBLOCK, &pos);
        if (rc < 0) return -1;
        if (rc > 0) {
            if (bad_cnt == 0 && first_bad) *first_bad = off;
            bad_cnt++;
        }
    }
    return bad_cnt;
}
static int bad_blocks(int fd) { return scan_bad_blocks(fd, SLOT_SIZE, NULL) == 0 ? 0 : -1; }

typedef struct {
    Layout layout;
    int a, b, slot;
    uint32_t cur_phy, cur_hdr, a_hdr_off, b_hdr_off;
    uint8_t ah[LEN_HEADER], bh[LEN_HEADER];
    uint32_t prefix_crc;
    uint8_t a_sha[32], prefix_sha[32];
} Gate;

static void close_gate(Gate *g) {
    if (g->a >= 0) close(g->a);
    if (g->b >= 0) close(g->b);
    g->a = g->b = -1;
}
static int open_gate(Gate *g, const uint8_t *incoming) {
    memset(g, 0, sizeof(*g));
    g->a = g->b = -1;
    g->a_hdr_off = g->b_hdr_off = OFF_HEADER;
    char vs[4096];
    if (geteuid() != 0 || get_layout(&g->layout) || text_file("/proc/zte/verinfo/versionstates", vs, sizeof(vs)))
        goto fail;
    g->slot = active_slot_info_ex(vs, &g->cur_phy, &g->cur_hdr, &g->a_hdr_off, &g->b_hdr_off);
    g->a = open(g->layout.a->dev, O_RDONLY | O_NOFOLLOW);
    g->b = open(g->layout.b->dev, O_RDONLY | O_NOFOLLOW);
    if (g->a < 0 || g->b < 0 || mtd_geometry(g->a, SLOT_SIZE) || mtd_geometry(g->b, SLOT_SIZE) ||
        pread_full(g->a, g->ah, LEN_HEADER, g->a_hdr_off) || !stock_header_valid(g->ah) ||
        rd32(g->ah + 0x1f4) == UINT32_MAX || bad_blocks(g->b) ||
        digest_region(g->a, 0, SLOT_SIZE, NULL, g->a_sha) ||
        digest_region(g->b, 0, LEN_PREFIX, &g->prefix_crc, g->prefix_sha))
        goto fail;
    /* A's authenticated board identity anchors the model. Incoming must match exactly. */
    if (incoming && (!header_valid(incoming) || memcmp(g->ah + 0x6c, incoming + 0x6c, 12) ||
                     g->prefix_crc != rd32(incoming + 0x98) || g->slot != 1))
        goto fail;
    if (pread_full(g->b, g->bh, LEN_HEADER, g->b_hdr_off)) goto fail;
    return 0;
fail:
    close_gate(g);
    fprintf(stderr, "ABORT: unknown model, geometry, slot, Header, bad blocks or prefix mismatch\n");
    return -1;
}
static int protected_unchanged(Gate *g) {
    uint8_t a[32], p[32];
    return digest_region(g->a, 0, SLOT_SIZE, NULL, a) ||
           digest_region(g->b, 0, LEN_PREFIX, NULL, p) ||
           memcmp(a, g->a_sha, 32) || memcmp(p, g->prefix_sha, 32) ? -1 : 0;
}

static int writable_span(uint32_t off, uint32_t len) {
    if (!len || (off % EB_SIZE) != 0 || (len % EB_SIZE) != 0) return 0;
    uint64_t end = (uint64_t)off + len;
    return (off >= OFF_KERNEL && end <= OFF_KERNEL + LEN_KERNEL) ||
           (off >= OFF_ROOT && end <= OFF_ROOT + LEN_ROOT) ||
           (off == OFF_HEADER && len == LEN_HEADER);
}
static int prefix_block_span(uint32_t off, uint32_t len) {
    return len == EB_SIZE && (off % EB_SIZE) == 0 && (uint64_t)off + len <= LEN_PREFIX;
}
static int erase_span(int fd, uint32_t off, uint32_t len, const char *stage, int allow_prefix_blk) {
    if (allow_prefix_blk ? !prefix_block_span(off, len) : !writable_span(off, len)) return -1;
    uint32_t blocks = len / EB_SIZE;
    for (uint32_t i = 0; i < blocks; i++) {
        uint32_t p = off + i * EB_SIZE;
        struct erase_info_user e = {p, EB_SIZE};
        if (ioctl(fd, MEMERASE, &e)) return -1;
        if (stage && (i == blocks - 1 || (i % 16u) == 0)) emit_progress(stage, i + 1, blocks, "erasing");
    }
    return 0;
}
static int erase_region(int fd, uint32_t off, uint32_t len) { return erase_span(fd, off, len, NULL, 0); }
static int write_span(int fd, const uint8_t *p, uint32_t off, uint32_t len, const char *stage, int allow_prefix_blk) {
    if (allow_prefix_blk ? !prefix_block_span(off, len) : !writable_span(off, len)) return -1;
    uint32_t total = len, done = 0;
    uint32_t report_step = EB_SIZE * 4u;
    uint32_t next_report = report_step;
    while (len) {
        size_t chunk = len > EB_SIZE ? EB_SIZE : len;
        ssize_t n = pwrite(fd, p, chunk, (off_t)off);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) return -1;
        p += n; len -= (uint32_t)n; off += (uint32_t)n; done += (uint32_t)n;
        if (stage && (done >= next_report || len == 0)) {
            emit_progress(stage, done / EB_SIZE, total / EB_SIZE, "writing");
            while (next_report <= done) next_report += report_step;
        }
    }
    if (fsync(fd) != 0 && errno != EINVAL && errno != EBADF && errno != EROFS && errno != ENOTSUP) return -1;
    return 0;
}
static uint8_t *load_file(const char *path, uint32_t max, uint32_t *len) {
    if (!path) return NULL;
    int fd = open(path, O_RDONLY | O_NOFOLLOW);
    struct stat st;
    if (fd < 0) return NULL;
    if (fstat(fd, &st) || !S_ISREG(st.st_mode) || st.st_size <= 0 || (uint64_t)st.st_size > max) {
        close(fd);
        return NULL;
    }
    *len = (uint32_t)st.st_size;
    uint8_t *p = malloc(*len);
    if (p && pread_full(fd, p, *len, 0)) {
        free(p);
        p = NULL;
    }
    close(fd);
    return p;
}
static int ff_padding(const uint8_t *p, uint32_t len) {
    while (len--) if (*p++ != 0xff) return 0;
    return 1;
}
static int root_valid(const uint8_t *root, uint32_t len, const uint8_t *h) {
    uint32_t rlen = rd32(h + 0x40);
    return len >= 4u + ROOT_ENVELOPE && len <= LEN_ROOT && (len % EB_SIZE) == 0 &&
           rlen >= 4 && rlen <= len - ROOT_ENVELOPE && memcmp(root + ROOT_ENVELOPE, "hsqs", 4) == 0 &&
           crc32_update(0, root + ROOT_ENVELOPE, rlen) == rd32(h + 0x48) &&
           ff_padding(root + ROOT_ENVELOPE + rlen, len - ROOT_ENVELOPE - rlen);
}
static int kernel_crc_valid_ex(const uint8_t *k, uint32_t len, const uint8_t *h, int allow_encrypted) {
    static const uint8_t magic[16] = {0x33,0x33,0x33,0x33,0xcc,0xcc,0xcc,0xcc,0x88,0x88,0x88,0x88,0xdd,0xdd,0xdd,0xdd};
    uint32_t klen = rd32(h + 0x34);
    int plain_fit = (memcmp(k + 0x20, "\xd0\x0d\xfe\xed", 4) == 0);
    return len == LEN_KERNEL && klen >= 40 && klen <= 0x5fffe0u && rd32(h + 0x38) == HDR_KERNEL_OFF &&
           !memcmp(k, magic, 16) && (plain_fit || allow_encrypted) &&
           crc32_update(0, k + 0x20, klen) == rd32(h + 0x3c) &&
           ff_padding(k + 0x20 + klen, len - 0x20 - klen);
}
static int MAYBE_UNUSED kernel_crc_valid(const uint8_t *k, uint32_t len, const uint8_t *h) {
    return kernel_crc_valid_ex(k, len, h, 0);
}
static int existing_valid(Gate *g, const uint8_t *h, int root_too, int allow_encrypted) {
    uint32_t crc;
    uint8_t head[36];
    if (pread_full(g->b, head, sizeof(head), OFF_KERNEL)) return -1;
    if (!allow_encrypted && memcmp(head + 32, "\xd0\x0d\xfe\xed", 4) != 0) return -1;
    if (digest_region(g->b, OFF_KERNEL + 0x20, rd32(h + 0x34), &crc, NULL) || crc != rd32(h + 0x3c)) return -1;
    if (root_too && (digest_region(g->b, OFF_ROOT + ROOT_ENVELOPE, rd32(h + 0x40), &crc, NULL) || crc != rd32(h + 0x48)))
        return -1;
    return 0;
}
static int check_ff_flash(int fd, uint32_t off, uint32_t len) {
    uint8_t buf[8192];
    while (len) {
        size_t n = len > sizeof(buf) ? sizeof(buf) : len;
        if (pread_full(fd, buf, n, off) || !ff_padding(buf, (uint32_t)n)) return -1;
        off += (uint32_t)n; len -= (uint32_t)n;
    }
    return 0;
}
static int write_checked_span(int fd, const uint8_t *p, uint32_t off, uint32_t len, uint32_t erase_len,
                              const char *se, const char *sw, const char *sv, int allow_prefix_blk) {
    uint8_t expected[32], actual[32];
    Sha s;
    sha_init(&s);
    sha_update(&s, p, len);
    sha_final(&s, expected);
    if (erase_span(fd, off, erase_len, se, allow_prefix_blk) ||
        write_span(fd, p, off, len, sw, allow_prefix_blk) ||
        digest_region(fd, off, len, NULL, actual) ||
        memcmp(expected, actual, 32) != 0 ||
        (erase_len > len && check_ff_flash(fd, off + len, erase_len - len)))
        return -1;
    if (sv) emit_progress(sv, 1, 1, "verified");
    return 0;
}
static int write_checked(int fd, const uint8_t *p, uint32_t off, uint32_t len, uint32_t erase_len) {
    return write_checked_span(fd, p, off, len, erase_len, NULL, NULL, NULL, 0);
}
static int reset_plugin_partition(const Part *plugin) {
    int pfd = open(plugin->dev, O_RDWR | O_SYNC | O_NOFOLLOW);
    if (pfd < 0) return -1;
    if (mtd_geometry(pfd, PLUGIN_SIZE) || scan_bad_blocks(pfd, PLUGIN_SIZE, NULL) != 0) {
        close(pfd);
        return -1;
    }
    uint32_t blocks = PLUGIN_SIZE / EB_SIZE;
    for (uint32_t i = 0; i < blocks; i++) {
        struct erase_info_user e = {i * EB_SIZE, EB_SIZE};
        if (ioctl(pfd, MEMERASE, &e)) {
            close(pfd);
            return -1;
        }
        if (i == blocks - 1 || (i % 16u) == 0) emit_progress("plugin_erase", i + 1, blocks, "erasing");
    }
    int rc = check_ff_flash(pfd, 0, PLUGIN_SIZE);
    close(pfd);
    return rc;
}
static int commit_header(Gate *g, const uint8_t *orig) {
    uint8_t hdr[LEN_HEADER];
    memcpy(hdr, orig, sizeof(hdr));
    uint32_t a = rd32(g->ah + 0x1f4), b = rd32(hdr + 0x1f4);
    if (a == UINT32_MAX) return -1;
    if (b <= a) {
        wr32(hdr + 0x1f4, a + 1);
        wr32(hdr + 0x1fc, crc32_update(0, hdr, 0x1fc));
    }
    if (!header_valid(hdr) || protected_unchanged(g)) return -1;
    emit_progress("commit_header", 0, 1, "writing");
    if (write_checked(g->b, hdr, OFF_HEADER, LEN_HEADER, LEN_HEADER) || protected_unchanged(g)) {
        (void)erase_region(g->b, OFF_HEADER, LEN_HEADER);
        return -1;
    }
    emit_progress("commit_header", 1, 1, "verified");
    return 0;
}

static int cmd_flash(const char *kp, const char *rp, const char *hp, int mode,
                     int dry_run, int confirm_qualified, int allow_encrypted, int reset_plugin) {
    uint32_t hn = 0, kn = 0, rn = 0;
    int rc = 1;
    uint8_t *h = load_file(hp, LEN_HEADER, &hn), *k = NULL, *r = NULL;
    Gate g;
    memset(&g, 0, sizeof(g));
    g.a = g.b = -1;
    emit_progress("gate", 0, 1, "validating local files & safety gates");
    if (!h || hn != LEN_HEADER || !header_valid(h)) goto done;
    if (mode == 0) {
        k = load_file(kp, LEN_KERNEL, &kn);
        if (!k || !kernel_crc_valid_ex(k, kn, h, allow_encrypted)) goto done;
    }
    if (mode != 2) {
        r = load_file(rp, LEN_ROOT, &rn);
        if (!r || !root_valid(r, rn, h)) goto done;
    }
    if (open_gate(&g, h)) goto done;
    if (mode != 0 && existing_valid(&g, h, mode == 2, allow_encrypted)) goto done;
    emit_progress("gate", 1, 1, "all safety gates passed");
    printf("GATE_PASS: model=%.6s slot=A b_prefix=%08x off_header=0x%08x bad_blocks=0\n",
           g.ah + 0x72, g.prefix_crc, OFF_HEADER);
    fflush(stdout);
    if (dry_run) {
        printf("DRYRUN_OK: all files and 128MiB NAND gates verified; zero flash bytes modified.\n");
        fflush(stdout);
        rc = 0;
        goto done;
    }
    if (!PRODUCTION_QUALIFIED && !confirm_qualified) {
        fprintf(stderr, "ABORT: live write requires --confirm-qualified after operator review\n");
        goto done;
    }
    close(g.b);
    g.b = open(g.layout.b->dev, O_RDWR | O_SYNC | O_NOFOLLOW);
    if (g.b < 0 || mtd_geometry(g.b, SLOT_SIZE) || protected_unchanged(&g)) goto done;
    /* Header-last. Never write prefix, A, reserved gaps or separate Plugin (unless --reset-plugin). */
    emit_progress("invalidate_header", 0, 1, "erasing old B header");
    if (erase_region(g.b, OFF_HEADER, LEN_HEADER) || check_ff_flash(g.b, OFF_HEADER, LEN_HEADER)) {
        fprintf(stderr, "ABORT: failed to erase OFF_HEADER (%s)\n", strerror(errno));
        goto done;
    }
    if (g.b_hdr_off != OFF_HEADER && writable_span(g.b_hdr_off, LEN_HEADER)) {
        if (erase_region(g.b, g.b_hdr_off, LEN_HEADER) || check_ff_flash(g.b, g.b_hdr_off, LEN_HEADER)) {
            fprintf(stderr, "ABORT: failed to erase live b_hdr_off 0x%08x (%s)\n", g.b_hdr_off, strerror(errno));
            goto done;
        }
    }
    emit_progress("invalidate_header", 1, 1, "done");
    if (mode == 0 && write_checked_span(g.b, k, OFF_KERNEL, kn, LEN_KERNEL,
                                        "kernel_erase", "kernel_write", "kernel_verify", 0)) {
        fprintf(stderr, "ABORT: kernel write/verify failed (%s)\n", strerror(errno));
        goto rollback;
    }
    if (mode != 2 && write_checked_span(g.b, r, OFF_ROOT, rn, LEN_ROOT,
                                        "rootfs_erase", "rootfs_write", "rootfs_verify", 0)) {
        fprintf(stderr, "ABORT: rootfs write/verify failed (%s)\n", strerror(errno));
        goto rollback;
    }
    if (mode != 2 && reset_plugin && reset_plugin_partition(g.layout.plugin)) {
        fprintf(stderr, "ABORT: plugin reset failed (%s)\n", strerror(errno));
        goto rollback;
    }
    if (existing_valid(&g, h, 1, allow_encrypted)) {
        fprintf(stderr, "ABORT: post-write existing_valid failed\n");
        goto rollback;
    }
    if (protected_unchanged(&g)) {
        fprintf(stderr, "ABORT: protected regions drifted before commit\n");
        goto rollback;
    }
    if (commit_header(&g, h)) {
        fprintf(stderr, "ABORT: header commit failed (%s)\n", strerror(errno));
        goto rollback;
    }
    if (protected_unchanged(&g)) {
        fprintf(stderr, "ABORT: protected regions drifted after commit\n");
        goto rollback;
    }
    sync();
    printf("FLASH_COMPLETE: Header-last readback and protected SHA256 checks passed\n");
    fflush(stdout);
    rc = 0;
    goto done;
rollback:
    (void)erase_region(g.b, OFF_HEADER, LEN_HEADER);
    if (protected_unchanged(&g)) fprintf(stderr, "ABORT: protected A/prefix SHA256 changed\n");
done:
    if (rc) fprintf(stderr, "ABORT: no flash completed\n");
    close_gate(&g);
    free(h); free(k); free(r);
    return rc;
}

static int cmd_install_web_uboot(const char *prefix_path, int dry_run, int confirm_qualified) {
    uint32_t pn = 0;
    uint8_t *new_pfx = load_file(prefix_path, LEN_PREFIX, &pn);
    Gate g;
    memset(&g, 0, sizeof(g));
    g.a = g.b = -1;
    int rc = 1;
    emit_progress("gate", 0, 1, "checking Web U-Boot prefix & safety gates");
    if (!new_pfx || pn != LEN_PREFIX || !find_bytes(new_pfx, pn, (const uint8_t *)"SR71WEB1", 8)) {
        fprintf(stderr, "ABORT: Web U-Boot prefix must be 1.5 MiB with SR71WEB1 marker\n");
        goto done;
    }
    if (open_gate(&g, NULL)) goto done;
    int b_stock = stock_header_valid(g.bh);
    int b_custom = header_valid(g.bh);
    if (g.slot != 1 || (!b_stock && !b_custom) || memcmp(g.ah + 0x6c, g.bh + 0x6c, 12) != 0) {
        fprintf(stderr, "ABORT: must run on Stock A with valid matching B header\n");
        goto done;
    }
    uint32_t bh_crc = rd32(g.bh + 0x98);
    uint32_t ah_crc = rd32(g.ah + 0x98);
    uint32_t new_crc = crc32_update(0, new_pfx, LEN_PREFIX);
    if (new_crc != g.prefix_crc && new_crc != bh_crc && new_crc != ah_crc) {
        fprintf(stderr, "ABORT: Web U-Boot CRC32 %08x != live/header prefix CRC (live=%08x bh=%08x ah=%08x)\n",
                new_crc, g.prefix_crc, bh_crc, ah_crc);
        goto done;
    }
    uint8_t new_sha[32];
    Sha ns;
    sha_init(&ns);
    sha_update(&ns, new_pfx, LEN_PREFIX);
    sha_final(&ns, new_sha);
    int restore_cand_hdr = (g.b_hdr_off == OFF_HEADER && b_custom);
    uint8_t *old_pfx = malloc(LEN_PREFIX);
    if (!old_pfx || pread_full(g.b, old_pfx, LEN_PREFIX, 0)) {
        free(old_pfx);
        goto done;
    }
    int changed = 0;
    for (uint32_t blk = 0; blk < LEN_PREFIX; blk += EB_SIZE) {
        if (memcmp(old_pfx + blk, new_pfx + blk, EB_SIZE) != 0) changed++;
    }
    emit_progress("gate", 1, 1, "passed");
    printf("PASS: Web U-Boot gate OK (model=%.6s crc32=%08x changed_blocks=%d/12)\n",
           g.ah + 0x72, new_crc, changed);
    fflush(stdout);
    if (dry_run) {
        printf("DRYRUN_OK: Web U-Boot dry-run passed; zero flash bytes modified.\n");
        fflush(stdout);
        free(old_pfx);
        rc = 0;
        goto done;
    }
    if (!PRODUCTION_QUALIFIED && !confirm_qualified) {
        fprintf(stderr, "ABORT: live Web U-Boot install requires --confirm-qualified\n");
        free(old_pfx);
        goto done;
    }
    close(g.b);
    g.b = open(g.layout.b->dev, O_RDWR | O_SYNC | O_NOFOLLOW);
    if (g.b < 0 || mtd_geometry(g.b, SLOT_SIZE)) {
        free(old_pfx);
        goto done;
    }
    emit_progress("invalidate_header", 0, 1, restore_cand_hdr ? "erasing" : "skipped");
    if (restore_cand_hdr && erase_region(g.b, OFF_HEADER, LEN_HEADER)) {
        fprintf(stderr, "ABORT: failed to erase OFF_HEADER before Web U-Boot update (%s)\n", strerror(errno));
        free(old_pfx);
        goto done;
    }
    emit_progress("invalidate_header", 1, 1, "done");
    int done_blks = 0;
    for (uint32_t blk = 0; blk < LEN_PREFIX; blk += EB_SIZE) {
        if (memcmp(old_pfx + blk, new_pfx + blk, EB_SIZE) == 0) continue;
        emit_progress("uboot_write", (uint32_t)done_blks, (uint32_t)(changed ? changed : 1), "writing");
        if (write_checked_span(g.b, new_pfx + blk, blk, EB_SIZE, EB_SIZE, NULL, NULL, NULL, 1)) {
            fprintf(stderr, "ABORT: Web U-Boot block 0x%06x write/verify failed (%s)\n", blk, strerror(errno));
            free(old_pfx);
            goto done;
        }
        done_blks++;
    }
    free(old_pfx);
    emit_progress("uboot_write", (uint32_t)(changed ? changed : 1), (uint32_t)(changed ? changed : 1), "done");
    uint32_t rd_crc = 0;
    uint8_t rd_sha[32], a_chk[32];
    if (digest_region(g.b, 0, LEN_PREFIX, &rd_crc, rd_sha) || rd_crc != new_crc ||
        memcmp(rd_sha, new_sha, 32) != 0 ||
        digest_region(g.a, 0, SLOT_SIZE, NULL, a_chk) || memcmp(a_chk, g.a_sha, 32) != 0) {
        fprintf(stderr, "ABORT: Web U-Boot full prefix/Slot-A verify failed (rd_crc=%08x want=%08x)\n",
                rd_crc, new_crc);
        goto done;
    }
    emit_progress("uboot_verify", 1, 1, "verified");
    memcpy(g.prefix_sha, rd_sha, 32);
    g.prefix_crc = rd_crc;
    if (restore_cand_hdr && (write_checked(g.b, g.bh, OFF_HEADER, LEN_HEADER, LEN_HEADER) || protected_unchanged(&g))) {
        fprintf(stderr, "ABORT: failed to restore candidate B header after Web U-Boot update\n");
        goto done;
    }
    sync();
    printf("DONE: Web U-Boot installed! Power off, hold Reset, power on -> http://192.168.5.1/\n");
    fflush(stdout);
    rc = 0;
done:
    if (rc) fprintf(stderr, "ABORT: Web U-Boot install did not complete\n");
    close_gate(&g);
    free(new_pfx);
    return rc;
}

static void print_sha(const uint8_t *p) {
    for (unsigned i = 0; i < 32; i++) printf("%02x", p[i]);
}
static void trim_crlf(char *s) { s[strcspn(s, "\r\n")] = '\0'; }

static int cmd_probe(void) {
    Layout l;
    char reason[256] = {0};
    if (geteuid() != 0) {
        fprintf(stderr, "ABORT: root (UID 0) required for MTD probe\n");
        return 1;
    }
    if (get_layout_reason(&l, reason, sizeof(reason))) {
        fprintf(stderr, "ABORT: unsupported 128MiB MTD layout: %s\n",
                reason[0] ? reason : "unknown layout error");
        return 1;
    }
    char vs[4096] = {0}, softver[128] = {0}, hardver[128] = {0};
    int has_vs = (text_file("/proc/zte/verinfo/versionstates", vs, sizeof(vs)) == 0);
    if (text_file("/proc/zte/verinfo/softVersion", softver, sizeof(softver)) == 0) trim_crlf(softver);
    if (text_file("/proc/zte/verinfo/hardVersion", hardver, sizeof(hardver)) == 0) trim_crlf(hardver);
    uint32_t cur_phy = 0, cur_hdr = 0, a_hdr_off = OFF_HEADER, b_hdr_off = OFF_HEADER;
    int slot = has_vs ? active_slot_info_ex(vs, &cur_phy, &cur_hdr, &a_hdr_off, &b_hdr_off) : 0;

    int fda = open(l.a->dev, O_RDONLY | O_NOFOLLOW);
    int fdb = open(l.b->dev, O_RDONLY | O_NOFOLLOW);
    if (fda < 0 || fdb < 0) {
        if (fda >= 0) close(fda);
        if (fdb >= 0) close(fdb);
        return 1;
    }
    int geom_ok = (mtd_geometry(fda, SLOT_SIZE) == 0 && mtd_geometry(fdb, SLOT_SIZE) == 0);
    uint32_t first_bad = 0;
    int bad = geom_ok ? scan_bad_blocks(fdb, SLOT_SIZE, &first_bad) : -1;
    uint8_t ah[LEN_HEADER], bh[LEN_HEADER], khead[36];
    uint32_t prefix_crc = 0;
    uint8_t a_sha[32] = {0}, prefix_sha[32] = {0};
    int a_ok = (pread_full(fda, ah, LEN_HEADER, a_hdr_off) == 0 && stock_header_valid(ah));
    int b_ok = (pread_full(fdb, bh, LEN_HEADER, b_hdr_off) == 0 && (stock_header_valid(bh) || header_valid(bh)));
    int a_enc = 0;
    if (pread_full(fda, khead, sizeof(khead), OFF_KERNEL) == 0 &&
        memcmp(khead + 0x20, "\xd0\x0d\xfe\xed", 4) != 0)
        a_enc = 1;
    if (digest_region(fda, 0, SLOT_SIZE, NULL, a_sha) ||
        digest_region(fdb, 0, LEN_PREFIX, &prefix_crc, prefix_sha)) {
        close(fda); close(fdb);
        return 1;
    }
    close(fda); close(fdb);

    int tmp_free = get_dir_free_mib("/tmp");
    int var_free = get_dir_free_mib("/var");
    int dpi_free = get_dir_free_mib("/DPITMP");
    const char *best_dir = "/tmp";
    int best_free = tmp_free;
    if (var_free > best_free) { best_dir = "/var"; best_free = var_free; }
    if (dpi_free > best_free && best_free < 55) { best_dir = "/DPITMP"; best_free = dpi_free; }

    printf("{\"profile_id\":\"%.6s\",\"profile_label\":\"%.6s\","
           "\"soft_version\":\"%s\",\"hard_version\":\"%s\","
           "\"active_slot\":\"%s\",\"cur_phy\":\"0x%08x\",\"cur_hdr\":\"0x%08x\","
           "\"tags_dev\":\"%s\",\"wifi_dev\":\"%s\","
           "\"kernel1_dev\":\"%s\",\"kernel2_dev\":\"%s\",\"plugin_dev\":\"%s\","
           "\"off_header\":\"0x%08x\",\"b_off_header\":\"0x%08x\","
           "\"a_koff\":\"0x%08x\",\"a_klen\":\"0x%08x\",\"a_roff\":\"0x%08x\",\"a_rlen\":\"0x%08x\","
           "\"geometry_ok\":%s,\"bad_blocks\":%d,\"first_bad_off\":\"0x%08x\","
           "\"b_prefix_crc32\":\"%08x\",\"a_hdr_prefix_crc32\":\"%08x\",\"b_hdr_prefix_crc32\":\"%08x\","
           "\"a_header_valid\":%s,\"a_serial\":%u,"
           "\"b_header_valid\":%s,\"b_serial\":%u,\"a_kernel_encrypted\":%s,"
           "\"tmp_free_mib\":%d,\"var_free_mib\":%d,\"best_work_dir\":\"%s\",\"best_work_free_mib\":%d,"
           "\"production_qualified\":false,\"a_sha256\":\"",
           a_ok ? (const char *)(ah + 0x72) : "UNKNWN",
           a_ok ? (const char *)(ah + 0x72) : "UNKNWN",
           softver, hardver,
           slot == 1 ? "A" : slot == 2 ? "B" : "unknown", cur_phy, cur_hdr,
           l.tags ? l.tags->dev : "", l.wifi ? l.wifi->dev : "",
           l.a->dev, l.b->dev, l.plugin->dev, a_hdr_off, b_hdr_off,
           a_ok ? rd32(ah + 0x38) : 0u, a_ok ? rd32(ah + 0x34) : 0u,
           a_ok ? rd32(ah + 0x44) : 0u, a_ok ? rd32(ah + 0x40) : 0u,
           geom_ok ? "true" : "false", bad, first_bad,
           prefix_crc, a_ok ? rd32(ah + 0x98) : 0u, b_ok ? rd32(bh + 0x98) : 0u,
           a_ok ? "true" : "false", a_ok ? rd32(ah + 0x1f4) : 0u,
           b_ok ? "true" : "false", b_ok ? rd32(bh + 0x1f4) : 0u,
           a_enc ? "true" : "false",
           tmp_free, var_free, best_dir, best_free);
    print_sha(a_sha);
    printf("\",\"b_prefix_sha256\":\"");
    print_sha(prefix_sha);
    printf("\"}\n");
    return 0;
}

static int cmd_dump(const char *path, uint32_t off, uint32_t len) {
    int fd = open(path, O_RDONLY | O_NOFOLLOW);
    if (fd < 0) return 1;
    uint8_t buf[8192];
    int unlimited = (len == 0);
    while (unlimited || len) {
        size_t want = sizeof(buf);
        if (!unlimited && len < want) want = len;
        ssize_t got = pread(fd, buf, want, (off_t)off);
        if (got < 0 && errno == EINTR) continue;
        if (got < 0 || (got == 0 && !unlimited)) { close(fd); return 1; }
        if (got == 0) break;
        size_t sent = 0;
        while (sent < (size_t)got) {
            ssize_t n = write(STDOUT_FILENO, buf + sent, (size_t)got - sent);
            if (n < 0 && errno == EINTR) continue;
            if (n <= 0) { close(fd); return 1; }
            sent += (size_t)n;
        }
        off += (uint32_t)got;
        if (!unlimited) len -= (uint32_t)got;
    }
    close(fd);
    return 0;
}

static int parse_num(const char *p, uint32_t *out) {
    char *end;
    errno = 0;
    unsigned long x = strtoul(p, &end, 0);
    if (!*p || *end || errno || x > UINT32_MAX || *p == '-') return -1;
    *out = (uint32_t)x;
    return 0;
}

int main(int argc, char **argv) {
    if (argc == 2 && strcmp(argv[1], "probe") == 0) return cmd_probe();
    if (argc >= 3 && argc <= 5 && strcmp(argv[1], "dump") == 0) {
        uint32_t off = 0, len = 0;
        if ((argc > 3 && parse_num(argv[3], &off)) ||
            (argc > 4 && parse_num(argv[4], &len)) ||
            (uint64_t)off + len > UINT32_MAX)
            return 1;
        return cmd_dump(argv[2], off, len);
    }
    if (argc >= 2 && (!strcmp(argv[1], "flash") || !strcmp(argv[1], "activate-header"))) {
        const char *k = NULL, *r = NULL, *h = NULL;
        int dry = 0, confirm = 0, allow_enc = 0, reset_plugin = 0;
        int mode = !strcmp(argv[1], "activate-header") ? 2 : 0;
        for (int i = 2; i < argc; i++) {
            if (!strcmp(argv[i], "--kernel") && i + 1 < argc && !k) k = argv[++i];
            else if (!strcmp(argv[i], "--root") && i + 1 < argc && !r) r = argv[++i];
            else if (!strcmp(argv[i], "--header") && i + 1 < argc && !h) h = argv[++i];
            else if (!strcmp(argv[i], "--skip-kernel") && mode == 0) mode = 1;
            else if (!strcmp(argv[i], "--allow-encrypted") && !allow_enc) allow_enc = 1;
            else if (!strcmp(argv[i], "--reset-plugin") && !reset_plugin) reset_plugin = 1;
            else if (!strcmp(argv[i], "--dry-run") && !dry) dry = 1;
            else if (!strcmp(argv[i], "--confirm-qualified") && !confirm) confirm = 1;
            else {
                fprintf(stderr, "ABORT: unknown/duplicate option\n");
                return 1;
            }
        }
        if (!h || (mode == 0 && !k) || (mode != 2 && !r) || (mode != 0 && k) || (mode == 2 && r)) return 1;
        return cmd_flash(k, r, h, mode, dry, confirm, allow_enc, reset_plugin);
    }
    if (argc >= 2 && !strcmp(argv[1], "install-web-uboot")) {
        const char *pfx = NULL;
        int dry = 0, confirm = 0;
        for (int i = 2; i < argc; i++) {
            if (!strcmp(argv[i], "--prefix") && i + 1 < argc && !pfx) pfx = argv[++i];
            else if (!strcmp(argv[i], "--dry-run") && !dry) dry = 1;
            else if (!strcmp(argv[i], "--confirm-qualified") && !confirm) confirm = 1;
            else {
                fprintf(stderr, "ABORT: unknown/duplicate option\n");
                return 1;
            }
        }
        if (!pfx) return 1;
        return cmd_install_web_uboot(pfx, dry, confirm);
    }
    fprintf(stderr, "Usage: %s probe|dump|flash|activate-header|install-web-uboot\n", argv[0]);
    return 1;
}
