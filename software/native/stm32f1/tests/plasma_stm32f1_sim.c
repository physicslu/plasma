/* SPDX-License-Identifier: GPL-2.0-or-later
 * Host-only model of one Site: the register window of the ABI-v5 SWD IP, an
 * ADIv5 SW-DP with its AHB-AP, and an STM32F103 Flash. It stands in for the
 * Site owner at link time, so plasma_stm32f1.c and the real C FIFO core run
 * unchanged. A PASS here is not Z2, FPGA or DUT evidence.
 *
 * After a WAIT or a FAULT the IP sends the data clocks (issue 2039). With the
 * fault "old-ip" it does not, and the port takes the next 33 clocks as data
 * (issue 2031, seen with a logic analyzer): the next request is lost, and the
 * IP refuses everything until a line reset and a read of DPIDR.
 *
 * A half-word that arrives while the Flash is busy waits on the bus, but the
 * real chip can lose it without an error bit (issue 2031, seen with a logic
 * analyzer): fault "lose-busy=N" loses the N-th one that has to wait. The trace
 * says "early" for every half-word that is accepted before the program has taken
 * the answer "not busy, no error" for the change before it.
 *
 * "gap" is the time in us since the half-word accepted before.
 *
 * PLASMA_SIM_FLASH   file with the real Flash (its size is the chip's size)
 * PLASMA_SIM_FAULT   comma-separated faults, see fault() calls below
 * PLASMA_SIM_TRACE   file that gets one line per change of the Flash and reset
 */
#define _GNU_SOURCE
#include "plasma_swd_fifo_core.h"
#include "plasma_swd_openocd5088_binding.h"
#include "plasma_swd_openocd5088_ps_owner.h"

#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

#define FLASH 0x08000000u
#define TRANSFER_CLOCKS 46.0 /* without the idle clocks */
#define DATA_CLOCKS 33u
#define PROGRAM_US 70.0 /* data sheet maximum; 52.5 is typical */
#define ERASE_US 20000.0

static struct plasma_swd_fifo fifo;
static uint8_t *flash;
static uint32_t flash_size;
static FILE *trace;
static double t_us; /* target time, advanced by every transfer */

/* fault("name") or fault("name=N") with the value in *n */
static bool fault(const char *name, long *n)
{
    const char *all = getenv("PLASMA_SIM_FAULT");
    const size_t len = strlen(name);
    for (; all && *all; all = strchr(all, ',') ? strchr(all, ',') + 1 : NULL)
        if (!strncmp(all, name, len) && (!all[len] || all[len] == ',' || all[len] == '=')) {
            if (n && all[len] == '=')
                *n = strtol(all + len + 1, NULL, 0);
            return true;
        }
    return false;
}

/* The program sleeps and looks at the clock in target time, not in real time. */
int clock_gettime(clockid_t id, struct timespec *t)
{
    (void)id;
    t->tv_sec = (time_t)(t_us / 1e6);
    t->tv_nsec = (long)((t_us - (double)t->tv_sec * 1e6) * 1e3);
    return 0;
}

int nanosleep(const struct timespec *t, struct timespec *rest)
{
    (void)rest;
    t_us += (double)t->tv_sec * 1e6 + (double)t->tv_nsec / 1e3;
    return 0;
}

static void note(const char *what, uint32_t a, uint32_t b)
{
    if (trace)
        fprintf(trace, "%s 0x%08x 0x%x\n", what, a, b), fflush(trace);
}

/* --- STM32F103 ------------------------------------------------------------ */
static uint32_t cr = 0x80, sr, ar, keys, dhcsr, demcr, dbg_cr;
static double flash_busy, bus_busy, reset_until = -1;
static long programmed, waited;
static bool posted_ready; /* the posted AP result says: not busy, no error */
static bool seen_ready;   /* the program has taken such an answer */
static unsigned changes;  /* an answer from before the last change does not count */

