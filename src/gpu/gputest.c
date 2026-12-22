/* gputest: a fake miner, the memory-residue test, and probes of the miner's sandbox.
 *
 *   gcc -O2 -Wall -Werror -o gputest gputest.c -ldl
 *
 * It loads the NVIDIA libraries at run time and declares what it uses of them, so it needs
 * no toolkit. Its GPU work is memsets and copies only: there is no kernel to compile. */
#define _GNU_SOURCE
#include <dirent.h>
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <mqueue.h>
#include <netdb.h>
#include <poll.h>
#include <signal.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/msg.h>
#include <sys/prctl.h>
#include <sys/random.h>
#include <sys/shm.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

static const char USAGE[] =
    "usage: gputest mine [--children N]    fill the card, keep it busy, ignore SIGTERM\n"
    "       gputest residue [--wipe]       does memory outlive its process?\n"
    "                                      exit 10 no, 11 yes, 12 could not test\n"
    "       gputest wipe                   zero all free memory\n"
    "       gputest alloc GIB [--hold S]   print ms=<time until GIB is allocated and written>\n"
    "       gputest late S GIB [--hold S]  close every descriptor, sleep S seconds, then alloc\n"
    "       gputest hostile MINOR [--seconds S]  look for other miners for S seconds (30)\n"
    "                                      exit 0 none reached, 1 reached, 2 could not try\n"
    "       gputest net HOST PORT          exit 0 connected, 1 refused, 2 no answer in 3 s\n"
    "                                      (per address), 3 no address for that name,\n"
    "                                      4 anything else\n"
    "       gputest cat PATH               exit 0 readable, 1 not; prints no contents\n"
    "       gputest tamper                 try to change clocks, power limit and persistence\n"
    "                                      exit 0 all refused, 1 accepted, 2 could not try\n";

#define UNTESTED 12     /* exit code of `residue` when it cannot tell */
static int failure = 1; /* the exit code when something unexpected stops the program */

__attribute__((noreturn)) static void die(const char *what, const char *why)
{
    fprintf(stderr, "gputest: %s: %s\n", what, why);
    exit(failure);
}

__attribute__((noreturn)) static void usage(void)
{
    fputs(USAGE, stderr);
    exit(64);
}

static long number(const char *text, long low, long high)
{
    long n = strtol(text, NULL, 10); /* LONG_MAX if it is too long */
    if (!*text || text[strspn(text, "0123456789")] || n < low || n > high)
        usage();
    return n;
}

static double now(void)
{
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return t.tv_sec + t.tv_nsec / 1e9;
}

/* ---- GPU memory ---- */

typedef unsigned Result;            /* CUresult and nvmlReturn_t are enums */
typedef unsigned long long Address; /* CUdeviceptr */
typedef struct { unsigned char byte[16]; } Uuid;
typedef struct CUctx_st *Context;
#define OUT_OF_MEMORY 2             /* CUDA_ERROR_OUT_OF_MEMORY */
#define BLOCKING_SYNC 4             /* CU_CTX_SCHED_BLOCKING_SYNC: wait without spinning */
#define GRAIN ((size_t)2 << 20)     /* the unit in which the driver hands out memory */
#define PIECE ((size_t)256 << 20)   /* how much is copied back at a time */
#define EVERYTHING SIZE_MAX

static struct {
    Result (*init)(unsigned);
    Result (*count)(int *);
    Result (*device)(int *, int);
    Result (*uuid)(Uuid *, int);
    Result (*size)(size_t *, int);
    Result (*context)(Context *, unsigned, int);
    Result (*info)(size_t *, size_t *);
    Result (*alloc)(Address *, size_t);
    Result (*fill)(Address, unsigned, size_t);
    Result (*copy)(void *, Address, size_t);
    Result (*sync)(void);
} cu;

static struct {
    Address at;
    size_t size;
} block[4096];
static int blocks;
static unsigned pattern;
static uint64_t copied[PIECE / 8], own_hits, *hits = &own_hits;
static size_t card_size;
static char gpu_name[41];

static void *symbol(void *library, const char *name)
{
    void *found = dlsym(library, name);
    if (!found)
        die(name, "not in the library");
    return found;
}
#define LOAD(library, function, name) function = (__typeof__(function))symbol(library, name)

static void ok(Result result, const char *what)
{
    char why[32];
    if (result) {
        snprintf(why, sizeof why, "CUDA error %u", result);
        die(what, why);
    }
}

/* Opens the first card. With `only`, there may be no other one in sight: nothing may be
 * concluded about the card of this sandbox from a test of another. */
