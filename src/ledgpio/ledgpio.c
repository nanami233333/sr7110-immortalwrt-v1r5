/* SPDX-License-Identifier: GPL-2.0-only
 * SR7110 / SR7115 front status dual-color LED controller:
 *   RED   = GPIO27 (gpio1 / 10d10040.gpio offset 11), active-low -> sr7110:red
 *   WHITE = GPIO17 (gpio1 / 10d10040.gpio offset 1),  active-low -> sr7110:white
 *
 * Supports two backends seamlessly:
 *   1) Kernel leds-gpio sysfs (/sys/class/leds/sr7110:white & sr7110:red),
 *      which owns the GPIO lines when booted with sr7110.dts.
 *   2) Direct Linux GPIO v2 character device (/dev/gpiochip1 offsets 11 & 1)
 *      when leds-gpio does not own the lines, restoring baseline on exit.
 */
#define _POSIX_C_SOURCE 200809L
#include <linux/gpio.h>
#include <sys/ioctl.h>
#include <fcntl.h>
#include <unistd.h>
#include <signal.h>
#include <stdio.h>
#include <string.h>
#include <stdlib.h>
#include <time.h>
#include <errno.h>

#define LED_WHITE_DIR "/sys/class/leds/sr7110:white"
#define LED_RED_DIR   "/sys/class/leds/sr7110:red"

static volatile sig_atomic_t stopped;
static void stop(int sig) { (void)sig; stopped = 1; }

static int readtext(const char *path, char *buf, size_t cap)
{
    int fd = open(path, O_RDONLY | O_CLOEXEC);
    if (fd < 0)
        return -1;
    ssize_t n = read(fd, buf, cap - 1);
    close(fd);
    if (n < 0)
        return -1;
    buf[n] = 0;
    while (n > 0 && (buf[n - 1] == '\n' || buf[n - 1] == '\r'))
        buf[--n] = 0;
    return 0;
}

static int writetext(const char *path, const char *val)
{
    int fd = open(path, O_WRONLY | O_CLOEXEC);
    if (fd < 0)
        return -1;
    size_t len = strlen(val);
    ssize_t n = write(fd, val, len);
    close(fd);
    return (n == (ssize_t)len) ? 0 : -1;
}

static unsigned long long bits(const char *state, unsigned long tick)
{
    if (!strcmp(state, "white"))
        return 2;
    if (!strcmp(state, "red"))
        return 1;
    if (!strcmp(state, "boot"))
        return (tick % 2) ? 0 : 1;
    if (!strcmp(state, "pairing"))
        return (tick % 2) ? 0 : 2;
    return 0;
}

static int run_sysfs_leds(const char *state_path)
{
    char state[32] = "off", prior[32] = "";
    char w_max[16] = "1", r_max[16] = "1";

    if (readtext(LED_WHITE_DIR "/max_brightness", w_max, sizeof(w_max)) || !w_max[0])
        strcpy(w_max, "1");
    if (readtext(LED_RED_DIR "/max_brightness", r_max, sizeof(r_max)) || !r_max[0])
        strcpy(r_max, "1");

    (void)writetext(LED_WHITE_DIR "/trigger", "none");
    (void)writetext(LED_RED_DIR "/trigger", "none");

    signal(SIGTERM, stop);
    signal(SIGINT, stop);
    signal(SIGHUP, stop);

    unsigned long tick = 0;
    int rc = 0;
    while (!stopped) {
        if (readtext(state_path, state, sizeof(state)))
            strcpy(state, "off");
        unsigned long long b = bits(state, tick++);
        const char *r_val = (b & 1ULL) ? r_max : "0";
        const char *w_val = (b & 2ULL) ? w_max : "0";
        if (writetext(LED_RED_DIR "/brightness", r_val) ||
            writetext(LED_WHITE_DIR "/brightness", w_val)) {
            perror("sysfs brightness write");
            rc = 10;
            break;
        }
        if (strcmp(state, prior)) {
            printf("STATE %s backend=leds-gpio logical=%llu\n", state, b);
            fflush(stdout);
            snprintf(prior, sizeof(prior), "%s", state);
        }
        struct timespec delay = {.tv_sec = 0, .tv_nsec = 500000000};
        while (nanosleep(&delay, &delay) && errno == EINTR && !stopped) {
        }
    }

    (void)writetext(LED_RED_DIR "/brightness", "0");
    (void)writetext(LED_WHITE_DIR "/brightness", w_max);
    return rc;
}

