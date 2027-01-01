/* SPDX-License-Identifier: GPL-2.0-or-later
 * PLASMA Programmer for STM32F1 medium-density parts (1 KiB pages), one Site,
 * one Job, one process, over the ABI-v5 SWD transaction IP.
 *
 * usage: plasma-stm32f1 site=N khz=N [route=0xHEX48] [pacing_us=N] [busy_check=0|1]
 *          [program_ms=N] [erase_ms=N] [poll_us=N]
 *          [size=BYTES [readback=FILE] [data=FILE] [final=RESET_HALT|RESET_RUN]
 *           {echo=TEXT | erase=ADDR,LEN | write=ADDR,LEN | expect=ADDR,LEN | read=ADDR,LEN}...]
 *
 * Options come before the steps. Steps run in the given order; ``write`` and ``expect`` take their bytes from
 * the data file, one after the other. Without ``size`` it only connects.
 *
 * It decides nothing: the caller's Site admission, Image plan and Route say
 * what is written and how large the Flash is. The chip must agree before the
 * first erase or write. There is no mass erase, no option byte access and no
 * removal of a protection. An accepted erase or write is never repeated. The
 * FIFO core repeats only what the chip refused with a WAIT, up to its limit;
 * then the Job fails. The FPGA Image must finish the data phase of a refused
 * transfer (issue 2039); with an older Image a WAIT ends the Job.
 */
#define _GNU_SOURCE
#include "plasma_swd_fifo_core.h"
#include "plasma_swd_openocd5088_binding.h" /* the Site owner hands over its FIFO here */
#include "plasma_swd_openocd5088_ps_owner.h"

#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

_Static_assert(__BYTE_ORDER__ == __ORDER_LITTLE_ENDIAN__, "SWD words are little endian");

#define DEVICE_ID 0x410u /* DBGMCU_IDCODE.DEV_ID, medium density */
#define PAGE 1024u
#define BLOCK 1024u /* the AP address increments only inside 1 KiB */
#define FLASH_START 0x08000000u
#define FLASH_MAX (128u * 1024u)

enum { DP_ABORT = 0x0, DP_CTRL = 0x4, DP_SELECT = 0x8, DP_RDBUFF = 0xC,
       AP_CSW = 0x0, AP_TAR = 0x4, AP_DRW = 0xC };
#define CSW_WORD 0x23000012u /* debug master, address increment, 32 bit */
#define CSW_HALF 0x23000011u
#define DBGMCU_IDCODE 0xE0042000u
#define DBGMCU_CR 0xE0042004u
#define FLASH_SIZE_KIB 0x1FFFF7E0u
#define DHCSR 0xE000EDF0u
#define DEMCR 0xE000EDFCu
#define AIRCR 0xE000ED0Cu
#define DHCSR_KEY 0xA05F0000u
#define S_HALT (1u << 17)
#define S_RESET (1u << 25)
#define FLASH_KEYR 0x40022004u
#define FLASH_SR 0x4002200Cu
#define FLASH_CR 0x40022010u
#define FLASH_AR 0x40022014u
#define FLASH_OBR 0x4002201Cu
#define FLASH_WRPR 0x40022020u
#define SR_BSY 0x01u
#define SR_ERRORS 0x14u /* PGERR | WRPRTERR */
#define SR_CLEAR 0x34u
#define CR_PG 0x01u
#define CR_PER 0x02u
#define CR_STRT 0x40u
#define CR_LOCK 0x80u
#define READ_TRIES 8
#define TRANSFER_CLOCKS 46u /* request to parity, without the idle clocks */
#define PACING_MAX_US 1000000u
#define PROGRAM_MAX_MS 1000u
#define ERASE_MAX_MS 2000u
#define POLL_MAX_US 1000u
#define UNLOCK_MS 100u /* before the first erase or write; not a unit of either */
#define PACED_QUEUE 128u /* bytes; 3 transfers for each half-word fit in one queue */

