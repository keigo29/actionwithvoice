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
//   部品が少ないとき（絵・PDF・キャンバス）だけ、頼まれれば Vision の文字と位置を足す
// - 操作モード（ray/drive.py）：act_req.json が来たら、直前に読んだ一覧の部品を押す・打つ・送る・運ぶ・アプリを開く。
//   毎回、前のアプリ・除外・ロック・部品が同じかを確かめ直す。持ち主がマウスを動かしていたら、何もせず譲る（error: user）
// - 声で書く（ray/dictate.py）：type_req.json が来たら、前のアプリを答える・選んだ文を読む・⌘V で文字を入れる（ほかのキーは押さない）
//
// 画面収録とアクセシビリティの許可は、このアプリ（~/.ray/RayScreen.app）だけに出す。ビルドは screenlog/build.sh

import AppKit
import Carbon.HIToolbox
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

let scriptLock = NSLock()

/// Chrome の仲間：前の窓のアドレスと、シークレットかどうか。聞けなければ nil（撮らない）
func browserState(_ bundle: String) -> (url: String, privateMode: Bool)? {
    let src = """
    tell application id "\(bundle)"
      set w to front window
      return (URL of active tab of w) & linefeed & (mode of w)
    end tell
    """
    var err: NSDictionary?
    scriptLock.lock(); defer { scriptLock.unlock() }  // 記録・手・操作の3つの糸から呼ばれる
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
    var els: [AXUIElement] = []   // items と同じ順。操作モードで、番号から部品に戻すため
    var web = false               // ウェブの中身がある
    var webItems = 0
    var visited = 0
    let limit: Int
    let win: CGRect
}

func walk(_ e: AXUIElement, _ depth: Int, _ w: inout Walk, _ inWeb: Bool = false) {
    if w.items.count >= w.limit || w.visited >= 4000 || depth > 30 { return }
    w.visited += 1
    let frame = axFrame(e)
    let role = axText(e, kAXRoleAttribute as String)
    // 窓の外（スクロールで隠れた所）は飛ばす。開いたメニューは、窓からはみ出していても読む
    if let f = frame, f.width > 0, f.height > 0, !f.intersects(w.win), role != "AXMenu", role != "AXMenuItem" { return }
    let web = inWeb || role == "AXWebArea"
    if web { w.web = true }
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
        w.els.append(e)
        if web { w.webItems += 1 }
    }
    if secure { return }
    guard let kids = axAttr(e, kAXChildrenAttribute as String) as? [AXUIElement] else { return }
    for k in kids { walk(k, depth + 1, &w, web) }
}

/// 直前に読んだ一覧（番号 → 部品）。操作モードは、この番号でだけ押す
final class LastLook: @unchecked Sendable {
    private let lock = NSLock()
    private var id = "", pid: pid_t = 0, els: [AXUIElement] = [], names: [String] = []
    private var mouse = CGPoint.zero
    func set(_ id: String, _ pid: pid_t, _ w: Walk) {
        lock.withLock { (self.id, self.pid, els, names, mouse) = (id, pid, w.els, w.els.map(elementName), mouseNow()) }
    }
    func get(_ id: String, _ n: Int) -> (AXUIElement, String)? {
        lock.withLock { id == self.id && n >= 1 && n <= els.count ? (els[n - 1], names[n - 1]) : nil }
    }
    func front(_ id: String) -> pid_t? { lock.withLock { id == self.id ? pid : nil } }
    /// 読んだあと（か、前に動かしたあと）、持ち主がマウスを動かしたか
    func moved() -> Bool { lock.withLock { hypot(mouseNow().x - mouse.x, mouseNow().y - mouse.y) > 12 } }
    func rest() { lock.withLock { mouse = mouseNow() } }
}
let lastLook = LastLook()

func mouseNow() -> CGPoint { CGEvent(source: nil)?.location ?? .zero }

