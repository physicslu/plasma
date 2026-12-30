/* SPDX-License-Identifier: GPL-2.0-or-later
 * Host-only native SWD FIFO core for candidate ABI v5.
 * Never opens MMIO, loads an Image, claims a Site or toggles a debug GPIO.
 * Requires externally admitted exclusive PS Site lease + safe voltage/manifest.
 */
#include "plasma_swd_fifo_core.h"

#include <stddef.h>
#include <string.h>

#define R_ID 0x00u
#define R_STATUS 0x04u
#define R_HALF_PERIOD 0x08u
#define R_TX 0x10u
#define R_PUSH 0x14u
#define R_META 0x18u
#define R_RX 0x1Cu
#define R_POP 0x20u
#define R_LEVELS 0x24u
#define R_CONTROL 0x28u
#define R_ERROR 0x2Cu
#define R_IRQ_ENABLE 0x30u
#define R_MODE 0x38u
#define R_SWJ_WORD0 0x44u
#define R_SWJ_LENGTH 0x64u
/* RTL completion status (plasma_swd_transaction_engine.sv ST_*). */
#define ST_OK 0u
#define ST_NEED_RESET 2u
#define ST_WAIT 3u
#define ST_FAULT 4u
#define ST_BAD_ACK 5u
#define ST_PARITY 6u
#define ST_TIMEOUT 7u
#define ST_ABORT 8u
#define R_IDLE_CYCLES 0x68u
/* private_command: APnDP | RnW << 1 | A[3:2] << 2 */
#define CMD_AP 0x01u
#define CMD_ABORT_WRITE 0x00u
#define CMD_DPIDR_READ 0x02u
#define CMD_CTRL_STAT_READ 0x06u
#define CMD_RDBUFF_READ 0x0Eu

static int fault(struct plasma_swd_fifo *s, int code)
{
    s->blocked = true;
    s->admitted = false;
    s->count = 0;
    return code;
}

static int read_word(struct plasma_swd_fifo *s, uint32_t off, uint32_t *value)
{
    if (s->io.read32(s->io.ctx, s->base + off, value))
        return fault(s, PLASMA_SWD_IO_UNCERTAIN);
    return PLASMA_SWD_OK;
}

static int write_word(struct plasma_swd_fifo *s, uint32_t off, uint32_t value)
{
    if (s->io.write32(s->io.ctx, s->base + off, value))
        return fault(s, PLASMA_SWD_IO_UNCERTAIN);
    if (s->io.write_barrier(s->io.ctx))
        return fault(s, PLASMA_SWD_IO_UNCERTAIN);
    return PLASMA_SWD_OK;
}

int plasma_swd_fifo_init(struct plasma_swd_fifo *s,
                         const struct plasma_swd_word_io *io,
                         unsigned int site_id, uint32_t max_polls)
{
    if (!s || !io || !io->read32 || !io->write32 || !io->write_barrier ||
        (site_id != 1u && site_id != 2u) ||
        max_polls == 0 || max_polls > 1000000u)
        return PLASMA_SWD_BAD_ARG;
    memset(s, 0, sizeof(*s));
    s->io = *io;
    s->base = site_id == 1u ? PLASMA_SWD_SITE1_BASE : PLASMA_SWD_SITE2_BASE;
    s->max_polls = max_polls;
    s->next_tag = 1;
    s->idle_cycles = PLASMA_SWD_IDLE_DEFAULT;
    return PLASMA_SWD_OK;
}

int plasma_swd_fifo_admit(struct plasma_swd_fifo *s)
{
    uint32_t id = 0, mode = 0, status = 0;
    if (!s || s->blocked || s->admitted || !s->io.read32)
        return PLASMA_SWD_NOT_READY;
    if (read_word(s, R_ID, &id) || id !=
        (PLASMA_SWD_ABI_V5 | (s->base == PLASMA_SWD_SITE1_BASE ? 1u : 2u)))
        return fault(s, PLASMA_SWD_BAD_RESPONSE);
    if (read_word(s, R_MODE, &mode) || mode != 0u)
        return fault(s, PLASMA_SWD_NOT_READY);
    if (write_word(s, R_MODE, 1u) ||
        write_word(s, R_IRQ_ENABLE, 0u) ||
        write_word(s, R_CONTROL, 1u))
        return PLASMA_SWD_IO_UNCERTAIN;
    if (read_word(s, R_MODE, &mode) || read_word(s, R_STATUS, &status) ||
        mode != 1u || !(status & 1u))
        return fault(s, PLASMA_SWD_BAD_RESPONSE);
    /* MODE was 0 before this admission: the RTL restored IDLE_CYCLES=8. */
    s->idle_cycles = PLASMA_SWD_IDLE_DEFAULT;
    s->mode_known = false;
    s->write_buffered = false;
    s->admitted = true;
    return PLASMA_SWD_OK;
}

