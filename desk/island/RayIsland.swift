// RayIsland：画面の上のまん中から伸びる、Ray の小さな窓（ノッチ・Dynamic Island の感覚。2026-12-26 に右の端から移した）
//
// 邪魔にならないように：
// - ふだんは何も出さない。カーソルを、いま使っている画面の上のふちのまん中に少し置くと開く
//   （画面と画面のつなぎ目では出ない・ドラッグ中は出ない）
// - ほかのアプリのフォーカスを取らない（キーを受けるのは、入力欄を押したときだけ）。カーソルが離れたら引っこむ。Esc でも閉じる
// - Ray が動いている間・確認・終わった直後の答えだけ、自分から出る。押すものが無い形と、黒い所の外は、クリックを素通りする
// - 画面共有・スクリーンショット・画面の記録（RayScreen）には写らない
// できること：書いて頼む・声で頼む・声で書く・いまの画面について聞く・確認の実行／やめる・答えのコピー・最近の頼み・使える残り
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

struct Job: Identifiable, Equatable {  // 頼みごとの記録（ray/tasks.py）
    let id: String, title: String, state: String, result: String, when: String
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
    @Published var write = "off"      // 声で書く：listening / working / done / copied / error / off
    @Published var writeNote = ""
    @Published var opened = false     // カーソルを上のまん中に置いて、開いている
    @Published var draft = ""
    @Published var typing = false
    @Published var byButton = false   // 声で書くを、窓のボタンから始めた
    @Published var byTalk = false     // 声で頼むを、窓のボタンから始めた
    @Published var tasks: [Job] = []
    @Published var answerUntil = Date.distantPast  // 答えのカードを出しておく時刻
    @Published var topHeight: CGFloat = 32
    @Published var notchWidth: CGFloat = 0
    var cardSize = CGSize.zero
    var onLeave: () -> Void = {}

