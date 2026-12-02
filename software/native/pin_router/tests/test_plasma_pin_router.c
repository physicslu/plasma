/* Host-only register model of the site_pin_axi ABI 2.0 write contract:
 * SLVERR only for malformed access, AXI OKAY + RESULT receipt otherwise.
 * C unit evidence only; the RTL itself is exercised by the Cocotb C + RTL
 * tests (pl/verification/cocotb/test_site_pin_router_c.py). */
#include "../plasma_pin_router.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define BASE UINT32_C(0x43400000)

struct model {
    int permit, site_busy, native_caps, commit_result; /* 0 ok,1 error,2 hang */
    uint32_t magic, version, cap, dir, out, od, in, pad_oe, lock, status;
    uint32_t seq, result, tag, gen;
    uint64_t shadow, active;
    unsigned reads, writes, slverr, rejected, polls_left;
    uint32_t last_bad;
    /* Fault injection (state change between a readback and the write). */
    int drop_receipt;      /* the write lands but RESULT is not updated */
    int foreign_write;     /* another writer bumps SEQ before our receipt */
    int transport_fail;    /* write32 reports a bus error */
    int freeze_tag;        /* STATUS.COMMIT_TAG keeps an older COMMIT's tag */
    uint32_t lose_before;  /* lose PERMIT just before this offset's write */
    uint32_t busy_before;  /* SWD engine takes the Site before this write */
};

#define CHECK(c) do { if (!(c)) { printf("FAIL %s:%d %s\n", __FILE__, __LINE__, #c); exit(1); } } while (0)

static void model_reset(struct model *m)
{
    memset(m, 0, sizeof(*m));
    m->magic = PLASMA_PR_MAGIC;
    m->version = 0x00020000u;
    m->cap = 0xFu;
    m->permit = 1;
}

static void lose_permit(struct model *m)
{
    if (m->permit)
        m->gen = (m->gen + 1u) & 0xFFu;
    m->permit = 0;
    m->dir = m->out = m->od = 0;
    m->lock = 0;
    m->status &= ~PLASMA_PR_STATUS_DONE;
    if (m->status & PLASMA_PR_STATUS_BUSY)
        m->status = (m->status & ~PLASMA_PR_STATUS_BUSY) | PLASMA_PR_STATUS_ERROR;
    m->active = 0;
}

static uint32_t status_word(const struct model *m)
{
    return (m->status & 0x7u) | (m->permit ? PLASMA_PR_STATUS_SAFE : 0u) |
           (m->site_busy ? PLASMA_PR_STATUS_SITE_BUSY : 0u) |
           ((m->tag & 0xFFu) << 8) | ((m->gen & 0xFFu) << 16);
}

static int rd(void *ctx, uint32_t a, uint32_t *v)
{
    struct model *m = ctx;
    m->reads++;
    if ((a & 3u) || a < BASE || a >= BASE + 0x10000u) return -1;
    switch (a - BASE) {
    case 0x000: *v = m->magic; break;
    case 0x004: *v = m->version; break;
    case 0x008: *v = m->cap; break;
    case 0x010: *v = m->dir; break;
    case 0x014: *v = m->out; break;
    case 0x018: *v = m->in; break;
    case 0x01C: *v = m->od; break;
    case 0x02C: *v = m->pad_oe; break;
    case 0x04C:
        if ((m->status & PLASMA_PR_STATUS_BUSY) && m->commit_result != 2 && m->polls_left-- == 0) {
            m->status = m->commit_result ? PLASMA_PR_STATUS_ERROR : PLASMA_PR_STATUS_DONE;
            if (!m->commit_result) m->active = m->shadow;
        }
        *v = status_word(m); break;
    case 0x050: *v = m->lock; break;
    case 0x054: *v = m->result; break;
    case 0x100: *v = (uint32_t)m->shadow; break;
    case 0x104: *v = (uint32_t)(m->shadow >> 32); break;
    case 0x140: *v = (uint32_t)m->active; break;
    case 0x144: *v = (uint32_t)(m->active >> 32); break;
    default: m->slverr++; m->last_bad = a; return -1;
    }
    return 0;
}