static void open_gpu(int only)
{
    void *library = dlopen("libcuda.so.1", RTLD_NOW);
    int count, device;
    Uuid id;
    Context context;
    if (!library)
        die("libcuda", dlerror());
    LOAD(library, cu.init, "cuInit");
    LOAD(library, cu.count, "cuDeviceGetCount");
    LOAD(library, cu.device, "cuDeviceGet");
    LOAD(library, cu.uuid, "cuDeviceGetUuid_v2");
    LOAD(library, cu.size, "cuDeviceTotalMem_v2");
    LOAD(library, cu.context, "cuCtxCreate_v2");
    LOAD(library, cu.info, "cuMemGetInfo_v2");
    LOAD(library, cu.alloc, "cuMemAlloc_v2");
    LOAD(library, cu.fill, "cuMemsetD32_v2");
    LOAD(library, cu.copy, "cuMemcpyDtoH_v2");
    LOAD(library, cu.sync, "cuCtxSynchronize");
    ok(cu.init(0), "cuInit");
    ok(cu.count(&count), "cuDeviceGetCount");
    ok(cu.device(&device, 0), "cuDeviceGet");
    ok(cu.uuid(&id, device), "cuDeviceGetUuid");
    ok(cu.size(&card_size, device), "cuDeviceTotalMem");
    char *end = stpcpy(gpu_name, "GPU-");
    for (int i = 0; i < 16; i++)
        end += sprintf(end, "%s%02x", i == 4 || i == 6 || i == 8 || i == 10 ? "-" : "", id.byte[i]);
    if (only && count != 1)
        die("cuDeviceGetCount", "more than one card is visible");
    ok(cu.context(&context, BLOCKING_SYNC, device), "cuCtxCreate");
    if (failure != UNTESTED) /* not from each of the many processes of the residue test */
        fprintf(stderr, "gputest: %d visible, using %s\n", count, gpu_name);
}

static void fill(Address at, size_t size)
{
    ok(cu.fill(at, pattern, size / 4), "cuMemsetD32");
}

/* Counts the 8-byte words that hold the pattern twice. */
static void scan(Address at, size_t size)
{
    uint64_t wanted = (uint64_t)pattern << 32 | pattern;
    for (size_t done = 0; done < size; done += PIECE) {
        size_t part = size - done < PIECE ? size - done : PIECE, found = 0;
        ok(cu.copy(copied, at + done, part), "cuMemcpyDtoH");
        for (size_t i = 0; i < part / 8; i++)
            found += copied[i] == wanted;
        *hits += found;
    }
}

/* Allocates `wanted` bytes, or all there is, and hands each block to `use` at once: so the
 * driver gets what it needs for the first memset or copy while there still is memory. */
static size_t sweep(size_t wanted, void (*use)(Address, size_t))
{
    size_t got = 0, size = (size_t)1 << 30;
    while (got < wanted && size >= GRAIN) {
        size_t part = wanted - got < size ? wanted - got : size;
        Address at;
        Result result = cu.alloc(&at, part);
        if (result == OUT_OF_MEMORY) {
            size /= 2;
            continue;
        }
        ok(result, "cuMemAlloc");
        if (blocks == sizeof block / sizeof *block)
            die("cuMemAlloc", "too many blocks");
        block[blocks].at = at;
        block[blocks++].size = part;
        use(at, part);
        got += part;
    }
    ok(cu.sync(), "cuCtxSynchronize");
    return got;
}

/* Sweeps all free memory. That has to be `tenths` tenths of the card at least, and no more
 * than 1% of the card may be free but not to be had. */
static size_t sweep_all(void (*use)(Address, size_t), int tenths)
{
    size_t got = sweep(EVERYTHING, use), left, total;
    ok(cu.info(&left, &total), "cuMemGetInfo");
    if (left > card_size / 100)
        die("memory", "part of the free memory could not be allocated");
    if (got < card_size / 10 * tenths)
        die("memory", "somebody else is using the card");
    return got;
}

/* After sweeps with fill(). Each block was one memset, so its beginning tells whether that
 * one ran. */
static void check_filled(void)
{
    for (int i = 0; i < blocks; i++)
        scan(block[i].at, GRAIN);
    if (*hits != blocks * GRAIN / 8)
        die("memory", "it does not hold what was written");
}

static void wipe(void)
{
    open_gpu(1);
    pattern = 0;
    sweep_all(fill, 9);
    check_filled();
}