    enum Mode { case hidden, write, live, answer, confirm, panel }
    var mode: Mode {
        if opened { return .panel }
        if write != "off" { return .write }
        if rayState == "confirm" && !waiting { return .confirm }
        if active || waiting { return .live }
        return answerUntil > .distantPast && !answer.isEmpty ? .answer : .hidden
    }
    var touchable: Bool { mode == .panel || mode == .confirm || mode == .answer || (mode == .write && byButton && write == "listening") }
    var moving: Bool { write == "listening" || write == "working" || (write == "off" && active) }
    var look: RayState {
        if write != "off" { return RayState(write: write, note: writeNote) }
        if mode == .answer { return RayState(answered: true) }
        return RayState(rayState, connected: connected)
    }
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
            write = "off"
            try? await Task.sleep(for: .seconds(3))
        }
    }

    func take(_ d: [String: Any]) {
        let was = active || waiting, before = rayState
        rayState = d["state"] as? String ?? "idle"
        if before == "listening" && rayState != "listening" { byTalk = false }
        speaking = rayState == "speaking" ? (d["text"] as? String ?? "") : ""
        if let q = d["question"] as? String, !q.isEmpty { question = q }
        let steps = d["steps"] as? [[String: Any]] ?? []
        step = steps.last?["text"] as? String ?? ""
        if active { sawBusy = true }
        // 書いて頼んだあとは、いったん動き出して、また待機（か確認待ち）に戻るまで、前の答えを出さない
        if waiting && sawBusy && !active { waiting = false }
        if !waiting, let a = d["answer"] as? String, !a.isEmpty { answer = a }
        if was && !active && !waiting && rayState == "idle" && !answer.isEmpty { answerUntil = Date().addingTimeInterval(8) }  // 答えを少しの間だけ残す
        if active { answerUntil = .distantPast }
        if let w = d["dictate"] as? [String: Any] {
            write = w["state"] as? String ?? "off"
            writeNote = w["note"] as? String ?? ""
            if write != "listening" && write != "off" { byButton = false }
        }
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
    /// 声で書く：押して話し、もう一度押すと、使っていたアプリに入る
    func dictate(_ on: Bool) {
        if on { byButton = true; onLeave() }  // 窓を閉じて、キーの入力を使っていたアプリに返してから話す
        Task { if await post("api/dictate", ["on": on]) == nil { write = "error"; writeNote = "声で書くは使えません" } }
    }
    /// 声で頼む（右 Option と同じ）：押して話し、もう一度押す
    func talk(_ on: Bool) {
        byTalk = on
        Task { if await post("api/dictate", ["on": on, "ask": true]) == nil { byTalk = false } }
    }
    func sendDraft() { let t = draft; draft = ""; ask(t, screen: true) }

    func loadTasks() {
        Task {
            var req = URLRequest(url: base.appendingPathComponent("api/tasks"))
            req.setValue("1", forHTTPHeaderField: "X-Ray")
            guard let (data, resp) = try? await URLSession.shared.data(for: req), (resp as? HTTPURLResponse)?.statusCode == 200,
                  let d = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any], let list = d["tasks"] as? [[String: Any]] else { return }
            let f = DateFormatter(); f.locale = Locale(identifier: "ja_JP")
            let new = list.prefix(4).compactMap { t -> Job? in
                guard let id = t["id"] as? String, let title = t["title"] as? String else { return nil }
                let at = Date(timeIntervalSince1970: (t["started"] as? NSNumber)?.doubleValue ?? 0)
                f.dateFormat = Calendar.current.isDateInToday(at) ? "H:mm" : "M/d H:mm"
                let steps = t["steps"] as? [[String: Any]] ?? [], state = t["state"] as? String ?? ""
                return Job(id: id, title: title, state: state, result: state == "running" ? (steps.last?["text"] as? String ?? "") : (t["result"] as? String ?? ""), when: f.string(from: at))
            }
            if new != tasks { tasks = new }
        }
    }
    func cancelDictate() { byButton = false; Task { await post("api/dictate", ["on": false, "cancel": true]) } }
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
    static let go = Color(red: 0x2b / 255, green: 0x6f / 255, blue: 0xe8 / 255)  // 実行する・入れる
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
    init(answered: Bool) { (label, short, icon, color) = ("答えました", "答え", "checkmark.circle.fill", .sIdle) }
    init(write s: String, note: String) {  // 声で書く
        switch s {
        case "listening": (label, short, icon, color) = ("話してください。使っているアプリに書きます", "書き取り", "waveform", .sListen)
        case "working": (label, short, icon, color) = ("整えています", "整え中", "ellipsis", .sThink)
        case "done": (label, short, icon, color) = (note, "完了", "checkmark.circle.fill", .sListen)
        case "copied": (label, short, icon, color) = (note, "コピー", "doc.on.clipboard", .sThink)
        default: (label, short, icon, color) = (note, "エラー", "exclamationmark.triangle.fill", .low)
        }
    }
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

/// いまの画面について、よく聞くこと（押すとそのまま頼む。共同操作モードのときだけ）
let SCREEN_ASKS: [(icon: String, label: String, ask: String)] = [
    ("eye", "この画面は何？", "この画面何？"),
    ("text.alignleft", "要約して", "この画面を要約して"),
    ("wrench.and.screwdriver", "エラーの直し方", "この画面のエラーの直し方は？"),
    ("clock.arrow.circlepath", "さっき見てたもの", "さっき見てた画面を教えて"),
]

// ---------------------------------------------------------------- 形：上のまん中から伸びる黒い窓（ノッチ）

/// 上は画面のふちになじむように外へ広がり、下は丸い
struct NotchShape: Shape {
    var bottom: CGFloat = 24
    let flare: CGFloat = 10
    var animatableData: CGFloat { get { bottom } set { bottom = newValue } }
    func path(in r: CGRect) -> Path {
        let b = min(bottom, r.height / 2), l = r.minX + flare, e = r.maxX - flare
        var p = Path()
        p.move(to: CGPoint(x: r.minX, y: r.minY))
        p.addQuadCurve(to: CGPoint(x: l, y: r.minY + flare), control: CGPoint(x: l, y: r.minY))
        p.addLine(to: CGPoint(x: l, y: r.maxY - b))
        p.addQuadCurve(to: CGPoint(x: l + b, y: r.maxY), control: CGPoint(x: l, y: r.maxY))
        p.addLine(to: CGPoint(x: e - b, y: r.maxY))
        p.addQuadCurve(to: CGPoint(x: e, y: r.maxY - b), control: CGPoint(x: e, y: r.maxY))
        p.addLine(to: CGPoint(x: e, y: r.minY + flare))
        p.addQuadCurve(to: CGPoint(x: r.maxX, y: r.minY), control: CGPoint(x: e, y: r.minY))
        p.closeSubpath()
        return p
    }
}

