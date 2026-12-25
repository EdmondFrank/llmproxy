// Bounded, read-only tail. Paths come from the private ledger, never HTTP.
#include "db.h"
#include "../access.h"
#include <event2/buffer.h>
#include <event2/http.h>
#include <event2/keyvalq_struct.h>
#include <errno.h>
#include <fcntl.h>

#define TAIL_BYTES (1u << 20)
#define TAIL_LINES 2000

static const char *param(struct evkeyvalq *params,const char *name) {
    const char *v=evhttp_find_header(params,name);
    return v?v:"";
}

// Project only known fields. Never forward a raw file or a malformed line.
static const char query[] =
    "SELECT json_object('ts',ts,'outcome',outcome,'reason',reason,'status',status,'client',client,"
    "'provider',provider,'model',model,'endpoint',endpoint,'stream',stream,"
    "'ttft_ms',ttft_ms,'duration_ms',duration_ms,'input',input,'output',output,"
    "'estimated',estimated,'cost_usd',cost_usd,'upstream_status',upstream_status,"
    "'request_id',request_id) FROM (SELECT "
    "?1->>'ts' ts,?1->>'outcome' outcome,?1->>'reason' reason,?1->>'status' status,?1->>'client' client,"
    "?1->>'provider' provider,?1->>'model' model,?1->>'endpoint' endpoint,"
    "?1->>'stream' stream,?1->>'ttft_ms' ttft_ms,?1->>'duration_ms' duration_ms,"
    "?1->>'input' input,?1->>'output' output,?1->>'estimated' estimated,"
    "?1->>'cost_usd' cost_usd,?1->>'upstream_status' upstream_status,?1->>'request_id' request_id) "
    "WHERE length(request_id)=32 AND request_id NOT GLOB '*[^0-9a-f]*' "
    "AND (?2='' OR date(ts,'unixepoch')>=?2) AND (?3='' OR date(ts,'unixepoch')<=?3) "
    "AND (?4='' OR client=?4) AND (?5='' OR provider=?5) AND (?6='' OR model=?6) "
    "AND (?7='' OR outcome=?7) AND (?8='' OR CAST(status AS TEXT)=?8) "
    "AND (?9='' OR request_id=?9)";

int dashboard_logs(const char *dbpath,struct evkeyvalq *params,struct evbuffer *out) {
    const char *names[]={"start","end","client","provider","model","outcome","status","request_id"};
    const char *offset=param(params,"offset");
    if (strlen(offset)>4 || strspn(offset,"0123456789")!=strlen(offset)) return 400;
    int skip=atoi(offset);
    if (skip>=TAIL_LINES) return 400;
    if (!private_path(dbpath) || strlen(dbpath)+sizeof ACCESS_SUFFIX+3>PATH_MAX) return 503;
    sqlite3 *db=NULL;
    sqlite3_stmt *stmt=NULL;
    int result=503;
    char *buf=malloc(TAIL_BYTES+1);
    if (!buf || sqlite3_open(":memory:",&db) || sqlite3_prepare_v2(db,query,-1,&stmt,NULL)) goto done;
    for (int i=0;i<8;i++) {
        const char *v=param(params,names[i]);
        if (strlen(v)>256) { result=400; goto done; }
        if (sqlite3_bind_text(stmt,i+2,v,-1,SQLITE_STATIC)) goto done;
    }
    size_t remaining=TAIL_BYTES, lines=0, rows=0;
    evbuffer_add(out,"[",1);
    for (unsigned i=0;i<=ACCESS_ARCHIVES && remaining && rows<51 && lines<TAIL_LINES;i++) {
        char path[PATH_MAX];
        if (i) snprintf(path,sizeof path,"%s%s.%u",dbpath,ACCESS_SUFFIX,i);
        else snprintf(path,sizeof path,"%s%s",dbpath,ACCESS_SUFFIX);
        int fd=open(path,O_RDONLY|O_NONBLOCK|O_NOFOLLOW|O_CLOEXEC);
        if (fd<0) { if (errno==ENOENT) continue; goto done; }
        struct stat st;
        if (fstat(fd,&st) || !S_ISREG(st.st_mode) || st.st_uid!=geteuid() ||
            st.st_nlink!=1 || (st.st_mode&077)) { close(fd); goto done; }
        size_t size=(size_t)st.st_size<remaining?(size_t)st.st_size:remaining;
        off_t start=st.st_size-(off_t)size;
        ssize_t n=pread(fd,buf,size,start);
        close(fd);
        if (n<0 || (size_t)n!=size) goto done;
        remaining-=size;
        size_t end=size;
        while (end && buf[end-1]!='\n') end--;
        while (end && rows<51 && lines<TAIL_LINES) {
            size_t e=--end;
            while (end && buf[end-1]!='\n') end--;
            if (!end && start) break;
            lines++;
            if (e==end || e-end>=ACCESS_LINE || buf[end]!='{') continue;
            sqlite3_reset(stmt);
            if (sqlite3_bind_text(stmt,1,buf+end,(int)(e-end),SQLITE_TRANSIENT)) goto done;
            int rc=sqlite3_step(stmt);
            if (rc==SQLITE_DONE || rc==SQLITE_ERROR) continue;
            if (rc!=SQLITE_ROW) goto done;
            if (skip) { skip--; continue; }
            const unsigned char *json=sqlite3_column_text(stmt,0);
            if (!json) goto done;
            if (rows++) evbuffer_add(out,",",1);
            evbuffer_add(out,json,sqlite3_column_bytes(stmt,0));
        }
    }
    evbuffer_add(out,"]",1);
    result=200;
done:
    sqlite3_finalize(stmt);
    if (db) sqlite3_close(db);
    free(buf);
    return result;
}