static int decode_swd(uint8_t cmd, bool read, uint8_t *private_cmd)
{
    uint8_t x = cmd & 0x1Eu;
    unsigned int parity = 0;
    for (; x; x >>= 1)
        parity ^= x & 1u;
    if ((cmd & 0xC1u) || ((cmd >> 5) & 1u) != parity ||
        (bool)(cmd & 4u) != read)
        return PLASMA_SWD_BAD_ARG;
    const uint8_t ap = (cmd >> 1) & 1u;
    const uint8_t address_index = (cmd >> 3) & 3u;
    if (!ap && !read && address_index == 3u)
        return PLASMA_SWD_UNSUPPORTED; /* DPv2 TARGETSEL: no ACK */
    *private_cmd = ap | ((uint8_t)read << 1) | (address_index << 2);
    return PLASMA_SWD_OK;
}

static int run_queue(struct plasma_swd_fifo *s);

/* The DP always answers these with OK, also while an access is running or a
 * sticky flag is set, and drops the writes it buffers (ARM IHI 0031G B4.2.3,
 * B4.2.7). They must not overtake anything, nor must a line reset. */
static bool never_waits(uint8_t private_cmd)
{
    return private_cmd == CMD_ABORT_WRITE || private_cmd == CMD_DPIDR_READ ||
           private_cmd == CMD_CTRL_STAT_READ;
}

static bool op_never_waits(const struct plasma_swd_queue_op *op)
{
    return op->is_swj || never_waits(op->private_command);
}

/* OpenOCD queues whole memory blocks (hundreds of transfers) before one
 * run(). When the software queue is full, execute it now, as bitbang and
 * CMSIS-DAP adapters do; a failure is also reported by the next run(). */
static int reserve(struct plasma_swd_fifo *s)
{
    if (s->count < PLASMA_SWD_MAX_QUEUE)
        return PLASMA_SWD_OK;
    const int rc = run_queue(s);
    if (rc) {
        s->deferred_rc = rc;
        s->ap_write_open = false;
        s->mode_known = false;
    }
    return rc;
}

/* A DP read that the core adds; nobody gets its value. */
static int add_dp_read(struct plasma_swd_fifo *s, uint8_t private_cmd)
{
    const int status = reserve(s);
    if (status)
        return status;
    struct plasma_swd_queue_op *op = &s->pending[s->count++];
    memset(op, 0, sizeof(*op));
    op->private_command = private_cmd;
    op->read = true;
    op->idle_cycles = PLASMA_SWD_IDLE_DEFAULT;
    return PLASMA_SWD_OK;
}

/* ACK OK of an AP write only means "accepted". RDBUFF is answered OK only
 * when the AP is ready and no sticky flag is set, so it proves that the
 * writes are finished. */
static int confirm_ap_write(struct plasma_swd_fifo *s)
{
    if (!s->ap_write_open)
        return PLASMA_SWD_OK;
    const int status = add_dp_read(s, CMD_RDBUFF_READ);
    if (!status)
        s->ap_write_open = false;
    return status;
}

/* The RTL must know the target's ORUNDETECT before a transfer can be refused.
 * A line reset does not change it, a power cycle of the target clears it, and
 * an FPGA reset forgets it: ask the target after every new connection. The DP
 * always answers a CTRL/STAT read with OK, and the RTL takes the bit from it. */
static int learn_mode(struct plasma_swd_fifo *s)
{
    if (s->mode_known)
        return PLASMA_SWD_OK;
    const int status = add_dp_read(s, CMD_CTRL_STAT_READ);
    if (!status)
        s->mode_known = true;
    return status;
}