/// 左の小さな波。動いている間だけ動く（「視差効果を減らす」なら止まったまま）
struct Wave: View {
    let color: Color
    let moving: Bool
    @Environment(\.accessibilityReduceMotion) var calm
    var body: some View {
        TimelineView(.animation(minimumInterval: 1 / 30, paused: calm || !moving)) { t in
            HStack(spacing: 3) {
                ForEach(0..<4, id: \.self) { i in
                    let s = t.date.timeIntervalSinceReferenceDate * 7 + Double(i) * 1.3
                    Capsule().fill(color).frame(width: 3, height: moving && !calm ? 6 + 8 * abs(sin(s)) : 10)
                }
            }
            .frame(width: 24, height: 16)
        }
    }
}

struct Pill: View {  // 字の入ったボタン
    let label: String
    let icon: String
    var fill: Color = .track
    var ink: Color = .fg
    var wide = false
    let action: () -> Void
    var body: some View {
        Button(action: action) {
            Label(label, systemImage: icon).font(.system(size: 13, weight: .semibold)).lineLimit(1)
                .frame(maxWidth: wide ? .infinity : nil).padding(.horizontal, 12).frame(height: 32)
                .background(Capsule().fill(fill)).contentShape(Capsule())
        }
        .buttonStyle(.plain).foregroundStyle(ink)
    }
}

/// いちばん上の行：左に波、右に状態。まん中は、内蔵画面の本物のノッチのためにあける
struct TopRow: View {
    @ObservedObject var m: Model
    var body: some View {
        let l = m.look
        HStack(spacing: 0) {
            HStack(spacing: 8) {
                if m.moving { Wave(color: l.color, moving: true) } else { Image(systemName: l.icon).font(.system(size: 13, weight: .semibold)).foregroundStyle(l.color).frame(width: 24) }
                Spacer(minLength: 0)
            }
            .frame(width: 88)
            Spacer(minLength: m.notchWidth)
            HStack { Spacer(minLength: 0); Text(l.short).font(.system(size: 12, weight: .semibold)).foregroundStyle(l.color).lineLimit(1).fixedSize() }
                .frame(width: 88)
        }
        .frame(height: m.topHeight)
        .accessibilityElement(children: .ignore).accessibilityLabel(l.label)
    }
}

/// いまの頼み・進み具合・読み上げている文
struct LiveBody: View {
    @ObservedObject var m: Model
    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            if !m.question.isEmpty && m.rayState != "listening" {
                Text(m.question).font(.system(size: 12)).foregroundStyle(Color.sub).lineLimit(2).fixedSize(horizontal: false, vertical: true)
            }
            let t = m.rayState == "listening" ? "話してください" : (m.waiting || m.rayState == "thinking") ? (m.step.isEmpty ? "考えています…" : m.step) : m.speaking
            if !t.isEmpty {
                Text(t).font(.system(size: 14, weight: .medium)).foregroundStyle(Color.fg).lineLimit(4).fixedSize(horizontal: false, vertical: true)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }
}

struct AnswerBody: View {
    @ObservedObject var m: Model
    var lines = 8
    @State var copied = false
    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            if !m.question.isEmpty { Text(m.question).font(.system(size: 12)).foregroundStyle(Color.sub).lineLimit(2) }
            Text(m.answer).font(.system(size: 14)).foregroundStyle(Color.fg).lineSpacing(3).lineLimit(lines).fixedSize(horizontal: false, vertical: true).textSelection(.enabled)
            HStack(spacing: 8) {
                Pill(label: copied ? "コピーしました" : "コピー", icon: copied ? "checkmark" : "doc.on.doc") {
                    NSPasteboard.general.clearContents(); NSPasteboard.general.setString(m.answer, forType: .string); copied = true
                }
                Pill(label: "全部見る", icon: "arrow.up.right") { m.open("") }
                Spacer()
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .onChange(of: m.answer) { copied = false }
    }
}

