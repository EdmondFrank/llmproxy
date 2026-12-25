const std = @import("std");
const Str = []const u8;
const Alloc = std.mem.Allocator;
pub fn eq(a: Str, b: Str) bool {
    return std.mem.eql(u8, a, b);
}
extern fn getenv(key: [*:0]const u8) ?[*:0]const u8;

pub const Endpoint = enum(u8) { chat, responses, messages, gemini };
pub const Pricing = struct { input_per_million: f64 = 0, output_per_million: f64 = 0 };

pub const Transport = struct {
    max_connections: u32 = 128,
    connect_timeout_ms: u32 = 8000,
    request_timeout_ms: u32 = 600000,
    idle_timeout_ms: u32 = 120000,
    proxy: ?Str = null,
    allow_insecure_http: bool = false,
    fn validate(self: Transport) !void {
        if (self.max_connections == 0 or self.max_connections > 768 or self.connect_timeout_ms == 0 or self.request_timeout_ms == 0 or self.idle_timeout_ms == 0 or self.request_timeout_ms > 86400000 or self.connect_timeout_ms > 86400000 or self.idle_timeout_ms > 86400000) return error.InvalidTransport;
        if (self.proxy) |url| {
            const start: usize = if (std.mem.startsWith(u8, url, "https://")) 8 else if (std.mem.startsWith(u8, url, "http://")) 7 else return error.InvalidProxy;
            const authority = url[start..];
            const i = std.mem.indexOfScalar(u8, authority, ':') orelse return error.InvalidProxy;
            if (i == 0 or url.len > 1024) return error.InvalidProxy;
            for (authority[0..i]) |ch| if (!std.ascii.isAlphanumeric(ch) and ch != '-' and ch != '.') return error.InvalidProxy;
            for (authority[i + 1 ..]) |ch| if (!std.ascii.isDigit(ch)) return error.InvalidProxy;
            const port = std.fmt.parseInt(u16, authority[i + 1 ..], 10) catch return error.InvalidProxy;
            if (port == 0) return error.InvalidProxy;
        }
    }
};
pub const Header = struct { name: Str, value: Str };
pub const Transform = struct {
    name: Str,
    provider: ?Str = null,
    model: Str = "*",
    endpoint: ?Endpoint = null,
    set: []const Field = &.{},
    defaults: []const Field = &.{},
    remove: []const Str = &.{},
    map_roles: []const Role = &.{},
    headers: []const Header = &.{},
    restore_reasoning: bool = false,
    normalize_temperature: bool = false,
    fill_tool_content: bool = false,
    pub const Field = struct { name: Str, value: std.json.Value };
    pub const Role = struct { from: Str, to: Str };
    fn validate(self: Transform) !void {
        try checkPattern(self.model);
        for (self.headers) |h| {
            if (!allowedHeader(h.name) or h.value.len == 0 or h.value.len > 1024) return error.InvalidHeader;
            for (h.value) |ch| if (ch < 32 or ch > 126) return error.InvalidHeader;
        }
        for (self.map_roles) |r| if (!validRole(r.from) or !validRole(r.to)) return error.InvalidRole;
        for (self.remove) |name| if (!validField(name)) return error.InvalidField;
        for ([_][]const Field{ self.set, self.defaults }) |fields| for (fields) |field| {
            if (!validField(field.name)) return error.InvalidField;
            switch (field.value) {
                .integer, .float, .bool, .string, .null => {},
                else => return error.InvalidFieldValue,
            }
        };
    }
    fn validRole(role: Str) bool {
        return eq(role, "developer") or eq(role, "system") or eq(role, "user") or eq(role, "assistant");
    }
    fn validField(name: Str) bool {
        for ([_]Str{ "model", "messages", "input", "instructions", "system", "tools", "stream", "api_key", "authorization" }) |reserved| if (std.ascii.eqlIgnoreCase(reserved, name)) return false;
        return validId(name);
    }
    fn allowedHeader(name: Str) bool {
        for ([_]Str{ "x-package-id", "x-package", "x-failover-enabled", "openai-beta", "anthropic-beta", "x-client-request-id", "openai-organization", "openai-project" }) |allowed| if (std.ascii.eqlIgnoreCase(name, allowed)) return true;
        return false;
    }
};
pub const Breaker = struct { failures: u16 = 5, cooldown_ms: u32 = 30000 };
pub const Limits = struct { requests_per_minute: u32 = 0, requests_per_day: u32 = 0, tokens_per_day: u64 = 0, budget_usd_per_day: f64 = 0 };
pub const Provider = struct {
    breaker: Breaker = .{},
    redact: bool = true,
    transport: Transport = .{},
    name: Str,
    base_url: Str,
    protocol: enum { openai, anthropic, responses, gemini },
    convert: bool = false,
    pricing: ?Pricing = null,
    pool: ?Str = null,
    models: []const Str,
    pub fn target(self: Provider, ep: Endpoint) Endpoint {
        return switch (self.protocol) {
            .anthropic => .messages,
            .gemini => .gemini,
            .responses => .responses,
            .openai => if (ep == .responses and !self.convert) .responses else .chat,
        };
    }
    pub fn supports(self: Provider, endpoint: Endpoint) bool {
        return self.convert or self.target(endpoint) == endpoint;
    }
};
pub const Route = struct {
    requested_model: ?Str = null,
    strategy: enum { priority, weighted, latency } = .priority,
    weight: u16 = 1,
    name: Str,
    provider: Str,
    model: Str = "*",
    client: ?Str = null,
    endpoint: ?Endpoint = null,
    priority: i32 = 0,
    min_tokens: u32 = 0,
};
pub const Alias = struct { name: Str, model: Str };
pub const Client = struct { limits: Limits = .{}, name: Str, secret: Str, models: []const Str };
pub const Credential = struct { name: Str, secret: Str, billing: enum { token, request } = .token, weight: f64 = 1 };
pub const Pool = struct { cooldown_ms: u32 = 30000, name: Str, strategy: enum { priority, minimum_cost, round_robin } = .priority, credentials: []const Credential };
const Sections = struct {
    providers: []const Provider = &.{},
    transforms: []const Transform = &.{},
    aliases: []const Alias = &.{},
    routes: []const Route = &.{},
    clients: []const Client = &.{},
    credential_pools: []const Pool = &.{},
};
const Dashboard = struct { enabled: bool = false, port: u16 = 9072, wireguard: bool = false };
const Document = struct { dashboard: Dashboard = .{}, admin_socket: ?Str = null, drain_timeout_ms: u32 = 10000, usage_db: ?Str = null, access_log: bool = false, version: u32, server: struct { unix_socket: Str = "", http_port: ?u16 = null, wireguard: ?struct { service_id: Str, address: Str } = null }, include: []const Str = &.{}, gateway: Sections };

