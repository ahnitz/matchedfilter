/* 64-byte aligned allocation that is safe on every libc.
 *
 * C11 requires aligned_alloc's size to be a multiple of its alignment.  glibc
 * ignores that and returns memory anyway; macOS enforces it and returns NULL.
 * Every call site here happens to pass a multiple today, but "happens to" is
 * not something to rely on when the failure mode is a null plan on one
 * platform only, so round the size up rather than audit each caller.
 */
#ifndef AP_ALLOC_H
#define AP_ALLOC_H
#include <stdlib.h>

#define AP_ALIGN 64

/* Blocks of AP_MAP_MIN bytes or more are anonymous mappings of their own (where the system
 * has mmap), so that freeing one gives its pages back to the system at once. From the C
 * library's heap they would not be: glibc raises its own mapping threshold to the size of
 * any mapped block freed (up to 32 MiB), after which a plan's buffers come from the heap,
 * where what a released plan leaves is kept resident and, among the caller's long-lived
 * allocations made meanwhile, is too fragmented for the next large request to reuse (a
 * budgeted PyCBC job kept 2.3 GiB so). Smaller blocks are the C library's. Every block from
 * ap_alloc64, ap_zalloc64 or ap_scratch64 is freed with ap_free, which frees a malloc'd
 * block too.
 *
 * Scratch a function frees before it returns comes from ap_scratch64, always the C library's
 * heap, where it is made often enough that a mapping would cost each call an mmap, an munmap
 * and a page fault per page (the tier-0 screeners' pair scores once made thousands such blocks
 * while a leaf bank was built: as mappings they cost a budgeted job 8% of its time). Larger
 * scratch made once per block or per run (the simulation's draws, a correlation group's rows,
 * the peak queues) comes from ap_alloc64, so that it is a mapping freed back to the system;
 * while a budgeted search keeps freed mappings (ap_map_keep), the next call reuses one. */
#define AP_MAP_MIN ((size_t)128 << 10)
#if defined(__unix__) || defined(__APPLE__)
#define AP_HAVE_MAP 1
#else
#define AP_HAVE_MAP 0
#endif

#ifdef __cplusplus
extern "C" {
#endif
/* A 64-byte aligned block of at least bytes bytes (a mapping from AP_MAP_MIN), or NULL. */
void *ap_alloc64_raw(size_t bytes);
/* A 64-byte aligned block of at least bytes bytes from the C library's heap, or NULL: a
   function's scratch, freed before it returns. */
void *ap_scratch64_raw(size_t bytes);
/* ap_alloc64_raw's block, zero-filled. */
void *ap_zalloc64_raw(size_t bytes);
/* Free p: a block of ap_alloc64_raw, ap_zalloc64_raw, malloc, calloc or realloc, or NULL. */
void ap_free(void *p);
/* The bytes of p's mapping when ap_alloc64_raw mapped it, else 0. */
size_t ap_mapped_bytes(const void *p);
/* Keep freed mappings for reuse, up to limit bytes of them (0: none, unmapping those kept);
   returns the limit before. */
size_t ap_map_keep(size_t limit);
/* Return free glibc heap arenas to the OS when supported (no-op elsewhere). */
void ap_heap_trim(void);
/* The mappings live and their bytes, and the freed ones kept and theirs. */
void ap_map_stats(size_t *count, size_t *bytes, size_t *idle_count, size_t *idle);
#ifdef __cplusplus
}
#endif

/* The bytes the allocator holds for block p (from ap_alloc64, malloc, calloc or realloc), or
 * 0 for NULL: its usable size, which is what the heap gives up for it. The plans' byte counts
 * (ap_hmf_nbytes, ap_mf_nbytes, ap_plan_nbytes) add this up over the blocks they own, so they
 * are what the allocator holds, not sizes worked out from the plan's dimensions. Linux (glibc
 * and musl) and macOS report it; elsewhere this reports 0. */
#if defined(__APPLE__)
#include <malloc/malloc.h>
static inline size_t ap_block_bytes(const void *p) {
  size_t m = ap_mapped_bytes(p);
  return m ? m : (p ? malloc_size(p) : 0);
}
#elif defined(__linux__)
#include <malloc.h>
static inline size_t ap_block_bytes(const void *p) {
  size_t m = ap_mapped_bytes(p);
  return m ? m : (p ? malloc_usable_size((void *)p) : 0);
}
#else
static inline size_t ap_block_bytes(const void *p) { return ap_mapped_bytes(p); }
#endif

#ifdef __cplusplus
/* C++ has no implicit void* conversion, and the kernels assign the result to
   a dozen different pointer types.  Returning a proxy that converts on demand
   keeps every call site identical between the C and C++ builds, rather than
   sprinkling casts that only one of the two needs. */
struct ap_alloc_proxy {
  void *p;
  template <typename T> operator T *() const { return static_cast<T *>(p); }
};
static inline ap_alloc_proxy ap_alloc64(size_t bytes) {
  return ap_alloc_proxy{ap_alloc64_raw(bytes)};
}
static inline ap_alloc_proxy ap_zalloc64(size_t bytes) {
  return ap_alloc_proxy{ap_zalloc64_raw(bytes)};
}
static inline ap_alloc_proxy ap_scratch64(size_t bytes) {
  return ap_alloc_proxy{ap_scratch64_raw(bytes)};
}
#else
#define ap_alloc64(bytes) ap_alloc64_raw(bytes)
#define ap_zalloc64(bytes) ap_zalloc64_raw(bytes)
#define ap_scratch64(bytes) ap_scratch64_raw(bytes)
#endif
#endif