static struct plasma_swd_fifo *swd;
static int queue_rc;
static uint32_t csw;
static bool failed;
static uint32_t wait_extra; /* transfers that the core needed after a WAIT */
/* The least time between two half-words, and whether BSY = 0 is awaited. */
static uint32_t pacing_us, idle_after_write, idle_after_tar;
static bool busy_check = true, fpga_paced;
/* The longest wait for one half-word and for one page, and the time between two
 * reads of FLASH_SR while the chip is busy. The first read never waits. */
static uint32_t program_ms = 100, erase_ms = 200, poll_us;
/* What the Flash must hold after the steps so far, where that is known. */
static uint8_t expected[FLASH_MAX], known[FLASH_MAX];

/* The existing Site owner calls this once it holds and has enabled the Site. */
int plasma_swd_openocd5088_bind_guarded(struct plasma_swd_fifo *site,
                                        struct plasma_swd_lease_word_port *lease,
                                        struct plasma_swd_native_words *native)
{
    (void)lease;
    (void)native;
    if (!site || !site->admitted || site->blocked)
        return -1;
    swd = site;
    return 0;
}

/* The first failure is the one that counts. */
static int fail(const char *code)
{
    if (!failed)
        printf("PLASMA_ERROR=%s\n", code);
    failed = true;
    return -1;
}

static double now_ms(void)
{
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (double)t.tv_sec * 1e3 + (double)t.tv_nsec / 1e6;
}

static void sleep_us(long us)
{
    const struct timespec t = {us / 1000000, (us % 1000000) * 1000L};
    nanosleep(&t, NULL);
}

static void sleep_ms(long ms)
{
    sleep_us(ms * 1000);
}

/* --- SWD transfers: queued, then executed together by flush() ------------- */

static uint8_t request(bool ap, bool read, uint8_t reg)
{
    const uint8_t x = (uint8_t)((ap ? 2 : 0) | (read ? 4 : 0) | ((reg & 0xC) << 1));
    return x | (uint8_t)(__builtin_parity(x) << 5);
}

/* More than 8 idle clocks are possible after an AP transfer only. */
static void put_then_idle(bool ap, uint8_t reg, uint32_t value, uint32_t clocks)
{
    if (!queue_rc)
        queue_rc = plasma_swd_fifo_queue_write(swd, request(ap, false, reg), value, clocks);
}

static void put(bool ap, uint8_t reg, uint32_t value)
{
    put_then_idle(ap, reg, value, PLASMA_SWD_IDLE_DEFAULT);
}

static void get(bool ap, uint8_t reg, uint32_t *value)
{
    if (!queue_rc)
        queue_rc = plasma_swd_fifo_queue_read(swd, request(ap, true, reg), value, 8);
}

static int flush(void)
{
    /* The core repeats what a WAIT refused and then says OK. Every command it
     * sends takes the next tag (1 to 65535), so the extra ones can be counted. */
    const uint32_t queued = swd->count + (swd->ap_write_open ? 1u : 0u), tag = swd->next_tag;
    const int run = plasma_swd_fifo_run(swd), rc = queue_rc ? queue_rc : run;
    queue_rc = 0;
    if (!rc)
        wait_extra += (swd->next_tag + 65535u - tag) % 65535u - queued;
    if (rc) {
        csw = 0;
        printf("PLASMA_SWD rc=%d meta=0x%08x\n", rc, (unsigned)swd->last_meta);
    }
    return rc;
}

static int connect_target(uint32_t *dpidr)
{
    static const uint8_t jtag_to_swd[17] = {
        0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0x9e, 0xe7,
        0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0x00};
    uint32_t status = 0;
    csw = 0;
    queue_rc = plasma_swd_fifo_queue_swj(swd, jtag_to_swd, 136);
    if (!queue_rc)
        queue_rc = plasma_swd_fifo_queue_line_reset(swd);
    get(false, DP_ABORT, dpidr); /* read of address 0: DPIDR */
    put(false, DP_ABORT, 0x1E);
    put(false, DP_SELECT, 0);
    /* Debug power, and overrun detection: after a WAIT the port refuses
     * everything that is already on its way. */
    put(false, DP_CTRL, 0x50000001u);
    if (flush())
        return -1;
    for (const double end = now_ms() + 100;;) {
        get(false, DP_CTRL, &status);
        if (flush())
            return -1;
        if ((status & 0xA0000000u) == 0xA0000000u)
            return 0;
        if (now_ms() > end)
            return -1;
    }
}