pub fn match(pattern: Str, name: Str) bool {
    if (std.mem.endsWith(u8, pattern, "*")) return std.mem.startsWith(u8, name, pattern[0 .. pattern.len - 1]);
    return eq(pattern, name);
}
pub fn allows(patterns: []const Str, name: Str) bool {
    for (patterns) |pat| if (match(pat, name)) return true;
    return false;
}
fn validId(s: Str) bool {
    if (s.len == 0 or s.len > 256) return false;
    for (s) |ch| if (!std.ascii.isAlphanumeric(ch) and std.mem.indexOfScalar(u8, "._-/:+", ch) == null) return false;
    return true;
}
fn checkPattern(p: Str) !void {
    if (eq(p, "*")) return;
    if (!validId(if (std.mem.endsWith(u8, p, "*")) p[0 .. p.len - 1] else p)) return error.InvalidPattern;
}
fn checkModels(models: []const Str) !void {
    if (models.len == 0 or models.len > 1024) return error.InvalidModelList;
    for (models) |m| try checkPattern(m);
}
fn unique(entries: anytype) !void {
    if (entries.len > 1024) return error.TooManyEntries;
    for (entries, 0..) |item, i| {
        if (!validId(item.name)) return error.InvalidName;
        for (entries[0..i]) |prev| if (eq(item.name, prev.name)) return error.DuplicateName;
    }
}
fn checkUrl(url: Str, allow_insecure_http: bool) !void {
    const local = std.mem.startsWith(u8, url, "http://127.0.0.1:");
    const http = std.mem.startsWith(u8, url, "http://");
    if (!local and !std.mem.startsWith(u8, url, "https://") and !(http and allow_insecure_http)) return error.InsecureOrigin;
    const rest = url[if (http) @as(usize, 7) else 8..];
    const slash = std.mem.indexOfScalar(u8, rest, '/') orelse return error.InvalidBaseUrl;
    const host = rest[0..slash];
    if (host.len == 0 or host[0] == ':' or url.len > 1024 or url[url.len - 1] == '/') return error.InvalidBaseUrl;
    for (host) |ch| if (!std.ascii.isAlphanumeric(ch) and ch != '.' and ch != '-' and ch != ':') return error.InvalidBaseUrl;
    if (std.mem.indexOfScalar(u8, host, ':')) |i| {
        const port = std.fmt.parseInt(u16, host[i + 1 ..], 10) catch return error.InvalidPort;
        if (port == 0) return error.InvalidPort;
        for (host[i + 1 ..]) |ch| if (!std.ascii.isDigit(ch)) return error.InvalidPort;
    }
    var segments = std.mem.splitScalar(u8, rest[slash + 1 ..], '/');
    while (segments.next()) |seg| if (!validId(seg) or eq(seg, ".") or eq(seg, "..")) return error.InvalidBaseUrl;
}
fn checkRef(ref: Str) !void {
    if (!std.mem.startsWith(u8, ref, "env:") or ref.len <= 4 or ref.len > 128 or std.ascii.isDigit(ref[4])) return error.InvalidSecretReference;
    for (ref[4..]) |ch| if (!std.ascii.isUpper(ch) and !std.ascii.isDigit(ch) and ch != '_') return error.InvalidSecretReference;
}
fn resolve(a: Alloc, ref: Str) !Str {
    const key = try a.dupeSentinel(u8, ref[4..], 0);
    const value = std.mem.span(getenv(key.ptr) orelse return error.MissingCredential);
    if (value.len == 0 or value.len > 4096) return error.InvalidCredential;
    for (value) |ch| if (ch < 33 or ch > 126) return error.InvalidCredential;
    return value;
}
fn digest(value: Str) [32]u8 {
    var hash: [32]u8 = undefined;
    std.crypto.hash.sha2.Sha256.hash(value, &hash, .{});
    return hash;
}
const RuntimePool = struct { keys: []const Str, cursor: std.atomic.Value(usize) = .init(0) };
pub const Config = struct {
    socket: [:0]const u8,
    admin_socket: ?[:0]const u8 = null,
    drain_timeout_ms: u32 = 10000,
    source: Str = "",
    access_log: bool = false,
    usage_db: ?[:0]const u8 = null,
    port: u16,
    dashboard_port: ?u16 = null,
    dashboard_wireguard: bool = false,
    wg_service: [:0]const u8 = "",
    wg_address: u32 = 0,
    data: Sections,
    hashes: []const [32]u8 = &.{},
    runtime: []RuntimePool = &.{},
    pub fn provider(self: Config, name: Str) ?Provider {
        for (self.data.providers) |p| if (eq(p.name, name)) return p;
        return null;
    }
    pub fn client(self: Config, name: Str) ?Client {
        for (self.data.clients) |c| if (eq(c.name, name)) return c;
        return null;
    }
    pub fn authenticate(self: Config, value: Str) !Client {
        const candidate = digest(value);
        var found: ?Client = null;
        for (self.hashes, 0..) |h, i| if (std.crypto.timing_safe.eql([32]u8, h, candidate)) {
            found = self.data.clients[i];
        };
        return found orelse error.Unauthorized;
    }
    pub fn poolIndex(self: Config, name: Str) ?usize {
        for (self.data.credential_pools, 0..) |p, i| if (eq(p.name, name)) return i;
        return null;
    }
    pub fn choose(self: Config, idx: usize, tokens: u32, dispatch: bool) usize {
        const pool = self.data.credential_pools[idx];
        switch (pool.strategy) {
            .priority => return 0,
            .round_robin => return if (dispatch) self.runtime[idx].cursor.fetchAdd(1, .monotonic) % pool.credentials.len else 0,
            .minimum_cost => {
                var best: usize = 0;
                var cost = std.math.inf(f64);
                for (pool.credentials, 0..) |key, i| {
                    const price = if (key.billing == .token) key.weight * @as(f64, @floatFromInt(tokens)) else key.weight;
                    if (price < cost or (price == cost and key.billing == .request and pool.credentials[best].billing == .token)) {
                        best = i;
                        cost = price;
                    }
                }
                return best;
            },
        }
    }
    fn validate(self: Config) !void {
        const g = self.data;
        if (self.socket.len == 0 and self.port == 0) return error.MissingListener;
        if (self.socket.len != 0 and (self.socket.len < 2 or self.socket[0] != '/' or self.socket.len >= 104 or std.mem.indexOfScalar(u8, self.socket, 0) != null)) return error.InvalidSocket;
        if (g.clients.len == 0 or g.providers.len == 0 or g.routes.len == 0) return error.IncompleteGateway;
        inline for (@typeInfo(Sections).@"struct".field_names) |field| try unique(@field(g, field));
        for (g.clients, 0..) |c, i| {
            for (g.clients[0..i]) |other| if (eq(other.secret, c.secret)) return error.DuplicateClientToken;
            if (!std.math.isFinite(c.limits.budget_usd_per_day) or c.limits.budget_usd_per_day < 0) return error.InvalidBudget;
            try checkRef(c.secret);
            try checkModels(c.models);
        }
        for (g.credential_pools) |pool| {
            if (pool.cooldown_ms == 0) return error.InvalidCooldown;
            if (pool.credentials.len == 0) return error.EmptyPool;
            try unique(pool.credentials);
            for (pool.credentials) |k| {
                try checkRef(k.secret);
                if (!std.math.isFinite(k.weight) or k.weight <= 0 or k.weight > 1e15) return error.InvalidWeight;
                for (g.clients) |c| if (eq(c.secret, k.secret)) return error.SharedClientCredential;
            }
        }
        for (g.providers) |p| {
            if (p.breaker.failures == 0 or p.breaker.cooldown_ms == 0) return error.InvalidBreaker;
            try checkUrl(p.base_url, p.transport.allow_insecure_http);
            try p.transport.validate();
            if (p.pricing) |price| for ([_]f64{ price.input_per_million, price.output_per_million }) |rate| {
                if (!std.math.isFinite(rate) or rate < 0 or rate > 1e9) return error.InvalidPrice;
            };
            try checkModels(p.models);
            if (p.pool) |name| {
                if (self.poolIndex(name) == null) return error.UnknownPool;
            } else if (!std.mem.startsWith(u8, p.base_url, "http://127.0.0.1:")) return error.MissingPool;
        }
        for (g.aliases) |alias| {
            if (!validId(alias.model)) return error.InvalidModel;
            for (g.aliases) |other| if (eq(alias.model, other.name)) return error.AliasChain;
            for (g.providers) |p| {
                if (allows(p.models, alias.model)) break;
            } else return error.UnknownModel;
        }
        for (g.transforms) |rule| {
            try rule.validate();
            if (rule.provider) |name| if (self.provider(name) == null) return error.UnknownProvider;
        }
        for (g.routes) |r| {
            if (r.weight == 0) return error.InvalidWeight;
            try checkPattern(r.model);
            if (r.requested_model) |requested| if (!validId(requested)) return error.InvalidModel;
            const p = self.provider(r.provider) orelse return error.UnknownProvider;
            if (r.client) |name| if (self.client(name) == null) return error.UnknownClient;
            if (r.endpoint) |ep| if (!p.supports(ep)) return error.UnsupportedProtocol;
        }
    }
    fn bind(self: *Config, a: Alloc) !void {
        const dashboard_hash = if (self.dashboard_port != null) blk: {
            const value = try resolve(a, "env:LLMPROXY_DASHBOARD_TOKEN");
            if (value.len < 32 or value.len > 256) return error.InvalidDashboardCredential;
            break :blk digest(value);
        } else null;
        const hashes = try a.alloc([32]u8, self.data.clients.len);
        for (self.data.clients, 0..) |c, i| {
            const token = try resolve(a, c.secret);
            if (token.len < 24) return error.WeakClientCredential;
            hashes[i] = digest(token);
            if (dashboard_hash) |d| if (std.crypto.timing_safe.eql([32]u8, d, hashes[i])) return error.SharedDashboardCredential;
            for (hashes[0..i]) |old| if (std.crypto.timing_safe.eql([32]u8, old, hashes[i])) return error.DuplicateClientToken;
        }
        self.hashes = hashes;
        self.runtime = try a.alloc(RuntimePool, self.data.credential_pools.len);
        for (self.data.credential_pools, 0..) |pool, i| {
            const keys = try a.alloc(Str, pool.credentials.len);
            for (pool.credentials, 0..) |cred, j| {
                keys[j] = try resolve(a, cred.secret);
                const h = digest(keys[j]);
                if (dashboard_hash) |d| if (std.crypto.timing_safe.eql([32]u8, d, h)) return error.SharedDashboardCredential;
                for (hashes) |client_hash| if (std.crypto.timing_safe.eql([32]u8, h, client_hash)) return error.SharedClientCredential;
            }
            self.runtime[i] = .{ .keys = keys };
        }
    }
};

