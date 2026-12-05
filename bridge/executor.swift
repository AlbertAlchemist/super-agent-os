// agentos-computer —— 宿主侧的执行程序。
//
// 协议：MCP over stdio（换行分隔的 JSON-RPC 2.0），由 bridge.py 拉起并常驻。
// 所有操作走 **Accessibility API**，不是截图点坐标：
//   - 不抢用户的鼠标（set_value / AXPress 都是直接对控件下手）
//   - 不需要模型看图
//   - 窗口挪了、分辨率变了也还能定位
//
// 权限只能授给**持有进程的那个 App**（也就是你启动 bridge 的那个终端），
// 而且权限变更只对新启动的进程生效——改完要重启桥。

import AppKit
import ApplicationServices
import CoreGraphics
import Foundation

// ─────────────────────────────────────────────── 基础工具
let PROTOCOL_VERSION = "2025-06-18"
let MAX_NODES = 260          // 一次快照最多返回多少个节点
let MAX_DEPTH = 14

func axCopy(_ element: AXUIElement, _ attribute: String) -> CFTypeRef? {
    var value: CFTypeRef?
    guard AXUIElementCopyAttributeValue(element, attribute as CFString, &value) == .success
    else { return nil }
    return value
}

func axString(_ element: AXUIElement, _ attribute: String) -> String? {
    guard let value = axCopy(element, attribute) else { return nil }
    if let text = value as? String { return text.isEmpty ? nil : text }
    if let number = value as? NSNumber { return number.stringValue }
    return nil
}

func axChildren(_ element: AXUIElement) -> [AXUIElement] {
    (axCopy(element, kAXChildrenAttribute as String) as? [AXUIElement]) ?? []
}

func axPoint(_ element: AXUIElement, _ attribute: String) -> CGPoint? {
    guard let value = axCopy(element, attribute) else { return nil }
    var point = CGPoint.zero
    guard AXValueGetValue(value as! AXValue, .cgPoint, &point) else { return nil }
    return point
}

func axSize(_ element: AXUIElement, _ attribute: String) -> CGSize? {
    guard let value = axCopy(element, attribute) else { return nil }
    var size = CGSize.zero
    guard AXValueGetValue(value as! AXValue, .cgSize, &size) else { return nil }
    return size
}

struct ToolError: Error {
    let message: String
    let hint: String
    init(_ message: String, hint: String = "") {
        self.message = message
        self.hint = hint
    }
    var text: String { hint.isEmpty ? message : "\(message)\n\(hint)" }
}

// ─────────────────────────────────────────────── 找 App
func runningApps() -> [NSRunningApplication] {
    NSWorkspace.shared.runningApplications.filter {
        $0.activationPolicy != .prohibited && $0.bundleIdentifier != nil
    }
}

func findApp(_ token: String) throws -> NSRunningApplication {
    let needle = token.lowercased()
    let apps = runningApps()
    // bundle id 优先——本地化的应用名在日文/中文系统上完全对不上
    if let hit = apps.first(where: { $0.bundleIdentifier?.lowercased() == needle }) {
        return hit
    }
    if let hit = apps.first(where: { ($0.localizedName ?? "").lowercased() == needle }) {
        return hit
    }
    if let hit = apps.first(where: {
        ($0.bundleIdentifier ?? "").lowercased().hasSuffix("." + needle)
    }) { return hit }
    let sample = apps.compactMap { $0.bundleIdentifier }.prefix(14).joined(separator: ", ")
    throw ToolError(
        "'\(token)' is not running.",
        hint: "Open it first with computer_open_app, and always address apps by bundle id. "
            + "Running now: \(sample)"
    )
}

// ─────────────────────────────────────────────── 快照
final class Snapshot {
    struct Node {
        let ref: String
        let role: String
        let title: String?
        let value: String?
        let identifier: String?
        let enabled: Bool
        let point: CGPoint?
        let size: CGSize?
        let depth: Int
        let element: AXUIElement
    }

    var nodes: [Node] = []
    var truncated = false

    // AppKit 复用的 _NS:61 这类 id 满窗口都是，不能当锚点
    static func usableIdentifier(_ raw: String?) -> String? {
        guard let raw, !raw.isEmpty else { return nil }
        if raw.hasPrefix("_NS:") { return nil }
        return raw
    }

