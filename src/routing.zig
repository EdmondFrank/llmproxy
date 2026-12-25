const std = @import("std");
const cfg = @import("config.zig");
const eq = cfg.eq;
const Str = []const u8;
const Alloc = std.mem.Allocator;
const Value = std.json.Value;

pub const Variant = struct {
    base: Str,
    modifiers: ?Str = null,
    effort: ?Str = null,
    fn split(model: Str) Variant {
        const plain = Variant{ .base = model };
        if (!std.ascii.startsWithIgnoreCase(model, "qwen")) return plain;
        const sep = std.mem.indexOf(u8, model, "--") orelse return plain;
        const mods = model[sep + 2 ..];
        var result = Variant{ .base = model[0..sep], .modifiers = mods };
        var it = std.mem.splitScalar(u8, mods, '+');
        while (it.next()) |mod| {
            if (eq(mod, "think") or eq(mod, "no-think") or eq(mod, "keep-think") or eq(mod, "no-keep-think")) continue;
            if (eq(mod, "effort-low") or eq(mod, "effort-medium") or eq(mod, "effort-xhigh")) {
                result.effort = mod[7..];
            } else if (std.mem.startsWith(u8, mod, "kv-")) {
                const i = std.mem.indexOfScalar(u8, mod, '=') orelse return plain;
                if (i <= 3) return plain;
            } else return plain;
        }
        return result;
    }
    pub fn apply(self: Variant, a: Alloc, body: *Value) !void {
        try body.object.put(a, "model", .{ .string = self.base });
        const mods = self.modifiers orelse return;
        if (self.effort) |effort| try body.object.put(a, "reasoning_effort", .{ .string = effort });
        var kwargs = body.object.get("chat_template_kwargs") orelse Value{ .object = .empty };
        if (kwargs != .object) return error.MalformedRequest;
        var it = std.mem.splitScalar(u8, mods, '+');
        while (it.next()) |mod| {
            if (eq(mod, "think") or eq(mod, "no-think")) {
                const enable = eq(mod, "think");
                try kwargs.object.put(a, "enable_thinking", .{ .bool = enable });
                try kwargs.object.put(a, "preserve_thinking", .{ .bool = enable });
            } else if (eq(mod, "keep-think") or eq(mod, "no-keep-think")) {
                try kwargs.object.put(a, "preserve_thinking", .{ .bool = eq(mod, "keep-think") });
            } else if (std.mem.startsWith(u8, mod, "kv-")) {
                const i = std.mem.indexOfScalar(u8, mod, '=').?;
                const v = mod[i + 1 ..];
                const value: Value = if (eq(v, "true") or eq(v, "false")) .{ .bool = eq(v, "true") } else .{ .string = v };
                try kwargs.object.put(a, mod[3..i], value);
            }
        }
        if (kwargs.object.count() > 0) try body.object.put(a, "chat_template_kwargs", kwargs);
    }
};

pub fn resolve(config: cfg.Config, requested: Str) !Variant {
    if (requested.len == 0 or requested.len > 512) return error.InvalidModel;
    for (requested) |ch| if (ch < 33 or ch > 126) return error.InvalidModel;
    // Exact aliases win. A casing alias must also preserve Qwen modifiers.
    for (config.data.aliases) |alias| if (eq(alias.name, requested)) return Variant.split(alias.model);
    var variant = Variant.split(requested);
    if (variant.modifiers != null) {
        for (config.data.aliases) |alias| if (eq(alias.name, variant.base)) {
            if (!std.ascii.startsWithIgnoreCase(alias.model, "qwen") or Variant.split(alias.model).modifiers != null) return error.InvalidModel;
            variant.base = alias.model;
            break;
        };
    }
    return variant;
}

pub const Decision = struct { model: Variant, provider: cfg.Provider, route: Str, pool: ?usize, key: ?usize };

pub fn decide(config: cfg.Config, client: cfg.Client, requested: Str, endpoint: cfg.Endpoint, tokens: u32, dispatch: bool) !Decision {
    const variant = try resolve(config, requested);
    if (!cfg.allows(client.models, variant.base)) return error.Forbidden;
    var selected: ?cfg.Route = null;
    for (config.data.routes) |rule| {
        if (selected) |prev| if (prev.priority >= rule.priority) continue;
        if (rule.requested_model) |id| if (!eq(id, Variant.split(requested).base)) continue;
        if (rule.client) |name| if (!eq(name, client.name)) continue;
        if (rule.endpoint) |ep| if (ep != endpoint) continue;
        if (tokens < rule.min_tokens or !cfg.match(rule.model, variant.base)) continue;
        const provider = config.provider(rule.provider).?;
        if (!provider.supports(endpoint) or !cfg.allows(provider.models, variant.base)) continue;
        selected = rule;
    }
    const route = selected orelse return error.NoRoute;
    const provider = config.provider(route.provider).?;
    const pool = if (provider.pool) |name| config.poolIndex(name) else null;
    return .{ .model = variant, .route = route.name, .provider = provider, .pool = pool, .key = if (pool) |idx| config.choose(idx, tokens, dispatch) else null };
}
