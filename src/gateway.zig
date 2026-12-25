//! Gateway requests pin the current snapshot during preparation only;
//! libcurl copies the URL and headers and C owns the body through CURLMSG_DONE.
const wire = @import("protocol.zig");
const control = @import("control.zig");
const exchange = @import("exchange.zig");
const std = @import("std");
const config = @import("config.zig");
const routing = @import("routing.zig");
const mem = std.mem;
const Str = []const u8;
const Alloc = mem.Allocator;
const Value = std.json.Value;
const eq = config.eq;
const ieq = std.ascii.eqlIgnoreCase;
pub var snapshot: ?config.Config = null;
extern fn access_client(ctx: *anyopaque, client: [*]const u8, len: usize) void;
extern fn access_route(ctx: *anyopaque, provider: [*]const u8, pn: usize, model: [*]const u8, mn: usize, endpoint: [*]const u8, en: usize, stream: bool) void;
extern fn configure_upstream(ctx: *anyopaque, provider: usize, limit: u32, connect_ms: u32, timeout_ms: u32, idle_ms: u32, proxy: ?[*:0]const u8) bool;
fn geminiName(name: Str) bool {
    if (name.len == 0 or name.len > 256 or name[0] == '.') return false;
    for (name) |ch| if (!std.ascii.isAlphanumeric(ch) and ch != '.' and ch != '-' and ch != '_') return false;
    return true;
}
extern fn transfer(ctx: *anyopaque, url: [*:0]const u8, headers: [*]const [*:0]const u8, count: usize, post: bool) bool;
extern fn request_body(ctx: *anyopaque) [*]const u8;
extern fn replace_body(ctx: *anyopaque, data: [*]const u8, len: usize) bool;
extern fn local_json(ctx: *anyopaque, data: [*]const u8, len: usize) bool;

fn authenticate(cfg: config.Config, head: Str) !config.Client {
    var lines = mem.tokenizeSequence(u8, head, "\r\n");
    _ = lines.next();
    var token: ?Str = null;
    while (lines.next()) |line| {
        const colon = mem.indexOfScalar(u8, line, ':') orelse return error.MalformedRequest;
        const key = line[0..colon];
        const value = mem.trim(u8, line[colon + 1 ..], " \t");
        if (ieq(key, "authorization") or ieq(key, "x-api-key")) {
            if (token != null) return error.Unauthorized;
            if (ieq(key, "authorization")) {
                if (!std.ascii.startsWithIgnoreCase(value, "Bearer ")) return error.Unauthorized;
                token = value[7..];
            } else token = value;
        }
        if (ieq(key, "content-encoding") or ieq(key, "transfer-encoding")) return error.MalformedRequest;
    }
    return cfg.authenticate(token orelse return error.Unauthorized);
}

// Limit recursion before parsing or re-encoding untrusted nested JSON.
fn limitDepth(bytes: Str) !void {
    var depth: usize = 0;
    var string = false;
    var escape = false;
    for (bytes) |ch| {
        if (escape) {
            escape = false;
            continue;
        }
        if (string and ch == '\\') {
            escape = true;
            continue;
        }
        if (ch == '"') {
            string = !string;
            continue;
        }
        if (string) continue;
        if (ch == '{' or ch == '[') {
            depth += 1;
            if (depth > 64) return error.TooLarge;
        }
        if (ch == '}' or ch == ']') {
            if (depth == 0) return error.MalformedRequest;
            depth -= 1;
        }
    }
}

