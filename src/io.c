#include "access.h"
#include <curl/curl.h>
#include <pthread.h>
#include <stdio.h>
#include <sys/select.h>
#include <errno.h>
#include <sys/mman.h>
#include <time.h>
#include <stdint.h>
#include <fcntl.h>
#include <signal.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <netinet/in.h>
#include <unistd.h>

static int listener = -1, tcp_listener = -1;
static atomic_uint active[1024];
static atomic_bool draining;
static atomic_uint connected;
static volatile sig_atomic_t reload_signal, drain_signal;
static void reload_handler(int sig) { (void)sig; reload_signal=1; }
static pthread_rwlock_t config_rw = PTHREAD_RWLOCK_INITIALIZER;
void config_read(void) { pthread_rwlock_rdlock(&config_rw); }
void config_release(void) { pthread_rwlock_unlock(&config_rw); }
void config_write(void) { pthread_rwlock_wrlock(&config_rw); }
static pthread_mutex_t control_mutex=PTHREAD_MUTEX_INITIALIZER;
void control_lock(void) { pthread_mutex_lock(&control_mutex); }
void control_unlock(void) { pthread_mutex_unlock(&control_mutex); }
int64_t wall_clock(void) { return time(NULL); }
bool need_reload(void) { if (!reload_signal) return false; reload_signal=0; return true; }
bool need_drain(void) { return drain_signal!=0; }
void begin_drain(void) { atomic_store(&draining,true); }
unsigned connections(void) { return atomic_load(&connected); }
unsigned busy_count(size_t i) { return atomic_load(&active[i]); }
static const char *origin, *path, *ca_bundle;
static atomic_bool stop;
static void interrupt(int sig) { (void)sig; if (drain_signal) stop=1; else drain_signal=1; }
bool stopping(void) { return atomic_load(&stop); }

// Some libcurl builds use select even for curl_multi_poll. Test the linked
// library, not its headers: a high fd can otherwise abort an entire multi loop.
static bool fd_limited;
static atomic_uint_fast64_t fd_rejections;
static bool supports_high_fds(void) {
    int pipefd[2];
    if (pipe(pipefd)) return false;
    int high = fcntl(pipefd[0], F_DUPFD, FD_SETSIZE);
    bool ok = false;
    if (high >= 0) {
        CURLM *multi = curl_multi_init();
        if (multi) {
            struct curl_waitfd probe = {.fd = high, .events = CURL_WAIT_POLLIN};
            int ready = 0;
            char byte = 0;
            ok = write(pipefd[1], &byte, 1) == 1 &&
                curl_multi_poll(multi, &probe, 1, 1, &ready) == CURLM_OK &&
                (probe.revents & CURL_WAIT_POLLIN);
            curl_multi_cleanup(multi);
        }
        close(high);
    }
    close(pipefd[0]);
    close(pipefd[1]);
    return ok;
}

static bool keep_fd(int fd) {
    if (!fd_limited || fd < FD_SETSIZE) return true;
    if (atomic_fetch_add(&fd_rejections, 1) == 0)
        fprintf(stderr, "llmproxy: rejecting fd >= %d; use a poll-capable libcurl for high concurrency\n", FD_SETSIZE);
    close(fd);
    return false;
}

static curl_socket_t open_upstream(void *ctx, curlsocktype purpose, struct curl_sockaddr *addr) {
    (void)ctx;
    (void)purpose;
    int fd = socket(addr->family, addr->socktype, addr->protocol);
    return fd >= 0 && keep_fd(fd) ? fd : CURL_SOCKET_BAD;
}

