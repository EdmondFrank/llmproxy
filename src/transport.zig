const std = @import("std");
const mem = std.mem;
const eq = std.ascii.eqlIgnoreCase;
extern fn transfer(ctx: *anyopaque, url: [*:0]const u8, headers: [*]const [*:0]const u8, count: usize, post: bool) bool;
extern fn enqueue(ctx: *anyopaque, bytes: [*]const u8, len: usize) bool;
extern fn correlation_header(ctx: *anyopaque) bool;
extern fn adapter_body(ctx: *anyopaque, bytes: [*]const u8, len: usize) c_int;
extern fn observe_chunk(ctx: *anyopaque, data: [*]const u8, len: usize) void;
extern fn reserve_chunk(ctx: *anyopaque, len: usize) bool;
fn send(ctx: *anyopaque, bytes: []const u8) bool {
    return enqueue(ctx, bytes.ptr, bytes.len);
}
const Response = extern struct {
    ctx: *anyopaque,
    status: u16 = 0,
    committed: bool = false,
    ready: bool = false,
    fn hasBody(self: *Response) bool {
        return self.status != 204 and self.status != 304;
    }
};

// Strip hop-by-hop headers and frame decoded libcurl chunks ourselves. Never
// send the terminating chunk if the upstream stream was interrupted.
export fn on_header(ptr: [*]const u8, size: usize, n: usize, r: *Response) usize {
    const raw = ptr[0 .. size * n];
    if (r.ready) return raw.len;
    const line = mem.trimEnd(u8, raw, "\r\n");
    if (mem.startsWith(u8, line, "HTTP/")) {
        if (r.committed) return 0;
        var parts = mem.tokenizeScalar(u8, line, ' ');
        _ = parts.next();
        r.status = std.fmt.parseInt(u16, parts.next() orelse return 0, 10) catch return 0;
        if (r.status < 200) return raw.len;
        var buf: [96]u8 = undefined;
        const status = std.fmt.bufPrint(&buf, "HTTP/1.1 {d} Upstream\r\nConnection: close\r\n", .{r.status}) catch return 0;
        r.committed = true;
        if (!send(r.ctx, status) or !correlation_header(r.ctx)) return 0;
    } else if (r.committed) {
        if (line.len == 0) {
            if (r.hasBody() and !send(r.ctx, "Transfer-Encoding: chunked\r\n")) return 0;
            if (!send(r.ctx, "\r\n")) return 0;
            r.ready = true;
        } else {
            const colon = mem.indexOfScalar(u8, line, ':') orelse return 0;
            for ([_][]const u8{ "content-type", "content-encoding", "retry-after", "x-request-id", "request-id", "cache-control" }) |name| {
                if (eq(name, line[0..colon]) and !send(r.ctx, raw)) return 0;
            }
        }
    }
    return raw.len;
}
export fn on_body(ptr: [*]const u8, size: usize, n: usize, r: *Response) usize {
    const len = size * n;
    if (!r.ready or !r.hasBody() or len == 0) return 0;
    if (r.status == 200) switch (adapter_body(r.ctx, ptr, len)) {
        1 => return len,
        2 => return 0x10000001,
        -1 => return 0,
        else => {},
    };
    var buf: [32]u8 = undefined;
    const prefix = std.fmt.bufPrint(&buf, "{x}\r\n", .{len}) catch return 0;
    // libcurl redelivers the entire callback on resume. Never queue a partial frame.
    if (!reserve_chunk(r.ctx, prefix.len + len + 2)) return 0x10000001; // CURL_WRITEFUNC_PAUSE
    if (!send(r.ctx, prefix) or !send(r.ctx, ptr[0..len]) or !send(r.ctx, "\r\n")) return 0;
    observe_chunk(r.ctx, ptr, len);
    return len;
}

// Negative values are local HTTP errors. C retains the body until CURLMSG_DONE.
extern fn config_read() void;
extern fn config_release() void;
pub export fn prepare(ctx: *anyopaque, origin: [*:0]const u8, bytes: [*]const u8, end: usize, submit: bool) isize {
    config_read();
    defer config_release();
    var arena = std.heap.ArenaAllocator.init(std.heap.c_allocator);
    defer arena.deinit();
    return request(arena.allocator(), ctx, mem.span(origin), bytes[0..end], submit) catch |err| switch (err) {
        error.TooLarge => -413,
        error.Upstream => -502,
        error.Unauthorized => -401,
        error.Forbidden => -403,
        error.NoRoute => -404,
        error.Quota => -429,
        error.Overloaded, error.OutOfMemory => -503,
        else => -400,
    };
}
fn request(alloc: mem.Allocator, ctx: *anyopaque, origin: []const u8, buf: []const u8, submit: bool) !isize {
    const head = try std.http.Server.Request.Head.parse(buf);
    const len = head.content_length orelse 0;
    if (len > 8 * 1024 * 1024) return error.TooLarge;
    const post = head.method == .POST;
    if ((!post and head.method != .GET) or head.transfer_encoding != .none or head.expect != null) return error.Invalid;
    if ((!mem.startsWith(u8, head.target, "/v1/") and !(@import("gateway.zig").snapshot != null and mem.startsWith(u8, head.target, "/v1beta/models/"))) or mem.indexOfAny(u8, head.target, "\x00#\\") != null) return error.Invalid;
    const gateway = @import("gateway.zig");
    if (gateway.snapshot != null) return gateway.prepare(alloc, ctx, head, buf, len, submit);
    if (!submit) return @intCast(len);
    const url = try alloc.dupeSentinel(u8, try mem.concat(alloc, u8, &.{ origin, head.target }), 0);
    var headers: [16][*:0]const u8 = undefined;
    headers[0] = "Expect:";
    var count: usize = 1;
    var lines = mem.tokenizeSequence(u8, buf, "\r\n");
    _ = lines.next();
    while (lines.next()) |line| {
        if (mem.indexOfAny(u8, line, "\x00\r\n") != null) return error.Invalid;
        const colon = mem.indexOfScalar(u8, line, ':') orelse return error.Invalid;
        const key = line[0..colon];
        // A stale socket mapping must not send credentials to a different provider.
        if ((eq(key, "x-llmproxy-origin") or eq(key, "x-exhub-origin")) and !mem.eql(u8, mem.trim(u8, line[colon + 1 ..], " \t"), origin)) return error.Invalid;
        if (eq(key, "content-encoding") or eq(key, "transfer-encoding")) return error.Invalid;
        for ([_][]const u8{ "authorization", "x-api-key", "anthropic-version", "anthropic-beta", "content-type", "accept", "openai-organization", "openai-project", "openai-beta", "x-client-request-id", "x-failover-enabled", "x-package", "x-package-id", "x-goog-api-key" }) |name| {
            if (eq(key, name)) {
                if (count == headers.len) return error.Invalid;
                headers[count] = try alloc.dupeSentinel(u8, line, 0);
                count += 1;
            }
        }
    }
    if (!post and len != 0) return error.Invalid;
    if (!transfer(ctx, url.ptr, &headers, count, post)) return error.Upstream;
    return 0;
}