    func walk(_ element: AXUIElement, ref: String, depth: Int) {
        if nodes.count >= MAX_NODES { truncated = true; return }
        if depth > MAX_DEPTH { truncated = true; return }

        let role = axString(element, kAXRoleAttribute as String) ?? "AXUnknown"
        let title = axString(element, kAXTitleAttribute as String)
            ?? axString(element, kAXDescriptionAttribute as String)
        var value = axString(element, kAXValueAttribute as String)
        if let text = value, text.count > 160 {
            value = String(text.prefix(160)) + "…"
        }
        let enabled = (axCopy(element, kAXEnabledAttribute as String) as? Bool) ?? true

        nodes.append(Node(
            ref: ref,
            role: role,
            title: title,
            value: value,
            identifier: Snapshot.usableIdentifier(
                axString(element, kAXIdentifierAttribute as String)),
            enabled: enabled,
            point: axPoint(element, kAXPositionAttribute as String),
            size: axSize(element, kAXSizeAttribute as String),
            depth: depth,
            element: element
        ))

        for (index, child) in axChildren(element).enumerated() {
            walk(child, ref: "\(ref).\(index)", depth: depth + 1)
        }
    }

    func render() -> String {
        var lines: [String] = []
        for node in nodes {
            let indent = String(repeating: "  ", count: min(node.depth, 10))
            var parts = ["\(indent)[\(node.ref)] \(node.role)"]
            if let title = node.title { parts.append("\"\(title)\"") }
            if let value = node.value, value != node.title { parts.append("value=\"\(value)\"") }
            if let identifier = node.identifier { parts.append("id=\(identifier)") }
            if !node.enabled { parts.append("(disabled)") }
            lines.append(parts.joined(separator: " "))
        }
        if truncated {
            lines.append("… (tree truncated: too many elements; act on what you can see, "
                         + "or open a smaller window)")
        }
        return lines.joined(separator: "\n")
    }
}

func snapshot(of app: NSRunningApplication) throws -> (Snapshot, [String: Any]) {
    let appElement = AXUIElementCreateApplication(app.processIdentifier)
    let windows = (axCopy(appElement, kAXWindowsAttribute as String) as? [AXUIElement]) ?? []
    guard !windows.isEmpty else {
        throw ToolError(
            "\(app.localizedName ?? "the app") has no window right now.",
            hint: "Open a document or press the app's New shortcut first."
        )
    }
    let shot = Snapshot()
    for (index, window) in windows.enumerated() {
        shot.walk(window, ref: "w\(index)", depth: 0)
    }
    var windowInfo: [String: Any] = [:]
    if let origin = axPoint(windows[0], kAXPositionAttribute as String) {
        windowInfo["x"] = Int(origin.x)
        windowInfo["y"] = Int(origin.y)
    }
    if let size = axSize(windows[0], kAXSizeAttribute as String) {
        windowInfo["width"] = Int(size.width)
        windowInfo["height"] = Int(size.height)
    }
    windowInfo["title"] = axString(windows[0], kAXTitleAttribute as String) ?? ""
    return (shot, windowInfo)
}

// ─────────────────────────────────────────── 元素定位
// identity 优先，像素最后：identifier → role+title → 树上的路径 → 坐标
func locate(_ shot: Snapshot, target: String) throws -> Snapshot.Node {
    let needle = target.trimmingCharacters(in: .whitespaces)
    if needle.isEmpty { throw ToolError("empty target") }

    if let hit = shot.nodes.first(where: { $0.identifier == needle }) { return hit }
    if let hit = shot.nodes.first(where: { $0.ref == needle }) { return hit }

    // role+title，例如 "AXButton:保存" 或 "AXTextArea"
    if needle.contains(":") {
        let parts = needle.split(separator: ":", maxSplits: 1).map(String.init)
        if let hit = shot.nodes.first(where: {
            $0.role == parts[0] && ($0.title == parts[1] || $0.value == parts[1])
        }) { return hit }
    }
    if let hit = shot.nodes.first(where: { $0.title == needle }) { return hit }
    if let hit = shot.nodes.first(where: { $0.role == needle }) { return hit }
    if let hit = shot.nodes.first(where: {
        ($0.title ?? "").localizedCaseInsensitiveContains(needle)
    }) { return hit }

    let candidates = shot.nodes.prefix(24).map { node -> String in
        let title = node.title.map { " \"\($0)\"" } ?? ""
        return "[\(node.ref)] \(node.role)\(title)"
    }.joined(separator: "; ")
    throw ToolError(
        "no element matches '\(target)'.",
        hint: "Take a fresh computer_app_state and use one of its [refs], an id=, "
            + "or an exact title. Visible now: \(candidates)"
    )
}

