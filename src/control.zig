//! Admission and passive health, synchronized only for selection and completion.
const std = @import("std");
const cfg = @import("config.zig");
const routing = @import("routing.zig");
const eq = cfg.eq;
const Str = []const u8;
const heap = std.heap.c_allocator;
extern fn control_lock() void;
extern fn control_unlock() void;
extern fn attach_ticket(ctx: *anyopaque, t: *Ticket) void;
extern fn cache_now() u64;
extern fn wall_clock() i64;
extern fn access_dropped() u64;
extern fn busy_count(i: usize) c_uint;

extern fn process_resident_bytes() u64;
extern fn usage_cache_bytes() c_uint;
extern fn dashboard_reader_cache_bytes() c_uint;
extern fn dashboard_scratch_bytes() usize;
extern fn dashboard_query_stats(count: *u64, failed: *u64, nanos: *u64) void;

fn dashboardMetrics(buf: *std.ArrayList(u8), a: std.mem.Allocator) !void {
    var count: u64 = undefined;
    var failed: u64 = undefined;
    var nanos: u64 = undefined;
    dashboard_query_stats(&count, &failed, &nanos);
    const rss = process_resident_bytes();
    if (rss != 0) try buf.print(a, "llmproxy_process_resident_bytes {d}\n", .{rss});
    try buf.print(a, "llmproxy_usage_db_cache_bytes {d}\n", .{usage_cache_bytes()});
    try buf.print(a, "llmproxy_dashboard_reader_cache_bytes {d}\n", .{dashboard_reader_cache_bytes()});
    try buf.print(a, "llmproxy_dashboard_scratch_bytes {d}\n", .{dashboard_scratch_bytes()});
    try buf.print(a, "llmproxy_dashboard_queries_total {d}\nllmproxy_dashboard_query_errors_total {d}\n", .{ count, failed });
    try buf.print(a, "llmproxy_dashboard_query_duration_seconds_sum {d}.{d:0>9}\nllmproxy_dashboard_query_duration_seconds_count {d}\n", .{ nanos / std.time.ns_per_s, nanos % std.time.ns_per_s, count });
}

const WorkerStats = extern struct {
    starts: u64,
    exits: u64,
    unexpected: u64,
    discarded: u64,
    perform_errors: u64,
    poll_errors: u64,
    fd_rejections: u64,
    active: [4]c_uint,
    fd_limited: bool,
};
extern fn worker_snapshot(out: *WorkerStats) void;

fn workerMetrics(buf: *std.ArrayList(u8), a: std.mem.Allocator) !void {
    var w: WorkerStats = undefined;
    worker_snapshot(&w);
    try buf.print(a, "llmproxy_worker_starts_total {d}\nllmproxy_worker_exits_total {d}\n", .{ w.starts, w.exits });
    try buf.print(a, "llmproxy_worker_unexpected_exits_total {d}\nllmproxy_worker_discarded_connections_total {d}\n", .{ w.unexpected, w.discarded });
    try buf.print(a, "llmproxy_curl_multi_perform_errors_total {d}\nllmproxy_curl_multi_poll_errors_total {d}\n", .{ w.perform_errors, w.poll_errors });
    try buf.print(a, "llmproxy_curl_fd_limited {d}\nllmproxy_curl_fd_rejections_total {d}\n", .{ @intFromBool(w.fd_limited), w.fd_rejections });
    for (w.active, 0..) |count, i| try buf.print(a, "llmproxy_worker_active_connections{{worker=\"io{d}\"}} {d}\n", .{ i, count });
}

