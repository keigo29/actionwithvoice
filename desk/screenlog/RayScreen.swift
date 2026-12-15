// RayScreen：共同操作モードの「撮って読む」係（Ray の ray/screenlog.py が動かす）
//
// - 前面のウィンドウを ScreenCaptureKit で撮り、Apple Vision で Mac の中で文字にする（画像はメモリの中だけ。ファイルに残さない）
// - 撮る前に、縮小した画面を前回と比べる。変わっていなければ文字にしない。変化がなければ間隔を広げる
// - 除外（アプリ・ウィンドウ名・ブラウザのアドレス・プライベートウィンドウ）は撮る前に決める。判定できないときは撮らない
// - 止まる：Ray の指示（control.json）が「止めて」のとき・画面のロック中・Mac が熱いとき・電池が少ないとき
// - Ray が control.json を2分書き直さなければ（Ray が止まった）、自分で終わる
// - 文字は inbox.jsonl に1行ずつ足す。Ray が読んで、伏せ字にしてから SQLite に入れる。状態は status.json
//
// - Ray の手（段階A・読むだけ）：hands_req.json が来たら、前面の窓の部品（ボタン・入力欄など）の一覧を
//   アクセシビリティ（AX）で読み、hands_look.json に書く。除外の決まりは画面の記録と同じ。パスワード欄の中身は読まない。
//   押す・打つはしない。部品が少ないとき（絵・PDF・キャンバス）だけ、頼まれれば Vision の文字と位置を足す
//
// 画面収録とアクセシビリティの許可は、このアプリ（~/.ray/RayScreen.app）だけに出す。ビルドは screenlog/build.sh

import AppKit
import ApplicationServices
import CoreGraphics
import Foundation
import IOKit.ps
import ScreenCaptureKit
import Vision

struct Control: Decodable {
    var ts: Double = 0
    var paused: Bool = false
    var quit: Bool = false
    var min_sec: Double = 5
    var max_sec: Double = 30
    var battery_min: Int = 20
    var exclude_apps: [String] = []
    var exclude_titles: [String] = []
    var exclude_domains: [String] = []
    var chrome_like: [String] = []      // AppleScript でアドレスとプライベートかを聞けるブラウザ（bundle id）
    var other_browsers: [String] = []   // 聞けないブラウザ（Safari・Firefox など）：撮らない
}

let home = FileManager.default.homeDirectoryForCurrentUser
var dir = home.appendingPathComponent(".ray/screen")

func now() -> Double { Date().timeIntervalSince1970 }

func readControl() -> Control? {
    guard let d = try? Data(contentsOf: dir.appendingPathComponent("control.json")) else { return nil }
    return try? JSONDecoder().decode(Control.self, from: d)
}

var axOK = false  // アクセシビリティの許可（Ray の手が読めるか）

func writeJSON(_ obj: [String: Any], _ name: String) {
    guard let d = try? JSONSerialization.data(withJSONObject: obj) else { return }
    let url = dir.appendingPathComponent(name)
    let tmp = dir.appendingPathComponent(name + ".tmp")
    FileManager.default.createFile(atPath: tmp.path, contents: d, attributes: [.posixPermissions: 0o600])
    _ = try? FileManager.default.replaceItemAt(url, withItemAt: tmp)
}

func writeStatus(_ state: String, app: String = "", reason: String = "", interval: Double = 0) {
    writeJSON(["ts": now(), "state": state, "app": app, "reason": reason, "interval": interval, "pid": getpid(), "ax": axOK],
              "status.json")
}

func appendInbox(_ rec: [String: Any]) {
    guard var d = try? JSONSerialization.data(withJSONObject: rec) else { return }
    d.append(0x0a)
    let url = dir.appendingPathComponent("inbox.jsonl")
    let fd = open(url.path, O_WRONLY | O_APPEND | O_CREAT, 0o600)
    guard fd >= 0 else { return }
    _ = d.withUnsafeBytes { write(fd, $0.baseAddress, d.count) }
    close(fd)
}

// ---------------------------------------------------------------- 止まるときの判定

func screenLocked() -> Bool {
    guard let d = CGSessionCopyCurrentDictionary() as? [String: Any] else { return false }
    return (d["CGSSessionScreenIsLocked"] as? Bool) == true || (d["CGSSessionScreenIsLocked"] as? Int) == 1
}

