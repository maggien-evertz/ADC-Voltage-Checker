/*
 * adc_reader.c - fast sample reader for the ISO ADC 7 (AMC131M03) on a Raspberry Pi.
 *
 * Python resets and configures the ADC first (pqmon/hardware.py), then starts
 * this program, which only reads samples. It is compiled automatically by
 * pqmon/sources.py the first time it is needed (gcc -O2).
 *
 * program polls: it reads a frame, and when STATUS word says CH0 and CH1 have new data it outputs a sample. 
 * After asample it sleeps for part of the sample period so it doesn't spin the CPU.
 *
 * Usage:  adc_reader <spidev path> <spi clock hz> <expected sample rate hz>
 * Output: 16-byte little-endian records on stdout:
 *         int32 ch0, int32 ch1, int32 ch2, uint16 status, uint16 missed
 *         ("missed" = estimated samples lost before this one, from timing)
 * Errors go to stderr; the exit code says what failed.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <linux/spi/spidev.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <time.h>
#include <unistd.h>

#define FRAME_BYTES 15
#define BATCH 64
#define STATUS_SEC_FAIL (1u << 6)
#define STATUS_READY_CH0_CH1 0x3u

typedef struct __attribute__((packed)) {
    int32_t ch[3];
    uint16_t status;
    uint16_t missed;
} record_t;

static volatile sig_atomic_t stop_flag = 0;
static void on_signal(int sig) { (void)sig; stop_flag = 1; }

static int32_t signed24(const uint8_t *p) {
    int32_t value = ((int32_t)p[0] << 16) | ((int32_t)p[1] << 8) | p[2];
    return (value & 0x800000) ? value - 0x1000000 : value;
}

static double now_s(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return ts.tv_sec + ts.tv_nsec * 1e-9;
}

static int write_all(const void *buf, size_t len) {
    const uint8_t *p = buf;
    while (len) {
        ssize_t written = write(STDOUT_FILENO, p, len);
        if (written < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        p += written;
        len -= (size_t)written;
    }
    return 0;
}

int main(int argc, char **argv) {
    if (argc < 4) {
        fprintf(stderr, "usage: %s <spidev> <spi_hz> <rate_hz>\n", argv[0]);
        return 2;
    }
    const char *device = argv[1];
    uint32_t speed = (uint32_t)strtoul(argv[2], NULL, 10);
    double rate = atof(argv[3]);
    if (speed < 100000 || rate < 10) {
        fprintf(stderr, "bad arguments\n");
        return 2;
    }

    signal(SIGTERM, on_signal);
    signal(SIGINT, on_signal);
    signal(SIGPIPE, on_signal);

    int fd = open(device, O_RDWR);
    if (fd < 0) {
        fprintf(stderr, "open %s: %s\n", device, strerror(errno));
        return 3;
    }
    uint8_t mode = SPI_MODE_1, bits = 8;
    if (ioctl(fd, SPI_IOC_WR_MODE, &mode) < 0 || ioctl(fd, SPI_IOC_WR_BITS_PER_WORD, &bits) < 0 ||
        ioctl(fd, SPI_IOC_WR_MAX_SPEED_HZ, &speed) < 0) {
        fprintf(stderr, "SPI setup: %s\n", strerror(errno));
        return 3;
    }

    uint8_t tx[FRAME_BYTES] = {0}, rx[FRAME_BYTES];
    struct spi_ioc_transfer transfer;
    memset(&transfer, 0, sizeof transfer);
    transfer.tx_buf = (uintptr_t)tx;
    transfer.rx_buf = (uintptr_t)rx;
    transfer.len = FRAME_BYTES;
    transfer.speed_hz = speed;
    transfer.bits_per_word = 8;

    const double period = 1.0 / rate;
    /* Sleep ~30% of a period after each sample, then poll; leaves margin for
       the sleep overshooting and for the frame transfer itself. */
    struct timespec nap = {0, (long)(period * 0.30 * 1e9)};
    record_t batch[BATCH];
    int count = 0;
    long bad_status = 0;
    double last_sample = 0.0, last_flush = now_s();

    while (!stop_flag) {
        if (ioctl(fd, SPI_IOC_MESSAGE(1), &transfer) < 0) {
            if (errno == EINTR) continue;
            fprintf(stderr, "SPI transfer: %s\n", strerror(errno));
            return 4;
        }
        uint16_t status = (uint16_t)((rx[0] << 8) | rx[1]);
        if (((status >> 8) & 0x3u) != 0x1u) {
            if (++bad_status > 2000) {
                fprintf(stderr, "Unexpected STATUS 0x%04X; check SPI wiring or lower the SPI clock\n", status);
                return 5;
            }
            continue;
        }
        bad_status = 0;
        if (status & STATUS_SEC_FAIL) {
            fprintf(stderr, "ADC reported SEC_FAIL (STATUS 0x%04X)\n", status);
            return 6;
        }
        if ((status & STATUS_READY_CH0_CH1) != STATUS_READY_CH0_CH1) continue;

        double t = now_s();
        uint16_t missed = 0;
        if (last_sample > 0.0) {
            double gap = (t - last_sample) / period;      /* 1.0 = on time */
            if (gap > 1.5) {
                double lost = gap - 0.5;                  /* round(gap) - 1 */
                missed = (uint16_t)(lost > 65535.0 ? 65535 : (int)lost);
            }
        }
        last_sample = t;

        record_t *rec = &batch[count++];
        rec->ch[0] = signed24(rx + 3);
        rec->ch[1] = signed24(rx + 6);
        rec->ch[2] = signed24(rx + 9);
        rec->status = status;
        rec->missed = missed;
        if (count == BATCH || t - last_flush > 0.01) {
            if (write_all(batch, (size_t)count * sizeof(record_t)) < 0) break;   /* Python went away */
            count = 0;
            last_flush = t;
        }
        nanosleep(&nap, NULL);
    }
    if (count) write_all(batch, (size_t)count * sizeof(record_t));
    close(fd);
    return 0;
}