int start_listener(const char *configured, uint16_t port) {
    struct sockaddr_un addr = {.sun_family = AF_UNIX};
    path = configured ? configured : getenv("LLM_SOCKET");
    origin = configured ? "https://unused.invalid" : getenv("LLM_ORIGIN");
    ca_bundle = getenv("LLMPROXY_CA_BUNDLE");
    if (ca_bundle && (!*ca_bundle || ca_bundle[0] != '/' || strlen(ca_bundle) >= 4096)) return -1;
    if (!path || (*path && path[0] != '/') || (!*path && !port) || strlen(path) >= sizeof addr.sun_path || !origin) return -1;
    bool tls = !strncmp(origin, "https://", 8);
    if (!tls && strncmp(origin, "http://127.0.0.1:", 17)) return -1;
    const char *host = origin + (tls ? 8 : 7);
    if (!*host || strspn(host,"abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.:-") != strlen(host)) return -1;
    if (*path) {
        char parent[sizeof addr.sun_path];
        strcpy(parent, path);
        char *slash = strrchr(parent, '/');
        if (!slash) return -1;
        if (slash == parent) slash[1] = 0; else *slash = 0;
        struct stat st;
        if (lstat(parent, &st) || !S_ISDIR(st.st_mode) || st.st_uid != geteuid() || (st.st_mode & 077)) return -1;
    }
    strcpy(addr.sun_path, path);
    if (configured) signal(SIGHUP,reload_handler);
    signal(SIGPIPE, SIG_IGN);
    signal(SIGINT, interrupt);
    signal(SIGTERM, interrupt);
    umask(0077);
    if (curl_global_init(CURL_GLOBAL_DEFAULT)) return -1;
    fd_limited = !supports_high_fds();
    if (port) {
        struct sockaddr_in local = {.sin_family = AF_INET, .sin_port = htons(port),
                                    .sin_addr.s_addr = htonl(INADDR_LOOPBACK)};
        tcp_listener = socket(AF_INET, SOCK_STREAM, 0);
        int reuse = 1;
        if (tcp_listener < 0 || setsockopt(tcp_listener, SOL_SOCKET, SO_REUSEADDR, &reuse, sizeof reuse) ||
            bind(tcp_listener, (struct sockaddr *)&local, sizeof local) ||
            fcntl(tcp_listener, F_SETFL, O_NONBLOCK) || listen(tcp_listener, 1024)) goto fail;
    }
    if (fd_limited && tcp_listener >= FD_SETSIZE) goto fail;
    if (*path) {
        listener = socket(AF_UNIX, SOCK_STREAM, 0);
        if (listener < 0 || (fd_limited && listener >= FD_SETSIZE) || bind(listener, (struct sockaddr *)&addr, sizeof addr)) goto fail;
        if (fcntl(listener,F_SETFL,O_NONBLOCK) || listen(listener, 1024)) { unlink(path); goto fail; }
    }
    return 0;
fail:
    if (tcp_listener >= 0) close(tcp_listener);
    if (listener >= 0) close(listener);
    curl_global_cleanup();
    return -1;
}
void shutdown_listener(void) {
    if (tcp_listener >= 0) close(tcp_listener);
    if (listener >= 0) { close(listener); unlink(path); }
    curl_global_cleanup();
}

// Keep the signal pending until the supervisor has reaped every exited thread.
static atomic_uint exited_workers;
bool workers_pending(void) { return atomic_load(&exited_workers) != 0; }
#define WORKERS 4
struct worker { pthread_t thread; atomic_bool done; unsigned index; };
static atomic_uint worker_active[WORKERS];
static atomic_uint_fast64_t starts, exits, unexpected, discarded, perform_errors, poll_errors;
struct worker_stats {
    uint64_t starts, exits, unexpected, discarded, perform_errors, poll_errors, fd_rejections;
    unsigned active[WORKERS];
    bool fd_limited;
};
void worker_snapshot(struct worker_stats *out) {
    *out = (struct worker_stats){
        .starts = atomic_load(&starts), .exits = atomic_load(&exits),
        .unexpected = atomic_load(&unexpected), .discarded = atomic_load(&discarded),
        .perform_errors = atomic_load(&perform_errors), .poll_errors = atomic_load(&poll_errors),
        .fd_rejections = atomic_load(&fd_rejections), .fd_limited = fd_limited,
    };
    for (unsigned i = 0; i < WORKERS; i++) out->active[i] = atomic_load(&worker_active[i]);
}
extern void event_scratch_deinit(void);
static void *run(void *arg);
void *launch(unsigned index) {
    if (index >= WORKERS) return NULL;
    struct worker *w=calloc(1,sizeof *w);
    if (!w) return NULL;
    w->index = index;
    atomic_init(&w->done,false);
    if (pthread_create(&w->thread,NULL,run,w)) { free(w); return NULL; }
    return w;
}
bool finished(struct worker *w) { return atomic_load(&w->done); }
void release(struct worker *w) {
    pthread_join(w->thread,NULL);
    atomic_fetch_sub(&exited_workers, 1);
    free(w);
}
void request_stop(void) { stop = 1; }

