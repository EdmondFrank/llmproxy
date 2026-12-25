// A single bounded writer queue keeps SQLite and fsync off network threads.
#include <sqlite3.h>
#include <pthread.h>
#include <stdatomic.h>
#include <sys/stat.h>
#include <unistd.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <stdlib.h>
#include <time.h>
#include <errno.h>
#include <limits.h>

#define CAP 2048
struct row {
    char client[257], provider[257], model[513];
    int64_t ts, input, output;
    int estimated;
    double cost;
};
static struct row rows[CAP];
static pthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t changed = PTHREAD_COND_INITIALIZER;
static size_t head, count;
static bool stopping;
static pthread_t writer;
static sqlite3 *db;
static sqlite3_stmt *insert;

// Only the writer touches its SQLite connection. Publish a sampled gauge so
// scraping metrics never waits on a database mutex.
static atomic_uint cache_bytes;
unsigned usage_cache_bytes(void) { return atomic_load(&cache_bytes); }

static void *run_writer(void *unused) {
    (void)unused;
    unsigned writes=0;
    for (;;) {
        pthread_mutex_lock(&lock);
        while (!count && !stopping) pthread_cond_wait(&changed,&lock);
        if (!count) { pthread_mutex_unlock(&lock); break; }
        struct row r = rows[head];
        head = (head+1)%CAP;
        count--;
        bool drained=count==0;
        pthread_mutex_unlock(&lock);
        sqlite3_reset(insert);
        sqlite3_clear_bindings(insert);
        if (sqlite3_bind_int64(insert,1,r.ts) ||
            sqlite3_bind_text(insert,2,r.client,-1,SQLITE_TRANSIENT) ||
            sqlite3_bind_text(insert,3,r.provider,-1,SQLITE_TRANSIENT) ||
            sqlite3_bind_text(insert,4,r.model,-1,SQLITE_TRANSIENT) ||
            sqlite3_bind_int64(insert,5,r.input) || sqlite3_bind_int64(insert,6,r.output) ||
            sqlite3_bind_int(insert,7,r.estimated) ||
            (r.cost >= 0 ? sqlite3_bind_double(insert,8,r.cost) : sqlite3_bind_null(insert,8)) ||
            sqlite3_step(insert)!=SQLITE_DONE) fputs("llmproxy: usage write failed\n",stderr);
        if (++writes>=128 || drained) {
            int used,high;
            if (sqlite3_db_status(db,SQLITE_DBSTATUS_CACHE_USED,&used,&high,0)==SQLITE_OK)
                atomic_store(&cache_bytes,(unsigned)used);
            writes=0;
        }
    }
    return NULL;
}

// A regular file in an owner-only directory. Protect the SQLite side files too.
bool private_path(const char *path) {
    char *copy=strdup(path);
    if (!copy) return false;
    struct stat st;
    char *slash=strrchr(copy,'/');
    if (slash) *slash=0;
    bool ok=slash && !lstat(copy,&st) && S_ISDIR(st.st_mode) && st.st_uid==geteuid() && !(st.st_mode&077);
    free(copy);
    if (!ok) return false;
    if (lstat(path,&st)) return errno==ENOENT;
    return S_ISREG(st.st_mode) && st.st_uid==geteuid() && !(st.st_mode&077);
}

bool canonical_path(const char *path, char *resolved) {
    // Darwin's /tmp is a symlink. Resolve the verified private directory while
    // retaining NOFOLLOW on the database file itself.
    char *parent=strdup(path);
    if (!parent) return false;
    char *end=strrchr(parent,'/');
    *end=0;
    bool canonical=realpath(parent,resolved)!=NULL;
    free(parent);
    if (!canonical || strlen(resolved)+strlen(strrchr(path,'/'))>=PATH_MAX) return false;
    strcat(resolved,strrchr(path,'/'));
    return true;
}

bool usage_open(const char *path) {
    umask(0077);
    if (!private_path(path)) return false;
    char resolved[PATH_MAX];
    if (!canonical_path(path,resolved)) return false;
    path=resolved;
    if (sqlite3_open_v2(path,&db,SQLITE_OPEN_CREATE|SQLITE_OPEN_READWRITE|SQLITE_OPEN_NOFOLLOW,NULL)) goto fail;
    sqlite3_busy_timeout(db,2000);
    if (sqlite3_exec(db,"PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;"
        "CREATE TABLE IF NOT EXISTS usage(ts INTEGER,client TEXT,provider TEXT,model TEXT,"
        "input INTEGER,output INTEGER,estimated INTEGER,cost_usd REAL)",NULL,NULL,NULL)) goto fail;
    if (sqlite3_prepare_v2(db,"INSERT INTO usage VALUES(?,?,?,?,?,?,?,?)",-1,&insert,NULL)) goto fail;
    if (!pthread_create(&writer,NULL,run_writer,NULL)) return true;
fail:
    sqlite3_finalize(insert);
    sqlite3_close(db);
    db=NULL;
    return false;
}

void usage_add(const char *client,const char *provider,const char *model,int64_t input,int64_t output,bool estimated,double cost) {
    if (!db) return;
    pthread_mutex_lock(&lock);
    if (count<CAP) {
        struct row *r=&rows[(head+count++)%CAP];
        snprintf(r->client,sizeof r->client,"%s",client);
        snprintf(r->provider,sizeof r->provider,"%s",provider);
        snprintf(r->model,sizeof r->model,"%s",model);
        r->ts=time(NULL); r->input=input; r->output=output; r->estimated=estimated; r->cost=cost;
        pthread_cond_signal(&changed);
    } else fputs("llmproxy: usage queue full; record dropped\n",stderr);
    pthread_mutex_unlock(&lock);
}

void usage_close(void) {
    if (!db) return;
    pthread_mutex_lock(&lock);
    stopping=true;
    pthread_cond_signal(&changed);
    pthread_mutex_unlock(&lock);
    pthread_join(writer,NULL);
    sqlite3_finalize(insert);
    sqlite3_close(db);
}

bool usage_report(const char *path) {
    if (!private_path(path)) return false;
    char resolved[PATH_MAX];
    if (!canonical_path(path,resolved)) return false;
    path=resolved;
    sqlite3 *reader=NULL;
    sqlite3_stmt *q=NULL;
    bool ok=false;
    if (sqlite3_open_v2(path,&reader,SQLITE_OPEN_READONLY|SQLITE_OPEN_NOFOLLOW,NULL)) goto done;
    if (sqlite3_prepare_v2(reader,"SELECT json_object('client',client,'provider',provider,'model',model,"
        "'requests',count(*),'input_tokens',sum(input),'output_tokens',sum(output),"
        "'estimated',sum(estimated),'unpriced',count(*)-count(cost_usd),'cost_usd',sum(cost_usd)) "
        "FROM usage GROUP BY client,provider,model ORDER BY client,provider,model",-1,&q,NULL)) goto done;
    int rc;
    while ((rc=sqlite3_step(q))==SQLITE_ROW) puts((const char *)sqlite3_column_text(q,0));
    ok=rc==SQLITE_DONE;
done:
    sqlite3_finalize(q);
    sqlite3_close(reader);
    return ok;
}
