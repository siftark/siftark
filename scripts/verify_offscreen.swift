// Read-only WindowServer check for the isolated Metal renderer. No images, window
// titles, process names, user input or identifiers from other applications are saved.
import AppKit
import CoreGraphics
import Darwin
import Foundation

func fail(_ message: String) -> Never {
    FileHandle.standardError.write(Data((message + "\n").utf8))
    exit(2)
}

#if CLIPPER_PROBE
// A separately compiled verifier for one fixed stdio script. The desktop executable
// is never a candidate. Start with a new home, no signing/account environment.
guard CommandLine.arguments.count == 3 else {
    fail("Supply the signed app directory and a fresh evidence path.")
}
let bundle = URL(fileURLWithPath: CommandLine.arguments[1]).resolvingSymlinksInPath()
let output = URL(fileURLWithPath: CommandLine.arguments[2])
let exe = bundle.appendingPathComponent("Contents/Resources/runtime/bin/python3")
let check = URL(fileURLWithPath: "scripts/clipper/check_host.py").standardizedFileURL
let fm = FileManager.default
guard bundle.lastPathComponent == "Siftark.app",
      exe.resolvingSymlinksInPath().path == exe.path,
      fm.isExecutableFile(atPath: exe.path),
      fm.isReadableFile(atPath: check.path),
      !fm.fileExists(atPath: output.path) else {
    fail("Expected the packaged CLI, the fixed clipper check and an unused output file.")
}
let home = fm.temporaryDirectory.appendingPathComponent("clip-host-" + UUID().uuidString)
try fm.createDirectory(at: home, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
let env = ["HOME": home.path, "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
           "TMPDIR": fm.temporaryDirectory.path, "HF_HUB_OFFLINE": "1",
           "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1",
           "FASTEMBED_CACHE_PATH": bundle.appendingPathComponent("Contents/Resources/embeddings").path]
let runner = "Chrome native messaging CLI and stdio reader"
let testCase = "clipper-host"
#else
let env = ProcessInfo.processInfo.environment
guard CommandLine.arguments.count == 2,
      let capture = env["CLIP_NATIVE_QA"], capture.hasPrefix("/"),
      env["CLIP_NATIVE_QA_CASE"]?.isEmpty == false,
      env["CLIP_LIBRARY_ROOT"] != nil,
      env["CLIP_NATIVE_SAMPLE_ROOT"] == nil else {
    fail("Provide a headless test case, fresh output and temporary library.")
}
let output = URL(fileURLWithPath: capture + ".visibility.json")
let exe = URL(fileURLWithPath: CommandLine.arguments[1]).resolvingSymlinksInPath()
let marker = Data("HeadlessAppContext · TestPlatform · MetalHeadlessRenderer".utf8)
guard exe.lastPathComponent == "siftark-desktop",
      let program = try? Data(contentsOf: exe, options: [.mappedIfSafe]),
      program.range(of: marker) != nil,
      ["UI tests require the headless ui-test build.", "gpui_platform_macos",
       "activateIgnoringOtherApps:", "makeKeyAndOrderFront:"].allSatisfy({
          program.range(of: Data($0.utf8)) == nil
      }),
      !FileManager.default.fileExists(atPath: capture),
      !FileManager.default.fileExists(atPath: output.path) else {
    fail("Refusing a desktop build, unknown runner or occupied evidence path.")
}

let runner = "GPUI TestPlatform, offscreen Metal"
let testCase = env["CLIP_NATIVE_QA_CASE"]!
#endif

let workspace = NSWorkspace.shared
let center = workspace.notificationCenter
let child = Process()
child.executableURL = exe
child.environment = env
#if CLIPPER_PROBE
child.currentDirectoryURL = home
child.arguments = ["-IBu", check.path]
if ProcessInfo.processInfo.environment["CLIP_VERIFY_PUBLIC_POST"] == "1" {
    child.arguments?.append("--public-post")
}
#endif
// Include the verifier itself, the GPUI runner, the stdio service and any
// local indexing workers. Keep only the identifiers of this test in memory.
var family: Set<pid_t> = [getpid()]
var childActivations = 0
var activationEvents = 0
var spaceEvents = 0
var treeOverflow = false
func observeFamily() {
    var pending = Array(family)
    while let parent = pending.popLast() {
        var pids = [pid_t](repeating: 0, count: 64)
        pids.withUnsafeMutableBytes { buffer in
            _ = proc_listchildpids(parent, buffer.baseAddress, Int32(buffer.count))
        }
        if pids.last != 0 { treeOverflow = true }
        for pid in pids where pid > 0 && family.insert(pid).inserted {
            pending.append(pid)
        }
    }
}
let active = center.addObserver(forName: NSWorkspace.didActivateApplicationNotification,
                                object: nil, queue: .main) { note in
    activationEvents += 1
    observeFamily()
    if let app = note.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication,
       family.contains(app.processIdentifier) {
        childActivations += 1
    }
}
let spaces = center.addObserver(forName: NSWorkspace.activeSpaceDidChangeNotification,
                                object: nil, queue: .main) { _ in spaceEvents += 1 }
struct Sample: Equatable {
    let owner: pid_t
    let front: CGWindowID?
}
var observations = 0
var visible = 0
var frontSamples = 0
var observedWindows = 0

func sample() -> Sample? {
    observeFamily()
    guard let owner = workspace.frontmostApplication?.processIdentifier,
          let windows = CGWindowListCopyWindowInfo([.optionAll, .excludeDesktopElements],
                kCGNullWindowID) as? [[String: Any]], !windows.isEmpty else { return nil }
    var front: CGWindowID?
    for w in windows {
        guard let app = w[kCGWindowOwnerPID as String] as? pid_t else { continue }
        let onScreen = w[kCGWindowIsOnscreen as String] as? Bool == true
        if family.contains(app) {
            observedWindows += 1
            if onScreen { visible += 1 }
        }
        if onScreen && app == owner && front == nil && w[kCGWindowLayer as String] as? Int == 0 {
            front = w[kCGWindowNumber as String] as? CGWindowID
        }
    }
    observations += 1
    if family.contains(owner) { frontSamples += 1 }
    return Sample(owner: owner, front: front)
}
guard let initial = sample(), observedWindows == 0, frontSamples == 0 else {
    fail("No passive WindowServer observation available.")
}
try child.run()
family.insert(child.processIdentifier)
var foregroundChanges = 0
var frontWindowChanges = 0
var unavailable = 0
var final = initial
let start = ProcessInfo.processInfo.systemUptime
repeat {
    if let current = sample() {
        if current.owner != final.owner { foregroundChanges += 1 }
        if current.front != final.front { frontWindowChanges += 1 }
        final = current
    } else {
        unavailable += 1
    }
    if (observedWindows + frontSamples + childActivations > 0 || treeOverflow) && child.isRunning {
        child.terminate()
        break
    }
    if ProcessInfo.processInfo.systemUptime - start > 150 && child.isRunning {
        child.terminate()
        break
    }
    RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.025))
} while child.isRunning
child.waitUntilExit()
RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.08))
if let last = sample() {
    if last.owner != final.owner { foregroundChanges += 1 }
    if last.front != final.front { frontWindowChanges += 1 }
    final = last
} else { unavailable += 1 }
center.removeObserver(active)
center.removeObserver(spaces)
let stable = initial.front != nil && final == initial && foregroundChanges == 0
    && frontWindowChanges == 0 && activationEvents == 0 && spaceEvents == 0 && unavailable == 0