func elementName(_ e: AXUIElement) -> String {
    [kAXRoleAttribute, kAXTitleAttribute, kAXDescriptionAttribute].map { axText(e, $0 as String) }.joined(separator: "|")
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
    AXUIElementSetAttributeValue(appEl, "AXManualAccessibility" as CFString, kCFBooleanTrue)  // Chrome・Electron は、頼まれるまで中身を出さない
    guard let winEl = axElement(axAttr(appEl, kAXFocusedWindowAttribute as String)) else { return reply("no_ax_window") }
    var w = Walk(limit: max(10, min(r.limit, 300)), win: f.bounds.isEmpty ? CGRect(x: -1e6, y: -1e6, width: 2e6, height: 2e6) : f.bounds)
    walk(winEl, 0, &w)
    out["elements"] = w.items
    out["truncated"] = w.items.count >= w.limit
    lastLook.set(r.id, f.pid, w)
    let m = mouseNow()
    out["mouse"] = ["x": Int(m.x), "y": Int(m.y)]
    if r.ocr && (w.items.count < 8 || (w.web && w.webItems < 3)), let full = await capture(f, maxSide: 0) {
        out["ocr"] = ocrBlocks(full, f.bounds, limit: 120)
    }
    writeJSON(out, "hands_look.json")
}

// ---------------------------------------------------------------- 声で書く（ray/dictate.py）：前のアプリ・選んだ文・文字を入れる
//
// できるのは3つだけ：front（前のアプリ）・selection（選んだ文を読む）・paste（⌘V で入れる）。Enter などのキーは押さない
// 持ち主がキーを押して話したときだけ頼みが来る。パスワード欄には入れず、選んだ文も読まない

struct TypeReq: Decodable {
    var id: String = ""
    var ts: Double = 0
    var op: String = ""
    var text: String?
    var pid: Int32?
}

func focusedElement(_ pid: pid_t) -> AXUIElement? {
    let app = AXUIElementCreateApplication(pid)
    AXUIElementSetMessagingTimeout(app, 0.8)
    return axElement(axAttr(app, kAXFocusedUIElementAttribute as String))
}

func isSecure(_ e: AXUIElement?) -> Bool {
    if IsSecureEventInputEnabled() { return true }
    guard let e else { return false }
    return axText(e, kAXRoleAttribute as String) == "AXSecureTextField" || axText(e, kAXSubroleAttribute as String) == "AXSecureTextField"
}

/// ⌘＋1キー（V か C）だけを送る
func command(_ key: CGKeyCode) {
    let src = CGEventSource(stateID: .privateState)
    for down in [true, false] {
        let e = CGEvent(keyboardEventSource: src, virtualKey: key, keyDown: down)
        e?.flags = .maskCommand
        e?.post(tap: .cghidEventTap)
    }
}

/// クリップボードの中身を全部とっておき、あとで戻す（文字だけでなく、画像なども）
func savePasteboard() -> [NSPasteboardItem] {
    (NSPasteboard.general.pasteboardItems ?? []).map { old in
        let item = NSPasteboardItem()
        for t in old.types { if let d = old.data(forType: t) { item.setData(d, forType: t) } }
        return item
    }
}

func restorePasteboard(_ items: [NSPasteboardItem], ifStill count: Int) {
    let pb = NSPasteboard.general
    guard pb.changeCount == count else { return }  // そのあいだに持ち主がコピーした：そちらを残す
    pb.clearContents()
    if !items.isEmpty { pb.writeObjects(items) }
}

func paste(_ text: String) {
    let pb = NSPasteboard.general, saved = savePasteboard()
    pb.clearContents()
    let item = NSPasteboardItem()
    item.setString(text, forType: .string)
    for t in ["org.nspasteboard.TransientType", "org.nspasteboard.ConcealedType"] {  // クリップボードの履歴に残さない印
        item.setData(Data(), forType: NSPasteboard.PasteboardType(t))
    }
    pb.writeObjects([item])
    let mine = pb.changeCount
    command(9)  // V
    usleep(500_000)  // アプリが読み終わるまで待ってから戻す
    restorePasteboard(saved, ifStill: mine)
}

