/* SPDX-License-Identifier: GPL-2.0-or-later
 * PLASMA Site Pin Router (GPIO/MUX, site_pin_axi ABI 2.0) control core.
 *
 * Caller-injected 32-bit word callbacks only: no /dev/mem, no physical base
 * selection, no OS or Root authority. The caller must first hold the Root
 * admitted Image, its MMIO resource and the PPU diagnostic or Site lease.
 * The same unmodified source runs against the RTL (Cocotb AXI BFM) and the
 * Z2 Linux MMIO backend; every access is one aligned full-word transaction.
 *
 * ABI 2.0 safety contract (docs/architecture/pin-router-abi-v2.md): every
 * write this core issues is well formed, so the RTL answers AXI OKAY in any
 * PERMIT / FAULT / busy / lease state; it never relies on SLVERR. After each
 * write the core reads RESULT and requires the next SEQ for exactly that
 * offset: ACCEPTED -> PLASMA_PR_OK; rejected -> PLASMA_PR_SAFETY / _BUSY /
 * _LEASE_STATE with no hardware state change (the context stays usable);
 * a transport error or a missing/foreign receipt -> PLASMA_PR_IO_UNCERTAIN
 * and the context is poisoned (never retried). A precheck never replaces
 * the receipt: safety can change between any readback and the next write.
 */
#ifndef PLASMA_PIN_ROUTER_H
#define PLASMA_PIN_ROUTER_H

#include <stdint.h>

#define PLASMA_PR_MAGIC UINT32_C(0x504D5558)
#define PLASMA_PR_ABI_MAJOR UINT32_C(0x0002)
#define PLASMA_PR_PADS 12u
#define PLASMA_PR_PAD_MASK UINT32_C(0x0FFF)
#define PLASMA_PR_WINDOW UINT32_C(0x10000)

/* Register offsets (bytes, relative to the Site Pin Router base). */
#define PLASMA_PR_REG_MAGIC UINT32_C(0x000)
#define PLASMA_PR_REG_VERSION UINT32_C(0x004)
#define PLASMA_PR_REG_CAPABILITY UINT32_C(0x008)
#define PLASMA_PR_REG_GPIO_DIR UINT32_C(0x010)
#define PLASMA_PR_REG_GPIO_OUT UINT32_C(0x014)
#define PLASMA_PR_REG_GPIO_IN UINT32_C(0x018)
#define PLASMA_PR_REG_GPIO_OD UINT32_C(0x01C)
#define PLASMA_PR_REG_PAD_OE UINT32_C(0x02C)
#define PLASMA_PR_REG_IRQ_MASK UINT32_C(0x030)
#define PLASMA_PR_REG_IRQ_RISE UINT32_C(0x034)
#define PLASMA_PR_REG_IRQ_FALL UINT32_C(0x038)
#define PLASMA_PR_REG_IRQ_STATUS UINT32_C(0x03C)
#define PLASMA_PR_REG_COMMIT UINT32_C(0x048)
#define PLASMA_PR_REG_STATUS UINT32_C(0x04C)
#define PLASMA_PR_REG_NATIVE_LOCK UINT32_C(0x050)
#define PLASMA_PR_REG_RESULT UINT32_C(0x054)
#define PLASMA_PR_REG_SHADOW_LO UINT32_C(0x100)
#define PLASMA_PR_REG_SHADOW_HI UINT32_C(0x104)
#define PLASMA_PR_REG_ACTIVE_LO UINT32_C(0x140)
#define PLASMA_PR_REG_ACTIVE_HI UINT32_C(0x144)

#define PLASMA_PR_STATUS_BUSY UINT32_C(0x1)
#define PLASMA_PR_STATUS_DONE UINT32_C(0x2)
#define PLASMA_PR_STATUS_ERROR UINT32_C(0x4)
#define PLASMA_PR_STATUS_SAFE UINT32_C(0x8)        /* effective PERMIT && !FAULT */
#define PLASMA_PR_STATUS_SITE_BUSY UINT32_C(0x10)  /* SWD engine owns the Site */
#define PLASMA_PR_STATUS_ROUTE_VALID UINT32_C(0x20) /* ACTIVE is a completed commit */
#define PLASMA_PR_STATUS_COMMIT_TAG(s) (((s) >> 8) & 0xFFu)  /* RESULT.SEQ of COMMIT */
#define PLASMA_PR_STATUS_SAFETY_GEN(s) (((s) >> 16) & 0xFFu) /* safe->unsafe count */

