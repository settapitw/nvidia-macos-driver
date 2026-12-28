/* nvmtl_opt_tex_cache.h - short-lived recycle park for ordinary optimal colour images.
   WindowServer's QuartzCore compositor (especially variable-blur mip surfaces) creates and destroys
   identical private optimal colour textures every frame. Without recycling, each texture performs
   vkCreateImage + vkAllocateMemory + vkBindImageMemory + vkCreateImageView (five RM ioctls on the
   global kernel RM lock) and tears them down a few milliseconds later.
   Pure: no locking, no clock, no Vulkan. The caller holds its lock around every call, supplies the
   time, and destroys evicted/expired payloads outside the lock. */
#ifndef NVMTL_OPT_TEX_CACHE_H
#define NVMTL_OPT_TEX_CACHE_H
#include <stddef.h>
#include <stdint.h>
#include <string.h>

#define NVMTL_OTC_SLOTS 64
#define NVMTL_OTC_PAYLOAD 256

typedef struct {
    uint32_t w, h, vkfmt, bpp, a8, mips, want_stex, mtl_type, layers;
} nvmtl_otc_key;

typedef struct {
    int used;
    nvmtl_otc_key key;
    size_t bytes;
    uint64_t parked_at;
    uint64_t seq;
    unsigned char payload[NVMTL_OTC_PAYLOAD];
} nvmtl_otc_slot;

typedef struct {
    nvmtl_otc_slot s[NVMTL_OTC_SLOTS];
    unsigned count;
    size_t bytes;
    uint64_t next_seq;
} nvmtl_otc;

static inline int nvmtl_otc_default_on(const char *progname, const char *env)
{
    if (env && env[0]) return env[0] != '0';
    if (!progname) return 0;
    return !strcmp(progname, "WindowServer") || !strcmp(progname, "Dock") ||
        !strcmp(progname, "ControlCenter") || !strcmp(progname, "Finder") ||
        !strcmp(progname, "SystemUIServer") || !strcmp(progname, "NotificationCenter");
}

static inline size_t nvmtl_otc_budget_bytes(uint64_t vram_bytes)
{
    if (vram_bytes && vram_bytes < (8ull << 30)) return 32u << 20;
    return 64u << 20;
}

static inline size_t nvmtl_otc_max_single_bytes(void)
{
    return 16u << 20;
}

static inline int nvmtl_otc_key_eq(const nvmtl_otc_key *a, const nvmtl_otc_key *b)
{
    return a->w == b->w && a->h == b->h && a->vkfmt == b->vkfmt && a->bpp == b->bpp
        && a->a8 == b->a8 && a->mips == b->mips && a->want_stex == b->want_stex
        && a->mtl_type == b->mtl_type && a->layers == b->layers;
}

/* Pop the most recently parked matching entry (LIFO for GPU cache locality). Returns 1 on hit. */
static inline int nvmtl_otc_take(nvmtl_otc *c, const nvmtl_otc_key *key, void *payload, size_t n)
{
    if (!c || !key || !payload || n > NVMTL_OTC_PAYLOAD || !c->count) return 0;
    int best = -1;
    uint64_t best_seq = 0;
    for (int i = 0; i < NVMTL_OTC_SLOTS; i++) {
        nvmtl_otc_slot *e = &c->s[i];
        if (!e->used || !nvmtl_otc_key_eq(&e->key, key)) continue;
        if (best < 0 || e->seq > best_seq) { best = i; best_seq = e->seq; }
    }
    if (best < 0) return 0;
    nvmtl_otc_slot *e = &c->s[best];
    memcpy(payload, e->payload, n);
    c->bytes -= e->bytes;
    c->count--;
    e->used = 0;
    return 1;
}

/* Park a dead optimal image for reuse. Evicts oldest entries if slot count or byte budget would be
   exceeded, writing evicted payloads into `evicted` (stride `n`, up to `max_evict`).
   Returns 1 when parked, 0 when refused (caller destroys the image itself). */
static inline int nvmtl_otc_put(nvmtl_otc *c, const nvmtl_otc_key *key, size_t bytes, uint64_t now,
                                size_t max_bytes, const void *payload, size_t n,
                                void *evicted, unsigned max_evict, unsigned *nevict)
{
    if (nevict) *nevict = 0;
    if (!c || !key || !payload || !n || n > NVMTL_OTC_PAYLOAD) return 0;
    if (!bytes || bytes > max_bytes || bytes > nvmtl_otc_max_single_bytes()) return 0;
    unsigned ev = 0;
    while (c->count >= NVMTL_OTC_SLOTS || c->bytes + bytes > max_bytes) {
        int oldest = -1;
        uint64_t oldest_seq = UINT64_MAX;
        for (int i = 0; i < NVMTL_OTC_SLOTS; i++) {
            if (c->s[i].used && c->s[i].seq < oldest_seq) { oldest_seq = c->s[i].seq; oldest = i; }
        }
        if (oldest < 0 || ev >= max_evict) { if (nevict) *nevict = ev; return 0; }
        nvmtl_otc_slot *e = &c->s[oldest];
        if (evicted) memcpy((unsigned char *)evicted + (size_t)ev * n, e->payload, n);
        c->bytes -= e->bytes;
        c->count--;
        e->used = 0;
        ev++;
    }
    int slot = -1;
    for (int i = 0; i < NVMTL_OTC_SLOTS; i++) if (!c->s[i].used) { slot = i; break; }
    if (slot < 0) { if (nevict) *nevict = ev; return 0; }
    nvmtl_otc_slot *e = &c->s[slot];
    e->used = 1;
    e->key = *key;
    e->bytes = bytes;
    e->parked_at = now;
    e->seq = ++c->next_seq;
    memcpy(e->payload, payload, n);
    c->count++;
    c->bytes += bytes;
    if (nevict) *nevict = ev;
    return 1;
}

/* Expire entries parked for at least `ttl` ticks. Returns number of entries copied into `out` (stride `n`). */
static inline unsigned nvmtl_otc_expire(nvmtl_otc *c, uint64_t now, uint64_t ttl,
                                        void *out, size_t n, unsigned max_out)
{
    if (!c || !c->count || !n || n > NVMTL_OTC_PAYLOAD) return 0;
    unsigned k = 0;
    for (int i = 0; i < NVMTL_OTC_SLOTS && k < max_out; i++) {
        nvmtl_otc_slot *e = &c->s[i];
        if (!e->used || now < e->parked_at || now - e->parked_at < ttl) continue;
        if (out) memcpy((unsigned char *)out + (size_t)k * n, e->payload, n);
        c->bytes -= e->bytes;
        c->count--;
        e->used = 0;
        k++;
    }
    return k;
}

#endif