/// 選んだ文。部品から読めないアプリでは、⌘C で写して、クリップボードを戻す
func selection(_ e: AXUIElement?) -> String {
    if let e {
        let s = axText(e, kAXSelectedTextAttribute as String)
        if !s.isEmpty { return s }
    }
    let pb = NSPasteboard.general, saved = savePasteboard(), before = pb.changeCount
    command(8)  // C
    for _ in 0..<12 where pb.changeCount == before { usleep(40_000) }
    guard pb.changeCount != before else { return "" }
    let s = pb.string(forType: .string) ?? ""
    restorePasteboard(saved, ifStill: pb.changeCount)
    return s
}

/// 何か選ばれているか（中身は読まない。長さだけ）
func hasSelection(_ e: AXUIElement?) -> Bool {
    guard let e, let v = axAttr(e, kAXSelectedTextRangeAttribute as String), CFGetTypeID(v) == AXValueGetTypeID() else { return false }
    var r = CFRange()
    return AXValueGetValue(v as! AXValue, .cfRange, &r) && r.length > 0
}

func serveType() {
    let url = dir.appendingPathComponent("type_req.json")
    guard let d = try? Data(contentsOf: url) else { return }
    try? FileManager.default.removeItem(at: url)
    guard let r = try? JSONDecoder().decode(TypeReq.self, from: d), !r.id.isEmpty, abs(now() - r.ts) < 5 else { return }
    func reply(_ more: [String: Any]) { writeJSON(["id": r.id].merging(more) { $1 }, "type_res.json") }
    guard let c = readControl(), now() - c.ts < 120 else { return reply(["error": "stopped"]) }
    if screenLocked() { return reply(["error": "locked"]) }
    guard axTrusted(prompt: false) else { return reply(["error": "no_ax_permission"]) }
    guard let app = NSWorkspace.shared.frontmostApplication else { return reply(["error": "no_front"]) }
    let pid = app.processIdentifier
    if r.op == "front" { return reply(["ok": true, "pid": Int(pid), "bundle": app.bundleIdentifier ?? ""]) }
    guard r.pid == pid else { return reply(["error": "changed"]) }  // 話し始めたときと、前のアプリがちがう
    let focus = focusedElement(pid)
    if isSecure(focus) { return reply(["error": "secure"]) }
    switch r.op {
    case "selection":
        // 記録しないアプリ・サイト、記録を止めている間は、選んだ文も読まない（Ray の手と同じ決まり）
        // 選ばれているかだけは返す（読めないまま、指示の言葉で上書きしないため）
        if c.paused { return reply(["error": "paused", "selected": hasSelection(focus)]) }
        guard let f = frontWindow(), excludedReason(f, c) == nil else { return reply(["error": "excluded", "selected": hasSelection(focus)]) }
        reply(["ok": true, "text": String(selection(focus).prefix(4001))])
    case "paste":
        guard let t = r.text, !t.isEmpty else { return reply(["error": "empty"]) }
        paste(t)
        reply(["ok": true])
    case "undo":  // さっき入れた文を取り消す（⌘Z を1回だけ）
        command(6)
        reply(["ok": true])
    default: reply(["error": "unknown"])
    }
}

// ---------------------------------------------------------------- 操作モード（ray/drive.py）：押す・打つ・送る・運ぶ・開く
//
// 番号は、直前に読んだ一覧のものだけ。毎回、前のアプリ・除外・ロック・部品が同じかを確かめ直す
// 送信・削除などの前の確認は Ray（drive.py）がする。ここは、パスワード欄に打たない・ほかの窓を押さない、を守る

struct ActReq: Decodable {
    var id: String = ""
    var ts: Double = 0
    var op: String = ""
    var look: String?
    var n: Int?
    var x: Double?
    var y: Double?
    var n2: Int?
    var x2: Double?
    var y2: Double?
    var text: String?
    var replace: Bool?
    var keys: String?
    var amount: Int?
}