// Each supervised thread owns one multi handle and a fixed set of slots.
// No callbacks or raw sockets cross threads. Poll the Unix sockets together
// with libcurl so a slow reader cannot stall other transfers.
#define SLOTS 192
#define BODY_BUDGET (64u << 20)
#define OUT_SIZE (64u << 10)
#define HEAD_SIZE (16u << 10)
#define IDLE_MS 5000
struct loop;
struct stream;
struct response { struct stream *ctx; uint16_t status; bool committed, ready; };
extern ptrdiff_t prepare(struct stream *, const char *, const char *, size_t, bool);
extern size_t on_header(char *, size_t, size_t, void *);
extern size_t on_body(char *, size_t, size_t, void *);

enum phase { READING, RUNNING, DRAINING };
struct stream {
    struct loop *loop;
    int fd;
    enum phase phase;
    CURL *easy;
    struct curl_slist *headers;
    struct response response;
    struct access_record log;
    char correlation[64];
    char *body;
    size_t head_len, body_len, received, start, end;
    uint64_t deadline;
    bool paused;
    void *reasoning, *exchange, *ticket;
    bool dispatched, completed, transport_error;
    bool converting, send_end, expect_continue;
    char *converted;
    size_t converted_len, converted_pos;
    atomic_uint *admission;
    uint32_t connect_ms, timeout_ms, idle_ms;
    uint64_t last_activity;
    const char *proxy;
    char head[HEAD_SIZE], out[OUT_SIZE];
};
struct loop {
    CURLM *multi;
    struct stream *slots[SLOTS];
    unsigned count;
    size_t reserved;
};

static uint64_t now_ms(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000 + ts.tv_nsec / 1000000;
}

static pthread_mutex_t cache_mutex = PTHREAD_MUTEX_INITIALIZER;
void cache_lock(void) { pthread_mutex_lock(&cache_mutex); }
void cache_unlock(void) { pthread_mutex_unlock(&cache_mutex); }
uint64_t cache_now(void) { return now_ms(); }
void watch_reasoning(struct stream *s, void *state) { s->reasoning = state; }
extern void observe_reasoning(void *, const char *, size_t);
extern void finish_reasoning(void *, bool);
extern bool exchange_feed(void *, const char *, size_t);
void observe_chunk(struct stream *s, const char *data, size_t len) {
    if (s->exchange && !s->converting && s->response.status == 200) exchange_feed(s->exchange,data,len);
    if (s->reasoning && s->response.status == 200) observe_reasoning(s->reasoning, data, len);
}

extern bool exchange_finish(void *, bool);
void set_exchange(struct stream *s, void *x, bool converting) {
    s->exchange = x;
    s->converting = converting;
}
// One bounded callback batch can overflow the 64 KiB socket buffer. Do not
// consume the next callback until this batch drains (curl replays on resume).
bool converted_write(struct stream *s, const char *data, size_t len) {
    if (!len) return true;
    size_t old=s->converted ? s->converted_len : 0;
    if (len + old > (2u << 20)) return false;
    char *buf=realloc(s->converted,old+len+32);
    if (!buf) return false;
    s->converted=buf;
    if (!old) s->converted_pos=0;
    size_t prefix = old + snprintf(s->converted+old,32,"%zx\r\n",len);
    memcpy(s->converted+prefix,data,len);
    memcpy(s->converted+prefix+len,"\r\n",2);
    s->converted_len = prefix + len + 2;
    s->deadline = now_ms() + IDLE_MS;
    return true;
}
int adapter_body(struct stream *s, const char *data, size_t len) {
    if (!s->converting) return 0;
    if (s->converted) { s->paused = true; return 2; }
    s->last_activity = now_ms();
    return exchange_feed(s->exchange,data,len) ? 1 : -1;
}

