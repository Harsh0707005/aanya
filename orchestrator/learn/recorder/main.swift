// aanya_learn_rec: records a "teach aanya" demonstration.
//
//   aanya_learn_rec --out DIR [--fps 2] [--max-edge 1440] [--max-seconds 1800] [--no-mic]
//
// Writes into DIR:
//   screen.mp4    main display at a low frame rate (H.264), microphone audio muxed in
//   events.jsonl  one JSON object per line, each with t_ms since recording start:
//                 app / window / url changes, clicks (with the UI element under the
//                 pointer), scrolls, typed-text runs, keyboard shortcuts, warnings
//
// Protocol on stdout (one JSON object per line):
//   {"event":"ready","permissions":{...},"video":...}   recording has started
//   {"event":"stopped","duration_ms":...,"events":N}      finished cleanly
//   {"event":"error","error":"..."}                       could not record
// Stop by writing "stop" to stdin, or SIGINT / SIGTERM, or when --max-seconds elapses.
//
// PRIVACY: text typed into a secure field (password boxes) is never written —
// only "<redacted>" and its length. Clipboard contents are never read.

import Foundation
import AppKit
import ApplicationServices
import AVFoundation
import CoreGraphics
import ScreenCaptureKit
import Carbon

// MARK: - args / output

func arg(_ name: String) -> String? {
    let a = CommandLine.arguments
    if let i = a.firstIndex(of: name), i + 1 < a.count { return a[i + 1] }
    return nil
}
let outDir = URL(fileURLWithPath: arg("--out") ?? FileManager.default.currentDirectoryPath)
let fps = max(1, min(10, Int(arg("--fps") ?? "2") ?? 2))
let maxEdge = max(640, min(3840, Int(arg("--max-edge") ?? "1440") ?? 1440))
let maxSeconds = max(5.0, Double(arg("--max-seconds") ?? "1800") ?? 1800)
let wantMic = !CommandLine.arguments.contains("--no-mic")

let stdoutLock = NSLock()
func say(_ d: [String: Any]) {
    stdoutLock.lock(); defer { stdoutLock.unlock() }
    if let data = try? JSONSerialization.data(withJSONObject: d), let s = String(data: data, encoding: .utf8) {
        print(s); fflush(stdout)
    }
}

try? FileManager.default.createDirectory(at: outDir, withIntermediateDirectories: true)
let videoURL = outDir.appendingPathComponent("screen.mp4")
let eventsURL = outDir.appendingPathComponent("events.jsonl")
try? FileManager.default.removeItem(at: videoURL)
FileManager.default.createFile(atPath: eventsURL.path, contents: nil)
let eventsHandle = try! FileHandle(forWritingTo: eventsURL)

// MARK: - event log

var t0 = DispatchTime.now().uptimeNanoseconds
var eventCount = 0
let logQueue = DispatchQueue(label: "aanya.learn.log")
func tMs() -> Int { Int((DispatchTime.now().uptimeNanoseconds - t0) / 1_000_000) }
func log(_ type: String, _ fields: [String: Any]) {
    var d = fields
    d["type"] = type
    d["t_ms"] = tMs()
    logQueue.async {
        if let data = try? JSONSerialization.data(withJSONObject: d) {
            eventsHandle.write(data)
            eventsHandle.write("\n".data(using: .utf8)!)
            eventCount += 1
        }
    }
}

// MARK: - accessibility helpers

func axString(_ el: AXUIElement, _ attr: String) -> String? {
    var v: CFTypeRef?
    guard AXUIElementCopyAttributeValue(el, attr as CFString, &v) == .success, let val = v else { return nil }
    if let s = val as? String { return s }
    return nil
}

func isSecure(_ el: AXUIElement?) -> Bool {
    guard let el = el else { return false }
    let role = axString(el, kAXRoleAttribute) ?? ""
    let sub = axString(el, kAXSubroleAttribute) ?? ""
    return sub == "AXSecureTextField" || role == "AXSecureTextField"
}

func describe(_ el: AXUIElement?) -> [String: Any] {
    guard let el = el else { return [:] }
    var d: [String: Any] = [:]
    for (k, attr) in [("role", kAXRoleAttribute), ("subrole", kAXSubroleAttribute), ("title", kAXTitleAttribute),
                      ("label", kAXDescriptionAttribute), ("help", kAXHelpAttribute), ("placeholder", "AXPlaceholderValue")] {
        if let s = axString(el, attr), !s.isEmpty { d[k] = String(s.prefix(120)) }
    }
    if !isSecure(el), let v = axString(el, kAXValueAttribute), !v.isEmpty {
        d["value"] = String(v.prefix(120))
    }
    if isSecure(el) { d["secure"] = true }
    // Links carry their target, which is the most useful thing on a web page.
    var url: CFTypeRef?
    if AXUIElementCopyAttributeValue(el, kAXURLAttribute as CFString, &url) == .success, let u = url as? URL {
        d["url"] = u.absoluteString
    }
    return d
}