static void address(uint32_t size, uint32_t at)
{
    if (csw != size)
        put(true, AP_CSW, size);
    csw = size;
    put(true, AP_TAR, at);
}

static int store(uint32_t at, uint32_t value)
{
    address(CSW_WORD, at);
    put(true, AP_DRW, value);
    get(false, DP_RDBUFF, NULL); /* the write is over, its error is visible */
    return flush();
}

/* The core does not repeat a read whose result a WAIT has made unreadable: that
 * is up to the caller. No write is open here and the address is sent again, so
 * a read may be repeated. A lost S_RESET only ends the Job before any change. */
static int load(uint32_t at, uint32_t *words, uint32_t count)
{
    int tries = 0;
    while (count) {
        const uint32_t room = (BLOCK - at % BLOCK) / 4, n = count < room ? count : room;
        address(CSW_WORD, at);
        get(true, AP_DRW, NULL); /* a read returns the value of the one before */
        for (uint32_t i = 0; i + 1 < n; ++i)
            get(true, AP_DRW, &words[i]);
        get(false, DP_RDBUFF, &words[n - 1]);
        const int rc = flush();
        if (rc == PLASMA_SWD_ACK_WAIT && ++tries < READ_TRIES) {
            put(false, DP_ABORT, 0x10); /* the overrun flag only */
            continue;
        }
        if (rc)
            return -1;
        tries = 0;
        at += 4 * n;
        words += n;
        count -= n;
    }
    return 0;
}

/* --- target --------------------------------------------------------------- */

static int reset_halt(void)
{
    uint32_t state = 0, dpidr = 0, seen = 0;
    if (store(DHCSR, DHCSR_KEY | 3u) || store(DEMCR, 1u) ||
        store(DBGMCU_CR, 0x307u) || /* a halted core does not feed its watchdogs */
        load(DHCSR, &state, 1))     /* clears an old S_RESET */
        return fail("TARGET_HALT_FAILED");
    address(CSW_WORD, AIRCR);
    put(true, AP_DRW, 0x05FA0004u);
    (void)flush(); /* the reset may cut the answer; S_RESET is the proof */
    for (const double end = now_ms() + 1000; now_ms() < end;) {
        sleep_ms(10);
        if (connect_target(&dpidr) || load(DHCSR, &state, 1))
            continue;
        seen |= state;
        if ((seen & S_RESET) && (state & S_HALT))
            return 0;
    }
    return fail("TARGET_RESET_HALT_FAILED");
}

static int finalize(bool run)
{
    puts("PLASMA_FINALIZATION_STARTED");
    /* Always from a proven reset: the core has fetched the new vectors. */
    if (reset_halt() || (run && (store(DBGMCU_CR, 0) || store(DEMCR, 0) ||
                                 store(DHCSR, DHCSR_KEY))))
        return fail("FINALIZATION_FAILED");
    puts("PLASMA_FINALIZATION_COMPLETED");
    return 0;
}

/* Everything the chip can refuse is checked here, before the first change. */
static int identify(uint32_t size, uint32_t planned_pages)
{
    uint32_t id = 0, kib = 0, obr = 0, wrpr = 0;
    if (load(DBGMCU_IDCODE, &id, 1) || load(FLASH_SIZE_KIB, &kib, 1) ||
        load(FLASH_OBR, &obr, 1) || load(FLASH_WRPR, &wrpr, 1))
        return fail("TARGET_IDENTITY_UNREADABLE");
    kib &= 0xFFFFu;
    printf("PLASMA_TARGET idcode=0x%08x flash_kib=%u obr=0x%08x wrpr=0x%08x\n",
           (unsigned)id, (unsigned)kib, (unsigned)obr, (unsigned)wrpr);
    if ((id & 0xFFFu) != DEVICE_ID)
        return fail("FLASH_DEVICE_ID_MISMATCH");
    if (kib * 1024u != size)
        return fail("FLASH_CAPACITY_MISMATCH");
    if (obr & 2u)
        return fail("FLASH_READ_PROTECTED");
    if (planned_pages & ~wrpr) /* one bit for 4 pages, 0: protected */
        return fail("FLASH_WRITE_PROTECTED");
    return 0;
}

