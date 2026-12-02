/* SPDX-License-Identifier: GPL-2.0-or-later */
#include "plasma_pin_router.h"

#include <stddef.h>
#include <string.h>

#define PR_ROUTE_MASK ((UINT64_C(1) << 48) - 1u)

static uint32_t endpoint_capability(uint8_t selector)
{
    if (selector == PLASMA_PR_SEL_SWCLK || selector == PLASMA_PR_SEL_SWDIO)
        return PLASMA_PR_CAP_SWD;
    if (selector >= PLASMA_PR_SEL_UART_TX && selector <= PLASMA_PR_SEL_UART_CTS)
        return PLASMA_PR_CAP_UART;
    if (selector >= PLASMA_PR_SEL_SPI_SCK && selector <= PLASMA_PR_SEL_SPI_CS)
        return PLASMA_PR_CAP_SPI;
    if (selector == PLASMA_PR_SEL_IIC_SCL || selector == PLASMA_PR_SEL_IIC_SDA)
        return PLASMA_PR_CAP_IIC;
    return 0;
}

static int rd(struct plasma_pin_router *router, uint32_t offset, uint32_t *value)
{
    if (router->poisoned)
        return PLASMA_PR_IO_UNCERTAIN;
    router->reads++;
    if (router->io.read32(router->io.context, router->base + offset, value) != 0) {
        router->poisoned = 1;
        return PLASMA_PR_IO_UNCERTAIN;
    }
    return PLASMA_PR_OK;
}

static int poison(struct plasma_pin_router *router)
{
    router->poisoned = 1;
    return PLASMA_PR_IO_UNCERTAIN;
}

/* ABI 2.0 rejection: the hardware changed nothing. SAFETY dominates. */
static int rejection(uint32_t result)
{
    const uint32_t reason = PLASMA_PR_RESULT_REASON(result);
    if (reason & PLASMA_PR_REASON_SAFETY)
        return PLASMA_PR_SAFETY;
    if (reason & PLASMA_PR_REASON_STATE)
        return PLASMA_PR_LEASE_STATE;
    if (reason & (PLASMA_PR_REASON_SITE_BUSY | PLASMA_PR_REASON_NATIVE_LOCK |
                  PLASMA_PR_REASON_INFLIGHT))
        return PLASMA_PR_BUSY;
    return PLASMA_PR_REJECTED;
}

/* One write and its own receipt. A transport error, or a receipt that is not
 * the next SEQ for exactly this offset (lost write, foreign writer, reload),
 * is an unknown outcome: poison, never retry. */
static int wr(struct plasma_pin_router *router, uint32_t offset, uint32_t value)
{
    uint32_t result = 0, expected;
    int rc;
    if (router->poisoned)
        return PLASMA_PR_IO_UNCERTAIN;
    router->writes++;
    if (router->io.write32(router->io.context, router->base + offset, value) != 0)
        return poison(router);
    if ((rc = rd(router, PLASMA_PR_REG_RESULT, &result)) != PLASMA_PR_OK)
        return rc;
    expected = (router->seq + 1u) & 0xFFu;
    if (PLASMA_PR_RESULT_SEQ(result) != expected ||
        PLASMA_PR_RESULT_OFFSET(result) != offset ||
        (result & PLASMA_PR_RESULT_RESERVED) != 0u ||
        ((result & PLASMA_PR_RESULT_ACCEPTED) != 0u) ==
            (PLASMA_PR_RESULT_REASON(result) != 0u))
        return poison(router);
    router->seq = expected;
    router->last_result = result;
    return (result & PLASMA_PR_RESULT_ACCEPTED) ? PLASMA_PR_OK : rejection(result);
}

static int rd64(struct plasma_pin_router *router, uint32_t offset, uint64_t *value)
{
    uint32_t lo = 0, hi = 0;
    int rc = rd(router, offset, &lo);
    if (rc == PLASMA_PR_OK)
        rc = rd(router, offset + 4u, &hi);
    if (rc == PLASMA_PR_OK) {
        if (hi > 0xFFFFu)
            return poison(router); /* reserved bits: not this ABI's window */
        *value = ((uint64_t)hi << 32) | lo;
    }
    return rc;
}

