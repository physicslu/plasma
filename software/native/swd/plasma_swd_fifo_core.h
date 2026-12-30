/* SPDX-License-Identifier: GPL-2.0-or-later
 * PLASMA Host-only native C SWD FIFO contract. No device/FPGA access on init.
 * OpenOCD 5088db4c callbacks require a separate integration/owner gate.
 */
#ifndef PLASMA_SWD_FIFO_CORE_H
#define PLASMA_SWD_FIFO_CORE_H

#include <stdbool.h>
#include <stdint.h>

/* Software queue (OpenOCD queues a whole 1-KiB TAR block, 256 words) and
 * the commands kept outstanding in the 16-deep RTL command FIFO. */
#define PLASMA_SWD_MAX_QUEUE 256u
#define PLASMA_SWD_PIPELINE_DEPTH 16u
#define PLASMA_SWD_WAIT_RETRIES 64u /* ACK WAIT retries per transfer */
#define PLASMA_SWD_ABI_V5 0x00050000u
#define PLASMA_SWD_SITE1_BASE 0x43C01000u
#define PLASMA_SWD_SITE2_BASE 0x43C02000u
/* RTL trailing SWDIO-low idle clocks per command: reset/MODE-OFF default and
 * maximum of the 0x68 IDLE_CYCLES register. */
#define PLASMA_SWD_IDLE_DEFAULT 8u
/* SWCLK = 100 MHz FCLK0 / (2 * HALF_PERIOD); RTL minimum 4 (12.5 MHz). */
#define PLASMA_SWD_HALF_MIN 4u
#define PLASMA_SWD_HALF_MAX 65535u
#define PLASMA_SWD_DEFAULT_KHZ 500u
#define PLASMA_SWD_IDLE_MAX 255u

enum plasma_swd_result {
    PLASMA_SWD_OK = 0,
    PLASMA_SWD_BAD_ARG = -1,
    PLASMA_SWD_NOT_READY = -2,
    PLASMA_SWD_IO_UNCERTAIN = -3,
    PLASMA_SWD_BAD_RESPONSE = -4,
    PLASMA_SWD_ACK_WAIT = -5,
    PLASMA_SWD_ACK_FAULT = -6,
    PLASMA_SWD_QUEUE_FULL = -7,
    PLASMA_SWD_UNSUPPORTED = -8,
};

struct plasma_swd_word_io {
    void *ctx;
    int (*read32)(void *ctx, uint32_t address, uint32_t *value);
    int (*write32)(void *ctx, uint32_t address, uint32_t value);
    int (*write_barrier)(void *ctx);
};

struct plasma_swd_queue_op {
    uint8_t private_command;
    bool is_swj;
    bool read;
    uint32_t value;
    uint32_t *destination;
    uint16_t bit_count;
    uint8_t idle_cycles; /* trailing idle clocks for this command */
    uint8_t swj_bytes[32];
};

struct plasma_swd_fifo {
    struct plasma_swd_word_io io;
    uint32_t base;
    uint32_t max_polls;
    uint32_t next_tag;
    uint32_t count;
    uint32_t idle_cycles; /* last value programmed into IDLE_CYCLES */
    int deferred_rc; /* failure of an automatic full-queue flush */
    bool discarded; /* a latched RTL error discarded unexecuted commands */
    bool admitted;
    bool blocked;
    bool ap_write_open; /* an AP write is queued and not yet confirmed */
    bool posted_read; /* the DP holds the result of an accepted AP read */
    bool write_buffered; /* the DP may still buffer an accepted AP write */
    bool mode_known; /* CTRL/STAT is read, or queued, since the connection */
    /* Diagnostics of the last completion that ended a run (not authority). */
    uint32_t last_meta;
    uint32_t last_levels;
    struct plasma_swd_queue_op pending[PLASMA_SWD_MAX_QUEUE];
};

/* Construction performs no read, write, mapping or lease acquisition. */
int plasma_swd_fifo_init(struct plasma_swd_fifo *s,
                         const struct plasma_swd_word_io *io,
                         unsigned int site_id, uint32_t max_polls);

/* Caller must ALREADY own the Image/Manifest, electrical and Site lease. */
int plasma_swd_fifo_admit(struct plasma_swd_fifo *s);

/* OpenOCD swd_cmd() v5088 layout, NOT the FPGA 9-bit command.
 * ap_delay_hint (OpenOCD memaccess_tck) is honoured for AP transfers as
 * max(8, hint) trailing idle clocks (saturated at 255) via IDLE_CYCLES;
 * a hint of 8 or less needs no register write (RTL default is 8). */
int plasma_swd_fifo_queue_read(struct plasma_swd_fifo *s, uint8_t cmd,
                              uint32_t *destination, uint32_t ap_delay_hint);
int plasma_swd_fifo_queue_write(struct plasma_swd_fifo *s, uint8_t cmd,
                               uint32_t value, uint32_t ap_delay_hint);

/* Program SWCLK HALF_PERIOD (0x08) between runs; queue must be empty. */
int plasma_swd_fifo_set_half_period(struct plasma_swd_fifo *s, uint32_t half);

/* Full source-defined LSB-first SWJ payload; no arbitrary GPIO toggles. */
int plasma_swd_fifo_queue_swj(struct plasma_swd_fifo *s,
                             const uint8_t *payload, uint16_t count);

/* Hardware line reset (CMD_PUSH bit8, length 0: 64 x SWDIO=1 + 8 idle).
 * This is the ONLY way the RTL engine leaves link_state 0; afterwards the
 * engine admits exactly a DPIDR read. Arbitrary SWJ bit sequences reset the
 * link to NEED_RESET instead. */
int plasma_swd_fifo_queue_line_reset(struct plasma_swd_fifo *s);

/* Return ONE Site, already owned by the caller under its Site lock and Root
 * admission, to MODE=OFF. Requires the engine not busy. A latched fault is
 * cleared only by discarding (never replaying) queued commands; retained
 * completions of the previous owner are popped and discarded. Returns OK
 * when MODE reads 0 afterwards (or already was). Never enables the Site. */
int plasma_swd_fifo_recover_off(struct plasma_swd_fifo *s, int *recovered);

/* Complete bounded ordered transfers. OK also means that every AP write is
 * finished without an error: a DP RDBUFF read is added where the queue does
 * not prove it. Only transfers refused with WAIT, and those refused behind
 * it, are sent again (bounded); accepted ones never are. */
int plasma_swd_fifo_run(struct plasma_swd_fifo *s);
#endif
