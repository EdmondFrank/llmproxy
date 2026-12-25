extern fn usage_report(path: [*:0]const u8) bool;
const std = @import("std");
const cfg = @import("config.zig");
const routing = @import("routing.zig");
const eq = cfg.eq;
const Str = []const u8;
extern fn write(fd: c_int, bytes: [*]const u8, n: usize) isize;
fn print(s: Str) !void {
    var remaining = s;
    while (remaining.len > 0) {
        const n = write(1, remaining.ptr, remaining.len);
        if (n <= 0) return error.Output;
        remaining = remaining[@intCast(n)..];
    }
}
fn output(a: std.mem.Allocator, data: anytype) !void {
    try print(try std.json.Stringify.valueAlloc(a, data, .{}));
    try print("\n");
}
const help =
    \\llmproxy 0.9.4
    \\  usage stats --config FILE
    \\  dashboard --config FILE [--port 9072] [--wireguard]
    \\  usage import-exhub|verify --config FILE --source FILE [--dry-run]
    \\  usage export --config FILE --format csv|json
    \\  usage rollback-exhub --config FILE
    \\  serve --config FILE
    \\  config validate|check|show --config FILE
    \\  providers list | models list --config FILE
    \\  models resolve MODEL --config FILE
    \\  routes explain --model MODEL --client NAME [--endpoint chat|responses|messages] [--tokens N] --config FILE
    \\No arguments: original fixed-origin sidecar using LLM_SOCKET and LLM_ORIGIN.
    \\
;
pub const Action = union(enum) { exit, legacy, serve: cfg.Config };
pub fn run(init: std.process.Init) !Action {
    const a = init.arena.allocator();
    const args = (try init.minimal.args.toSlice(a))[1..];
    if (args.len == 0) return .legacy;
    if (eq(args[0], "--help") or eq(args[0], "help")) {
        try print(help);
        return .exit;
    }
    if (eq(args[0], "version") or eq(args[0], "--version")) {
        try print("llmproxy 0.9.4\n");
        return .exit;
    }
    if (eq(args[0], "dashboard") or (eq(args[0], "usage") and args.len > 1 and !eq(args[1], "stats"))) {
        try @import("dashboard.zig").run(a, init.io, args);
        return .exit;
    }
    const serve = eq(args[0], "serve");
    if (!serve and args.len < 2) return error.Usage;
    const sub: Str = if (serve) "" else args[1];
    const explain = eq(args[0], "routes") and eq(sub, "explain");
    const resolve = eq(args[0], "models") and eq(sub, "resolve");
    var i: usize = if (serve) 1 else 2;
    var path: ?Str = null;
    var model: ?Str = null;
    var client: ?Str = null;
    var endpoint: cfg.Endpoint = .chat;
    var tokens: u32 = 0;
    if (resolve) {
        if (i >= args.len) return error.Usage;
        model = args[i];
        i += 1;
    }
    while (i < args.len) : (i += 2) {
        if (i + 1 >= args.len) return error.Usage;
        const k = args[i];
        const v = args[i + 1];
        if (eq(k, "--config") and path == null) path = v else if (!explain) return error.Usage else if (eq(k, "--model")) model = v else if (eq(k, "--client")) client = v else if (eq(k, "--tokens")) tokens = try std.fmt.parseInt(u32, v, 10) else if (eq(k, "--endpoint")) endpoint = std.meta.stringToEnum(cfg.Endpoint, v) orelse return error.Usage else return error.Usage;
    }
    const check = eq(args[0], "config") and eq(sub, "check");
    const config = try cfg.load(a, init.io, path orelse return error.MissingConfig, serve or check);
    if (serve) return .{ .serve = config };
    if (eq(args[0], "usage") and eq(sub, "stats")) {
        const db = config.usage_db orelse return error.NoUsageDatabase;
        if (!usage_report(db.ptr)) return error.DatabaseRead;
        return .exit;
    }
    const g = config.data;
    if (eq(args[0], "config") and (eq(sub, "validate") or check)) {
        try print("valid\n");
    } else if (eq(args[0], "config") and eq(sub, "show")) {
        try output(a, .{ .version = 1, .providers = g.providers.len, .clients = g.clients.len, .pools = g.credential_pools.len, .aliases = g.aliases.len, .routes = g.routes.len });
    } else if (eq(args[0], "providers") and eq(sub, "list")) {
        for (g.providers) |p| try output(a, .{ .name = p.name, .protocol = p.protocol });
    } else if (eq(args[0], "models") and eq(sub, "list")) {
        try output(a, g.aliases);
        for (g.providers) |p| try output(a, .{ .provider = p.name, .models = p.models });
    } else if (resolve) {
        try output(a, try routing.resolve(config, model.?));
    } else if (explain) {
        const c = config.client(client orelse return error.MissingClient) orelse return error.UnknownClient;
        const decision = try routing.decide(config, c, model orelse return error.MissingModel, endpoint, tokens, false);
        const pool = if (decision.pool) |idx| g.credential_pools[idx] else null;
        const key: ?Str = if (pool) |p| (if (p.strategy == .round_robin) "<rotating>" else p.credentials[decision.key.?].name) else null;
        try output(a, .{ .route = decision.route, .model = decision.model, .provider = decision.provider.name, .protocol = decision.provider.protocol, .credential = key, .tokens = tokens });
    } else return error.Usage;
    return .exit;
}