// A person may keep using the Mac. Record session-wide activity separately.
// A successful run must also have observed at least the stdio child.
let ok = child.terminationStatus == 0 && observations > 2 && unavailable == 0
    && family.count >= 3 && !treeOverflow
    && visible == 0 && frontSamples == 0 && childActivations == 0 && observedWindows == 0
let record: [String: Any] = [
    "runner": runner,
    "case": testCase, "exit": child.terminationStatus,
    "test_process_count_including_guard": family.count, "process_list_overflow": treeOverflow,
    "session_front_unchanged": stable,
    "samples": observations, "sample_errors": unavailable,
    "test_window_samples_including_hidden": observedWindows, "on_screen": visible,
    "test_foreground_samples": frontSamples, "test_activation_events": childActivations,
    "same_foreground_app_before_after": initial.owner == final.owner,
    "same_front_window_before_after": initial.front == final.front && initial.front != nil,
    "foreground_app_changes": foregroundChanges, "front_window_changes": frontWindowChanges,
    "session_app_activations": activationEvents,
    "session_space_changes": spaceEvents, "passed": ok,
]
try JSONSerialization.data(withJSONObject: record, options: [.prettyPrinted, .sortedKeys])
    .write(to: output, options: .withoutOverwriting)
if !ok { exit(1) }