static int ready(struct plasma_pin_router *router)
{
    if (router == NULL || router->io.read32 == NULL || router->io.write32 == NULL)
        return PLASMA_PR_BAD_ARG;
    if (router->poisoned)
        return PLASMA_PR_IO_UNCERTAIN;
    return router->admitted ? PLASMA_PR_OK : PLASMA_PR_NOT_ADMITTED;
}

unsigned plasma_pin_router_layout(unsigned which)
{
    return which == 0u ? (unsigned)sizeof(struct plasma_pin_router)
         : which == 1u ? (unsigned)sizeof(struct plasma_pin_router_cleanup) : 0u;
}

int plasma_pin_router_init(struct plasma_pin_router *router,
                           const struct plasma_pin_router_io *io,
                           uint32_t site_id, uint32_t base, uint32_t max_polls)
{
    if (router == NULL || io == NULL || io->read32 == NULL || io->write32 == NULL ||
        site_id == 0u || (base & (PLASMA_PR_WINDOW - 1u)) != 0u ||
        max_polls == 0u || max_polls > 1000000u)
        return PLASMA_PR_BAD_ARG;
    memset(router, 0, sizeof(*router));
    router->io = *io;
    router->site_id = site_id;
    router->base = base;
    router->max_polls = max_polls;
    return PLASMA_PR_OK;
}

int plasma_pin_router_admit(struct plasma_pin_router *router)
{
    uint32_t magic = 0, version = 0, capability = 0, result = 0;
    int rc;
    if (router == NULL || router->io.read32 == NULL)
        return PLASMA_PR_BAD_ARG;
    router->admitted = 0;
    if ((rc = rd(router, PLASMA_PR_REG_MAGIC, &magic)) != PLASMA_PR_OK)
        return rc;
    if (magic != PLASMA_PR_MAGIC)
        return PLASMA_PR_IDENTITY;
    if ((rc = rd(router, PLASMA_PR_REG_VERSION, &version)) != PLASMA_PR_OK)
        return rc;
    if ((version >> 16) != PLASMA_PR_ABI_MAJOR)
        return PLASMA_PR_ABI;
    if ((rc = rd(router, PLASMA_PR_REG_CAPABILITY, &capability)) != PLASMA_PR_OK)
        return rc;
    if (capability == 0u || (capability & ~UINT32_C(0xF)) != 0u)
        return PLASMA_PR_CAPABILITY;
    if ((rc = rd(router, PLASMA_PR_REG_RESULT, &result)) != PLASMA_PR_OK)
        return rc;
    router->seq = PLASMA_PR_RESULT_SEQ(result);
    router->last_result = result;
    router->commit_status = 0;
    router->staged = 0;
    router->version = version;
    router->capability = capability;
    router->admitted = 1;
    return PLASMA_PR_OK;
}

int plasma_pin_router_decode_route(uint64_t packed, uint8_t selectors[PLASMA_PR_PADS])
{
    unsigned pad;
    if (selectors == NULL || (packed & ~PR_ROUTE_MASK) != 0u)
        return PLASMA_PR_BAD_ARG;
    for (pad = 0; pad < PLASMA_PR_PADS; pad++)
        selectors[pad] = (uint8_t)((packed >> (4u * pad)) & 0xFu);
    return PLASMA_PR_OK;
}

int plasma_pin_router_encode_route(const uint8_t selectors[PLASMA_PR_PADS],
                                   uint32_t capability, uint64_t *packed)
{
    uint32_t seen = 0;
    uint64_t value = 0;
    unsigned pad;
    if (selectors == NULL || packed == NULL)
        return PLASMA_PR_BAD_ARG;
    for (pad = 0; pad < PLASMA_PR_PADS; pad++) {
        uint8_t selector = selectors[pad];
        if (selector > PLASMA_PR_SEL_LAST)
            return PLASMA_PR_INVALID_SELECTOR;
        if (selector >= PLASMA_PR_SEL_SWCLK) {
            if ((endpoint_capability(selector) & capability) == 0u)
                return PLASMA_PR_ENDPOINT_DISABLED;
            if (seen & (UINT32_C(1) << selector))
                return PLASMA_PR_DUPLICATE_ENDPOINT;
            seen |= UINT32_C(1) << selector;
        }
        value |= (uint64_t)selector << (4u * pad);
    }
    *packed = value;
    return PLASMA_PR_OK;
}