/* One line for each wait: how often FLASH_SR said "busy", and for how long. */
static double busy_from, busy_last;
static uint32_t busy_reads;

static void busy_read(bool busy)
{
    if (busy) {
        busy_from = busy_reads++ ? busy_from : t_us;
        busy_last = t_us;
    } else if (busy_reads) {
        note("busy", busy_reads, (uint32_t)(busy_last - busy_from));
        busy_reads = 0;
    }
}

static void core_reset(void)
{
    cr = 0x80, sr = 0, keys = 0;
    dhcsr |= 1u << 25;
    if (!fault("no-halt", NULL) && (dhcsr & 1u) && (demcr & 1u))
        dhcsr |= (1u << 17) | 2u;
    else
        dhcsr &= ~((1u << 17) | 2u);
    reset_until = t_us + 200;
    note("reset", demcr, 0);
}

static bool bus_read(uint32_t a, uint32_t *v)
{
    long n = 0;
    if (a >= FLASH && a < FLASH + flash_size) {
        if (fault("rdp", NULL))
            return false;
        memcpy(v, flash + (a - FLASH), 4);
        n = -1;
        if (fault("bad-read", &n) && (long)(a - FLASH) == (n & ~3L))
            *v ^= 1u << (8 * (n & 3));
        return true;
    }
    switch (a) {
    case 0xE0042000: n = 0x20036410; fault("id", &n); *v = (uint32_t)n; return true;
    case 0x1FFFF7E0: n = flash_size / 1024; fault("kib", &n); *v = 0xFFFF0000u | (uint32_t)n; return true;
    case 0x4002200C:
        *v = sr | (t_us < flash_busy ? 1u : 0);
        busy_read(*v & 1u);
        return true;
    case 0x40022010: *v = cr; return true;
    case 0x4002201C: *v = 0x03FFFFFCu | (fault("rdp", NULL) ? 2u : 0); return true;
    case 0x40022020: n = 0; fault("wrp", &n); *v = ~(uint32_t)n; return true;
    case 0xE000EDF0: *v = dhcsr; dhcsr &= ~(1u << 25); return true;
    default: return false;
    }
}

static bool bus_write(uint32_t a, uint32_t v, unsigned size)
{
    long n = -1;
    if (a >= FLASH && a < FLASH + 0x100000u) {
        if (a - FLASH + size > flash_size || size != 2 || !(cr & 1u) || (cr & 0x80u))
            return false;
        /* The Flash holds the bus until the half-word before is finished. */
        const bool waits = t_us < flash_busy;
        const double start = waits ? flash_busy : t_us;
        bus_busy = start;
        long slow = (long)PROGRAM_US;
        fault("slow-chip", &slow);
        waited += waits;
        if (waits && fault("lose-busy", &n) && waited == n) {
            note("lost", a, v);
            ++programmed;
            return true;
        }
        n = 0;
        flash_busy = fault("program-hangs", &n) && programmed == n ? 1e18 : start + (double)slow;
        const uint32_t offset = a - FLASH;
        const uint16_t half = (uint16_t)(v >> (8 * (a & 2u)));
        uint16_t old;
        memcpy(&old, flash + offset, 2);
        n = 0;
        if (fault("wrp-late", NULL)) {
            sr |= 0x10u;
        } else if ((old != 0xFFFF && half != 0) || (fault("pgerr", &n) && programmed == n)) {
            sr |= 0x04u;
        } else {
            n = -1;
            if (!(fault("drop-write", &n) && (uint32_t)n == offset))
                memcpy(flash + offset, &half, 2);
            note("program", a, half);
        }
        ++programmed;
        return true;
    }
    if (size != 4)
        return false;
    switch (a) {
    case 0x40022004:
        keys = v == 0x45670123u ? 1 : (keys == 1 && v == 0xCDEF89ABu) ? 2 : 3;
        if (keys == 2 && !fault("locked", NULL))
            cr &= ~0x80u;
        return true;
    case 0x4002200C: sr &= ~(v & 0x34u); return true;
    case 0x40022014: ar = v; return true;
    case 0x40022010:
        if (v & ~0xC3u) { /* MER, OPTPG, OPTER, ... */
            note("FORBIDDEN", a, v);
            abort();
        }
        if ((cr & 0x80u) && v != 0x80u)
            return true;
        cr = v & ~0x40u;
        if ((v & 0x42u) == 0x42u) {
            const uint32_t page = (ar - FLASH) & ~1023u;
            if (page >= flash_size) {
                note("FORBIDDEN", ar, 0);
                abort();
            }
            flash_busy = fault("erase-hangs", NULL) ? 1e18 : t_us + ERASE_US;
            if (!(fault("erase-weak", &n) && (uint32_t)n == page))
                memset(flash + page, 0xFF, 1024);
            note("erase", FLASH + page, 1024);
            seen_ready = posted_ready = false, ++changes;
        }
        return true;
    case 0xE0042004: dbg_cr = v; return true;
    case 0xE000EDFC: demcr = v; return true;
    case 0xE000EDF0:
        dhcsr = (dhcsr & (1u << 25)) | (v & 0xFu) | ((v & 3u) == 3u ? 1u << 17 : 0);
        note("core", v, dbg_cr);
        return true;
    case 0xE000ED0C: core_reset(); return true;
    default:
        note("FORBIDDEN", a, v); /* e.g. the option byte key register */
        abort();
    }
}