// ─────────────────────────────────────────────── 动作
func activate(_ app: NSRunningApplication) {
    app.activate(options: [])
    usleep(220_000)
}

func clickElement(_ node: Snapshot.Node) throws {
    // 先试 AXPress——它不动鼠标，也不受窗口遮挡影响
    if AXUIElementPerformAction(node.element, kAXPressAction as CFString) == .success { return }
    guard let point = node.point, let size = node.size else {
        throw ToolError("that element cannot be pressed and has no position to click.")
    }
    clickPoint(CGPoint(x: point.x + size.width / 2, y: point.y + size.height / 2))
}

func clickPoint(_ point: CGPoint) {
    let source = CGEventSource(stateID: .combinedSessionState)
    let down = CGEvent(mouseEventSource: source, mouseType: .leftMouseDown,
                       mouseCursorPosition: point, mouseButton: .left)
    let up = CGEvent(mouseEventSource: source, mouseType: .leftMouseUp,
                     mouseCursorPosition: point, mouseButton: .left)
    down?.post(tap: .cghidEventTap)
    usleep(60_000)
    up?.post(tap: .cghidEventTap)
    usleep(120_000)
}

let KEY_CODES: [String: CGKeyCode] = [
    "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8, "v": 9,
    "b": 11, "q": 12, "w": 13, "e": 14, "r": 15, "y": 16, "t": 17, "1": 18, "2": 19,
    "3": 20, "4": 21, "6": 22, "5": 23, "=": 24, "9": 25, "7": 26, "-": 27, "8": 28,
    "0": 29, "]": 30, "o": 31, "u": 32, "[": 33, "i": 34, "p": 35, "return": 36,
    "enter": 36, "l": 37, "j": 38, "'": 39, "k": 40, ";": 41, "\\": 42, ",": 43,
    "/": 44, "n": 45, "m": 46, ".": 47, "tab": 48, "space": 49, "`": 50,
    "delete": 51, "backspace": 51, "escape": 53, "esc": 53,
    "left": 123, "right": 124, "down": 125, "up": 126,
    "f1": 122, "f2": 120, "f3": 99, "f4": 118, "f5": 96, "f6": 97,
    "home": 115, "end": 119, "pageup": 116, "pagedown": 121,
]

func pressKey(_ combo: String) throws {
    var flags: CGEventFlags = []
    var keyName = ""
    for raw in combo.lowercased().split(separator: "+").map(String.init) {
        switch raw {
        case "cmd", "command", "super", "meta": flags.insert(.maskCommand)
        case "shift": flags.insert(.maskShift)
        case "alt", "option", "opt": flags.insert(.maskAlternate)
        case "ctrl", "control": flags.insert(.maskControl)
        case "fn": flags.insert(.maskSecondaryFn)
        default: keyName = raw
        }
    }
    guard let code = KEY_CODES[keyName] else {
        throw ToolError(
            "unknown key '\(keyName)' in '\(combo)'.",
            hint: "Use things like super+n, cmd+s, shift+tab, return, escape, up. "
                + "Known keys: \(KEY_CODES.keys.sorted().prefix(30).joined(separator: " "))"
        )
    }
    let source = CGEventSource(stateID: .combinedSessionState)
    let down = CGEvent(keyboardEventSource: source, virtualKey: code, keyDown: true)
    let up = CGEvent(keyboardEventSource: source, virtualKey: code, keyDown: false)
    down?.flags = flags
    up?.flags = flags
    down?.post(tap: .cghidEventTap)
    usleep(40_000)
    up?.post(tap: .cghidEventTap)
    usleep(120_000)
}