// Zig's typed JSON reader also accepts quoted numbers and numeric enum tags.
// Refuse these implicit conversions for the versioned configuration contract.
fn checkTypes(comptime T: type, value: std.json.Value) error{InvalidFieldType}!void {
    if (T == std.json.Value) return;
    switch (@typeInfo(T)) {
        .bool => if (value != .bool) return error.InvalidFieldType,
        .@"struct" => |info| {
            if (value != .object) return error.InvalidFieldType;
            inline for (info.field_names, info.field_types) |name, Field| {
                if (value.object.get(name)) |child| try checkTypes(Field, child);
            }
        },
        .pointer => |ptr| {
            if (ptr.child == u8) {
                if (value != .string) return error.InvalidFieldType;
            } else {
                if (value != .array) return error.InvalidFieldType;
                for (value.array.items) |child| try checkTypes(ptr.child, child);
            }
        },
        .optional => |opt| try checkTypes(opt.child, value),
        .@"enum" => if (value != .string) return error.InvalidFieldType,
        .int => if (value != .integer) return error.InvalidFieldType,
        .float => if (value != .float and value != .integer) return error.InvalidFieldType,
        else => @compileError("missing field validator"),
    }
}
fn parse(comptime T: type, a: Alloc, raw: Str) !T {
    var scratch = std.heap.ArenaAllocator.init(std.heap.c_allocator);
    defer scratch.deinit();
    const value = try std.json.parseFromSliceLeaky(std.json.Value, scratch.allocator(), raw, .{});
    try checkTypes(T, value);
    return std.json.parseFromSliceLeaky(T, a, raw, .{});
}

