// RayIsland：画面の右の端に出る、Ray の小さな窓（Dynamic Island の感覚）
//
// 邪魔にならないように：
// - ふだんは何も出さない。カーソルを「いま使っている画面」の外側の右の端に少し置いたときだけ、その画面に出る
//   （画面と画面のつなぎ目の端では出ない・ドラッグ中は出ない）
// - ほかのアプリのフォーカスを取らない（押しても、使っていたアプリはそのまま）。カーソルが離れたら引っこむ。Esc でも閉じる
// - Ray が聞いている・考えている・話している間だけ、右の端に細い印を出す。印はクリックを素通りする
// - 画面共有・スクリーンショット・画面の記録（RayScreen）には写らない
// できること：使える残り（丸いメーター）・画面の記録（共同操作モード）の入り切り・Ray に書いて頼む・話を止める・画面を開く
//
// Ray（127.0.0.1:<port>）の /events で様子を受け、頼みは X-Ray: 1 を付けて送る（Ray の画面と同じ決まり）。
// ビルドは island/build.sh（~/.ray/RayIsland.app）

import AppKit
import SwiftUI

// ---------------------------------------------------------------- Ray とのやり取り

struct Ring: Identifiable {
    let id: String
    let name: String
    let icon: String   // SF Symbols
    let pct: Double?
}

@MainActor
final class Model: ObservableObject {
    @Published var connected = false
    @Published var rayState = "idle"
    @Published var answer = ""
    @Published var rings: [Ring] = []
    @Published var screenState: String? = nil   // rec / paused / excluded / idle / dead / no_permission（共同操作モードを使っていなければ nil）
    @Published var screenNote = ""
    @Published var sent = ""
    let base: URL

    init(port: Int) { base = URL(string: "http://127.0.0.1:\(port)")! }

    var active: Bool { ["listening", "thinking", "speaking"].contains(rayState) }

    func listen() async {
        while true {
            do {
                var req = URLRequest(url: base.appendingPathComponent("events"))
                req.timeoutInterval = 60 * 60 * 24
                let (bytes, _) = try await URLSession.shared.bytes(for: req)
                for try await line in bytes.lines where line.hasPrefix("data: ") {
                    connected = true
                    if let d = try? JSONSerialization.jsonObject(with: Data(line.dropFirst(6).utf8)) as? [String: Any] { take(d) }
                }
            } catch {}
            connected = false
            try? await Task.sleep(for: .seconds(3))
        }
    }

    func take(_ d: [String: Any]) {
        rayState = d["state"] as? String ?? "idle"
        if let a = d["answer"] as? String, !a.isEmpty { answer = a }
        if let u = d["usage"] as? [String: Any] { rings = Model.rings(u) }
        if let s = d["screen"] as? [String: Any], let st = s["state"] as? String {
            screenState = st
            screenNote = s["note"] as? String ?? ""
        }
    }

    /// 机の画面の右の帯と同じ：AI ごとに、いちばん少ない枠の残り（％）
    static func rings(_ u: [String: Any]) -> [Ring] {
        func num(_ v: Any?) -> Double? { (v as? NSNumber)?.doubleValue }
        var out: [Ring] = []
        let c = u["claude"] as? [String: Any] ?? [:]
        let cw = ["five_hour", "seven_day"].compactMap { num((c[$0] as? [String: Any])?["left"]) }
        out.append(Ring(id: "claude", name: "Claude", icon: "sparkle", pct: (c["ok"] as? Bool == true && !cw.isEmpty) ? cw.min() : nil))
        if let x = u["codex"] as? [String: Any] {
            let w = (x["windows"] as? [[String: Any]] ?? []).compactMap { num($0["left"]) }
            out.append(Ring(id: "codex", name: "Codex", icon: "terminal", pct: (x["ok"] as? Bool == true && !w.isEmpty) ? w.min() : nil))
        }
        if let g = u["gemini"] as? [String: Any] {
            let ok = g["ok"] as? Bool == true
            let lim = num(g["limit"]) ?? 0
            out.append(Ring(id: "gemini", name: "Gemini", icon: "diamond", pct: ok && lim > 0 ? 100 * (num(g["left"]) ?? 0) / lim : nil))
        }
        if let fr = u["free"] as? [[String: Any]], !fr.isEmpty {
            let l = fr.filter { $0["ok"] as? Bool == true && (num($0["limit"]) ?? 0) > 0 }
            let left = l.reduce(0.0) { $0 + (num($1["left"]) ?? 0) }, lim = l.reduce(0.0) { $0 + (num($1["limit"]) ?? 0) }
            out.append(Ring(id: "free", name: "無料枠", icon: "square.stack.3d.up", pct: lim > 0 ? 100 * left / lim : nil))
        }
        if let t = u["tavily"] as? [String: Any] {
            let lim = num(t["limit"]) ?? 0
            out.append(Ring(id: "search", name: "検索", icon: "magnifyingglass", pct: t["ok"] as? Bool == true && lim > 0 ? 100 * (num(t["left"]) ?? 0) / lim : nil))
        }
        return out
    }

