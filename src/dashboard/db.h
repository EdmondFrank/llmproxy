#pragma once
#include <sqlite3.h>
#include <stdbool.h>
#include <sys/stat.h>
#include <limits.h>
#include <unistd.h>
#include <string.h>
#include <stdlib.h>
#include <stdio.h>
#include <time.h>

extern bool private_path(const char *);
extern bool canonical_path(const char *,char *);
static inline bool ledger_open(const char *path, bool write, sqlite3 **db) {
    char real[PATH_MAX];
    umask(0077);
    if (!private_path(path) || !canonical_path(path,real)) return false;
    int flags = write ? SQLITE_OPEN_READWRITE : SQLITE_OPEN_READONLY;
    if (sqlite3_open_v2(real,db,flags|SQLITE_OPEN_NOFOLLOW,NULL)) return false;
    sqlite3_busy_timeout(*db,1500);
    return sqlite3_exec(*db,"PRAGMA trusted_schema=OFF; PRAGMA temp_store=MEMORY; SELECT ts,client,provider,model,input,output,estimated,cost_usd FROM usage LIMIT 0",NULL,NULL,NULL)==SQLITE_OK;
}