func batteryLow(_ minPct: Int) -> Bool {
    guard let info = IOPSCopyPowerSourcesInfo()?.takeRetainedValue(),
          let list = IOPSCopyPowerSourcesList(info)?.takeRetainedValue() as? [CFTypeRef] else { return false }
    for ps in list {
        guard let d = IOPSGetPowerSourceDescription(info, ps)?.takeUnretainedValue() as? [String: Any] else { continue }
        let onBattery = (d[kIOPSPowerSourceStateKey] as? String) == kIOPSBatteryPowerValue
        if onBattery, let cur = d[kIOPSCurrentCapacityKey] as? Int, let max = d[kIOPSMaxCapacityKey] as? Int, max > 0,
           cur * 100 / max < minPct {
            return true
        }
    }
    return false
}

// ---------------------------------------------------------------- 前面のウィンドウ

struct Front {
    let app: String
    let bundle: String
    let pid: pid_t
    let windowID: CGWindowID
    let title: String
    var bounds: CGRect = .zero  // 画面の座標（左上が原点。AX と同じ）
}

func frontWindow() -> Front? {
    guard let app = NSWorkspace.shared.frontmostApplication else { return nil }
    let pid = app.processIdentifier
    guard let list = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] else { return nil }
    for w in list {  // 手前から順に並んでいる
        guard (w[kCGWindowOwnerPID as String] as? pid_t) == pid, (w[kCGWindowLayer as String] as? Int) == 0,
              let id = w[kCGWindowNumber as String] as? CGWindowID else { continue }
        let b = w[kCGWindowBounds as String] as? [String: Double] ?? [:]
        if (b["Width"] ?? 0) < 200 || (b["Height"] ?? 0) < 120 { continue }
        return Front(app: app.localizedName ?? "", bundle: app.bundleIdentifier ?? "", pid: pid, windowID: id,
                     title: w[kCGWindowName as String] as? String ?? "",
                     bounds: CGRect(x: b["X"] ?? 0, y: b["Y"] ?? 0, width: b["Width"] ?? 0, height: b["Height"] ?? 0))
    }
    return nil
}

/// Chrome の仲間：前の窓のアドレスと、シークレットかどうか。聞けなければ nil（撮らない）
func browserState(_ bundle: String) -> (url: String, privateMode: Bool)? {
    let src = """
    tell application id "\(bundle)"
      set w to front window
      return (URL of active tab of w) & linefeed & (mode of w)
    end tell
    """
    var err: NSDictionary?
    guard let out = NSAppleScript(source: src)?.executeAndReturnError(&err).stringValue, err == nil else { return nil }
    let parts = out.components(separatedBy: "\n")
    guard parts.count >= 2 else { return nil }
    return (parts[0], parts[1].lowercased() != "normal")
}

func host(of url: String) -> String { URL(string: url)?.host?.lowercased() ?? "" }

func domainHit(_ h: String, _ list: [String]) -> Bool {
    list.contains { d in
        let d = d.lowercased()
        return h == d || h.hasSuffix("." + d) || (d.hasSuffix(".") && h.hasPrefix(d))
    }
}

/// 撮る前の判定。撮ってよければ nil、だめなら理由
func excludedReason(_ f: Front, _ c: Control) -> (String, String)? {
    let ids = [f.app.lowercased(), f.bundle.lowercased()]
    if c.exclude_apps.contains(where: { ids.contains($0.lowercased()) }) { return ("app", "") }
    let t = f.title.lowercased()
    if c.exclude_titles.contains(where: { !$0.isEmpty && t.contains($0.lowercased()) }) { return ("title", "") }
    if c.other_browsers.contains(f.bundle) { return ("browser", "") }  // プライベートかどうか分からない
    if c.chrome_like.contains(f.bundle) {
        guard let s = browserState(f.bundle) else { return ("unknown", "") }  // 判定できない：撮らない
        if s.privateMode { return ("private", "") }
        let h = host(of: s.url)
        if h.isEmpty || domainHit(h, c.exclude_domains) { return ("domain", "") }
        return nil
    }
    return nil
}

func browserURL(_ f: Front, _ c: Control) -> String {
    c.chrome_like.contains(f.bundle) ? (browserState(f.bundle)?.url ?? "") : ""
}

// ---------------------------------------------------------------- 撮る・比べる・読む

func capture(_ f: Front, maxSide: Int) async -> CGImage? {
    guard let content = try? await SCShareableContent.excludingDesktopWindows(true, onScreenWindowsOnly: true),
          let w = content.windows.first(where: { $0.windowID == f.windowID }) else { return nil }
    let filter = SCContentFilter(desktopIndependentWindow: w)
    let cfg = SCStreamConfiguration()
    let scale = maxSide > 0 ? min(1.0, Double(maxSide) / max(w.frame.width, w.frame.height)) : Double(filter.pointPixelScale)
    cfg.width = max(1, Int(w.frame.width * scale))
    cfg.height = max(1, Int(w.frame.height * scale))
    cfg.showsCursor = false
    return try? await SCScreenshotManager.captureImage(contentFilter: filter, configuration: cfg)
}

