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
import Combine

// ---------------------------------------------------------------- Ray とのやり取り

struct Ring: Identifiable {
    let id: String
    let name: String
    let icon: String   // SF Symbols
    let pct: Double?
    var why: String = ""  // 残りが分からないときの理由（「エラー 401」など）
}

@MainActor
final class Model: ObservableObject {
    @Published var connected = false
    @Published var rayState = "idle"
    @Published var answer = ""
    @Published var speaking = ""      // いま読み上げている1文
    @Published var question = ""      // いまの頼み（声でも書いても）
    @Published var step = ""         // 考えている間の、いちばん新しい進み具合（「いまの画面を読みました：Code」など）
    @Published var rings: [Ring] = []
    @Published var screenState: String? = nil   // rec / paused / excluded / idle / dead / no_permission（共同操作モードを使っていなければ nil）
    @Published var screenNote = ""
    @Published var waiting = false    // 書いて頼んだあと、答えが出るまで（前の答えを出さない）
    @Published var chat = false { didSet { if chat != oldValue { onMode(chat) } } }  // チャットボタンで、入力の形に変える
    var onMode: (Bool) -> Void = { _ in }
    var sawBusy = false
    let base: URL

    init(port: Int) { base = URL(string: "http://127.0.0.1:\(port)")! }