let systemWide = AXUIElementCreateSystemWide()

func focusedElement() -> AXUIElement? {
    var v: CFTypeRef?
    guard AXUIElementCopyAttributeValue(systemWide, kAXFocusedUIElementAttribute as CFString, &v) == .success,
          let el = v else { return nil }
    return (el as! AXUIElement)
}

func elementAt(_ p: CGPoint) -> AXUIElement? {
    var el: AXUIElement?
    guard AXUIElementCopyElementAtPosition(systemWide, Float(p.x), Float(p.y), &el) == .success else { return nil }
    return el
}

// MARK: - typing aggregation

final class Typing {
    var text = ""
    var count = 0          // keystrokes in this run (for redacted length)
    var secure = false
    var field: [String: Any] = [:]
    var lastAt = Date.distantPast

    func key(_ chars: String, focused: AXUIElement?) {
        if text.isEmpty && count == 0 {
            secure = isSecure(focused)
            field = describe(focused)
            field.removeValue(forKey: "value")
        } else if isSecure(focused) {
            secure = true
        }
        count += 1
        if !secure { text += chars }
        lastAt = Date()
    }
    func backspace() {
        if !text.isEmpty { text.removeLast() }
        lastAt = Date()
    }
    func flush(_ reason: String) {
        guard count > 0 else { return }
        if secure {
            log("typed", ["text": "<redacted>", "length": count, "secure": true, "field": field, "end": reason])
        } else if !text.isEmpty {
            log("typed", ["text": String(text.prefix(500)), "secure": false, "field": field, "end": reason])
        }
        text = ""; count = 0; secure = false; field = [:]
    }
}
let typing = Typing()

// MARK: - event tap (clicks, scrolls, keys)

var lastScrollAt = Date.distantPast
var tap: CFMachPort?

let callback: CGEventTapCallBack = { _, type, event, _ in
    if type == .tapDisabledByTimeout || type == .tapDisabledByUserInput {
        if let t = tap { CGEvent.tapEnable(tap: t, enable: true) }
        return Unmanaged.passUnretained(event)
    }
    switch type {
    case .leftMouseDown, .rightMouseDown:
        typing.flush("click")
        let p = event.location
        log("click", ["x": Int(p.x), "y": Int(p.y), "button": type == .leftMouseDown ? "left" : "right",
                      "clicks": event.getIntegerValueField(.mouseEventClickState),
                      "element": describe(elementAt(p))])
    case .scrollWheel:
        if Date().timeIntervalSince(lastScrollAt) > 1.0 {
            lastScrollAt = Date()
            let p = event.location
            log("scroll", ["x": Int(p.x), "y": Int(p.y),
                           "dy": event.getIntegerValueField(.scrollWheelEventDeltaAxis1)])
        }
    case .keyDown:
        let code = event.getIntegerValueField(.keyboardEventKeycode)
        let flags = event.flags
        if flags.contains(.maskCommand) || flags.contains(.maskControl) {
            // A shortcut: record the keys only, never what they copied/pasted.
            var len = 0
            var buf = [UniChar](repeating: 0, count: 4)
            event.keyboardGetUnicodeString(maxStringLength: 4, actualStringLength: &len, unicodeString: &buf)
            let ch = String(utf16CodeUnits: buf, count: len).lowercased()
            var mods: [String] = []
            if flags.contains(.maskCommand) { mods.append("cmd") }
            if flags.contains(.maskControl) { mods.append("ctrl") }
            if flags.contains(.maskAlternate) { mods.append("alt") }
            if flags.contains(.maskShift) { mods.append("shift") }
            typing.flush("shortcut")
            log("shortcut", ["keys": (mods + [ch.isEmpty ? "key\(code)" : ch]).joined(separator: "+")])
            break
        }
        switch code {
        case 36, 76: typing.flush("return"); log("key", ["key": "return"])
        case 48: typing.flush("tab"); log("key", ["key": "tab"])
        case 53: typing.flush("escape"); log("key", ["key": "escape"])
        case 51: typing.backspace()
        case 123, 124, 125, 126:
            typing.flush("arrow")
        default:
            var len = 0
            var buf = [UniChar](repeating: 0, count: 8)
            event.keyboardGetUnicodeString(maxStringLength: 8, actualStringLength: &len, unicodeString: &buf)
            let s = String(utf16CodeUnits: buf, count: len)
            if !s.isEmpty { typing.key(s, focused: focusedElement()) }
        }
    default: break
    }
    return Unmanaged.passUnretained(event)
}