static int flash_ready(uint32_t timeout_ms, const char *error)
{
    uint32_t sr = 0;
    for (const double end = now_ms() + timeout_ms;;) {
        const bool late = now_ms() > end;
        if (load(FLASH_SR, &sr, 1))
            return fail("SWD_TRANSFER_FAILED");
        if (!(sr & SR_BSY))
            break;
        if (late)
            return fail("FLASH_BUSY_TIMEOUT");
        if (poll_us)
            sleep_us((long)poll_us);
    }
    if (sr & SR_ERRORS) {
        printf("PLASMA_FLASH_SR=0x%08x\n", (unsigned)sr);
        return fail(error);
    }
    return 0;
}

static int unlock(void)
{
    uint32_t cr = CR_LOCK;
    if (flash_ready(UNLOCK_MS, "FLASH_UNLOCK_FAILED") || store(FLASH_KEYR, 0x45670123u) ||
        store(FLASH_KEYR, 0xCDEF89ABu) || store(FLASH_SR, SR_CLEAR) ||
        load(FLASH_CR, &cr, 1) || (cr & CR_LOCK))
        return fail("FLASH_UNLOCK_FAILED");
    return 0;
}

static int erase(uint32_t at, uint32_t length)
{
    for (uint32_t page = at; page < at + length; page += PAGE)
        if (store(FLASH_CR, CR_PER) || store(FLASH_AR, page) ||
            store(FLASH_CR, CR_PER | CR_STRT) || flash_ready(erase_ms, "FLASH_ERASE_ERROR"))
            return fail("SWD_TRANSFER_FAILED");
    if (store(FLASH_CR, 0))
        return fail("SWD_TRANSFER_FAILED");
    memset(expected + (at - FLASH_START), 0xFF, length);
    memset(known + (at - FLASH_START), 1, length);
    printf("erased 0x%08x %u\n", (unsigned)at, (unsigned)length);
    return 0;
}

/* The Flash takes half-words. The other byte of an odd edge is written as 0xFF:
 * the chip refuses (PGERR) a half-word that is not erased, so a programmed
 * neighbour cannot change. */
static uint32_t half_word(uint32_t a, uint32_t at, uint32_t length, const uint8_t *data)
{
    const uint32_t low = a < at ? 0xFFu : data[a - at];
    const uint32_t high = a + 1 < at + length ? data[a + 1 - at] : 0xFFu;
    return (low | high << 8) << (8 * (a & 2u));
}

/* Without the BSY check (issue 2052, not the sequence of PM0075): the FPGA keeps
 * the least time between two half-words with the idle clocks behind the two AP
 * writes that each one needs. Where they are too few, program() keeps the time
 * on the PS. FLASH_SR is read once for each block. A half-word that the chip
 * loses sets no error bit: only the readback finds it. */
static int program_paced(uint32_t first, uint32_t last, uint32_t at, uint32_t length,
                         const uint8_t *data)
{
    for (uint32_t a = first; a < last;) {
        const uint32_t end = (a | (PACED_QUEUE - 1)) + 1, stop = end < last ? end : last;
        for (; a < stop; a += 2) {
            if (csw != CSW_HALF)
                put(true, AP_CSW, CSW_HALF);
            csw = CSW_HALF;
            put_then_idle(true, AP_TAR, a, idle_after_tar);
            put_then_idle(true, AP_DRW, half_word(a, at, length, data), idle_after_write);
            get(false, DP_RDBUFF, NULL);
        }
        if (flush())
            return fail("SWD_TRANSFER_FAILED");
        if ((a % BLOCK == 0 || a == last) &&
            flash_ready(program_ms, "FLASH_PROGRAM_ERROR"))
            return -1;
    }
    return 0;
}

