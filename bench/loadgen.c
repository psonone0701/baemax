/*
 * loadgen: a small HTTP/1.1 keep-alive load generator (Linux, epoll).
 *
 *   gcc -O2 -pthread -o loadgen loadgen.c
 *   ./loadgen -c 64 -t 2 -d 5 http://127.0.0.1:8000/json
 *   ./loadgen -c 64 -d 5 -b '{"a":1}' http://127.0.0.1:8000/echo     (POST)
 *
 * Every connection sends one request, waits for the whole response (it needs
 * a Content-Length header), then sends the next. Prints one summary line.
 */
#define _GNU_SOURCE
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <pthread.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <sys/epoll.h>
#include <sys/resource.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>

#define BUCKETS 2000000          /* 1 microsecond each, up to 2 s */
#define RBUF 65536

typedef struct {
    int fd;
    size_t sent;                 /* bytes of the request written so far */
    size_t got;                  /* bytes of the response read so far */
    long need;                   /* total response size once known, else -1 */
    uint64_t start;
    uint64_t seq;                /* requests completed on this connection */
    char buf[RBUF];
} conn_t;

typedef struct {
    int id, nconn;
    uint64_t done, errors, non2xx, bytes;
    uint32_t *hist;
    uint64_t max_us, sum_us;
    uint64_t max_seq, max_started_us;   /* which request was the slowest, and when it was sent */
} worker_t;

static struct sockaddr_in addr;
static char request[8192];
static size_t request_len;
static volatile int running = 1;
static uint64_t t_begin;

static uint64_t now_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000ull + ts.tv_nsec;
}

static int open_conn(void) {
    int fd = socket(AF_INET, SOCK_STREAM, 0);
    if (fd < 0) return -1;
    int one = 1;
    setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof one);
    if (connect(fd, (struct sockaddr *)&addr, sizeof addr) < 0) { close(fd); return -1; }
    fcntl(fd, F_SETFL, fcntl(fd, F_GETFL, 0) | O_NONBLOCK);
    return fd;
}

static void start_request(conn_t *c) {
    c->sent = 0; c->got = 0; c->need = -1; c->start = now_ns();
    ssize_t n = write(c->fd, request, request_len);
    if (n > 0) c->sent = (size_t)n;
}

static int reconnect(int ep, conn_t *c) {
    if (c->fd >= 0) close(c->fd);
    c->fd = open_conn();
    if (c->fd < 0) return -1;
    struct epoll_event ev = {.events = EPOLLIN, .data.ptr = c};
    epoll_ctl(ep, EPOLL_CTL_ADD, c->fd, &ev);
    start_request(c);
    return 0;
}

/* Returns the full response length when the head is complete, else -1. */
static long response_size(conn_t *c) {
    c->buf[c->got < RBUF ? c->got : RBUF - 1] = 0;
    char *end = strstr(c->buf, "\r\n\r\n");
    if (!end) return -1;
    long body = 0;
    char *p = c->buf;
    while ((p = strstr(p, "\r\n")) && p < end) {
        p += 2;
        if (strncasecmp(p, "content-length:", 15) == 0) { body = atol(p + 15); break; }
    }
    return (long)(end - c->buf) + 4 + body;
}

static void *run(void *arg) {
    worker_t *w = arg;
    int ep = epoll_create1(0);
    conn_t *conns = calloc(w->nconn, sizeof(conn_t));
    for (int i = 0; i < w->nconn; i++) {
        conns[i].fd = -1;
        if (reconnect(ep, &conns[i]) < 0) w->errors++;
    }
    struct epoll_event events[256];
    while (running) {
        int n = epoll_wait(ep, events, 256, 100);
        for (int i = 0; i < n; i++) {
            conn_t *c = events[i].data.ptr;
            if (c->sent < request_len) {          /* finish a partial write */
                ssize_t s = write(c->fd, request + c->sent, request_len - c->sent);
                if (s > 0) c->sent += (size_t)s;
            }
            int first = c->got == 0;
            size_t room = c->got < RBUF - 1 ? RBUF - 1 - c->got : 0;
            ssize_t r;
            if (room > 0) {
                r = read(c->fd, c->buf + c->got, room);
            } else {                               /* large body: count it, do not keep it */
                char scratch[RBUF];
                r = read(c->fd, scratch, sizeof scratch);
            }
            if (r < 0 && (errno == EAGAIN || errno == EINTR)) continue;
            if (r <= 0) {                          /* closed or failed */
                if (c->got > 0 || r < 0) w->errors++;
                if (reconnect(ep, c) < 0) w->errors++;
                continue;
            }
            c->got += (size_t)r;
            w->bytes += (uint64_t)r;
            if (c->need < 0) {
                c->need = response_size(c);
                if (first && c->got >= 12 && c->buf[9] != '2') w->non2xx++;
            }
            if (c->need >= 0 && (long)c->got >= c->need) {
                uint64_t us = (now_ns() - c->start) / 1000;
                w->hist[us < BUCKETS ? us : BUCKETS - 1]++;
                w->sum_us += us;
                if (us > w->max_us) {
                    w->max_us = us;
                    w->max_seq = c->seq;
                    w->max_started_us = (c->start - t_begin) / 1000;
                }
                c->seq++;
                w->done++;
                start_request(c);
            }
        }
    }
    for (int i = 0; i < w->nconn; i++) if (conns[i].fd >= 0) close(conns[i].fd);
    free(conns);
    close(ep);
    return NULL;
}