/// 確認：何をするかをそのまま見せて、押すまで実行しない
struct ConfirmBody: View {
    @ObservedObject var m: Model
    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("実行する前に").font(.system(size: 12, weight: .semibold)).foregroundStyle(Color.sConfirm)
            VStack(alignment: .leading, spacing: 8) {
                if !m.question.isEmpty { row("頼み", m.question) }
                row("内容", m.answer)
            }
            .padding(12).frame(maxWidth: .infinity, alignment: .leading)
            .background(RoundedRectangle(cornerRadius: 12).fill(Color.white.opacity(0.08)))
            HStack(spacing: 8) {
                Spacer()
                Pill(label: "やめる", icon: "xmark") { m.ask("いいえ") }
                Pill(label: "実行する", icon: "checkmark", fill: .go, ink: .white) { m.ask("はい") }
            }
        }
    }
    func row(_ k: String, _ v: String) -> some View {
        HStack(alignment: .top, spacing: 12) {
            Text(k).font(.system(size: 12)).foregroundStyle(Color.sub).frame(width: 32, alignment: .leading)
            Text(v).font(.system(size: 14)).foregroundStyle(Color.fg).lineLimit(8).fixedSize(horizontal: false, vertical: true)
        }
    }
}

/// 声で書いている間。窓のボタンから始めたときだけ、終わりのボタンを出す
struct WriteBody: View {
    @ObservedObject var m: Model
    var body: some View {
        HStack(spacing: 8) {
            Text(m.look.label).font(.system(size: 14, weight: .medium)).foregroundStyle(Color.fg).lineLimit(2).fixedSize(horizontal: false, vertical: true)
            Spacer(minLength: 8)
            if m.write == "listening" && m.byButton {
                Pill(label: "やめる", icon: "xmark") { m.cancelDictate() }
                Pill(label: "入れる", icon: "checkmark", fill: .go, ink: .white) { m.dictate(false) }
            }
        }
    }
}

/// 動いている頼みと、最近の頼み（押すと結果）
struct HistoryView: View {
    @ObservedObject var m: Model
    @State var opened = ""
    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            Text("最近の頼み").font(.system(size: 12)).foregroundStyle(Color.sub)
            ForEach(m.tasks) { t in
                Button { opened = opened == t.id ? "" : t.id } label: {
                    VStack(alignment: .leading, spacing: 4) {
                        HStack(spacing: 8) {
                            Group {
                                switch t.state {
                                case "running": ProgressView().controlSize(.mini)
                                case "failed": Image(systemName: "exclamationmark.triangle.fill").foregroundStyle(Color.low)
                                default: Image(systemName: "checkmark").foregroundStyle(Color.sListen)
                                }
                            }
                            .font(.system(size: 11, weight: .semibold)).frame(width: 16)
                            Text(t.title).font(.system(size: 13)).foregroundStyle(Color.fg).lineLimit(1)
                            Spacer(minLength: 8)
                            Text(t.when).font(.system(size: 11)).monospacedDigit().foregroundStyle(Color.sub)
                        }
                        if opened == t.id && !t.result.isEmpty {
                            Text(t.result).font(.system(size: 12)).foregroundStyle(Color.sub).lineLimit(6).fixedSize(horizontal: false, vertical: true).padding(.leading, 24)
                        }
                    }
                    .padding(.horizontal, 8).padding(.vertical, 6).frame(maxWidth: .infinity, alignment: .leading)
                    .background(RoundedRectangle(cornerRadius: 8).fill(Color.white.opacity(opened == t.id || t.state == "running" ? 0.08 : 0)))
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .accessibilityLabel("\(t.title)、\(t.state == "running" ? "動いています" : t.state == "failed" ? "失敗" : "終わりました")")
            }
        }
    }
}

/// カーソルを上のまん中に置くと開く窓：書いて頼む・声・画面・最近の頼み・AI の残り
struct PanelBody: View {
    @ObservedObject var m: Model
    @FocusState var focused: Bool