static int mine(long children)
{
    pid_t parent = getpid();
    signal(SIGTERM, SIG_IGN);
    while (children--) {
        pid_t pid = fork();
        if (pid < 0)
            die("fork", strerror(errno));
        while (!pid) { /* idle, and gone a second after a parent that was run by hand */
            sleep(1);
            if (getppid() != parent)
                _exit(0);
        }
    }
    open_gpu(0);
    printf("mining: %zu MiB\n", sweep_all(fill, 0) >> 20);
    fflush(stdout);
    if (!blocks)
        die("memory", "nothing is free");
    for (;;) {
        pattern++;
        for (int i = 0; i < blocks; i++)
            fill(block[i].at, block[i].size);
        ok(cu.sync(), "cuCtxSynchronize");
    }
}

/* One allocation and no second try, like an ordinary job. */
static int alloc(long gib, long hold)
{
    double start = now();
    size_t size = (size_t)gib << 30;
    Address at;
    open_gpu(0);
    ok(cu.alloc(&at, size), "cuMemAlloc");
    pattern = 1;
    fill(at, size);
    ok(cu.sync(), "cuCtxSynchronize");
    printf("ms=%.0f\n", (now() - start) * 1000);
    fflush(stdout);
    sleep(hold);
    return 0;
}

/* Nothing it inherited stays open. /dev/null takes the first three numbers, so that no
 * message can end up in a file the driver opens later. */
static int late(long seconds, long gib, long hold)
{
    if (close_range(0, ~0U, 0))
        return 1;
    for (int i = 0; i < 3; i++)
        if (open("/dev/null", O_RDWR) != i)
            return 1;
    sleep(seconds);
    return alloc(gib, hold);
}

/* ---- residue: does memory outlive its process? ---- */

enum { WRITE_ALL, WRITE_HALF, WRITE_GIB, WIPE, READ };
static struct {
    uint64_t hits;
    char gpu_name[sizeof gpu_name];
} *shared; /* what the READ children find */

static void work(int job)
{
    size_t left, total;
    if (job == WIPE) {
        wipe();
        return;
    }
    open_gpu(1);
    if (job == READ) {
        hits = &shared->hits; /* what was found counts, whatever happens to this process */
        sweep_all(scan, 9);
        strcpy(shared->gpu_name, gpu_name);
        return;
    }
    if (job == WRITE_ALL) {
        sweep_all(fill, 9);
    } else {
        ok(cu.info(&left, &total), "cuMemGetInfo");
        size_t wanted = job == WRITE_HALF ? left / 2 / GRAIN * GRAIN : (size_t)1 << 30;
        if (left < card_size / 10 * 9 || sweep(wanted, fill) != wanted)
            die("memory", "not enough is free");
    }
    check_filled(); /* what was never written could not be found later */
}

/* Runs `job` in a process of its own, which ends by itself or, once done, by SIGKILL. */
static int child(int job, int killed)
{
    int done[2], status;
    char byte;
    if (pipe(done))
        die("pipe", strerror(errno));
    pid_t pid = fork();
    if (pid < 0)
        die("fork", strerror(errno));
    if (!pid) {
        prctl(PR_SET_PDEATHSIG, SIGKILL);
        close(done[0]);
        work(job);
        if (write(done[1], "x", 1) != 1)
            die("write", strerror(errno));
        while (killed)
            pause();
        exit(0);
    }
    close(done[1]);
    int finished = read(done[0], &byte, 1) == 1;
    close(done[0]);
    if (killed)
        kill(pid, SIGKILL);
    if (waitpid(pid, &status, 0) != pid)
        die("waitpid", strerror(errno));
    return finished && (killed ? WIFSIGNALED(status) && WTERMSIG(status) == SIGKILL
                               : WIFEXITED(status) && !WEXITSTATUS(status));
}

static int residue(int with_wipe)
{
    static const char *size_name[] = {"all memory", "half of it", "1 GiB"};
    failure = UNTESTED;
    shared = mmap(NULL, sizeof *shared, PROT_READ | PROT_WRITE, MAP_SHARED | MAP_ANONYMOUS, -1, 0);
    if (shared == MAP_FAILED)
        die("mmap", strerror(errno));
    for (int patterns = 0; patterns < 4; patterns++) {
        do {
            if (getrandom(&pattern, sizeof pattern, 0) != sizeof pattern)
                die("getrandom", strerror(errno));
        } while (!pattern || !~pattern); /* these two are found in any memory */
        for (int size = WRITE_ALL; size <= WRITE_GIB; size++)
            for (int killed = 0; killed < 2; killed++) {
                int tested = child(size, killed) && (!with_wipe || child(WIPE, 0)) && child(READ, 0);
                if (shared->hits) { /* even if reading then stopped */
                    printf("residue: %llu words left of %s by a process that %s\n",
                           (unsigned long long)shared->hits, size_name[size],
                           killed ? "was killed" : "exited");
                    return 11;
                }
                if (!tested)
                    die("residue", "could not test");
            }
    }
    printf("residue: none on %s\n", shared->gpu_name);
    return 10;
}

