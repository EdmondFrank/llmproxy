const std = @import("std");
const config = @import("config.zig");
const gateway = @import("gateway.zig");
const control = @import("control.zig");
const Str = []const u8;
const eq = config.eq;
extern fn admin_open(path: [*:0]const u8) c_int;
extern fn admin_close() void;
extern fn admin_poll() ?[*:0]const u8;
extern fn admin_reply(status: c_int, content: [*:0]const u8, data: [*]const u8, len: usize) void;
extern fn config_write() void;
extern fn config_release() void;
extern fn need_reload() bool;
extern fn need_drain() bool;
extern fn begin_drain() void;
extern fn connections() c_uint;
extern fn cache_now() u64;
const Arena = std.heap.ArenaAllocator;
var current: ?Arena = null;
var deadline: ?u64 = null;

pub fn init() !void {
    control.init();
    if (gateway.snapshot) |c| if (c.admin_socket) |path| {
        if (admin_open(path.ptr) != 0) return error.AdminSocket;
    };
}
pub fn deinit() void {
    admin_close();
    control.deinit();
    if (current) |*arena| arena.deinit();
}
fn compatible(old: config.Config, new: config.Config) bool {
    if (!eq(old.socket, new.socket) or old.port != new.port or !eq(old.usage_db orelse "", new.usage_db orelse "") or !eq(old.admin_socket orelse "", new.admin_socket orelse "")) return false;
    if (old.access_log != new.access_log or old.dashboard_port != new.dashboard_port or old.dashboard_wireguard != new.dashboard_wireguard) return false;
    if (old.wg_address != new.wg_address or !eq(old.wg_service, new.wg_service)) return false;
    // Stable identities protect quotas, in-flight callbacks and reasoning namespaces.
    if (old.data.providers.len != new.data.providers.len or old.data.clients.len != new.data.clients.len) return false;
    for (old.data.providers, new.data.providers) |a, b| if (!eq(a.name, b.name) or !eq(a.base_url, b.base_url) or a.protocol != b.protocol) return false;
    for (old.data.clients, new.data.clients) |a, b| if (!eq(a.name, b.name)) return false;
    return true;
}
fn replace(io: std.Io, validate: bool) !void {
    const old = gateway.snapshot orelse return error.Sidecar;
    var candidate = Arena.init(std.heap.c_allocator);
    errdefer candidate.deinit();
    const next = try config.load(candidate.allocator(), io, old.source, true);
    if (!compatible(old, next)) return error.RestartRequired;
    if (validate) {
        candidate.deinit();
        return;
    }
    // Workers hold this read lock only during prepare(). curl copies headers and
    // URL, and exchanges and control tickets own all metadata needed after that.
    config_write();
    const previous = current;
    current = candidate;
    gateway.snapshot = next;
    control.reload(true);
    config_release();
    if (previous) |arena| arena.deinit();
}
fn reply(status: c_int, data: Str) void {
    admin_reply(status, "application/json", data.ptr, data.len);
}
fn matches(line: Str, comptime route: Str) bool {
    return eq(line, route ++ " HTTP/1.1") or eq(line, route ++ " HTTP/1.0");
}
fn drain() void {
    if (deadline != null) return;
    begin_drain();
    deadline = cache_now() + if (gateway.snapshot) |c| @as(u64, c.drain_timeout_ms) else 1000;
}
fn handle(io: std.Io, line: Str) void {
    const ok = "{\"ok\":true}\n";
    if (matches(line, "GET /health")) return reply(200, ok);
    if (matches(line, "GET /ready")) return if (deadline == null) reply(200, ok) else reply(503, "{\"draining\":true}");
    if (matches(line, "POST /admin/drain")) {
        drain();
        return reply(200, ok);
    }
    const validate = matches(line, "POST /admin/config/validate");
    if (validate or matches(line, "POST /admin/config/reload") or matches(line, "POST /admin/credentials/reload")) {
        if (deadline != null) return reply(409, "{\"draining\":true}");
        replace(io, validate) catch |err| {
            if (!validate) control.reload(false);
            if (err == error.RestartRequired) return reply(409, "{\"error\":\"restart_required\"}");
            return reply(400, "{\"error\":\"invalid_config\"}");
        };
        return reply(200, ok);
    }
    const metrics = matches(line, "GET /metrics");
    if (metrics or matches(line, "GET /admin/status") or matches(line, "GET /admin/usage") or matches(line, "GET /admin/providers")) {
        var arena = Arena.init(std.heap.c_allocator);
        defer arena.deinit();
        const data = control.report(arena.allocator(), gateway.snapshot.?, metrics, deadline != null) catch return reply(500, "{}");
        return admin_reply(200, if (metrics) "text/plain; version=0.0.4" else "application/json", data.ptr, data.len);
    }
    reply(404, "{}");
}
pub fn tick(io: std.Io) bool {
    if (need_drain()) drain();
    if (need_reload() and deadline == null) replace(io, false) catch |err| {
        control.reload(false);
        std.debug.print("reload rejected: {s}\n", .{@errorName(err)});
    };
    if (admin_poll()) |line| handle(io, std.mem.span(line));
    if (deadline) |end| return connections() == 0 or cache_now() >= end;
    return false;
}