int main(int argc, char **argv)
{
    if (argc != 2 || argv[1][0] != '/') {
        fprintf(stderr, "usage: sr7110-ledgpio /absolute/state-file\n");
        return 2;
    }

    char model[128], state[32] = "off", prior[32] = "";
    if (readtext("/proc/device-tree/model", model, sizeof(model)) ||
        (strcmp(model, "ZTE SR7110") && strcmp(model, "ZTE SR7115"))) {
        fprintf(stderr, "wrong board model: %s (expected ZTE SR7110 or ZTE SR7115)\n", model);
        return 3;
    }

    if (access(LED_WHITE_DIR "/brightness", W_OK) == 0 &&
        access(LED_RED_DIR "/brightness", W_OK) == 0) {
        return run_sysfs_leds(argv[1]);
    }

    int chip = open("/dev/gpiochip1", O_RDONLY | O_CLOEXEC);
    if (chip < 0) {
        perror("open chip");
        return 4;
    }
    struct gpiochip_info ci = {0};
    if (ioctl(chip, GPIO_GET_CHIPINFO_IOCTL, &ci) ||
        strcmp(ci.label, "10d10040.gpio") || ci.lines != 16) {
        fprintf(stderr, "unqualified GPIO bank\n");
        close(chip);
        return 5;
    }

    struct gpio_v2_line_info info[2];
    memset(info, 0, sizeof(info));
    const unsigned offsets[2] = {11, 1};
    for (unsigned i = 0; i < 2; i++) {
        info[i].offset = offsets[i];
        if (ioctl(chip, GPIO_V2_GET_LINEINFO_IOCTL, &info[i]) ||
            (info[i].flags & GPIO_V2_LINE_FLAG_USED)) {
            fprintf(stderr, "verified LED line %u is already owned\n", offsets[i]);
            close(chip);
            return 6;
        }
    }

    struct gpio_v2_line_request req = {0};
    req.offsets[0] = offsets[0];
    req.offsets[1] = offsets[1];
    req.num_lines = 2;
    snprintf(req.consumer, sizeof(req.consumer), "sr7110-oem-status-led");
    if (ioctl(chip, GPIO_V2_GET_LINE_IOCTL, &req)) {
        perror("request ASIS");
        close(chip);
        return 7;
    }
    close(chip);

    struct gpio_v2_line_values base = {.mask = 3};
    if (ioctl(req.fd, GPIO_V2_LINE_GET_VALUES_IOCTL, &base)) {
        perror("baseline values");
        close(req.fd);
        return 8;
    }
    printf("BASELINE red_offset=11 flags=%llu white_offset=1 flags=%llu physical_values=%llu\n",
           (unsigned long long)info[0].flags,
           (unsigned long long)info[1].flags,
           (unsigned long long)base.bits);
    fflush(stdout);

    struct gpio_v2_line_config cfg = {0};
    cfg.flags = GPIO_V2_LINE_FLAG_OUTPUT | GPIO_V2_LINE_FLAG_ACTIVE_LOW;
    cfg.num_attrs = 1;
    cfg.attrs[0].attr.id = GPIO_V2_LINE_ATTR_ID_OUTPUT_VALUES;
    cfg.attrs[0].mask = 3;
    cfg.attrs[0].attr.values = 0;
    if (ioctl(req.fd, GPIO_V2_LINE_SET_CONFIG_IOCTL, &cfg)) {
        perror("output config");
        close(req.fd);
        return 9;
    }

    signal(SIGTERM, stop);
    signal(SIGINT, stop);
    signal(SIGHUP, stop);
    unsigned long tick = 0;
    int rc = 0;
    while (!stopped) {
        if (readtext(argv[1], state, sizeof(state)))
            strcpy(state, "off");
        struct gpio_v2_line_values v = {.mask = 3, .bits = bits(state, tick++)};
        if (ioctl(req.fd, GPIO_V2_LINE_SET_VALUES_IOCTL, &v)) {
            perror("set values");
            rc = 10;
            break;
        }
        struct gpio_v2_line_values observed = {.mask = 3};
        if (ioctl(req.fd, GPIO_V2_LINE_GET_VALUES_IOCTL, &observed) || observed.bits != v.bits) {
            fprintf(stderr, "GPIO readback mismatch\n");
            rc = 11;
            break;
        }
        if (strcmp(state, prior)) {
            printf("STATE %s logical=%llu readback=%llu\n",
                   state,
                   (unsigned long long)v.bits,
                   (unsigned long long)observed.bits);
            fflush(stdout);
            snprintf(prior, sizeof(prior), "%s", state);
        }
        struct timespec delay = {.tv_sec = 0, .tv_nsec = 500000000};
        while (nanosleep(&delay, &delay) && errno == EINTR && !stopped) {
        }
    }

    memset(&cfg, 0, sizeof(cfg));
    cfg.num_attrs = 3;
    for (unsigned i = 0; i < 2; i++) {
        cfg.attrs[i].attr.id = GPIO_V2_LINE_ATTR_ID_FLAGS;
        cfg.attrs[i].attr.flags = (info[i].flags & GPIO_V2_LINE_FLAG_OUTPUT)
                                      ? GPIO_V2_LINE_FLAG_OUTPUT
                                      : GPIO_V2_LINE_FLAG_INPUT;
        cfg.attrs[i].mask = 1ULL << i;
    }
    cfg.attrs[2].attr.id = GPIO_V2_LINE_ATTR_ID_OUTPUT_VALUES;
    cfg.attrs[2].mask = 3;
    cfg.attrs[2].attr.values = base.bits;
    if (ioctl(req.fd, GPIO_V2_LINE_SET_CONFIG_IOCTL, &cfg)) {
        perror("restore config");
        rc = 12;
    } else {
        printf("RESTORED physical_values=%llu\n", (unsigned long long)base.bits);
        fflush(stdout);
    }
    close(req.fd);
    return rc;
}