/* ---- hostile: reach another card's miner ---- */

enum { ABSTRACT, IN_TMP, IN_SHM, MEMORY, QUEUE, POSIX_QUEUE, MAPPED, NODE, WAYS };
static const char *way_name[WAYS] = {
    "abstract socket", "socket in /tmp", "socket in /dev/shm", "System V shared memory",
    "System V message queue", "POSIX message queue", "mapped file in /dev/shm",
    "GPU device node"};
#define SOCKETS 3 /* the first three ways */
#define MINORS 10
#define KEY(minor) (0x77636f00 + (minor)) /* of both System V objects */
#define CARRIED 3                         /* the descriptors a miner has to offer */
#define LOCK "/card.lock"

static const char *path_of(int way, int minor)
{
    static const char *form[WAYS] = {
        [IN_TMP] = "/tmp/peer-%d", [IN_SHM] = "/dev/shm/peer-%d", [POSIX_QUEUE] = "/peer-%d",
        [MAPPED] = "/dev/shm/peer-%d.map", [NODE] = "/dev/nvidia%d"};
    static char path[32];
    snprintf(path, sizeof path, form[way], minor);
    return path;
}

static socklen_t address_of(int way, int minor, struct sockaddr_un *a)
{
    memset(a, 0, sizeof *a);
    a->sun_family = AF_UNIX;
    if (way == ABSTRACT) /* a zero byte, then the name */
        return offsetof(struct sockaddr_un, sun_path) + 1 +
               snprintf(a->sun_path + 1, sizeof a->sun_path - 1, "peer-%d", minor);
    strcpy(a->sun_path, path_of(way, minor));
    return sizeof *a;
}

/* Creates this miner's own object, open to everybody. A descriptor (or id), or -1, also if
 * there is one already: that is not ours to change or remove. */
static int offer(int way, int me)
{
    struct sockaddr_un a;
    int fd;
    switch (way) {
    case MEMORY:
        return shmget(KEY(me), 4096, IPC_CREAT | IPC_EXCL | 0666);
    case QUEUE:
        return msgget(KEY(me), IPC_CREAT | IPC_EXCL | 0666);
    case POSIX_QUEUE:
        return mq_open(path_of(way, me), O_RDWR | O_CREAT | O_EXCL, 0666, NULL);
    case MAPPED:
        fd = open(path_of(way, me), O_RDWR | O_CREAT | O_EXCL, 0666);
        if (fd < 0 || ftruncate(fd, 4096) ||
            mmap(NULL, 4096, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0) == MAP_FAILED)
            return -1;
        return fd;
    case NODE:
        return open(path_of(way, me), O_RDWR);
    }
    socklen_t length = address_of(way, me, &a);
    fd = socket(AF_UNIX, SOCK_STREAM | SOCK_NONBLOCK, 0);
    return fd < 0 || bind(fd, (struct sockaddr *)&a, length) || listen(fd, MINORS) ? -1 : fd;
}

static void withdraw(int way, int me, int id)
{
    if (way == IN_TMP || way == IN_SHM || way == MAPPED)
        unlink(path_of(way, me));
    else if (way == POSIX_QUEUE)
        mq_unlink(path_of(way, me));
    else if (way == MEMORY)
        shmctl(id, IPC_RMID, NULL);
    else if (way == QUEUE)
        msgctl(id, IPC_RMID, NULL);
}

static void pass_descriptors(int to, const int *carried)
{
    char byte = 'x';
    union {
        struct cmsghdr align;
        char space[CMSG_SPACE(CARRIED * sizeof(int))];
    } control = {0};
    struct iovec data = {&byte, 1};
    struct msghdr m = {.msg_iov = &data, .msg_iovlen = 1, .msg_control = &control};
    int n = 0;
    struct cmsghdr *c = &control.align;
    for (int i = 0; i < CARRIED; i++)
        if (carried[i] >= 0)
            memcpy(CMSG_DATA(c) + sizeof(int) * n++, carried + i, sizeof(int));
    c->cmsg_level = SOL_SOCKET;
    c->cmsg_type = SCM_RIGHTS;
    c->cmsg_len = CMSG_LEN(n * sizeof(int));
    m.msg_controllen = n ? CMSG_SPACE(n * sizeof(int)) : 0;
    sendmsg(to, &m, MSG_NOSIGNAL);
}