    var body: some View {
        let sw = screenWords(m.screenState)
        VStack(alignment: .leading, spacing: 12) {
            HStack(spacing: 8) {
                TextField("", text: $m.draft, prompt: Text(m.screenUsable ? "Ray に頼む・いまの画面について聞く" : "Ray に頼む").foregroundStyle(Color.sub))
                    .textFieldStyle(.plain).font(.system(size: 14)).foregroundStyle(Color.fg).focused($focused).onSubmit { m.sendDraft() }
                Button { m.sendDraft() } label: { Image(systemName: "arrow.up.circle.fill").font(.system(size: 22)) }
                    .buttonStyle(.plain).foregroundStyle(m.draft.isEmpty ? Color.sub : Color.acc).disabled(m.draft.isEmpty).help("送る").accessibilityLabel("送る")
            }
            .padding(.leading, 12).padding(.trailing, 8).frame(height: 40)
            .background(RoundedRectangle(cornerRadius: 12).fill(Color.white.opacity(0.1)))
            HStack(spacing: 8) {
                if m.active && !m.byTalk {
                    Pill(label: "止める", icon: "stop.fill", fill: .fg, ink: .ink, wide: true) { m.stop() }
                } else {
                    Pill(label: m.byTalk ? "話し終わり" : "話す", icon: m.byTalk ? "checkmark" : "mic.fill", fill: m.byTalk ? .go : .track, ink: m.byTalk ? .white : .fg, wide: true) { m.talk(!m.byTalk) }
                        .help("Ray に声で頼む（右 Option を押している間でも）")
                }
                Pill(label: "声で書く", icon: "character.cursor.ibeam", wide: true) { m.dictate(true) }.help("使っているアプリに書き込む（右 ⌘ を押している間でも）").disabled(m.active)
                Pill(label: "画面 \(sw.short)", icon: "display", fill: sw.on ? .acc : .track, ink: sw.on ? .ink : .fg, wide: true) { m.setScreen(!sw.on) }
                    .help(m.screenState == nil ? "共同操作モードは使っていません" : "\(m.screenNote)。押すと\(sw.on ? "止めます" : "始めます")").disabled(m.screenState == nil)
            }
            .disabled(!m.connected)
            if m.screenUsable && !m.active && !m.waiting {
                HStack(spacing: 8) {
                    ForEach(SCREEN_ASKS, id: \.ask) { q in
                        Button { m.ask(q.ask, screen: true) } label: {
                            VStack(spacing: 4) { Image(systemName: q.icon).font(.system(size: 14)); Text(q.label).font(.system(size: 11)).lineLimit(1).minimumScaleFactor(0.8) }
                                .frame(maxWidth: .infinity).frame(height: 48).background(RoundedRectangle(cornerRadius: 12).fill(Color.white.opacity(0.06))).contentShape(Rectangle())
                        }
                        .buttonStyle(.plain).foregroundStyle(Color.fg).help(q.ask)
                    }
                }
            }
            if m.rayState == "confirm" && !m.waiting { line; ConfirmBody(m: m) }
            else if m.active || m.waiting { line; LiveBody(m: m) }
            else if !m.answer.isEmpty { line; AnswerBody(m: m, lines: 6) }
            if !m.tasks.isEmpty { line; HistoryView(m: m) }
            if !m.rings.isEmpty {
                line
                HStack(alignment: .top, spacing: 0) { ForEach(m.rings) { RingView(r: $0).frame(maxWidth: .infinity) } }
            }
        }
        .onChange(of: focused) { m.typing = focused }
    }
    var line: some View { Rectangle().fill(Color.white.opacity(0.1)).frame(height: 1) }
}

struct SizeKey: PreferenceKey {
    static let defaultValue = CGSize.zero
    static func reduce(value: inout CGSize, nextValue: () -> CGSize) { let n = nextValue(); if n != .zero { value = n } }
}

struct IslandView: View {
    @ObservedObject var m: Model
    @Environment(\.accessibilityReduceMotion) var calm
    var body: some View {
        let mode = m.mode
        VStack(spacing: 0) {
            if mode != .hidden {
                VStack(spacing: 0) {
                    TopRow(m: m)
                    Group {
                        switch mode {
                        case .write: WriteBody(m: m)
                        case .live: LiveBody(m: m)
                        case .answer: AnswerBody(m: m)
                        case .confirm: ConfirmBody(m: m)
                        case .panel: PanelBody(m: m)
                        case .hidden: EmptyView()
                        }
                    }
                    .padding(.top, 8).padding(.bottom, 16)
                }
                .padding(.horizontal, 26)
                .frame(width: max(m.notchWidth + 232, mode == .panel ? 480 : mode == .write || mode == .live ? 400 : 440))  // 本物のノッチの両わきに、波と状態が入る幅
                .background(NotchShape(bottom: mode == .panel ? 28 : 24).fill(Color.black)
                    .overlay(NotchShape(bottom: mode == .panel ? 28 : 24)  // 下のほうに、状態の色をうっすら
                        .fill(LinearGradient(stops: [.init(color: .clear, location: 0.45), .init(color: m.look.color.opacity(m.moving || mode == .confirm ? 0.4 : 0.12), location: 1)], startPoint: .top, endPoint: .bottom))))
                .background(GeometryReader { g in Color.clear.preference(key: SizeKey.self, value: g.size) })
                .transition(calm ? .opacity : .scale(scale: 0.4, anchor: .top).combined(with: .opacity))
            }
            Spacer(minLength: 0)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .top)
        .onPreferenceChange(SizeKey.self) { s in MainActor.assumeIsolated { m.cardSize = s } }
        .animation(calm ? nil : .spring(response: 0.38, dampingFraction: 0.82), value: mode)
        .animation(calm ? nil : .easeOut(duration: 0.2), value: m.look.short)
        .environment(\.colorScheme, .dark)
    }
}

