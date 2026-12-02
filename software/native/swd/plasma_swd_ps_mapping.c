/* SPDX-License-Identifier: GPL-2.0-or-later
 * No privileged device opener or hidden FPGA admission. Provides the
 * mmap/munmap lifecycle for one pre-authorized ABI-v5 Site using native C.
 * Host-only regular-file simulation is behind PLASMA_SWD_HOST_TEST only.
 */
#define _GNU_SOURCE
#include "plasma_swd_ps_mapping.h"
#include <fcntl.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <sys/sysmacros.h>
#include <unistd.h>

int plasma_swd_ps_mapping_attach(
    struct plasma_swd_ps_mapping *m, int fd,
    const struct plasma_swd_owner_lock *owner,
    unsigned int site_id, uint64_t generation,
    void *authority_ctx,
    int (*authorize)(void *, unsigned int, uint64_t),
    void (*revoke_all)(void *))
{
    if (!m || m->active || m->mapped || fd < 0 ||
        !plasma_swd_owner_lock_valid(owner) ||
        owner->site_id != site_id ||
        (site_id != 1u && site_id != 2u) || generation == 0 ||
        !authorize || !revoke_all)
        return PLASMA_SWD_BAD_ARG;

    /* Owned FD must be read/write and close-on-exec. O_SYNC is required
     * for the production /dev/mem path, matching existing LinuxMMIO.
     */
    const int flags = fcntl(fd, F_GETFL);
    const int fdflags = fcntl(fd, F_GETFD);
    if (flags < 0 || fdflags < 0 ||
        (flags & O_ACCMODE) != O_RDWR ||
        !(fdflags & FD_CLOEXEC))
        return PLASMA_SWD_NOT_READY;
#ifndef PLASMA_SWD_HOST_TEST
    if ((flags & O_SYNC) != O_SYNC)
        return PLASMA_SWD_NOT_READY;
#endif
    struct stat st;
    if (fstat(fd, &st) != 0)
        return PLASMA_SWD_NOT_READY;
#ifdef PLASMA_SWD_HOST_TEST
    /* Host tests may only map a regular synthetic file, never devices. */
    if (!S_ISREG(st.st_mode))
        return PLASMA_SWD_NOT_READY;
#else
    /* Linux /dev/mem is the character device major=1, minor=1.
     * This is merely an FD type check, NOT Root/Image attestation.
     * Other backends need a reviewed, explicit future Gate change.
     */
    if (!S_ISCHR(st.st_mode) || major(st.st_rdev) != 1u ||
        minor(st.st_rdev) != 1u)
        return PLASMA_SWD_NOT_READY;
#endif
    const uint32_t phys = site_id == 1u
        ? PLASMA_SWD_SITE1_BASE : PLASMA_SWD_SITE2_BASE;
#ifdef PLASMA_SWD_HOST_TEST
    if (st.st_size < (off_t)phys ||
        (uint64_t)st.st_size - (uint64_t)phys < PLASMA_SWD_NATIVE_PAGE_BYTES)
        return PLASMA_SWD_NOT_READY;
#endif

    /* This callback must obtain live protected Root/Boot/Image/voltage
     * facts from the authorized PS owner. A passed callback in a Host
     * test supplies NO such evidence for real hardware.
     */
    if (authorize(authority_ctx, site_id, generation) != 0)
        return PLASMA_SWD_NOT_READY;

    void *page = mmap(NULL, PLASMA_SWD_NATIVE_PAGE_BYTES,
                      PROT_READ | PROT_WRITE, MAP_SHARED, fd, (off_t)phys);
    if (page == MAP_FAILED)
        return PLASMA_SWD_NOT_READY;
    const int status = plasma_swd_native_words_init(
        &m->native, (volatile uint32_t *)page,
        PLASMA_SWD_NATIVE_PAGE_BYTES, owner, site_id,
        generation, authority_ctx, authorize, revoke_all);
    if (status != PLASMA_SWD_OK) {
        (void)munmap(page, PLASMA_SWD_NATIVE_PAGE_BYTES);
        return status;
    }
    /* Retest after mmap: do not expose a pointer after a revoked lease. */
    if (plasma_swd_native_words_ready(&m->native) != PLASMA_SWD_OK) {
        plasma_swd_native_words_retire(&m->native);
        (void)munmap(page, PLASMA_SWD_NATIVE_PAGE_BYTES);
        return PLASMA_SWD_NOT_READY;
    }
    m->mapped = page;
    m->mapped_bytes = PLASMA_SWD_NATIVE_PAGE_BYTES;
    m->pid = getpid();
    m->active = true;
    return PLASMA_SWD_OK;
}