func startTap() -> Bool {
    let mask: CGEventMask = (1 << CGEventType.leftMouseDown.rawValue) | (1 << CGEventType.rightMouseDown.rawValue)
        | (1 << CGEventType.scrollWheel.rawValue) | (1 << CGEventType.keyDown.rawValue)
    guard let t = CGEvent.tapCreate(tap: .cgSessionEventTap, place: .headInsertEventTap, options: .listenOnly,
                                    eventsOfInterest: mask, callback: callback, userInfo: nil) else { return false }
    tap = t
    let src = CFMachPortCreateRunLoopSource(kCFAllocatorDefault, t, 0)
    CFRunLoopAddSource(CFRunLoopGetMain(), src, .commonModes)
    CGEvent.tapEnable(tap: t, enable: true)
    return true
}

// MARK: - app / window / url watchers

let browsers: [String: String] = [
    "com.google.Chrome": "chrome", "com.google.Chrome.canary": "chrome", "com.brave.Browser": "chrome",
    "com.microsoft.edgemac": "chrome", "company.thebrowser.Browser": "chrome", "com.vivaldi.Vivaldi": "chrome",
    "com.apple.Safari": "safari",
]
var lastApp = ""
var lastWindow = ""
var pendingWindow: String?
var lastURL = ""
var urlWarned = false
let scriptQueue = DispatchQueue(label: "aanya.learn.applescript")

func frontApp() -> NSRunningApplication? { NSWorkspace.shared.frontmostApplication }

func pollFront() {
    guard let app = frontApp() else { return }
    let bid = app.bundleIdentifier ?? ""
    if bid != lastApp {
        lastApp = bid
        lastWindow = ""
        pendingWindow = nil
        typing.flush("app_change")
        log("app", ["bundle_id": bid, "name": app.localizedName ?? ""])
    }
    let axApp = AXUIElementCreateApplication(app.processIdentifier)
    var win: CFTypeRef?
    if AXUIElementCopyAttributeValue(axApp, kAXFocusedWindowAttribute as CFString, &win) == .success, let w = win {
        let title = axString(w as! AXUIElement, kAXTitleAttribute) ?? ""
        // A title must hold for two polls (~1 s) before it is logged: terminals and
        // some apps animate their titles (spinners, progress), which is noise.
        if title == lastWindow {
            pendingWindow = nil
        } else if title == pendingWindow {
            lastWindow = title
            pendingWindow = nil
            log("window", ["title": String(title.prefix(200)), "bundle_id": bid])
        } else {
            pendingWindow = title
        }
    }
    if typing.count > 0 && Date().timeIntervalSince(typing.lastAt) > 1.5 { typing.flush("pause") }
}

func pollURL() {
    guard let app = frontApp(), let bid = app.bundleIdentifier, let kind = browsers[bid] else { return }
    let src = kind == "safari"
        ? "tell application id \"\(bid)\" to get {URL, name} of current tab of front window"
        : "tell application id \"\(bid)\" to get {URL, title} of active tab of front window"
    scriptQueue.async {
        var err: NSDictionary?
        let res = NSAppleScript(source: src)?.executeAndReturnError(&err)
        guard err == nil, let r = res, r.numberOfItems >= 1 else {
            if !urlWarned { urlWarned = true; log("warning", ["what": "browser_url_unavailable", "bundle_id": bid,
                "hint": "allow Automation for the browser in System Settings > Privacy & Security"]) }
            return
        }
        let url = r.atIndex(1)?.stringValue ?? ""
        let title = r.numberOfItems >= 2 ? (r.atIndex(2)?.stringValue ?? "") : ""
        DispatchQueue.main.async {
            if !url.isEmpty && url != lastURL {
                lastURL = url
                log("url", ["url": url, "title": String(title.prefix(200)), "bundle_id": bid])
            }
        }
    }
}

// MARK: - screen + mic recording

final class Rec: NSObject, SCStreamDelegate, SCRecordingOutputDelegate {
    var stream: SCStream?
    var output: SCRecordingOutput?
    let finished = DispatchSemaphore(value: 0)
    var failure: String?

