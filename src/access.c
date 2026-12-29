// A separate queue prevents log pressure from blocking the usage ledger.
#include "access.h"
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <math.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>
#include <time.h>

extern bool private_path(const char *);
#define CAPACITY 2048
static struct access_record queue[CAPACITY];
static pthread_mutex_t mutex = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t wake = PTHREAD_COND_INITIALIZER;
static pthread_t thread;
static size_t head, count, written;
static bool enabled, closing;
static atomic_uint_fast64_t dropped;
static int fd = -1;
static char paths[ACCESS_ARCHIVES+1][PATH_MAX];

uint64_t access_dropped(void) { return atomic_load(&dropped); }

static bool open_current(void) {
    if (!private_path(paths[0])) return false;
    int f = open(paths[0], O_CREAT|O_RDWR|O_APPEND|O_NOFOLLOW|O_CLOEXEC|O_NONBLOCK, 0600);
    if (f < 0) return false;
    struct stat st;
    if (fstat(f,&st) || !S_ISREG(st.st_mode) || st.st_nlink != 1 ||
        st.st_uid != geteuid() || (st.st_mode & 077)) {
        close(f);
        return false;
    }
    fd = f;
    written = st.st_size;
    // Never join a partial line left by a crash to a new record.
    char last;
    if (written && (pread(fd,&last,1,st.st_size-1)!=1 || last!='\n')) written=ACCESS_BYTES;
    return true;
}

static bool rotate(void) {
    for (int i=ACCESS_ARCHIVES;i>0;i--) {
        if (rename(paths[i-1],paths[i]) && errno!=ENOENT) return false;
    }
    close(fd);
    fd=-1;
    return open_current();
}

static bool append(const struct access_record *r) {
    char line[ACCESS_LINE], cost[48]="null", first[32]="null", input[32]="null", output[32]="null", reason[64]="null";
    char last[32]="null", timeout[48]="null";
    if (r->upstream_bytes) snprintf(last,sizeof last,"%llu",(unsigned long long)r->last_upstream_ms);
    if (r->timeout_reason) snprintf(timeout,sizeof timeout,"\"%s\"",r->timeout_reason);
    if (r->reason[0]) snprintf(reason,sizeof reason,"\"%s\"",r->reason);
    if (r->first) snprintf(first,sizeof first,"%llu",(unsigned long long)r->first_ms);
    if (r->measured) {
        snprintf(input,sizeof input,"%lld",(long long)r->input);
        snprintf(output,sizeof output,"%lld",(long long)r->output);
        if (isfinite(r->cost) && r->cost>=0) snprintf(cost,sizeof cost,"%.15g",r->cost);
    }
    int n=snprintf(line,sizeof line,
        "{\"ts\":%lld,\"request_id\":\"%s\",\"client\":\"%s\",\"provider\":\"%s\","
        "\"model\":\"%s\",\"endpoint\":\"%s\",\"status\":%u,\"upstream_status\":%u,"
        "\"outcome\":\"%s\",\"reason\":%s,\"stream\":%s,\"ttft_ms\":%s,\"duration_ms\":%llu,"
        "\"timeout_reason\":%s,\"last_upstream_activity_ms\":%s,\"upstream_bytes_received\":%llu,"
        "\"downstream_bytes_sent\":%llu,\"terminal_event_seen\":%s,"
        "\"input\":%s,\"output\":%s,\"estimated\":%s,\"cost_usd\":%s}\n",
        (long long)r->ts,r->id,r->client,r->provider,r->model,r->endpoint,
        r->status,r->upstream,r->outcome,reason,r->streaming?"true":"false",first,
        (unsigned long long)r->duration_ms,timeout,last,(unsigned long long)r->upstream_bytes,
        (unsigned long long)r->downstream_bytes,!r->streaming?"null":r->terminal_seen?"true":"false",
        input,output,
        !r->measured?"null":r->estimated?"true":"false",cost);
    if (n<=0 || (size_t)n>=sizeof line) return false;
    if (fd<0 && !open_current()) return false;
    if (written+(size_t)n>ACCESS_BYTES && !rotate()) return false;
    ssize_t bytes;
    do { bytes=write(fd,line,(size_t)n); } while (bytes<0 && errno==EINTR);
    if (bytes!=n) {
        if (bytes>0) written=ACCESS_BYTES;
        return false;
    }
    written+=(size_t)n;
    return true;
}

static void *writer(void *unused) {
    (void)unused;
    for (;;) {
        pthread_mutex_lock(&mutex);
        while (!count && !closing) pthread_cond_wait(&wake,&mutex);
        if (!count) { pthread_mutex_unlock(&mutex); break; }
        struct access_record r=queue[head];
        head=(head+1)%CAPACITY;
        count--;
        pthread_mutex_unlock(&mutex);
        if (!append(&r)) atomic_fetch_add(&dropped,1);
    }
    return NULL;
}

bool access_open(const char *ledger) {
    if (strlen(ledger)+sizeof ACCESS_SUFFIX+3>PATH_MAX) return false;
    for (unsigned i=0;i<=ACCESS_ARCHIVES;i++) {
        if (i) snprintf(paths[i],PATH_MAX,"%s%s.%u",ledger,ACCESS_SUFFIX,i);
        else snprintf(paths[i],PATH_MAX,"%s%s",ledger,ACCESS_SUFFIX);
        if (!private_path(paths[i])) return false;
    }
    if (!open_current()) return false;
    if (pthread_create(&thread,NULL,writer,NULL)) { close(fd); return false; }
    enabled=true;
    return true;
}

void access_begin(struct access_record *record) {
    if (!enabled) return;
    unsigned long long id[2];
    arc4random_buf(id,sizeof id);
    snprintf(record->id,sizeof record->id,"%016llx%016llx",id[0],id[1]);
    record->ts=time(NULL);
}

void access_submit(const struct access_record *r) {
    if (!enabled) return;
    pthread_mutex_lock(&mutex);
    if (count<CAPACITY) {
        queue[(head+count)%CAPACITY]=*r;
        count++;
        pthread_cond_signal(&wake);
    } else atomic_fetch_add(&dropped,1);
    pthread_mutex_unlock(&mutex);
}

void access_close(void) {
    if (!enabled) return;
    pthread_mutex_lock(&mutex);
    closing=true;
    pthread_cond_signal(&wake);
    pthread_mutex_unlock(&mutex);
    pthread_join(thread,NULL);
    if (fd>=0) close(fd);
}
