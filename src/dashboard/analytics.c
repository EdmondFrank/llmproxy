#include "db.h"
#include <event2/buffer.h>
#include <event2/http.h>
#include <event2/keyvalq_struct.h>
#include <errno.h>
#include <stdatomic.h>

#define FILTER " FROM usage_daily WHERE day BETWEEN ?1 AND ?2 AND (?3='' OR source=?3) AND (?4='' OR model=?4) AND (?5='' OR provider=?5) AND (?6='' OR client=?6)"
#define STATS "'requests',sum(requests),'input',sum(input),'output',sum(output),'tokens',sum(input)+sum(output),'cost',sum(cost),'priced',sum(CASE WHEN cost IS NOT NULL THEN requests ELSE 0 END),'estimated',sum(estimated),'legacy',sum(CASE WHEN source='exhub' THEN requests ELSE 0 END),'models',count(DISTINCT model),'clients',count(DISTINCT CASE WHEN source='native' THEN client END)"
#define COLUMNS "day,source,client,provider,model,requests,input,output,cost,estimated,last_seen"
#define RECORD "json_object('day',day,'source',source,'client',client,'provider',provider,'model',model,'requests',requests,'input',input,'output',output,'cost',cost,'estimated',estimated,'last_seen',last_seen)"
static const char *arg(struct evkeyvalq *args,const char *name,const char *def) {
    const char *p=args?evhttp_find_header(args,name):NULL;
    return p && *p?p:def;
}
static int progress(void *ptr) { return --*(int *)ptr<=0; }
static bool csv_row(struct evbuffer *b,sqlite3_stmt *s) {
    for(int i=0;i<sqlite3_column_count(s);i++) {
        if(i)evbuffer_add(b,",",1);
        const char *v=(const char *)sqlite3_column_text(s,i);
        if(!v)continue;
        if(sqlite3_column_type(s,i)!=SQLITE_TEXT){evbuffer_add(b,v,strlen(v));continue;}
        evbuffer_add(b,"\"",1);
        const char *start=v+strspn(v," \r\n\t");
        if(*start && strchr("=+-@",*start))evbuffer_add(b,"'",1);
        for(;*v;v++){ if(*v=='"')evbuffer_add(b,v,1); evbuffer_add(b,v,1); }
        evbuffer_add(b,"\"",1);
    }
    return !evbuffer_add(b,"\r\n",2);
}
// Only hard-coded SQL fragments enter the statement; all filter values are bound.
// HTTP analytics runs serially on the dashboard event thread. Only the
// sampled cache size crosses threads. CLI exports own a separate connection.
static sqlite3 *reader;
static struct stat identity;
static atomic_uint reader_cache;

unsigned dashboard_reader_cache_bytes(void) { return atomic_load(&reader_cache); }

void dashboard_reader_close(void) {
    if (reader) sqlite3_close(reader);
    reader=NULL;
    atomic_store(&reader_cache,0);
}

static bool ledger_identity(const char *path,struct stat *st) {
    return private_path(path) && !lstat(path,st) && S_ISREG(st->st_mode) &&
        st->st_uid==geteuid() && !(st->st_mode&077) && st->st_nlink==1;
}

static bool same_ledger(const char *path) {
    struct stat st;
    const char *file=sqlite3_db_filename(reader,"main");
    char resolved[PATH_MAX];
    return file && ledger_identity(path,&st) && st.st_dev==identity.st_dev &&
        st.st_ino==identity.st_ino && canonical_path(path,resolved) && !strcmp(file,resolved);
}

static sqlite3 *acquire_reader(const char *path) {
    if (reader && !same_ledger(path)) dashboard_reader_close();
    if (reader) return reader;
    if (!ledger_identity(path,&identity) || !ledger_open(path,false,&reader) ||
        sqlite3_db_readonly(reader,"main")!=1 || !same_ledger(path) ||
        sqlite3_exec(reader,"PRAGMA query_only=ON; PRAGMA cache_size=-1024",NULL,NULL,NULL)!=SQLITE_OK) {
        dashboard_reader_close();
        return NULL;
    }
    return reader;
}

static bool release_reader(const char *path,bool success) {
    // Never retain the callback's stack budget, statement, or WAL snapshot.
    sqlite3_progress_handler(reader,0,NULL,NULL);
    int moved=0;
    int rc=sqlite3_file_control(reader,"main",SQLITE_FCNTL_HAS_MOVED,&moved);
    bool valid=success && !moved && (rc==SQLITE_OK || rc==SQLITE_NOTFOUND) &&
        same_ledger(path) && sqlite3_get_autocommit(reader) &&
        sqlite3_txn_state(reader,"main")==SQLITE_TXN_NONE;
    if (!valid || rc==SQLITE_NOTFOUND) {
        // A VFS without a move check can serve this request, but cannot cache.
        dashboard_reader_close();
    } else {
        int used,high;
        if (sqlite3_db_status(reader,SQLITE_DBSTATUS_CACHE_USED,&used,&high,0)==SQLITE_OK)
            atomic_store(&reader_cache,(unsigned)used);
    }
    return valid;
}