const Health = struct {
    failures: u32 = 0,
    until: u64 = 0,
    probe: bool = false,
    epoch: u64 = 0,
    latency_ms: u64 = 0,
    requests: u64 = 0,
    errors: u64 = 0,
};
const Counter = struct {
    minute: i64 = 0,
    day: i64 = 0,
    rpm: u64 = 0,
    requests: u64 = 0,
    tokens: u64 = 0,
    cost: f64 = 0,
    denied: u64 = 0,
    fn advance(self: *Counter) void {
        const now = wall_clock();
        const minute = @divFloor(now, 60);
        const day = @divFloor(now, 86400);
        if (minute > self.minute) {
            self.minute = minute;
            self.rpm = 0;
        }
        if (day > self.day) {
            self.day = day;
            self.requests = 0;
            self.tokens = 0;
            self.cost = 0;
        }
    }
};
var health: [1024]Health = @splat(.{});
var counters: [1024]Counter = @splat(.{});
var cooldowns: std.AutoHashMapUnmanaged([32]u8, u64) = .empty;
var random = std.Random.DefaultPrng.init(0);
var rejected: u64 = 0;
var failed_reload: u64 = 0;
var generation: u64 = 1;
var usage_count: u64 = 0;
var usage_tokens: u64 = 0;
var usage_cost: f64 = 0;
const Ticket = struct {
    provider: usize,
    client: usize,
    start: u64,
    epoch: u64,
    breaker: cfg.Breaker,
    probe: bool,
    secret: ?[32]u8 = null,
    cooldown: u32 = 0,
    day: i64,
    minute: i64,
    reserved: u64,
    cost: f64,
    charged: bool = false,
};
pub fn init() void {
    random = std.Random.DefaultPrng.init(cache_now());
}
pub fn deinit() void {
    cooldowns.deinit(heap);
}
pub fn reload(success: bool) void {
    control_lock();
    defer control_unlock();
    if (success) {
        generation += 1;
        // Drop expired fingerprints, including secrets absent from the next snapshot.
        const now = cache_now();
        var it = cooldowns.iterator();
        while (it.next()) |entry| if (entry.value_ptr.* <= now) {
            _ = cooldowns.remove(entry.key_ptr.*);
        };
    } else failed_reload += 1;
}
fn fingerprint(key: Str) [32]u8 {
    var buf: [32]u8 = undefined;
    std.crypto.hash.sha2.Sha256.hash(key, &buf, .{});
    return buf;
}
fn available(config: cfg.Config, idx: usize, k: usize, now: u64) bool {
    if (cooldowns.count() == 0) return true;
    const hash = fingerprint(config.runtime[idx].keys[k]);
    if (cooldowns.get(hash)) |until| {
        if (now < until) return false;
        _ = cooldowns.remove(hash);
    }
    return true;
}
fn pick(config: cfg.Config, idx: usize, tokens: u32, now: u64) ?usize {
    const pool = config.data.credential_pools[idx];
    const first = config.choose(idx, tokens, false);
    const offset = if (pool.strategy == .round_robin) config.runtime[idx].cursor.load(.monotonic) % pool.credentials.len else first;
    if (available(config, idx, offset, now)) return offset;
    var best: ?usize = null;
    var cost = std.math.inf(f64);
    for (0..pool.credentials.len) |i| {
        const k = if (pool.strategy == .round_robin) (offset + i) % pool.credentials.len else i;
        if (!available(config, idx, k, now)) continue;
        if (pool.strategy != .minimum_cost) return k;
        const entry = pool.credentials[k];
        const price = if (entry.billing == .token) entry.weight * @as(f64, @floatFromInt(tokens)) else entry.weight;
        if (price < cost or (price == cost and entry.billing == .request)) {
            cost = price;
            best = k;
        }
    }
    return best;
}
fn routeMatches(route: cfg.Route, client: cfg.Client, base: Str, ep: cfg.Endpoint, tokens: u32) bool {
    if (route.client) |name| if (!eq(client.name, name)) return false;
    if (route.endpoint) |target| if (target != ep) return false;
    return tokens >= route.min_tokens and cfg.match(route.model, base);
}

