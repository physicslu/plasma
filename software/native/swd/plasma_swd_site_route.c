/* SPDX-License-Identifier: GPL-2.0-or-later
 * ONE ABI-v5 SWD Site lifecycle; see plasma_swd_site_route.h.
 * Register algorithms stay in plasma_swd_fifo_core.c and plasma_pin_router.c.
 */
#include "plasma_swd_site_route.h"

#include <stddef.h>
#include <string.h>

unsigned plasma_swd_site_route_layout(unsigned which)
{
    return which == 0u ? (unsigned)sizeof(struct plasma_swd_site_route_report) : 0u;
}

int plasma_swd_route_check(uint64_t route)
{
    uint8_t selectors[PLASMA_PR_PADS];
    unsigned pad, swclk = 0, swdio = 0;
    int rc = plasma_pin_router_validate_route(route, PLASMA_PR_CAP_SWD);
    if (rc != PLASMA_PR_OK)
        return rc;
    rc = plasma_pin_router_decode_route(route, selectors);
    if (rc != PLASMA_PR_OK)
        return rc;
    for (pad = 0; pad < PLASMA_PR_PADS; pad++) {
        if (selectors[pad] == PLASMA_PR_SEL_SWCLK)
            swclk++;
        else if (selectors[pad] == PLASMA_PR_SEL_SWDIO)
            swdio++;
        else if (selectors[pad] != PLASMA_PR_SEL_DISABLED)
            return PLASMA_PR_INVALID_SELECTOR; /* GPIO or a native endpoint */
    }
    return swclk == 1u && swdio == 1u ? PLASMA_PR_OK : PLASMA_PR_ENDPOINT_DISABLED;
}

static int fail(struct plasma_swd_site_route_report *r, int stage, int swd_rc)
{
    r->stage = stage;
    r->swd_rc = swd_rc;
    return swd_rc;
}

static void observe(struct plasma_pin_router *router,
                    struct plasma_swd_site_route_report *r)
{
    /* Best-effort final evidence; a poisoned router performs no access. */
    (void)plasma_pin_router_read_active(router, &r->active);
    (void)plasma_pin_router_read_pad_oe(router, &r->pad_oe);
    (void)plasma_pin_router_read_native_lock(router, &r->native_lock);
    (void)plasma_pin_router_read_status(router, &r->status);
}

/* MODE_OFF is proven here; clear only what this attempt may have left. */
static void undo_route(struct plasma_pin_router *router,
                       struct plasma_swd_site_route_report *r)
{
    struct plasma_pin_router_cleanup c;
    if (router->poisoned)
        return; /* SLVERR / uncertain access: no further MMIO, never retry */
    if (plasma_pin_router_safe_cleanup(router, &c) == PLASMA_PR_OK) {
        r->active = c.active;
        r->pad_oe = c.pad_oe;
        r->native_lock = c.native_lock;
        r->status = c.status;
    }
}

static int prepare_route(struct plasma_pin_router *router, uint64_t route,
                         struct plasma_swd_site_route_report *r)
{
    struct plasma_pin_router_cleanup stale;
    uint32_t status = 0, lock = 0, dir = 0, out = 0, od = 0, pad_oe = 0;
    uint64_t active = 0, shadow = 0;
    int rc;

