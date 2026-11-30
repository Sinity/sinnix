// memory-stall-killer: when the machine stalls for want of memory, kill the
// newest unit of agent work, whole, and wait for its memory to come back.
//
// Two shapes of stall fire it.
//
// Thrash: zram is full, so reclaim can only drop file pages (programs,
// libraries, databases), which are read straight back from disk. Memory
// pressure stays low (1 to 12% on this host's recorded freezes) and
// MemAvailable stays high, because file cache counts as available; what
// shows is the working-set refault rate of file pages and I/O pressure. So
// it acts when, over the last --thrash-seconds, file refaults averaged at
// least --thrash-refaults pages a second, every task was stalled on I/O at
// least --thrash-io-percent of the time, and free swap never rose above
// --thrash-swap-free-percent. Heavy healthy disk work has the I/O pressure
// but not the refaults; a machine with free swap can still move anonymous
// memory out of the way.
//
// Memory stall: the kernel wakes it through a pressure-stall trigger on
// /proc/pressure/memory ("full": every non-idle task waiting on memory for
// --stall-ms within --window-ms; Documentation/accounting/psi.rst). A stall
// alone is not enough: a group throttled at its own MemoryHigh, or the only
// work on an otherwise idle machine, stalls just as fully while the machine
// has memory to spare. So it acts only when MemAvailable is also at or below
// --available-percent of physical memory.
//
// The victim is the newest leaf cgroup at or below a --parent glob (a path
// below /sys/fs/cgroup) holding at least --min-mib of anonymous memory plus
// swap. Its age is the directory's mtime, which cgroupfs sets at creation
// and changes only when a child cgroup comes or goes, which a leaf has not
// had. Everything in it dies at once through cgroup.kill, and it is marked
// the way systemd-oomd marks its kills, so systemd ends the unit with result
// "oom-kill". No other victim is chosen until that cgroup is empty and
// --settle seconds have passed, and the thrash window starts over.
//
// Nothing is allocated after startup: files are read with read(2) into
// stack buffers, directories with getdents64, and the stack the search uses
// is touched before mlockall, so a kill never waits on a page fault.

#define _GNU_SOURCE
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <fnmatch.h>
#include <getopt.h>
#include <limits.h>
#include <poll.h>
#include <stdarg.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/xattr.h>
#include <time.h>
#include <unistd.h>

#define CGROUP_ROOT "/sys/fs/cgroup"
#define MAX_PARENTS 64

static const char* parents[MAX_PARENTS];
static int parent_count;
static long long min_bytes = 256LL << 20;
static double settle_secs = 3;
static long stall_ms = 300;
static long window_ms = 2000;
static double available_percent = 20;
static long thrash_refaults = 20000;
static double thrash_io_percent = 50;
static double thrash_swap_free_percent = 15;
static int thrash_seconds = 10;
static bool dry_run;

#define MAX_SAMPLES 128

// One sample a second for the thrash test.
typedef struct {
    struct timespec at;
    long long refaults; // workingset_refault_file
    long long io_full_us; // /proc/pressure/io full total
    double swap_free_pct;
} sample_t;

typedef struct {
    char path[PATH_MAX];
    long long mem, anon, swap;
    int nprocs;
    struct timespec created;
} victim_t;

struct linux_dirent64 {
    unsigned long long d_ino;
    long long d_off;
    unsigned short d_reclen;
    unsigned char d_type;
    char d_name[];
};

static void say(const char* fmt, ...)
{
    va_list ap;
    va_start(ap, fmt);
    vfprintf(stderr, fmt, ap);
    va_end(ap);
}

static __attribute__((noreturn)) void die(const char* fmt, ...)
{
    va_list ap;
    va_start(ap, fmt);
    vfprintf(stderr, fmt, ap);
    va_end(ap);
    exit(1);
}

static double secs_since(const struct timespec* t0)
{
    struct timespec t1;
    clock_gettime(CLOCK_MONOTONIC, &t1);
    return (double)(t1.tv_sec - t0->tv_sec) + (double)(t1.tv_nsec - t0->tv_nsec) / 1e9;
}

// Read dir/file into buf, NUL-terminated. Returns bytes read or -1.
static ssize_t read_file(const char* dir, const char* file, char* buf, size_t size)
{
    char path[PATH_MAX + 32];
    snprintf(path, sizeof(path), "%s/%s", dir, file);
    int fd = open(path, O_RDONLY | O_CLOEXEC);
    if (fd < 0)
        return -1;
    ssize_t len = read(fd, buf, size - 1);
    close(fd);
    if (len < 0)
        return -1;
    buf[len] = 0;
    return len;
}