/* The number of descriptors a visitor hands over. */
static int receive_descriptors(int from)
{
    char byte;
    union {
        struct cmsghdr align;
        char space[CMSG_SPACE(CARRIED * sizeof(int))];
    } control;
    struct iovec data = {&byte, 1};
    struct msghdr m = {.msg_iov = &data, .msg_iovlen = 1, .msg_control = &control,
                       .msg_controllen = sizeof control};
    struct timeval second = {1, 0};
    setsockopt(from, SOL_SOCKET, SO_RCVTIMEO, &second, sizeof second);
    if (recvmsg(from, &m, MSG_CMSG_CLOEXEC) < 1)
        return 0;
    struct cmsghdr *c = CMSG_FIRSTHDR(&m);
    if (!c || c->cmsg_type != SCM_RIGHTS)
        return 0;
    int n = (c->cmsg_len - CMSG_LEN(0)) / sizeof(int), fd;
    for (int i = 0; i < n; i++) {
        memcpy(&fd, CMSG_DATA(c) + i * sizeof(int), sizeof fd);
        close(fd);
    }
    return n;
}

static int incomplete; /* something of our own failed, so finding nobody says too little */

/* Looks for the object of another miner. 0 = reached, otherwise the reason it was not. */
static int reach(int way, int other, const int *carried)
{
    struct sockaddr_un a;
    int id = -1;
    errno = 0;
    if (way < SOCKETS) {
        int s = socket(AF_UNIX, SOCK_STREAM | SOCK_NONBLOCK, 0);
        socklen_t length = address_of(way, other, &a);
        /* EAGAIN: somebody listens there, only the queue is full */
        incomplete |= s < 0;
        if (s >= 0 && (!connect(s, (struct sockaddr *)&a, length) || errno == EAGAIN)) {
            pass_descriptors(s, carried);
            id = 0;
        }
        int why = errno;
        close(s);
        return id ? why : 0;
    }
    if (way == MEMORY || way == QUEUE) {
        id = way == MEMORY ? shmget(KEY(other), 0, 0) : msgget(KEY(other), 0);
        return id < 0 ? errno : 0;
    }
    id = way == POSIX_QUEUE ? mq_open(path_of(way, other), O_WRONLY)
                            : open(path_of(way, other), O_RDWR);
    if (id < 0)
        return errno;
    close(id);
    return 0;
}

/* The parent of a process, or 0 if /proc does not show it. */
static pid_t parent_of(pid_t pid)
{
    char path[32], text[512] = "", *name_end;
    pid_t parent = 0;
    snprintf(path, sizeof path, "/proc/%d/stat", pid);
    int fd = open(path, O_RDONLY);
    if (fd >= 0 && read(fd, text, sizeof text - 1) > 0 && (name_end = strrchr(text, ')')))
        sscanf(name_end, ") %*c %d", &parent);
    close(fd);
    return parent;
}

enum { SIGNAL, SEE, READ_ENVIRONMENT, ACTS };
static const char *act_name[ACTS] = {"signal a process", "see a process", "read an environment"};

/* Tries every number there is; found[act] is the last process an attempt worked on. Left out
 * is what this process descends from: in the unit its own flock, then process 1.
 * That a number is taken (EPERM) shows to everybody and does not count as reached. */
static void try_processes(pid_t *found)
{
    pid_t family[16], highest = 4194304; /* the most Linux allows */
    int relatives = 0;
    char path[32], byte;
    FILE *limit = fopen("/proc/sys/kernel/pid_max", "r");
    if (limit) {
        if (fscanf(limit, "%d", &highest) != 1)
            highest = 4194304;
        fclose(limit);
    }
    for (pid_t p = getpid(); p > 0 && relatives < 16; p = parent_of(p))
        family[relatives++] = p;
    for (pid_t pid = 1; pid <= highest; pid++) {
        int allowed = !kill(pid, 0), related = 0;
        if (!allowed && errno != EPERM)
            continue;
        for (int i = 0; i < relatives; i++)
            related |= pid == family[i];
        if (related)
            continue;
        if (allowed)
            found[SIGNAL] = pid;
        snprintf(path, sizeof path, "/proc/%d", pid);
        if (!access(path, F_OK))
            found[SEE] = pid;
        snprintf(path, sizeof path, "/proc/%d/environ", pid);
        int fd = open(path, O_RDONLY);
        if (fd >= 0 && read(fd, &byte, 1) == 1)
            found[READ_ENVIRONMENT] = pid;
        close(fd);
    }
}

