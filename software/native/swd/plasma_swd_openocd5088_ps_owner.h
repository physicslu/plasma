/* SPDX-License-Identifier: GPL-2.0-or-later
 * PS-local OpenOCD 5088db4c owner for ONE ABI-v5 Site (Z2 PS, root).
 *
 * The adapter only does what the hardware needs:
 *   - holds the PPU reload fence (LOCK_SH) + per-Site lock (LOCK_EX), so the
 *     Root Loader cannot reconfigure PL and no second OpenOCD can drive the
 *     Site while this process owns it;
 *   - once before the first MMIO, requires FPGA Manager "operating" and a
 *     root-private Root journal reporting a loaded Image in this boot (an
 *     access to an absent AXI slave may hang the bus);
 *   - maps exactly one 4-KiB Site page from /dev/mem (O_RDWR|O_SYNC) plus,
 *     only when the caller selected an SWD route, this Site's 64-KiB Pin
 *     Router window;
 *     checks the Site ID register, recovers a stale Site to OFF, commits
 *     the SWD route with the engine OFF, enables it, and on quit returns it
 *     to OFF before clearing the route (plasma_swd_site_route.c).
 * Which Image, who may program, whether the loaded Image routes this Site
 * through a Pin Router (and which pads) and the DUT electrical conditions are
 * the caller's policy: the Runtime Site adapter passes the route that the
 * Root Site admission derived from the Root MMIO policy. No route selected
 * means the fixed-pin SWD Image and the router window is never touched.
 * The adapter performs no per-word file re-validation.
 */
#ifndef PLASMA_SWD_OPENOCD5088_PS_OWNER_H
#define PLASMA_SWD_OPENOCD5088_PS_OWNER_H

#include "plasma_swd_fifo_core.h" /* PLASMA_SWD_* result codes */
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#define PLASMA_SWD_PS_JOURNAL_MAX 4096u

struct plasma_swd_ps_paths {
    char boot_id[256];
    char manager_state[256];
    char root_journal[256];
    char lock[256];         /* PPU reload fence path */
    char devmem[256];
};

void plasma_swd_ps_default_paths(struct plasma_swd_ps_paths *paths);

/* Full OpenOCD-process lifecycle (production entry points). */
int plasma_swd_ps_owner_select_site(unsigned int site_id);
unsigned int plasma_swd_ps_owner_selected_site(void);
/* Optional, before attach: the exact 48-bit SWD route (one SWCLK + one
 * SWDIO pad, all others disabled) of the selected Site's Pin Router. */
int plasma_swd_ps_owner_select_route(uint64_t route);
int plasma_swd_ps_owner_attach(char *err, size_t err_len);
/* SWCLK half period of the attached Site (OpenOCD adapter speed). */
int plasma_swd_ps_owner_set_half_period(uint32_t half);
/* Idle-only OFF: CONTROL=0 then MODE=0, only after STATUS/LEVELS prove the
 * engine idle and fault-free; otherwise performs NO MMIO. With a Pin Router
 * the route is cleared only after MODE_OFF is proven, and success requires
 * ACTIVE == 0, PAD_OE == 0 and NATIVE_LOCK == 0 read back. */
int plasma_swd_ps_owner_safe_off(char *err, size_t err_len);
void plasma_swd_ps_owner_detach(void);

#ifdef PLASMA_SWD_HOST_TEST
void plasma_swd_ps_owner_set_paths_for_host_test(
    const struct plasma_swd_ps_paths *paths);
/* A fresh process has no route; one test process models several. */
int plasma_swd_ps_owner_test_reset_route(void);
#endif
#endif