static uint64_t percentile(uint32_t *hist, uint64_t total, double p) {
    uint64_t target = (uint64_t)(total * p), seen = 0;
    for (int i = 0; i < BUCKETS; i++) {
        seen += hist[i];
        if (seen >= target && seen > 0) return (uint64_t)i;
    }
    return BUCKETS;
}

int main(int argc, char **argv) {
    int conns = 64, threads = 1, duration = 5, opt;
    const char *body = NULL;
    while ((opt = getopt(argc, argv, "c:t:d:b:")) != -1) {
        if (opt == 'c') conns = atoi(optarg);
        else if (opt == 't') threads = atoi(optarg);
        else if (opt == 'd') duration = atoi(optarg);
        else if (opt == 'b') body = optarg;
    }
    if (optind >= argc || strncmp(argv[optind], "http://", 7) != 0) {
        fprintf(stderr, "usage: loadgen [-c connections] [-t threads] [-d seconds] [-b json-body] http://host:port/path\n");
        return 2;
    }
    char host[256], path[2048] = "/";
    int port = 80;
    const char *rest = argv[optind] + 7;
    const char *slash = strchr(rest, '/');
    size_t hostlen = slash ? (size_t)(slash - rest) : strlen(rest);
    if (hostlen >= sizeof host) return 2;
    memcpy(host, rest, hostlen); host[hostlen] = 0;
    if (slash) snprintf(path, sizeof path, "%s", slash);
    char hostport[256];
    snprintf(hostport, sizeof hostport, "%s", host);
    char *colon = strchr(host, ':');
    if (colon) { *colon = 0; port = atoi(colon + 1); }
    memset(&addr, 0, sizeof addr);
    addr.sin_family = AF_INET;
    addr.sin_port = htons(port);
    if (inet_pton(AF_INET, host, &addr.sin_addr) != 1) { fprintf(stderr, "host must be an IPv4 address\n"); return 2; }

    if (body)
        request_len = snprintf(request, sizeof request,
            "POST %s HTTP/1.1\r\nHost: %s\r\nContent-Type: application/json\r\nContent-Length: %zu\r\n"
            "Accept: */*\r\nUser-Agent: loadgen\r\n\r\n%s", path, hostport, strlen(body), body);
    else
        request_len = snprintf(request, sizeof request,
            "GET %s HTTP/1.1\r\nHost: %s\r\nAccept: */*\r\nUser-Agent: loadgen\r\n\r\n", path, hostport);

    if (threads > conns) threads = conns;
    struct rlimit limit;                           /* one file descriptor per connection */
    if (getrlimit(RLIMIT_NOFILE, &limit) == 0 && limit.rlim_cur < limit.rlim_max) {
        limit.rlim_cur = limit.rlim_max;
        setrlimit(RLIMIT_NOFILE, &limit);
    }
    pthread_t *tids = calloc(threads, sizeof(pthread_t));
    worker_t *ws = calloc(threads, sizeof(worker_t));
    uint64_t t0 = now_ns();
    t_begin = t0;
    for (int i = 0; i < threads; i++) {
        ws[i].id = i;
        ws[i].nconn = conns / threads + (i < conns % threads ? 1 : 0);
        ws[i].hist = calloc(BUCKETS, sizeof(uint32_t));
        pthread_create(&tids[i], NULL, run, &ws[i]);
    }
    sleep(duration);
    running = 0;
    for (int i = 0; i < threads; i++) pthread_join(tids[i], NULL);
    double secs = (now_ns() - t0) / 1e9;

    uint32_t *hist = calloc(BUCKETS, sizeof(uint32_t));
    uint64_t done = 0, errors = 0, non2xx = 0, sum = 0, max = 0, bytes = 0, max_seq = 0, max_started = 0;
    for (int i = 0; i < threads; i++) {
        done += ws[i].done; errors += ws[i].errors; non2xx += ws[i].non2xx;
        sum += ws[i].sum_us; bytes += ws[i].bytes;
        if (ws[i].max_us > max) { max = ws[i].max_us; max_seq = ws[i].max_seq; max_started = ws[i].max_started_us; }
        for (int b = 0; b < BUCKETS; b++) hist[b] += ws[i].hist[b];
    }
    printf("requests=%llu rps=%.0f errors=%llu non2xx=%llu avg_ms=%.3f p50_ms=%.3f p90_ms=%.3f p99_ms=%.3f max_ms=%.3f mb_s=%.1f slowest_was_request_no=%llu slowest_sent_at_ms=%.1f\n",
           (unsigned long long)done, done / secs, (unsigned long long)errors, (unsigned long long)non2xx,
           done ? sum / 1000.0 / done : 0.0,
           percentile(hist, done, 0.50) / 1000.0, percentile(hist, done, 0.90) / 1000.0,
           percentile(hist, done, 0.99) / 1000.0, max / 1000.0, bytes / secs / 1e6,
           (unsigned long long)max_seq, max_started / 1000.0);
    return 0;
}