func typeText(_ text: String) {
    // 逐字符输入：慢，而且不是所有控件都吃。能用 set_value 就别用这个。
    let source = CGEventSource(stateID: .combinedSessionState)
    for character in text {
        let units = Array(String(character).utf16)
        guard let down = CGEvent(keyboardEventSource: source, virtualKey: 0, keyDown: true),
              let up = CGEvent(keyboardEventSource: source, virtualKey: 0, keyDown: false)
        else { continue }
        down.keyboardSetUnicodeString(stringLength: units.count, unicodeString: units)
        up.keyboardSetUnicodeString(stringLength: units.count, unicodeString: units)
        down.post(tap: .cghidEventTap)
        up.post(tap: .cghidEventTap)
        usleep(9_000)
    }
    usleep(120_000)
}

func setValue(_ node: Snapshot.Node, _ value: String) throws {
    let result = AXUIElementSetAttributeValue(
        node.element, kAXValueAttribute as CFString, value as CFTypeRef)
    guard result == .success else {
        throw ToolError(
            "could not write the value into \(node.role) [\(node.ref)] (AX error \(result.rawValue)).",
            hint: "Some controls refuse a direct write. Click it first, then use "
                + "computer_type_text."
        )
    }
    usleep(120_000)
}

func scroll(direction: String, amount: Int) throws {
    let steps = max(1, min(amount, 40))
    var dy: Int32 = 0
    var dx: Int32 = 0
    switch direction.lowercased() {
    case "up": dy = 6
    case "down": dy = -6
    case "left": dx = 6
    case "right": dx = -6
    default: throw ToolError("direction has to be up, down, left or right.")
    }
    let source = CGEventSource(stateID: .combinedSessionState)
    for _ in 0..<steps {
        CGEvent(scrollWheelEvent2Source: source, units: .pixel, wheelCount: 2,
                wheel1: dy, wheel2: dx, wheel3: 0)?.post(tap: .cghidEventTap)
        usleep(22_000)
    }
    usleep(100_000)
}

// ─────────────────────────────────────────── 工具实现
func toolDoctor() -> String {
    let ax = AXIsProcessTrusted()
    let screen = CGPreflightScreenCaptureAccess()
    var lines = [
        "accessibility: \(ax ? "granted" : "NOT GRANTED")",
        "screen recording: \(screen ? "granted" : "NOT GRANTED")",
        "running apps: \(runningApps().count)",
    ]
    if !ax || !screen {
        lines.append("")
        lines.append("Fix: System Settings → Privacy & Security → "
                     + "Accessibility / Screen Recording, tick the terminal app that started "
                     + "the bridge, then RESTART the bridge. A permission change only takes "
                     + "effect for newly launched processes.")
    } else {
        lines.append("Everything the computer tools need is in place.")
    }
    return lines.joined(separator: "\n")
}

func toolListApps() -> String {
    let apps = runningApps().sorted {
        ($0.localizedName ?? "") < ($1.localizedName ?? "")
    }
    var lines = ["Running applications (address them by bundle id):"]
    for app in apps {
        let front = app.isActive ? "  * " : "    "
        lines.append("\(front)\(app.bundleIdentifier ?? "?")  —  \(app.localizedName ?? "?")")
    }
    lines.append("")
    lines.append("The name column is localised; the bundle id is not. Always pass the bundle id.")
    return lines.joined(separator: "\n")
}

func toolOpenApp(_ identifier: String) throws -> String {
    if let existing = try? findApp(identifier) {
        activate(existing)
        return "\(existing.localizedName ?? identifier) "
            + "(\(existing.bundleIdentifier ?? "?")) was already running; brought to the front."
    }
    guard identifier.contains("."),
          let url = NSWorkspace.shared.urlForApplication(withBundleIdentifier: identifier)
    else {
        throw ToolError(
            "'\(identifier)' is not an installed bundle id.",
            hint: "Use a bundle id like com.apple.TextEdit. A localised app name "
                + "(テキストエディット) cannot be resolved. computer_list_apps shows the ids "
                + "of what is running."
        )
    }
    let semaphore = DispatchSemaphore(value: 0)
    var failure: Error?
    let configuration = NSWorkspace.OpenConfiguration()
    configuration.activates = true
    NSWorkspace.shared.openApplication(at: url, configuration: configuration) { _, error in
        failure = error
        semaphore.signal()
    }
    _ = semaphore.wait(timeout: .now() + 20)
    if let failure {
        throw ToolError("could not open \(identifier): \(failure.localizedDescription)")
    }
    // 等它把窗口建出来
    for _ in 0..<25 {
        usleep(240_000)
        if let app = try? findApp(identifier),
           let element = axCopy(AXUIElementCreateApplication(app.processIdentifier),
                                kAXWindowsAttribute as String) as? [AXUIElement],
           !element.isEmpty {
            return "Opened \(app.localizedName ?? identifier) (\(identifier)). "
                + "It has \(element.count) window(s). Take computer_app_state to see them."
        }
    }
    return "Opened \(identifier), but no window appeared yet. "
        + "It may need computer_press_key with super+n to create one."
}