    var active: Bool { ["listening", "thinking", "speaking"].contains(rayState) }
    var screenUsable: Bool { screenState != nil && screenState != "dead" && screenState != "no_permission" }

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
        speaking = rayState == "speaking" ? (d["text"] as? String ?? "") : ""
        if let q = d["question"] as? String, !q.isEmpty { question = q }
        let steps = d["steps"] as? [[String: Any]] ?? []
        step = steps.last?["text"] as? String ?? ""
        if active { sawBusy = true }
        // 書いて頼んだあとは、いったん動き出して、また待機（か確認待ち）に戻るまで、前の答えを出さない
        if waiting && sawBusy && !active { waiting = false }
        if !waiting, let a = d["answer"] as? String, !a.isEmpty { answer = a }
        if let u = d["usage"] as? [String: Any] { rings = Model.rings(u) }
        if let s = d["screen"] as? [String: Any], let st = s["state"] as? String {
            screenState = st
            screenNote = s["note"] as? String ?? ""
        }
    }

    /// 机の画面の右の帯と同じ：AI ごとに、いちばん少ない枠の残り（％）
    static func rings(_ u: [String: Any]) -> [Ring] {
        func num(_ v: Any?) -> Double? { (v as? NSNumber)?.doubleValue }
        func why(_ x: [String: Any]) -> String { x["ok"] as? Bool == true ? "" : (x["why"] as? String ?? "分かりません") }
        var out: [Ring] = []
        let c = u["claude"] as? [String: Any] ?? [:]
        let cw = ["five_hour", "seven_day"].compactMap { num((c[$0] as? [String: Any])?["left"]) }
        out.append(Ring(id: "claude", name: "Claude", icon: "sparkle", pct: (c["ok"] as? Bool == true && !cw.isEmpty) ? cw.min() : nil, why: why(c)))
        if let x = u["codex"] as? [String: Any] {
            let w = (x["windows"] as? [[String: Any]] ?? []).compactMap { num($0["left"]) }
            out.append(Ring(id: "codex", name: "Codex", icon: "terminal", pct: (x["ok"] as? Bool == true && !w.isEmpty) ? w.min() : nil, why: why(x)))
        }
        if let g = u["gemini"] as? [String: Any] {
            let ok = g["ok"] as? Bool == true
            let lim = num(g["limit"]) ?? 0
            out.append(Ring(id: "gemini", name: "Gemini", icon: "diamond", pct: ok && lim > 0 ? 100 * (num(g["left"]) ?? 0) / lim : nil, why: why(g)))
        }
        if let fr = u["free"] as? [[String: Any]], !fr.isEmpty {
            let l = fr.filter { $0["ok"] as? Bool == true && (num($0["limit"]) ?? 0) > 0 }
            let left = l.reduce(0.0) { $0 + (num($1["left"]) ?? 0) }, lim = l.reduce(0.0) { $0 + (num($1["limit"]) ?? 0) }
            out.append(Ring(id: "free", name: "無料枠", icon: "square.stack.3d.up", pct: lim > 0 ? 100 * left / lim : nil))
        }
        if let t = u["tavily"] as? [String: Any] {
            let lim = num(t["limit"]) ?? 0
            out.append(Ring(id: "search", name: "検索", icon: "magnifyingglass", pct: t["ok"] as? Bool == true && lim > 0 ? 100 * (num(t["left"]) ?? 0) / lim : nil, why: why(t)))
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

    /// screen：画面の横の窓のチャットから書いた頼み。Ray は、いまの画面をその場で読んで添える（画面と関係なければ触れない）
    func ask(_ text: String, screen: Bool = false) {
        let t = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !t.isEmpty else { return }
        question = t
        answer = ""
        step = ""
        waiting = true
        sawBusy = false
        Task {
            if await post("api/ask", ["text": t, "screen": screen && screenUsable]) == nil { waiting = false; answer = "Ray に届きませんでした。Ray が動いているか確かめてください。" }
        }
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
    // 状態の色（Design/アプリ/Ray.md：待機 青・聞き取り 緑・考え中 黄・話し中 ピンク・確認待ち 赤）
    static let sIdle = Color(red: 0x5b / 255, green: 0x9b / 255, blue: 1)
    static let sListen = Color(red: 0x3d / 255, green: 0xd6 / 255, blue: 0x8c / 255)
    static let sThink = Color(red: 1, green: 0xc8 / 255, blue: 0x3d / 255)
    static let sSpeak = Color(red: 1, green: 0x6f / 255, blue: 0xb5 / 255)
    static let sConfirm = Color(red: 1, green: 0x44 / 255, blue: 0x38 / 255)
}

/// Ray の状態：色だけで伝えない（色・アイコン・字）
struct RayState {
    let label: String
    let short: String
    let icon: String
    let color: Color
    init(_ s: String, connected: Bool) {
        switch connected ? s : "off" {
        case "listening": (label, short, icon, color) = ("聞いています", "聞く", "mic.fill", .sListen)
        case "thinking": (label, short, icon, color) = ("考えています", "考え中", "ellipsis", .sThink)
        case "speaking": (label, short, icon, color) = ("話しています", "話し中", "speaker.wave.2.fill", .sSpeak)
        case "confirm": (label, short, icon, color) = ("確認待ち", "確認", "questionmark.circle.fill", .sConfirm)
        case "off": (label, short, icon, color) = ("Ray につながっていません", "未接続", "bolt.horizontal.circle", .low)
        default: (label, short, icon, color) = ("待機中", "待機", "circle.fill", .sIdle)
        }
    }
}

/// 画面の記録（共同操作モード）の状態を、やさしい言葉で
func screenWords(_ st: String?) -> (short: String, on: Bool) {
    switch st {
    case "rec": return ("記録中", true)
    case "excluded": return ("記録外", true)
    case "idle": return ("休み", true)
    case "paused": return ("止めた", false)
    case "no_permission": return ("許可なし", false)
    case nil: return ("使っていない", false)
    default: return ("停止", false)
    }
}

struct RingView: View {
    let r: Ring
    var body: some View {
        let p = r.pct.map { max(0, min(100, $0.rounded())) }
        let tint: Color = (p ?? 100) <= 20 && p != nil ? .low : .acc
        VStack(spacing: 2) {
            ZStack {
                Circle().stroke(Color.track, lineWidth: 3)
                if let p, p > 0 {
                    Circle().trim(from: 0, to: p / 100).stroke(tint, style: StrokeStyle(lineWidth: 3, lineCap: .round)).rotationEffect(.degrees(-90))
                }
                if p == nil && !r.why.isEmpty {
                    Image(systemName: "exclamationmark.triangle.fill").font(.system(size: 11)).foregroundStyle(Color.low)
                } else {
                    Image(systemName: r.icon).font(.system(size: 11, weight: .medium)).foregroundStyle(p == nil ? Color.sub : Color.fg)
                }
            }
            .frame(width: 30, height: 30)
            Text(r.name).font(.system(size: 10)).foregroundStyle(Color.sub).lineLimit(1)
            Text(p.map { "\(Int($0))%" } ?? (r.why.isEmpty ? "—" : "エラー")).font(.system(size: 11).monospacedDigit())
                .foregroundStyle(p == nil ? (r.why.isEmpty ? Color.sub : Color.low) : (tint == .low ? Color.low : Color.fg))
        }
        .help(p == nil ? "\(r.name)：\(r.why.isEmpty ? "残りが分かりません" : r.why)" : "\(r.name)：残り \(Int(p!))%")
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("\(r.name) 残り \(p.map { "\(Int($0))%" } ?? (r.why.isEmpty ? "不明" : r.why))")
    }
}

/// 押せる丸いボタンと、その下の短い字（アイコンだけで分からせない）
struct DockButton: View {
    let icon: String
    let label: String
    var fill: Color = .track
    var ink: Color = .fg
    var labelColor: Color = .sub
    let help: String
    let action: () -> Void
    var body: some View {
        Button(action: action) {
            VStack(spacing: 4) {
                ZStack { Circle().fill(fill); Image(systemName: icon).font(.system(size: 15, weight: .medium)).foregroundStyle(ink) }
                    .frame(width: 40, height: 40)
                Text(label).font(.system(size: 11)).foregroundStyle(labelColor).lineLimit(1).fixedSize()
            }
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain).help(help).accessibilityLabel(help)
    }
}

/// いまの状態の札（帯のいちばん上）
struct StateBadge: View {
    @ObservedObject var m: Model
    var body: some View {
        let st = RayState(m.rayState, connected: m.connected)
        VStack(spacing: 4) {
            Image(systemName: st.icon).font(.system(size: 14, weight: .semibold)).foregroundStyle(st.color)
                .symbolEffect(.pulse, isActive: m.active)
            Text(st.short).font(.system(size: 11, weight: .semibold)).foregroundStyle(st.color)
        }
        .help(st.label).accessibilityElement(children: .ignore).accessibilityLabel(st.label)
    }
}

/// ふだんの形：上に状態と、よく使うボタン（頼む・画面・止める・はい／いいえ）。下に AI ごとの残り
struct DockView: View {
    @ObservedObject var m: Model

    var body: some View {
        let sw = screenWords(m.screenState)
        VStack(spacing: 12) {
            StateBadge(m: m)
            if m.rayState == "confirm" {
                DockButton(icon: "checkmark", label: "はい", fill: .sListen, ink: .ink, labelColor: .fg, help: "はい（実行する）") { m.ask("はい") }
                DockButton(icon: "xmark", label: "いいえ", help: "いいえ（やめる）") { m.ask("いいえ") }
            } else if m.active {
                DockButton(icon: "stop.fill", label: "止める", fill: .fg, ink: .ink, labelColor: .fg, help: "話を止める") { m.stop() }
            }
            Rectangle().fill(Color.track).frame(width: 48, height: 1)
            DockButton(icon: "bubble.left.fill", label: "頼む", help: "Ray に書いて頼む・いまの画面について聞く") { m.chat = true }
                .disabled(!m.connected)
            // 画面の共同作業（共同操作モード）の入り切り。使っていなければ押せない
            DockButton(icon: "display", label: sw.short, fill: sw.on ? .acc : .track, ink: sw.on ? .ink : .fg,
                       labelColor: sw.on ? .fg : .sub,
                       help: m.screenState == nil ? "共同操作モードは使っていません" : "\(m.screenNote)。押すと\(sw.on ? "止めます" : "始めます")") {
                m.setScreen(!sw.on)
            }
            .disabled(m.screenState == nil || !m.connected)
            .accessibilityValue(sw.on ? "オン" : "オフ")
            Rectangle().fill(Color.track).frame(width: 48, height: 1)
            ForEach(m.rings) { RingView(r: $0) }
        }
        .padding(.vertical, 16)
        .frame(width: 80)
        .background(UnevenRoundedRectangle(topLeadingRadius: 24, bottomLeadingRadius: 24).fill(Color.ink))
        .environment(\.colorScheme, .dark)
    }
}

/// いまの画面について、よく聞くこと（押すとそのまま頼む。共同操作モードのときだけ）
let SCREEN_ASKS: [(icon: String, label: String, ask: String)] = [
    ("eye", "この画面は何？", "この画面何？"),
    ("text.alignleft", "要約して", "この画面を要約して"),
    ("wrench.and.screwdriver", "エラーの直し方", "この画面のエラーの直し方は？"),
    ("clock.arrow.circlepath", "さっき見てたもの", "さっき見てた画面を教えて"),
]

/// チャットの形：書いて頼む（声で頼んだのと同じ）。頼み・進み具合・答えを、上から順に出す
struct ChatView: View {
    @ObservedObject var m: Model
    @FocusState var focused: Bool
    @State var text = ""

    var body: some View {
        let st = RayState(m.rayState, connected: m.connected)
        VStack(alignment: .leading, spacing: 12) {
            HStack(spacing: 8) {
                Button { m.chat = false } label: { Image(systemName: "chevron.right").font(.system(size: 13, weight: .semibold)).frame(width: 24, height: 24) }
                    .buttonStyle(.plain).foregroundStyle(Color.sub).help("もどる（Esc）").accessibilityLabel("もどる")
                Text("Ray に頼む").font(.system(size: 14, weight: .semibold)).foregroundStyle(Color.fg)
                Spacer()
                Label(st.label, systemImage: st.icon).font(.system(size: 11, weight: .semibold)).foregroundStyle(st.color).labelStyle(.titleAndIcon)
                if m.active {
                    Button { m.stop() } label: { Image(systemName: "stop.fill").font(.system(size: 11)).frame(width: 24, height: 24).background(Circle().fill(Color.fg)) }
                        .buttonStyle(.plain).foregroundStyle(Color.ink).help("話を止める").accessibilityLabel("話を止める")
                }
            }
            HStack(spacing: 8) {
                TextField(m.screenUsable ? "いまの画面について、何でも聞く" : "書いて頼む（Enter で送る）", text: $text)
                    .textFieldStyle(.plain).font(.system(size: 14)).foregroundStyle(Color.fg)
                    .padding(.horizontal, 12).padding(.vertical, 8)
                    .background(RoundedRectangle(cornerRadius: 12).fill(Color.track))
                    .focused($focused)
                    .onSubmit { send() }
                Button { send() } label: { Image(systemName: "arrow.up.circle.fill").font(.system(size: 24)) }
                    .buttonStyle(.plain).foregroundStyle(text.isEmpty ? Color.sub : Color.acc).disabled(text.isEmpty)
                    .help("送る").accessibilityLabel("送る")
            }
            if m.screenUsable {
                VStack(alignment: .leading, spacing: 6) {
                    Text(m.screenState == "rec" ? "いまの画面について聞く" : "画面について聞く（\(screenWords(m.screenState).short)）")
                        .font(.system(size: 11)).foregroundStyle(Color.sub)
                    LazyVGrid(columns: [GridItem(.flexible(), spacing: 6), GridItem(.flexible(), spacing: 6)], spacing: 6) {
                        ForEach(SCREEN_ASKS, id: \.ask) { q in
                            Button { m.ask(q.ask, screen: true) } label: {
                                Label(q.label, systemImage: q.icon).font(.system(size: 12)).lineLimit(1)
                                    .frame(maxWidth: .infinity, alignment: .leading)
                                    .padding(.horizontal, 8).padding(.vertical, 6)
                                    .background(RoundedRectangle(cornerRadius: 8).fill(Color.track))
                                    .contentShape(Rectangle())
                            }
                            .buttonStyle(.plain).foregroundStyle(Color.fg).disabled(m.active).help(q.ask)
                        }
                    }
                }
            }
            if !m.question.isEmpty || !m.answer.isEmpty || m.active {
                Rectangle().fill(Color.track).frame(height: 1)
                VStack(alignment: .leading, spacing: 8) {
                        if !m.question.isEmpty {
                            Label(m.question, systemImage: "person.fill").font(.system(size: 12)).foregroundStyle(Color.sub)
                                .lineLimit(3).fixedSize(horizontal: false, vertical: true)
                        }
                        if m.waiting || m.rayState == "thinking" {
                            HStack(spacing: 8) {
                                ProgressView().controlSize(.small)
                                Text(m.step.isEmpty ? "考えています…" : m.step).font(.system(size: 12)).foregroundStyle(Color.sThink).lineLimit(2)
                            }
                        }
                        let shown = m.active || m.waiting ? m.speaking : m.answer
                        if !shown.isEmpty {
                            Text(shown).font(.system(size: 14)).foregroundStyle(Color.fg).lineLimit(12)
                                .fixedSize(horizontal: false, vertical: true).textSelection(.enabled)
                                .help(shown)  // 長い答えは、全部を机の画面と声で
                        }
                        if m.rayState == "confirm" && !m.waiting {
                            HStack(spacing: 8) {
                                Button { m.ask("はい") } label: { Label("はい", systemImage: "checkmark").frame(maxWidth: .infinity).padding(.vertical, 6)
                                    .background(RoundedRectangle(cornerRadius: 12).fill(Color.sListen)) }
                                    .buttonStyle(.plain).foregroundStyle(Color.ink)
                                Button { m.ask("いいえ") } label: { Label("いいえ", systemImage: "xmark").frame(maxWidth: .infinity).padding(.vertical, 6)
                                    .background(RoundedRectangle(cornerRadius: 12).fill(Color.track)) }
                                    .buttonStyle(.plain).foregroundStyle(Color.fg)
                            }
                            .font(.system(size: 13, weight: .semibold))
                        }
                    }
                .frame(maxWidth: .infinity, alignment: .leading)
            }
        }
        .padding(16)
        .frame(width: 340, alignment: .leading)
        .background(UnevenRoundedRectangle(topLeadingRadius: 24, bottomLeadingRadius: 24).fill(Color.ink))
        .environment(\.colorScheme, .dark)
        .onAppear { focused = true }
    }

    func send() {
        m.ask(text, screen: true)
        text = ""
    }
}

struct IslandView: View {
    @ObservedObject var m: Model
    var body: some View {
        if m.chat { ChatView(m: m) } else { DockView(m: m) }
    }
}

struct PillView: View {  // Ray が動いている・確認を待っている間だけ出る、細い印。色は状態の色
    @ObservedObject var m: Model
    var body: some View {
        let c = RayState(m.rayState, connected: m.connected).color
        UnevenRoundedRectangle(topLeadingRadius: 4, bottomLeadingRadius: 4).fill(c).frame(width: 5, height: 64)
            .shadow(color: c.opacity(0.6), radius: 6)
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
    var edgeSince: Date? = nil
    var awaySince: Date? = nil
    var shown = false
    var shownOn: NSScreen?   // 出している画面。大きさを合わせるときは、この画面の右の端にそろえる
    var watch: AnyCancellable?
    let reduceMotion = NSWorkspace.shared.accessibilityDisplayShouldReduceMotion

    init(m: Model) {
        self.m = m
        island.contentView = NSHostingView(rootView: IslandView(m: m))
        island.onEscape = { [weak self] in
            guard let self else { return }
            if self.m.chat { self.m.chat = false } else { self.hide() }
        }
        m.onMode = { [weak self] chat in self?.modeChanged(chat) }
        pill.contentView = NSHostingView(rootView: PillView(m: m))
        pill.ignoresMouseEvents = true  // 印はクリックを素通り
        pill.hasShadow = false
        // 中身（答え・進み具合）が変わったら、右の端と上下のまん中をそろえたまま大きさを合わせる
        watch = m.objectWillChange.sink { [weak self] _ in DispatchQueue.main.async { MainActor.assumeIsolated { self?.fit() } } }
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
        } else if !m.chat {  // チャットの形のあいだは、カーソルが離れても引っこまない（Esc か「もどる」で戻す）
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
        shownOn = s
        awaySince = nil
        edgeSince = nil
        let to = place(island.contentView!.fittingSize, midY: NSEvent.mouseLocation.y, on: s)
        island.setFrame(reduceMotion ? to : to.offsetBy(dx: to.width, dy: 0), display: false)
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

    /// 画面の中に収まる場所：右の端は画面の右の端（いまの窓の位置ではなく。出てくる途中は窓が画面の外にあるため）、
    /// 上下は midY をまん中に、はみ出すなら画面の中へ寄せる
    func place(_ size: NSSize, midY: CGFloat, on s: NSScreen) -> NSRect {
        let vf = s.visibleFrame
        let h = min(size.height, vf.height - 16)
        let y = min(max(midY - h / 2, vf.minY + 8), vf.maxY - h - 8)
        return NSRect(x: s.frame.maxX - size.width, y: y, width: size.width, height: h)
    }

    /// 中身の大きさに合わせる（右の端と、上下のまん中をそろえたまま）
    func fit() {
        guard shown, let s = shownOn else { return }
        let size = island.contentView!.fittingSize
        let to = place(size, midY: island.frame.midY, on: s)
        if island.frame == to { return }
        if !reduceMotion && island.alphaValue < 1 {  // 出てくる途中：止めて、収まる場所に置く
            island.alphaValue = 1
        }
        island.setFrame(to, display: true)
    }

    /// 形が変わった：大きさを合わせる。チャットのときは入力できるようにする
    func modeChanged(_ chat: Bool) {
        DispatchQueue.main.async { [weak self] in
            MainActor.assumeIsolated {
                guard let self, self.shown else { return }
                self.fit()
                if chat { self.island.makeKey() } else { self.island.makeFirstResponder(nil); self.awaySince = nil }
            }
        }
    }

    func hide() {
        guard shown else { return }
        shown = false
        m.chat = false
        island.makeFirstResponder(nil)
        let f = island.frame
        if reduceMotion { island.orderOut(nil); return }
        NSAnimationContext.runAnimationGroup({ c in
            c.duration = 0.15
            island.animator().setFrame(f.offsetBy(dx: f.width, dy: 0), display: true)
            island.animator().alphaValue = 0
        }, completionHandler: { [weak self] in MainActor.assumeIsolated { if self?.shown == false { self?.island.orderOut(nil) } } })
    }

    /// Ray が動いている・確認を待っている間だけ、いま使っている画面（フォーカスのある画面）の右の端に細い印
    func updatePill() {
        guard m.active || m.rayState == "confirm", !shown, let s = NSScreen.main else { pill.orderOut(nil); return }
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
                m.connected = true; m.rayState = "speaking"; m.question = "この画面のエラーの直し方は？"
                m.speaking = "import の名前がちがいます。ray.hands ではなく、ray から hands を読み込んでください。"
                m.screenState = "rec"; m.screenNote = "画面を文字で記録しています"
                m.rings = [Ring(id: "claude", name: "Claude", icon: "sparkle", pct: 73), Ring(id: "codex", name: "Codex", icon: "terminal", pct: 18),
                           Ring(id: "gemini", name: "Gemini", icon: "diamond", pct: 52), Ring(id: "free", name: "無料枠", icon: "square.stack.3d.up", pct: 90),
                           Ring(id: "search", name: "検索", icon: "magnifyingglass", pct: nil, why: "エラー 401")]
                let r = ImageRenderer(content: HStack(alignment: .center, spacing: 30) { DockView(m: m); ChatView(m: m) }.padding(20).background(Color(white: 0.92)))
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