/* RESULT: receipt of the most recent well-formed (AXI OKAY) write. */
#define PLASMA_PR_RESULT_SEQ(r) ((r) & 0xFFu)
#define PLASMA_PR_RESULT_ACCEPTED UINT32_C(0x100)
#define PLASMA_PR_RESULT_REASON(r) (((r) >> 16) & 0x1Fu)
#define PLASMA_PR_RESULT_OFFSET(r) (((r) >> 24) << 2)
#define PLASMA_PR_RESULT_RESERVED UINT32_C(0x00E0FE00)
#define PLASMA_PR_REASON_SAFETY UINT32_C(0x01)       /* effective PERMIT absent / FAULT */
#define PLASMA_PR_REASON_SITE_BUSY UINT32_C(0x02)
#define PLASMA_PR_REASON_NATIVE_LOCK UINT32_C(0x04)
#define PLASMA_PR_REASON_INFLIGHT UINT32_C(0x08)     /* commit / route FSM busy */
#define PLASMA_PR_REASON_STATE UINT32_C(0x10)        /* lease needs a DONE commit */

/* CAPABILITY bits (compile-time engines of this image). */
#define PLASMA_PR_CAP_SWD UINT32_C(0x1)
#define PLASMA_PR_CAP_UART UINT32_C(0x2)
#define PLASMA_PR_CAP_SPI UINT32_C(0x4)
#define PLASMA_PR_CAP_IIC UINT32_C(0x8)
#define PLASMA_PR_CAP_NATIVE (PLASMA_PR_CAP_UART | PLASMA_PR_CAP_SPI | PLASMA_PR_CAP_IIC)

/* Route selectors, one 4-bit nibble per pad (pad 0 = bits 3:0). */
enum plasma_pr_selector {
    PLASMA_PR_SEL_DISABLED = 0,
    PLASMA_PR_SEL_GPIO = 1,
    PLASMA_PR_SEL_SWCLK = 2,
    PLASMA_PR_SEL_SWDIO = 3,
    PLASMA_PR_SEL_UART_TX = 4,
    PLASMA_PR_SEL_UART_RX = 5,
    PLASMA_PR_SEL_UART_RTS = 6,
    PLASMA_PR_SEL_UART_CTS = 7,
    PLASMA_PR_SEL_SPI_SCK = 8,
    PLASMA_PR_SEL_SPI_MOSI = 9,
    PLASMA_PR_SEL_SPI_MISO = 10,
    PLASMA_PR_SEL_SPI_CS = 11,
    PLASMA_PR_SEL_IIC_SCL = 12,
    PLASMA_PR_SEL_IIC_SDA = 13,
    PLASMA_PR_SEL_LAST = 13
};

enum plasma_pr_result {
    PLASMA_PR_OK = 0,
    PLASMA_PR_BAD_ARG = -1,
    PLASMA_PR_IO_UNCERTAIN = -2,   /* poisoned: never retry an access */
    PLASMA_PR_IDENTITY = -3,
    PLASMA_PR_ABI = -4,
    PLASMA_PR_CAPABILITY = -5,
    PLASMA_PR_NOT_ADMITTED = -6,
    PLASMA_PR_INVALID_SELECTOR = -7,
    PLASMA_PR_DUPLICATE_ENDPOINT = -8,
    PLASMA_PR_ENDPOINT_DISABLED = -9,
    PLASMA_PR_BUSY = -10,          /* busy / owned: nothing was changed */
    PLASMA_PR_REJECTED = -11,      /* commit ERROR (illegal/aborted), no state */
    PLASMA_PR_TIMEOUT = -12,       /* commit still in flight: outcome unknown */
    PLASMA_PR_LEASE_STATE = -13,
    PLASMA_PR_READBACK = -14,      /* readback differs: caller must clean up */
    PLASMA_PR_SAFETY = -15         /* effective safety absent or lost */
};

struct plasma_pin_router_io {
    void *context;
    /* Absolute bus address; return 0 on OKAY, nonzero on error/uncertain. */
    int (*read32)(void *context, uint32_t address, uint32_t *value);
    int (*write32)(void *context, uint32_t address, uint32_t value);
};

