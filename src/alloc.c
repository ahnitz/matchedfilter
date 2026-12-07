/* Large blocks as their own mappings (see alloc.h).
 *
 * A block of AP_MAP_MIN bytes or more is an anonymous mapping of its own, and the mappings
 * live are kept in a table (address -> mapped bytes) so that ap_free and ap_block_bytes can
 * tell such a block from one the C library's allocator holds. The table is an open-addressed
 * hash with linear probing, deleted from by shifting back (no tombstones), under one mutex:
 * a lookup is a few loads, against an mmap or munmap system call per large block.
 */
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include "alloc.h"

#if AP_HAVE_MAP
#include <pthread.h>
#include <sys/mman.h>
#include <unistd.h>

typedef struct { uintptr_t addr; size_t bytes; } map_slot;

static pthread_mutex_t map_lock = PTHREAD_MUTEX_INITIALIZER;
static map_slot *map_tab = NULL;      /* capacity map_cap (a power of two), addr 0 = empty */
static size_t map_cap = 0, map_live = 0, map_bytes = 0;

static size_t map_hash(uintptr_t a, size_t cap) {
  /* mapped addresses are page aligned: hash the page number */
  uint64_t h = (uint64_t)(a >> 12) * 0x9E3779B97F4A7C15ull;
  return (size_t)(h >> 20) & (cap - 1);
}

/* Insert (a, bytes); the lock is held. Returns 0, or -1 when the table cannot grow. */
static int map_insert(uintptr_t a, size_t bytes) {
  if (2 * (map_live + 1) > map_cap) {
    size_t cap = map_cap ? 2 * map_cap : 1024;
    map_slot *t = (map_slot *)calloc(cap, sizeof(map_slot));
    if (!t) return -1;
    for (size_t i = 0; i < map_cap; i++)
      if (map_tab[i].addr) {
        size_t j = map_hash(map_tab[i].addr, cap);
        while (t[j].addr) j = (j + 1) & (cap - 1);
        t[j] = map_tab[i];
      }
    free(map_tab);
    map_tab = t; map_cap = cap;
  }
  size_t j = map_hash(a, map_cap);
  while (map_tab[j].addr) j = (j + 1) & (map_cap - 1);
  map_tab[j].addr = a; map_tab[j].bytes = bytes;
  map_live++; map_bytes += bytes;
  return 0;
}

/* The slot of a, or (size_t)-1; the lock is held. */
static size_t map_find(uintptr_t a) {
  if (!map_cap) return (size_t)-1;
  for (size_t j = map_hash(a, map_cap);; j = (j + 1) & (map_cap - 1)) {
    if (!map_tab[j].addr) return (size_t)-1;
    if (map_tab[j].addr == a) return j;
  }
}

/* Remove slot j, shifting later entries of its run back; the lock is held. */
static void map_remove(size_t j) {
  map_live--; map_bytes -= map_tab[j].bytes;
  map_tab[j].addr = 0;
  for (size_t k = (j + 1) & (map_cap - 1); map_tab[k].addr; k = (k + 1) & (map_cap - 1)) {
    size_t home = map_hash(map_tab[k].addr, map_cap);
    /* the entry at k may move to j if its home is not cyclically within (j, k] */
    if ((k > j) ? (home <= j || home > k) : (home <= j && home > k)) {
      map_tab[j] = map_tab[k];
      map_tab[k].addr = 0;
      j = k;
    }
  }
}
#endif

/* A 64-byte aligned block from the C library's allocator, its size a multiple of 64. */
static void *heap_alloc64(size_t bytes) {
/* aligned_alloc arrived in macOS 10.15, and wheels are built against a 10.13
   deployment target, so on Apple take posix_memalign -- which has always been
   there -- rather than emit an availability warning and risk the symbol. */
#if (defined(_ISOC11_SOURCE) || (defined(__STDC_VERSION__) && __STDC_VERSION__ >= 201112L)) \
    && !defined(__APPLE__)
  return aligned_alloc(AP_ALIGN, bytes);
#else
  void *p = NULL;
  if (posix_memalign(&p, AP_ALIGN, bytes) != 0) return NULL;
  return p;
#endif
}

static size_t round64(size_t bytes) {
  if (!bytes) bytes = AP_ALIGN;
  size_t r = bytes % AP_ALIGN;
  return r ? bytes + AP_ALIGN - r : bytes;
}

void *ap_scratch64_raw(size_t bytes) {
  return heap_alloc64(round64(bytes));
}

void *ap_alloc64_raw(size_t bytes) {
  bytes = round64(bytes);
#if AP_HAVE_MAP
  if (bytes >= AP_MAP_MIN) {
    const size_t page = (size_t)sysconf(_SC_PAGESIZE);
    const size_t len = (bytes + page - 1) / page * page;
    void *p = mmap(NULL, len, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (p != MAP_FAILED) {
      pthread_mutex_lock(&map_lock);
      int rc = map_insert((uintptr_t)p, len);
      pthread_mutex_unlock(&map_lock);
      if (rc == 0) return p;
      munmap(p, len);
    }
    /* no mapping (or no room to record one): the C library's allocator */
  }
#endif
  return heap_alloc64(bytes);
}

void *ap_zalloc64_raw(size_t bytes) {
  void *p = ap_alloc64_raw(bytes);
  if (p && ap_mapped_bytes(p) == 0) memset(p, 0, bytes ? bytes : 1);
  return p;   /* a fresh mapping reads as zero */
}

size_t ap_mapped_bytes(const void *p) {
#if AP_HAVE_MAP
  if (!p) return 0;
  pthread_mutex_lock(&map_lock);
  size_t j = map_find((uintptr_t)p);
  size_t bytes = j == (size_t)-1 ? 0 : map_tab[j].bytes;
  pthread_mutex_unlock(&map_lock);
  return bytes;
#else
  (void)p;
  return 0;
#endif
}

void ap_free(void *p) {
  if (!p) return;
#if AP_HAVE_MAP
  pthread_mutex_lock(&map_lock);
  size_t j = map_find((uintptr_t)p), len = 0;
  if (j != (size_t)-1) {
    len = map_tab[j].bytes;
    map_remove(j);
  }
  pthread_mutex_unlock(&map_lock);
  if (len) {
    munmap(p, len);
    return;
  }
#endif
  free(p);
}

void ap_map_stats(size_t *count, size_t *bytes) {
#if AP_HAVE_MAP
  pthread_mutex_lock(&map_lock);
  *count = map_live; *bytes = map_bytes;
  pthread_mutex_unlock(&map_lock);
#else
  *count = 0; *bytes = 0;
#endif
}