extern void control_finish(void *, bool, bool, unsigned, bool);
extern void control_usage(void *, int64_t, int64_t, double);
void attach_ticket(struct stream *s, void *ticket) { s->ticket=ticket; }
// Never accept URL, header, body or caller-supplied request IDs here.
static void label(char *dst, size_t cap, const char *src, size_t n) {
    if (!n || n>=cap) return;
    for (size_t i=0;i<n;i++) {
        unsigned char ch=src[i];
        if (ch<33 || ch>126 || ch=='"' || ch=='\\') return;
    }
    memcpy(dst,src,n);
    dst[n]=0;
}
void expect_continue(struct stream *s) { s->expect_continue=true; }
void reject_reason(struct stream *s,const char *reason,size_t n) {
    label(s->log.reason,sizeof s->log.reason,reason,n);
}
void access_client(struct stream *s,const char *client,size_t n) {
    label(s->log.client,sizeof s->log.client,client,n);
}
void access_route(struct stream *s,const char *provider,size_t pn,const char *model,size_t mn,
                  const char *endpoint,size_t en,bool stream) {
    label(s->log.provider,sizeof s->log.provider,provider,pn);
    label(s->log.model,sizeof s->log.model,model,mn);
    label(s->log.endpoint,sizeof s->log.endpoint,endpoint,en);
    s->log.streaming=stream;
}
void terminal_seen(struct stream *s) { s->log.terminal_seen=true; }
void first_output(struct stream *s) {
    if (!s->log.first && s->log.streaming) {
        s->log.first_ms=now_ms()-s->log.start_ms;
        s->log.first=true;
    }
}
void charge_stream(struct stream *s,int64_t in,int64_t out,double cost,bool estimated,bool limited) {
    s->log.measured=true;
    s->log.input=in;
    s->log.output=out;
    s->log.cost=cost;
    s->log.estimated=estimated;
    s->log.limited=limited;
    if (s->ticket) control_usage(s->ticket,in,out,cost);
}

static void detach(struct stream *s) {
    if (s->exchange) { exchange_finish(s->exchange, false); s->exchange=NULL; }
    if (s->reasoning) {
        finish_reasoning(s->reasoning, false);
        s->reasoning = NULL;
    }
    if (s->ticket) {
        control_finish(s->ticket,s->dispatched,s->completed,s->response.status,s->transport_error);
        s->ticket=NULL;
    }
    if (s->admission) {
        atomic_fetch_sub(s->admission, 1);
        s->admission = NULL;
    }
    if (s->easy) {
        if (s->phase == RUNNING) curl_multi_remove_handle(s->loop->multi, s->easy);
        curl_easy_cleanup(s->easy);
        s->easy = NULL;
    }
    for (struct curl_slist *h = s->headers; h; h = h->next) {
        volatile char *p = h->data;
        while (*p) *p++ = 0;
    }
    curl_slist_free_all(s->headers);
    s->headers = NULL;
    free(s->body);
    s->body = NULL;
    s->loop->reserved -= s->body_len;
    s->body_len = 0;
}

static void timeout_stream(struct stream *s, const char *reason) {
    s->log.outcome="timeout";
    if (!s->log.timeout_reason) s->log.timeout_reason=reason;
}

static void discard(struct loop *loop, unsigned i) {
    struct stream *s = loop->slots[i];
    struct access_record *r=&s->log;
    r->duration_ms=now_ms()-r->start_ms;
    r->upstream=s->response.status;
    if (!r->status && s->response.committed) r->status=r->upstream;
    if (!r->outcome) {
        if (s->transport_error) r->outcome=r->streaming && r->status==200 ? "interrupted" : "transport_error";
        else if (s->phase!=DRAINING || s->start!=s->end || s->converted || s->send_end) r->outcome="cancelled";
        else if (r->upstream>=400) r->outcome="upstream_error";
        else if (r->status>=400) r->outcome="rejected";
        else if (r->limited) r->outcome="limited";
        else r->outcome="completed";
    }
    if (!r->reason[0] && r->timeout_reason) reject_reason(s,r->timeout_reason,strlen(r->timeout_reason));
    access_submit(r);
    detach(s);
    free(s->converted);
    atomic_fetch_sub(&connected,1);
    close(s->fd);
    munmap(s, sizeof *s);
    loop->slots[i] = loop->slots[--loop->count];
}

bool enqueue(struct stream *s, const char *data, size_t n) {
    if (n > OUT_SIZE - s->end) return false;
    if (s->admission) s->last_activity = now_ms();
    if (s->start == s->end) s->deadline = now_ms() + IDLE_MS;
    memcpy(s->out + s->end, data, n);
    s->end += n;
    return true;
}

bool reserve_chunk(struct stream *s, size_t n) {
    if (n + 5 <= OUT_SIZE - s->end) return true;
    s->paused = true;
    return false;
}

bool correlation_header(struct stream *s) {
    return !s->correlation[0] || enqueue(s,s->correlation,strlen(s->correlation));
}