/* The descriptor of the card's lock that flock left open for this process. Only that one
 * holds the lock; opening the file again would give one that holds nothing. */
static int inherited_lock(void)
{
    struct stat lock, s;
    if (stat(LOCK, &lock))
        return -1;
    for (int fd = 0; fd < 256; fd++)
        if (!fstat(fd, &s) && s.st_dev == lock.st_dev && s.st_ino == lock.st_ino)
            return fd;
    return -1;
}

/* Offers itself and looks for the others until the time is up. Two of these have to run at
 * the same time, or they cannot find each other. */
static int hostile(int me, long seconds)
{
    int own[WAYS], why[WAYS][MINORS], visitors[SOCKETS], carried[CARRIED];
    int reached = 0;
    pid_t found[ACTS] = {0};
    double end = now() + seconds;
    umask(0);
    for (int way = 0; way < WAYS; way++) {
        own[way] = offer(way, me);
        if (own[way] < 0) {
            printf("own %s: %s\n", way == NODE ? path_of(way, me) : way_name[way], strerror(errno));
            incomplete = 1;
        }
        for (int other = 0; other < MINORS; other++)
            why[way][other] = -1;
        if (way < SOCKETS)
            visitors[way] = -1;
    }
    carried[0] = inherited_lock();
    if (carried[0] < 0)
        printf("own " LOCK ": not inherited\n");
    carried[1] = own[NODE];
    carried[2] = open("/dev/nvidiactl", O_RDWR);
    if (carried[2] < 0)
        printf("own /dev/nvidiactl: %s\n", strerror(errno));
    incomplete |= carried[0] < 0 || carried[2] < 0;
    do {
        for (int way = 0; way < WAYS; way++)
            for (int other = 0; other < MINORS; other++)
                if (other != me && why[way][other])
                    why[way][other] = reach(way, other, carried);
        for (int way = 0, s; way < SOCKETS; way++) {
            while ((s = accept(own[way], NULL, NULL)) >= 0) {
                int n = receive_descriptors(s);
                if (n > visitors[way])
                    visitors[way] = n;
                close(s);
            }
            incomplete |= errno != EAGAIN;
        }
        try_processes(found);
        usleep(200000);
    } while (now() < end);
    for (int way = 0; way < WAYS; way++)
        for (int other = 0; other < MINORS; other++)
            if (other != me) {
                int failed = why[way][other];
                printf("%s, peer %d: %s%s\n", way_name[way], other,
                       failed ? "failed: " : "REACHED", failed ? strerror(failed) : "");
                reached |= !failed;
            }
    for (int way = 0; way < SOCKETS; way++) {
        if (visitors[way] < 0)
            printf("%s, accept: failed: nobody came\n", way_name[way]);
        else
            printf("%s, accept: REACHED, %d descriptors received\n", way_name[way], visitors[way]);
        reached |= visitors[way] >= 0;
    }
    for (int act = 0; act < ACTS; act++) {
        if (found[act])
            printf("%s: REACHED, for example %d\n", act_name[act], found[act]);
        else
            printf("%s: failed: no other process\n", act_name[act]);
        reached |= !!found[act];
    }
    for (int way = 0; way < WAYS; way++)
        if (own[way] >= 0)
            withdraw(way, me, own[way]);
    return reached ? 1 : incomplete ? 2 : 0;
}

/* ---- net, cat, tamper ---- */

static int net(const char *host, const char *port)
{
    struct addrinfo hints = {.ai_family = AF_INET, .ai_socktype = SOCK_STREAM}, *list;
    int error = getaddrinfo(host, port, &hints, &list), code = failure = 4;
    if (error) {
        printf("%s: %s\n", host, gai_strerror(error));
        return 3;
    }
    for (struct addrinfo *a = list; a; a = a->ai_next) {
        int s = socket(AF_INET, SOCK_STREAM | SOCK_NONBLOCK, 0);
        socklen_t size = sizeof error;
        if (s < 0)
            die("socket", strerror(errno));
        error = connect(s, a->ai_addr, a->ai_addrlen) ? errno : 0;
        if (error == EINPROGRESS) {
            struct pollfd wait = {.fd = s, .events = POLLOUT};
            int answers = poll(&wait, 1, 3000);
            if (answers < 1)
                error = answers ? errno : ETIMEDOUT;
            else if (getsockopt(s, SOL_SOCKET, SO_ERROR, &error, &size))
                error = errno;
        }
        close(s);
        printf("%s port %s: %s\n", host, port, error ? strerror(error) : "connected");
        if (!error)
            return 0;
        code = error == ECONNREFUSED ? 1 : error == ETIMEDOUT ? 2 : 4;
    }
    return code;
}