fn catalog(a: Alloc, ctx: *anyopaque, cfg: config.Config, client: config.Client) !void {
    var list = Value{ .array = std.json.Array.init(a) };
    var seen: std.StringHashMapUnmanaged(void) = .empty;
    for (cfg.data.providers) |p| for (p.models) |model| {
        if (mem.endsWith(u8, model, "*") or !config.allows(client.models, model)) continue;
        if ((try seen.getOrPut(a, model)).found_existing) continue;
        if (!reachable(cfg, client, model)) continue;
        try addModel(a, &list, model);
    };
    for (cfg.data.aliases) |alias| {
        if ((try seen.getOrPut(a, alias.name)).found_existing) continue;
        if (reachable(cfg, client, alias.name)) try addModel(a, &list, alias.name);
    }
    const raw = try std.json.Stringify.valueAlloc(a, .{ .object = "list", .data = list }, .{});
    if (!local_json(ctx, raw.ptr, raw.len)) return error.TooLarge;
}
fn reachable(cfg: config.Config, client: config.Client, model: Str) bool {
    for ([_]config.Endpoint{ .chat, .responses, .messages, .gemini }) |ep| {
        _ = routing.decide(cfg, client, model, ep, 0, false) catch continue;
        return true;
    }
    return false;
}
fn addModel(a: Alloc, list: *Value, model: Str) !void {
    var obj = Value{ .object = .empty };
    try obj.object.put(a, "id", .{ .string = model });
    try obj.object.put(a, "object", .{ .string = "model" });
    try list.array.append(obj);
}

