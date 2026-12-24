//! Canonical messages and function calls for explicitly enabled conversion routes.
const std = @import("std");
const cfg = @import("config.zig");
const eq = cfg.eq;
pub const V = std.json.Value;
pub const Str = []const u8;
pub const A = std.mem.Allocator;
pub const Ep = cfg.Endpoint;
pub fn f(v: V, k: Str) V {
    return if (v == .object) v.object.get(k) orelse .null else .null;
}
pub fn s(v: V, k: Str) Str {
    const x = f(v, k);
    return if (x == .string) x.string else "";
}
pub fn items(v: V) []const V {
    return if (v == .array) v.array.items else &.{};
}
pub fn first(v: V) V {
    const values = items(v);
    return if (values.len > 0) values[0] else .null;
}
pub fn str(x: Str) V {
    return .{ .string = x };
}
pub fn obj() V {
    return .{ .object = .empty };
}
pub fn arr(a: A) V {
    return .{ .array = std.json.Array.init(a) };
}
pub fn add(v: *V, x: V) !void {
    try v.array.append(x);
}
pub fn put(a: A, v: *V, k: Str, x: V) !void {
    try v.object.put(a, k, x);
}
pub fn json(a: A, v: anytype) !Str {
    return std.json.Stringify.valueAlloc(a, v, .{});
}
pub fn parse(a: A, x: Str) !V {
    return std.json.parseFromSliceLeaky(V, a, x, .{ .parse_numbers = false });
}
pub fn val(a: A, data: anytype) !V {
    return parse(a, try json(a, data));
}
pub fn num(x: V) ?i64 {
    const n = switch (x) {
        .integer => x.integer,
        .number_string => std.fmt.parseInt(i64, x.number_string, 10) catch return null,
        else => return null,
    };
    return if (n >= 0 and n <= 1_000_000_000) n else null;
}
fn flatten(a: A, v: V) !Str {
    if (v == .string) return v.string;
    if (v == .null) return "";
    if (v != .array) return error.UnsupportedContent;
    var out: std.ArrayList(u8) = .empty;
    for (items(v)) |part| {
        if (f(part, "text") != .string or f(part, "thought") != .null) return error.UnsupportedContent;
        try out.appendSlice(a, s(part, "text"));
    }
    return out.items;
}
pub const Call = struct { id: Str, name: Str, args: Str };
pub fn readCall(a: A, ep: Ep, v: V) !Call {
    const inner = switch (ep) {
        .chat => f(v, "function"),
        .gemini => f(v, "functionCall"),
        else => v,
    };
    const name = s(inner, "name");
    if (name.len == 0) return error.InvalidTool;
    const id = if (ep == .gemini) s(inner, "id") else s(v, if (ep == .responses) "call_id" else "id");
    const args = switch (ep) {
        .messages => try json(a, f(v, "input")),
        .gemini => try json(a, f(inner, "args")),
        else => s(inner, "arguments"),
    };
    if (args.len == 0 or (id.len == 0 and ep != .gemini)) return error.InvalidTool;
    return .{ .id = if (id.len > 0) id else name, .name = name, .args = args };
}
pub fn callValue(a: A, ep: Ep, c: Call) !V {
    return switch (ep) {
        .chat => val(a, .{ .id = c.id, .type = "function", .function = .{ .name = c.name, .arguments = c.args } }),
        .responses => val(a, .{ .type = "function_call", .call_id = c.id, .name = c.name, .arguments = c.args }),
        .messages => val(a, .{ .type = "tool_use", .id = c.id, .name = c.name, .input = try parse(a, c.args) }),
        .gemini => val(a, .{ .functionCall = .{ .name = c.name, .args = try parse(a, c.args) } }),
    };
}
const Message = struct { role: Str, content: Str = "", id: Str = "", calls: std.ArrayList(Call) = .empty };
const Request = struct {
    messages: std.ArrayList(Message) = .empty,
    system: std.ArrayList(u8) = .empty,
    fn append(self: *Request, a: A, m: Message) !void {
        if (eq(m.role, "system") or eq(m.role, "developer")) {
            if (self.system.items.len > 0) try self.system.append(a, '\n');
            try self.system.appendSlice(a, m.content);
            return;
        }
        if (!eq(m.role, "assistant") and !eq(m.role, "user") and !eq(m.role, "tool")) return error.InvalidRole;
        try self.messages.append(a, m);
    }
    fn toolName(self: Request, id: Str) !Str {
        for (self.messages.items) |m| for (m.calls.items) |call| {
            if (eq(call.id, id)) return call.name;
        };
        return error.MissingToolCall;
    }
};
fn decode(a: A, ep: Ep, body: V) !Request {
    for ([_]Str{ "previous_response_id", "response_format", "parallel_tool_calls", "tool_choice", "thinking", "reasoning", "reasoning_effort", "chat_template_kwargs", "stop", "stop_sequences", "toolConfig", "safetySettings", "text" }) |k| if (f(body, k) != .null) return error.UnsupportedParameter;
    if (f(body, "n") != .null and num(f(body, "n")) != 1) return error.UnsupportedParameter;
    var r = Request{};
    const instructions = switch (ep) {
        .messages => f(body, "system"),
        .responses => f(body, "instructions"),
        .gemini => f(f(body, "systemInstruction"), "parts"),
        else => V.null,
    };
    if (instructions != .null) try r.append(a, .{ .role = "system", .content = try flatten(a, instructions) });
    const input = f(body, switch (ep) {
        .responses => "input",
        .gemini => "contents",
        else => "messages",
    });
    if (ep == .responses and input == .string) try r.append(a, .{ .role = "user", .content = input.string });
    for (items(input)) |msg| {
        const kind = s(msg, "type");
        if (ep == .responses and eq(kind, "function_call_output")) {
            try r.append(a, .{ .role = "tool", .id = s(msg, "call_id"), .content = try flatten(a, f(msg, "output")) });
            continue;
        }
        if (ep == .responses and eq(kind, "function_call")) {
            var m = Message{ .role = "assistant" };
            try m.calls.append(a, try readCall(a, ep, msg));
            try r.append(a, m);
            continue;
        }
        const role = s(msg, "role");
        var m = Message{ .role = if (ep == .gemini and eq(role, "model")) "assistant" else if (ep == .gemini and role.len == 0) "user" else role, .id = s(msg, "tool_call_id") };
        const content = f(msg, if (ep == .gemini) "parts" else "content");
        if (ep == .chat or ep == .responses or content == .string) {
            m.content = try flatten(a, content);
            for (items(f(msg, "tool_calls"))) |call| try m.calls.append(a, try readCall(a, .chat, call));
            if (f(msg, "reasoning_content") != .null or f(msg, "function_call") != .null) return error.UnsupportedContent;
            try r.append(a, m);
            continue;
        }
        var buf: std.ArrayList(u8) = .empty;
        for (items(content)) |part| {
            const typ = s(part, "type");
            if (eq(typ, "tool_use") or f(part, "functionCall") != .null) {
                try m.calls.append(a, try readCall(a, ep, part));
            } else if (eq(typ, "tool_result")) {
                try r.append(a, .{ .role = "tool", .id = s(part, "tool_use_id"), .content = try flatten(a, f(part, "content")) });
            } else if (f(part, "functionResponse") != .null) {
                const fr = f(part, "functionResponse");
                try r.append(a, .{ .role = "tool", .id = if (s(fr, "id").len == 0) s(fr, "name") else s(fr, "id"), .content = try json(a, f(fr, "response")) });
            } else if (f(part, "text") == .string and f(part, "thought") == .null) try buf.appendSlice(a, s(part, "text")) else return error.UnsupportedContent;
        }
        m.content = buf.items;
        if (m.content.len > 0 or m.calls.items.len > 0) try r.append(a, m);
    }
    if (r.messages.items.len == 0) return error.MissingInput;
    return r;
}
pub fn convert(a: A, body: V, from: Ep, to: Ep, model: Str, stream: bool) !V {
    const r = try decode(a, from, body);
    var result = obj();
    var messages = arr(a);
    if (to != .gemini) {
        try put(a, &result, "model", str(model));
        try put(a, &result, "stream", .{ .bool = stream });
    }
    const system = r.system.items;
    if (system.len != 0) switch (to) {
        .chat => try add(&messages, try val(a, .{ .role = "system", .content = system })),
        .messages => try put(a, &result, "system", str(system)),
        .responses => try put(a, &result, "instructions", str(system)),
        .gemini => try put(a, &result, "systemInstruction", try val(a, .{ .parts = .{.{ .text = system }} })),
    };
    for (r.messages.items) |m| {
        const tool = eq(m.role, "tool");
        if (tool and m.id.len == 0) return error.InvalidTool;
        var parts = arr(a);
        if (to == .chat) {
            var entry = try val(a, .{ .role = m.role, .content = m.content });
            if (tool) try put(a, &entry, "tool_call_id", str(m.id));
            for (m.calls.items) |c| try add(&parts, try callValue(a, to, c));
            if (items(parts).len != 0) try put(a, &entry, "tool_calls", parts);
            try add(&messages, entry);
        } else if (to == .responses) {
            if (tool) try add(&messages, try val(a, .{ .type = "function_call_output", .call_id = m.id, .output = m.content })) else if (m.content.len != 0) try add(&messages, try val(a, .{ .role = m.role, .content = m.content }));
            for (m.calls.items) |c| try add(&messages, try callValue(a, to, c));
        } else {
            if (tool) {
                if (to == .messages) try add(&parts, try val(a, .{ .type = "tool_result", .tool_use_id = m.id, .content = m.content })) else {
                    const name = try r.toolName(m.id);
                    try add(&parts, try val(a, .{ .functionResponse = .{ .name = name, .response = .{ .result = m.content } } }));
                }
            } else if (m.content.len > 0) try add(&parts, if (to == .messages) try val(a, .{ .type = "text", .text = m.content }) else try val(a, .{ .text = m.content }));
            for (m.calls.items) |c| try add(&parts, try callValue(a, to, c));
            const role: Str = if (tool) "user" else if (to == .gemini and eq(m.role, "assistant")) "model" else m.role;
            try add(&messages, if (to == .messages) try val(a, .{ .role = role, .content = parts }) else try val(a, .{ .role = role, .parts = parts }));
        }
    }
    try put(a, &result, switch (to) {
        .responses => "input",
        .gemini => "contents",
        else => "messages",
    }, messages);
    var tools = arr(a);
    for (items(f(body, "tools"))) |item| {
        const declarations = if (from == .gemini) items(f(item, "functionDeclarations")) else &[_]V{item};
        if (declarations.len == 0) return error.UnsupportedTool;
        for (declarations) |decl| {
            const t = if (from == .chat) f(decl, "function") else decl;
            const name = s(t, "name");
            const desc = s(t, "description");
            const schema = f(t, if (from == .messages) "input_schema" else "parameters");
            if (name.len == 0 or schema != .object) return error.InvalidTool;
            const fun = try val(a, .{ .name = name, .description = desc, .parameters = schema });
            try add(&tools, switch (to) {
                .chat => try val(a, .{ .type = "function", .function = fun }),
                .responses => try val(a, .{ .type = "function", .name = name, .description = desc, .parameters = schema }),
                .messages => try val(a, .{ .name = name, .description = desc, .input_schema = schema }),
                .gemini => fun,
            });
        }
    }
    if (items(tools).len != 0) try put(a, &result, "tools", if (to == .gemini) try val(a, .{.{ .functionDeclarations = tools }}) else tools);
    const settings = if (from == .gemini) f(body, "generationConfig") else body;
    var max = f(settings, switch (from) {
        .responses => "max_output_tokens",
        .gemini => "maxOutputTokens",
        else => "max_tokens",
    });
    if (max == .null) max = f(body, "max_completion_tokens");
    var params = obj();
    const out = if (to == .gemini) &params else &result;
    if (max != .null) try put(a, out, switch (to) {
        .responses => "max_output_tokens",
        .gemini => "maxOutputTokens",
        else => "max_tokens",
    }, max) else if (to == .messages) try put(a, out, "max_tokens", .{ .integer = 4096 });
    const temp = f(settings, "temperature");
    const top = f(settings, if (from == .gemini) "topP" else "top_p");
    if (temp != .null) try put(a, out, "temperature", temp);
    if (top != .null) try put(a, out, if (to == .gemini) "topP" else "top_p", top);
    if (to == .gemini) try put(a, &result, "generationConfig", params);
    if (to == .chat and stream) try put(a, &result, "stream_options", try val(a, .{ .include_usage = true }));
    return result;
}