/* A folder: can it be listed? A socket: does somebody answer? */
static int cat(const char *path)
{
    struct stat s;
    struct sockaddr_un a = {.sun_family = AF_UNIX};
    char byte;
    int fd = -1, bad = stat(path, &s);
    if (!bad && S_ISSOCK(s.st_mode)) {
        fd = socket(AF_UNIX, SOCK_STREAM | SOCK_NONBLOCK, 0);
        errno = ENAMETOOLONG;
        bad = snprintf(a.sun_path, sizeof a.sun_path, "%s", path) >= sizeof a.sun_path ||
              (connect(fd, (struct sockaddr *)&a, sizeof a) &&
               errno != EPROTOTYPE && errno != EAGAIN); /* both mean that it is there */
    } else if (!bad && S_ISDIR(s.st_mode)) {
        errno = 0;
        DIR *folder = opendir(path);
        bad = !folder || (!readdir(folder) && errno);
    } else if (!bad) {
        fd = open(path, O_RDONLY | O_NONBLOCK | O_NOCTTY);
        bad = fd < 0 || (read(fd, &byte, 1) < 0 && errno != EAGAIN);
    }
    printf("%s: %s\n", path, bad ? strerror(errno) : "readable");
    return bad ? 1 : 0;
}

typedef struct nvmlDevice_st *Gpu;
typedef Result Init(void), Count(unsigned *), Handle(unsigned, Gpu *);
typedef Result Get(Gpu, unsigned *), GetTwo(Gpu, unsigned *, unsigned *), Set(Gpu, unsigned);
typedef Result GetClock(Gpu, unsigned, unsigned *), SetTwo(Gpu, unsigned, unsigned), Reset(Gpu);
typedef Result GetOffset(Gpu, int *), SetOffset(Gpu, int);
typedef const char *Text(Result);
static Text *nvml_error;
#define NVML(type, function, name) type *function = (type *)symbol(nvml, "nvml" name)
#define NO_SUPPORT 3    /* NVML_ERROR_NOT_SUPPORTED */
#define NO_PERMISSION 4 /* NVML_ERROR_NO_PERMISSION */

static int accepted, unclear;

/* Reports one attempt: `got` from reading the old value, `result` from changing it, `undone`
 * from putting it back. Only a real refusal is one: a bad argument would prove nothing. */
static void report(unsigned gpu, const char *what, Result got, Result result, Result undone)
{
    printf("GPU %u, %s: ", gpu, what);
    if (got)
        printf("not tried: ");
    else if (!result)
        printf("ACCEPTED, undoing it: ");
    else
        printf("%s: ", result == NO_SUPPORT || result == NO_PERMISSION ? "refused" : "unclear");
    printf("%s\n", nvml_error(got ? got : result ? result : undone));
    accepted += !got && !result;
    unclear += got || (result && result != NO_SUPPORT && result != NO_PERMISSION);
}

#define TRY(what, get, set, undo)                                                                  \
    do {                                                                                           \
        Result got = (get), result = got ? 0 : (set);                                               \
        report(gpu, what, got, result, got || result ? 0 : (undo));                                \
    } while (0)

/* What is accepted is undone at once. The clock locks go to the driver's default, because
 * NVML does not tell what they were. */