static int queue_transfer(struct plasma_swd_fifo *s, uint8_t cmd, bool read,
                          uint32_t data, uint32_t *dst, uint32_t hint)
{
    uint8_t private_cmd = 0;
    if (!s || !s->admitted || s->blocked)
        return PLASMA_SWD_NOT_READY;
    /* OpenOCD swd_driver.read_reg() may pass value == NULL to discard a
     * read (e.g. dap_dp_init's DP CTRL/STAT read). The transfer still runs
     * with full ACK/parity checking; only publication is skipped. */
    int status = decode_swd(cmd, read, &private_cmd);
    if (status)
        return status;
    /* OpenOCD passes ap->memaccess_tck (default 255; Cortex-M examine sets
     * 8) for every AP transfer and 0 for DP. Each command already ends with
     * the RTL's IDLE_CYCLES clocks, so request max(8, hint), saturated. */
    uint8_t idle = PLASMA_SWD_IDLE_DEFAULT;
    if ((private_cmd & 1u) && hint > PLASMA_SWD_IDLE_DEFAULT)
        idle = hint > PLASMA_SWD_IDLE_MAX ? PLASMA_SWD_IDLE_MAX : (uint8_t)hint;
    status = never_waits(private_cmd) ? confirm_ap_write(s) : learn_mode(s);
    if (!status)
        status = reserve(s);
    if (status)
        return status;
    struct plasma_swd_queue_op *op = &s->pending[s->count++];
    memset(op, 0, sizeof(*op));
    op->private_command = private_cmd;
    op->read = read;
    op->value = data;
    op->destination = dst;
    op->idle_cycles = idle;
    if (private_cmd == CMD_CTRL_STAT_READ)
        s->mode_known = true;
    if (!read && (private_cmd & CMD_AP))
        s->ap_write_open = true;
    else if (read && !never_waits(private_cmd))
        s->ap_write_open = false; /* the DP answers WAIT until it is done */
    return PLASMA_SWD_OK;
}

int plasma_swd_fifo_set_half_period(struct plasma_swd_fifo *s, uint32_t half)
{
    if (!s || !s->admitted || s->blocked)
        return PLASMA_SWD_NOT_READY;
    if (half < PLASMA_SWD_HALF_MIN || half > PLASMA_SWD_HALF_MAX)
        return PLASMA_SWD_BAD_ARG;
    if (s->count || s->deferred_rc) {
        /* Queued transfers run at the old speed, as already requested. */
        const int rc = plasma_swd_fifo_run(s);
        if (rc)
            return rc;
    }
    /* Snapshotted per CMD_PUSH by the RTL; only NORMAL mode accepts it. */
    return write_word(s, R_HALF_PERIOD, half);
}

int plasma_swd_fifo_queue_read(struct plasma_swd_fifo *s, uint8_t cmd,
                              uint32_t *dst, uint32_t hint)
{
    return queue_transfer(s, cmd, true, 0, dst, hint);
}

int plasma_swd_fifo_queue_write(struct plasma_swd_fifo *s, uint8_t cmd,
                               uint32_t value, uint32_t hint)
{
    return queue_transfer(s, cmd, false, value, NULL, hint);
}

int plasma_swd_fifo_queue_line_reset(struct plasma_swd_fifo *s)
{
    if (!s || !s->admitted || s->blocked)
        return PLASMA_SWD_NOT_READY;
    int status = confirm_ap_write(s);
    if (!status)
        status = reserve(s);
    if (status)
        return status;
    struct plasma_swd_queue_op *op = &s->pending[s->count++];
    memset(op, 0, sizeof(*op));
    op->is_swj = true;
    s->mode_known = false;
    op->bit_count = 0; /* RTL 64-clock line-reset encoding */
    op->idle_cycles = PLASMA_SWD_IDLE_DEFAULT;
    return PLASMA_SWD_OK;
}