/* The default is ST PM0075, 2.3.3: one half-word, then wait for BSY = 0. The next
 * one is not even queued before that answer is here: the chip can lose a
 * half-word that arrives as BSY ends, without an error bit (issue 2031), and an
 * ACK OK only says that the bus took it. unlock() and erase() end with the same
 * check. A pacing is the least time to the next half-word, not an extra wait. */
static int program(uint32_t at, uint32_t length, const uint8_t *data)
{
    const uint32_t first = at & ~1u, last = (at + length + 1u) & ~1u, before = wait_extra;
    if (store(FLASH_CR, CR_PG))
        return fail("SWD_TRANSFER_FAILED");
    if (fpga_paced && program_paced(first, last, at, length, data))
        return -1;
    for (uint32_t a = first; !fpga_paced && a < last; a += 2) {
        address(CSW_HALF, a);
        put(true, AP_DRW, half_word(a, at, length, data));
        get(false, DP_RDBUFF, NULL);
        if (flush())
            return fail("SWD_TRANSFER_FAILED");
        const double end = now_ms() + pacing_us / 1e3;
        if ((busy_check || (a + 2) % BLOCK == 0 || a + 2 == last) &&
            flash_ready(program_ms, "FLASH_PROGRAM_ERROR"))
            return -1;
        for (double left; pacing_us && (left = end - now_ms()) > 0;)
            sleep_us((long)(left * 1e3) + 1);
    }
    if (store(FLASH_CR, 0))
        return fail("SWD_TRANSFER_FAILED");
    printf("wrote 0x%08x %u padding %u\n", (unsigned)at, (unsigned)length,
           (unsigned)(last - first - length));
    printf("PLASMA_PROGRAMMING pacing_us=%u busy_check=%d wait_extra=%u\n",
           (unsigned)pacing_us, busy_check, (unsigned)(wait_extra - before));
    return 0;
}

static int read_back(uint32_t at, uint32_t length, FILE *out)
{
    static uint32_t words[FLASH_MAX / 4];
    const uint32_t first = at & ~3u, offset = at - FLASH_START;
    const uint8_t *bytes = (const uint8_t *)words + (at - first);
    if (load(first, words, (at + length - first + 3u) / 4u))
        return fail("SWD_TRANSFER_FAILED");
    if (fwrite(bytes, 1, length, out) != length || fflush(out))
        return fail("READBACK_FILE_WRITE_FAILED");
    printf("read 0x%08x %u\n", (unsigned)at, (unsigned)length);
    for (uint32_t i = 0; i < length; ++i)
        if (known[offset + i] && bytes[i] != expected[offset + i])
            return fail("VERIFY_MISMATCH");
    return 0;
}

/* --- command line --------------------------------------------------------- */

static bool number(const char *text, char stop, unsigned long long max,
                   unsigned long long *value, const char **rest)
{
    char *end = NULL;
    if (*text < '0' || *text > '9')
        return false;
    *value = strtoull(text, &end, 0);
    if (*end != stop || *value > max)
        return false;
    if (rest)
        *rest = end + 1;
    return true;
}

static const char *option(const char *arg, const char *name)
{
    const size_t n = strlen(name);
    return strncmp(arg, name, n) == 0 && arg[n] == '=' ? arg + n + 1 : NULL;
}

static bool range(const char *text, uint32_t size, uint32_t *at, uint32_t *length)
{
    unsigned long long a, n;
    const char *rest;
    if (!number(text, ',', UINT32_MAX, &a, &rest) || !number(rest, '\0', FLASH_MAX, &n, NULL) ||
        n == 0 || a < FLASH_START || a + n > (unsigned long long)FLASH_START + size)
        return false;
    *at = (uint32_t)a;
    *length = (uint32_t)n;
    return true;
}

/* From one half-word to the next: the write, RDBUFF and the next address.
 * False: longer than their idle clocks can make it. */
