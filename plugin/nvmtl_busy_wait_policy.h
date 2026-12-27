/* nvmtl_busy_wait_policy.h - bounded cross-process IOSurface busy-wait policy for the compositor.
 *
 * Non-WindowServer Metal clients stamp NVMTLBusyAt:p<plane> with done=0 at commit and done=1 when their GPU work
 * completes so readers do not sample a half-drawn IOSurface. Normal double-buffered apps finish within ~1 ms.
 *
 * A producer that renders continuously or pipelines overlapping command buffers onto the same live IOSurface
 * (such as Xcode Simulator / backboardd) keeps done=0 across frames. Waiting 10 ms on every bind stalls
 * WindowServer's main compositing thread past a 180 Hz refresh period (5.56 ms), making desktop window dragging
 * laggy while the hardware cursor stays smooth.
 *
 * For WindowServer:
 *   - Default wait budget is 1.5 ms (enough for normal apps, bounded well inside a high-refresh frame).
 *   - If a foreign producer (surface_id, plane, pid) stays done=0 past the budget, it enters a 100 ms cooldown
 *     during which WindowServer skips sleeping while done remains 0, clearing immediately once done=1 is seen.
 *   - NVMTL_BUSY_WAIT_US (0..100000) overrides the wait budget in any process.
 *
 * Pure C over its inputs so tools/test_simulator_lag_fixes.py exercises every rule on the host. */
#ifndef NVMTL_BUSY_WAIT_POLICY_H
#define NVMTL_BUSY_WAIT_POLICY_H

#include <stdint.h>
#include <stdlib.h>

#define NVMTL_BUSY_WAIT_APP_NS     (10ull * 1000 * 1000)   /* 10 ms for ordinary processes */
#define NVMTL_BUSY_WAIT_WS_NS      (300ull * 1000)         /* 0.3 ms for WindowServer */
#define NVMTL_BUSY_WAIT_MAX_US     100000ul                /* 100 ms upper bound for env override */
#define NVMTL_BUSY_COOLDOWN_NS     (100ull * 1000 * 1000)  /* 100 ms skip window for continuously-busy surfaces */
#define NVMTL_BUSY_WS_WINDOW_NS    (5ull * 1000 * 1000)    /* 5 ms (~one 180 Hz frame) cap window across all surfaces */
#define NVMTL_BUSY_COOLDOWN_SLOTS  16

static inline uint64_t nvmtl_busy_wait_budget_ns(int is_window_server, const char *env_us)
{
    if (env_us && *env_us) {
        char *end = 0;
        unsigned long us = strtoul(env_us, &end, 10);
        if (end && !*end && us <= NVMTL_BUSY_WAIT_MAX_US) return (uint64_t)us * 1000ull;
    }
    return is_window_server ? NVMTL_BUSY_WAIT_WS_NS : NVMTL_BUSY_WAIT_APP_NS;
}

struct nvmtl_busy_cooldown_entry {
    uint32_t surface_id;
    uint32_t plane;
    int32_t  pid;
    uint32_t pad;
    uint64_t until_ns;
};

struct nvmtl_busy_cooldown {
    struct nvmtl_busy_cooldown_entry entries[NVMTL_BUSY_COOLDOWN_SLOTS];
    unsigned next;
    uint64_t win_start_ns;
    uint64_t win_waited_ns;
};

/* Remaining busy-wait budget for WindowServer across all surfaces in the current ~5 ms frame window,
 * so several concurrently busy surfaces (e.g., Simulator host + backboardd + SpringBoard) cannot stack
 * multiple waits past a single 180 Hz refresh period. */
static inline uint64_t nvmtl_busy_ws_remaining_ns(struct nvmtl_busy_cooldown *c, uint64_t budget_ns, uint64_t now_ns)
{
    if (!c || !budget_ns) return 0;
    if (!c->win_start_ns || now_ns < c->win_start_ns || now_ns - c->win_start_ns >= NVMTL_BUSY_WS_WINDOW_NS) {
        c->win_start_ns = now_ns;
        c->win_waited_ns = 0;
        return budget_ns;
    }
    return budget_ns > c->win_waited_ns ? (budget_ns - c->win_waited_ns) : 0;
}

static inline void nvmtl_busy_ws_account_wait(struct nvmtl_busy_cooldown *c, uint64_t waited_ns, uint64_t now_ns)
{
    if (!c) return;
    if (!c->win_start_ns || now_ns < c->win_start_ns || now_ns - c->win_start_ns >= NVMTL_BUSY_WS_WINDOW_NS) {
        c->win_start_ns = now_ns;
        c->win_waited_ns = waited_ns;
    } else {
        c->win_waited_ns += waited_ns;
    }
}

static inline int nvmtl_busy_cooldown_active(const struct nvmtl_busy_cooldown *c, uint32_t surface_id,
                                             uint32_t plane, int32_t pid, uint64_t now_ns)
{
    if (!c || !surface_id) return 0;
    for (unsigned i = 0; i < NVMTL_BUSY_COOLDOWN_SLOTS; i++) {
        const struct nvmtl_busy_cooldown_entry *e = &c->entries[i];
        if (e->surface_id == surface_id && e->plane == plane && e->pid == pid && now_ns < e->until_ns)
            return 1;
    }
    return 0;
}

static inline void nvmtl_busy_cooldown_note_timeout(struct nvmtl_busy_cooldown *c, uint32_t surface_id,
                                                    uint32_t plane, int32_t pid, uint64_t now_ns)
{
    if (!c || !surface_id) return;
    unsigned slot = NVMTL_BUSY_COOLDOWN_SLOTS;
    for (unsigned i = 0; i < NVMTL_BUSY_COOLDOWN_SLOTS; i++) {
        if (c->entries[i].surface_id == surface_id && c->entries[i].plane == plane) { slot = i; break; }
        if (slot == NVMTL_BUSY_COOLDOWN_SLOTS && (c->entries[i].surface_id == 0 || now_ns >= c->entries[i].until_ns))
            slot = i;
    }
    if (slot == NVMTL_BUSY_COOLDOWN_SLOTS) slot = c->next++ % NVMTL_BUSY_COOLDOWN_SLOTS;
    c->entries[slot].surface_id = surface_id;
    c->entries[slot].plane = plane;
    c->entries[slot].pid = pid;
    c->entries[slot].until_ns = now_ns + NVMTL_BUSY_COOLDOWN_NS;
}

static inline void nvmtl_busy_cooldown_clear(struct nvmtl_busy_cooldown *c, uint32_t surface_id, uint32_t plane)
{
    if (!c || !surface_id) return;
    for (unsigned i = 0; i < NVMTL_BUSY_COOLDOWN_SLOTS; i++) {
        if (c->entries[i].surface_id == surface_id && c->entries[i].plane == plane) {
            c->entries[i].surface_id = 0;
            c->entries[i].until_ns = 0;
        }
    }
}

#endif
