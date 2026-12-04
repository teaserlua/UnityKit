/* Read-only game files served over HTTP (web builds). The index and block cache live in uew_files.js. */
#define _GNU_SOURCE
#include "host.h"
#include "sched.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#ifdef __EMSCRIPTEN__
#include <emscripten.h>
#include <emscripten/threading.h>
#include <sys/types.h>

EM_JS_DEPS(uew_remote, "$stringToNewUTF8,$UTF8ToString");
int uew_rf_find(const char* path, double* size, double* mtime);
char* uew_rf_list(const char* path);
int uew_rf_read_cached(int id, double off, int len, uint8_t* dst);
EM_ASYNC_JS(int, uew_rf_read, (int id, double off, int len, uint8_t* dst), {
    return await Module.uewFiles.read(id, off, len, Number(dst));     /* (dst is a BigInt in memory64 builds) */
});
void uew_rf_start(int id, double off, int len);
int uew_rf_ready(int id, double off, int len);
static int rf_ready(GThread* t) { return uew_rf_ready((int)t->block_a, (double)t->block_b, (int)t->block_n); }
INIT_FN(rf_names) { sched_name_check(rf_ready, "file download", NULL); }

typedef struct { int id; uint64_t size, pos; } RFile;

#ifdef UEW_THREADS
#include <pthread.h>
/* Real threads: the download cache lives in uew_files.js on the page's thread, so every read from another core was a
   synchronous call proxied there, served only when that thread (which also runs game threads) next stopped: the main
   thread waited in ReadFile, holding the global lock, ~18% of its time in GoreBox. Whole 1 MB blocks are copied once
   into this cache in shared memory; reads that land in them (Unity reads files in small sequential pieces) are a
   memcpy on the calling core. */
enum { RC_BLOCK = 1 << 20, RC_SLOTS = 48 };
typedef struct { int id; uint32_t len; uint64_t blk, used; uint8_t* data; } RcSlot;
static RcSlot rc[RC_SLOTS];
static uint64_t rc_clock;
static pthread_mutex_t rc_mu = PTHREAD_MUTEX_INITIALIZER;
/* bytes copied from the cache at pos (0: not cached) */
static size_t rc_get(RFile* f, uint8_t* buf, size_t n)
{
    uint64_t blk = f->pos / RC_BLOCK, in = f->pos % RC_BLOCK;
    size_t got = 0;
    pthread_mutex_lock(&rc_mu);
    for (int i = 0; i < RC_SLOTS; i++)
        if (rc[i].data && rc[i].id == f->id && rc[i].blk == blk && in < rc[i].len) {
            got = rc[i].len - in < n ? (size_t)(rc[i].len - in) : n;
            memcpy(buf, rc[i].data + in, got);
            rc[i].used = ++rc_clock;
            break;
        }
    pthread_mutex_unlock(&rc_mu);
    return got;
}
/* copies the block holding pos from the page's cache (one proxied call), if the page has it */
static int rc_fill(RFile* f)
{
    uint64_t blk = f->pos / RC_BLOCK, off = blk * RC_BLOCK;
    uint32_t len = (uint32_t)(f->size - off < RC_BLOCK ? f->size - off : RC_BLOCK);
    uint8_t* d = malloc(len);
    if (!d) return 0;
    if (uew_rf_read_cached(f->id, (double)off, (int)len, d) != (int)len) { free(d); return 0; }
    pthread_mutex_lock(&rc_mu);
    int v = 0;
    for (int i = 0; i < RC_SLOTS; i++) {
        if (!rc[i].data) { v = i; break; }
        if (rc[i].used < rc[v].used) v = i;
    }
    free(rc[v].data);
    rc[v] = (RcSlot){ f->id, len, blk, ++rc_clock, d };
    pthread_mutex_unlock(&rc_mu);
    return 1;
}
#endif