// A higher-priority rule is an isolation boundary. Failover is limited to
// equal-priority routes explicitly enrolled in the same balancing group.
pub fn select(config: cfg.Config, client: cfg.Client, requested: Str, ep: cfg.Endpoint, tokens: u32) !routing.Decision {
    var decision = try routing.decide(config, client, requested, ep, tokens, false);
    const primary = for (config.data.routes) |r| {
        if (eq(r.name, decision.route)) break r;
    } else unreachable;
    control_lock();
    defer control_unlock();
    const now = cache_now();
    var total: u64 = 0;
    var lowest: u64 = std.math.maxInt(u64);
    for (config.data.routes) |rule| {
        if (!eq(rule.requested_model orelse "", primary.requested_model orelse "")) continue;
        if (rule.priority != primary.priority or rule.strategy != primary.strategy) continue;
        if (primary.strategy == .priority and !eq(primary.name, rule.name)) continue;
        if (!eq(primary.client orelse "", rule.client orelse "") or primary.endpoint != rule.endpoint or !eq(primary.model, rule.model) or primary.min_tokens != rule.min_tokens) continue;
        if (!routeMatches(rule, client, decision.model.base, ep, tokens)) continue;
        const idx = for (config.data.providers, 0..) |p, i| {
            if (eq(p.name, rule.provider)) break i;
        } else unreachable;
        const provider = config.data.providers[idx];
        const h = &health[idx];
        if (!provider.supports(ep) or !cfg.allows(provider.models, decision.model.base)) continue;
        if (h.until > now or h.probe or busy_count(idx) >= provider.transport.max_connections) continue;
        const pool = if (provider.pool) |name| config.poolIndex(name) else null;
        const key = if (pool) |index| pick(config, index, tokens, now) orelse continue else null;
        total += rule.weight;
        if (primary.strategy == .weighted and random.random().uintLessThan(u64, total) >= rule.weight) continue;
        if (primary.strategy == .latency) {
            const score = h.latency_ms + busy_count(idx);
            if (score >= lowest) continue;
            lowest = score;
        }
        decision.provider = provider;
        decision.route = rule.name;
        decision.pool = pool;
        decision.key = key;
    }
    if (total == 0) {
        rejected += 1;
        return error.Overloaded;
    }
    return decision;
}

pub fn admit(ctx: *anyopaque, config: cfg.Config, client: cfg.Client, d: *routing.Decision, idx: usize, input: u32, max_output: u64) !void {
    const ci = for (config.data.clients, 0..) |c, i| {
        if (eq(c.name, client.name)) break i;
    } else unreachable;
    const limits = client.limits;
    const reserved = @as(u64, input) + max_output;
    const price = d.provider.pricing;
    const amount = if (price) |p| (@as(f64, @floatFromInt(input)) * p.input_per_million + @as(f64, @floatFromInt(max_output)) * p.output_per_million) / 1e6 else 0;
    const ticket = try heap.create(Ticket);
    errdefer heap.destroy(ticket);
    control_lock();
    defer control_unlock();
    const h = &health[idx];
    const now = cache_now();
    const c = &counters[ci];
    c.advance();
    if (h.until > now or h.probe) {
        rejected += 1;
        return error.Overloaded;
    }
    if ((limits.requests_per_minute > 0 and c.rpm >= limits.requests_per_minute) or
        (limits.requests_per_day > 0 and c.requests >= limits.requests_per_day) or
        (limits.tokens_per_day > 0 and c.tokens + reserved > limits.tokens_per_day) or
        (limits.budget_usd_per_day > 0 and (price == null or c.cost + amount > limits.budget_usd_per_day)))
    {
        c.denied += 1;
        return error.Quota;
    }
    ticket.* = .{ .provider = idx, .client = ci, .start = now, .epoch = h.epoch, .breaker = d.provider.breaker, .probe = h.until != 0, .day = c.day, .minute = c.minute, .reserved = reserved, .cost = amount };
    if (d.pool) |pool| {
        const k = pick(config, pool, input, now) orelse return error.Overloaded;
        d.key = k;
        if (config.data.credential_pools[pool].strategy == .round_robin) config.runtime[pool].cursor.store(k + 1, .monotonic);
        ticket.cooldown = config.data.credential_pools[pool].cooldown_ms;
        ticket.secret = fingerprint(config.runtime[pool].keys[k]);
    }
    h.probe = ticket.probe;
    c.rpm += 1;
    c.requests += 1;
    c.tokens += reserved;
    c.cost += amount;
    attach_ticket(ctx, ticket);
}
export fn control_usage(t: *Ticket, input: i64, output: i64, amount: f64) void {
    control_lock();
    defer control_unlock();
    const c = &counters[t.client];
    const total: u64 = @intCast(input + output);
    if (c.day == t.day) {
        c.tokens = (c.tokens -| t.reserved) + total;
        c.cost = @max(0, c.cost - t.cost) + @max(amount, 0);
    }
    usage_count += 1;
    usage_tokens += total;
    usage_cost += @max(amount, 0);
    t.charged = true;
}
export fn control_finish(t: *Ticket, dispatched: bool, completed: bool, status: c_uint, transport_error: bool) void {
    defer heap.destroy(t);
    control_lock();
    defer control_unlock();
    const now = cache_now();
    const h = &health[t.provider];
    const c = &counters[t.client];
    if (!dispatched or (status >= 400 and !t.charged)) {
        if (c.day == t.day) {
            c.tokens -|= t.reserved;
            c.cost = @max(0, c.cost - t.cost);
            if (!dispatched) c.requests -|= 1;
        }
        if (!dispatched and c.minute == t.minute) c.rpm -|= 1;
    }
    if (t.probe) h.probe = false;
    if (!dispatched) return;
    h.requests += 1;
    if (!completed) return;
    if (status == 401 or status == 403 or status == 429) if (t.secret) |hash| {
        if (cooldowns.count() < 65536) cooldowns.put(heap, hash, now + t.cooldown) catch {};
    };
    if (status >= 400 or transport_error) h.errors += 1;
    if (h.epoch != t.epoch) return;
    if (transport_error or status >= 500) {
        h.failures +|= 1;
        if (h.failures >= t.breaker.failures or t.probe) {
            h.until = now + t.breaker.cooldown_ms;
            h.epoch += 1;
        }
    } else {
        h.failures = 0;
        h.until = 0;
        if (status < 400) {
            const ms = @max(1, now - t.start);
            h.latency_ms = if (h.latency_ms == 0) ms else (h.latency_ms * 7 + ms) / 8;
        }
    }
}