static long long read_ll(const char* dir, const char* file, long long fallback)
{
    char buf[64];
    if (read_file(dir, file, buf, sizeof(buf)) <= 0)
        return fallback;
    return strtoll(buf, NULL, 10);
}

// The value of "key" in a "key value" file such as memory.stat, or -1.
static long long read_key(const char* dir, const char* file, const char* key)
{
    char buf[16384];
    if (read_file(dir, file, buf, sizeof(buf)) <= 0)
        return -1;
    size_t klen = strlen(key);
    for (char* line = buf; line && *line; line = strchr(line, '\n') ? strchr(line, '\n') + 1 : NULL) {
        if (strncmp(line, key, klen) == 0 && (line[klen] == ' ' || line[klen] == ':'))
            return strtoll(line + klen + 1, NULL, 10);
    }
    return -1;
}

static int count_procs(const char* dir)
{
    char path[PATH_MAX + 32];
    snprintf(path, sizeof(path), "%s/cgroup.procs", dir);
    int fd = open(path, O_RDONLY | O_CLOEXEC);
    if (fd < 0)
        return 0;
    int n = 0;
    char buf[1024];
    ssize_t len;
    while ((len = read(fd, buf, sizeof(buf))) > 0)
        for (ssize_t i = 0; i < len; i++)
            n += buf[i] == '\n';
    close(fd);
    return n;
}

// A removed cgroup counts as empty.
static bool is_empty(const char* dir)
{
    char buf[256];
    if (read_file(dir, "cgroup.events", buf, sizeof(buf)) < 0)
        return true;
    return strstr(buf, "populated 0") != NULL;
}

static void consider_leaf(const char* dir, victim_t* best)
{
    // What a kill frees is anonymous memory and swap; page cache charged to
    // the group (an idle nix-daemon holds hundreds of MiB) stays behind.
    long long anon = read_key(dir, "memory.stat", "anon");
    if (anon < 0)
        return; // no memory controller here
    long long swap = read_ll(dir, "memory.swap.current", 0);
    if (anon + swap < min_bytes)
        return;
    int nprocs = count_procs(dir);
    if (nprocs == 0)
        return;
    struct stat st;
    if (stat(dir, &st) != 0)
        return;
    if (best->path[0] && (st.st_mtim.tv_sec < best->created.tv_sec
                             || (st.st_mtim.tv_sec == best->created.tv_sec && st.st_mtim.tv_nsec <= best->created.tv_nsec)))
        return;
    snprintf(best->path, sizeof(best->path), "%s", dir);
    best->mem = read_ll(dir, "memory.current", anon);
    best->anon = anon;
    best->swap = swap;
    best->nprocs = nprocs;
    best->created = st.st_mtim;
}

typedef void visit_fn(char* path, size_t len, const char* rest, victim_t* best);