static int wr(void *ctx, uint32_t a, uint32_t v)
{
    struct model *m = ctx;
    const uint32_t off = a - BASE;
    uint32_t reason, gate = 0, cond;
    int format;
    m->writes++;
    if (m->transport_fail) return -1;
    if (m->lose_before != 0u && m->lose_before == off) { lose_permit(m); m->lose_before = 0; }
    if (m->busy_before != 0u && m->busy_before == off) { m->site_busy = 1; m->busy_before = 0; }
    cond = (!m->permit ? PLASMA_PR_REASON_SAFETY : 0u) |
           (m->site_busy ? PLASMA_PR_REASON_SITE_BUSY : 0u) |
           (m->lock ? PLASMA_PR_REASON_NATIVE_LOCK : 0u) |
           ((m->status & PLASMA_PR_STATUS_BUSY) ? PLASMA_PR_REASON_INFLIGHT : 0u) |
           (((m->status & 0x6u) != PLASMA_PR_STATUS_DONE) ? PLASMA_PR_REASON_STATE : 0u);
    switch (off) {
    case 0x010: case 0x014: case 0x01C:
        format = v <= 0xFFFu; gate = 0x0Fu; break;
    case 0x048: format = v == 1u; gate = 0x0Fu; break;
    case 0x050: format = v <= 1u && (!v || m->native_caps);
        gate = v ? (PLASMA_PR_REASON_SAFETY | PLASMA_PR_REASON_INFLIGHT | PLASMA_PR_REASON_STATE) : 0u;
        break;
    case 0x100: format = 1; gate = 0x0Eu; break;
    case 0x104: format = v <= 0xFFFFu; gate = 0x0Eu; break;
    default: format = 0;
    }
    if (!format) { m->slverr++; m->last_bad = a; return -1; }
    reason = cond & gate;
    if (!m->drop_receipt) {
        m->seq = (m->seq + 1u + (m->foreign_write ? 1u : 0u)) & 0xFFu;
        m->result = ((off >> 2) << 24) | (reason << 16) |
                    (reason ? 0u : PLASMA_PR_RESULT_ACCEPTED) | m->seq;
    }
    if (reason) { m->rejected++; return 0; }
    switch (off) {
    case 0x010: m->dir = v; break;
    case 0x014: m->out = v; break;
    case 0x01C: m->od = v; break;
    case 0x048:
        m->status = PLASMA_PR_STATUS_BUSY; m->polls_left = 2;
        if (!m->freeze_tag) m->tag = m->seq;
        break;
    case 0x050: m->lock = v; break;
    case 0x100: m->shadow = (m->shadow & ~UINT64_C(0xFFFFFFFF)) | v; break;
    case 0x104: m->shadow = (m->shadow & UINT64_C(0xFFFFFFFF)) | ((uint64_t)v << 32); break;
    }
    return 0;
}

static struct plasma_pin_router fresh(struct model *m)
{
    struct plasma_pin_router r;
    struct plasma_pin_router_io io = { m, rd, wr };
    model_reset(m);
    m->native_caps = 1;
    CHECK(plasma_pin_router_init(&r, &io, 1, BASE, 8) == PLASMA_PR_OK);
    CHECK(plasma_pin_router_admit(&r) == PLASMA_PR_OK);
    return r;
}

static void test_codec(void)
{
    uint8_t s[PLASMA_PR_PADS] = {0}, back[PLASMA_PR_PADS];
    uint64_t p = 0;
    s[0] = PLASMA_PR_SEL_SWCLK; s[1] = PLASMA_PR_SEL_SWDIO; s[2] = PLASMA_PR_SEL_GPIO;
    s[3] = PLASMA_PR_SEL_GPIO; s[11] = PLASMA_PR_SEL_IIC_SDA;
    CHECK(plasma_pin_router_encode_route(s, 0xF, &p) == PLASMA_PR_OK);
    CHECK(p == (UINT64_C(0xD) << 44 | 0x1132u));
    CHECK(plasma_pin_router_decode_route(p, back) == PLASMA_PR_OK && !memcmp(s, back, sizeof s));
    CHECK(plasma_pin_router_validate_route(p, 0xF) == PLASMA_PR_OK);
    CHECK(plasma_pin_router_encode_route(s, 0x7, &p) == PLASMA_PR_ENDPOINT_DISABLED);
    s[11] = 14;
    CHECK(plasma_pin_router_encode_route(s, 0xF, &p) == PLASMA_PR_INVALID_SELECTOR);
    s[11] = PLASMA_PR_SEL_SWCLK;
    CHECK(plasma_pin_router_encode_route(s, 0xF, &p) == PLASMA_PR_DUPLICATE_ENDPOINT);
    CHECK(plasma_pin_router_validate_route(UINT64_C(1) << 48, 0xF) == PLASMA_PR_BAD_ARG);
    CHECK(plasma_pin_router_validate_route(UINT64_C(0xF), 0xF) == PLASMA_PR_INVALID_SELECTOR);
    CHECK(plasma_pin_router_validate_route(0, 0x1) == PLASMA_PR_OK);
}