int plasma_swd_fifo_recover_off(struct plasma_swd_fifo *s, int *recovered)
{
    uint32_t status = 0, levels = 0, meta = 0, mode = 0;
    if (recovered)
        *recovered = 0;
    if (!s || !s->io.read32 || !s->io.write32 || !s->io.write_barrier)
        return PLASMA_SWD_BAD_ARG;
    s->count = 0; /* software queue is discarded, never replayed */
    if (s->io.read32(s->io.ctx, s->base + R_MODE, &mode))
        return PLASMA_SWD_IO_UNCERTAIN;
    if (mode == 0u)
        return PLASMA_SWD_OK; /* already OFF: no write at all */
    if (mode != 1u ||
        s->io.read32(s->io.ctx, s->base + R_STATUS, &status) ||
        ((status >> 4) & 3u) != 1u || (status & 2u))
        return PLASMA_SWD_NOT_READY; /* invalid, uncertain or busy */
    if (recovered)
        *recovered = 1;
    if ((status & 8u) &&
        (s->io.write32(s->io.ctx, s->base + R_CONTROL, 4u) ||
         s->io.write_barrier(s->io.ctx)))
        return PLASMA_SWD_IO_UNCERTAIN; /* fault-only command discard */
    for (unsigned int i = 0; i <= PLASMA_SWD_PIPELINE_DEPTH; ++i) {
        if (s->io.read32(s->io.ctx, s->base + R_LEVELS, &levels))
            return PLASMA_SWD_IO_UNCERTAIN;
        if (!(levels & 2u))
            break;
        if (i == PLASMA_SWD_PIPELINE_DEPTH ||
            s->io.read32(s->io.ctx, s->base + R_META, &meta) ||
            s->io.write32(s->io.ctx, s->base + R_POP, meta >> 16) ||
            s->io.write_barrier(s->io.ctx))
            return PLASMA_SWD_IO_UNCERTAIN;
    }
    if (levels != 0u)
        return PLASMA_SWD_NOT_READY;
    if ((status & 8u) &&
        (s->io.write32(s->io.ctx, s->base + R_ERROR, 1u) ||
         s->io.write_barrier(s->io.ctx)))
        return PLASMA_SWD_IO_UNCERTAIN;
    if (s->io.write32(s->io.ctx, s->base + R_CONTROL, 0u) ||
        s->io.write_barrier(s->io.ctx) ||
        s->io.read32(s->io.ctx, s->base + R_STATUS, &status))
        return PLASMA_SWD_IO_UNCERTAIN;
    /* MODE is written only after STATUS proves NORMAL, disabled, idle,
     * no retained response and no latched fault. */
    if ((status & 0x3Fu) != 0x10u)
        return PLASMA_SWD_IO_UNCERTAIN;
    if (s->io.write32(s->io.ctx, s->base + R_MODE, 0u) ||
        s->io.write_barrier(s->io.ctx) ||
        s->io.read32(s->io.ctx, s->base + R_MODE, &mode) || mode != 0u)
        return PLASMA_SWD_IO_UNCERTAIN;
    s->admitted = false;
    return PLASMA_SWD_OK;
}

int plasma_swd_fifo_queue_swj(struct plasma_swd_fifo *s,
                             const uint8_t *payload, uint16_t count)
{
    if (!s || !s->admitted || s->blocked)
        return PLASMA_SWD_NOT_READY;
    if (!payload || count == 0 || count > 256)
        return PLASMA_SWD_BAD_ARG;
    const uint16_t len = (count + 7u) / 8u;
    if ((count & 7u) && (payload[len - 1u] >> (count & 7u)))
        return PLASMA_SWD_BAD_ARG;
    int status = confirm_ap_write(s);
    if (!status)
        status = reserve(s);
    if (status)
        return status;
    struct plasma_swd_queue_op *op = &s->pending[s->count++];
    memset(op, 0, sizeof(*op));
    op->is_swj = true;
    s->mode_known = false;
    op->bit_count = count;
    op->idle_cycles = PLASMA_SWD_IDLE_DEFAULT;
    op->private_command = 0x00; /* SWJ has bit8 enabled at PUSH */
    memcpy(op->swj_bytes, payload, len);
    return PLASMA_SWD_OK;
}

