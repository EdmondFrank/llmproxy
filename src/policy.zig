const std = @import("std");
const config = @import("config.zig");
const routing = @import("routing.zig");
const reasoning = @import("reasoning.zig");
const eq = config.eq;
const Str = []const u8;
const Alloc = std.mem.Allocator;
const Value = std.json.Value;
extern fn find_pii(data: [*]const u8, len: usize, offset: usize, start: *usize, end: *usize) c_int;

fn redact(a: Alloc, text: Str) !Str {
    var result: std.ArrayList(u8) = .empty;
    var offset: usize = 0;
    const tags = [_]Str{ "[TOKEN]", "[EMAIL]", "[URL]", "[ID]", "[CARD]", "[PHONE]" };
    while (offset < text.len) {
        var begin: usize = 0;
        var end: usize = 0;
        const kind = find_pii(text.ptr, text.len, offset, &begin, &end);
        if (kind == 0) break;
        if (kind < 0 or end <= offset) return error.RedactionFailed;
        try result.appendSlice(a, text[offset..begin]);
        try result.appendSlice(a, tags[@intCast(kind - 1)]);
        offset = end;
    }
    if (offset == 0) return text;
    try result.appendSlice(a, text[offset..]);
    return result.items;
}
// Recurse only through content-bearing fields. Do not alter tool arguments or media bytes.
fn scrub(a: Alloc, value: *Value) anyerror!void {
    switch (value.*) {
        .string => |text| value.* = .{ .string = try redact(a, text) },
        .array => |array| for (array.items) |*part| try scrub(a, part),
        .object => |*obj| {
            for ([_]Str{ "text", "content", "input_text", "output", "reasoning_content", "parts" }) |name| if (obj.getPtr(name)) |part| try scrub(a, part);
            if (obj.getPtr("source")) |source| if (source.* == .object) {
                try dropUrl(a, source);
            };
            if (obj.getPtr("image_url")) |url| try dropUrl(a, url);
        },
        else => {},
    }
}
fn dropUrl(a: Alloc, item: *Value) !void {
    const url = if (item.* == .object) item.object.getPtr("url") orelse return else item;
    if (url.* != .string or std.mem.startsWith(u8, url.string, "data:")) return;
    const clean = try redact(a, url.string);
    if (!eq(clean, url.string)) url.* = .{ .string = "about:blank" };
}
fn transform(a: Alloc, body: *Value, rule: config.Transform) !void {
    if (rule.normalize_temperature) {
        const temp = body.object.get("temperature") orelse .null;
        const value = if (temp == .number_string) std.fmt.parseFloat(f64, temp.number_string) catch -1 else -1;
        if (value < 0 or value > 1) try body.object.put(a, "temperature", .{ .float = 0.7 });
    }
    for (rule.remove) |k| _ = body.object.orderedRemove(k);
    for (rule.defaults) |item| if (!body.object.contains(item.name)) try body.object.put(a, item.name, item.value);
    for (rule.set) |item| try body.object.put(a, item.name, item.value);
    const messages = body.object.get("messages") orelse return;
    if (messages != .array) return;
    for (messages.array.items) |*msg| {
        if (msg.* != .object) continue;
        if (msg.object.getPtr("role")) |role| {
            if (role.* == .string) for (rule.map_roles) |mapping| {
                if (eq(role.string, mapping.from)) {
                    role.* = .{ .string = mapping.to };
                    break;
                }
            };
        }
        if (rule.fill_tool_content and msg.object.contains("tool_calls")) {
            const current = msg.object.get("content") orelse .null;
            if (current == .null or (current == .string and current.string.len == 0)) try msg.object.put(a, "content", .{ .string = "exploring" });
        }
    }
}
pub fn apply(a: Alloc, ctx: *anyopaque, cfg: config.Config, decision: routing.Decision, client: config.Client, endpoint: config.Endpoint, body: *Value, headers: [][*:0]const u8, count: *usize) !bool {
    var changed = decision.provider.redact;
    var restore = false;
    var injected: [8]config.Header = undefined;
    var n: usize = 0;
    for (cfg.data.transforms) |rule| {
        if (rule.provider) |p| if (!eq(p, decision.provider.name)) continue;
        if (rule.endpoint) |ep| if (ep != endpoint) continue;
        if (!config.match(rule.model, decision.model.base)) continue;
        try transform(a, body, rule);
        changed = true;
        restore = restore or rule.restore_reasoning;
        for (rule.headers) |h| {
            for (injected[0..n]) |*old| {
                if (std.ascii.eqlIgnoreCase(old.name, h.name)) {
                    old.* = h;
                    break;
                }
            } else {
                if (n == injected.len) return error.TooLarge;
                injected[n] = h;
                n += 1;
            }
        }
    }
    for (injected[0..n]) |header| {
        headers[count.*] = (try std.fmt.allocPrintSentinel(a, "{s}: {s}", .{ header.name, header.value }, 0)).ptr;
        count.* += 1;
    }
    if (restore and endpoint == .chat and decision.provider.target(endpoint) == .chat) {
        const namespace = reasoning.scope(client.name, decision.provider.name, decision.model.base);
        try reasoning.restore(a, namespace, body);
        const stream = body.object.get("stream") orelse .null;
        try reasoning.start(ctx, namespace, stream == .bool and stream.bool);
    }
    if (decision.provider.redact) {
        for ([_]Str{ "system", "instructions", "messages", "input", "prompt", "contents", "systemInstruction" }) |name| if (body.object.getPtr(name)) |v| try scrub(a, v);
    }
    return changed;
}