/* T01/T02: ABI 2.0 identity; ABI 1.x (state-dependent SLVERR) refused. */
static void test_admit(void)
{
    struct model m;
    struct plasma_pin_router r;
    struct plasma_pin_router_io io = { &m, rd, wr };
    uint32_t v;
    model_reset(&m);
    CHECK(plasma_pin_router_init(&r, &io, 1, BASE + 4u, 8) == PLASMA_PR_BAD_ARG);
    CHECK(plasma_pin_router_init(&r, &io, 0, BASE, 8) == PLASMA_PR_BAD_ARG);
    CHECK(plasma_pin_router_init(&r, &io, 1, BASE, 0) == PLASMA_PR_BAD_ARG);
    CHECK(plasma_pin_router_init(&r, &io, 1, BASE, 8) == PLASMA_PR_OK);
    CHECK(plasma_pin_router_read_status(&r, &v) == PLASMA_PR_NOT_ADMITTED);
    m.magic = 0x12345678u;
    CHECK(plasma_pin_router_admit(&r) == PLASMA_PR_IDENTITY);
    m.magic = PLASMA_PR_MAGIC; m.version = 0x00010000u;
    CHECK(plasma_pin_router_admit(&r) == PLASMA_PR_ABI);
    m.version = 0x00030000u;
    CHECK(plasma_pin_router_admit(&r) == PLASMA_PR_ABI);
    m.version = 0x00020003u; m.cap = 0x10u;
    CHECK(plasma_pin_router_admit(&r) == PLASMA_PR_CAPABILITY);
    m.cap = 0;
    CHECK(plasma_pin_router_admit(&r) == PLASMA_PR_CAPABILITY);
    m.cap = 0xF; m.seq = 0x41u; m.result = 0x41u;
    CHECK(plasma_pin_router_admit(&r) == PLASMA_PR_OK && r.capability == 0xF && r.seq == 0x41u);
    CHECK(m.writes == 0); /* admission is read-only */
}

static void test_reset_state_read_only(void)
{
    struct model m;
    struct plasma_pin_router r = fresh(&m);
    uint64_t a = 1, s = 1;
    uint32_t oe = 1, lock = 1, st = 9, dir = 1, out = 1, od = 1, in = 1;
    lose_permit(&m); /* physical HIL: PERMIT unconnected = low */
    CHECK(plasma_pin_router_read_active(&r, &a) == 0 && a == 0);
    CHECK(plasma_pin_router_read_shadow(&r, &s) == 0 && s == 0);
    CHECK(plasma_pin_router_read_pad_oe(&r, &oe) == 0 && oe == 0);
    CHECK(plasma_pin_router_read_native_lock(&r, &lock) == 0 && lock == 0);
    CHECK(plasma_pin_router_read_status(&r, &st) == 0 && !(st & PLASMA_PR_STATUS_SAFE) &&
          (st & 0x7u) == 0);
    CHECK(plasma_pin_router_gpio_state(&r, &dir, &out, &od) == 0 && !dir && !out && !od);
    CHECK(plasma_pin_router_gpio_read(&r, &in) == 0 && in == 0);
    CHECK(m.writes == 0 && m.slverr == 0);
}