static void reject(struct stream *s, int status, const char *reason) {
    s->log.status=status;
    if (reason && !s->log.timeout_reason) reject_reason(s,reason,strlen(reason));
    const char *msg = status == 429 ? "429 Too Many Requests" :
                      status == 401 ? "401 Unauthorized" :
                      status == 403 ? "403 Forbidden" :
                      status == 404 ? "404 Not Found" :
                      status == 413 ? "413 Payload Too Large" :
                      status == 417 ? "417 Expectation Failed" :
                      status == 503 ? "503 Service Unavailable" :
                      status == 502 ? "502 Bad Gateway" : "400 Bad Request";
    detach(s);
    s->phase = DRAINING;
    s->end = snprintf(s->out, OUT_SIZE,
        "HTTP/1.1 %s\r\n%sContent-Length: 0\r\nConnection: close\r\n\r\n", msg,s->correlation);
    s->deadline = now_ms() + IDLE_MS;
}

const char *request_body(struct stream *s) { return s->body; }

bool replace_body(struct stream *s, const char *bytes, size_t len) {
    size_t rest = s->loop->reserved - s->body_len;
    if (len > (8u << 20) || len > BODY_BUDGET - rest) return false;
    char *next = realloc(s->body, len + 1);
    if (!next) return false;
    memcpy(next, bytes, len);
    s->body = next;
    s->body_len = len;
    s->loop->reserved = rest + len;
    return true;
}

bool local_json(struct stream *s, const char *data, size_t len) {
    if (len > OUT_SIZE - 256) return false;
    s->log.status=200;
    strcpy(s->log.endpoint,"models");
    s->end = snprintf(s->out, OUT_SIZE,
        "HTTP/1.1 200 OK\r\n%sContent-Type: application/json\r\nContent-Length: %zu\r\nConnection: close\r\n\r\n", s->correlation,len);
    s->phase = DRAINING;
    return enqueue(s, data, len);
}

// Each provider has one admission counter shared by all four multi loops.
// The proxy URL is copied by libcurl during transfer setup, before arena teardown.
bool configure_upstream(struct stream *s, size_t provider, uint32_t limit, uint32_t connect_ms,
                        uint32_t timeout_ms, uint32_t idle_ms, const char *proxy) {
    if (provider >= 1024) return false;
    unsigned old = atomic_load(&active[provider]);
    do {
        if (old >= limit) return false;
    } while (!atomic_compare_exchange_weak(&active[provider], &old, old + 1));
    s->admission = &active[provider];
    s->connect_ms = connect_ms;
    s->timeout_ms = timeout_ms;
    s->idle_ms = idle_ms;
    s->last_activity = now_ms();
    s->proxy = proxy;
    return true;
}

// Count only accepted body bytes. libcurl redelivers a paused chunk on resume.
static size_t receive_body(char *ptr, size_t size, size_t count, void *ctx) {
    size_t accepted=on_body(ptr,size,count,ctx);
    struct response *response=ctx;
    struct access_record *log=&response->ctx->log;
    if (accepted && accepted==size*count && log->id[0]) {
        log->upstream_bytes+=accepted;
        log->last_upstream_ms=now_ms()-log->start_ms;
    }
    return accepted;
}

bool transfer(struct stream *s, const char *url, const char **headers, size_t count, bool post) {
    CURL *easy = s->easy = curl_easy_init();
    if (!easy) return false;
    for (size_t i = 0; i < count; i++) {
        struct curl_slist *next = curl_slist_append(s->headers, headers[i]);
        if (!next) return false;
        s->headers = next;
    }
    s->response.ctx = s;
#define SET(k,v) if (curl_easy_setopt(easy, CURLOPT_##k, v)) return false
    SET(PRIVATE, s);
    if (fd_limited) SET(OPENSOCKETFUNCTION, open_upstream);
    SET(URL, url);
    SET(PROXY, s->proxy ? s->proxy : "");
    if (s->proxy) {
        SET(NOPROXY, "");
        SET(SUPPRESS_CONNECT_HEADERS, 1L);
        SET(PROXY_SSL_VERIFYPEER, 1L);
        SET(PROXY_SSL_VERIFYHOST, 2L);
    }
    s->proxy = NULL;
    SET(NOSIGNAL, 1L);
    SET(SSL_VERIFYPEER, 1L);
    SET(SSL_VERIFYHOST, 2L);
    if (ca_bundle) SET(CAINFO, ca_bundle);
    SET(CONNECTTIMEOUT_MS, s->admission ? (long)s->connect_ms : 8000L);
    SET(TIMEOUT_MS, s->admission ? (long)s->timeout_ms : 600000L);
    if (!s->admission) {
        SET(LOW_SPEED_LIMIT, 1L);
        SET(LOW_SPEED_TIME, 120L);
    }
    // Bound paused data at the HTTP/1 transfer, not an HTTP/2 shared connection.
    SET(HTTP_VERSION, CURL_HTTP_VERSION_1_1);
    SET(HTTPHEADER, s->headers);
    SET(HEADERFUNCTION, on_header);
    SET(HEADERDATA, &s->response);
    SET(WRITEFUNCTION, receive_body);
    SET(WRITEDATA, &s->response);
    if (post) {
        SET(POSTFIELDSIZE, (long)s->body_len);
        SET(POSTFIELDS, s->body);
    }
#undef SET
    if (curl_multi_add_handle(s->loop->multi, easy) != CURLM_OK) return false;
    s->phase = RUNNING;
    s->dispatched = true;
    return true;
}