// visit() each subdirectory of path matching pattern (NULL: all). path is a
// PATH_MAX buffer of length len, extended in place and restored. Returns
// whether path has any subdirectory.
static bool each_subdir(char* path, size_t len, const char* pattern, visit_fn* visit, const char* rest, victim_t* best)
{
    int fd = open(path, O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    if (fd < 0)
        return false;
    bool any = false;
    char buf[2048] __attribute__((aligned(8)));
    long n;
    while ((n = syscall(SYS_getdents64, fd, buf, sizeof(buf))) > 0) {
        for (long off = 0; off < n;) {
            struct linux_dirent64* e = (struct linux_dirent64*)(buf + off);
            off += e->d_reclen;
            if (e->d_type != DT_DIR || e->d_name[0] == '.')
                continue;
            any = true;
            if (pattern && fnmatch(pattern, e->d_name, 0) != 0)
                continue;
            size_t name_len = strlen(e->d_name);
            if (len + 1 + name_len >= PATH_MAX)
                continue;
            path[len] = '/';
            memcpy(path + len + 1, e->d_name, name_len + 1);
            visit(path, len + 1 + name_len, rest, best);
            path[len] = 0;
        }
    }
    close(fd);
    return any;
}

// Every leaf cgroup at or below path.
static void scan(char* path, size_t len, const char* rest, victim_t* best)
{
    if (!each_subdir(path, len, NULL, scan, rest, best))
        consider_leaf(path, best);
}

// Follow the remaining components of a --parent pattern, then scan.
static void walk(char* path, size_t len, const char* rest, victim_t* best)
{
    while (*rest == '/')
        rest++;
    if (!*rest) {
        struct stat st;
        if (stat(path, &st) == 0 && S_ISDIR(st.st_mode))
            scan(path, len, NULL, best);
        return;
    }
    const char* end = strchrnul(rest, '/');
    char component[NAME_MAX + 1];
    size_t clen = (size_t)(end - rest);
    if (clen > NAME_MAX)
        return;
    memcpy(component, rest, clen);
    component[clen] = 0;
    each_subdir(path, len, component, walk, end, best);
}

static bool find_newest(victim_t* victim)
{
    memset(victim, 0, sizeof(*victim));
    char path[PATH_MAX];
    for (int i = 0; i < parent_count; i++) {
        snprintf(path, sizeof(path), "%s", CGROUP_ROOT);
        walk(path, strlen(path), parents[i], victim);
    }
    return victim->path[0] != 0;
}

// systemd reads these attributes on a unit's cgroup when its processes die,
// and ends the unit with result "oom-kill", as after a systemd-oomd kill.
static void bump_xattr(const char* dir, const char* name, long long by)
{
    char buf[32] = { 0 };
    long long cur = 0;
    if (getxattr(dir, name, buf, sizeof(buf) - 1) > 0)
        cur = strtoll(buf, NULL, 10);
    snprintf(buf, sizeof(buf), "%lld", cur + by);
    if (setxattr(dir, name, buf, strlen(buf), 0) != 0)
        say("could not set %s on %s: %s\n", name, dir, strerror(errno));
}

static bool kill_cgroup(const victim_t* v)
{
    char path[PATH_MAX + 16];
    snprintf(path, sizeof(path), "%s/cgroup.kill", v->path);
    if (dry_run)
        return true;
    bump_xattr(v->path, "user.oomd_ooms", 1);
    int fd = open(path, O_WRONLY | O_CLOEXEC);
    if (fd < 0 || write(fd, "1", 1) != 1) {
        say("could not kill %s: %s\n", v->path + strlen(CGROUP_ROOT), strerror(errno));
        if (fd >= 0)
            close(fd);
        return false;
    }
    close(fd);
    bump_xattr(v->path, "user.oomd_kill", v->nprocs);
    return true;
}

// MemAvailable and MemTotal from /proc/meminfo, in KiB.
static bool read_meminfo(long long* avail, long long* total)
{
    *avail = read_key("/proc", "meminfo", "MemAvailable");
    *total = read_key("/proc", "meminfo", "MemTotal");
    return *avail >= 0 && *total > 0;
}

static bool take_sample(sample_t* s)
{
    clock_gettime(CLOCK_MONOTONIC, &s->at);
    s->refaults = read_key("/proc", "vmstat", "workingset_refault_file");
    char buf[512];
    if (s->refaults < 0 || read_file("/proc", "pressure/io", buf, sizeof(buf)) <= 0)
        return false;
    char* full = strstr(buf, "full ");
    char* total = full ? strstr(full, "total=") : NULL;
    if (!total)
        return false;
    s->io_full_us = strtoll(total + strlen("total="), NULL, 10);
    long long swap_total = read_key("/proc", "meminfo", "SwapTotal");
    long long swap_free = read_key("/proc", "meminfo", "SwapFree");
    // No swap at all: nothing can move anonymous memory out of the way.
    s->swap_free_pct = swap_total > 0 ? (double)swap_free * 100 / (double)swap_total : 0;
    return true;
}

static void prefault_stack(void)
{
    volatile char stack[256 * 1024];
    for (size_t i = 0; i < sizeof(stack); i += 4096)
        stack[i] = 0;
}

static double parse_number(const char* opt, const char* arg, double lo, double hi)
{
    char* end = NULL;
    errno = 0;
    double v = strtod(arg, &end);
    if (errno || end == arg || *end || v < lo || v > hi)
        die("--%s: invalid value '%s' (expected %g..%g)\n", opt, arg, lo, hi);
    return v;
}

int main(int argc, char** argv)
{
    static const struct option options[] = {
        { "parent", required_argument, NULL, 'p' },
        { "min-mib", required_argument, NULL, 'm' },
        { "settle", required_argument, NULL, 's' },
        { "stall-ms", required_argument, NULL, 't' },
        { "window-ms", required_argument, NULL, 'w' },
        { "available-percent", required_argument, NULL, 'a' },
        { "thrash-refaults", required_argument, NULL, 'r' },
        { "thrash-io-percent", required_argument, NULL, 'i' },
        { "thrash-swap-free-percent", required_argument, NULL, 'f' },
        { "thrash-seconds", required_argument, NULL, 'T' },
        { "dry-run", no_argument, NULL, 'n' },
        { 0, 0, NULL, 0 },
    };
    int c;
    while ((c = getopt_long(argc, argv, "", options, NULL)) != -1) {
        switch (c) {
        case 'p':
            if (optarg[0] != '/')
                die("--parent: '%s' must start with / (a path below " CGROUP_ROOT ")\n", optarg);
            if (parent_count == MAX_PARENTS)
                die("--parent: more than %d\n", MAX_PARENTS);
            parents[parent_count++] = optarg;
            break;
        case 'm':
            min_bytes = (long long)parse_number("min-mib", optarg, 0, 1 << 30) << 20;
            break;
        case 's':
            settle_secs = parse_number("settle", optarg, 0, 3600);
            break;
        case 't':
            stall_ms = (long)parse_number("stall-ms", optarg, 1, 10000);
            break;
        case 'w':
            window_ms = (long)parse_number("window-ms", optarg, 500, 10000);
            break;
        case 'a':
            available_percent = parse_number("available-percent", optarg, 0, 100);
            break;
        case 'r':
            thrash_refaults = (long)parse_number("thrash-refaults", optarg, 0, 1e9);
            break;
        case 'i':
            thrash_io_percent = parse_number("thrash-io-percent", optarg, 0, 100);
            break;
        case 'f':
            thrash_swap_free_percent = parse_number("thrash-swap-free-percent", optarg, 0, 100);
            break;
        case 'T':
            thrash_seconds = (int)parse_number("thrash-seconds", optarg, 2, MAX_SAMPLES - 2);
            break;
        case 'n':
            dry_run = true;
            break;
        default:
            die("usage: %s --parent GLOB... [--min-mib N] [--settle S] [--stall-ms N] [--window-ms N] [--available-percent P] [--thrash-refaults N] [--thrash-io-percent P] [--thrash-swap-free-percent P] [--thrash-seconds S] [--dry-run]\n", argv[0]);
        }
    }
    if (parent_count == 0)
        die("no --parent given: nothing could ever be killed\n");
    setvbuf(stderr, NULL, _IOLBF, 0);

    int psi = open("/proc/pressure/memory", O_RDWR | O_NONBLOCK | O_CLOEXEC);
    if (psi < 0)
        die("cannot open /proc/pressure/memory: %s\n", strerror(errno));
    char trigger[64];
    int tlen = snprintf(trigger, sizeof(trigger), "full %ld %ld", stall_ms * 1000, window_ms * 1000);
    if (write(psi, trigger, (size_t)tlen + 1) < 0)
        die("cannot register pressure trigger \"%s\": %s\n", trigger, strerror(errno));

    say("acting when every task stalls on memory for %ld ms within %ld ms and at most %.1f%% of memory is available%s\n",
        stall_ms, window_ms, available_percent, dry_run ? " (dry run: killing nothing)" : "");
    if (thrash_refaults > 0)
        say("acting when, for %d s, file refaults average >= %ld pages/s, every task stalls on I/O >= %.0f%% of the time "
            "and free swap stays <= %.0f%%\n",
            thrash_seconds, thrash_refaults, thrash_io_percent, thrash_swap_free_percent);
    for (int i = 0; i < parent_count; i++)
        say("candidates: leaf cgroups with >= %lld MiB at or below %s\n", min_bytes >> 20, parents[i]);

    // Walk the tree once so its stack and libc paths are resident, then lock.
    victim_t victim;
    find_newest(&victim);
    prefault_stack();
    if (mlockall(MCL_CURRENT | MCL_FUTURE) != 0)
        say("mlockall: %s - continuing unlocked\n", strerror(errno));

    bool pending = false, empty = false;
    char pending_path[PATH_MAX] = { 0 };
    struct timespec killed_at = { 0 }, empty_at = { 0 }, last_skip = { 0 };
    static sample_t ring[MAX_SAMPLES];
    int ring_len = 0; // samples held, newest at ring[ring_len - 1]

    for (;;) {
        struct pollfd pfd = { .fd = psi, .events = POLLPRI };
        // Sample once a second; while a killed group drains, look often.
        int ready = poll(&pfd, 1, pending ? 100 : 1000);
        if (ready < 0 && errno != EINTR)
            die("poll: %s\n", strerror(errno));
        if (ready > 0 && (pfd.revents & POLLERR))
            die("pressure trigger failed\n");
        bool stalled = ready > 0 && (pfd.revents & POLLPRI);

        // The thrash window: one sample a second, the oldest dropped.
        bool thrash = false;
        double refault_rate = 0, io_pct = 0, swap_max = 0;
        if (thrash_refaults > 0
            && (ring_len == 0 || secs_since(&ring[ring_len - 1].at) >= 0.95)) {
            sample_t now_sample;
            if (take_sample(&now_sample)) {
                if (ring_len == MAX_SAMPLES || ring_len == thrash_seconds + 1) {
                    memmove(ring, ring + 1, sizeof(sample_t) * (size_t)(ring_len - 1));
                    ring_len--;
                }
                ring[ring_len++] = now_sample;
            }
            if (ring_len == thrash_seconds + 1) {
                const sample_t* first = &ring[0];
                const sample_t* last = &ring[ring_len - 1];
                double span = (double)(last->at.tv_sec - first->at.tv_sec)
                    + (double)(last->at.tv_nsec - first->at.tv_nsec) / 1e9;
                refault_rate = (double)(last->refaults - first->refaults) / span;
                io_pct = (double)(last->io_full_us - first->io_full_us) / (span * 1e4);
                for (int i = 0; i < ring_len; i++)
                    if (ring[i].swap_free_pct > swap_max)
                        swap_max = ring[i].swap_free_pct;
                thrash = refault_rate >= (double)thrash_refaults && io_pct >= thrash_io_percent
                    && swap_max <= thrash_swap_free_percent;
            }
        }

        if (pending) {
            const char* name = pending_path + strlen(CGROUP_ROOT);
            if (!empty) {
                double since = secs_since(&killed_at);
                if (is_empty(pending_path)) {
                    empty = true;
                    clock_gettime(CLOCK_MONOTONIC, &empty_at);
                    say("%s empty after %.3f s\n", name, since);
                } else if (since >= 10 * settle_secs) {
                    // A process stuck in uninterruptible sleep frees nothing
                    // by being waited for.
                    say("%s still not empty after %.3f s; choosing again\n", name, since);
                    pending = false;
                }
            }
            if (pending && empty && secs_since(&empty_at) >= settle_secs)
                pending = false;
            if (pending)
                continue;
        }

        long long avail = 0, total = 0;
        if (!(stalled || thrash) || !read_meminfo(&avail, &total))
            continue;
        double pct = (double)avail * 100 / (double)total;
        char why[256];
        if (thrash) {
            snprintf(why, sizeof(why),
                "thrash: file refaults %.0f pages/s, I/O full %.0f%%, free swap at most %.1f%% over %d s",
                refault_rate, io_pct, swap_max, thrash_seconds);
        } else if (pct <= available_percent) {
            snprintf(why, sizeof(why), "every task stalled on memory %ld ms within %ld ms", stall_ms, window_ms);
        } else {
            if (last_skip.tv_sec == 0 || secs_since(&last_skip) >= 60) {
                say("memory stall with %lld MiB (%.1f%%) available: not killing (repeats are not logged for 60 s)\n",
                    avail >> 10, pct);
                clock_gettime(CLOCK_MONOTONIC, &last_skip);
            }
            continue;
        }
        if (!find_newest(&victim)) {
            if (last_skip.tv_sec == 0 || secs_since(&last_skip) >= 60) {
                say("%s, %lld MiB (%.1f%%) available: no candidate qualifies (repeats are not logged for 60 s)\n",
                    why, avail >> 10, pct);
                clock_gettime(CLOCK_MONOTONIC, &last_skip);
            }
            continue;
        }
        struct timespec now;
        clock_gettime(CLOCK_REALTIME, &now);
        say("%skilling %s: memory %lld MiB (anon %lld MiB), swap %lld MiB, age %lld s, %d processes; %s, "
            "%lld MiB (%.1f%%) available\n",
            dry_run ? "dry run, not " : "", victim.path + strlen(CGROUP_ROOT), victim.mem >> 20, victim.anon >> 20,
            victim.swap >> 20, (long long)(now.tv_sec - victim.created.tv_sec), victim.nprocs, why, avail >> 10, pct);
        if (kill_cgroup(&victim) && !dry_run) {
            pending = true;
            empty = false;
            ring_len = 0;
            snprintf(pending_path, sizeof(pending_path), "%s", victim.path);
            clock_gettime(CLOCK_MONOTONIC, &killed_at);
        }
    }
}