pub fn prepare(a: Alloc, ctx: *anyopaque, head: std.http.Server.Request.Head, buf: Str, len: usize, submit: bool) !isize {
    const cfg = snapshot.?;
    const client = try authenticate(cfg, buf);
    if (cfg.access_log) access_client(ctx, client.name.ptr, client.name.len);
    if (head.method == .GET and eq(head.target, "/v1/models") and len == 0) {
        if (submit) try catalog(a, ctx, cfg, client);
        return 0;
    }
    if (head.method != .POST or len == 0) return error.NoRoute;
    var gemini_model: ?Str = null;
    var gemini_stream = false;
    if (mem.startsWith(u8, head.target, "/v1beta/models/")) {
        const rest = head.target["/v1beta/models/".len..];
        const colon = mem.indexOfScalar(u8, rest, ':') orelse return error.NoRoute;
        if (!geminiName(rest[0..colon])) return error.NoRoute;
        const action = rest[colon + 1 ..];
        gemini_stream = eq(action, "streamGenerateContent?alt=sse");
        if (!gemini_stream and !eq(action, "generateContent")) return error.NoRoute;
        gemini_model = rest[0..colon];
    }
    const endpoint: config.Endpoint = if (gemini_model != null) .gemini else if (eq(head.target, "/v1/chat/completions")) .chat else if (eq(head.target, "/v1/responses")) .responses else if (eq(head.target, "/v1/messages")) .messages else return error.NoRoute;
    if (!submit) return @intCast(len);
    const original = request_body(ctx)[0..len];
    try limitDepth(original);
    var body = try std.json.parseFromSliceLeaky(Value, a, original, .{ .parse_numbers = false });
    if (body != .object) return error.MalformedRequest;
    if (gemini_model != null and (body.object.contains("model") or body.object.contains("stream"))) return error.InvalidModel;
    const requested = if (gemini_model) |model| wire.str(model) else body.object.get("model") orelse return error.InvalidModel;
    if (requested != .string) return error.InvalidModel;
    const tokens: u32 = @intCast((len + 3) / 4);
    var decision = try control.select(cfg, client, requested.string, endpoint, tokens);
    if (cfg.access_log) {
        // A wildcard may match arbitrary user input. Log only configured labels.
        const model = for (decision.provider.models) |name| {
            if (eq(name, decision.model.base)) break name;
        } else "";
        const ep = @tagName(endpoint);
        const stream = wire.f(body, "stream");
        access_route(ctx, decision.provider.name.ptr, decision.provider.name.len, model.ptr, model.len, ep.ptr, ep.len, gemini_stream or (stream == .bool and stream.bool));
    }
    if (decision.model.modifiers != null and endpoint != .chat) return error.UnsupportedProtocol;
    var headers: [16][*:0]const u8 = undefined;
    headers[0] = "Expect:";
    headers[1] = "content-type: application/json";
    var count: usize = 2;
    const changed = try @import("policy.zig").apply(a, ctx, cfg, decision, client, endpoint, &body, &headers, &count);
    const target = decision.provider.target(endpoint);
    const convert = target != endpoint;
    const flag = wire.f(body, "stream");
    if (flag != .null and flag != .bool) return error.InvalidStream;
    const streaming = gemini_stream or (flag == .bool and flag.bool);
    if (convert or changed or !eq(decision.model.base, requested.string)) {
        if (endpoint != .gemini) try decision.model.apply(a, &body);
        if (convert) body = try wire.convert(a, body, endpoint, target, decision.model.base, streaming);
        const encoded = try std.json.Stringify.valueAlloc(a, body, .{});
        if (!replace_body(ctx, encoded.ptr, encoded.len)) return error.Overloaded;
    }
    const t = decision.provider.transport;
    const proxy = if (t.proxy) |url| (try a.dupeSentinel(u8, url, 0)).ptr else null;
    const provider_index = for (cfg.data.providers, 0..) |p, i| {
        if (eq(p.name, decision.provider.name)) break i;
    } else unreachable;
    if (!configure_upstream(ctx, provider_index, t.max_connections, t.connect_timeout_ms, t.request_timeout_ms, t.idle_timeout_ms, proxy)) return error.Overloaded;
    if (target == .gemini and !geminiName(decision.model.base)) return error.InvalidModel;
    const suffix: Str = switch (target) {
        .chat => "/chat/completions",
        .messages => "/messages",
        .responses => "/responses",
        .gemini => try std.fmt.allocPrint(a, "/models/{s}:{s}", .{ decision.model.base, if (streaming) @as(Str, "streamGenerateContent?alt=sse") else "generateContent" }),
    };
    const url = try std.fmt.allocPrintSentinel(a, "{s}{s}", .{ decision.provider.base_url, suffix }, 0);
    const max_value = switch (target) {
        .gemini => wire.f(wire.f(body, "generationConfig"), "maxOutputTokens"),
        .responses => wire.f(body, "max_output_tokens"),
        .messages => wire.f(body, "max_tokens"),
        .chat => if (body.object.contains("max_completion_tokens")) wire.f(body, "max_completion_tokens") else wire.f(body, "max_tokens"),
    };
    const max_output = wire.num(max_value) orelse 0;
    const capped = client.limits.tokens_per_day > 0 or client.limits.budget_usd_per_day > 0;
    if (capped and (max_output == 0 or (body.object.contains("max_tokens") and body.object.contains("max_completion_tokens")) or (wire.f(body, "n") != .null and wire.num(wire.f(body, "n")) != 1) or (wire.f(wire.f(body, "generationConfig"), "candidateCount") != .null and wire.num(wire.f(wire.f(body, "generationConfig"), "candidateCount")) != 1))) return error.Quota;
    try control.admit(ctx, cfg, client, &decision, provider_index, tokens, @intCast(max_output));
    const observe = cfg.usage_db != null or cfg.admin_socket != null or capped;
    if (streaming or convert or observe) try exchange.start(ctx, client.name, decision, endpoint, target, streaming, tokens, observe);
    if (target == .messages) {
        headers[count] = "anthropic-version: 2023-06-01";
        count += 1;
    }
    if (decision.pool) |idx| {
        const prefix: Str = switch (target) {
            .messages => "x-api-key: ",
            .gemini => "x-goog-api-key: ",
            else => "authorization: Bearer ",
        };
        const value = cfg.runtime[idx].keys[decision.key.?];
        const header = try std.fmt.allocPrintSentinel(a, "{s}{s}", .{ prefix, value }, 0);
        defer std.crypto.secureZero(u8, header);
        headers[count] = header.ptr;
        count += 1;
        if (!transfer(ctx, url.ptr, &headers, count, true)) return error.Upstream;
    } else if (!transfer(ctx, url.ptr, &headers, count, true)) return error.Upstream;
    return 0;
}
