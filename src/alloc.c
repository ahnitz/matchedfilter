/* Large blocks as their own mappings (see alloc.h).
 *
 * A block of AP_MAP_MIN bytes or more is an anonymous mapping of its own, and the mappings
 * live are kept in a table (address -> mapped bytes) so that ap_free and ap_block_bytes can
 * tell such a block from one the C library's allocator holds. The table is an open-addressed
 * hash with linear probing, deleted from by shifting back (no tombstones), under one mutex:
 * a lookup is a few loads, against an mmap or munmap system call per large block.
 *
 * While a caller asks for it (ap_map_keep), freed mappings are kept idle, up to a limit of
 * bytes, and a block is taken from the smallest idle mapping that holds it (the rest of it
 * kept idle as a mapping of its own): a search under a memory budget keeps what one block's leaf banks
 * held for the next block's, whose pages are then written without being faulted in and
 * zeroed again, and gives them all back when its run ends. Without a keep, a freed mapping
 * is unmapped at once.
 */
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#ifdef __GLIBC__
#include <malloc.h>
#endif
#include "alloc.h"

#if AP_HAVE_MAP
#include <pthread.h>
#include <sys/mman.h>
#include <unistd.h>

typedef struct { uintptr_t addr; size_t bytes; } map_slot;

static pthread_mutex_t map_lock = PTHREAD_MUTEX_INITIALIZER;
static map_slot *map_tab = NULL;      /* capacity map_cap (a power of two), addr 0 = empty */
static size_t map_cap = 0, map_live = 0, map_bytes = 0;

/* A fork copies the lock as it is: taken by another thread at that moment, the child's first
   allocation would wait on it forever. The lock is held across the fork, so the tables are
   copied whole, and released on both sides. */
static void map_lock_prepare(void) { pthread_mutex_lock(&map_lock); }
static void map_lock_release(void) { pthread_mutex_unlock(&map_lock); }
__attribute__((constructor)) static void map_lock_atfork(void) {
  pthread_atfork(map_lock_prepare, map_lock_release, map_lock_release);
}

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

#if AP_HAVE_MAP
static size_t page_size(void) {
  static size_t page = 0;
  if (!page) page = (size_t)sysconf(_SC_PAGESIZE);
  return page;
}

/* Freed mappings kept for reuse (ap_map_keep): sorted by length, each a whole mapping. */
typedef struct { uintptr_t addr; size_t len; } idle_map;
static idle_map *idle_tab = NULL;
static size_t idle_n = 0, idle_cap = 0, idle_bytes = 0, idle_limit = 0;

/* The first idle mapping of at least len bytes (idle_n when none); the lock is held. */
static size_t idle_lower(size_t len) {
  size_t a = 0, b = idle_n;
  while (a < b) {
    size_t m = (a + b) / 2;
    if (idle_tab[m].len < len) a = m + 1; else b = m;
  }
  return a;
}

static idle_map idle_take(size_t i) {
  idle_map e = idle_tab[i];
  memmove(idle_tab + i, idle_tab + i + 1, (idle_n - i - 1) * sizeof(idle_map));
  idle_n--; idle_bytes -= e.len;
  return e;
}

/* Keep (addr, len) idle; the lock is held. 0, or -1 when there is no room to. */
static int idle_put(uintptr_t addr, size_t len) {
  if (idle_bytes + len > idle_limit) return -1;
  if (idle_n == idle_cap) {
    size_t cap = idle_cap ? 2 * idle_cap : 256;
    idle_map *t = (idle_map *)realloc(idle_tab, cap * sizeof(idle_map));
    if (!t) return -1;
    idle_tab = t; idle_cap = cap;
  }
  size_t i = idle_lower(len);
  memmove(idle_tab + i + 1, idle_tab + i, (idle_n - i) * sizeof(idle_map));
  idle_tab[i].addr = addr; idle_tab[i].len = len;
  idle_n++; idle_bytes += len;
  return 0;
}

