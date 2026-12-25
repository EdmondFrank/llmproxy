//! Bounded, process-local Chat Completions reasoning, never included in logs.
const std = @import("std");
const Value = std.json.Value;
const Str = []const u8;
const Alloc = std.mem.Allocator;
const mem = std.mem;
const heap = std.heap.c_allocator;
const Hash = std.crypto.hash.sha2.Sha256;
const Key = [32]u8;
const max_event = 128 * 1024;
const max_reasoning = 32 * 1024;
extern fn cache_lock() void;
extern fn cache_unlock() void;
extern fn cache_now() u64;
extern fn watch_reasoning(ctx: *anyopaque, state: *Watch) void;

pub fn scope(client: Str, provider: Str, model: Str) Key {
    var h = Hash.init(.{});
    for ([_]Str{ client, provider, model }) |s| {
        h.update(s);
        h.update("\x00");
    }
    return h.finalResult();
}
fn key(namespace: Key, id: Str) Key {
    var h = Hash.init(.{});
    h.update(&namespace);
    h.update(id);
    return h.finalResult();
}
const Entry = struct { id: Key = undefined, expires: u64 = 0, value: []u8 = &.{} };
var entries: [256]Entry = @splat(.{});
var next: usize = 0;
fn clear(e: *Entry) void {
    std.crypto.secureZero(u8, e.value);
    heap.free(e.value);
    e.* = .{};
}
pub fn deinit() void {
    for (&entries) |*e| clear(e);
}
fn put(id: Key, text: Str) void {
    const owned = heap.dupe(u8, text) catch return;
    cache_lock();
    defer cache_unlock();
    const dest = for (&entries) |*e| {
        if (e.expires != 0 and mem.eql(u8, &id, &e.id)) break e;
    } else blk: {
        const slot = &entries[next];
        next = (next + 1) % entries.len;
        break :blk slot;
    };
    clear(dest);
    dest.* = .{ .id = id, .expires = cache_now() + 7200000, .value = owned };
}
fn get(a: Alloc, id: Key) !?Str {
    cache_lock();
    defer cache_unlock();
    const now = cache_now();
    for (&entries) |*e| {
        if (e.expires == 0) continue;
        if (e.expires <= now) {
            clear(e);
            continue;
        }
        if (mem.eql(u8, &id, &e.id)) return try a.dupe(u8, e.value);
    }
    return null;
}
fn string(v: Value, name: Str) ?Str {
    if (v != .object) return null;
    const item = v.object.get(name) orelse return null;
    return if (item == .string) item.string else null;
}
pub fn restore(a: Alloc, namespace: Key, body: *Value) !void {
    const messages = body.object.get("messages") orelse return;
    if (messages != .array) return;
    for (messages.array.items) |*msg| {
        if (!mem.eql(u8, string(msg.*, "role") orelse continue, "assistant")) continue;
        if (msg.object.get("reasoning_content")) |v| if (v != .null) continue;
        const tools = msg.object.get("tool_calls") orelse continue;
        if (tools != .array or tools.array.items.len == 0) continue;
        const text = for (tools.array.items) |tool| {
            const id = string(tool, "id") orelse continue;
            if (try get(a, key(namespace, id))) |found| break found;
        } else ".";
        try msg.object.put(a, "reasoning_content", .{ .string = text });
    }
}
const Choice = struct { text: std.ArrayList(u8) = .empty, ids: std.ArrayList(Key) = .empty };
const Watch = struct {
    namespace: Key,
    stream: bool,
    done: bool = false,
    failed: bool = false,
    pending: std.ArrayList(u8) = .empty,
    choices: [8]Choice = @splat(.{}),
    remaining: usize = max_reasoning,

    fn decode(self: *Watch, raw: Str) !void {
        if (mem.eql(u8, raw, "[DONE]")) {
            self.done = true;
            return;
        }
        var arena = @import("event_scratch.zig").Scope.begin();
        defer arena.end();
        const body = try std.json.parseFromSliceLeaky(Value, arena.allocator(), raw, .{});
        if (body != .object or (body.object.get("error") orelse .null) != .null) return error.InvalidEvent;
        const choices = body.object.get("choices") orelse return;
        if (choices != .array) return error.InvalidEvent;
        for (choices.array.items, 0..) |choice, i| {
            if (choice != .object) return error.InvalidEvent;
            const index = choice.object.get("index") orelse Value{ .integer = @intCast(i) };
            if (index != .integer or index.integer < 0 or index.integer >= self.choices.len) return error.InvalidEvent;
            const item = &self.choices[@intCast(index.integer)];
            const msg = choice.object.get(if (self.stream) "delta" else "message") orelse continue;
            if (msg != .object) continue;
            if (string(msg, "reasoning_content")) |text| {
                if (text.len > self.remaining) return error.TooLarge;
                self.remaining -= text.len;
                try item.text.appendSlice(heap, text);
            }
            const calls = msg.object.get("tool_calls") orelse continue;
            if (calls != .array) continue;
            for (calls.array.items) |call| {
                const id = string(call, "id") orelse continue;
                if (id.len == 0) continue;
                if (item.ids.items.len >= 16) return error.TooLarge;
                try item.ids.append(heap, key(self.namespace, id));
            }
        }
    }
    fn feed(self: *Watch, bytes: Str) !void {
        var left = bytes;
        while (left.len != 0) {
            const end = if (self.stream) mem.indexOfScalar(u8, left, '\n') orelse left.len else left.len;
            if (self.pending.items.len + end > max_event) return error.TooLarge;
            try self.pending.appendSlice(heap, left[0..end]);
            if (end == left.len) return;
            const line = mem.trim(u8, self.pending.items, " \t\r");
            if (mem.startsWith(u8, line, "data:")) try self.decode(mem.trim(u8, line[5..], " \t"));
            self.pending.clearRetainingCapacity();
            left = left[end + 1 ..];
        }
    }
};
pub fn start(ctx: *anyopaque, namespace: Key, stream: bool) !void {
    const state = try heap.create(Watch);
    state.* = .{ .namespace = namespace, .stream = stream };
    watch_reasoning(ctx, state);
}
export fn observe_reasoning(state: *Watch, bytes: [*]const u8, len: usize) void {
    if (!state.failed) state.feed(bytes[0..len]) catch {
        state.failed = true;
    };
}
export fn finish_reasoning(state: *Watch, ok: bool) void {
    defer heap.destroy(state);
    defer {
        std.crypto.secureZero(u8, state.pending.allocatedSlice());
        state.pending.deinit(heap);
        for (&state.choices) |*choice| {
            std.crypto.secureZero(u8, choice.text.allocatedSlice());
            choice.text.deinit(heap);
            choice.ids.deinit(heap);
        }
    }
    if (!ok or state.failed) return;
    if (state.stream) {
        state.feed("\n") catch return;
        if (!state.done) return;
    } else state.decode(state.pending.items) catch return;
    for (state.choices) |choice| {
        if (choice.text.items.len == 0) continue;
        for (choice.ids.items) |id| put(id, choice.text.items);
    }
}
