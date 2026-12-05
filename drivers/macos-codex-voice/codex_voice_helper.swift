import Cocoa
import ApplicationServices
import CoreGraphics

private let bundleID = "com.openai.codex"
private let startLabels: Set<String> = ["开启语音聊天", "Start voice chat", "Start new voice chat"]
private let stopLabels: Set<String> = ["停止语音聊天", "Stop voice chat"]

private func emit(_ body: [String: Any], code: Int32 = 0) -> Never {
    let data = try! JSONSerialization.data(withJSONObject: body, options: [.sortedKeys])
    FileHandle.standardOutput.write(data)
    FileHandle.standardOutput.write(Data([10]))
    exit(code)
}

private func fail(_ reason: String) -> Never {
    emit(["status": "error", "reason": reason], code: 1)
}

private func now() -> Double { ProcessInfo.processInfo.systemUptime * 1000 }
private func pause(_ ms: Double) {
    guard ms > 0 else { return }
    let until = Date(timeIntervalSinceNow: ms / 1000)
    // NSRunningApplication caches active/running properties until a main run-loop turn.
    RunLoop.current.run(until: until)
    let remaining = until.timeIntervalSinceNow
    if remaining > 0 { Thread.sleep(forTimeInterval: remaining) }
}

private func attribute(_ element: AXUIElement, _ name: String) -> CFTypeRef? {
    var value: CFTypeRef?
    guard AXUIElementCopyAttributeValue(element, name as CFString, &value) == .success else { return nil }
    return value
}

private func elementAttribute(_ element: AXUIElement, _ name: String) -> AXUIElement? {
    guard let value = attribute(element, name), CFGetTypeID(value) == AXUIElementGetTypeID() else { return nil }
    return (value as! AXUIElement)
}

private func bounds(_ element: AXUIElement) -> CGRect? {
    guard let position = attribute(element, kAXPositionAttribute),
          let size = attribute(element, kAXSizeAttribute),
          CFGetTypeID(position) == AXValueGetTypeID(), CFGetTypeID(size) == AXValueGetTypeID() else { return nil }
    var point = CGPoint.zero
    var dimensions = CGSize.zero
    guard AXValueGetValue(position as! AXValue, .cgPoint, &point),
          AXValueGetValue(size as! AXValue, .cgSize, &dimensions),
          point.x.isFinite, point.y.isFinite, dimensions.width.isFinite, dimensions.height.isFinite else { return nil }
    return CGRect(origin: point, size: dimensions)
}

private struct Snapshot {
    let trusted: Bool
    let app: NSRunningApplication?
    var window: AXUIElement?
    var title: String?
    var button: AXUIElement?
    var label: String?
    var rect: CGRect?
    var visited = 0
    var searchMS = 0.0

    var state: String {
        if app == nil { return "not_running" }
        if let label = label {
            if stopLabels.contains(label) { return "active_voice" }
            if startLabels.contains(label) { return "idle" }
        }
        return "busy_or_missing"
    }

    var json: [String: Any] {
        ["trusted": trusted, "running": app != nil, "pid": app.map { $0.processIdentifier as Any } ?? NSNull(),
         "window_title": title as Any? ?? NSNull(), "state": state,
         "button_label": label as Any? ?? NSNull(),
         "bounds": rect.map { [$0.minX, $0.minY, $0.width, $0.height] as Any } ?? NSNull(),
         "search_ms": searchMS, "visited": visited]
    }
}