int analytics(const char *dbpath,const char *route,struct evkeyvalq *params,struct evbuffer *b,bool cli) {
    const char *fields[]={"start","end","source","model","provider","client"};
    const char *values[6];
    for(int i=0;i<6;i++) {
        values[i]=arg(params,fields[i],i==0?"0001-01-01":i==1?"9999-12-31":"");
        if(strlen(values[i])>256)return 400;
        if(i<2 && (strlen(values[i])!=10 || strspn(values[i],"0123456789-")!=10 || values[i][4]!='-' || values[i][7]!='-'))return 400;
    }
    for(int i=0;i<2;i++) {
        struct tm t={0};char buf[16];
        if(strptime(values[i],"%Y-%m-%d",&t)!=values[i]+10)return 400;
        timegm(&t);
        if(strftime(buf,sizeof buf,"%Y-%m-%d",&t)!=10 || strcmp(buf,values[i]))return 400;
    }
    if(*values[2] && strcmp(values[2],"exhub") && strcmp(values[2],"native"))return 400;
    if(strcmp(values[0],values[1])>0)return 400;
    const char *group=NULL,*order=" ORDER BY sum(input)+sum(output) DESC";
    bool csv=!strcmp(route,"export") && !strcmp(arg(params,"format","json"),"csv");
    bool exporting=!strcmp(route,"export");
    if(exporting && !csv && strcmp(arg(params,"format","json"),"json"))return 400;
    char query[3072], ordered[128];
    if(!strcmp(route,"summary") || !strcmp(route,"costs")) {
        snprintf(query,sizeof query,"SELECT json_object(" STATS ",'first',min(day),'last',max(day))" FILTER);
    }else if(!strcmp(route,"trends") || !strcmp(route,"heatmap")) {
        const char *unit=arg(params,"unit","day");
        if(!strcmp(unit,"day"))group="day";
        else if(!strcmp(unit,"week"))group="date(day,'-6 days','weekday 1')";
        else if(!strcmp(unit,"month"))group="substr(day,1,7)";
        else return 400;
        snprintf(ordered,sizeof ordered," ORDER BY %s",group);order=ordered;
    }else if(!strcmp(route,"models"))group="model";
    else if(!strcmp(route,"providers"))group="provider";
    else if(!strcmp(route,"clients"))group="client";
    else if(!strcmp(route,"migration")) {
        snprintf(query,sizeof query,"SELECT json_object('checked',(SELECT ts FROM usage_check WHERE id=1),'ts',ts,'action',action,'records',records,'requests',requests,'input',input,'output',output,'cost',cost) FROM usage_imports ORDER BY rowid DESC LIMIT 20");
    }else if(!strcmp(route,"requests") || exporting) {
        const char *offset=arg(params,"offset","0");
        if(strlen(offset)>7 || strspn(offset,"0123456789")!=strlen(offset))return 400;
        snprintf(query,sizeof query,"SELECT %s" FILTER "%s ORDER BY last_seen DESC,model,source,sequence DESC %s",csv?COLUMNS:RECORD,
                 exporting?"":" AND source='native'",exporting?"":"LIMIT 50 OFFSET ?7");
    }else return 404;
    if(group)snprintf(query,sizeof query,"SELECT json_object('label',%s," STATS ")" FILTER " GROUP BY %s%s LIMIT 4001",group,group,order);
    sqlite3 *db=NULL; sqlite3_stmt *s=NULL; int status=503;
    if(cli) {
        if(!ledger_open(dbpath,false,&db))goto done;
    } else {
        db=acquire_reader(dbpath);
        if(!db)goto done;
    }
    int budget=cli?1000000:12000;
    sqlite3_progress_handler(db,1000,progress,&budget);
    if(sqlite3_prepare_v2(db,query,-1,&s,NULL))goto done;
    if(sqlite3_bind_parameter_count(s)>=6)for(int i=0;i<6;i++)if(sqlite3_bind_text(s,i+1,values[i],-1,SQLITE_STATIC))goto done;
    if(sqlite3_bind_parameter_count(s)==7)sqlite3_bind_int(s,7,atoi(arg(params,"offset","0")));
    if(csv)evbuffer_add_printf(b,COLUMNS "\r\n");else evbuffer_add(b,"[",1);
    int rc;size_t count=0;
    while((rc=sqlite3_step(s))==SQLITE_ROW) {
        if(!cli && ((group && count>=4000) || count>=50000 || evbuffer_get_length(b)>12*1024*1024)){status=413;goto done;}
        if(csv){if(!csv_row(b,s))goto done;}
        else {
            if(count)evbuffer_add(b,",",1);
            const unsigned char *v=sqlite3_column_text(s,0);
            if(!v || evbuffer_add(b,v,sqlite3_column_bytes(s,0)))goto done;
        }
        count++;
        if(cli && evbuffer_get_length(b)>65536 && evbuffer_write(b,STDOUT_FILENO)<0)goto done;
    }
    if(rc!=SQLITE_DONE)goto done;
    if(!csv)evbuffer_add(b,"]\n",2);
    status=200;
done:
    if(sqlite3_finalize(s)!=SQLITE_OK && status==200)status=503;
    if(db) {
        if(cli)sqlite3_close(db);
        else if(!release_reader(dbpath,status==200) && status==200)status=503;
    }
    if(status!=200)evbuffer_drain(b,evbuffer_get_length(b));
    return status;
}
bool dashboard_export(const char *db,bool csv) {
    struct evbuffer *b=evbuffer_new();if(!b)return false;
    struct evkeyvalq args;evhttp_parse_query_str(csv?"format=csv":"format=json",&args);
    bool ok=analytics(db,"export",&args,b,true)==200;
    while(ok && evbuffer_get_length(b))if(evbuffer_write(b,STDOUT_FILENO)<=0)ok=false;
    evhttp_clear_headers(&args);evbuffer_free(b);return ok;
}