int plasma_pin_router_validate_route(uint64_t packed, uint32_t capability)
{
    uint8_t selectors[PLASMA_PR_PADS];
    uint64_t again = 0;
    int rc = plasma_pin_router_decode_route(packed, selectors);
    if (rc != PLASMA_PR_OK)
        return rc;
    return plasma_pin_router_encode_route(selectors, capability, &again);
}

int plasma_pin_router_read_status(struct plasma_pin_router *router, uint32_t *status)
{
    int rc = ready(router);
    if (rc == PLASMA_PR_OK && status == NULL)
        rc = PLASMA_PR_BAD_ARG;
    return rc == PLASMA_PR_OK ? rd(router, PLASMA_PR_REG_STATUS, status) : rc;
}

int plasma_pin_router_read_shadow(struct plasma_pin_router *router, uint64_t *packed)
{
    int rc = ready(router);
    if (rc == PLASMA_PR_OK && packed == NULL)
        rc = PLASMA_PR_BAD_ARG;
    return rc == PLASMA_PR_OK ? rd64(router, PLASMA_PR_REG_SHADOW_LO, packed) : rc;
}

int plasma_pin_router_read_active(struct plasma_pin_router *router, uint64_t *packed)
{
    int rc = ready(router);
    if (rc == PLASMA_PR_OK && packed == NULL)
        rc = PLASMA_PR_BAD_ARG;
    return rc == PLASMA_PR_OK ? rd64(router, PLASMA_PR_REG_ACTIVE_LO, packed) : rc;
}

int plasma_pin_router_read_pad_oe(struct plasma_pin_router *router, uint32_t *pad_oe)
{
    int rc = ready(router);
    if (rc == PLASMA_PR_OK && pad_oe == NULL)
        rc = PLASMA_PR_BAD_ARG;
    return rc == PLASMA_PR_OK ? rd(router, PLASMA_PR_REG_PAD_OE, pad_oe) : rc;
}

int plasma_pin_router_read_native_lock(struct plasma_pin_router *router, uint32_t *lock)
{
    int rc = ready(router);
    if (rc == PLASMA_PR_OK && lock == NULL)
        rc = PLASMA_PR_BAD_ARG;
    return rc == PLASMA_PR_OK ? rd(router, PLASMA_PR_REG_NATIVE_LOCK, lock) : rc;
}

int plasma_pin_router_gpio_read(struct plasma_pin_router *router, uint32_t *gpio_in)
{
    int rc = ready(router);
    if (rc == PLASMA_PR_OK && gpio_in == NULL)
        rc = PLASMA_PR_BAD_ARG;
    return rc == PLASMA_PR_OK ? rd(router, PLASMA_PR_REG_GPIO_IN, gpio_in) : rc;
}

int plasma_pin_router_gpio_state(struct plasma_pin_router *router, uint32_t *dir,
                                 uint32_t *out, uint32_t *od)
{
    int rc = ready(router);
    if (rc == PLASMA_PR_OK && (dir == NULL || out == NULL || od == NULL))
        rc = PLASMA_PR_BAD_ARG;
    if (rc == PLASMA_PR_OK)
        rc = rd(router, PLASMA_PR_REG_GPIO_DIR, dir);
    if (rc == PLASMA_PR_OK)
        rc = rd(router, PLASMA_PR_REG_GPIO_OUT, out);
    if (rc == PLASMA_PR_OK)
        rc = rd(router, PLASMA_PR_REG_GPIO_OD, od);
    return rc;
}

/* Early refusal without a write (observability only: the receipt of the
 * write itself is what decides, the state may change right after this). */
static int idle_unlocked(struct plasma_pin_router *router, int need_safe, uint32_t *status_out)
{
    uint32_t status = 0, lock = 0;
    int rc = rd(router, PLASMA_PR_REG_STATUS, &status);
    if (rc == PLASMA_PR_OK)
        rc = rd(router, PLASMA_PR_REG_NATIVE_LOCK, &lock);
    if (rc != PLASMA_PR_OK)
        return rc;
    if (status_out != NULL)
        *status_out = status;
    if (need_safe && !(status & PLASMA_PR_STATUS_SAFE))
        return PLASMA_PR_SAFETY;
    return ((status & (PLASMA_PR_STATUS_BUSY | PLASMA_PR_STATUS_SITE_BUSY)) || lock)
               ? PLASMA_PR_BUSY : PLASMA_PR_OK;
}