pub fn load(a: Alloc, io: std.Io, path: Str, bind_keys: bool) !Config {
    const root = std.fs.path.dirname(path) orelse ".";
    const data = try std.Io.Dir.cwd().readFileAlloc(io, path, a, .limited(1 << 20));
    const doc = try parse(Document, a, data);
    if (doc.version != 1) return error.UnknownVersion;
    if (doc.include.len > 32) return error.TooManyIncludes;
    var g = doc.gateway;
    var total = data.len;
    for (doc.include) |file| {
        if (!std.mem.endsWith(u8, file, ".json") or file[0] == '/' or std.mem.indexOf(u8, file, "..") != null or std.mem.indexOfScalar(u8, file, 0) != null) return error.InvalidInclude;
        const sub = try std.fs.path.join(a, &.{ root, file });
        const raw = try std.Io.Dir.cwd().readFileAlloc(io, sub, a, .limited(1 << 20));
        total += raw.len;
        if (total > 4 << 20) return error.ConfigTooLarge;
        const extra = try parse(Sections, a, raw);
        inline for (@typeInfo(Sections).@"struct".field_names) |field| {
            const value = &@field(g, field);
            const addition = @field(extra, field);
            if (addition.len > 0) value.* = try std.mem.concat(a, @TypeOf(addition[0]), &.{ value.*, addition });
        }
    }
    if (doc.server.http_port == 0) return error.InvalidPort;
    var cfg = Config{ .port = doc.server.http_port orelse 0, .socket = try a.dupeSentinel(u8, doc.server.unix_socket, 0), .data = g };
    if (doc.server.wireguard) |wg| {
        if (@import("builtin").os.tag != .macos or cfg.port == 0 or wg.service_id.len != 36) return error.InvalidWireGuard;
        for (wg.service_id, 0..) |c, i| {
            switch (i) {
                8, 13, 18, 23 => if (c != '-') return error.InvalidWireGuard,
                else => if (!std.ascii.isHex(c)) return error.InvalidWireGuard,
            }
        }
        cfg.wg_service = try a.dupeSentinel(u8, wg.service_id, 0);
        var octets = std.mem.splitScalar(u8, wg.address, '.');
        for (0..4) |_| {
            const part = octets.next() orelse return error.InvalidWireGuard;
            if (part.len == 0 or part.len > 3 or (part.len > 1 and part[0] == '0')) return error.InvalidWireGuard;
            for (part) |c| if (!std.ascii.isDigit(c)) return error.InvalidWireGuard;
            const value = std.fmt.parseInt(u8, part, 10) catch return error.InvalidWireGuard;
            cfg.wg_address = (cfg.wg_address << 8) | value;
        }
        const ip = cfg.wg_address;
        const private = ip >> 24 == 10 or ip >> 20 == 0xac1 or ip >> 16 == 0xc0a8;
        if (octets.next() != null or !private or ip & 255 == 0 or ip & 255 == 255) return error.InvalidWireGuard;
    }
    if (doc.usage_db) |db| {
        if (db.len < 2 or db[0] != '/' or std.mem.indexOfScalar(u8, db, 0) != null or eq(db, cfg.socket)) return error.InvalidDatabase;
        cfg.usage_db = try a.dupeSentinel(u8, db, 0);
    }
    if (doc.access_log and cfg.usage_db == null) return error.InvalidDatabase;
    if (doc.dashboard.port == 0) return error.InvalidPort;
    if (doc.dashboard.wireguard and (!doc.dashboard.enabled or cfg.wg_address == 0)) return error.InvalidWireGuard;
    cfg.dashboard_wireguard = doc.dashboard.wireguard;
    if (doc.dashboard.enabled) {
        if (cfg.usage_db == null) return error.NoUsageDatabase;
        if (doc.dashboard.port == cfg.port) return error.InvalidListener;
        cfg.dashboard_port = doc.dashboard.port;
    }
    cfg.access_log = doc.access_log;
    cfg.source = path;
    if (doc.drain_timeout_ms > 300000) return error.InvalidDrainTimeout;
    cfg.drain_timeout_ms = doc.drain_timeout_ms;
    if (doc.admin_socket) |socket| {
        if (socket.len < 2 or socket.len >= 104 or socket[0] != '/' or std.mem.indexOfScalar(u8, socket, 0) != null or eq(socket, cfg.socket) or eq(socket, cfg.usage_db orelse "")) return error.InvalidAdminSocket;
        cfg.admin_socket = try a.dupeSentinel(u8, socket, 0);
    }
    try cfg.validate();
    if (bind_keys) try cfg.bind(a);
    return cfg;
}