private func snapshot() -> Snapshot {
    let app = NSRunningApplication.runningApplications(withBundleIdentifier: bundleID).first
    var result = Snapshot(trusted: AXIsProcessTrusted(), app: app)
    guard result.trusted, let app = app else { return result }
    let root = AXUIElementCreateApplication(app.processIdentifier)
    result.window = elementAttribute(root, kAXFocusedWindowAttribute)
        ?? elementAttribute(root, kAXMainWindowAttribute)
    guard let window = result.window else { return result }
    result.title = attribute(window, kAXTitleAttribute) as? String
    let began = now()

    func search(_ element: AXUIElement, depth: Int) -> Bool {
        guard depth <= 40 else { return false }
        result.visited += 1
        if attribute(element, kAXRoleAttribute) as? String == kAXButtonRole {
            for name in [kAXDescriptionAttribute, kAXTitleAttribute] {
                if let label = attribute(element, name) as? String,
                   startLabels.contains(label) || stopLabels.contains(label) {
                    result.button = element
                    result.label = label
                    result.rect = bounds(element)
                    return true
                }
            }
        }
        let children = attribute(element, kAXChildrenAttribute) as? [AXUIElement] ?? []
        // The composer is at the end of the window tree. Avoid walking the transcript first.
        for child in children.reversed() {
            if search(child, depth: depth + 1) { return true }
        }
        return false
    }
    _ = search(window, depth: 0)
    result.searchMS = now() - began
    return result
}

private struct Options {
    let command: String
    var threadID: String?
    var timeoutMS = 15000.0
    var pollMS = 50.0
    var borrowMic = false
    var restoreMic = false
    var gatewayURL = "http://127.0.0.1:8767"
}

private func parseOptions() -> Options {
    let args = Array(CommandLine.arguments.dropFirst())
    guard let command = args.first, ["status", "start", "stop"].contains(command) else { fail("invalid_command") }
    var options = Options(command: command)
    var index = 1
    var seen = Set<String>()
    while index < args.count {
        let flag = args[index]
        guard seen.insert(flag).inserted else { fail("duplicate_option") }
        if flag == "--borrow-voice-mic" && command == "start" { options.borrowMic = true }
        else if flag == "--restore-mic" && command == "stop" { options.restoreMic = true }
        else {
            guard index + 1 < args.count else { fail("missing_option_value") }
            index += 1
            let value = args[index]
            switch flag {
            case "--thread-id" where command == "start":
                let pattern = "^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$"
                guard value.range(of: pattern, options: .regularExpression) != nil,
                      UUID(uuidString: value) != nil else { fail("invalid_thread_id") }
                options.threadID = value
            case "--timeout-ms" where command == "start":
                guard let ms = Double(value), ms.isFinite, (500...60000).contains(ms) else { fail("invalid_timeout") }
                options.timeoutMS = ms
            case "--poll-ms" where command == "start":
                guard let ms = Double(value), ms.isFinite, (1...1000).contains(ms) else { fail("invalid_poll") }
                options.pollMS = ms
            case "--gateway-url" where command != "status": options.gatewayURL = value
            default: fail("invalid_option")
            }
        }
        index += 1
    }
    // Native invocations must preserve the same loopback boundary as Python.
    guard let url = URLComponents(string: options.gatewayURL), url.scheme == "http",
          let host = url.host, ["127.0.0.1", "localhost", "::1", "[::1]"].contains(host),
          url.user == nil, url.password == nil, url.query == nil, url.fragment == nil,
          url.path.isEmpty || url.path == "/", (1...65535).contains(url.port ?? 80),
          !options.gatewayURL.contains(where: { $0.isWhitespace }) else { fail("invalid_gateway_url") }
    return options
}

private final class GatewayResult: @unchecked Sendable {
    private let lock = NSLock()
    private var succeeded = false
    func set(_ value: Bool) { lock.lock(); succeeded = value; lock.unlock() }
    func get() -> Bool { lock.lock(); defer { lock.unlock() }; return succeeded }
}

private final class NoRedirects: NSObject, URLSessionTaskDelegate, @unchecked Sendable {
    func urlSession(_ session: URLSession, task: URLSessionTask,
                    willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest, completionHandler: @escaping (URLRequest?) -> Void) {
        completionHandler(nil)
    }
}

