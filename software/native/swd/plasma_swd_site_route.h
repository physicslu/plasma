/* SPDX-License-Identifier: GPL-2.0-or-later
 * ONE ABI-v5 SWD Site hardware lifecycle, with or without a Site Pin Router.
 *
 * Shared by the PS-local OpenOCD owner (Linux MMIO words) and the Host-only
 * C + RTL simulation (AXI BFM words): the same unmodified source decides the
 * order of every SWD MODE and Pin Router write. It composes only the
 * existing SWD FIFO core and the Pin Router C library; it opens nothing,
 * maps nothing and grants nothing. The caller must already hold the Site
 * lock + reload fence and the Root Site admission for exactly this Site.
 *
 * Image capability, not a version branch: router == NULL is the fixed-pin
 * SWD Image (no Pin Router window exists, none is ever accessed). A non-NULL
 * router is used only when Root admitted that Site's Pin Router window, and
 * then every failure is fail-closed: no fallback to fixed pins.
 *
 * Order (router present):
 *   engage : SWD MODE_OFF proven -> router identity/ABI/SWD capability ->
 *            idle, no NATIVE_LOCK, no GPIO output, (stale route cleared) ->
 *            stage full 48-bit SHADOW -> COMMIT -> ACTIVE == route,
 *            PAD_OE == 0, NATIVE_LOCK == 0 -> SWD MODE_NORMAL.
 *   release: SWD MODE_OFF proven -> route cleared (ACTIVE/SHADOW 0),
 *            PAD_OE == 0, NATIVE_LOCK == 0. Router writes happen ONLY after
 *            MODE_OFF is proven; a failure leaves the router untouched.
 * SWD never acquires NATIVE_LOCK (UART/SPI/IIC lease only).
 *
 * Linux caveat (see plasma_pin_router.h): COMMIT returns AXI SLVERR when
 * PERMIT is low or FAULT is set, and the RTL exposes no PERMIT/FAULT status
 * bit. On ARM Linux that SLVERR is a bus abort, not a return code. PAD_OE=0
 * here is digital-logic evidence only, never physical Hi-Z or power OFF.
 */
#ifndef PLASMA_SWD_SITE_ROUTE_H
#define PLASMA_SWD_SITE_ROUTE_H

#include "plasma_swd_fifo_core.h"
#include "plasma_pin_router.h"

#include <stdint.h>

enum plasma_swd_route_stage {
    PLASMA_SWD_ROUTE_DONE = 0,
    PLASMA_SWD_ROUTE_STAGE_ARG = 1,         /* bad arguments, nothing touched */
    PLASMA_SWD_ROUTE_STAGE_SWD_OFF = 2,     /* SWD MODE_OFF not proven */
    PLASMA_SWD_ROUTE_STAGE_IDENTITY = 3,    /* router MAGIC/ABI/CAPABILITY */
    PLASMA_SWD_ROUTE_STAGE_ROUTE = 4,       /* route not exactly SWCLK+SWDIO */
    PLASMA_SWD_ROUTE_STAGE_PRECHECK = 5,    /* busy, NATIVE_LOCK, GPIO, PAD_OE */
    PLASMA_SWD_ROUTE_STAGE_STALE = 6,       /* stale route cleanup failed */
    PLASMA_SWD_ROUTE_STAGE_COMMIT = 7,      /* stage/commit/ACTIVE readback */
    PLASMA_SWD_ROUTE_STAGE_POSTCHECK = 8,   /* PAD_OE / NATIVE_LOCK after commit */
    PLASMA_SWD_ROUTE_STAGE_SWD_ENABLE = 9,  /* SWD MODE_NORMAL uncertain */
    PLASMA_SWD_ROUTE_STAGE_CLEANUP = 10     /* route clear not proven */
};

struct plasma_swd_site_route_report {
    int stage;            /* enum plasma_swd_route_stage of the result */
    int swd_rc;           /* last plasma_swd_result */
    int router_rc;        /* last plasma_pr_result (0 without a router) */
    int recovered;        /* stale SWD NORMAL returned to OFF */
    int stale_route;      /* a previous owner's route was cleared first */
    uint64_t active;      /* final ACTIVE route readback */
    uint32_t pad_oe;      /* final PAD_OE readback */
    uint32_t native_lock; /* final NATIVE_LOCK readback */
};

/* Exactly one SWCLK and one SWDIO pad, every other pad DISABLED (no GPIO,
 * no native endpoint). Pure; returns PLASMA_PR_OK or a plasma_pr_result. */
int plasma_swd_route_check(uint64_t route);

/* Returns PLASMA_SWD_OK only after MODE_NORMAL; otherwise a plasma_swd
 * result and report->stage. A failure before SWD_ENABLE leaves MODE_OFF. */
int plasma_swd_site_engage(struct plasma_swd_fifo *fifo,
                           struct plasma_pin_router *router, uint64_t route,
                           struct plasma_swd_site_route_report *report);

/* Returns PLASMA_SWD_OK only with MODE_OFF proven and (router) the route
 * cleared with PAD_OE == 0 and NATIVE_LOCK == 0 read back. */
int plasma_swd_site_release(struct plasma_swd_fifo *fifo,
                            struct plasma_pin_router *router,
                            struct plasma_swd_site_route_report *report);

/* Binding layout guard: 0 = sizeof(report). */
unsigned plasma_swd_site_route_layout(unsigned which);

#endif
