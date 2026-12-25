const std = @import("std");
const admin = @import("admin.zig");
const otp = @import("otpz");
const transport = @import("transport.zig");
extern fn usage_open(path: [*:0]const u8) bool;
extern fn access_open(path: [*:0]const u8) bool;
extern fn access_close() void;
extern fn usage_close() void;
extern fn start_listener(socket: ?[*:0]const u8, port: u16) c_int;
extern fn wg_refresh(service: [*:0]const u8, address: u32, port: u16) void;
extern fn wg_close() void;
extern fn stopping() bool;
extern fn workers_pending() bool;
extern fn request_stop() void;
extern fn shutdown_listener() void;
extern fn launch(index: c_uint) ?*anyopaque;
extern fn finished(handle: *anyopaque) bool;
extern fn release(handle: *anyopaque) void;

// Only worker lifecycle crosses the scheduler boundary. No request bytes in EDF.
const Worker = struct {
    pub const State = struct { handle: *anyopaque };
    pub const Args = struct { index: c_uint };
    pub const Request = enum { check };
    pub const Reply = bool;
    pub fn init(_: std.mem.Allocator, args: Args) !State {
        return .{ .handle = launch(args.index) orelse return error.ThreadStart };
    }
    pub fn handle_call(state: *State, _: *otp.gen_server.Context, _: otp.Pid, _: otp.Ref, _: Request) !otp.gen_server.CallAction(Reply) {
        if (finished(state.handle)) return error.WorkerExited;
        return .{ .reply = true };
    }
    pub fn deinit(state: *State, _: std.mem.Allocator) void {
        release(state.handle);
    }
};

comptime {
    _ = transport.prepare;
}

pub fn main(init: std.process.Init) !void {
    const action = @import("cli.zig").run(init) catch |err| {
        std.debug.print("llmproxy: {s} (see --help)\n", .{@errorName(err)});
        std.process.exit(2);
    };
    const socket: ?[*:0]const u8 = switch (action) {
        .exit => return,
        .legacy => null,
        .serve => |cfg| blk: {
            @import("gateway.zig").snapshot = cfg;
            break :blk cfg.socket.ptr;
        },
    };
    if (action == .serve) if (action.serve.usage_db) |db| {
        if (!usage_open(db.ptr)) return error.DatabaseOpen;
    };
    defer usage_close();
    if (action == .serve and action.serve.access_log and !access_open(action.serve.usage_db.?.ptr)) return error.AccessLogOpen;
    defer access_close();
    if (start_listener(socket, if (action == .serve) action.serve.port else 0) != 0) return error.CheckSocketAndOrigin;
    defer shutdown_listener();
    defer wg_close();
    try admin.init();
    defer admin.deinit();
    const dashboard = @import("dashboard.zig");
    const embedded = action == .serve and action.serve.dashboard_port != null;
    if (embedded) try dashboard.startEmbedded(action.serve);
    defer if (embedded) dashboard.dashboard_stop();
    defer @import("reasoning.zig").deinit();
    const node = try otp.Node.init(init.gpa, init.io, "llmproxy@127.0.0.1:0", .{});
    defer node.deinit();
    defer request_stop();
    const ids = [_][]const u8{ "io0", "io1", "io2", "io3" };
    var args: [ids.len]Worker.Args = undefined;
    var children: [ids.len]otp.supervisor.ChildSpec = undefined;
    for (&children, ids, 0..) |*child, id, i| {
        args[i] = .{ .index = @intCast(i) };
        child.* = otp.supervisor.ChildSpec.worker(Worker, &args[i]);
        child.id = id;
    }
    const app = otp.application.App{ .name = "llmproxy", .description = "Local LLM transport", .version = "0.1.0", .start_type = .temporary, .spec = .{ .strategy = .one_for_one, .max_restarts = 5, .max_seconds = 5, .children = &children } };
    try otp.application.ensureAllStarted(node, &.{app});
    defer otp.application.stop(node, app.name, 3000) catch {};
    defer request_stop();
    const top = otp.application.info(node, app.name).?.top.?;
    var round: u8 = 0;
    while (!stopping()) {
        if (admin.tick(init.io)) break;
        if (round == 0 and action == .serve and action.serve.wg_address != 0)
            wg_refresh(action.serve.wg_service.ptr, action.serve.wg_address, action.serve.port);
        try std.Io.sleep(init.io, .fromMilliseconds(25), .awake);
        round = (round + 1) % 80;
        if (round % 10 != 0 or !workers_pending()) continue;
        const infos = try otp.supervisor.whichChildren(top, init.gpa, 1000);
        defer init.gpa.free(infos);
        for (infos) |info| {
            defer init.gpa.free(info.id);
            if (info.pid) |pid| _ = otp.gen_server.Server(Worker).call(node, pid, .check, 500) catch false;
        }
    }
}
