//! Incremental response translation and observation. Native bytes are never rewritten.
const std = @import("std");
const p = @import("protocol.zig");
const cfg = @import("config.zig");
const eq = cfg.eq;
const f = p.f;
const s = p.s;
const V = p.V;
const A = p.A;
const Str = p.Str;
const Ep = p.Ep;
const heap = std.heap.c_allocator;
const Buf = std.ArrayList(u8);
const cap = 1024 * 1024;
extern fn set_exchange(ctx: *anyopaque, x: *Exchange, convert: bool) void;
extern fn converted_write(ctx: *anyopaque, data: [*]const u8, len: usize) bool;
extern fn terminal_seen(ctx: *anyopaque) void;
extern fn first_output(ctx: *anyopaque) void;
extern fn charge_stream(ctx: *anyopaque, input: i64, output: i64, cost: f64, estimated: bool, limited: bool) void;
extern fn usage_add(client: [*:0]const u8, provider: [*:0]const u8, model: [*:0]const u8, input: i64, output: i64, estimated: bool, cost: f64) void;
var sequence = std.atomic.Value(u64).init(1);

pub fn start(ctx: *anyopaque, client: Str, d: @import("routing.zig").Decision, down: Ep, up: Ep, stream: bool, tokens: u32, track: bool) !void {
    const x = try heap.create(Exchange);
    errdefer heap.destroy(x);
    x.* = .{ .ctx = ctx, .down = down, .up = up, .stream = stream, .track = track, .estimate = tokens, .price = d.provider.pricing };
    errdefer x.arena.deinit();
    const a = x.arena.allocator();
    x.client = try a.dupeSentinel(u8, client, 0);
    x.provider = try a.dupeSentinel(u8, d.provider.name, 0);
    x.model = try a.dupeSentinel(u8, d.model.base, 0);
    x.id = try std.fmt.allocPrint(a, "gw_{d}", .{sequence.fetchAdd(1, .monotonic)});
    set_exchange(ctx, x, down != up);
}
const Tool = struct { id: Str = "", name: Str = "", args: Buf = .empty };
const Exchange = struct {
    ctx: *anyopaque,
    down: Ep,
    up: Ep,
    stream: bool,
    track: bool,
    price: ?cfg.Pricing,
    estimate: i64,
    client: [:0]const u8 = undefined,
    provider: [:0]const u8 = undefined,
    model: [:0]const u8 = undefined,
    id: Str = undefined,
    arena: std.heap.ArenaAllocator = std.heap.ArenaAllocator.init(heap),
    pending: Buf = .empty,
    data: Buf = .empty,
    output: Buf = .empty,
    full: Buf = .empty,
    input: ?i64 = null,
    generated: ?i64 = null,
    bytes: usize = 0,
    text_bytes: usize = 0,
    tools: [16]Tool = @splat(.{}),
    tool_bytes: usize = 0,
    started: bool = false,
    has_text: bool = false,
    summary: Buf = .empty,
    summary_done: bool = false,
    summary_id: Str = "",
    done: bool = false,
    failed: bool = false,
    limited: bool = false,
    seq: u32 = 0,

    fn usage(self: *Exchange, v: V) void {
        var usage_obj = f(v, "usage");
        if (usage_obj == .null) usage_obj = f(f(v, "message"), "usage");
        if (usage_obj == .null) usage_obj = f(f(v, "response"), "usage");
        if (usage_obj == .null) usage_obj = f(v, "usageMetadata");
        self.input = p.num(f(usage_obj, "input_tokens")) orelse p.num(f(usage_obj, "prompt_tokens")) orelse p.num(f(usage_obj, "promptTokenCount")) orelse self.input;
        self.generated = p.num(f(usage_obj, "output_tokens")) orelse p.num(f(usage_obj, "completion_tokens")) orelse p.num(f(usage_obj, "candidatesTokenCount")) orelse self.generated;
    }
    fn tokens(self: *Exchange) i64 {
        return self.generated orelse @intCast(((if (self.text_bytes != 0) self.text_bytes else self.bytes) + 3) / 4);
    }
    fn record(self: *Exchange) void {
        const input = self.input orelse self.estimate;
        const output = self.tokens();
        const cost = if (self.price) |rate| (@as(f64, @floatFromInt(input)) * rate.input_per_million + @as(f64, @floatFromInt(output)) * rate.output_per_million) / 1e6 else -1;
        charge_stream(self.ctx, input, output, cost, self.input == null or self.generated == null, self.limited);
        usage_add(self.client.ptr, self.provider.ptr, self.model.ptr, input, output, self.input == null or self.generated == null, cost);
    }
    fn emit(self: *Exchange, a: A, event: Str, body: anytype) !void {
        const encoded = try p.json(a, body);
        if (encoded.len + self.output.items.len > cap) return error.TooLarge;
        if (event.len != 0) try self.output.print(heap, "event: {s}\n", .{event});
        try self.output.print(heap, "data: {s}\n\n", .{encoded});
    }
    fn responseEvent(self: *Exchange, a: A, event: Str, body: anytype) !void {
        var v = try p.val(a, body);
        try p.put(a, &v, "type", p.str(event));
        try p.put(a, &v, "sequence_number", .{ .integer = self.seq });
        self.seq += 1;
        try self.emit(a, event, v);
    }
    fn begin(self: *Exchange, a: A) !void {
        if (self.started or !self.stream) return;
        self.started = true;
        switch (self.down) {
            .chat => try self.chat(a, .{ .role = "assistant" }),
            .messages => try self.emit(a, "message_start", .{ .type = "message_start", .message = .{ .type = "message", .id = self.id, .model = self.model, .role = "assistant", .content = [_]V{}, .stop_reason = null, .usage = .{ .input_tokens = self.input orelse self.estimate, .output_tokens = 0 } } }),
            .responses => try self.responseEvent(a, "response.created", .{ .response = .{ .id = self.id, .object = "response", .model = self.model, .status = "in_progress", .output = [_]V{} } }),
            .gemini => {},
        }
    }
    fn chat(self: *Exchange, a: A, delta: anytype) !void {
        try self.emit(a, "", .{ .id = self.id, .object = "chat.completion.chunk", .model = self.model, .choices = .{.{ .index = 0, .delta = delta, .finish_reason = null }} });
    }
    fn summaryItem(self: *Exchange, a: A) !V {
        const content: Str = self.summary.items;
        return p.val(a, .{ .type = "reasoning", .id = self.summary_id, .summary = .{.{ .type = "summary_text", .text = content }} });
    }
    fn summaryDelta(self: *Exchange, a: A, part: Str) !void {
        if (part.len == 0 or self.up == self.down) return;
        if (self.down != .responses or self.has_text or self.summary_done) return error.UnsupportedContent;
        if (self.summary.items.len + part.len > 128 * 1024) return error.TooLarge;
        if (self.summary.items.len == 0) {
            self.summary_id = try std.fmt.allocPrint(self.arena.allocator(), "rs_{s}", .{self.id});
            if (self.stream) {
                try self.begin(a);
                try self.responseEvent(a, "response.output_item.added", .{ .output_index = 0, .item = .{ .type = "reasoning", .id = self.summary_id, .summary = [_]V{} } });
                try self.responseEvent(a, "response.reasoning_summary_part.added", .{ .output_index = 0, .item_id = self.summary_id, .summary_index = 0, .part = .{ .type = "summary_text", .text = "" } });
            }
        }
        try self.summary.appendSlice(heap, part);
        if (self.stream) try self.responseEvent(a, "response.reasoning_summary_text.delta", .{ .output_index = 0, .item_id = self.summary_id, .summary_index = 0, .delta = part });
    }
    fn finishSummary(self: *Exchange, a: A) !void {
        if (self.summary_done or self.summary.items.len == 0 or !self.stream) return;
        self.summary_done = true;
        const content: Str = self.summary.items;
        try self.responseEvent(a, "response.reasoning_summary_text.done", .{ .output_index = 0, .item_id = self.summary_id, .summary_index = 0, .text = content });
        try self.responseEvent(a, "response.reasoning_summary_part.done", .{ .output_index = 0, .item_id = self.summary_id, .summary_index = 0, .part = .{ .type = "summary_text", .text = content } });
        try self.responseEvent(a, "response.output_item.done", .{ .output_index = 0, .item = try self.summaryItem(a) });
    }
    fn fragment(self: *Exchange, a: A, part: Str) !void {
        if (part.len == 0) return;
        if (self.stream and self.text_bytes == 0) first_output(self.ctx);
        try self.finishSummary(a);
        self.text_bytes += part.len;
        if (self.down == self.up) return;
        if (!self.stream or self.down == .responses) {
            if (self.text_bytes > cap) return error.TooLarge;
            try self.full.appendSlice(heap, part);
        }
        if (!self.stream) return;
        try self.begin(a);
        switch (self.down) {
            .messages => {
                if (!self.has_text) try self.emit(a, "content_block_start", .{ .type = "content_block_start", .index = 0, .content_block = .{ .type = "text", .text = "" } });
                try self.emit(a, "content_block_delta", .{ .type = "content_block_delta", .index = 0, .delta = .{ .type = "text_delta", .text = part } });
            },
            .chat => try self.chat(a, .{ .content = part }),
            .responses => {
                if (!self.has_text) {
                    try self.responseEvent(a, "response.output_item.added", .{ .output_index = @as(usize, @intFromBool(self.summary.items.len != 0)), .item = .{ .id = self.id, .type = "message", .role = "assistant", .status = "in_progress", .content = [_]V{} } });
                    try self.responseEvent(a, "response.content_part.added", .{ .output_index = @as(usize, @intFromBool(self.summary.items.len != 0)), .item_id = self.id, .content_index = 0, .part = .{ .type = "output_text", .text = "", .annotations = [_]V{} } });
                }
                try self.responseEvent(a, "response.output_text.delta", .{ .output_index = @as(usize, @intFromBool(self.summary.items.len != 0)), .item_id = self.id, .content_index = 0, .delta = part });
            },
            .gemini => try self.emit(a, "", .{ .candidates = .{.{ .index = 0, .content = .{ .role = "model", .parts = .{.{ .text = part }} } }} }),
        }
        self.has_text = true;
    }
    fn collectTool(self: *Exchange, index: i64, id: Str, name: Str, args: Str) !void {
        if (self.stream and (name.len != 0 or args.len != 0)) first_output(self.ctx);
        if (self.down == self.up) return;
        if (index < 0 or index >= self.tools.len) return error.InvalidTool;
        self.tool_bytes += id.len + name.len + args.len;
        if (self.tool_bytes > 128 * 1024) return error.TooLarge;
        const t = &self.tools[@intCast(index)];
        const a = self.arena.allocator();
        if (id.len > 0) t.id = try a.dupe(u8, id);
        if (name.len > 0) t.name = try a.dupe(u8, name);
        try t.args.appendSlice(heap, args);
    }
    fn collectParts(self: *Exchange, a: A, parts: V) !void {
        for (p.items(parts), 0..) |part, i| {
            if (f(part, "text") == .string and f(part, "thought") == .null) {
                try self.fragment(a, s(part, "text"));
            } else if (eq(s(part, "type"), "tool_use") or f(part, "functionCall") != .null) {
                const c = try p.readCall(a, self.up, part);
                try self.collectTool(@intCast(i), c.id, c.name, c.args);
            } else if (self.up != self.down) return error.UnsupportedContent;
        }
    }
    fn terminal(self: *Exchange) void {
        self.done = true;
        if (self.stream) terminal_seen(self.ctx);
    }
    fn decode(self: *Exchange, raw: Str) !void {
        if (eq(raw, "[DONE]")) {
            if (self.up == .chat) self.terminal();
            return;
        }
        var scratch = @import("event_scratch.zig").Scope.begin();
        defer scratch.end();
        const a = scratch.allocator();
        const v = try p.parse(a, raw);
        const kind = s(v, "type");
        if (v != .object or f(v, "error") != .null or eq(kind, "error") or eq(kind, "response.failed")) return error.Upstream;
        self.usage(v);
        const idx = p.num(f(v, "index")) orelse 0;
        switch (self.up) {
            .chat => {
                const choices = f(v, "choices");
                if (self.up != self.down and (p.items(choices).len > 1 or (!self.stream and p.items(choices).len != 1))) return error.UnsupportedContent;
                const choice = p.first(choices);
                const msg = f(choice, if (self.stream) "delta" else "message");
                if (eq(s(choice, "finish_reason"), "length")) self.limited = true;
                try self.summaryDelta(a, s(msg, "reasoning_content"));
                if (f(msg, "content") == .array) try self.collectParts(a, f(msg, "content")) else try self.fragment(a, s(msg, "content"));
                for (p.items(f(msg, "tool_calls")), 0..) |call, i| {
                    const fun = f(call, "function");
                    try self.collectTool(p.num(f(call, "index")) orelse @intCast(i), s(call, "id"), s(fun, "name"), s(fun, "arguments"));
                }
            },
            .messages => {
                if (!self.stream) try self.collectParts(a, f(v, "content"));
                const block = f(v, "content_block");
                const delta = f(v, "delta");
                if (eq(kind, "content_block_start")) {
                    if (eq(s(block, "type"), "tool_use")) try self.collectTool(idx, s(block, "id"), s(block, "name"), "") else if (eq(s(block, "type"), "text")) try self.fragment(a, s(block, "text")) else if (self.down != self.up) return error.UnsupportedContent;
                }
                if (eq(kind, "content_block_delta")) {
                    if (eq(s(delta, "type"), "input_json_delta")) try self.collectTool(idx, "", "", s(delta, "partial_json")) else if (eq(s(delta, "type"), "text_delta")) try self.fragment(a, s(delta, "text")) else if (self.down != self.up) return error.UnsupportedContent;
                }
                if (eq(s(delta, "stop_reason"), "max_tokens") or eq(s(v, "stop_reason"), "max_tokens")) self.limited = true;
                if (eq(kind, "message_stop")) self.terminal();
            },
            .responses => {
                if (!self.stream) for (p.items(f(v, "output")), 0..) |item, i| {
                    if (eq(s(item, "type"), "function_call")) try self.collectTool(@intCast(i), s(item, "call_id"), s(item, "name"), s(item, "arguments")) else if (eq(s(item, "type"), "message")) try self.collectParts(a, f(item, "content")) else if (self.down != self.up) return error.UnsupportedContent;
                };
                if (eq(kind, "response.output_text.delta")) try self.fragment(a, s(v, "delta"));
                const item = f(v, "item");
                const index = p.num(f(v, "output_index")) orelse 0;
                if (eq(kind, "response.output_item.added") and eq(s(item, "type"), "function_call")) try self.collectTool(index, s(item, "call_id"), s(item, "name"), s(item, "arguments"));
                if (eq(kind, "response.function_call_arguments.delta")) try self.collectTool(index, "", "", s(v, "delta"));
                if (eq(kind, "response.completed") or eq(kind, "response.incomplete")) self.terminal();
                if (eq(kind, "response.incomplete") or eq(s(v, "status"), "incomplete")) self.limited = true;
            },
            .gemini => {
                const candidate = p.first(f(v, "candidates"));
                try self.collectParts(a, f(f(candidate, "content"), "parts"));
                if (s(candidate, "finishReason").len != 0) self.terminal();
                if (eq(s(candidate, "finishReason"), "MAX_TOKENS")) self.limited = true;
            },
        }
    }
    fn line(self: *Exchange, raw: Str) !void {
        const line_bytes = std.mem.trimEnd(u8, raw, "\r");
        if (line_bytes.len == 0) {
            if (self.data.items.len != 0) try self.decode(self.data.items);
            self.data.clearRetainingCapacity();
        } else if (std.mem.startsWith(u8, line_bytes, "data:")) {
            if (self.data.items.len + line_bytes.len > cap) return error.TooLarge;
            if (self.data.items.len != 0) try self.data.append(heap, '\n');
            try self.data.appendSlice(heap, std.mem.trimStart(u8, line_bytes[5..], " "));
        }
    }
    fn feed(self: *Exchange, chunk: Str) !void {
        var left = chunk;
        while (left.len > 0) {
            const end = if (self.stream) std.mem.indexOfScalar(u8, left, '\n') orelse left.len else left.len;
            if (self.pending.items.len + end > cap) return error.TooLarge;
            try self.pending.appendSlice(heap, left[0..end]);
            if (end == left.len) break;
            try self.line(self.pending.items);
            self.pending.clearRetainingCapacity();
            left = left[end + 1 ..];
        }
    }
    fn flush(self: *Exchange) !void {
        if (self.output.items.len != 0 and !converted_write(self.ctx, self.output.items.ptr, self.output.items.len)) return error.TooLarge;
        self.output.clearRetainingCapacity();
    }
    fn render(self: *Exchange, a: A) !void {
        try self.begin(a);
        const input = self.input orelse self.estimate;
        const output = self.tokens();
        const usage_obj = .{ .input_tokens = input, .output_tokens = output, .total_tokens = input + output };
        const content: Str = self.full.items;
        var parts = p.arr(a);
        if (self.summary.items.len != 0) {
            try self.finishSummary(a);
            try p.add(&parts, try self.summaryItem(a));
        }
        const has_text = content.len > 0 or self.has_text;
        if (self.down == .messages and has_text) {
            if (self.stream) try self.emit(a, "content_block_stop", .{ .type = "content_block_stop", .index = 0 }) else try p.add(&parts, try p.val(a, .{ .type = "text", .text = content }));
        }
        if (self.down == .gemini and content.len > 0) try p.add(&parts, try p.val(a, .{ .text = content }));
        if (self.down == .responses and has_text) {
            const part = .{ .type = "output_text", .text = content, .annotations = [_]V{} };
            const msg = .{ .type = "message", .id = self.id, .role = "assistant", .content = .{part}, .status = "completed" };
            try p.add(&parts, try p.val(a, msg));
            if (self.stream) {
                try self.responseEvent(a, "response.output_text.done", .{ .output_index = @as(usize, @intFromBool(self.summary.items.len != 0)), .content_index = 0, .item_id = self.id, .text = content });
                try self.responseEvent(a, "response.content_part.done", .{ .output_index = @as(usize, @intFromBool(self.summary.items.len != 0)), .content_index = 0, .item_id = self.id, .part = part });
                try self.responseEvent(a, "response.output_item.done", .{ .output_index = @as(usize, @intFromBool(self.summary.items.len != 0)), .item = msg });
            }
        }
        var n: usize = 0;
        for (&self.tools) |*tool| {
            if (tool.id.len == 0 and tool.name.len == 0 and tool.args.items.len == 0) continue;
            if (tool.id.len == 0 or tool.name.len == 0) return error.InvalidTool;
            const args: Str = if (tool.args.items.len == 0) "{}" else tool.args.items;
            if ((try p.parse(a, args)) != .object) return error.InvalidTool;
            const call = try p.callValue(a, self.down, .{ .id = tool.id, .name = tool.name, .args = args });
            try p.add(&parts, call);
            const index = n + @as(usize, @intFromBool(has_text)) + @as(usize, @intFromBool(self.summary.items.len != 0));
            if (self.stream) switch (self.down) {
                .chat => try self.chat(a, .{ .tool_calls = .{.{ .index = n, .id = tool.id, .type = "function", .function = .{ .name = tool.name, .arguments = args } }} }),
                .messages => {
                    try self.emit(a, "content_block_start", .{ .type = "content_block_start", .index = index, .content_block = .{ .type = "tool_use", .id = tool.id, .name = tool.name, .input = p.obj() } });
                    try self.emit(a, "content_block_delta", .{ .type = "content_block_delta", .index = index, .delta = .{ .type = "input_json_delta", .partial_json = args } });
                    try self.emit(a, "content_block_stop", .{ .type = "content_block_stop", .index = index });
                },
                .responses => {
                    try self.responseEvent(a, "response.output_item.added", .{ .output_index = index, .item = .{ .type = "function_call", .id = tool.id, .name = tool.name, .call_id = tool.id, .arguments = "" } });
                    try self.responseEvent(a, "response.function_call_arguments.delta", .{ .output_index = index, .item_id = tool.id, .delta = args });
                    try self.responseEvent(a, "response.function_call_arguments.done", .{ .output_index = index, .item_id = tool.id, .arguments = args });
                    try self.responseEvent(a, "response.output_item.done", .{ .output_index = index, .item = call });
                },
                .gemini => {},
            };
            n += 1;
        }
        const result = switch (self.down) {
            .chat => blk: {
                const stop: Str = if (self.limited) "length" else if (n > 0) "tool_calls" else "stop";
                const usage_chat = .{ .prompt_tokens = input, .completion_tokens = output, .total_tokens = input + output };
                if (self.stream) {
                    try self.emit(a, "", .{ .id = self.id, .object = "chat.completion.chunk", .model = self.model, .choices = .{.{ .index = 0, .delta = p.obj(), .finish_reason = stop }}, .usage = usage_chat });
                    try self.output.appendSlice(heap, "data: [DONE]\n\n");
                    return;
                }
                var message = try p.val(a, .{ .role = "assistant", .content = content });
                if (n > 0) try p.put(a, &message, "tool_calls", parts);
                break :blk try p.json(a, .{ .id = self.id, .object = "chat.completion", .model = self.model, .choices = .{.{ .index = 0, .message = message, .finish_reason = stop }}, .usage = usage_chat });
            },
            .messages => blk: {
                const stop: Str = if (self.limited) "max_tokens" else if (n > 0) "tool_use" else "end_turn";
                const u = .{ .input_tokens = input, .output_tokens = output };
                if (self.stream) {
                    try self.emit(a, "message_delta", .{ .type = "message_delta", .delta = .{ .stop_reason = stop, .stop_sequence = null }, .usage = u });
                    try self.emit(a, "message_stop", .{ .type = "message_stop" });
                    return;
                }
                break :blk try p.json(a, .{ .id = self.id, .type = "message", .role = "assistant", .model = self.model, .content = parts, .stop_reason = stop, .stop_sequence = null, .usage = u });
            },
            .responses => blk: {
                const status: Str = if (self.limited) "incomplete" else "completed";
                const result = .{ .id = self.id, .object = "response", .model = self.model, .status = status, .output = parts, .usage = usage_obj };
                if (self.stream) {
                    try self.responseEvent(a, if (self.limited) "response.incomplete" else "response.completed", .{ .response = result });
                    return;
                }
                break :blk try p.json(a, result);
            },
            .gemini => blk: {
                const stop: Str = if (self.limited) "MAX_TOKENS" else "STOP";
                const result = .{ .candidates = .{.{ .index = 0, .content = .{ .role = "model", .parts = parts }, .finishReason = stop }}, .usageMetadata = .{ .promptTokenCount = input, .candidatesTokenCount = output, .totalTokenCount = input + output } };
                if (self.stream) {
                    try self.emit(a, "", result);
                    return;
                }
                break :blk try p.json(a, result);
            },
        };
        try self.output.appendSlice(heap, result);
    }
    fn finish(self: *Exchange) !void {
        if (self.stream) {
            try self.feed("\n\n");
            if (!self.done) return error.Truncated;
        } else try self.decode(self.pending.items);
        if (self.down != self.up) {
            var arena = std.heap.ArenaAllocator.init(heap);
            defer arena.deinit();
            try self.render(arena.allocator());
            try self.flush();
        }
        if (self.track) self.record();
    }
    fn deinit(self: *Exchange) void {
        self.arena.deinit();
        self.pending.deinit(heap);
        self.data.deinit(heap);
        self.full.deinit(heap);
        std.crypto.secureZero(u8, self.summary.allocatedSlice());
        self.summary.deinit(heap);
        self.output.deinit(heap);
        for (&self.tools) |*t| t.args.deinit(heap);
        heap.destroy(self);
    }
};
export fn exchange_feed(x: *Exchange, data: [*]const u8, len: usize) bool {
    if (x.failed) return false;
    x.bytes += len;
    x.feed(data[0..len]) catch {
        x.failed = true;
        return false;
    };
    x.flush() catch {
        x.failed = true;
        return false;
    };
    return true;
}
export fn exchange_finish(x: *Exchange, ok: bool) bool {
    defer x.deinit();
    if (!ok) return false;
    // Only native non-streaming bodies are observed on a best-effort basis.
    // A stream must prove completion before HTTP can send its final chunk.
    const optional = !x.stream and x.down == x.up;
    if (x.failed) return optional;
    x.finish() catch return optional;
    return true;
}