static void test_shadow_without_permit_then_cleanup(void)
{
    struct model m;
    struct plasma_pin_router r = fresh(&m);
    struct plasma_pin_router_cleanup c;
    uint64_t s = 0;
    lose_permit(&m);
    CHECK(plasma_pin_router_stage_route(&r, UINT64_C(0xABCDEF12345)) == PLASMA_PR_INVALID_SELECTOR);
    CHECK(m.writes == 0);
    CHECK(plasma_pin_router_stage_route(&r, 0x32u) == PLASMA_PR_OK);
    CHECK(plasma_pin_router_read_shadow(&r, &s) == 0 && s == 0x32u);
    CHECK(m.active == 0 && m.slverr == 0);
    CHECK(plasma_pin_router_safe_cleanup(&r, &c) == PLASMA_PR_OK);
    CHECK(c.writes == 2 && c.shadow == 0 && c.active == 0 && m.slverr == 0);
    /* Cleanup on already-clean state issues no write at all. */
    CHECK(plasma_pin_router_safe_cleanup(&r, &c) == PLASMA_PR_OK && c.writes == 0);
}

static void test_commit_gpio_lease_cleanup(void)
{
    struct model m;
    struct plasma_pin_router r = fresh(&m);
    struct plasma_pin_router_cleanup c;
    uint8_t sel[PLASMA_PR_PADS] = {0};
    uint64_t route = 0, a = 0;
    uint32_t st = 0;
    sel[0] = PLASMA_PR_SEL_GPIO; sel[1] = PLASMA_PR_SEL_UART_TX; sel[2] = PLASMA_PR_SEL_UART_RX;
    CHECK(plasma_pin_router_encode_route(sel, r.capability, &route) == 0);
    CHECK(plasma_pin_router_stage_route(&r, route) == 0);
    CHECK(plasma_pin_router_commit(&r, &st) == 0 && (st & 0x7u) == PLASMA_PR_STATUS_DONE);
    CHECK(PLASMA_PR_STATUS_COMMIT_TAG(st) == r.seq && r.commit_status == st);
    CHECK(plasma_pin_router_read_active(&r, &a) == 0 && a == route);
    CHECK(plasma_pin_router_gpio_configure(&r, 0x1, 0x1, 0) == 0);
    CHECK(m.dir == 1 && m.out == 1);
    CHECK(plasma_pin_router_gpio_configure(&r, 0x1000, 0, 0) == PLASMA_PR_BAD_ARG);
    CHECK(plasma_pin_router_lease_acquire(&r) == 0 && m.lock == 1);
    CHECK(plasma_pin_router_lease_acquire(&r) == PLASMA_PR_LEASE_STATE);
    /* Held lease: staging/commit/GPIO are refused before any write. */
    CHECK(plasma_pin_router_stage_route(&r, 0) == PLASMA_PR_BUSY);
    CHECK(plasma_pin_router_commit(&r, &st) == PLASMA_PR_BUSY);
    CHECK(plasma_pin_router_gpio_configure(&r, 0, 0, 0) == PLASMA_PR_BUSY);
    CHECK(m.slverr == 0 && m.rejected == 0);
    CHECK(plasma_pin_router_safe_cleanup(&r, &c) == 0);
    CHECK(m.lock == 0 && m.dir == 0 && m.shadow == 0 && m.active == 0 && m.slverr == 0);
    CHECK(c.writes == 5); /* lock, dir, shadow lo/hi, commit */
    CHECK(plasma_pin_router_lease_release(&r) == 0); /* release is idempotent */
}

static void test_lease_requires_committed_route(void)
{
    struct model m;
    struct plasma_pin_router r = fresh(&m);
    CHECK(plasma_pin_router_lease_acquire(&r) == PLASMA_PR_LEASE_STATE);
    CHECK(m.writes == 0);
    m.cap = 0x1;
    CHECK(plasma_pin_router_admit(&r) == 0);
    CHECK(plasma_pin_router_lease_acquire(&r) == PLASMA_PR_CAPABILITY); /* SWD-only */
}

/* B1: dynamic refusals are receipts (context stays usable), never transport
 * errors; the state may change between any precheck and the write. */