/* A readback mismatch after an accepted write is a safety event when the
 * effective safety is gone (the RTL cleared the state): report SAFETY. */
static int classify_readback(struct plasma_pin_router *router, int rc)
{
    uint32_t status = 0;
    if (rc != PLASMA_PR_READBACK)
        return rc;
    if (rd(router, PLASMA_PR_REG_STATUS, &status) != PLASMA_PR_OK)
        return PLASMA_PR_IO_UNCERTAIN;
    return (status & PLASMA_PR_STATUS_SAFE) ? PLASMA_PR_READBACK : PLASMA_PR_SAFETY;
}

/* Two 32-bit halves: a refusal between them leaves a partial SHADOW, which
 * is reported and can never be committed (staged stays invalid). */
static int write_shadow(struct plasma_pin_router *router, uint64_t packed)
{
    uint64_t readback = 0;
    int rc;
    router->staged = 0;
    rc = wr(router, PLASMA_PR_REG_SHADOW_LO, (uint32_t)packed);
    if (rc == PLASMA_PR_OK)
        rc = wr(router, PLASMA_PR_REG_SHADOW_HI, (uint32_t)(packed >> 32));
    if (rc == PLASMA_PR_OK)
        rc = rd64(router, PLASMA_PR_REG_SHADOW_LO, &readback);
    if (rc == PLASMA_PR_OK && readback != packed)
        rc = PLASMA_PR_READBACK;
    if (rc == PLASMA_PR_OK)
        router->staged = packed | PLASMA_PR_STAGED_VALID;
    return rc;
}

int plasma_pin_router_stage_route(struct plasma_pin_router *router, uint64_t packed)
{
    int rc = ready(router);
    if (rc == PLASMA_PR_OK)
        rc = plasma_pin_router_validate_route(packed, router->capability);
    if (rc == PLASMA_PR_OK)
        rc = idle_unlocked(router, 0, NULL);
    return rc == PLASMA_PR_OK ? write_shadow(router, packed) : rc;
}

int plasma_pin_router_commit(struct plasma_pin_router *router, uint32_t *final_status)
{
    uint64_t shadow = 0, active = 0;
    uint32_t status = 0, before = 0, tag = 0, polls;
    int rc = ready(router);
    if (rc == PLASMA_PR_OK)
        rc = idle_unlocked(router, 1, &before);
    if (rc == PLASMA_PR_OK)
        rc = rd64(router, PLASMA_PR_REG_SHADOW_LO, &shadow);
    if (rc == PLASMA_PR_OK)
        rc = plasma_pin_router_validate_route(shadow, router->capability);
    if (rc == PLASMA_PR_OK && router->staged != (shadow | PLASMA_PR_STAGED_VALID))
        rc = PLASMA_PR_READBACK;    /* partial / foreign SHADOW: no COMMIT */
    if (rc == PLASMA_PR_OK)
        rc = wr(router, PLASMA_PR_REG_COMMIT, 1u);
    if (rc == PLASMA_PR_OK)
        tag = router->seq;
    for (polls = 0; rc == PLASMA_PR_OK; polls++) {
        rc = rd(router, PLASMA_PR_REG_STATUS, &status);
        if (rc != PLASMA_PR_OK)
            break;
        if (PLASMA_PR_STATUS_COMMIT_TAG(status) != tag) {
            rc = PLASMA_PR_READBACK;    /* not this COMMIT's result */
        } else if (!(status & PLASMA_PR_STATUS_SAFE)) {
            /* Safety lost at any commit phase, even after a DONE this loop
             * had not observed yet (the loss clears DONE): never success. */
            rc = PLASMA_PR_SAFETY;
        } else if (status & PLASMA_PR_STATUS_BUSY) {
            if (polls + 1u >= router->max_polls)
                rc = PLASMA_PR_TIMEOUT; /* still in flight: unknown */
        } else if (status & PLASMA_PR_STATUS_ERROR) {
            rc = PLASMA_PR_REJECTED;
        } else if (status & PLASMA_PR_STATUS_DONE) {
            break;
        } else {
            rc = PLASMA_PR_READBACK;    /* ABI 2.0: impossible while SAFE */
        }
    }
    /* DONE is cleared by any safety loss, but a loss after DONE and before
     * this point must not pass on an old observation either. */
    if (rc == PLASMA_PR_OK &&
        (!(status & PLASMA_PR_STATUS_SAFE) ||
         PLASMA_PR_STATUS_SAFETY_GEN(status) != PLASMA_PR_STATUS_SAFETY_GEN(before)))
        rc = PLASMA_PR_SAFETY;
    if (rc == PLASMA_PR_OK)
        rc = rd64(router, PLASMA_PR_REG_ACTIVE_LO, &active);
    if (rc == PLASMA_PR_OK && active != shadow)
        rc = classify_readback(router, PLASMA_PR_READBACK);
    if (rc == PLASMA_PR_OK)
        router->commit_status = status;
    if (final_status != NULL)
        *final_status = status;
    return rc;
}