    @discardableResult
    func post(_ path: String, _ body: [String: Any]) async -> [String: Any]? {
        var req = URLRequest(url: base.appendingPathComponent(path))
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.setValue("1", forHTTPHeaderField: "X-Ray")  // この Mac の Ray の画面からの頼み（ほかのサイトからは送れない印）
        req.httpBody = try? JSONSerialization.data(withJSONObject: body)
        guard let (data, resp) = try? await URLSession.shared.data(for: req), (resp as? HTTPURLResponse)?.statusCode == 200 else { return nil }
        return (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] ?? [:]
    }

    func ask(_ text: String) {
        let t = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !t.isEmpty else { return }
        sent = t
        Task { await post("api/ask", ["text": t]) }
    }

    func setScreen(_ on: Bool) { Task { await post("api/screen", ["on": on]) } }
    func stop() { Task { await post("api/stop", [:]) } }
    func open(_ path: String) { NSWorkspace.shared.open(base.appendingPathComponent(path)) }
}

// ---------------------------------------------------------------- 見た目（机の画面の右の帯と同じ色）

extension Color {
    static let ink = Color(red: 0x14 / 255, green: 0x12 / 255, blue: 0x10 / 255)
    static let track = Color(red: 0x2e / 255, green: 0x2a / 255, blue: 0x26 / 255)
    static let fg = Color(red: 0xf3 / 255, green: 0xee / 255, blue: 0xe9 / 255)
    static let sub = Color(red: 0xa2 / 255, green: 0x9b / 255, blue: 0x93 / 255)
    static let acc = Color(red: 1, green: 0x6a / 255, blue: 0x1a / 255)
    static let low = Color(red: 1, green: 0x44 / 255, blue: 0x38 / 255)
}

struct RingView: View {
    let r: Ring
    var body: some View {
        let p = r.pct.map { max(0, min(100, $0.rounded())) }
        let tint: Color = (p ?? 100) <= 20 && p != nil ? .low : .acc
        VStack(spacing: 4) {
            ZStack {
                Circle().stroke(Color.track, lineWidth: 4)
                if let p, p > 0 {
                    Circle().trim(from: 0, to: p / 100).stroke(tint, style: StrokeStyle(lineWidth: 4, lineCap: .round)).rotationEffect(.degrees(-90))
                }
                Image(systemName: r.icon).font(.system(size: 13, weight: .medium)).foregroundStyle(p == nil ? Color.sub : Color.fg)
            }
            .frame(width: 38, height: 38)
            Text(p.map { "\(Int($0))%" } ?? "—").font(.system(size: 11).monospacedDigit()).foregroundStyle(p == nil ? Color.sub : (tint == .low ? Color.low : Color.fg))
        }
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("\(r.name) 残り \(p.map { "\(Int($0))%" } ?? "不明")")
    }
}

struct IslandView: View {
    @ObservedObject var m: Model
    @FocusState var typing: Bool
    @State var text = ""
    var onTyping: (Bool) -> Void = { _ in }