static int push_one(struct plasma_swd_fifo *s,
                    const struct plasma_swd_queue_op *op, uint32_t tag)
{
    uint32_t data = op->value;
    uint32_t command = op->private_command;
    /* Snapshotted by the RTL at PUSH; write only on change, so a session that
     * never needs more than 8 never touches the register. */
    if (op->idle_cycles != s->idle_cycles) {
        if (write_word(s, R_IDLE_CYCLES, op->idle_cycles))
            return PLASMA_SWD_IO_UNCERTAIN;
        s->idle_cycles = op->idle_cycles;
    }
    if (op->is_swj) {
        command = 0x100u | (op->bit_count & 0xFFu);
        if (op->bit_count <= 32u) {
            data = 0u;
            for (unsigned int i = 0; i < 4; ++i)
                data |= ((uint32_t)op->swj_bytes[i]) << (8u * i);
        } else {
            /* Staging uses full 256 bits; accepted PUSH snapshots atomically. */
            for (unsigned int word = 0; word < 8; ++word) {
                uint32_t value = 0;
                for (unsigned int byte = 0; byte < 4; ++byte)
                    value |= ((uint32_t)op->swj_bytes[word * 4u + byte])
                             << (8u * byte);
                if (write_word(s, R_SWJ_WORD0 + 4u * word, value))
                    return PLASMA_SWD_IO_UNCERTAIN;
            }
            if (write_word(s, R_SWJ_LENGTH, op->bit_count))
                return PLASMA_SWD_IO_UNCERTAIN;
        }
    }
    if (write_word(s, R_TX, data) ||
        write_word(s, R_PUSH, (tag << 16) | command))
        return PLASMA_SWD_IO_UNCERTAIN;
    return PLASMA_SWD_OK;
}

static int take_one(struct plasma_swd_fifo *s,
                    const struct plasma_swd_queue_op *op, uint32_t tag,
                    uint32_t *data)
{
    uint32_t levels = 0, meta = 0, raw_data = 0;
    uint32_t n;
    for (n = 0; n < s->max_polls; ++n) {
        if (read_word(s, R_LEVELS, &levels))
            return PLASMA_SWD_IO_UNCERTAIN;
        if (levels & 2u)
            break;
    }
    if (n == s->max_polls) {
        s->last_meta = 0xFFFFFFFFu; /* no completion observed */
        s->last_levels = levels;
        return fault(s, PLASMA_SWD_BAD_RESPONSE);
    }
    if (read_word(s, R_META, &meta) || read_word(s, R_RX, &raw_data))
        return PLASMA_SWD_IO_UNCERTAIN;
    s->last_meta = meta;
    s->last_levels = levels;
    if ((meta >> 16) != tag)
        return fault(s, PLASMA_SWD_BAD_RESPONSE);
    const uint32_t status = meta & 0xFu, ack = (meta >> 4) & 7u;
    /* Target-side protocol outcomes are recoverable: OpenOCD reconnects
     * (line reset, DPIDR, ABORT) on the next operation after any error, so
     * the Site must stay usable. Release the completion, clear the RTL
     * fault latch where the engine set one, report the error. */
    if (status != ST_OK || (!op->is_swj && ack != 1u)) {
        int rc;
        bool latched = false;
        if (status == ST_WAIT && ack == 2u && !op->is_swj)
            rc = PLASMA_SWD_ACK_WAIT; /* not accepted; caller may retry */
        else if (status == ST_FAULT && ack == 4u && !op->is_swj)
            rc = PLASMA_SWD_ACK_FAULT;
        else if (status == ST_NEED_RESET || status == ST_BAD_ACK)
            rc = PLASMA_SWD_BAD_RESPONSE;
        else if (status == ST_PARITY || status == ST_TIMEOUT ||
                 status == ST_ABORT) {
            rc = PLASMA_SWD_BAD_RESPONSE;
            latched = true; /* RTL fault_q stops dispatch until RW1C */
        } else
            return fault(s, PLASMA_SWD_BAD_RESPONSE); /* CONFIG / unknown */
        if (write_word(s, R_POP, tag))
            return PLASMA_SWD_IO_UNCERTAIN;
        if (latched) {
            /* The RTL stopped dispatch: commands still in its FIFO were never
             * executed. Discard them (CONTROL=4), then clear the latch. */
            if (write_word(s, R_CONTROL, 4u) || write_word(s, R_ERROR, 1u))
                return PLASMA_SWD_IO_UNCERTAIN;
            s->discarded = true;
        }
        return rc;
    }
    if ((bool)(meta & 0x80u) != op->read)
        return fault(s, PLASMA_SWD_BAD_RESPONSE);
    if (write_word(s, R_POP, tag))
        return PLASMA_SWD_IO_UNCERTAIN;
    *data = raw_data;
    return PLASMA_SWD_OK;
}