static bool receive_request(struct stream *s) {
    char *buf = s->body ? s->body + s->received : s->head + s->head_len;
    size_t capacity = s->body ? s->body_len - s->received : HEAD_SIZE - s->head_len;
    ssize_t n = read(s->fd, buf, capacity);
    if (n <= 0) return n < 0 && (errno == EAGAIN || errno == EINTR);
    s->deadline = now_ms() + IDLE_MS;
    if (!s->body) {
        size_t used = s->head_len + n;
        size_t offset = s->head_len > 3 ? s->head_len - 3 : 0;
        while (offset + 4 <= used && memcmp(s->head + offset, "\r\n\r\n", 4)) offset++;
        if (offset + 4 > used) {
            s->head_len = used;
            if (used == HEAD_SIZE) reject(s, 413, "head_too_large");
            return true;
        }
        s->head_len = offset + 4;
        ptrdiff_t len = prepare(s, origin, s->head, s->head_len, false);
        if (len < 0) { reject(s, (int)-len, NULL); return true; }
        s->received = used - s->head_len;
        if (s->received > (size_t)len) { reject(s, 400, "invalid_length"); return true; }
        if ((size_t)len > BODY_BUDGET - s->loop->reserved) { reject(s, 503, "body_budget"); return true; }
        if (!(s->body = malloc(len + 1))) { reject(s, 503, "out_of_memory"); return true; }
        s->body_len = len;
        s->loop->reserved += len;
        memcpy(s->body, s->head + s->head_len, s->received);
        if (s->expect_continue) {
            s->expect_continue = false;
            if (s->received < s->body_len && !enqueue(s, "HTTP/1.1 100 Continue\r\n\r\n", 25)) {
                reject(s, 503, "out_of_memory");
                return true;
            }
        }
    } else {
        s->received += n;
    }
    if (s->received == s->body_len) {
        ptrdiff_t rc = prepare(s, origin, s->head, s->head_len, true);
        if (rc < 0) reject(s, (int)-rc, NULL);
    }
    return true;
}

static bool retry_write(struct stream *s, ssize_t n) {
    if (n<0 && (errno==EAGAIN || errno==EINTR)) return true;
    if (!s->log.outcome && !s->log.reason[0]) reject_reason(s,"downstream_write",sizeof "downstream_write"-1);
    return false;
}

static bool flush(struct stream *s) {
    if (s->start != s->end) {
        ssize_t n = write(s->fd, s->out + s->start, s->end - s->start);
        if (n <= 0) return retry_write(s,n);
        s->log.downstream_bytes+=(size_t)n;
        s->start += n;
        s->deadline = now_ms() + IDLE_MS;
        if (s->start < s->end) return true;
        s->start = s->end = 0;
    }
    if (s->converted) {
        ssize_t n = write(s->fd,s->converted+s->converted_pos,s->converted_len-s->converted_pos);
        if (n<=0) return retry_write(s,n);
        s->log.downstream_bytes+=(size_t)n;
        s->deadline=now_ms()+IDLE_MS;
        s->converted_pos+=(size_t)n;
        if (s->converted_pos<s->converted_len) return true;
        free(s->converted);
        s->converted=NULL;
    }
    if (s->paused && s->phase == RUNNING) {
        s->paused = false;
        // Unpausing can synchronously call on_body again.
        if (curl_easy_pause(s->easy, CURLPAUSE_CONT) != CURLE_OK) return false;
    }
    if (s->send_end) {
        s->send_end=false;
        return enqueue(s,"0\r\n\r\n",5);
    }
    return s->phase != DRAINING;
}