/* --- SW-DP and AHB-AP ------------------------------------------------------ */
static uint32_t ctrl, csw, tar, posted;
static bool ready, sticky_error, overrun, wdataerr;
/* One accepted AP write waits in the port while the bus is busy (B4.2.7). */
static bool held;
static uint32_t held_value;
static long transfers;
static uint32_t half_period = 25, idle_clocks = 8;

/* A half-word for the Flash is accepted now. */
static void accept_write(void)
{
    if (tar < FLASH || tar >= FLASH + flash_size)
        return;
    static double before = -1;
    if (!seen_ready)
        note("early", tar, 0);
    if (before >= 0)
        note("gap", tar, (uint32_t)(t_us - before + 0.001));
    before = t_us;
    seen_ready = posted_ready = false, ++changes;
}

static bool answers_ready; /* this answer carries the state "not busy, no error" */

/* returns the ACK: 1 OK, 2 WAIT, 4 FAULT, 7 none */
static unsigned transfer(uint32_t cmd, uint32_t in, uint32_t *out)
{
    const bool ap = cmd & 1u, read = cmd & 2u;
    const unsigned reg = (cmd >> 2 & 3u) * 4;
    long n = 0;
    answers_ready = false;
    t_us += TRANSFER_CLOCKS * 2 * half_period / 100; /* the FPGA clock is 100 MHz */
    ++transfers;
    if (fault("dead", NULL) || (fault("lost", &n) && transfers > n))
        return 7;
    n = 0;
    if (fault("hang", &n) && transfers > n)
        for (;;)
            pause();
    if (held && t_us >= bus_busy) { /* the bus is free: the buffered write starts */
        const unsigned size = 1u << (csw & 7u);
        held = false;
        if (!bus_write(tar, held_value, size))
            sticky_error = true;
        tar = (tar & ~1023u) | ((tar + size) & 1023u);
    }
    if (held && !ap && ((reg == 0) || (read && reg == 4))) {
        held = false, wdataerr = true; /* B4.2.7: these drop the buffered write */
        note("dropped", tar, held_value);
    }
    if (!ap && read && reg == 0) {
        ready = true;
        *out = 0x1BA01477;
        return 1;
    }
    if (!ready)
        return 7;
    if (!ap && !read && reg == 0) {
        if (in & 0x10u) overrun = false;
        if (in & 0x04u) sticky_error = false;
        if (in & 0x08u) wdataerr = false;
        note("abort", in, 0);
        return 1;
    }
    if (!ap && read && reg == 4) {
        *out = ctrl | ((ctrl & 0x50000000u) << 1) | (sticky_error ? 0x20u : 0) |
               (wdataerr ? 0x80u : 0) | (overrun ? 2u : 0);
        return 1;
    }
    if (overrun)
        return 2;
    if (sticky_error || wdataerr)
        return 4;
    if (!ap && !read) {
        if (reg == 4) ctrl = in;
        return 1;
    }
    n = 0;
    if (t_us < bus_busy && !held && ap && !read && reg == 12) {
        accept_write();
        held = true, held_value = in; /* OK: accepted, not written yet */
        return 1;
    }
    if (t_us < bus_busy || fault("wait-forever", NULL) ||
        (fault("wait-at", &n) && transfers == n)) {
        if (!(ctrl & 1u)) {
            note("FORBIDDEN", ctrl, 0); /* a WAIT without overrun detection */
            abort();
        }
        overrun = true;
        return 2;
    }
    if (!ap) { /* RDBUFF */
        *out = posted;
        answers_ready = posted_ready;
        return 1;
    }
    if (reg == 0 && !read) { csw = in; return 1; }
    if (reg == 4 && !read) { tar = in; return 1; }
    if (reg != 12)
        return 4;
    const unsigned size = 1u << (csw & 7u);
    n = 0;
    static bool failed;
    const bool fails = fault("bus-error", &n) && transfers > n && !failed; /* once */
    failed = failed || fails;
    bool ok = t_us >= reset_until && !fails;
    if (read) {
        uint32_t v = 0;
        *out = posted;
        answers_ready = posted_ready;
        ok = ok && bus_read(tar, &v);
        posted = v;
        posted_ready = ok && tar == 0x4002200C && !(v & 0x15u);
    } else {
        accept_write();
        ok = ok && bus_write(tar, in, size);
    }
    if (!ok)
        sticky_error = true;
    if ((csw & 0x30u) == 0x10u) /* wraps inside 1 KiB */
        tar = (tar & ~1023u) | ((tar + size) & 1023u);
    return 1;
}