let keyCodes: [String: CGKeyCode] = [
    "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8, "v": 9, "b": 11, "q": 12, "w": 13, "e": 14, "r": 15, "y": 16, "t": 17,
    "1": 18, "2": 19, "3": 20, "4": 21, "6": 22, "5": 23, "9": 25, "7": 26, "-": 27, "8": 28, "0": 29, "o": 31, "u": 32, "i": 34, "p": 35, "l": 37,
    "j": 38, "k": 40, ",": 43, "/": 44, "n": 45, "m": 46, ".": 47, "return": 36, "enter": 36, "tab": 48, "space": 49, "delete": 51, "backspace": 51,
    "escape": 53, "esc": 53, "left": 123, "right": 124, "down": 125, "up": 126, "home": 115, "end": 119, "pageup": 116, "pagedown": 121,
]
let keyMods: [String: CGEventFlags] = ["cmd": .maskCommand, "command": .maskCommand, "shift": .maskShift, "option": .maskAlternate, "alt": .maskAlternate,
                                       "ctrl": .maskControl, "control": .maskControl]

/// 「cmd+shift+t」のような1つの組み合わせだけ。知らないキーなら false（何も押さない）
func press(_ combo: String) -> Bool {
    var flags: CGEventFlags = [], key: CGKeyCode?
    for part in combo.lowercased().split(separator: "+").map({ $0.trimmingCharacters(in: .whitespaces) }) {
        if let m = keyMods[part] { flags.insert(m) } else if let k = keyCodes[part], key == nil { key = k } else { return false }
    }
    guard let key else { return false }
    if key >= 123 && key <= 126 { flags.insert([.maskNumericPad, .maskSecondaryFn]) }
    let src = CGEventSource(stateID: .privateState)
    for down in [true, false] {
        let e = CGEvent(keyboardEventSource: src, virtualKey: key, keyDown: down)
        e?.flags = flags
        e?.post(tap: .cghidEventTap)
        usleep(8_000)
    }
    return true
}

func mouse(_ type: CGEventType, _ p: CGPoint, _ button: CGMouseButton = .left, clicks: Int64 = 1) {
    let e = CGEvent(mouseEventSource: CGEventSource(stateID: .privateState), mouseType: type, mouseCursorPosition: p, mouseButton: button)
    e?.setIntegerValueField(.mouseEventClickState, value: clicks)
    e?.post(tap: .cghidEventTap)
}

/// その場所のいちばん手前が、前のアプリのものか（上に重なった別の窓を押さない）
func ownsPoint(_ p: CGPoint, _ pid: pid_t) -> Bool {
    guard NSScreen.screens.contains(where: { s in  // 画面の外は押さない（AX は左上が原点）
        let top = (NSScreen.screens.first?.frame.maxY ?? 0) - s.frame.maxY
        return CGRect(x: s.frame.minX, y: top, width: s.frame.width, height: s.frame.height).contains(p)
    }) else { return false }
    var hit: AXUIElement?, owner: pid_t = 0
    guard AXUIElementCopyElementAtPosition(AXUIElementCreateSystemWide(), Float(p.x), Float(p.y), &hit) == .success, let hit else { return true }
    return AXUIElementGetPid(hit, &owner) != .success || owner == pid
}

/// 押したあと、持ち主のカーソルを元の場所に戻す
func click(_ p: CGPoint, button: CGMouseButton = .left, clicks: Int64 = 1) {
    let back = mouseNow()
    let (down, up): (CGEventType, CGEventType) = button == .right ? (.rightMouseDown, .rightMouseUp) : (.leftMouseDown, .leftMouseUp)
    mouse(.mouseMoved, p); usleep(15_000)
    for i in 1...max(1, clicks) { mouse(down, p, button, clicks: i); usleep(12_000); mouse(up, p, button, clicks: i); usleep(12_000) }
    usleep(40_000)
    CGWarpMouseCursorPosition(back)
}

func drag(_ a: CGPoint, _ b: CGPoint) {
    let back = mouseNow()
    mouse(.mouseMoved, a); usleep(20_000)
    mouse(.leftMouseDown, a); usleep(120_000)
    for i in 1...20 {
        let t = Double(i) / 20
        mouse(.leftMouseDragged, CGPoint(x: a.x + (b.x - a.x) * t, y: a.y + (b.y - a.y) * t)); usleep(12_000)
    }
    usleep(120_000)
    mouse(.leftMouseUp, b); usleep(60_000)
    CGWarpMouseCursorPosition(back)
}

