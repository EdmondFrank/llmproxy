const std = @import("std");
pub fn build(b: *std.Build) void {
    const target = b.standardTargetOptions(.{});
    const optimize = b.standardOptimizeOption(.{});
    // Register before lazyDependency can return early on a clean checkout.
    const curl_prefix = b.option([]const u8, "curl-prefix", "Installation prefix of a poll-capable libcurl");
    const mod = b.createModule(.{ .root_source_file = b.path("src/main.zig"), .target = target, .optimize = optimize, .link_libc = true });
    const otpz = if (b.option([]const u8, "otpz", "Local otpz source override")) |src| local: {
        const module = b.createModule(.{ .root_source_file = b.path(src).path(b, "src/root.zig"), .target = target, .optimize = optimize });
        const options = b.addOptions();
        options.addOption(bool, "tls", false);
        module.addOptions("otpz_options", options);
        break :local module;
    } else (b.lazyDependency("otpz", .{ .target = target, .optimize = optimize }) orelse return).module("otpz");
    mod.addImport("otpz", otpz);
    if (target.result.os.tag == .macos) {
        mod.linkFramework("SystemConfiguration", .{});
        mod.linkFramework("CoreFoundation", .{});
    }
    mod.addCSourceFile(.{ .file = b.path("src/wireguard.c"), .flags = &.{ "-Wall", "-Wextra", "-Werror" } });
    mod.addCSourceFile(.{ .file = b.path("src/io.c"), .flags = &.{ "-Wall", "-Wextra", "-Werror" } });
    mod.addCSourceFile(.{ .file = b.path("src/redact.c"), .flags = &.{ "-Wall", "-Wextra", "-Werror" } });
    mod.linkSystemLibrary("libpcre2-8", .{ .use_pkg_config = .force });
    mod.addCSourceFile(.{ .file = b.path("src/usage.c"), .flags = &.{ "-Wall", "-Wextra", "-Werror" } });
    mod.addCSourceFile(.{ .file = b.path("src/admin.c"), .flags = &.{ "-Wall", "-Wextra", "-Werror" } });
    for ([_][]const u8{ "src/access.c", "src/dashboard/logs.c", "src/dashboard/history.c", "src/dashboard/analytics.c", "src/dashboard/http.c" }) |file| {
        mod.addCSourceFile(.{ .file = b.path(file), .flags = &.{ "-Wall", "-Wextra", "-Werror" } });
    }
    mod.linkSystemLibrary("libevent", .{ .use_pkg_config = .force });
    mod.linkSystemLibrary("sqlite3", .{});
    if (curl_prefix) |prefix| {
        mod.addIncludePath(.{ .cwd_relative = b.pathJoin(&.{ prefix, "include" }) });
        mod.addLibraryPath(.{ .cwd_relative = b.pathJoin(&.{ prefix, "lib" }) });
        mod.linkSystemLibrary("curl", .{ .use_pkg_config = .no });
    } else mod.linkSystemLibrary("curl", .{});
    const exe = b.addExecutable(.{ .name = "llmproxy", .root_module = mod });
    b.installArtifact(exe);
    const test_cmd = b.addSystemCommand(&.{"python3"});
    test_cmd.addFileArg(b.path("test.py"));
    test_cmd.addArtifactArg(exe);
    const tests = b.step("test", "Local integration tests");
    tests.dependOn(&test_cmd.step);
    const scratch_tests = b.addTest(.{ .root_module = b.createModule(.{
        .root_source_file = b.path("src/event_scratch.zig"),
        .target = target,
        .optimize = optimize,
        .link_libc = true,
    }) });
    tests.dependOn(&b.addRunArtifact(scratch_tests).step);
    const gateway = b.addSystemCommand(&.{"python3"});
    gateway.addFileArg(b.path("tests/gateway.py"));
    gateway.addArtifactArg(exe);
    tests.dependOn(&gateway.step);
    const pipeline = b.addSystemCommand(&.{"python3"});
    pipeline.addFileArg(b.path("tests/pipeline.py"));
    pipeline.addArtifactArg(exe);
    tests.dependOn(&pipeline.step);
    const protocols = b.addSystemCommand(&.{"python3"});
    protocols.addFileArg(b.path("tests/protocols.py"));
    protocols.addArtifactArg(exe);
    tests.dependOn(&protocols.step);
    const control = b.addSystemCommand(&.{"python3"});
    control.addFileArg(b.path("tests/control.py"));
    control.addArtifactArg(exe);
    tests.dependOn(&control.step);
    const dashboard = b.addSystemCommand(&.{"python3"});
    dashboard.addFileArg(b.path("tests/dashboard.py"));
    dashboard.addArtifactArg(exe);
    tests.dependOn(&dashboard.step);
    const integrations = b.addSystemCommand(&.{"python3"});
    integrations.addFileArg(b.path("tests/integrations.py"));
    integrations.addArtifactArg(exe);
    tests.dependOn(&integrations.step);
}