/* --- register window of the SWD IP ----------------------------------------- */
static struct { uint32_t meta, rx; bool ready; unsigned changes; } done[16];
static unsigned head, count;
static uint32_t mode, control, error, tx;
static int ip_link; /* of the IP: 0 needs a line reset, 1 needs DPIDR, 2 connected */
static bool waited_once;
static bool lost_step; /* the port still takes what comes as data */

static int rd(void *ctx, uint32_t address, uint32_t *v)
{
    (void)ctx;
    switch (address - fifo.base) {
    case 0x00: *v = PLASMA_SWD_ABI_V5 | (fifo.base == PLASMA_SWD_SITE1_BASE ? 1u : 2u); return 0;
    case 0x04: *v = (mode << 4) | (control & 1u) | (count ? 4u : 0) | (error ? 8u : 0); return 0;
    case 0x18: *v = done[head].meta; return 0;
    case 0x1C: *v = done[head].rx; return 0;
    case 0x24: *v = count ? 2u : 0; return 0;
    case 0x38: *v = mode; return 0;
    default: return -1;
    }
}

static int wr(void *ctx, uint32_t address, uint32_t v)
{
    (void)ctx;
    switch (address - fifo.base) {
    case 0x08: half_period = v; note("half", v, 0); return 0;
    case 0x10: tx = v; return 0;
    case 0x14: {
        uint32_t rx = 0, status = 0, ack = 0;
        if (count == 16)
            return -1;
        if (v & 0x100u) {
            ready = lost_step = false;
            ip_link = v & 0xFFu ? 0 : 1; /* length 0 is the line reset */
        } else if (ip_link == 0 || (ip_link == 1 && (v & 0xFFu) != 2u)) {
            status = 2; /* NEED_RESET, nothing on the wire */
            note("refused", v & 0xFFu, 0);
        } else {
            if (lost_step)
                ack = 7, ready = false;
            else
                ack = transfer(v & 0xFFu, tx, &rx);
            t_us += idle_clocks * 2.0 * half_period / 100;
            status = ack == 1 ? 0 : ack == 2 ? 3 : ack == 4 ? 4 : 5;
            if (ack == 2)
                note("wait", v & 0xFFu, tx);
            else if (waited_once)
                note("after-wait", v & 0xFFu, ack);
            waited_once = waited_once || ack == 2;
            if (ack == 2 || ack == 4)
                lost_step = fault("old-ip", NULL) && (ctrl & 1u) && idle_clocks < DATA_CLOCKS;
            if (ack == 7)
                ip_link = 0;
            else if (ack == 1 && (v & 0xFFu) == 2u)
                ip_link = 2;
        }
        const unsigned slot = (head + count++) % 16;
        done[slot].rx = rx;
        done[slot].ready = ack == 1 && answers_ready;
        done[slot].changes = changes;
        done[slot].meta = (v & 0xFFFF0000u) | (v & 2u && !(v & 0x100u) ? 0x80u : 0) | ack << 4 | status;
        return 0;
    }
    case 0x68: idle_clocks = v; return 0;
    case 0x20:
        if (count) {
            seen_ready = seen_ready || (done[head].ready && done[head].changes == changes);
            head = (head + 1) % 16, --count;
        }
        return 0;
    case 0x28: control = v & 1u; return 0;
    case 0x2C: error = 0; return 0;
    case 0x38: mode = v; return 0;
    default: return 0;
    }
}