/* A mapping of len bytes (page multiple), *reused set when it held other data. */
static void *map_get(size_t len, int *reused) {
  uintptr_t got = 0, tail = 0;
  size_t tail_len = 0;
  idle_map drop[64];
  pthread_mutex_lock(&map_lock);
  size_t i = idle_lower(len);
  if (i < idle_n) {
    /* the smallest idle mapping that holds len: its head; its tail stays idle (its pages
       are faulted in already), or is unmapped when too short for a block of its own */
    idle_map e = idle_take(i);
    got = e.addr;
    if (e.len > len) {
      tail = e.addr + len; tail_len = e.len - len;
      if (tail_len >= AP_MAP_MIN && idle_put(tail, tail_len) == 0) tail_len = 0;
    }
    pthread_mutex_unlock(&map_lock);
  } else {
    /* none holds len: unmap as many idle bytes as the new mapping takes, smallest first,
       so that what is mapped, live and idle, does not grow while any is idle */
    size_t freed = 0;
    for (;;) {
      int ndrop = 0;
      while (idle_n && freed < len && ndrop < 64) {
        drop[ndrop] = idle_take(0);
        freed += drop[ndrop++].len;
      }
      if (!ndrop) {
        pthread_mutex_unlock(&map_lock);
        break;
      }
      pthread_mutex_unlock(&map_lock);
      for (int k = 0; k < ndrop; k++) munmap((void *)drop[k].addr, drop[k].len);
      if (freed >= len) break;
      pthread_mutex_lock(&map_lock);
    }
  }
  if (tail_len) munmap((void *)tail, tail_len);
  *reused = got != 0;
  if (got) return (void *)got;
  void *p = mmap(NULL, len, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
  return p == MAP_FAILED ? NULL : p;
}

/* A block of bytes (a multiple of 64): a mapping from AP_MAP_MIN, else the heap's. */
static void *alloc_block(size_t bytes, int *need_zero, size_t *alloc_bytes) {
  if (bytes >= AP_MAP_MIN) {
    const size_t page = page_size();
    const size_t len = (bytes + page - 1) / page * page;
    int reused = 0;
    void *p = map_get(len, &reused);
    if (p) {
      pthread_mutex_lock(&map_lock);
      int rc = map_insert((uintptr_t)p, len);
      pthread_mutex_unlock(&map_lock);
      if (rc == 0) {
        *need_zero = reused;
        *alloc_bytes = len;
        return p;
      }
      munmap(p, len);
    }
    /* no mapping (or no room to record one): the C library's allocator */
  }
  *need_zero = 1;
  *alloc_bytes = bytes;
  return heap_alloc64(bytes);
}
#else
static void *alloc_block(size_t bytes, int *need_zero, size_t *alloc_bytes) {
  *need_zero = 1;
  *alloc_bytes = bytes;
  return heap_alloc64(bytes);
}
#endif

void *ap_alloc64_raw(size_t bytes) {
  int need_zero;
  size_t alloc_bytes;
  return alloc_block(round64(bytes), &need_zero, &alloc_bytes);
}

void *ap_zalloc64_raw(size_t bytes) {
  int need_zero;
  size_t alloc_bytes;
  void *p = alloc_block(round64(bytes), &need_zero, &alloc_bytes);
  /* a fresh mapping reads as zero; a reused one or the heap's does not */
  if (p && need_zero) memset(p, 0, alloc_bytes);
  return p;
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
  int kept = 0;
  if (j != (size_t)-1) {
    len = map_tab[j].bytes;
    map_remove(j);
    kept = idle_put((uintptr_t)p, len) == 0;
  }
  pthread_mutex_unlock(&map_lock);
  if (len) {
    if (!kept) munmap(p, len);
    return;
  }
#endif
  free(p);
}

size_t ap_map_keep(size_t limit) {
#if AP_HAVE_MAP
  idle_map drop[64];
  pthread_mutex_lock(&map_lock);
  const size_t prev = idle_limit;
  idle_limit = limit;
  for (;;) {
    /* unmap idle mappings, largest first, until they fit the new limit */
    int ndrop = 0;
    while (idle_bytes > idle_limit && ndrop < 64) drop[ndrop++] = idle_take(idle_n - 1);
    if (!ndrop) break;
    pthread_mutex_unlock(&map_lock);
    for (int k = 0; k < ndrop; k++) munmap((void *)drop[k].addr, drop[k].len);
    pthread_mutex_lock(&map_lock);
  }
  if (!idle_n && !idle_limit) { free(idle_tab); idle_tab = NULL; idle_cap = 0; }
  pthread_mutex_unlock(&map_lock);
  return prev;
#else
  (void)limit;
  return 0;
#endif
}

void ap_heap_trim(void) {
#ifdef __GLIBC__
  malloc_trim(0);
#endif
}

void ap_map_stats(size_t *count, size_t *bytes, size_t *idle_count, size_t *idle) {
#if AP_HAVE_MAP
  pthread_mutex_lock(&map_lock);
  *count = map_live; *bytes = map_bytes; *idle_count = idle_n; *idle = idle_bytes;
  pthread_mutex_unlock(&map_lock);
#else
  *count = 0; *bytes = 0; *idle_count = 0; *idle = 0;
#endif
}
