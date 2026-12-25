// Import complete snapshots, never fabricate per-request timestamps or client identities.
#include "db.h"
#include <math.h>
#include <ctype.h>

static sqlite3 *db;
static sqlite3_stmt *insert;
static bool sql(const char *q) { return sqlite3_exec(db,q,NULL,NULL,NULL)==SQLITE_OK; }
static bool scalar(const char *q, sqlite3_int64 *out) {
    sqlite3_stmt *s=NULL;
    bool ok=!sqlite3_prepare_v2(db,q,-1,&s,NULL) && sqlite3_step(s)==SQLITE_ROW;
    if(ok) *out=sqlite3_column_int64(s,0);
    sqlite3_finalize(s);
    return ok;
}
void history_close(void) {
    sqlite3_finalize(insert);
    if(db) sqlite3_close(db); // rolls back any incomplete transaction
}
#define FIELDS "source_id TEXT PRIMARY KEY,day TEXT NOT NULL,model TEXT NOT NULL,provider TEXT NOT NULL,last_seen TEXT NOT NULL,input INTEGER NOT NULL,output INTEGER NOT NULL,requests INTEGER NOT NULL,cost REAL NOT NULL,UNIQUE(day,model)"
#define TOTALS "count(*),sum(requests),sum(input),sum(output),sum(cost)"
bool history_begin(const char *path,bool write) {
    return ledger_open(path,write,&db) && sql("CREATE TEMP TABLE incoming(" FIELDS ")") &&
        !sqlite3_prepare_v2(db,"INSERT INTO incoming VALUES(?,?,?,?,?,?,?,?,?)",-1,&insert,NULL);
}
static bool valid_time(const char *day,const char *stamp) {
    size_t n=strlen(stamp);
    if(strlen(day)!=10 || n<20 || n>30 || strncmp(day,stamp,10) || stamp[n-1]!='Z')return false;
    if(n!=20 && (n<22 || stamp[19]!='.'))return false;
    for(size_t i=20;i+1<n;i++)if(!isdigit((unsigned char)stamp[i]))return false;
    struct tm t={0}; char check[32];
    char *tail=strptime(stamp,"%Y-%m-%dT%H:%M:%S",&t);
    if(tail!=stamp+19 || timegm(&t)<0)return false;
    return strftime(check,sizeof check,"%Y-%m-%dT%H:%M:%S",&t)==19 && !strncmp(check,stamp,19);
}
bool history_row(const char *id,const char *day,const char *model,const char *provider,const char *stamp,
                 int64_t input,int64_t output,int64_t requests,double cost) {
    if(!valid_time(day,stamp))return false;
    const char *text[]={id,day,model,provider,stamp};
    sqlite3_reset(insert);
    for(int i=0;i<5;i++)if(sqlite3_bind_text(insert,i+1,text[i],-1,SQLITE_TRANSIENT))return false;
    return !sqlite3_bind_int64(insert,6,input) && !sqlite3_bind_int64(insert,7,output) &&
           !sqlite3_bind_int64(insert,8,requests) && !sqlite3_bind_double(insert,9,cost) && sqlite3_step(insert)==SQLITE_DONE;
}
static const char schema[]=
    "CREATE TABLE IF NOT EXISTS usage_history(" FIELDS ");"
    "CREATE TABLE IF NOT EXISTS usage_imports(ts INTEGER,action TEXT,records INTEGER,requests INTEGER,input INTEGER,output INTEGER,cost REAL);"
    "CREATE INDEX IF NOT EXISTS usage_time ON usage(ts);"
    "CREATE VIEW IF NOT EXISTS usage_daily AS SELECT day,model,provider,'ExHub legacy' AS client,'exhub' AS source,"
    "requests,input,output,cost,NULL AS estimated,last_seen,rowid AS sequence FROM usage_history UNION ALL "
    "SELECT date(ts,'unixepoch'),model,provider,client,'native',1,input,output,cost_usd,estimated,strftime('%Y-%m-%dT%H:%M:%SZ',ts,'unixepoch'),rowid FROM usage;";
static bool matches(void) {
    sqlite3_int64 equal;
    return scalar("SELECT NOT EXISTS(SELECT * FROM incoming EXCEPT SELECT * FROM usage_history) "
                  "AND NOT EXISTS(SELECT * FROM usage_history EXCEPT SELECT * FROM incoming)",&equal) && equal;
}
static bool report(const char *action) {
    sqlite3_stmt *s=NULL;
    if(sqlite3_prepare_v2(db,"SELECT " TOTALS " FROM incoming",-1,&s,NULL))return false;
    bool ok=sqlite3_step(s)==SQLITE_ROW && sqlite3_column_int64(s,0)>0;
    if(ok)printf("{\"action\":\"%s\",\"records\":%lld,\"requests\":%lld,\"input\":%lld,\"output\":%lld,\"estimated_cost\":%.9f}\n",
        action,sqlite3_column_int64(s,0),sqlite3_column_int64(s,1),sqlite3_column_int64(s,2),sqlite3_column_int64(s,3),sqlite3_column_double(s,4));
    sqlite3_finalize(s);
    return ok;
}
bool history_finish(const char *action) {

    if(!strcmp(action,"verify"))return sql("BEGIN") && matches() && report(action);
    if(!strcmp(action,"rollback-exhub")) {
        bool ok=sql("BEGIN IMMEDIATE;INSERT INTO usage_imports SELECT unixepoch(),'rollback'," TOTALS " FROM usage_history;DELETE FROM usage_history;COMMIT");
        if(ok)puts("{\"action\":\"rollback\"}");
        return ok;
    }
    sqlite3_int64 valid;
    if(!scalar("SELECT count(*)>0 AND sum(input+output)>=0 AND sum(cost)<1e308 AND sum(requests)>0 FROM incoming",&valid) || !valid)return false;
    if(!strcmp(action,"dry-run"))return report(action);
    if(!sql("BEGIN IMMEDIATE") || !sql(schema))return false;
    if(!sql("CREATE TABLE IF NOT EXISTS usage_check(id INTEGER PRIMARY KEY,ts INTEGER);INSERT OR REPLACE INTO usage_check VALUES(1,unixepoch());"))return false;
    if(matches())return sql("COMMIT") && report("unchanged");
    // Refuse stale, partial or remapped snapshots. ExHub only adds to daily counters.
    if(!scalar("SELECT NOT EXISTS(SELECT 1 FROM usage_history h LEFT JOIN incoming i USING(source_id) WHERE i.day IS NULL "
               "OR i.day<>h.day OR i.model<>h.model OR i.provider<>h.provider OR i.cost<h.cost OR julianday(i.last_seen)<julianday(h.last_seen) OR i.requests<h.requests OR i.input<h.input OR i.output<h.output)",&valid) || !valid)return false;
    if(!sql("INSERT INTO usage_history SELECT * FROM incoming WHERE true ON CONFLICT(source_id) DO UPDATE SET "
            "input=excluded.input,output=excluded.output,requests=excluded.requests,cost=excluded.cost,last_seen=excluded.last_seen "
            "WHERE input!=excluded.input OR output!=excluded.output OR requests!=excluded.requests OR cost!=excluded.cost OR last_seen!=excluded.last_seen") || !matches())return false;
    return sql("INSERT INTO usage_imports SELECT unixepoch(),'import'," TOTALS " FROM incoming; COMMIT") && report("imported");
}