private func systemInput(_ mode: String, options: Options) -> Bool {
    guard let token = ProcessInfo.processInfo.environment["AUDIO_USE_AGENT_TOKEN"], !token.isEmpty,
          token.utf8.allSatisfy({ (33...126).contains($0) }),
          let url = URL(string: options.gatewayURL.trimmingCharacters(in: CharacterSet(charactersIn: "/"))
                        + "/v1/desktop/system-input") else { return false }
    let config = URLSessionConfiguration.ephemeral
    config.connectionProxyDictionary = [:]
    config.httpShouldSetCookies = false
    config.urlCredentialStorage = nil
    config.timeoutIntervalForRequest = 5
    config.timeoutIntervalForResource = 5
    let session = URLSession(configuration: config, delegate: NoRedirects(), delegateQueue: nil)
    defer { session.invalidateAndCancel() }
    var request = URLRequest(url: url)
    request.httpMethod = "POST"
    request.setValue("Bearer " + token, forHTTPHeaderField: "Authorization")
    request.setValue("application/json", forHTTPHeaderField: "Content-Type")
    request.httpBody = try! JSONSerialization.data(withJSONObject: ["mode": mode])
    let semaphore = DispatchSemaphore(value: 0)
    let result = GatewayResult()
    let task = session.dataTask(with: request) { _, response, error in
        if error == nil, let response = response as? HTTPURLResponse {
            result.set((200...299).contains(response.statusCode))
        }
        semaphore.signal()
    }
    task.resume()
    guard semaphore.wait(timeout: .now() + 5.5) == .success else { return false }
    return result.get()
}

private func activate(_ app: NSRunningApplication) -> Bool {
    if !app.isActive {
        if #available(macOS 14.0, *) {
            _ = app.activate(options: [])
        } else {
            _ = app.activate(options: .activateIgnoringOtherApps)
        }
        pause(40)
        if !app.isActive, let url = URL(string: "codex://launch") {
            _ = NSWorkspace.shared.open(url)
        }
        let deadline = now() + 500
        while !app.isActive && now() < deadline {
            pause(25)
        }
        if app.isActive {
            // Allow Stage Manager / window raise animation to settle before reading bounds.
            pause(120)
        }
    }
    return app.isActive
}

private func click(_ rect: CGRect) -> Bool {
    let point = CGPoint(x: rect.midX, y: rect.midY)
    guard rect.width > 4, rect.height > 4,
          let source = CGEventSource(stateID: .combinedSessionState),
          let original = CGEvent(source: nil)?.location,
          let move = CGEvent(mouseEventSource: source, mouseType: .mouseMoved, mouseCursorPosition: point, mouseButton: .left),
          let down = CGEvent(mouseEventSource: source, mouseType: .leftMouseDown, mouseCursorPosition: point, mouseButton: .left),
          let up = CGEvent(mouseEventSource: source, mouseType: .leftMouseUp, mouseCursorPosition: point, mouseButton: .left),
          let restore = CGEvent(mouseEventSource: source, mouseType: .mouseMoved, mouseCursorPosition: original, mouseButton: .left) else { return false }
    down.setIntegerValueField(.mouseEventClickState, value: 1)
    up.setIntegerValueField(.mouseEventClickState, value: 1)
    move.post(tap: .cgSessionEventTap)
    pause(40)
    down.post(tap: .cgSessionEventTap)
    pause(45)
    up.post(tap: .cgSessionEventTap)
    pause(150)
    restore.post(tap: .cgSessionEventTap)
    return true
}

private func waitForVoice(_ active: Bool, timeoutMS: Double) -> Bool {
    let deadline = now() + timeoutMS
    repeat {
        let current = snapshot()
        // Loss of AX access is not evidence that a running Voice stopped.
        if current.trusted && ((current.state == "active_voice") == active) { return true }
        if now() >= deadline { break }
        pause(min(100, max(0, deadline - now())))
    } while true
    return false
}