static bool pace(uint32_t us, uint32_t half)
{
    const uint32_t need = (us * 50u + half - 1u) / half; /* SWCLK periods, rounded up */
    const uint32_t least = 3 * TRANSFER_CLOCKS + 3 * PLASMA_SWD_IDLE_DEFAULT;
    const uint32_t most = PLASMA_SWD_IDLE_MAX - PLASMA_SWD_IDLE_DEFAULT; /* more, each */
    const uint32_t more = need > least ? need - least : 0;
    if (more > 2 * most)
        return false;
    idle_after_write = PLASMA_SWD_IDLE_DEFAULT + (more < most ? more : most);
    idle_after_tar = PLASMA_SWD_IDLE_DEFAULT + (more < most ? 0 : more - most);
    return true;
}

static int usage(const char *arg)
{
    printf("PLASMA_ERROR=ARGUMENT_INVALID\n%.80s\n", arg);
    return 2;
}

int main(int argc, char **argv)
{
    static uint8_t data[FLASH_MAX];
    unsigned long long site = 0, khz = 0, route = 0, size = 0, pacing = 0, check = 1,
                       unit = program_ms, page = erase_ms, poll = 0;
    const char *final = NULL, *text;
    FILE *image = NULL, *readback = NULL;
    uint32_t at, length, used = 0, pages = 0, dpidr = 0, again = 0;
    size_t given = 0;
    char why[96];

    setvbuf(stdout, NULL, _IOLBF, 0);
    signal(SIGPIPE, SIG_IGN); /* a lost reader must not skip SAFE_OFF */

    /* The whole command line is checked before the Site is touched. */
    for (int i = 1; i < argc; ++i) {
        bool ok = true;
        if ((text = option(argv[i], "site")))
            ok = number(text, '\0', 2, &site, NULL);
        else if ((text = option(argv[i], "khz")))
            ok = number(text, '\0', 100000, &khz, NULL) && khz;
        else if ((text = option(argv[i], "route")))
            ok = number(text, '\0', 0xFFFFFFFFFFFFull, &route, NULL) && route;
        else if ((text = option(argv[i], "size")))
            ok = !size && number(text, '\0', FLASH_MAX, &size, NULL) && size && size % PAGE == 0;
        else if ((text = option(argv[i], "pacing_us")))
            ok = number(text, '\0', PACING_MAX_US, &pacing, NULL);
        else if ((text = option(argv[i], "busy_check")))
            ok = number(text, '\0', 1, &check, NULL);
        else if ((text = option(argv[i], "program_ms")))
            ok = number(text, '\0', PROGRAM_MAX_MS, &unit, NULL) && unit;
        else if ((text = option(argv[i], "erase_ms")))
            ok = number(text, '\0', ERASE_MAX_MS, &page, NULL) && page;
        else if ((text = option(argv[i], "poll_us")))
            ok = number(text, '\0', POLL_MAX_US, &poll, NULL);
        else if ((text = option(argv[i], "data")))
            ok = !image && (image = fopen(text, "rb")) &&
                 ((given = fread(data, 1, sizeof(data), image)) > 0) && fgetc(image) == EOF;
        else if ((text = option(argv[i], "readback")))
            ok = !readback && (readback = fopen(text, "wb"));
        else if ((text = option(argv[i], "final"))) {
            final = text;
            ok = !strcmp(text, "RESET_HALT") || !strcmp(text, "RESET_RUN");
        } else if (option(argv[i], "echo"))
            ;
        else if ((text = option(argv[i], "erase"))) {
            ok = range(text, (uint32_t)size, &at, &length) && !(at % PAGE) && !(length % PAGE);
            for (uint32_t a = 0; ok && a < length; a += PAGE)
                pages |= 1u << ((at - FLASH_START + a) / (4 * PAGE));
        } else if ((text = option(argv[i], "write")) || (text = option(argv[i], "expect"))) {
            ok = range(text, (uint32_t)size, &at, &length) && length <= given - used;
            used += ok ? length : 0;
            for (uint32_t a = 0; ok && argv[i][0] == 'w' && a < length; ++a)
                pages |= 1u << ((at - FLASH_START + a) / (4 * PAGE));
        } else if ((text = option(argv[i], "read")))
            ok = range(text, (uint32_t)size, &at, &length) && readback;
        else
            ok = false;
        if (!ok)
            return usage(argv[i]);
    }
    if (!site || !khz || used != given || (final && !size))
        return usage("site, khz, data or final");
    if (poll >= 1000u * (unit < page ? unit : page))
        return usage("poll_us is not shorter than program_ms and erase_ms");
    /* Never faster than asked: SWCLK = 100 MHz / (2 * half). */
    uint32_t half = (50000u + (uint32_t)khz - 1u) / (uint32_t)khz;
    half = half < PLASMA_SWD_HALF_MIN ? PLASMA_SWD_HALF_MIN
         : half > PLASMA_SWD_HALF_MAX ? PLASMA_SWD_HALF_MAX : half;
    pacing_us = (uint32_t)pacing;
    program_ms = (uint32_t)unit;
    erase_ms = (uint32_t)page;
    poll_us = (uint32_t)poll;
    busy_check = check || !pacing; /* one of the two always protects the write before */
    fpga_paced = !busy_check && pace(pacing_us, half);

    if (plasma_swd_ps_owner_select_site((unsigned)site) ||
        (route && plasma_swd_ps_owner_select_route(route)))
        return usage("route");
    const int attached = plasma_swd_ps_owner_attach(why, sizeof(why));
    printf("plasma_swd: %s\n", why);
    if (attached)
        return 1;
    int rc = plasma_swd_ps_owner_set_half_period(half);
    if (rc || connect_target(&dpidr))
        rc = fail("TARGET_NOT_CONNECTED");
    else
        printf("SWD DPIDR 0x%08x\n", (unsigned)dpidr);
    if (!rc && !size) {
        get(false, DP_ABORT, &again);
        rc = flush() ? fail("TARGET_NOT_CONNECTED") : 0;
        if (!rc)
            printf("PLASMA_DPREG0=0x%08x\n", (unsigned)again);
    }
    if (!rc && size) {
        printf("PLASMA_FLASH_WAITS program_ms=%u erase_ms=%u poll_us=%u\n",
               (unsigned)program_ms, (unsigned)erase_ms, (unsigned)poll_us);
        rc = reset_halt() || identify((uint32_t)size, pages) || (pages && unlock());
        used = 0;
        for (int i = 1; i < argc && !rc; ++i) {
            if ((text = option(argv[i], "echo")))
                puts(text);
            else if ((text = option(argv[i], "erase")) && range(text, (uint32_t)size, &at, &length))
                rc = erase(at, length);
            else if (((text = option(argv[i], "write")) || (text = option(argv[i], "expect"))) &&
                     range(text, (uint32_t)size, &at, &length)) {
                if (argv[i][0] == 'w')
                    rc = program(at, length, data + used);
                memcpy(expected + (at - FLASH_START), data + used, length);
                memset(known + (at - FLASH_START), 1, length);
                used += length;
            } else if ((text = option(argv[i], "read")) && range(text, (uint32_t)size, &at, &length))
                rc = read_back(at, length, readback);
        }
        if (pages) { /* also after a failure, then only as far as the link allows */
            uint32_t cr = 0;
            if (rc) {
                sleep_ms(10); /* the chip may still finish a half-word */
                (void)connect_target(&dpidr); /* clears a sticky bus error */
            }
            if (store(FLASH_CR, CR_LOCK) || load(FLASH_CR, &cr, 1) || !(cr & CR_LOCK))
                rc = fail("FLASH_LOCK_FAILED");
        }
        if (!rc && final)
            rc = finalize(!strcmp(final, "RESET_RUN"));
    }
    const int off = plasma_swd_ps_owner_safe_off(why, sizeof(why));
    printf("plasma_swd: %s\n", why);
    plasma_swd_ps_owner_detach();
    return rc || off || failed ? 1 : 0;
}
