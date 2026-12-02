/* Host-only register model of site_pin_axi write admission (SLVERR rules). */
#include "../plasma_pin_router.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define BASE UINT32_C(0x43400000)

struct model {
    int permit, fault, site_busy, native_caps, commit_result; /* 0 ok,1 error,2 hang */
    uint32_t magic, version, cap, dir, out, od, in, pad_oe, lock, status;
    uint64_t shadow, active;
    unsigned reads, writes, slverr, polls_left;
    uint32_t last_bad;
};

#define CHECK(c) do { if (!(c)) { printf("FAIL %s:%d %s\n", __FILE__, __LINE__, #c); exit(1); } } while (0)

static void model_reset(struct model *m)
{
    memset(m, 0, sizeof(*m));
    m->magic = PLASMA_PR_MAGIC;
    m->version = 0x00010000u;
    m->cap = 0xFu;
    m->permit = 1;
}

static void lose_permit(struct model *m)
{
    m->permit = 0;
    m->dir = m->out = m->od = 0;
    m->lock = 0;
    m->status &= ~PLASMA_PR_STATUS_DONE;
    m->active = 0;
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
        *v = m->status; break;
    case 0x050: *v = m->lock; break;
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
    int busy = (m->status & PLASMA_PR_STATUS_BUSY) != 0;
    int out_ok = !m->site_busy && !m->lock && !busy && !m->fault && m->permit;
    int ok = 0;
    m->writes++;
    switch (a - BASE) {
    case 0x010: case 0x014: case 0x01C: ok = out_ok && v <= 0xFFFu; break;
    case 0x048: ok = out_ok && v == 1u; break;
    case 0x050: ok = v <= 1u && (!v || (m->native_caps && m->permit && !m->fault && !busy &&
                                        (m->status & PLASMA_PR_STATUS_DONE))); break;
    case 0x100: ok = !busy && !m->site_busy && !m->lock; break;
    case 0x104: ok = !busy && !m->site_busy && !m->lock && v <= 0xFFFFu; break;
    default: ok = 0;
    }
    if (!ok) { m->slverr++; m->last_bad = a; return -1; }
    switch (a - BASE) {
    case 0x010: m->dir = v; break;
    case 0x014: m->out = v; break;
    case 0x01C: m->od = v; break;
    case 0x048: m->status = PLASMA_PR_STATUS_BUSY; m->polls_left = 2; break;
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
    m.magic = PLASMA_PR_MAGIC; m.version = 0x00020000u;
    CHECK(plasma_pin_router_admit(&r) == PLASMA_PR_ABI);
    m.version = 0x00010003u; m.cap = 0x10u;
    CHECK(plasma_pin_router_admit(&r) == PLASMA_PR_CAPABILITY);
    m.cap = 0;
    CHECK(plasma_pin_router_admit(&r) == PLASMA_PR_CAPABILITY);
    m.cap = 0xF;
    CHECK(plasma_pin_router_admit(&r) == PLASMA_PR_OK && r.capability == 0xF);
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
    CHECK(plasma_pin_router_read_status(&r, &st) == 0 && st == 0);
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
    CHECK(plasma_pin_router_commit(&r, &st) == 0 && st == PLASMA_PR_STATUS_DONE);
    CHECK(plasma_pin_router_read_active(&r, &a) == 0 && a == route);
    CHECK(plasma_pin_router_gpio_configure(&r, 0x1, 0x1, 0) == 0);
    CHECK(m.dir == 1 && m.out == 1);
    CHECK(plasma_pin_router_gpio_configure(&r, 0x1000, 0, 0) == PLASMA_PR_BAD_ARG);
    CHECK(plasma_pin_router_lease_acquire(&r) == 0 && m.lock == 1);
    CHECK(plasma_pin_router_lease_acquire(&r) == PLASMA_PR_LEASE_STATE);
    /* Held lease: staging/commit/GPIO are refused before any SLVERR. */
    CHECK(plasma_pin_router_stage_route(&r, 0) == PLASMA_PR_BUSY);
    CHECK(plasma_pin_router_commit(&r, &st) == PLASMA_PR_BUSY);
    CHECK(plasma_pin_router_gpio_configure(&r, 0, 0, 0) == PLASMA_PR_BUSY);
    CHECK(m.slverr == 0);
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

static void test_rejections_poison(void)
{
    struct model m;
    struct plasma_pin_router r = fresh(&m);
    uint32_t st = 0;
    /* Commit without PERMIT: hardware SLVERR -> REJECTED, then poisoned. */
    lose_permit(&m);
    CHECK(plasma_pin_router_commit(&r, &st) == PLASMA_PR_REJECTED);
    CHECK(m.slverr == 1 && m.last_bad == BASE + 0x48u);
    CHECK(plasma_pin_router_read_status(&r, &st) == PLASMA_PR_IO_UNCERTAIN);
    CHECK(plasma_pin_router_admit(&r) == PLASMA_PR_IO_UNCERTAIN);

    r = fresh(&m);
    m.commit_result = 1; /* mux reports commit_error (e.g. site_busy) */
    CHECK(plasma_pin_router_stage_route(&r, 0x1u) == 0);
    CHECK(plasma_pin_router_commit(&r, &st) == PLASMA_PR_REJECTED && st == PLASMA_PR_STATUS_ERROR);

    r = fresh(&m);
    m.commit_result = 2; /* never completes: bounded poll */
    CHECK(plasma_pin_router_commit(&r, &st) == PLASMA_PR_TIMEOUT && (st & PLASMA_PR_STATUS_BUSY));
    CHECK(m.reads < 40);

    r = fresh(&m);
    m.fault = 1; /* GPIO with FAULT: SLVERR */
    CHECK(plasma_pin_router_gpio_configure(&r, 1, 0, 0) == PLASMA_PR_REJECTED);

    r = fresh(&m);
    m.shadow = 0xEu; /* illegal staged SHADOW from elsewhere: refused before COMMIT */
    CHECK(plasma_pin_router_commit(&r, &st) == PLASMA_PR_INVALID_SELECTOR && m.writes == 0);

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
    test_rejections_poison();
    printf("Pin Router C host-only PASS\n");
    return 0;
}