static void completions(struct loop *loop) {
    int remaining;
    CURLMsg *msg;
    while ((msg = curl_multi_info_read(loop->multi, &remaining))) {
        if (msg->msg != CURLMSG_DONE) continue;
        struct stream *s = NULL;
        curl_easy_getinfo(msg->easy_handle, CURLINFO_PRIVATE, &s);
        bool ok = msg->data.result == CURLE_OK;
        s->completed=true;
        s->transport_error=!ok;
        if (msg->data.result==CURLE_OPERATION_TIMEDOUT) {
            // Before headers libcurl can hit either its connect or total deadline.
            timeout_stream(s,!s->admission ? "curl_timeout" :
                           s->response.committed ? "request_deadline" : "pre_header_timeout");
        }
        else if (msg->data.result==CURLE_COULDNT_CONNECT) s->log.outcome="connect_error";
        else if (msg->data.result==CURLE_COULDNT_RESOLVE_HOST) s->log.outcome="dns_error";
        else if (msg->data.result==CURLE_SSL_CONNECT_ERROR || msg->data.result==CURLE_PEER_FAILED_VERIFICATION) s->log.outcome="tls_error";
        if (!s->response.committed) {
            reject(s, 502, s->log.outcome ? s->log.outcome : "upstream");
            continue;
        }
        if (s->exchange) {
            bool success=ok && s->response.ready && s->response.status==200;
            bool finished=exchange_finish(s->exchange,success);
            if (success && !finished) { ok=false; s->transport_error=true; }
            s->exchange=NULL;
        }
        if (s->reasoning && ok && s->response.ready && s->response.status == 200) {
            finish_reasoning(s->reasoning, true);
            s->reasoning = NULL;
        }
        detach(s);
        s->phase = DRAINING;
        if (ok && s->response.ready && s->response.status != 204 && s->response.status != 304)
            s->send_end = true;
    }
}

extern unsigned wg_generation(void);
extern int wg_snapshot(unsigned *generation, unsigned *index, uint32_t *address);
extern bool wg_peer(int fd, unsigned index, uint32_t address);

static void admit(struct loop *loop, int source, unsigned index, uint32_t address) {
    // Four workers can drain a 128-entry accept backlog in one round while
    // bounding the work before established transfers get another turn.
    for (int i = 0; i < 32 && loop->count < SLOTS && !atomic_load(&draining); i++) {
        int fd = accept(source, NULL, NULL);
        if (fd < 0) break;
        if (!keep_fd(fd)) continue;
        if (index && !wg_peer(fd, index, address)) { close(fd); continue; }
        // Return the 80 KiB header/output region to the OS on disconnect.
        // Anonymous pages are zero-filled lazily; most SSE frames touch only one.
        struct stream *s = mmap(NULL, sizeof *s, PROT_READ | PROT_WRITE,
                                MAP_PRIVATE | MAP_ANON, -1, 0);
        if (s == MAP_FAILED || fcntl(fd, F_SETFL, O_NONBLOCK)) {
            if (s != MAP_FAILED) munmap(s, sizeof *s);
            close(fd);
            continue;
        }
        s->log.start_ms=now_ms();
        access_begin(&s->log);
        if (s->log.id[0]) snprintf(s->correlation,sizeof s->correlation,
            "X-LLMProxy-Request-ID: %s\r\n",s->log.id);
        s->fd = fd;
        s->deadline = now_ms() + IDLE_MS;
        s->loop = loop;
        atomic_fetch_add(&connected,1);
        loop->slots[loop->count++] = s;
    }
}