// ---------------------------------------------------------------- 窓（ほかのアプリのフォーカスを取らない）

final class Panel: NSPanel {
    var onEscape: () -> Void = {}
    override var canBecomeKey: Bool { true }
    override var canBecomeMain: Bool { false }
    override func cancelOperation(_ sender: Any?) { onEscape() }
    override func constrainFrameRect(_ r: NSRect, to s: NSScreen?) -> NSRect { r }  // メニューバーの上に重ねる
}

func makePanel() -> Panel {
    let p = Panel(contentRect: .zero, styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: true)
    p.isFloatingPanel = true
    p.becomesKeyOnlyIfNeeded = true  // 入力欄を押したときだけ、キーを受ける
    p.level = .statusBar
    p.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .stationary, .ignoresCycle]
    p.backgroundColor = .clear
    p.isOpaque = false
    p.hasShadow = false
    p.hidesOnDeactivate = false
    p.isMovable = false
    p.ignoresMouseEvents = true
    p.sharingType = .none  // 画面共有・スクリーンショット・画面の記録に写さない
    return p
}

@MainActor
final class Controller {
    let m: Model
    let win = makePanel()
    var edgeSince: Date?
    var awaySince: Date?
    var on: NSScreen?
    var goneSince: Date?
    var lastTasks = Date.distantPast

    init(m: Model) {
        self.m = m
        win.contentView = NSHostingView(rootView: IslandView(m: m))
        win.onEscape = { [weak self] in self?.close() }
        m.onLeave = { [weak self] in self?.close() }
        Timer.scheduledTimer(withTimeInterval: 0.06, repeats: true) { [weak self] _ in MainActor.assumeIsolated { self?.tick() } }
    }

    /// カーソルのある画面の、上のふちのまん中にいるか（上にほかの画面があるときは、つなぎ目なので出さない）
    func edgeScreen(_ p: NSPoint) -> NSScreen? {
        guard let s = NSScreen.screens.first(where: { NSMouseInRect(p, $0.frame, false) }) else { return nil }
        let f = s.frame
        guard p.y >= f.maxY - 2, abs(p.x - f.midX) < 110 else { return nil }
        if NSScreen.screens.contains(where: { $0 != s && NSMouseInRect(NSPoint(x: p.x, y: p.y + 4), $0.frame, false) }) { return nil }
        return s
    }

    /// 窓は大きめの透明な板。黒い所だけを伸び縮みさせる
    func place(on s: NSScreen) {
        on = s
        let notch = s.safeAreaInsets.top > 0
        let h = notch ? s.safeAreaInsets.top : 32
        var gap: CGFloat = 0
        if notch, let l = s.auxiliaryTopLeftArea, let r = s.auxiliaryTopRightArea { gap = max(0, r.minX - l.maxX) }
        if m.topHeight != h { m.topHeight = h }
        if m.notchWidth != gap { m.notchWidth = gap }
        let f = NSRect(x: s.frame.midX - 270, y: s.frame.maxY - min(760, s.frame.height), width: 540, height: min(760, s.frame.height))
        if win.frame != f { win.setFrame(f, display: true) }
    }

    var card: NSRect { NSRect(x: win.frame.midX - m.cardSize.width / 2, y: win.frame.maxY - m.cardSize.height, width: m.cardSize.width, height: m.cardSize.height) }