func toolAppState(_ identifier: String) throws -> String {
    let app = try findApp(identifier)
    activate(app)
    let (shot, window) = try snapshot(of: app)
    var header = "\(app.localizedName ?? identifier) (\(app.bundleIdentifier ?? "?"))"
    if let x = window["x"] as? Int, let y = window["y"] as? Int,
       let w = window["width"] as? Int, let h = window["height"] as? Int {
        header += "  window at (\(x), \(y)) size \(w)x\(h)"
    }
    if let title = window["title"] as? String, !title.isEmpty {
        header += "  title: \"\(title)\""
    }
    return header + "\n\n" + shot.render()
        + "\n\nAddress elements by their [ref], by id=…, or by an exact title. "
        + "This snapshot is the expensive call — act on several elements before taking another."
}

func toolClick(app identifier: String, target: String?, point: [Double]?) throws -> String {
    let app = try findApp(identifier)
    activate(app)
    if let point, point.count == 2 {
        clickPoint(CGPoint(x: point[0], y: point[1]))
        return "Clicked at (\(Int(point[0])), \(Int(point[1])))."
    }
    guard let target else {
        throw ToolError("give either target or point.")
    }
    let (shot, _) = try snapshot(of: app)
    let node = try locate(shot, target: target)
    try clickElement(node)
    let title = node.title.map { " \"\($0)\"" } ?? ""
    return "Clicked \(node.role)\(title) [\(node.ref)]."
}

func toolTypeText(app identifier: String, text: String) throws -> String {
    let app = try findApp(identifier)
    activate(app)
    typeText(text)
    return "Typed \(text.count) character(s) into \(app.localizedName ?? identifier). "
        + "If the text did not land where you expected, click the field first, or use "
        + "computer_set_value instead — it writes straight into the control."
}

func toolSetValue(app identifier: String, target: String, value: String) throws -> String {
    let app = try findApp(identifier)
    activate(app)
    let (shot, _) = try snapshot(of: app)
    let node = try locate(shot, target: target)
    try setValue(node, value)
    return "Set \(node.role) [\(node.ref)] to \(value.count) character(s)."
}

func toolPressKey(app identifier: String, key: String) throws -> String {
    let app = try findApp(identifier)
    activate(app)
    try pressKey(key)
    return "Pressed \(key) in \(app.localizedName ?? identifier)."
}

func toolScroll(app identifier: String, direction: String, amount: Int) throws -> String {
    let app = try findApp(identifier)
    activate(app)
    try scroll(direction: direction, amount: amount)
    return "Scrolled \(direction) by \(amount) step(s)."
}