int plasma_pin_router_gpio_configure(struct plasma_pin_router *router, uint32_t dir,
                                     uint32_t out, uint32_t od)
{
    uint32_t rdir = 0, rout = 0, rod = 0;
    int rc = ready(router);
    if (rc == PLASMA_PR_OK &&
        ((dir | out | od) & ~PLASMA_PR_PAD_MASK) != 0u)
        rc = PLASMA_PR_BAD_ARG;
    if (rc == PLASMA_PR_OK)
        rc = idle_unlocked(router, 1, NULL);
    if (rc == PLASMA_PR_OK)
        rc = wr(router, PLASMA_PR_REG_GPIO_OUT, out);
    if (rc == PLASMA_PR_OK)
        rc = wr(router, PLASMA_PR_REG_GPIO_OD, od);
    if (rc == PLASMA_PR_OK)
        rc = wr(router, PLASMA_PR_REG_GPIO_DIR, dir);
    if (rc == PLASMA_PR_OK)
        rc = plasma_pin_router_gpio_state(router, &rdir, &rout, &rod);
    if (rc == PLASMA_PR_OK && (rdir != dir || rout != out || rod != od))
        rc = classify_readback(router, PLASMA_PR_READBACK);
    return rc;
}

int plasma_pin_router_lease_acquire(struct plasma_pin_router *router)
{
    uint32_t status = 0, lock = 0;
    int rc = ready(router);
    if (rc == PLASMA_PR_OK && (router->capability & PLASMA_PR_CAP_NATIVE) == 0u)
        rc = PLASMA_PR_CAPABILITY;
    if (rc == PLASMA_PR_OK)
        rc = rd(router, PLASMA_PR_REG_NATIVE_LOCK, &lock);
    if (rc == PLASMA_PR_OK && lock)
        rc = PLASMA_PR_LEASE_STATE;
    if (rc == PLASMA_PR_OK)
        rc = rd(router, PLASMA_PR_REG_STATUS, &status);
    if (rc == PLASMA_PR_OK && !(status & PLASMA_PR_STATUS_SAFE))
        rc = PLASMA_PR_SAFETY;
    if (rc == PLASMA_PR_OK &&
        (status & (PLASMA_PR_STATUS_BUSY | PLASMA_PR_STATUS_DONE | PLASMA_PR_STATUS_ERROR)) !=
            PLASMA_PR_STATUS_DONE)
        rc = PLASMA_PR_LEASE_STATE;
    if (rc == PLASMA_PR_OK)
        rc = wr(router, PLASMA_PR_REG_NATIVE_LOCK, 1u);
    if (rc == PLASMA_PR_OK)
        rc = rd(router, PLASMA_PR_REG_NATIVE_LOCK, &lock);
    if (rc == PLASMA_PR_OK && lock != 1u)
        rc = classify_readback(router, PLASMA_PR_READBACK);
    return rc;
}