/* 16-bit nonzero completion tags. At most PLASMA_SWD_PIPELINE_DEPTH (16)
 * commands are outstanding and completions are consumed in order, so
 * wrapping 65535 -> 1 cannot alias a retained completion. */
static uint32_t take_tag(struct plasma_swd_fifo *s)
{
    const uint32_t tag = s->next_tag;
    s->next_tag = tag >= 65535u ? 1u : tag + 1u;
    return tag;
}

/* DP ABORT: ORUNERRCLR only. WDATAERR, STICKYERR and STICKYCMP are evidence
 * of a lost write or a failed access: they stay, and the repeat gets FAULT. */
static const struct plasma_swd_queue_op abort_op = {
    .private_command = CMD_ABORT_WRITE, .read = false, .value = 0x10u,
    .idle_cycles = PLASMA_SWD_IDLE_DEFAULT,
};

static int clear_overrun(struct plasma_swd_fifo *s)
{
    uint32_t ignored = 0;
    const uint32_t tag = take_tag(s);
    if (push_one(s, &abort_op, tag))
        return PLASMA_SWD_IO_UNCERTAIN;
    const int rc = take_one(s, &abort_op, tag, &ignored);
    return rc == PLASMA_SWD_ACK_WAIT ? fault(s, rc) : rc;
}

/* The ABORT makes the DP drop the AP writes that it still buffers (B4.2.7),
 * and until the ABORT every answer is FAULT, so nothing can show that they are
 * finished. Behind a WAIT inside a queue the refused transfers give them time;
 * at its end there are none. Send refused RDBUFF reads instead, so that the DP
 * always gets the time of a full pipeline. A write that needs still longer is
 * dropped: WDATAERR stays, the repeat gets FAULT, and run() reports it. */
static int drain_writes(struct plasma_swd_fifo *s, uint32_t refused)
{
    static const struct plasma_swd_queue_op rdbuff = {
        .private_command = CMD_RDBUFF_READ, .read = true,
        .idle_cycles = PLASMA_SWD_IDLE_DEFAULT,
    };
    uint32_t tags[PLASMA_SWD_PIPELINE_DEPTH], ignored = 0;
    for (uint32_t i = refused; i < PLASMA_SWD_PIPELINE_DEPTH; ++i) {
        tags[i] = take_tag(s);
        if (push_one(s, &rdbuff, tags[i]))
            return PLASMA_SWD_IO_UNCERTAIN;
    }
    for (uint32_t i = refused; i < PLASMA_SWD_PIPELINE_DEPTH; ++i) {
        const int rc = take_one(s, &rdbuff, tags[i], &ignored);
        if (rc != PLASMA_SWD_OK && rc != PLASMA_SWD_ACK_WAIT &&
            rc != PLASMA_SWD_ACK_FAULT)
            return rc;
    }
    s->write_buffered = false;
    return PLASMA_SWD_OK;
}

/* ABORT is a DP write, and after a write the DP no longer returns the result
 * of the AP read before it (ARM IHI 0031G B4.2.2). Reading again could have a
 * side effect in the AP (TAR increment), so the caller must decide. */
static bool posted_result_wanted(const struct plasma_swd_fifo *s,
                                 uint32_t next, uint32_t count)
{
    if (!s->posted_read)
        return false;
    for (; next < count; ++next) {
        const struct plasma_swd_queue_op *op = &s->pending[next];
        if (op->is_swj || !op->read)
            return false; /* lost by the caller's own order */
        if ((op->private_command & CMD_AP) ||
            op->private_command == CMD_RDBUFF_READ)
            return op->destination != NULL;
    }
    return true; /* a later queue may still ask for it */
}

/* Pipelined execution: keep up to PLASMA_SWD_PIPELINE_DEPTH commands in the
 * RTL FIFO so SWCLK runs back-to-back, and consume completions in order.
 *
 * Error at command k, while k+1.. may already be on the wire:
 * - PARITY/TIMEOUT/ABORT: the RTL stopped dispatch; take_one() discarded the
 *   unexecuted commands. Report.
 * - WAIT: drain the outstanding completions. With ORUNDETECT the DP answers
 *   FAULT to every later transfer without executing it (STICKYORUN); then
 *   ABORT clears the overrun and k.. is pushed again (64 retries per command).
 *   If any later transfer was answered OK it executed out of order: report an
 *   error instead of retrying (never replay). The same if the ABORT would lose
 *   the result of an accepted AP read that the caller wants.
 * - FAULT not behind a WAIT / no ACK / NEED_RESET: drain, report; OpenOCD
 *   reconnects. */