/// 16×16 の明るさの並び（前回と比べる用）
func signature(_ img: CGImage) -> [UInt8] {
    let n = 16
    var px = [UInt8](repeating: 0, count: n * n)
    guard let ctx = CGContext(data: &px, width: n, height: n, bitsPerComponent: 8, bytesPerRow: n,
                              space: CGColorSpaceCreateDeviceGray(), bitmapInfo: CGImageAlphaInfo.none.rawValue) else { return px }
    ctx.interpolationQuality = .low
    ctx.draw(img, in: CGRect(x: 0, y: 0, width: n, height: n))
    return px
}

func differs(_ a: [UInt8], _ b: [UInt8]) -> Bool {
    guard a.count == b.count else { return true }
    var sum = 0
    for i in 0..<a.count { sum += abs(Int(a[i]) - Int(b[i])) }
    return Double(sum) / Double(a.count) > 2.0
}

func ocr(_ img: CGImage) -> String {
    let req = VNRecognizeTextRequest()
    req.recognitionLevel = .accurate
    req.recognitionLanguages = ["ja-JP", "en-US"]
    req.usesLanguageCorrection = true
    try? VNImageRequestHandler(cgImage: img).perform([req])
    let obs = (req.results ?? []).sorted {
        abs($0.boundingBox.midY - $1.boundingBox.midY) > 0.01 ? $0.boundingBox.midY > $1.boundingBox.midY : $0.boundingBox.minX < $1.boundingBox.minX
    }
    return obs.compactMap { $0.topCandidates(1).first?.string }.joined(separator: "\n")
}

/// 文字と位置（窓の中の座標）。部品が読めない画面（絵・PDF・キャンバス）の代わり
func ocrBlocks(_ img: CGImage, _ win: CGRect, limit: Int) -> [[String: Any]] {
    let req = VNRecognizeTextRequest()
    req.recognitionLevel = .accurate
    req.recognitionLanguages = ["ja-JP", "en-US"]
    try? VNImageRequestHandler(cgImage: img).perform([req])
    var out: [[String: Any]] = []
    for o in (req.results ?? []).prefix(limit) {
        guard let t = o.topCandidates(1).first?.string else { continue }
        let b = o.boundingBox  // 0〜1、左下が原点
        out.append(["text": t,
                    "x": Int(win.minX + b.minX * win.width), "y": Int(win.minY + (1 - b.maxY) * win.height),
                    "w": Int(b.width * win.width), "h": Int(b.height * win.height)])
    }
    return out
}

// ---------------------------------------------------------------- Ray の手（段階A：読むだけ）

func axTrusted(prompt: Bool) -> Bool {
    let key = kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String
    return AXIsProcessTrustedWithOptions([key: prompt] as CFDictionary)
}

func axAttr(_ e: AXUIElement, _ name: String) -> CFTypeRef? {
    var v: CFTypeRef?
    return AXUIElementCopyAttributeValue(e, name as CFString, &v) == .success ? v : nil
}

func axText(_ e: AXUIElement, _ name: String) -> String {
    guard let v = axAttr(e, name) else { return "" }
    if let s = v as? String { return s }
    if CFGetTypeID(v) == CFBooleanGetTypeID() { return (v as! Bool) ? "1" : "0" }
    if let n = v as? NSNumber { return n.stringValue }
    return ""
}

func axFrame(_ e: AXUIElement) -> CGRect? {
    guard let p = axAttr(e, kAXPositionAttribute as String), let s = axAttr(e, kAXSizeAttribute as String),
          CFGetTypeID(p) == AXValueGetTypeID(), CFGetTypeID(s) == AXValueGetTypeID() else { return nil }
    var pt = CGPoint.zero, sz = CGSize.zero
    guard AXValueGetValue(p as! AXValue, .cgPoint, &pt), AXValueGetValue(s as! AXValue, .cgSize, &sz) else { return nil }
    return CGRect(origin: pt, size: sz)
}

func axElement(_ v: CFTypeRef?) -> AXUIElement? {
    guard let v, CFGetTypeID(v) == AXUIElementGetTypeID() else { return nil }
    return (v as! AXUIElement)
}