int plasma_pin_router_lease_release(struct plasma_pin_router *router)
{
    uint32_t lock = 0;
    int rc = ready(router);
    if (rc == PLASMA_PR_OK)
        rc = wr(router, PLASMA_PR_REG_NATIVE_LOCK, 0u);
    if (rc == PLASMA_PR_OK)
        rc = rd(router, PLASMA_PR_REG_NATIVE_LOCK, &lock);
    if (rc == PLASMA_PR_OK && lock != 0u)
        rc = PLASMA_PR_READBACK;
    return rc;
}

/* A SAFETY rejection in cleanup means the RTL itself already cleared that
 * state; continue and let the final readback decide. Anything else stops. */
static int cleanup_step(int rc)
{
    return rc == PLASMA_PR_SAFETY ? PLASMA_PR_OK : rc;
}

/* PERMIT loss or FAULT already clears the lease, GPIO and ACTIVE in RTL.
 * Only state that is observed nonzero is written, every write is well
 * formed (AXI OKAY in any state) and the result is the final readback. */
int plasma_pin_router_safe_cleanup(struct plasma_pin_router *router,
                                   struct plasma_pin_router_cleanup *report)
{
    struct plasma_pin_router_cleanup r;
    uint32_t start_writes, status = 0, out = 0, od = 0;
    int rc = ready(router);
    if (rc != PLASMA_PR_OK)
        return rc;
    memset(&r, 0, sizeof(r));
    start_writes = router->writes;
    rc = rd(router, PLASMA_PR_REG_STATUS, &status);
    if (rc == PLASMA_PR_OK && (status & PLASMA_PR_STATUS_BUSY))
        rc = PLASMA_PR_BUSY;
    if (rc == PLASMA_PR_OK)
        rc = rd(router, PLASMA_PR_REG_NATIVE_LOCK, &r.native_lock);
    if (rc == PLASMA_PR_OK && r.native_lock)
        rc = cleanup_step(plasma_pin_router_lease_release(router));
    if (rc == PLASMA_PR_OK)
        rc = plasma_pin_router_gpio_state(router, &r.gpio_dir, &out, &od);
    if (rc == PLASMA_PR_OK && r.gpio_dir)
        rc = cleanup_step(wr(router, PLASMA_PR_REG_GPIO_DIR, 0u));
    if (rc == PLASMA_PR_OK)
        rc = rd64(router, PLASMA_PR_REG_ACTIVE_LO, &r.active);
    if (rc == PLASMA_PR_OK)
        rc = rd64(router, PLASMA_PR_REG_SHADOW_LO, &r.shadow);
    if (rc == PLASMA_PR_OK && (r.shadow || r.active))
        rc = write_shadow(router, 0u);
    /* Re-read ACTIVE: a safety loss since the first read already cleared it,
     * so no COMMIT is issued for a route the RTL dropped. */
    if (rc == PLASMA_PR_OK)
        rc = rd64(router, PLASMA_PR_REG_ACTIVE_LO, &r.active);
    if (rc == PLASMA_PR_OK && r.active)
        rc = cleanup_step(plasma_pin_router_commit(router, NULL));
    /* Final evidence. */
    if (rc == PLASMA_PR_OK)
        rc = rd(router, PLASMA_PR_REG_NATIVE_LOCK, &r.native_lock);
    if (rc == PLASMA_PR_OK)
        rc = rd(router, PLASMA_PR_REG_GPIO_DIR, &r.gpio_dir);
    if (rc == PLASMA_PR_OK)
        rc = rd64(router, PLASMA_PR_REG_SHADOW_LO, &r.shadow);
    if (rc == PLASMA_PR_OK)
        rc = rd64(router, PLASMA_PR_REG_ACTIVE_LO, &r.active);
    if (rc == PLASMA_PR_OK)
        rc = rd(router, PLASMA_PR_REG_PAD_OE, &r.pad_oe);
    if (rc == PLASMA_PR_OK)
        rc = rd(router, PLASMA_PR_REG_STATUS, &r.status);
    r.writes = router->writes - start_writes;
    if (rc == PLASMA_PR_OK &&
        (r.native_lock || r.gpio_dir || r.shadow || r.active || r.pad_oe))
        rc = PLASMA_PR_READBACK;
    if (report != NULL)
        *report = r;
    return rc;
}