    func start() async throws {
        let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true)
        let mainID = CGMainDisplayID()
        guard let display = content.displays.first(where: { $0.displayID == mainID }) ?? content.displays.first else {
            throw NSError(domain: "aanya", code: 1, userInfo: [NSLocalizedDescriptionKey: "no display to record"])
        }
        let filter = SCContentFilter(display: display, excludingWindows: [])
        let cfg = SCStreamConfiguration()
        let w = Double(display.width), h = Double(display.height)
        let scale = min(1.0, Double(maxEdge) / max(w, h))
        cfg.width = Int((w * scale).rounded() / 2) * 2
        cfg.height = Int((h * scale).rounded() / 2) * 2
        cfg.minimumFrameInterval = CMTime(value: 1, timescale: CMTimeScale(fps))
        cfg.showsCursor = true
        cfg.capturesAudio = false
        cfg.captureMicrophone = wantMic
        let s = SCStream(filter: filter, configuration: cfg, delegate: self)
        let rc = SCRecordingOutputConfiguration()
        rc.outputURL = videoURL
        rc.outputFileType = .mp4
        rc.videoCodecType = .h264
        let o = SCRecordingOutput(configuration: rc, delegate: self)
        try s.addRecordingOutput(o)
        try await s.startCapture()
        stream = s; output = o
        say(["event": "capture_started", "width": cfg.width, "height": cfg.height, "display_points": [display.width, display.height]])
    }

    func stop() async {
        do { try await stream?.stopCapture() } catch { failure = "\(error)" }
        let sem = finished
        await withCheckedContinuation { (c: CheckedContinuation<Void, Never>) in
            DispatchQueue.global().async { _ = sem.wait(timeout: .now() + 10); c.resume() }
        }
    }

    func stream(_ stream: SCStream, didStopWithError error: Error) { failure = "\(error)"; finished.signal() }
    func recordingOutputDidFinishRecording(_ recordingOutput: SCRecordingOutput) { finished.signal() }
    func recordingOutput(_ recordingOutput: SCRecordingOutput, didFailWithError error: Error) {
        failure = "\(error)"; finished.signal()
    }
}

// MARK: - main

let perms: [String: Any] = [
    "screen_recording": CGPreflightScreenCaptureAccess(),
    "accessibility": AXIsProcessTrusted(),
    "input_monitoring": CGPreflightListenEventAccess(),
    "microphone": {
        switch AVCaptureDevice.authorizationStatus(for: .audio) {
        case .authorized: return "granted"
        case .denied: return "denied"
        case .restricted: return "restricted"
        default: return "not_determined"
        }
    }(),
]

if !CGPreflightScreenCaptureAccess() {
    _ = CGRequestScreenCaptureAccess()
    say(["event": "error", "error": "Screen Recording permission is not granted for the app that started aanya. Allow it in System Settings > Privacy & Security > Screen Recording, then try again.", "permissions": perms])
    exit(2)
}

let rec = Rec()
var stopping = false

func finish(_ reason: String) {
    if stopping { return }
    stopping = true
    Task {
        typing.flush("stop")
        log("stop", ["reason": reason])
        await rec.stop()
        let dur = tMs()
        logQueue.sync { try? eventsHandle.synchronize(); try? eventsHandle.close() }
        if let f = rec.failure, !FileManager.default.fileExists(atPath: videoURL.path) {
            say(["event": "error", "error": f])
            exit(1)
        }
        say(["event": "stopped", "duration_ms": dur, "events": eventCount, "video": videoURL.path,
             "events_path": eventsURL.path, "reason": reason, "warning": rec.failure as Any])
        exit(0)
    }
}

Task {
    do {
        try await rec.start()
    } catch {
        say(["event": "error", "error": "could not start screen recording: \(error)", "permissions": perms])
        exit(1)
    }
    t0 = DispatchTime.now().uptimeNanoseconds
    DispatchQueue.main.async {
        var p = perms
        let tapOK = startTap()
        p["event_tap"] = tapOK
        if !tapOK {
            log("warning", ["what": "input_events_unavailable",
                            "hint": "allow Accessibility and Input Monitoring for the app that started aanya"])
        }
        let screenSize = NSScreen.main?.frame.size ?? .zero
        log("start", ["screen_points": [Int(screenSize.width), Int(screenSize.height)], "fps": fps,
                      "permissions": p])
        pollFront()
        Timer.scheduledTimer(withTimeInterval: 0.5, repeats: true) { _ in pollFront() }
        Timer.scheduledTimer(withTimeInterval: 1.0, repeats: true) { _ in pollURL() }
        say(["event": "ready", "permissions": p, "video": videoURL.path, "events_path": eventsURL.path])
        DispatchQueue.main.asyncAfter(deadline: .now() + maxSeconds) { finish("max_duration") }
    }
}

// stdin "stop" (or EOF: the parent went away) ends the recording.
DispatchQueue.global().async {
    while let line = readLine() {
        if line.trimmingCharacters(in: .whitespaces).lowercased() == "stop" { break }
    }
    DispatchQueue.main.async { finish("stop") }
}
for sig in [SIGINT, SIGTERM] {
    signal(sig, SIG_IGN)
    let src = DispatchSource.makeSignalSource(signal: sig, queue: .main)
    src.setEventHandler { finish("signal") }
    src.resume()
    _ = Unmanaged.passRetained(src)
}

NSApplication.shared.setActivationPolicy(.prohibited)
RunLoop.main.run()