static void test_functional_rejection_is_not_poison(void)
{
    struct model m;
    struct plasma_pin_router r = fresh(&m);
    struct plasma_pin_router_cleanup c;
    uint32_t st = 0;
    /* Precheck sees effective safety absent: no write at all. */
    lose_permit(&m);
    CHECK(plasma_pin_router_commit(&r, &st) == PLASMA_PR_SAFETY && m.writes == 0);
    CHECK(plasma_pin_router_gpio_configure(&r, 1, 0, 0) == PLASMA_PR_SAFETY && m.writes == 0);
    CHECK(!r.poisoned && m.slverr == 0);

    /* R05/R06: PERMIT drops after the SAFE precheck and before COMMIT. */
    r = fresh(&m);
    CHECK(plasma_pin_router_stage_route(&r, 0x32u) == 0);
    m.lose_before = 0x048u;
    CHECK(plasma_pin_router_commit(&r, &st) == PLASMA_PR_SAFETY);
    CHECK(!r.poisoned && m.slverr == 0 && m.rejected == 1 && m.active == 0);
    CHECK(PLASMA_PR_RESULT_REASON(r.last_result) == PLASMA_PR_REASON_SAFETY);
    CHECK(PLASMA_PR_RESULT_OFFSET(r.last_result) == 0x048u);
    CHECK(plasma_pin_router_safe_cleanup(&r, &c) == 0 && c.shadow == 0); /* usable */

    /* R16/T24: GPIO sequence; DIR (written last) refused -> no output. */
    r = fresh(&m);
    m.lose_before = 0x010u;
    CHECK(plasma_pin_router_gpio_configure(&r, 1, 1, 0) == PLASMA_PR_SAFETY);
    CHECK(m.dir == 0 && m.out == 0 && !r.poisoned && m.slverr == 0);

    /* R14: cleanup observed DIR set, PERMIT drops before the clearing write. */
    r = fresh(&m);
    CHECK(plasma_pin_router_stage_route(&r, 0x1u) == 0 && plasma_pin_router_commit(&r, &st) == 0);
    CHECK(plasma_pin_router_gpio_configure(&r, 1, 1, 0) == 0);
    m.lose_before = 0x010u;
    CHECK(plasma_pin_router_safe_cleanup(&r, &c) == 0);
    CHECK(c.gpio_dir == 0 && c.active == 0 && c.pad_oe == 0 && c.shadow == 0);
    CHECK(!r.poisoned && m.slverr == 0 && m.rejected == 1);
    CHECK(c.writes == 3); /* DIR (refused), SHADOW lo/hi; no COMMIT: ACTIVE already 0 */

    /* R15: lease acquire raced by safety loss -> SAFETY, no lease. */
    r = fresh(&m);
    CHECK(plasma_pin_router_stage_route(&r, 4u) == 0 && plasma_pin_router_commit(&r, &st) == 0);
    m.lose_before = 0x050u;
    CHECK(plasma_pin_router_lease_acquire(&r) == PLASMA_PR_SAFETY && m.lock == 0 && !r.poisoned);

    /* SWD engine owns the Site: early BUSY without a write. */
    r = fresh(&m);
    m.site_busy = 1;
    CHECK(plasma_pin_router_stage_route(&r, 0x1u) == PLASMA_PR_BUSY && m.writes == 0);
}

/* R04/T23: SHADOW_LO accepted, SHADOW_HI refused -> partial SHADOW is
 * reported and can never be committed by this context. */
static void test_partial_staging(void)
{
    struct model m;
    struct plasma_pin_router r = fresh(&m);
    struct plasma_pin_router_cleanup c;
    const uint64_t route = (UINT64_C(0x1) << 40) | 0x1u;
    uint32_t st = 0;
    unsigned writes;
    m.busy_before = 0x104u;
    CHECK(plasma_pin_router_stage_route(&r, route) == PLASMA_PR_BUSY);
    CHECK(m.shadow == 0x1u && !r.poisoned && r.staged == 0);
    m.site_busy = 0;
    writes = m.writes;
    CHECK(plasma_pin_router_commit(&r, &st) == PLASMA_PR_READBACK && m.writes == writes);
    CHECK(m.active == 0);
    CHECK(plasma_pin_router_safe_cleanup(&r, &c) == 0 && c.shadow == 0);
    /* A complete stage afterwards commits normally. */
    CHECK(plasma_pin_router_stage_route(&r, route) == 0);
    CHECK(plasma_pin_router_commit(&r, &st) == 0 && m.active == route);
}