/// 一覧に出す部品（押せる・打てる・選べる）。文字だけの部品は、文字があるときだけ
let actionRoles: Set<String> = ["AXButton", "AXCheckBox", "AXRadioButton", "AXPopUpButton", "AXMenuButton", "AXTextField",
                                "AXTextArea", "AXComboBox", "AXSlider", "AXLink", "AXMenuItem", "AXDisclosureTriangle",
                                "AXIncrementor", "AXTab", "AXRow", "AXCell", "AXSegmentedControl", "AXColorWell", "AXDateField"]

func cut(_ s: String, _ n: Int) -> String {
    let t = s.replacingOccurrences(of: "\n", with: " ").trimmingCharacters(in: .whitespaces)
    return t.count > n ? String(t.prefix(n)) + "…" : t
}

struct Walk {
    var items: [[String: Any]] = []
    var visited = 0
    let limit: Int
    let win: CGRect
}

func walk(_ e: AXUIElement, _ depth: Int, _ w: inout Walk) {
    if w.items.count >= w.limit || w.visited >= 4000 || depth > 30 { return }
    w.visited += 1
    let frame = axFrame(e)
    if let f = frame, f.width > 0, f.height > 0, !f.intersects(w.win) { return }  // 窓の外（スクロールで隠れた所）
    let role = axText(e, kAXRoleAttribute as String)
    let sub = axText(e, kAXSubroleAttribute as String)
    let secure = role == "AXSecureTextField" || sub == "AXSecureTextField"
    let title = axText(e, kAXTitleAttribute as String)
    let desc = axText(e, kAXDescriptionAttribute as String)
    let value = secure ? "" : axText(e, kAXValueAttribute as String)  // パスワード欄の中身は読まない
    let isText = role == "AXStaticText" && !value.trimmingCharacters(in: .whitespaces).isEmpty
    if let f = frame, f.width >= 2, f.height >= 2, secure || actionRoles.contains(role) || isText {
        var it: [String: Any] = ["n": w.items.count + 1, "role": String(role.dropFirst(2)),
                                 "x": Int(f.minX), "y": Int(f.minY), "w": Int(f.width), "h": Int(f.height)]
        if !sub.isEmpty { it["sub"] = String(sub.dropFirst(2)) }
        if !title.isEmpty { it["title"] = cut(title, 60) }
        if !desc.isEmpty { it["desc"] = cut(desc, 60) }
        if !value.isEmpty { it["value"] = cut(value, 40) }
        if secure { it["secure"] = true }
        let ph = axText(e, "AXPlaceholderValue")
        if !ph.isEmpty { it["placeholder"] = cut(ph, 40) }
        if axText(e, kAXEnabledAttribute as String) == "0" { it["enabled"] = false }
        if axText(e, kAXFocusedAttribute as String) == "1" { it["focused"] = true }
        w.items.append(it)
    }
    if secure { return }
    guard let kids = axAttr(e, kAXChildrenAttribute as String) as? [AXUIElement] else { return }
    for k in kids { walk(k, depth + 1, &w) }
}

struct HandsReq: Decodable {
    var id: String = ""
    var ts: Double = 0
    var ocr: Bool = false        // 部品が少ないとき、文字と位置も足す
    var limit: Int = 150
}

var axAsked = false

/// hands_req.json が来ていたら、読んで答える（1回に1つ）
func serveHands() async {
    let reqURL = dir.appendingPathComponent("hands_req.json")
    guard let d = try? Data(contentsOf: reqURL) else { return }
    try? FileManager.default.removeItem(at: reqURL)
    guard let r = try? JSONDecoder().decode(HandsReq.self, from: d), !r.id.isEmpty else { return }
    var out: [String: Any] = ["id": r.id, "ts": now()]
    func reply(_ error: String) { out["error"] = error; writeJSON(out, "hands_look.json") }
    if now() - r.ts > 10 { return }  // 古い頼み：誰も待っていない
    guard let c = readControl(), now() - c.ts < 120 else { return reply("stopped") }
    if c.paused { return reply("paused") }  // 記録を止めているときは、手も見ない
    if screenLocked() { return reply("locked") }
    axOK = axTrusted(prompt: false)
    if !axOK {
        if !axAsked { axAsked = true; _ = axTrusted(prompt: true) }  // システム設定の「アクセシビリティ」に出す
        return reply("no_ax_permission")
    }
    guard let f = frontWindow() else { return reply("no_window") }
    out["app"] = f.app; out["bundle"] = f.bundle; out["title"] = f.title
    out["window"] = ["x": Int(f.bounds.minX), "y": Int(f.bounds.minY), "w": Int(f.bounds.width), "h": Int(f.bounds.height)]
    if let (why, _) = excludedReason(f, c) {
        out.removeValue(forKey: "title")
        out["excluded"] = why
        return reply("excluded")
    }
    let appEl = AXUIElementCreateApplication(f.pid)
    AXUIElementSetMessagingTimeout(appEl, 1.0)  // 固まったアプリで待ち続けない
    guard let winEl = axElement(axAttr(appEl, kAXFocusedWindowAttribute as String)) else { return reply("no_ax_window") }
    var w = Walk(limit: max(10, min(r.limit, 300)), win: f.bounds.isEmpty ? CGRect(x: -1e6, y: -1e6, width: 2e6, height: 2e6) : f.bounds)
    walk(winEl, 0, &w)
    out["elements"] = w.items
    out["truncated"] = w.items.count >= w.limit
    if r.ocr && w.items.count < 8, let full = await capture(f, maxSide: 0) {
        out["ocr"] = ocrBlocks(full, f.bounds, limit: 120)
    }
    writeJSON(out, "hands_look.json")
}