    var stateLabel: String {
        guard m.connected else { return "RAY // OFFLINE" }
        return "RAY // " + (["listening": "LISTENING", "thinking": "THINKING", "speaking": "SPEAKING", "confirm": "CONFIRM"][m.rayState] ?? "READY")
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack {
                Circle().fill(m.active ? Color.acc : (m.connected ? Color.sub : Color.low)).frame(width: 7, height: 7)
                Text(stateLabel).font(.system(size: 11, weight: .semibold).monospaced()).foregroundStyle(Color.fg)
                Spacer()
                if m.active {
                    Button { m.stop() } label: { Image(systemName: "stop.fill") }
                        .buttonStyle(.plain).foregroundStyle(Color.fg).help("話を止める").accessibilityLabel("話を止める")
                }
            }
            if !m.rings.isEmpty {
                HStack(spacing: 10) { ForEach(m.rings) { RingView(r: $0) } }
            }
            screenRow
            Divider().overlay(Color.track)
            // Ray に書いて頼む（声と同じ。答えは声と、下の1行に出る）
            HStack(spacing: 8) {
                TextField("Ray に頼む", text: $text)
                    .textFieldStyle(.plain).font(.system(size: 13)).foregroundStyle(Color.fg)
                    .padding(.horizontal, 10).padding(.vertical, 8)
                    .background(RoundedRectangle(cornerRadius: 10).fill(Color.track))
                    .focused($typing)
                    .onSubmit { m.ask(text); text = "" }
                    .disabled(!m.connected)
                Button { m.ask(text); text = "" } label: { Image(systemName: "arrow.up.circle.fill").font(.system(size: 20)) }
                    .buttonStyle(.plain).foregroundStyle(text.isEmpty ? Color.sub : Color.acc).disabled(text.isEmpty || !m.connected)
                    .accessibilityLabel("送る")
            }
            .onChange(of: typing) { _, v in onTyping(v) }
            if !m.answer.isEmpty {
                Text(m.answer).font(.system(size: 12)).foregroundStyle(Color.sub).lineLimit(3)
            }
            HStack(spacing: 14) {
                link("rectangle.on.rectangle", "Ray の画面", "")
                link("bubble.left.and.bubble.right", "チャット", "chat")
            }
        }
        .padding(16)
        .frame(width: 292, alignment: .leading)
        .background(UnevenRoundedRectangle(topLeadingRadius: 26, bottomLeadingRadius: 26).fill(Color.ink))
        .environment(\.colorScheme, .dark)
    }

    @ViewBuilder var screenRow: some View {
        let st = m.screenState
        HStack(spacing: 10) {
            Image(systemName: "display").foregroundStyle(st == "rec" ? Color.acc : Color.sub)
            VStack(alignment: .leading, spacing: 2) {
                Text("SCREEN // " + (st.map { ["rec": "REC", "paused": "PAUSED", "excluded": "EXCLUDED", "idle": "IDLE", "no_permission": "NO ACCESS"][$0] ?? "OFF" } ?? "OFF"))
                    .font(.system(size: 11, weight: .semibold).monospaced()).foregroundStyle(Color.fg)
                Text(st == nil ? "共同操作モードは使っていません" : m.screenNote).font(.system(size: 11)).foregroundStyle(Color.sub).lineLimit(2)
            }
            Spacer()
            if st != nil {
                Toggle("", isOn: Binding(get: { st != "paused" && st != "dead" }, set: { m.setScreen($0) }))
                    .toggleStyle(.switch).tint(Color.acc).labelsHidden().controlSize(.small)
                    .accessibilityLabel("画面の共同作業")
            }
        }
    }

    func link(_ icon: String, _ label: String, _ path: String) -> some View {
        Button { m.open(path) } label: { Label(label, systemImage: icon).font(.system(size: 12)) }
            .buttonStyle(.plain).foregroundStyle(Color.sub)
    }
}

struct PillView: View {  // Ray が動いている間だけ出る、細い印
    var body: some View {
        UnevenRoundedRectangle(topLeadingRadius: 4, bottomLeadingRadius: 4).fill(Color.acc).frame(width: 5, height: 64)
            .shadow(color: Color.acc.opacity(0.6), radius: 6)
    }
}

// ---------------------------------------------------------------- 窓（ほかのアプリのフォーカスを取らない）

final class Panel: NSPanel {
    var onEscape: () -> Void = {}
    override var canBecomeKey: Bool { true }
    override var canBecomeMain: Bool { false }
    override func cancelOperation(_ sender: Any?) { onEscape() }
}

func makePanel() -> Panel {
    let p = Panel(contentRect: .zero, styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: true)
    p.isFloatingPanel = true
    p.level = .statusBar
    p.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .stationary, .ignoresCycle]
    p.backgroundColor = .clear
    p.isOpaque = false
    p.hasShadow = true
    p.hidesOnDeactivate = false
    p.isMovable = false
    p.sharingType = .none  // 画面共有・スクリーンショット・画面の記録に写さない
    return p
}

@MainActor
final class Controller {
    let m: Model
    let island = makePanel()
    let pill = makePanel()
    var typing = false
    var edgeSince: Date? = nil
    var awaySince: Date? = nil
    var shown = false
    let reduceMotion = NSWorkspace.shared.accessibilityDisplayShouldReduceMotion

    init(m: Model) {
        self.m = m
        island.contentView = NSHostingView(rootView: IslandView(m: m, onTyping: { [weak self] v in self?.typing = v }))
        island.onEscape = { [weak self] in self?.hide() }
        pill.contentView = NSHostingView(rootView: PillView())
        pill.ignoresMouseEvents = true  // 印はクリックを素通り
        pill.hasShadow = false
        Timer.scheduledTimer(withTimeInterval: 0.08, repeats: true) { [weak self] _ in MainActor.assumeIsolated { self?.tick() } }
    }

    /// カーソルのある画面の、外側の右の端（右にほかの画面が無い）にいるか
    func edgeScreen(_ p: NSPoint) -> NSScreen? {
        guard let s = NSScreen.screens.first(where: { NSMouseInRect(p, $0.frame, false) }) else { return nil }
        let f = s.frame
        guard p.x >= f.maxX - 2, abs(p.y - f.midY) < f.height * 0.3 else { return nil }
        if NSScreen.screens.contains(where: { $0 != s && NSMouseInRect(NSPoint(x: p.x + 4, y: p.y), $0.frame, false) }) { return nil }
        return s
    }