static void test_unknown_outcomes_poison(void)
{
    struct model m;
    struct plasma_pin_router r = fresh(&m);
    uint32_t st = 0;
    /* T29: true transport failure (bus error) -> IO_UNCERTAIN, poisoned. */
    m.transport_fail = 1;
    CHECK(plasma_pin_router_stage_route(&r, 0x1u) == PLASMA_PR_IO_UNCERTAIN && r.poisoned);
    CHECK(plasma_pin_router_read_status(&r, &st) == PLASMA_PR_IO_UNCERTAIN);
    CHECK(plasma_pin_router_admit(&r) == PLASMA_PR_IO_UNCERTAIN);

    /* T30: the write's receipt never appears -> unknown, poisoned. */
    r = fresh(&m);
    m.drop_receipt = 1;
    CHECK(plasma_pin_router_stage_route(&r, 0x1u) == PLASMA_PR_IO_UNCERTAIN && r.poisoned);
    CHECK(m.writes == 1); /* no blind retry */

    /* A foreign writer between our write and its receipt -> unknown. */
    r = fresh(&m);
    m.foreign_write = 1;
    CHECK(plasma_pin_router_stage_route(&r, 0x1u) == PLASMA_PR_IO_UNCERTAIN && r.poisoned);

    /* A real access error (malformed for this Image) stays fatal. */
    r = fresh(&m);
    m.native_caps = 0;
    m.status = PLASMA_PR_STATUS_DONE;
    CHECK(plasma_pin_router_lease_acquire(&r) == PLASMA_PR_IO_UNCERTAIN && r.poisoned);
    CHECK(m.slverr == 1 && m.last_bad == BASE + 0x50u);
}

/* T17/T18/T20: the commit result is the one of THIS COMMIT. */
static void test_commit_result_freshness(void)
{
    struct model m;
    struct plasma_pin_router r = fresh(&m);
    uint32_t st = 0;
    m.commit_result = 2;          /* never completes: bounded, unknown */
    CHECK(plasma_pin_router_stage_route(&r, 0x1u) == 0);
    CHECK(plasma_pin_router_commit(&r, &st) == PLASMA_PR_TIMEOUT && (st & PLASMA_PR_STATUS_BUSY));
    CHECK(m.reads < 60);

    r = fresh(&m);
    m.commit_result = 1;          /* mux reports commit_error */
    CHECK(plasma_pin_router_stage_route(&r, 0x1u) == 0);
    CHECK(plasma_pin_router_commit(&r, &st) == PLASMA_PR_REJECTED && (st & PLASMA_PR_STATUS_ERROR));
    CHECK(r.commit_status == 0);

    /* DONE carrying an older COMMIT's tag is never this commit's success. */
    r = fresh(&m);
    CHECK(plasma_pin_router_stage_route(&r, 0x1u) == 0);
    m.freeze_tag = 1; m.tag = 0x77u;
    CHECK(plasma_pin_router_commit(&r, &st) == PLASMA_PR_READBACK && r.commit_status == 0);

    /* Safety lost after an earlier DONE: the next commit is SAFETY. */
    r = fresh(&m);
    CHECK(plasma_pin_router_stage_route(&r, 0x1u) == 0);
    CHECK(plasma_pin_router_commit(&r, &st) == 0);
    lose_permit(&m);
    CHECK(plasma_pin_router_commit(&r, &st) == PLASMA_PR_SAFETY);

    r = fresh(&m);
    m.shadow = 0xEu; /* illegal staged SHADOW from elsewhere: refused before COMMIT */
    CHECK(plasma_pin_router_commit(&r, &st) == PLASMA_PR_INVALID_SELECTOR && m.writes == 0);
    r = fresh(&m);
    m.shadow = 0x1u; /* legal but not staged by this context: no COMMIT */
    CHECK(plasma_pin_router_commit(&r, &st) == PLASMA_PR_READBACK && m.writes == 0);

    r = fresh(&m);
    m.status = PLASMA_PR_STATUS_BUSY; m.commit_result = 2;
    CHECK(plasma_pin_router_safe_cleanup(&r, NULL) == PLASMA_PR_BUSY && m.writes == 0);
}

int main(void)
{
    test_codec();
    test_admit();
    test_reset_state_read_only();
    test_shadow_without_permit_then_cleanup();
    test_commit_gpio_lease_cleanup();
    test_lease_requires_committed_route();
    test_functional_rejection_is_not_poison();
    test_partial_staging();
    test_unknown_outcomes_poison();
    test_commit_result_freshness();
    printf("Pin Router C host-only PASS\n");
    return 0;
}