pub fn report(a: std.mem.Allocator, config: cfg.Config, metrics: bool, draining: bool) !Str {
    var buf: std.ArrayList(u8) = .empty;
    if (metrics) try dashboardMetrics(&buf, a);
    control_lock();
    defer control_unlock();
    const now = cache_now();
    if (metrics) {
        try workerMetrics(&buf, a);
        try @import("event_scratch.zig").report(&buf, a);
        try buf.print(a, "llmproxy_access_log_dropped_total {d}\n", .{access_dropped()});
        try buf.print(a, "llmproxy_draining {d}\n", .{@intFromBool(draining)});
        try buf.print(a, "llmproxy_generation {d}\nllmproxy_reload_failures_total {d}\nllmproxy_rejected_total {d}\nllmproxy_completed_total {d}\nllmproxy_tokens_total {d}\nllmproxy_cost_usd_total {d}\n", .{ generation, failed_reload, rejected, usage_count, usage_tokens, usage_cost });
        for (config.data.providers, 0..) |provider, i| {
            const h = health[i];
            inline for (.{ "requests_total", "errors_total", "active", "circuit_open", "latency_ms" }, .{ h.requests, h.errors, busy_count(i), @intFromBool(h.until > now), h.latency_ms }) |metric, v| try buf.print(a, "llmproxy_{s}{{provider=\"{s}\"}} {d}\n", .{ metric, provider.name, v });
        }
        for (config.data.clients, 0..) |client, i| try buf.print(a, "llmproxy_quota_rejected_total{{client=\"{s}\"}} {d}\n", .{ client.name, counters[i].denied });
    } else {
        try buf.print(a, "{{\"generation\":{d},\"reload_failures\":{d},\"draining\":{},\"providers\":[", .{ generation, failed_reload, draining });
        for (config.data.providers, 0..) |provider, i| {
            const h = health[i];
            const state: Str = if (h.until > now) "open" else if (h.until != 0) "half_open" else "closed";
            if (i != 0) try buf.append(a, ',');
            try buf.print(a, "{{\"name\":\"{s}\",\"breaker\":\"{s}\",\"active\":{d},\"latency_ms\":{d},\"errors\":{d}}}", .{ provider.name, state, busy_count(i), h.latency_ms, h.errors });
        }
        try buf.appendSlice(a, "],\"clients\":[");
        for (config.data.clients, 0..) |client, i| {
            const c = &counters[i];
            c.advance();
            if (i != 0) try buf.append(a, ',');
            try buf.print(a, "{{\"name\":\"{s}\",\"requests\":{d},\"tokens\":{d},\"cost_usd\":{d},\"denied\":{d}}}", .{ client.name, c.requests, c.tokens, c.cost, c.denied });
        }
        try buf.appendSlice(a, "]}");
    }
    return buf.items;
}