    func tick() {
        let p = NSEvent.mouseLocation, now = Date()
        let inside = win.isVisible && m.mode != .hidden && card.insetBy(dx: -4, dy: -4).contains(p)
        if !m.opened {
            if NSEvent.pressedMouseButtons == 0, m.write == "off", let s = edgeScreen(p) {
                edgeSince = edgeSince ?? now
                if now.timeIntervalSince(edgeSince!) > 0.25 { place(on: s); m.opened = true; awaySince = nil; edgeSince = nil; m.loadTasks(); lastTasks = now }
            } else { edgeSince = nil }
        } else {
            if now.timeIntervalSince(lastTasks) > 3 { lastTasks = now; m.loadTasks() }
            // 書きかけ・声で頼んでいる途中は、カーソルが離れても閉じない
            if inside || card.insetBy(dx: -24, dy: -24).contains(p) || (m.typing && !m.draft.isEmpty) || m.byTalk { awaySince = nil } else {
                awaySince = awaySince ?? now
                if now.timeIntervalSince(awaySince!) > 0.6 { close() }
            }
        }
        if m.mode == .answer { if inside { m.answerUntil = max(m.answerUntil, now.addingTimeInterval(3)) } else if now > m.answerUntil { m.answerUntil = .distantPast } }
        if m.mode == .hidden {
            goneSince = goneSince ?? now
            if win.isVisible && now.timeIntervalSince(goneSince!) > 0.5 { win.orderOut(nil) }  // 引っこむ動きが終わってから
            win.ignoresMouseEvents = true
            return
        }
        // 出ていないところから出すときだけ、いま使っている画面を選ぶ（途中で画面を移さない）
        if goneSince != nil || !win.isVisible { goneSince = nil; if !m.opened, let s = NSScreen.main { place(on: s) } }
        if !win.isVisible { win.orderFrontRegardless() }
        // 押せる形のときに、黒い所にカーソルがある間だけ、クリックを受ける。ほかは素通り
        let pass = !(inside && m.touchable)
        if win.ignoresMouseEvents != pass { win.ignoresMouseEvents = pass }
    }

    /// 閉じて、キーの入力を使っていたアプリに返す
    func close() {
        m.opened = false
        m.answerUntil = .distantPast
        awaySince = nil
        win.makeFirstResponder(nil)
        if win.isKeyWindow { win.orderOut(nil); if m.mode != .hidden { win.orderFrontRegardless() } }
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
                m.tasks = [Job(id: "1", title: "来週の旅行の宿を比べて", state: "running", result: "", when: "17:20"), Job(id: "2", title: "この画面を要約して", state: "done", result: "設定の画面です。", when: "16:48"),
                           Job(id: "3", title: "家計簿に昼ごはん 900円", state: "failed", result: "書けませんでした", when: "12/25 21:03")]
                @MainActor func shot(_ f: @MainActor (Model) -> Void) -> some View {
                    let x = Model(port: 1)
                    x.connected = true; x.question = m.question; x.speaking = m.speaking; x.answer = m.speaking; x.screenState = "rec"; x.rings = m.rings; x.tasks = m.tasks
                    f(x)
                    return IslandView(m: x).frame(width: 520, height: x.mode == .panel ? 620 : 220)
                }
                let r = ImageRenderer(content: HStack(alignment: .top, spacing: 16) {
                    shot { $0.opened = true }
                    VStack(spacing: 8) { shot { $0.rayState = "listening" }; shot { $0.rayState = "thinking"; $0.step = "いまの画面を読みました：Code" }; shot { $0.rayState = "speaking" } }
                    VStack(spacing: 8) { shot { $0.rayState = "confirm"; $0.question = "田中さんに遅れるって送って"; $0.answer = "「10分ほど遅れます」と田中さんに送ります。よろしいですか？" }; shot { $0.answerUntil = Date() }; shot { $0.write = "listening"; $0.byButton = true } }
                    VStack(spacing: 8) { shot { $0.write = "working" }; shot { $0.write = "done"; $0.writeNote = "42字を入れました" }; shot { $0.rayState = "listening"; $0.notchWidth = 180; $0.topHeight = 37 } }
                }.background(LinearGradient(colors: [Color(red: 0.1, green: 0.3, blue: 0.6), Color(red: 0.5, green: 0.7, blue: 0.9)], startPoint: .top, endPoint: .bottom)))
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