func norm(_ s: String) -> String {
    (s.applyingTransform(.fullwidthToHalfwidth, reverse: false) ?? s).lowercased().filter { !$0.isWhitespace && $0 != "…" && $0 != "." }
}

/// 入っているアプリ：表示の名前・ファイルの名前 → 場所
func installedApps() -> [(names: [String], url: URL)] {
    let fm = FileManager.default
    var dirs = ["/Applications", "/Applications/Utilities", "/System/Applications", "/System/Applications/Utilities"].map { URL(fileURLWithPath: $0) }
    dirs.append(home.appendingPathComponent("Applications"))
    var out: [(names: [String], url: URL)] = [(["Finder", "ファインダー"], URL(fileURLWithPath: "/System/Library/CoreServices/Finder.app"))]
    for d in dirs {
        for u in (try? fm.contentsOfDirectory(at: d, includingPropertiesForKeys: nil)) ?? [] where u.pathExtension == "app" {
            var names = [u.deletingPathExtension().lastPathComponent]
            let shown = fm.displayName(atPath: u.path).replacingOccurrences(of: ".app", with: "")
            if !names.contains(shown) { names.append(shown) }
            // 日本語の名前（「システム設定」など）は、アプリの中の ja の表から
            if let loc = NSDictionary(contentsOf: u.appendingPathComponent("Contents/Resources/InfoPlist.loctable"))?["ja"] as? [String: Any]
                ?? NSDictionary(contentsOf: u.appendingPathComponent("Contents/Resources/ja.lproj/InfoPlist.strings")) as? [String: Any] {
                for k in ["CFBundleDisplayName", "CFBundleName"] { if let s = loc[k] as? String, !names.contains(s) { names.append(s) } }
            }
            out.append((names, u))
        }
    }
    return out
}

/// メニューの項目を、開かずに直接押す（「ファイル > 新規」か、項目の名前だけ）。見つからなければ、近い項目の名前を返す
func pressMenu(_ pid: pid_t, _ path: String) -> [String: Any] {
    let app = AXUIElementCreateApplication(pid)
    AXUIElementSetMessagingTimeout(app, 1.0)
    guard let bar = axElement(axAttr(app, kAXMenuBarAttribute as String)) else { return ["error": "no_menu"] }
    let want = path.split(whereSeparator: { ">＞›/".contains($0) }).map { norm(String($0)) }.filter { !$0.isEmpty }
    guard let last = want.last else { return ["error": "empty"] }
    var hits: [(AXUIElement, String)] = [], names: [String] = []
    func go(_ e: AXUIElement, _ trail: [String]) {
        for k in (axAttr(e, kAXChildrenAttribute as String) as? [AXUIElement]) ?? [] {
            let role = axText(k, kAXRoleAttribute as String), title = axText(k, kAXTitleAttribute as String)
            if role == "AXMenu" { go(k, trail); continue }
            if title.isEmpty || trail.isEmpty && title == "Apple" { continue }
            let t = trail + [title], kids = (axAttr(k, kAXChildrenAttribute as String) as? [AXUIElement]) ?? []
            if kids.isEmpty {
                if axText(k, kAXEnabledAttribute as String) != "0" {
                    let whole = t.map(norm)
                    if whole.last == last && want.dropLast().allSatisfy({ whole.contains($0) }) { hits.append((k, t.joined(separator: " > "))) }
                    if want.count < 2 || whole.first == want.first { names.append(t.joined(separator: " > ")) }
                }
            } else { go(k, t) }
        }
    }
    go(bar, [])
    guard hits.count == 1 else { return ["error": hits.isEmpty ? "no_item" : "many", "items": Array((hits.isEmpty ? names : hits.map { $0.1 }).prefix(60))] }
    let r = AXUIElementPerformAction(hits[0].0, kAXPressAction as CFString)
    return r == .success || r == .cannotComplete ? ["ok": true, "label": hits[0].1] : ["error": "press_failed"]
}