private func start(_ options: Options) -> Never {
    let began = now()
    guard AXIsProcessTrusted() else { fail("accessibility_not_trusted") }
    if let threadID = options.threadID {
        guard NSWorkspace.shared.open(URL(string: "codex://threads/" + threadID)!) else { fail("could_not_open_thread") }
    } else {
        let current = snapshot()
        if let app = current.app { _ = activate(app) }
        let minimized = current.window.flatMap { attribute($0, kAXMinimizedAttribute) as? Bool } ?? false
        if current.window == nil || minimized {
            guard NSWorkspace.shared.open(URL(string: "codex://launch")!) else { fail("could_not_open_codex") }
        }
    }
    let deadline = began + options.timeoutMS
    var lastState = "busy_or_missing"
    while now() < deadline {
        var current = snapshot()
        lastState = current.state
        if current.state == "active_voice" {
            emit(["status": "already_active", "verified_active": true, "mic_borrowed": false,
                  "button_label": current.label ?? "", "elapsed_ms": now() - began])
        }
        if current.state == "idle", let rect = current.rect, rect.width > 4, rect.height > 4,
           let app = current.app, activate(app) {
            // Re-find and re-read once after activation: Stage Manager can move the window.
            current = snapshot()
            if current.state == "active_voice" {
                emit(["status": "already_active", "verified_active": true, "mic_borrowed": false,
                      "button_label": current.label ?? "", "elapsed_ms": now() - began])
            }
            if current.state == "idle", let fresh = current.rect, fresh.width > 4, fresh.height > 4,
               now() < deadline {
                var borrowed = false
                if options.borrowMic {
                    borrowed = systemInput("voice_mic", options: options)
                    guard borrowed else { fail("mic_borrow_failed") }
                }
                guard click(fresh) else {
                    if borrowed { _ = systemInput("restore", options: options) }
                    fail("click_failed")
                }
                let verified = waitForVoice(true, timeoutMS: 5000)
                emit(["status": "started", "verified_active": verified, "button_label": current.label ?? "",
                      "clicked_at": [fresh.midX, fresh.midY], "elapsed_ms": now() - began,
                      "search_ms": current.searchMS, "mic_borrowed": borrowed])
            }
        }
        pause(min(options.pollMS, max(0, deadline - now())))
    }
    emit(["status": "timeout", "elapsed_ms": now() - began, "last_state": lastState], code: 1)
}

private func stop(_ options: Options) -> Never {
    let began = now()
    let current = snapshot()
    guard current.state == "active_voice", let app = current.app else {
        let restored = options.restoreMic && systemInput("restore", options: options)
        emit(["status": "already_idle", "mic_restored": restored])
    }
    var method = "shortcut"
    var idle = false
    if activate(app) {
        // Re-check after focus changes. This shortcut starts a NEW thread when idle.
        let focused = snapshot()
        if focused.state != "active_voice" {
            idle = focused.trusted
        } else if let source = CGEventSource(stateID: .combinedSessionState),
                  let down = CGEvent(keyboardEventSource: source, virtualKey: 9, keyDown: true),
                  let up = CGEvent(keyboardEventSource: source, virtualKey: 9, keyDown: false) {
            down.flags = [.maskControl, .maskShift]
            up.flags = [.maskControl, .maskShift]
            down.post(tap: .cgSessionEventTap)
            pause(25)
            up.post(tap: .cgSessionEventTap)
            idle = waitForVoice(false, timeoutMS: 1500)
        }
        if !idle {
            let fresh = snapshot()
            if fresh.state == "active_voice", let rect = fresh.rect {
                method = "click"
                if click(rect) { idle = waitForVoice(false, timeoutMS: 1500) }
            }
        }
    }
    let restored = options.restoreMic && systemInput("restore", options: options)
    emit(["status": "stopped", "verified_idle": idle, "method": method,
          "mic_restored": restored, "elapsed_ms": now() - began])
}

private let options = parseOptions()
switch options.command {
case "status": emit(snapshot().json)
case "start": start(options)
case "stop": stop(options)
default: fail("invalid_command")
}
