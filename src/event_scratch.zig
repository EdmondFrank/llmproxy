//! A worker handles one synchronous decode at a time. No temporary slices may
//! escape into exchange state, reasoning history or paused network output.
const std = @import("std");
const Arena = std.heap.ArenaAllocator;
const Counter = std.atomic.Value(usize);
const retain_bytes = 256 * 1024;

threadlocal var arena = Arena.init(std.heap.c_allocator);
threadlocal var busy = false;

var high_water = Counter.init(0);
var oversized = Counter.init(0);
var nested = Counter.init(0);
var reset_failures = Counter.init(0);

pub const Scope = struct {
    // A nested callback must never reset its caller's arena.
    fallback: ?Arena = null,

    pub fn begin() Scope {
        if (busy) {
            _ = nested.fetchAdd(1, .monotonic);
            return .{ .fallback = Arena.init(std.heap.c_allocator) };
        }
        busy = true;
        return .{};
    }

    pub fn allocator(self: *Scope) std.mem.Allocator {
        if (self.fallback) |*local| return local.allocator();
        return arena.allocator();
    }

    pub fn end(self: *Scope) void {
        if (self.fallback) |*local| return local.deinit();
        const bytes = arena.queryCapacity();
        if (bytes > high_water.load(.monotonic)) _ = high_water.fetchMax(bytes, .monotonic);
        if (bytes > retain_bytes) _ = oversized.fetchAdd(1, .monotonic);
        if (!arena.reset(.{ .retain_with_limit = retain_bytes })) _ = reset_failures.fetchAdd(1, .monotonic);
        busy = false;
    }
};

export fn event_scratch_deinit() void {
    std.debug.assert(!busy);
    _ = arena.reset(.free_all);
}

pub fn report(buf: *std.ArrayList(u8), a: std.mem.Allocator) !void {
    try buf.print(a, "llmproxy_event_scratch_peak_bytes {d}\n", .{high_water.load(.monotonic)});
    try buf.print(a, "llmproxy_event_scratch_oversized_total {d}\n", .{oversized.load(.monotonic)});
    try buf.print(a, "llmproxy_event_scratch_nested_total {d}\n", .{nested.load(.monotonic)});
    try buf.print(a, "llmproxy_event_scratch_reset_failures_total {d}\n", .{reset_failures.load(.monotonic)});
}

test "nested decoding is isolated and large events do not pin capacity" {
    defer event_scratch_deinit();
    {
        var outer = Scope.begin();
        defer outer.end();
        const data = try outer.allocator().alloc(u8, retain_bytes * 2);
        @memset(data, 42);
        {
            var inner = Scope.begin();
            defer inner.end();
            @memset(try inner.allocator().alloc(u8, data.len), 0);
        }
        try std.testing.expect(std.mem.allEqual(u8, data, 42));
    }
    try std.testing.expect(arena.queryCapacity() <= retain_bytes);
    try std.testing.expectEqual(1, oversized.load(.monotonic));
    try std.testing.expectEqual(1, nested.load(.monotonic));
    var next = Scope.begin();
    defer next.end();
    try std.testing.expect(next.fallback == null);
    _ = try next.allocator().alloc(u8, 16);
}