static void *run(void *arg) {
    struct worker *worker = arg;
    atomic_fetch_add(&starts, 1);
    const char *stage = "init";
    CURLMcode rc = CURLM_OK;
    struct loop loop = {.multi = curl_multi_init()};
    // Bound idle connection state independently of the active transfer limit.
    if (loop.multi && (rc = curl_multi_setopt(loop.multi, CURLMOPT_MAXCONNECTS, 16L)) != CURLM_OK) {
        curl_multi_cleanup(loop.multi);
        loop.multi = NULL;
    }
    struct curl_waitfd fds[SLOTS + 3];
    int tunnel = -1;
    unsigned generation = 0, index = 0;
    uint32_t address = 0;
    while (loop.multi && !stop) {
        int running;
        rc = curl_multi_perform(loop.multi, &running);
        if (rc != CURLM_OK) {
            stage = "perform";
            atomic_fetch_add(&perform_errors, 1);
            break;
        }
        completions(&loop);
        uint64_t now = now_ms();
        for (unsigned i = loop.count; i-- > 0;) {
            struct stream *s = loop.slots[i];
            if (s->phase == RUNNING && s->admission && !s->paused && now >= s->last_activity + s->idle_ms) {
                timeout_stream(s,"upstream_idle");
                s->completed=true; s->transport_error=true;
                if (!s->response.committed) reject(s, 502, "timeout");
                else { detach(s); s->phase = DRAINING; }
            }
            if ((s->phase == READING || s->end || s->converted) && now >= s->deadline) {
                timeout_stream(s,s->phase==READING ? "downstream_read" : "downstream_write");
                discard(&loop,i);
            } else if (!flush(s)) discard(&loop,i);
        }
        // Each loop owns a duplicate; the monitor never closes a polled fd.
        if (generation != wg_generation()) {
            if (tunnel >= 0) close(tunnel);
            tunnel = wg_snapshot(&generation, &index, &address);
            if (tunnel >= 0 && !keep_fd(tunnel)) {
                tunnel = -1;
                generation--;
            }
        }
        unsigned count = loop.count;
        for (unsigned i = 0; i < count; i++) {
            struct stream *s = loop.slots[i];
            fds[i] = (struct curl_waitfd){.fd = s->fd, .events = CURL_WAIT_POLLIN |
                (s->end || s->converted ? CURL_WAIT_POLLOUT : 0)};
        }
        const unsigned clients = count;
        if (clients < SLOTS && !atomic_load(&draining)) {
            if (listener >= 0) fds[count++] = (struct curl_waitfd){.fd = listener, .events = CURL_WAIT_POLLIN};
            if (tunnel >= 0) fds[count++] = (struct curl_waitfd){.fd = tunnel, .events = CURL_WAIT_POLLIN};
            if (tcp_listener >= 0) fds[count++] = (struct curl_waitfd){.fd = tcp_listener, .events = CURL_WAIT_POLLIN};
        }
        int ready;
        atomic_store_explicit(&worker_active[worker->index], clients, memory_order_relaxed);
        rc = curl_multi_poll(loop.multi, fds, count, 50, &ready);
        if (rc != CURLM_OK) {
            stage = "poll";
            atomic_fetch_add(&poll_errors, 1);
            break;
        }
        for (unsigned i = loop.count; i-- > 0;) {
            if (!(fds[i].revents & CURL_WAIT_POLLIN)) continue;
            struct stream *s = loop.slots[i];
            // One request per socket: further readability means EOF or pipelining.
            if (s->phase != READING || !receive_request(s)) {
                if (!s->log.outcome && !s->log.reason[0])
                    reject_reason(s,"downstream_closed_or_pipelined",sizeof "downstream_closed_or_pipelined"-1);
                discard(&loop, i);
            }
        }
        for (unsigned j = clients; j < count; j++) {
            if (!(fds[j].revents & CURL_WAIT_POLLIN)) continue;
            if (fds[j].fd != tunnel) admit(&loop, fds[j].fd, 0, 0);
            else if (generation == wg_generation()) admit(&loop, tunnel, index, address);
        }
    }
    if (!atomic_load(&stop)) {
        atomic_fetch_add(&unexpected, 1);
        atomic_fetch_add(&discarded, loop.count);
        fprintf(stderr, "[worker %u] unexpected exit stage=%s curlm=%d connections=%u\n",
                worker->index, stage, (int)rc, loop.count);
    }
    atomic_store(&worker_active[worker->index], 0);
    if (tunnel >= 0) close(tunnel);
    while (loop.count) {
        struct stream *s = loop.slots[loop.count - 1];
        if (rc != CURLM_OK && !s->log.outcome) s->log.outcome = "transport_error";
        discard(&loop, loop.count - 1);
    }
    if (loop.multi) curl_multi_cleanup(loop.multi);
    event_scratch_deinit();
    atomic_fetch_add(&exits, 1);
    atomic_store(&worker->done, true);
    atomic_fetch_add(&exited_workers, 1);
    return NULL;
}
