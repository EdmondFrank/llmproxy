//! Dashboard lifecycle and standalone usage commands.
const std = @import("std");
const cfg = @import("config.zig");
const eq = cfg.eq;
const Str = []const u8;
const Z = [*:0]const u8;
extern fn history_begin(path: Z, write: bool) bool;
extern fn history_row(id: Z, day: Z, model: Z, provider: Z, stamp: Z, input: i64, output: i64, count: i64, cost: f64) bool;
extern fn history_finish(action: Z) bool;
extern fn history_close() void;
extern fn dashboard_serve(db: Z, logs: bool, admin: ?Z, port: u16, service: Z, ip: u32, html: Z, css: Z, js: Z, embedded: bool) bool;
pub extern fn dashboard_stop() void;

pub fn startEmbedded(c: cfg.Config) !void {
    try serveHttp(c, c.dashboard_port.?, c.dashboard_wireguard, true);
}

fn serveHttp(c: cfg.Config, listen: u16, vpn: bool, embedded: bool) !void {
    if (!dashboard_serve(c.usage_db.?.ptr, c.access_log, if (c.admin_socket) |s| s.ptr else null, listen, c.wg_service.ptr, if (vpn) c.wg_address else 0, @embedFile("dashboard/index.html"), @embedFile("dashboard/style.css"), @embedFile("dashboard/app.js"), embedded)) return error.DashboardUnavailable;
}

extern fn dashboard_export(db: Z, csv: bool) bool;
const Row = struct {
    id: Str,
    date: Str,
    timestamp: Str,
    model: Str,
    provider: Str,
    input_tokens: i64,
    output_tokens: i64,
    total_tokens: i64,
    request_count: i64,
    estimated_cost: f64,
};
fn field(a: std.mem.Allocator, text: Str) !Z {
    if (text.len == 0 or text.len > 256 or !std.unicode.utf8ValidateSlice(text)) return error.InvalidLabel;
    for (text) |ch| if (ch < 32 or ch == 127) return error.InvalidLabel;
    return (try a.dupeSentinel(u8, text, 0)).ptr;
}
fn stage(raw: Str) !void {
    var lines = std.mem.splitScalar(u8, raw, '\n');
    while (lines.next()) |line| {
        if (line.len == 0 and lines.peek() == null) break;
        if (line.len == 0 or line.len > 16384) return error.InvalidHistoryLine;
        var arena = std.heap.ArenaAllocator.init(std.heap.c_allocator);
        defer arena.deinit();
        const a = arena.allocator();
        const v = try std.json.parseFromSliceLeaky(std.json.Value, a, line, .{});
        if (v != .object) return error.InvalidHistoryLine;
        for ([_]Str{ "input_tokens", "output_tokens", "total_tokens", "request_count", "estimated_cost" }) |key| {
            const value = v.object.get(key) orelse return error.MissingCounter;
            if (value != .integer and !(eq(key, "estimated_cost") and value == .float)) return error.InvalidCounter;
        }
        const r = try std.json.parseFromSliceLeaky(Row, a, line, .{});
        if (r.input_tokens < 0 or r.output_tokens < 0 or r.request_count < 1 or r.total_tokens != try std.math.add(i64, r.input_tokens, r.output_tokens) or !std.math.isFinite(r.estimated_cost) or r.estimated_cost < 0 or r.estimated_cost > 1e12) return error.InvalidCounter;
        if (!history_row(try field(a, r.id), try field(a, r.date), try field(a, r.model), try field(a, r.provider), try field(a, r.timestamp), r.input_tokens, r.output_tokens, r.request_count, r.estimated_cost)) return error.InvalidOrDuplicateHistory;
    }
}
pub fn run(a: std.mem.Allocator, io: std.Io, args: []const [:0]const u8) !void {
    const serve = eq(args[0], "dashboard");
    const action = if (serve) args[0] else args[1];
    const importing = eq(action, "import-exhub");
    const verify = eq(action, "verify");
    const rollback = eq(action, "rollback-exhub");
    const exporting = eq(action, "export");
    if (!serve and !importing and !verify and !rollback and !exporting) return error.Usage;
    var path: ?Str = null;
    var source: ?Str = null;
    var format: ?Str = null;
    var port: ?u16 = null;
    var vpn = false;
    var dry = false;
    var i: usize = if (serve) 1 else 2;
    while (i < args.len) {
        const k = args[i];
        i += 1;
        if (serve and eq(k, "--wireguard") and !vpn) {
            vpn = true;
            continue;
        }
        if (importing and eq(k, "--dry-run") and !dry) {
            dry = true;
            continue;
        }
        if (i == args.len) return error.Usage;
        const val = args[i];
        i += 1;
        if (eq(k, "--config") and path == null) path = val else if ((importing or verify) and eq(k, "--source") and source == null) source = val else if (serve and eq(k, "--port") and port == null) port = try std.fmt.parseInt(u16, val, 10) else if (exporting and eq(k, "--format") and format == null) format = val else return error.Usage;
    }
    const c = try cfg.load(a, io, path orelse return error.MissingConfig, false);
    const db = (c.usage_db orelse return error.NoUsageDatabase).ptr;
    if (serve) {
        const listen = port orelse 9072;
        if (listen == 0 or listen == c.port or (vpn and c.wg_address == 0)) return error.InvalidListener;
        try serveHttp(c, listen, vpn, false);
    } else if (exporting) {
        const fmt = format orelse "json";
        if (!eq(fmt, "csv") and !eq(fmt, "json")) return error.Usage;
        if (!dashboard_export(db, eq(fmt, "csv"))) return error.ExportFailed;
    } else {
        defer history_close();
        if (!history_begin(db, rollback or (importing and !dry))) return error.DatabaseRead;
        if (!rollback) try stage(try std.Io.Dir.cwd().readFileAlloc(io, source orelse return error.MissingSource, a, .limited(64 << 20)));
        if (!history_finish(if (dry) "dry-run" else action.ptr)) return error.ReconciliationFailed;
    }
}