func serveAct() {
    let url = dir.appendingPathComponent("act_req.json")
    guard let d = try? Data(contentsOf: url) else { return }
    try? FileManager.default.removeItem(at: url)
    guard let r = try? JSONDecoder().decode(ActReq.self, from: d), !r.id.isEmpty, abs(now() - r.ts) < 5 else { return }
    func reply(_ more: [String: Any]) { writeJSON(["id": r.id].merging(more) { $1 }, "act_res.json") }
    guard let c = readControl(), now() - c.ts < 120 else { return reply(["error": "stopped"]) }
    if r.op == "apps" { return reply(["ok": true, "apps": installedApps().map { $0.names }]) }
    if c.paused { return reply(["error": "paused"]) }
    if screenLocked() { return reply(["error": "locked"]) }
    guard axTrusted(prompt: false) else { return reply(["error": "no_ax_permission"]) }
    if r.op == "rest" { lastLook.rest(); return reply(["ok": true, "x": Int(mouseNow().x), "y": Int(mouseNow().y)]) }
    if r.op == "open" {
        let want = norm(r.text ?? "")
        guard !want.isEmpty, let hit = installedApps().first(where: { $0.names.contains { norm($0) == want } }) else { return reply(["error": "no_app"]) }
        let done = DispatchSemaphore(value: 0)
        let conf = NSWorkspace.OpenConfiguration()
        conf.activates = true
        final class Box: @unchecked Sendable { var pid: pid_t = 0 }
        let box = Box()
        NSWorkspace.shared.openApplication(at: hit.url, configuration: conf) { app, _ in box.pid = app?.processIdentifier ?? 0; done.signal() }
        guard done.wait(timeout: .now() + 8) == .success, box.pid != 0 else { return reply(["error": "open_failed"]) }
        for _ in 0..<40 where frontWindow()?.pid != box.pid { usleep(50_000) }  // 窓が前に出るまで（窓の無いアプリもある）
        lastLook.rest()
        return reply(["ok": true, "label": hit.names.last ?? ""])
    }
    // ここから先は、直前に読んだ窓に対してだけ
    guard let look = r.look, let pid = lastLook.front(look) else { return reply(["error": "stale"]) }
    guard NSWorkspace.shared.frontmostApplication?.processIdentifier == pid, let f = frontWindow(), f.pid == pid else { return reply(["error": "changed"]) }
    if excludedReason(f, c) != nil { return reply(["error": "excluded"]) }
    if lastLook.moved() || NSEvent.pressedMouseButtons != 0 { return reply(["error": "user"]) }  // 持ち主がマウスを使っている：譲る
    defer { lastLook.rest() }

    /// 番号か場所 → 部品と、押す点。番号の部品が変わっていたら使わない
    func target(_ n: Int?, _ x: Double?, _ y: Double?) -> (e: AXUIElement?, p: CGPoint)? {
        if let n {
            guard let (e, name) = lastLook.get(look, n), elementName(e) == name, let b = axFrame(e), b.width > 0 else { return nil }
            let seen = f.bounds.isEmpty ? b : b.intersection(f.bounds)  // 見えている所のまん中
            let v = seen.isNull || seen.isEmpty ? b : seen
            return (e, CGPoint(x: v.midX, y: v.midY))
        }
        guard let x, let y, f.bounds.contains(CGPoint(x: x, y: y)) else { return nil }
        return (nil, CGPoint(x: x, y: y))
    }

    switch r.op {
    case "click", "double", "right":
        guard let t = target(r.n, r.x, r.y) else { return reply(["error": "gone"]) }
        if r.op == "click", let e = t.e {
            let role = axText(e, kAXRoleAttribute as String)
            var acts: CFArray?
            AXUIElementCopyActionNames(e, &acts)
            let direct = ["AXButton", "AXCheckBox", "AXRadioButton", "AXMenuItem", "AXPopUpButton", "AXMenuButton", "AXDisclosureTriangle", "AXLink", "AXTab"]
            if direct.contains(role), (acts as? [String] ?? []).contains(kAXPressAction as String) {
                AXUIElementSetMessagingTimeout(e, 1.0)
                let res = AXUIElementPerformAction(e, kAXPressAction as CFString)  // カーソルを動かさずに押す
                if res == .success || res == .cannotComplete { return reply(["ok": true, "how": "ax"]) }  // cannotComplete：メニューや確認の窓が開いて待っている
            }
        }
        guard ownsPoint(t.p, pid) else { return reply(["error": "covered"]) }
        click(t.p, button: r.op == "right" ? .right : .left, clicks: r.op == "double" ? 2 : 1)
        reply(["ok": true, "how": "mouse"])
    case "type":
        guard let text = r.text, !text.isEmpty else { return reply(["error": "empty"]) }
        if r.n != nil || r.x != nil {
            guard let t = target(r.n, r.x, r.y) else { return reply(["error": "gone"]) }
            if isSecure(t.e) { return reply(["error": "secure"]) }
            if t.e == nil || AXUIElementSetAttributeValue(t.e!, kAXFocusedAttribute as CFString, kCFBooleanTrue) != .success || axText(t.e!, kAXFocusedAttribute as String) != "1" {
                guard ownsPoint(t.p, pid) else { return reply(["error": "covered"]) }
                click(t.p)
            }
            usleep(80_000)
        }
        let focus = focusedElement(pid)
        if isSecure(focus) { return reply(["error": "secure"]) }
        if r.replace == true { _ = press("cmd+a"); usleep(40_000) }
        paste(text)
        reply(["ok": true])
    case "key":
        if isSecure(focusedElement(pid)) { return reply(["error": "secure"]) }
        for _ in 0..<max(1, min(r.amount ?? 1, 20)) { guard press(r.keys ?? "") else { return reply(["error": "bad_key"]) } }
        reply(["ok": true])
    case "scroll":
        let t = r.n != nil || r.x != nil ? target(r.n, r.x, r.y)?.p : nil
        let p = t ?? CGPoint(x: f.bounds.midX, y: f.bounds.midY)
        guard ownsPoint(p, pid) else { return reply(["error": "covered"]) }
        let back = mouseNow(), total = max(-400, min(r.amount ?? -10, 400))
        mouse(.mouseMoved, p); usleep(15_000)
        for i in 0..<max(1, abs(total) / 5) where i * 5 < abs(total) {
            CGEvent(scrollWheelEvent2Source: CGEventSource(stateID: .privateState), units: .line, wheelCount: 1, wheel1: total > 0 ? 5 : -5, wheel2: 0, wheel3: 0)?.post(tap: .cghidEventTap)
            usleep(6_000)
        }
        usleep(40_000)
        CGWarpMouseCursorPosition(back)
        reply(["ok": true])
    case "drag":
        guard let a = target(r.n, r.x, r.y), let b = target(r.n2, r.x2, r.y2) else { return reply(["error": "gone"]) }
        guard ownsPoint(a.p, pid), ownsPoint(b.p, pid) else { return reply(["error": "covered"]) }
        drag(a.p, b.p)
        reply(["ok": true])
    case "menu": reply(pressMenu(pid, r.text ?? ""))
    default: reply(["error": "unknown"])
    }
}

func nap(_ sec: Double) async { try? await Task.sleep(for: .milliseconds(Int(sec * 1000))) }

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
        // 声で書く：画面を読んでいる途中でも待たせないよう、別の糸で見る
        Thread.detachNewThread { while true { autoreleasepool { serveType(); serveAct() }; usleep(25_000) } }
        // 画面の部品を読む係も、記録の間隔を待たせない（操作モードは、1手ごとに読み直す）
        Task.detached { while true { await serveHands(); try? await Task.sleep(for: .milliseconds(30)) } }
        writeStatus("rec")  // 作り直した直後は、最初の文字読みに30秒ほどかかる。その前から、手と操作モードは使える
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