    if ((rc = plasma_pin_router_admit(router)) != PLASMA_PR_OK ||
        (router->capability & PLASMA_PR_CAP_SWD) == 0u) {
        r->router_rc = rc != PLASMA_PR_OK ? rc : PLASMA_PR_CAPABILITY;
        return fail(r, PLASMA_SWD_ROUTE_STAGE_IDENTITY, PLASMA_SWD_UNSUPPORTED);
    }
    if ((rc = plasma_pin_router_validate_route(route, router->capability)) != PLASMA_PR_OK ||
        (rc = plasma_swd_route_check(route)) != PLASMA_PR_OK) {
        r->router_rc = rc;
        return fail(r, PLASMA_SWD_ROUTE_STAGE_ROUTE, PLASMA_SWD_BAD_ARG);
    }
    /* Only state that SWD itself never creates is a refusal: an in-flight
     * commit, a native lease or a GPIO output belongs to someone else. */
    if ((rc = plasma_pin_router_read_status(router, &status)) != PLASMA_PR_OK ||
        (rc = plasma_pin_router_read_native_lock(router, &lock)) != PLASMA_PR_OK ||
        (rc = plasma_pin_router_gpio_state(router, &dir, &out, &od)) != PLASMA_PR_OK ||
        (rc = plasma_pin_router_read_active(router, &active)) != PLASMA_PR_OK ||
        (rc = plasma_pin_router_read_shadow(router, &shadow)) != PLASMA_PR_OK) {
        r->router_rc = rc;
        return fail(r, PLASMA_SWD_ROUTE_STAGE_PRECHECK, PLASMA_SWD_IO_UNCERTAIN);
    }
    r->status = status;
    if (!(status & PLASMA_PR_STATUS_SAFE)) {
        /* Observability only; the COMMIT receipt is what decides. */
        r->router_rc = PLASMA_PR_SAFETY;
        return fail(r, PLASMA_SWD_ROUTE_STAGE_PRECHECK, PLASMA_SWD_NOT_READY);
    }
    if ((status & PLASMA_PR_STATUS_BUSY) || lock != 0u || dir != 0u) {
        r->router_rc = PLASMA_PR_BUSY;
        r->native_lock = lock;
        return fail(r, PLASMA_SWD_ROUTE_STAGE_PRECHECK, PLASMA_SWD_NOT_READY);
    }
    if (active != 0u || shadow != 0u) {
        /* A previous owner's route under this verified MODE_OFF: clear it and
         * re-prove the route from scratch (never reuse a historical DONE). */
        r->stale_route = 1;
        if ((rc = plasma_pin_router_safe_cleanup(router, &stale)) != PLASMA_PR_OK) {
            r->router_rc = rc;
            return fail(r, PLASMA_SWD_ROUTE_STAGE_STALE, PLASMA_SWD_IO_UNCERTAIN);
        }
    }
    if ((rc = plasma_pin_router_read_pad_oe(router, &pad_oe)) != PLASMA_PR_OK || pad_oe != 0u) {
        r->router_rc = rc != PLASMA_PR_OK ? rc : PLASMA_PR_READBACK;
        r->pad_oe = pad_oe;
        return fail(r, PLASMA_SWD_ROUTE_STAGE_PRECHECK, PLASMA_SWD_NOT_READY);
    }
    /* Full 48-bit SHADOW, then COMMIT while the engine is still OFF. A
     * rejected or failed step changed nothing it was refused: undo only what
     * this attempt may have left, with receipts, unless the context is
     * poisoned (unknown outcome: no further access). */
    if ((rc = plasma_pin_router_stage_route(router, route)) != PLASMA_PR_OK ||
        (rc = plasma_pin_router_commit(router, NULL)) != PLASMA_PR_OK) {
        r->router_rc = rc;
        undo_route(router, r);
        return fail(r, PLASMA_SWD_ROUTE_STAGE_COMMIT, PLASMA_SWD_IO_UNCERTAIN);
    }
    if ((rc = plasma_pin_router_read_active(router, &r->active)) != PLASMA_PR_OK ||
        (rc = plasma_pin_router_read_pad_oe(router, &r->pad_oe)) != PLASMA_PR_OK ||
        (rc = plasma_pin_router_read_native_lock(router, &r->native_lock)) != PLASMA_PR_OK ||
        (rc = plasma_pin_router_read_status(router, &r->status)) != PLASMA_PR_OK ||
        r->active != route || r->pad_oe != 0u || r->native_lock != 0u ||
        (r->status & (PLASMA_PR_STATUS_SAFE | PLASMA_PR_STATUS_ROUTE_VALID)) !=
            (PLASMA_PR_STATUS_SAFE | PLASMA_PR_STATUS_ROUTE_VALID) ||
        PLASMA_PR_STATUS_SAFETY_GEN(r->status) !=
            PLASMA_PR_STATUS_SAFETY_GEN(router->commit_status)) {
        r->router_rc = rc != PLASMA_PR_OK ? rc
                     : !(r->status & PLASMA_PR_STATUS_SAFE) ||
                       PLASMA_PR_STATUS_SAFETY_GEN(r->status) !=
                           PLASMA_PR_STATUS_SAFETY_GEN(router->commit_status)
                     ? PLASMA_PR_SAFETY : PLASMA_PR_READBACK;
        undo_route(router, r);
        return fail(r, PLASMA_SWD_ROUTE_STAGE_POSTCHECK, PLASMA_SWD_IO_UNCERTAIN);
    }
    return PLASMA_SWD_OK;
}