static int run_queue(struct plasma_swd_fifo *s)
{
    uint32_t read_values[PLASMA_SWD_MAX_QUEUE] = {0};
    uint32_t tags[PLASMA_SWD_MAX_QUEUE] = {0};
    uint8_t retries[PLASMA_SWD_MAX_QUEUE] = {0};
    if (!s || !s->admitted || s->blocked)
        return PLASMA_SWD_NOT_READY;
    if (s->deferred_rc) {
        const int rc = s->deferred_rc;
        s->deferred_rc = 0;
        s->count = 0;
        s->ap_write_open = false;
        return rc;
    }
    const uint32_t count = s->count;
    s->count = 0; /* consume immediately, never replay accepted commands */
    s->discarded = false;
    uint32_t head = 0, tail = 0; /* next to consume / next to push */
    while (head < count) {
        while (tail < count && tail - head < PLASMA_SWD_PIPELINE_DEPTH) {
            const struct plasma_swd_queue_op *next = &s->pending[tail];
            if (tail > head && op_never_waits(next) && !op_never_waits(next - 1))
                break; /* first see that everything before it is accepted */
            tags[tail] = take_tag(s);
            if (push_one(s, &s->pending[tail], tags[tail]))
                return PLASMA_SWD_IO_UNCERTAIN;
            ++tail;
        }
        uint32_t value = 0;
        const int rc = take_one(s, &s->pending[head], tags[head], &value);
        if (rc == PLASMA_SWD_OK) {
            const struct plasma_swd_queue_op *op = &s->pending[head];
            if (op->is_swj || !op->read)
                s->posted_read = false;
            else if (op->private_command & CMD_AP)
                s->posted_read = true;
            if (!op->is_swj && !op->read && (op->private_command & CMD_AP))
                s->write_buffered = true;
            else if (op->read && !never_waits(op->private_command))
                s->write_buffered = false;
            read_values[head++] = value;
            continue;
        }
        if (s->blocked || s->discarded)
            return rc;
        bool later_ok = false;
        for (uint32_t j = head + 1; j < tail; ++j) {
            uint32_t ignored = 0;
            const int r2 = take_one(s, &s->pending[j], tags[j], &ignored);
            if (r2 == PLASMA_SWD_OK)
                later_ok = true;
            if (s->blocked)
                return r2;
            if (s->discarded)
                break; /* the rest was never executed */
        }
        if (rc != PLASMA_SWD_ACK_WAIT || s->discarded)
            return rc;
        if (later_ok)
            return PLASMA_SWD_BAD_RESPONSE; /* executed past a WAIT */
        if (posted_result_wanted(s, head, count))
            return PLASMA_SWD_ACK_WAIT;
        if (retries[head]++ == PLASMA_SWD_WAIT_RETRIES)
            return fault(s, PLASMA_SWD_ACK_WAIT);
        int arc = s->write_buffered ? drain_writes(s, tail - head) : PLASMA_SWD_OK;
        if (!arc)
            arc = clear_overrun(s);
        if (arc)
            return arc;
        tail = head; /* re-push the waited command and everything after it */
    }
    /* Result pointers are published only if the WHOLE queue succeeded. */
    for (uint32_t i = 0; i < count; ++i)
        if (s->pending[i].read && s->pending[i].destination)
            *s->pending[i].destination = read_values[i];
    return PLASMA_SWD_OK;
}

int plasma_swd_fifo_run(struct plasma_swd_fifo *s)
{
    if (!s || !s->admitted || s->blocked)
        return PLASMA_SWD_NOT_READY;
    if (!s->deferred_rc) {
        const int rc = confirm_ap_write(s);
        if (rc) {
            s->deferred_rc = 0; /* reported now */
            return rc;
        }
    }
    const int rc = run_queue(s);
    if (rc)
        s->mode_known = false; /* the next connection asks again */
    return rc;
}