// ─────────────────────────────────────────── MCP over stdio
let TOOLS: [[String: Any]] = [
    ["name": "doctor", "description": "Report accessibility and screen recording permissions.",
     "inputSchema": ["type": "object", "properties": [:]]],
    ["name": "list_apps", "description": "Running applications with their bundle ids.",
     "inputSchema": ["type": "object", "properties": [:]]],
    ["name": "open_app", "description": "Open or focus an app by bundle id.",
     "inputSchema": ["type": "object",
                     "properties": ["app": ["type": "string"]], "required": ["app"]]],
    ["name": "app_state", "description": "Accessibility tree snapshot of an app.",
     "inputSchema": ["type": "object",
                     "properties": ["app": ["type": "string"]], "required": ["app"]]],
    ["name": "click", "description": "Click an element or a screen point.",
     "inputSchema": ["type": "object",
                     "properties": ["app": ["type": "string"], "target": ["type": "string"],
                                    "point": ["type": "array"]], "required": ["app"]]],
    ["name": "type_text", "description": "Type text character by character.",
     "inputSchema": ["type": "object",
                     "properties": ["app": ["type": "string"], "text": ["type": "string"]],
                     "required": ["app", "text"]]],
    ["name": "set_value", "description": "Write a value straight into a control.",
     "inputSchema": ["type": "object",
                     "properties": ["app": ["type": "string"], "target": ["type": "string"],
                                    "value": ["type": "string"]],
                     "required": ["app", "target", "value"]]],
    ["name": "press_key", "description": "Press a key combination such as super+n.",
     "inputSchema": ["type": "object",
                     "properties": ["app": ["type": "string"], "key": ["type": "string"]],
                     "required": ["app", "key"]]],
    ["name": "scroll", "description": "Scroll up / down / left / right.",
     "inputSchema": ["type": "object",
                     "properties": ["app": ["type": "string"],
                                    "direction": ["type": "string"],
                                    "amount": ["type": "integer"]],
                     "required": ["app", "direction"]]],
]

func callTool(_ name: String, _ args: [String: Any]) -> (String, Bool) {
    func string(_ key: String) throws -> String {
        guard let value = args[key] as? String, !value.isEmpty else {
            throw ToolError("missing required argument '\(key)'.")
        }
        return value
    }
    do {
        switch name {
        case "doctor": return (toolDoctor(), false)
        case "list_apps": return (toolListApps(), false)
        case "open_app": return (try toolOpenApp(try string("app")), false)
        case "app_state": return (try toolAppState(try string("app")), false)
        case "click":
            return (try toolClick(app: try string("app"),
                                  target: args["target"] as? String,
                                  point: args["point"] as? [Double]), false)
        case "type_text":
            return (try toolTypeText(app: try string("app"), text: try string("text")), false)
        case "set_value":
            return (try toolSetValue(app: try string("app"), target: try string("target"),
                                     value: (args["value"] as? String) ?? ""), false)
        case "press_key":
            return (try toolPressKey(app: try string("app"), key: try string("key")), false)
        case "scroll":
            return (try toolScroll(app: try string("app"),
                                   direction: (args["direction"] as? String) ?? "down",
                                   amount: (args["amount"] as? Int) ?? 3), false)
        default:
            return ("Error: unknown tool '\(name)'.", true)
        }
    } catch let error as ToolError {
        return ("Error: " + error.text, true)
    } catch {
        return ("Error: \(error.localizedDescription)", true)
    }
}

func respond(_ payload: [String: Any]) {
    guard let data = try? JSONSerialization.data(withJSONObject: payload),
          let line = String(data: data, encoding: .utf8) else { return }
    print(line)
    fflush(stdout)
}

// MCP stdio 传输就是**按行分隔的 JSON-RPC 2.0**
while let line = readLine(strippingNewline: true) {
    guard !line.trimmingCharacters(in: .whitespaces).isEmpty,
          let data = line.data(using: .utf8),
          let request = try? JSONSerialization.jsonObject(with: data) as? [String: Any]
    else { continue }

    let method = request["method"] as? String ?? ""
    let id = request["id"]
    let params = request["params"] as? [String: Any] ?? [:]

    switch method {
    case "initialize":
        respond(["jsonrpc": "2.0", "id": id ?? NSNull(), "result": [
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": ["tools": ["listChanged": false]],
            "serverInfo": ["name": "agentos-computer", "version": "0.1"],
            "instructions": "Drives macOS apps through the Accessibility API.",
        ]])
    case "notifications/initialized":
        continue
    case "tools/list":
        respond(["jsonrpc": "2.0", "id": id ?? NSNull(), "result": ["tools": TOOLS]])
    case "tools/call":
        let name = params["name"] as? String ?? ""
        let arguments = params["arguments"] as? [String: Any] ?? [:]
        let (text, isError) = callTool(name, arguments)
        respond(["jsonrpc": "2.0", "id": id ?? NSNull(), "result": [
            "content": [["type": "text", "text": text]],
            "isError": isError,
        ]])
    default:
        respond(["jsonrpc": "2.0", "id": id ?? NSNull(),
                 "error": ["code": -32601, "message": "unknown method \(method)"]])
    }
}