static int barrier(void *ctx)
{
    (void)ctx;
    return 0;
}

/* --- the Site owner the program links against ------------------------------ */
static unsigned site;

int plasma_swd_ps_owner_select_site(unsigned int id) { site = id; return 0; }

int plasma_swd_ps_owner_select_route(uint64_t route)
{
    note("route", (uint32_t)(route >> 32), (uint32_t)route);
    return 0;
}

int plasma_swd_ps_owner_attach(char *err, size_t len)
{
    struct stat st;
    const char *name = getenv("PLASMA_SIM_TRACE");
    const int fd = open(getenv("PLASMA_SIM_FLASH"), O_RDWR);
    trace = name ? fopen(name, "a") : NULL;
    if (fault("site-locked", NULL)) {
        snprintf(err, len, "PS_OWNER_SITE_LOCK_UNAVAILABLE");
        return -1;
    }
    if (fd < 0 || fstat(fd, &st))
        exit(99);
    flash_size = (uint32_t)st.st_size;
    flash = mmap(NULL, flash_size, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    const struct plasma_swd_word_io io = {NULL, rd, wr, barrier};
    if (flash == MAP_FAILED || plasma_swd_fifo_init(&fifo, &io, site, 100) ||
        plasma_swd_fifo_admit(&fifo) || plasma_swd_openocd5088_bind_guarded(&fifo, NULL, NULL))
        exit(98);
    note("attach", site, 0);
    snprintf(err, len, "PS_OWNER_ATTACHED");
    return 0;
}

int plasma_swd_ps_owner_set_half_period(uint32_t half)
{
    return plasma_swd_fifo_set_half_period(&fifo, half);
}

int plasma_swd_ps_owner_safe_off(char *err, size_t len)
{
    const int rc = fault("no-safe-off", NULL) ? -1 : plasma_swd_fifo_recover_off(&fifo, NULL);
    busy_read(false); /* a wait that the program gave up */
    note("safe-off", (uint32_t)rc, cr);
    note("time-us-and-transfers", (uint32_t)t_us, (uint32_t)transfers);
    snprintf(err, len, rc ? "SAFE_OFF_UNCERTAIN" : "SAFE_OFF_MODE_OFF_VERIFIED");
    return rc;
}

void plasma_swd_ps_owner_detach(void) {}