    func tick() {
        let p = NSEvent.mouseLocation
        if !shown {
            if NSEvent.pressedMouseButtons == 0, let s = edgeScreen(p) {
                edgeSince = edgeSince ?? Date()
                if Date().timeIntervalSince(edgeSince!) > 0.25 { show(on: s) }  // 少し置いたときだけ（通りすぎたときは出さない）
            } else {
                edgeSince = nil
            }
        } else if !typing {
            if island.frame.insetBy(dx: -28, dy: -28).contains(p) {
                awaySince = nil
            } else {
                awaySince = awaySince ?? Date()
                if Date().timeIntervalSince(awaySince!) > 0.6 { hide() }
            }
        }
        updatePill()
    }

    func show(on s: NSScreen) {
        shown = true
        awaySince = nil
        edgeSince = nil
        let size = island.contentView!.fittingSize
        let vf = s.visibleFrame
        let y = min(max(NSEvent.mouseLocation.y - size.height / 2, vf.minY + 8), vf.maxY - size.height - 8)
        let to = NSRect(x: s.frame.maxX - size.width, y: y, width: size.width, height: size.height)
        island.setFrame(reduceMotion ? to : to.offsetBy(dx: size.width, dy: 0), display: false)
        island.alphaValue = reduceMotion ? 1 : 0
        island.orderFrontRegardless()
        if !reduceMotion {
            NSAnimationContext.runAnimationGroup { c in
                c.duration = 0.18
                island.animator().setFrame(to, display: true)
                island.animator().alphaValue = 1
            }
        }
    }

    func hide() {
        guard shown else { return }
        shown = false
        typing = false
        island.makeFirstResponder(nil)
        let f = island.frame
        if reduceMotion { island.orderOut(nil); return }
        NSAnimationContext.runAnimationGroup({ c in
            c.duration = 0.15
            island.animator().setFrame(f.offsetBy(dx: f.width, dy: 0), display: true)
            island.animator().alphaValue = 0
        }, completionHandler: { [weak self] in MainActor.assumeIsolated { if self?.shown == false { self?.island.orderOut(nil) } } })
    }

    /// Ray が動いている間だけ、いま使っている画面（フォーカスのある画面）の右の端に細い印
    func updatePill() {
        guard m.active, !shown, let s = NSScreen.main else { pill.orderOut(nil); return }
        let f = NSRect(x: s.frame.maxX - 7, y: s.frame.midY - 36, width: 7, height: 72)
        if pill.frame != f { pill.setFrame(f, display: true) }
        if !pill.isVisible { pill.orderFrontRegardless() }
    }
}

// ---------------------------------------------------------------- 本体

final class AppDelegate: NSObject, NSApplicationDelegate {
    var controller: Controller?

    func applicationDidFinishLaunching(_ n: Notification) {
        let args = CommandLine.arguments
        if let i = args.firstIndex(of: "--snapshot"), let out = args[safe: i + 1] {  // 試し用：見本の中身で窓を PNG に書き出す
            MainActor.assumeIsolated {
                let m = Model(port: 1)
                m.connected = true; m.rayState = "thinking"; m.answer = "締切は12月20日です。参加費は3500円でした。"
                m.screenState = "rec"; m.screenNote = "画面を文字で記録しています"
                m.rings = [Ring(id: "claude", name: "Claude", icon: "sparkle", pct: 73), Ring(id: "codex", name: "Codex", icon: "terminal", pct: 18),
                           Ring(id: "gemini", name: "Gemini", icon: "diamond", pct: 52), Ring(id: "free", name: "無料枠", icon: "square.stack.3d.up", pct: 90),
                           Ring(id: "search", name: "検索", icon: "magnifyingglass", pct: nil)]
                let r = ImageRenderer(content: IslandView(m: m).padding(20).background(Color(white: 0.92)))
                r.scale = 2
                if let img = r.nsImage, let tiff = img.tiffRepresentation, let rep = NSBitmapImageRep(data: tiff),
                   let png = rep.representation(using: .png, properties: [:]) { try? png.write(to: URL(fileURLWithPath: out)) }
            }
            exit(0)
        }
        let port = args.firstIndex(of: "--port").flatMap { Int(args[safe: $0 + 1] ?? "") } ?? 8765
        MainActor.assumeIsolated {
            let m = Model(port: port)
            controller = Controller(m: m)
            Task { await m.listen() }
        }
    }
}

extension Array {
    subscript(safe i: Int) -> Element? { indices.contains(i) ? self[i] : nil }
}

@main
struct Main {
    static func main() {
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)  // Dock とメニューバーに出さない
        let d = AppDelegate()
        app.delegate = d
        app.run()
    }
}
