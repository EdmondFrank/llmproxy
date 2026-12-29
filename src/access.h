#pragma once
#include <stdbool.h>
#include <stdint.h>
#include <stddef.h>

#define ACCESS_LINE 2048
#define ACCESS_SUFFIX ".access.jsonl"
#define ACCESS_BYTES (4u << 20)
#define ACCESS_ARCHIVES 4

// Only fixed labels and configuration-owned identities cross the writer boundary.
struct access_record {
    char id[33];
    char client[257], provider[257], model[257], endpoint[16], reason[48];
    uint64_t start_ms, first_ms, duration_ms;
    uint64_t upstream_bytes, downstream_bytes, last_upstream_ms;
    bool terminal_seen;
    const char *timeout_reason;
    int64_t ts, input, output;
    double cost;
    unsigned status, upstream;
    bool streaming, measured, estimated, first, limited;
    const char *outcome;
};

bool access_open(const char *ledger);
void access_close(void);
void access_begin(struct access_record *record);
void access_submit(const struct access_record *record);
uint64_t access_dropped(void);