/// 眠る。そのあいだも 0.25 秒ごとに Ray の手の頼みを見る
func nap(_ sec: Double) async {
    let end = now() + sec
    repeat {
        await serveHands()
        try? await Task.sleep(for: .milliseconds(250))
    } while now() < end
}

// ---------------------------------------------------------------- 本体

@main
struct RayScreen {
    static func main() async {
        let args = CommandLine.arguments
        if args.count >= 3 && args[1] == "--ocr-file" {  // テスト用：画像ファイルを読んで、文字を出すだけ
            guard let src = CGImageSourceCreateWithURL(URL(fileURLWithPath: args[2]) as CFURL, nil),
                  let img = CGImageSourceCreateImageAtIndex(src, 0, nil) else { print("読めません"); exit(1) }
            print(ocr(img))
            exit(0)
        }
        if args.count >= 3 && args[1] == "--dir" { dir = URL(fileURLWithPath: args[2]) }
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])

        if !CGPreflightScreenCaptureAccess() {
            writeStatus("no_permission")
            _ = CGRequestScreenCaptureAccess()  // システム設定の「画面収録」に出す。許可したら Ray が起動し直す
            exit(2)
        }

        axOK = axTrusted(prompt: false)
        var interval = 5.0
        var lastSig: [CGWindowID: [UInt8]] = [:]
        var changedRun = 0
        while true {
            guard let c = readControl(), now() - c.ts < 120, !c.quit else { writeStatus("stopped"); exit(0) }
            interval = min(max(interval, c.min_sec), c.max_sec)
            if c.paused { writeStatus("paused"); await nap(1); continue }
            if screenLocked() { writeStatus("idle", reason: "locked"); await nap(5); continue }
            if ProcessInfo.processInfo.thermalState.rawValue >= ProcessInfo.ThermalState.serious.rawValue {
                writeStatus("idle", reason: "hot"); await nap(30); continue
            }
            if batteryLow(c.battery_min) { writeStatus("idle", reason: "battery"); await nap(30); continue }
            guard let f = frontWindow() else { writeStatus("rec", interval: interval); await nap(interval); continue }
            if let (why, _) = excludedReason(f, c) {
                writeStatus("excluded", reason: why)
                await nap(2)
                continue
            }
            guard let small = await capture(f, maxSide: 96) else {
                writeStatus("rec", app: f.app, reason: "capture", interval: interval)
                await nap(interval); continue
            }
            let sig = signature(small)
            if let prev = lastSig[f.windowID], !differs(prev, sig) {
                changedRun = 0
                interval = min(c.max_sec, interval * 1.5)  // 変わらない：間隔を広げる
                writeStatus("rec", app: f.app, interval: interval)
                await nap(interval); continue
            }
            lastSig[f.windowID] = sig
            if lastSig.count > 64 { lastSig.removeAll() }
            changedRun += 1
            // 変わり続ける（動画・流れるログ）：広げた間隔のまま。変わり始めは短く
            interval = changedRun >= 4 ? c.max_sec : c.min_sec
            if let full = await capture(f, maxSide: 0) {
                let text = ocr(full)
                if !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                    appendInbox(["ts": now(), "app": f.app, "bundle": f.bundle, "title": f.title,
                                 "url": browserURL(f, c), "text": text])
                }
            }
            writeStatus("rec", app: f.app, interval: interval)
            await nap(interval)
        }
    }
}