static ssize_t rf_read(void* p, char* buf, size_t n)
{
    RFile* f = p;
    if (f->pos >= f->size) return 0;
    if (n > f->size - f->pos) n = (size_t)(f->size - f->pos);
#ifdef UEW_THREADS
    if (!emscripten_is_main_runtime_thread() && n) {
        size_t got = rc_get(f, (uint8_t*)buf, n);
        if (!got && rc_fill(f)) got = rc_get(f, (uint8_t*)buf, n);
        if (got) { f->pos += got; return (ssize_t)got; }
    }
#endif
    /* UnityWasm: one wait covers at most 4 MB. A read waits until every block of its range is cached, so a read bigger
       than the download cache (Unity reads hundreds of MB of resources.assets.resS at once) never completed: its
       first blocks were evicted before the last ones arrived. stdio calls again for the rest */
    if (n > (4u << 20)) n = 4u << 20;
    int r = uew_rf_read_cached(f->id, (double)f->pos, (int)n, (uint8_t*)buf);
    if (r < 0 && n) {
        /* only this thread waits for the download; the others keep running */
        GThread* t = sched_current();
        /* UnityWasm: other downloads (boot prefetch, other threads) can push a block out of the cache between its
           arrival and this thread's turn, and then nothing fetches it again: wait a second at a time and ask again */
        uint64_t host_ticks_ns(void);
        for (int tries = 0; r < 0 && tries < 600; tries++) {
            uew_rf_start(f->id, (double)f->pos, (int)n);
            t->block_a = (uint64_t)f->id;
            t->block_b = f->pos;
            t->block_n = (uint32_t)n;
            sched_block_ext(sched_current_cpu(), rf_ready, host_ticks_ns() + 1000000000ull);
            r = uew_rf_read_cached(f->id, (double)f->pos, (int)n, (uint8_t*)buf);
        }
    }
#ifdef UEW_THREADS
    /* the waiting read runs in the page's file cache, which only the page's thread can reach */
    if (r < 0 && !emscripten_is_main_runtime_thread()) return -1;
#endif
    if (r < 0) r = uew_rf_read(f->id, (double)f->pos, (int)n, (uint8_t*)buf);
    if (r < 0) return -1;
    f->pos += (uint64_t)r;
    return r;
}

static int rf_seek(void* p, off_t* off, int whence)
{
    RFile* f = p;
    int64_t base = whence == SEEK_SET ? 0 : whence == SEEK_CUR ? (int64_t)f->pos : (int64_t)f->size;
    int64_t np = base + (int64_t)*off;
    if (np < 0) return -1;
    f->pos = (uint64_t)np;
    *off = (off_t)np;
    return 0;
}

static int rf_close(void* p) { free(p); return 0; }

int host_remote_stat(const char* path, HostStat* st)
{
    double size, mtime;
    int id = uew_rf_find(path, &size, &mtime);
    if (id == -2) return -1;
    st->is_dir = id == -1;
    st->size = (uint64_t)size;
    st->mtime = (uint64_t)mtime;
    return 1;
}

int host_remote_list(const char* path, void (*cb)(void* ctx, const char* name, int is_dir, uint64_t size, uint64_t mtime), void* ctx)
{
    char* s = uew_rf_list(path);
    if (!s) return -1;
    /* name \t dir \t size \t mtime \n */
    for (char* line = s; *line;) {
        char* end = strchr(line, '\n');
        if (end) *end = 0;
        char* t1 = strchr(line, '\t');
        if (t1) {
            *t1 = 0;
            int dir = t1[1] == '1';
            char* t2 = strchr(t1 + 1, '\t');
            uint64_t size = t2 ? strtoull(t2 + 1, &t2, 10) : 0;
            uint64_t mtime = t2 && *t2 ? strtoull(t2 + 1, NULL, 10) : 0;
            cb(ctx, line, dir, size, mtime);
        }
        if (!end) break;
        line = end + 1;
    }
    free(s);
    return 1;
}

FILE* host_fopen(const char* path, const char* mode)
{
    double size, mtime;
    int id = uew_rf_find(path, &size, &mtime);
    if (id < 0) return fopen(path, mode);
    if (strchr(mode, 'w') || strchr(mode, '+') || strchr(mode, 'a')) return NULL;
    RFile* f = calloc(1, sizeof *f);
    f->id = id;
    f->size = (uint64_t)size;
    cookie_io_functions_t io = { rf_read, NULL, rf_seek, rf_close };
    FILE* fp = fopencookie(f, "rb", io);
    if (!fp) { free(f); return NULL; }
    setvbuf(fp, NULL, _IONBF, 0);
    return fp;
}
#else
int host_remote_stat(const char* path, HostStat* st) { (void)path; (void)st; return -1; }
int host_remote_list(const char* path, void (*cb)(void*, const char*, int, uint64_t, uint64_t), void* ctx) { (void)path; (void)cb; (void)ctx; return -1; }
FILE* host_fopen(const char* path, const char* mode) { return fopen(path, mode); }
#endif