int plasma_swd_site_engage(struct plasma_swd_fifo *fifo,
                           struct plasma_pin_router *router, uint64_t route,
                           struct plasma_swd_site_route_report *report)
{
    struct plasma_swd_site_route_report local;
    struct plasma_swd_site_route_report *r = report ? report : &local;
    int rc;
    memset(r, 0, sizeof(*r));
    if (fifo == NULL || (router == NULL) != (route == 0u))
        return fail(r, PLASMA_SWD_ROUTE_STAGE_ARG, PLASMA_SWD_BAD_ARG);
    /* Existing stale-owner recovery; proves MODE reads OFF (0). */
    rc = plasma_swd_fifo_recover_off(fifo, &r->recovered);
    if (rc != PLASMA_SWD_OK)
        return fail(r, PLASMA_SWD_ROUTE_STAGE_SWD_OFF, rc);
    if (router != NULL && (rc = prepare_route(router, route, r)) != PLASMA_SWD_OK)
        return rc;
    rc = plasma_swd_fifo_admit(fifo);
    if (rc != PLASMA_SWD_OK)
        /* MODE may already be NORMAL: uncertain, no further MMIO here. */
        return fail(r, PLASMA_SWD_ROUTE_STAGE_SWD_ENABLE, rc);
    r->stage = PLASMA_SWD_ROUTE_DONE;
    r->swd_rc = PLASMA_SWD_OK;
    return PLASMA_SWD_OK;
}

int plasma_swd_site_release(struct plasma_swd_fifo *fifo,
                            struct plasma_pin_router *router,
                            struct plasma_swd_site_route_report *report)
{
    struct plasma_swd_site_route_report local;
    struct plasma_swd_site_route_report *r = report ? report : &local;
    struct plasma_pin_router_cleanup c;
    uint32_t engaged;
    int rc;
    memset(r, 0, sizeof(*r));
    if (fifo == NULL)
        return fail(r, PLASMA_SWD_ROUTE_STAGE_ARG, PLASMA_SWD_BAD_ARG);
    /* MODE_OFF first: the router is never written while SWD may drive. */
    rc = plasma_swd_fifo_recover_off(fifo, &r->recovered);
    if (rc != PLASMA_SWD_OK)
        return fail(r, PLASMA_SWD_ROUTE_STAGE_SWD_OFF, rc);
    if (router == NULL)
        return PLASMA_SWD_OK;
    if (!router->admitted || router->poisoned) {
        /* Identity never proven or an access was uncertain: no write. */
        r->router_rc = router->poisoned ? PLASMA_PR_IO_UNCERTAIN : PLASMA_PR_NOT_ADMITTED;
        return fail(r, PLASMA_SWD_ROUTE_STAGE_CLEANUP, PLASMA_SWD_IO_UNCERTAIN);
    }
    engaged = router->commit_status; /* cleanup may itself COMMIT a clear */
    rc = plasma_pin_router_safe_cleanup(router, &c);
    r->router_rc = rc;
    r->active = c.active;
    r->pad_oe = c.pad_oe;
    r->native_lock = c.native_lock;
    r->status = c.status;
    if (rc != PLASMA_PR_OK) {
        observe(router, r);
        return fail(r, PLASMA_SWD_ROUTE_STAGE_CLEANUP, PLASMA_SWD_IO_UNCERTAIN);
    }
    /* A clean final readback does not erase a transient safety loss during
     * the session (pads were cut mid-traffic): the outcome is not proven. */
    if (engaged != 0u &&
        PLASMA_PR_STATUS_SAFETY_GEN(c.status) != PLASMA_PR_STATUS_SAFETY_GEN(engaged)) {
        r->safety_lost = 1;
        r->router_rc = PLASMA_PR_SAFETY;
        return fail(r, PLASMA_SWD_ROUTE_STAGE_SAFETY_LOST, PLASMA_SWD_IO_UNCERTAIN);
    }
    return PLASMA_SWD_OK;
}