static bool router_offset(uint32_t off, bool write)
{
    switch (off) {
    case PLASMA_PR_REG_GPIO_DIR: case PLASMA_PR_REG_NATIVE_LOCK:
    case PLASMA_PR_REG_COMMIT: case PLASMA_PR_REG_SHADOW_LO:
    case PLASMA_PR_REG_SHADOW_HI:
        return true;
    case PLASMA_PR_REG_MAGIC: case PLASMA_PR_REG_VERSION:
    case PLASMA_PR_REG_CAPABILITY: case PLASMA_PR_REG_GPIO_OUT:
    case PLASMA_PR_REG_GPIO_IN: case PLASMA_PR_REG_GPIO_OD:
    case PLASMA_PR_REG_PAD_OE: case PLASMA_PR_REG_STATUS:
    case PLASMA_PR_REG_RESULT:
    case PLASMA_PR_REG_ACTIVE_LO: case PLASMA_PR_REG_ACTIVE_HI:
        return !write;
    default:
        return false;
    }
}

static volatile uint32_t *router_word(struct plasma_swd_ps_mapping *m,
                                      uint32_t address, bool write)
{
    if (!m || !m->active || !m->router_mapped || m->pid != getpid() ||
        address < m->router_base || (address & 3u) != 0u ||
        address - m->router_base >= PLASMA_PR_WINDOW ||
        !router_offset(address - m->router_base, write) ||
        plasma_swd_native_words_ready(&m->native) != PLASMA_SWD_OK)
        return NULL;
    return (volatile uint32_t *)m->router_mapped +
           (address - m->router_base) / sizeof(uint32_t);
}

static int router_read(void *ctx, uint32_t address, uint32_t *value)
{
    volatile uint32_t *word = router_word(ctx, address, false);
    if (!word || !value)
        return -1;
    plasma_swd_native_words_dmb();
    const uint32_t v = *word;
    plasma_swd_native_words_dmb();
    *value = v;
    return 0;
}

static int router_write(void *ctx, uint32_t address, uint32_t value)
{
    struct plasma_swd_ps_mapping *m = ctx;
    volatile uint32_t *word = router_word(m, address, true);
    const uint32_t off = m ? address - m->router_base : 0u;
    /* The SWD owner only ever clears GPIO direction and never takes the
     * native (UART/SPI/IIC) output lease. */
    if (!word || ((off == PLASMA_PR_REG_GPIO_DIR ||
                   off == PLASMA_PR_REG_NATIVE_LOCK) && value != 0u))
        return -1;
    *word = value;
    plasma_swd_native_words_dmb();
    return 0;
}

int plasma_swd_ps_mapping_attach_router(struct plasma_swd_ps_mapping *m,
                                        int fd, uint32_t router_base)
{
    if (!m || !m->active || m->router_mapped || fd < 0 ||
        m->pid != getpid() ||
        router_base != PLASMA_SWD_ROUTER_BASE(m->native.site))
        return PLASMA_SWD_BAD_ARG;
#ifdef PLASMA_SWD_HOST_TEST
    struct stat st;
    if (fstat(fd, &st) != 0 || !S_ISREG(st.st_mode) ||
        st.st_size < (off_t)router_base ||
        (uint64_t)st.st_size - (uint64_t)router_base < PLASMA_PR_WINDOW)
        return PLASMA_SWD_NOT_READY;
#endif
    if (plasma_swd_native_words_ready(&m->native) != PLASMA_SWD_OK)
        return PLASMA_SWD_NOT_READY;
    void *page = mmap(NULL, PLASMA_PR_WINDOW, PROT_READ | PROT_WRITE,
                      MAP_SHARED, fd, (off_t)router_base);
    if (page == MAP_FAILED)
        return PLASMA_SWD_NOT_READY;
    m->router_mapped = page;
    m->router_base = router_base;
    return PLASMA_SWD_OK;
}

struct plasma_pin_router_io plasma_swd_ps_mapping_router_io(
    struct plasma_swd_ps_mapping *m)
{
    return (struct plasma_pin_router_io){
        .context = m, .read32 = router_read, .write32 = router_write};
}

void plasma_swd_ps_mapping_detach(struct plasma_swd_ps_mapping *m)
{
    if (!m || !m->active)
        return;
    /* Do not replay, disable clocks or access MMIO during cleanup.
     * Caller must unbind FIFO before releasing mapping/owner lock.
     */
    plasma_swd_native_words_retire(&m->native);
    if (m->router_mapped && m->pid == getpid())
        (void)munmap(m->router_mapped, PLASMA_PR_WINDOW);
    m->router_mapped = NULL;
    m->router_base = 0;
    if (m->mapped && m->pid == getpid())
        (void)munmap(m->mapped, m->mapped_bytes);
    m->mapped = NULL;
    m->mapped_bytes = 0;
    m->pid = 0;
    m->active = false;
}