struct plasma_pin_router {
    struct plasma_pin_router_io io;
    uint32_t base;
    uint32_t site_id;
    uint32_t max_polls;
    uint32_t version;
    uint32_t capability;
    uint32_t reads;
    uint32_t writes;
    int admitted;
    int poisoned;
    uint32_t seq;            /* RESULT.SEQ of this context's last write */
    uint32_t last_result;    /* last RESULT receipt read back */
    uint32_t commit_status;  /* STATUS at the last DONE commit (tag + gen) */
    uint64_t staged;         /* route this context fully staged + read back,
                              * PLASMA_PR_STAGED_VALID set; 0 = none/partial */
};

#define PLASMA_PR_STAGED_VALID (UINT64_C(1) << 63)

struct plasma_pin_router_cleanup {
    uint32_t writes;          /* register writes the cleanup issued */
    uint32_t native_lock;     /* final readback */
    uint32_t gpio_dir;
    uint64_t shadow;
    uint64_t active;
    uint32_t pad_oe;
    uint32_t status;
};

/* Binding layout guard: 0 router, 1 cleanup report (sizeof). */
unsigned plasma_pin_router_layout(unsigned which);

int plasma_pin_router_init(struct plasma_pin_router *router,
                           const struct plasma_pin_router_io *io,
                           uint32_t site_id, uint32_t base, uint32_t max_polls);
/* MAGIC, ABI major and CAPABILITY (nonzero, bits 3:0 only); seeds the
 * RESULT sequence. Read-only. An ABI 1.x router is refused (PLASMA_PR_ABI). */
int plasma_pin_router_admit(struct plasma_pin_router *router);

/* Pure route codec. Rejects 14/15, duplicate endpoints and endpoints of
 * protocols absent from `capability`. Bits 63:48 must be zero. */
int plasma_pin_router_encode_route(const uint8_t selectors[PLASMA_PR_PADS],
                                   uint32_t capability, uint64_t *packed);
int plasma_pin_router_validate_route(uint64_t packed, uint32_t capability);
int plasma_pin_router_decode_route(uint64_t packed, uint8_t selectors[PLASMA_PR_PADS]);

int plasma_pin_router_read_status(struct plasma_pin_router *router, uint32_t *status);
int plasma_pin_router_read_shadow(struct plasma_pin_router *router, uint64_t *packed);
int plasma_pin_router_read_active(struct plasma_pin_router *router, uint64_t *packed);
int plasma_pin_router_read_pad_oe(struct plasma_pin_router *router, uint32_t *pad_oe);
int plasma_pin_router_read_native_lock(struct plasma_pin_router *router, uint32_t *lock);
int plasma_pin_router_gpio_read(struct plasma_pin_router *router, uint32_t *gpio_in);
int plasma_pin_router_gpio_state(struct plasma_pin_router *router, uint32_t *dir,
                                 uint32_t *out, uint32_t *od);

/* Stage a validated route in SHADOW (no output effect, no PERMIT needed) and
 * read it back. A partial (LO-only) update is reported, never committed. */
int plasma_pin_router_stage_route(struct plasma_pin_router *router, uint64_t packed);
/* Atomic commit of the staged SHADOW with bounded STATUS polling. Refused
 * without a write unless SHADOW equals the route THIS context fully staged
 * (never a partial or foreign SHADOW). Success requires this COMMIT's own
 * receipt, DONE with COMMIT_TAG == its SEQ, SAFE and SAFETY_GEN unchanged,
 * and ACTIVE == SHADOW. */
int plasma_pin_router_commit(struct plasma_pin_router *router, uint32_t *final_status);
/* GPIO OUT/OD before DIR so a newly enabled pad never glitches. Not atomic:
 * on any failure the caller runs safe_cleanup (DIR is written last). */
int plasma_pin_router_gpio_configure(struct plasma_pin_router *router, uint32_t dir,
                                     uint32_t out, uint32_t od);
/* Native (UART/SPI/IIC) output lease; SWD uses its own engine ownership and
 * never needs this lease. Acquire requires a committed route and PERMIT. */
int plasma_pin_router_lease_acquire(struct plasma_pin_router *router);
int plasma_pin_router_lease_release(struct plasma_pin_router *router);
/* Return to lease 0 / GPIO DIR 0 / ACTIVE 0 / SHADOW 0 / PAD_OE 0; never
 * enables an output. A SAFETY rejection (the RTL already cleared that state)
 * is not a failure: only the final readback decides success. */
int plasma_pin_router_safe_cleanup(struct plasma_pin_router *router,
                                   struct plasma_pin_router_cleanup *report);

#endif