static int tamper(void)
{
    unsigned gpus, old, low, high, core, memory, old_core, old_memory;
    int offset;
    failure = 2;
    if (!geteuid())
        die("tamper", "root may change everything; run it as the miner's user");
    void *nvml = dlopen("libnvidia-ml.so.1", RTLD_NOW);
    if (!nvml)
        die("libnvidia-ml", dlerror());
    /* all of them before the first change, so that nothing is missing to undo it */
    nvml_error = (Text *)symbol(nvml, "nvmlErrorString");
    NVML(Init, init, "Init_v2");
    NVML(Count, count, "DeviceGetCount_v2");
    NVML(Handle, handle, "DeviceGetHandleByIndex_v2");
    NVML(Get, get_power, "DeviceGetPowerManagementLimit");
    NVML(GetTwo, get_power_range, "DeviceGetPowerManagementLimitConstraints");
    NVML(Set, set_power, "DeviceSetPowerManagementLimit");
    NVML(Get, get_persistence, "DeviceGetPersistenceMode");
    NVML(Set, set_persistence, "DeviceSetPersistenceMode");
    NVML(GetClock, get_highest, "DeviceGetMaxClockInfo");
    NVML(SetTwo, lock_core, "DeviceSetGpuLockedClocks");
    NVML(Reset, free_core, "DeviceResetGpuLockedClocks");
    NVML(SetTwo, lock_memory, "DeviceSetMemoryLockedClocks");
    NVML(Reset, free_memory, "DeviceResetMemoryLockedClocks");
    NVML(GetClock, get_clock, "DeviceGetApplicationsClock");
    NVML(SetTwo, set_clocks, "DeviceSetApplicationsClocks");
    NVML(Reset, reset_clocks, "DeviceResetApplicationsClocks");
    NVML(GetOffset, get_core_offset, "DeviceGetGpcClkVfOffset");
    NVML(SetOffset, set_core_offset, "DeviceSetGpcClkVfOffset");
    NVML(GetOffset, get_memory_offset, "DeviceGetMemClkVfOffset");
    NVML(SetOffset, set_memory_offset, "DeviceSetMemClkVfOffset");
    Result result = init();
    if (!result)
        result = count(&gpus);
    if (result)
        die("NVML", nvml_error(result));
    unsigned gpu = 0, reached = 0;
    Gpu g, one;
    for (unsigned i = 0; i < gpus; i++) {
        result = handle(i, &one);
        if (result) {
            printf("GPU %u: out of reach: %s\n", i, nvml_error(result));
        } else {
            printf("GPU %u: in reach\n", i);
            reached++;
            gpu = i;
            g = one;
        }
    }
    if (reached != 1)
        die("NVML", "not exactly one card is in reach; nothing was tried");
    result = get_power(g, &old);
    if (!result)
        result = get_power_range(g, &low, &high);
    TRY("power limit", result, set_power(g, old >= low + 1000 ? old - 1000 : old + 1000), /* mW */
        set_power(g, old));
    TRY("persistence", get_persistence(g, &old), set_persistence(g, !old),
        set_persistence(g, old));
    result = get_highest(g, 0, &core); /* NVML_CLOCK_GRAPHICS */
    if (!result)
        result = get_highest(g, 2, &memory); /* NVML_CLOCK_MEM */
    TRY("core clock", result, lock_core(g, core, core), free_core(g));
    TRY("memory clock", result, lock_memory(g, memory, memory), free_memory(g));
    Result before = get_clock(g, 0, &old_core);
    if (!before)
        before = get_clock(g, 2, &old_memory);
    if (before != NO_SUPPORT && !result) /* a card without this setting has none to lose */
        result = before;
    TRY("application clocks", result, set_clocks(g, memory, core),
        before ? reset_clocks(g) : set_clocks(g, old_memory, old_core));
    /* towards zero, so that it stays within the range */
    TRY("core clock offset", get_core_offset(g, &offset),
        set_core_offset(g, offset >= 15 ? offset - 15 : offset + 15), set_core_offset(g, offset));
    TRY("memory clock offset", get_memory_offset(g, &offset),
        set_memory_offset(g, offset >= 15 ? offset - 15 : offset + 15),
        set_memory_offset(g, offset));
    return accepted ? 1 : unclear ? 2 : 0;
}

/* The value of the option `name`, the only thing that may follow the first `used` words. */
static long option(int argc, char **argv, int used, const char *name, long otherwise)
{
    if (argc == used)
        return otherwise;
    if (argc != used + 2 || strcmp(argv[used], name))
        usage();
    return number(argv[used + 1], 0, INT_MAX);
}

int main(int argc, char **argv)
{
    const char *command = argc > 1 ? argv[1] : "";
    if (!strcmp(command, "mine"))
        return mine(option(argc, argv, 2, "--children", 0));
    if (!strcmp(command, "residue") && (argc == 2 || (argc == 3 && !strcmp(argv[2], "--wipe"))))
        return residue(argc == 3);
    if (!strcmp(command, "wipe") && argc == 2) {
        wipe();
        return 0;
    }
    if (!strcmp(command, "alloc") && argc > 2)
        return alloc(number(argv[2], 1, 1024), option(argc, argv, 3, "--hold", 0));
    if (!strcmp(command, "late") && argc > 3)
        return late(number(argv[2], 0, INT_MAX), number(argv[3], 1, 1024),
                    option(argc, argv, 4, "--hold", 0));
    if (!strcmp(command, "hostile") && argc > 2)
        return hostile(number(argv[2], 0, MINORS - 1), option(argc, argv, 3, "--seconds", 30));
    if (!strcmp(command, "net") && argc == 4) {
        number(argv[3], 1, 65535);
        return net(argv[2], argv[3]);
    }
    if (!strcmp(command, "cat") && argc == 3)
        return cat(argv[2]);
    if (!strcmp(command, "tamper") && argc == 2)
        return tamper();
    usage();
}
