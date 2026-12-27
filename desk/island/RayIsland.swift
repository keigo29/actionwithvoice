// RayIsland：画面の上のまん中から伸びる、Ray の小さな窓（ノッチ・Dynamic Island の感覚。2026-12-26 に右の端から移した）
//
// 邪魔にならないように：
// - ふだんは何も出さない。カーソルを、いま使っている画面の上のふちのまん中に少し置くと開く
//   （画面と画面のつなぎ目では出ない・ドラッグ中は出ない）
// - ほかのアプリのフォーカスを取らない（キーを受けるのは、入力欄を押したときだけ）。カーソルが離れたら引っこむ。Esc でも閉じる
// - Ray が動いている間・確認・終わった直後の答えだけ、自分から出る。押すものが無い形と、黒い所の外は、クリックを素通りする
// - 画面共有・スクリーンショット・画面の記録（RayScreen）には写らない
// 操作モード（ray/drive.py）：いまの頼み・手・確認をここに出し、画面の上に丸と説明・Ray のカーソルを重ねる（OverlayView）
//   Option を押しながらカーソルで囲むと、その中が「ここ」「これ」になる
// できること：書いて頼む・声で頼む・声で書く・いまの画面について聞く・確認の実行／やめる・答えのコピー・最近の頼み・使える残り
//
// Ray（127.0.0.1:<port>）の /events で様子を受け、頼みは X-Ray: 1 を付けて送る（Ray の画面と同じ決まり）。
// ビルドは island/build.sh（~/.ray/RayIsland.app）

import AppKit
import SwiftUI
import Combine
import Carbon.HIToolbox
import UniformTypeIdentifiers
import WebKit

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

struct Mark: Identifiable, Equatable {  // 画面の上に出す印（座標は左上が原点）
    let id: Int, rect: CGRect, text: String
}

struct Drive: Equatable {  // 操作モードの様子（ray/drive.py の state）
    var on = false, state = "off", note = "", heard = "", order = "", speed = "normal"
    var steps: [String] = [], marks: [Mark] = []
    var cursor: CGPoint?
    var what = "", why = "", place = "", text = ""  // 確認の中身
    init() {}
    init(_ d: [String: Any]) {
        func s(_ k: String) -> String { d[k] as? String ?? "" }
        on = d["on"] as? Bool ?? false
        (state, note, heard, order, speed) = (s("state"), s("note"), s("heard"), s("order"), s("speed"))
        steps = d["steps"] as? [String] ?? []
        marks = (d["marks"] as? [[String: Any]] ?? []).enumerated().map { i, m in
            func n(_ k: String) -> Double { (m[k] as? NSNumber)?.doubleValue ?? 0 }
            return Mark(id: i, rect: CGRect(x: n("x"), y: n("y"), width: n("w"), height: n("h")), text: m["text"] as? String ?? "")
        }
        if let c = d["cursor"] as? [NSNumber], c.count == 2 { cursor = CGPoint(x: c[0].doubleValue, y: c[1].doubleValue) }
        if let c = d["confirm"] as? [String: Any] {
            (what, why, place, text) = (c["what"] as? String ?? "", c["why"] as? String ?? "", c["where"] as? String ?? "", c["text"] as? String ?? "")
        }
    }
}

struct Wrote: Identifiable, Equatable { let id: Int, text: String, at: String }  // 声で書いた、直前の文

@MainActor
final class Model: ObservableObject {
    @Published var drive = Drive()
    @Published var driveUntil = Date.distantPast  // 操作モードに入らずに動かした結果を、少しの間だけ残す
    @Published var fixed = ""                     // 確認のカードで直した文
    @Published var trail: [CGPoint] = []          // Option を押しながらカーソルで描いた線
    @Published var wrote: [Wrote] = []
    @Published var wroteNote = ""
    @Published var style = "light"
    @Published var canRetry = false
    @Published var photo = ""                     // 添える写真（Ray に預けた場所）
    @Published var openJob = ""                   // 結果を開いている頼み
    @Published var pick: Int? = nil               // Option+Tab で選んでいる頼み
    @Published var frontIcon: NSImage?            // 声で書く先のアプリ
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
    var onFace: (Bool) -> Void = { _ in }  // 顔チェックのカメラが要るか

    enum Mode { case hidden, write, live, answer, confirm, panel, drive }
    var mode: Mode {
        if opened { return .panel }
        if write != "off" { return .write }
        if drive.state == "confirm" || drive.state != "off" && (drive.on || driveUntil > Date() || driveBusy) { return .drive }
        if rayState == "confirm" && !waiting { return .confirm }
        if active || waiting { return .live }
        return answerUntil > .distantPast && !answer.isEmpty ? .answer : .hidden
    }
    var driveBusy: Bool { ["working", "paused", "confirm"].contains(drive.state) }
    var touchable: Bool { mode == .panel || mode == .drive || (mode == .write && write == "error" && canRetry) || mode == .confirm || mode == .answer || (mode == .write && byButton && write == "listening") }
    var moving: Bool { mode == .drive ? ["working", "listening"].contains(drive.state) : write == "listening" || write == "working" || (write == "off" && active) }
    var look: RayState {
        if write != "off" { return RayState(write: write, note: writeNote) }
        if mode == .drive { return RayState(drive: drive) }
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
            onFace(false)
            write = "off"
            drive = Drive()
            try? await Task.sleep(for: .seconds(3))
        }
    }

    func take(_ d: [String: Any]) {
        onFace(d["face_auto"] as? Bool ?? false || (d["face"] as? [String: Any])?["on"] as? Bool ?? false)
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
            if write == "error" { loadWrote() }
        }
        if let x = d["drive"] as? [String: Any] {
            let new = Drive(x)
            if new != drive {
                if new.state == "confirm" && drive.state != "confirm" { fixed = new.text }
                drive = new
                driveUntil = Date().addingTimeInterval(8)
            }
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
    func sendDraft() {
        let t = draft, p = photo
        guard !t.isEmpty || !p.isEmpty else { return }
        draft = ""; photo = ""
        if p.isEmpty { ask(t, screen: true) } else {
            ask("添付画像を確認して、質問に答えてください。画像の場所：\(p)。質問：\(t.isEmpty ? "この画像は何？" : t)")
            question = t.isEmpty ? "この画像は何？" : t
        }
    }

    func driveDo(_ body: [String: Any]) { Task { await post("api/drive", body) } }

    /// 写真を Ray に預けて、次の頼みに添える（この Mac の中のフォルダに置くだけ）
    func attach(_ img: NSImage) {
        guard let tiff = img.tiffRepresentation, let rep = NSBitmapImageRep(data: tiff),
              let jpg = rep.representation(using: .jpeg, properties: [.compressionFactor: 0.85]) else { return }
        Task {
            if let r = await post("api/image", ["data": "data:image/jpeg;base64," + jpg.base64EncodedString()]), let p = r["path"] as? String { photo = p }
        }
    }
    func drop(_ items: [NSItemProvider]) -> Bool {
        guard let it = items.first(where: { $0.canLoadObject(ofClass: NSImage.self) || $0.hasItemConformingToTypeIdentifier(UTType.fileURL.identifier) }) else { return false }
        if it.canLoadObject(ofClass: NSImage.self) {
            _ = it.loadObject(ofClass: NSImage.self) { o, _ in if let i = o as? NSImage { let d = i.tiffRepresentation; Task { @MainActor in if let d, let n = NSImage(data: d) { self.attach(n) } } } }
        } else {
            _ = it.loadObject(ofClass: URL.self) { u, _ in if let u { Task { @MainActor in if let n = NSImage(contentsOf: u) { self.attach(n) } } } }
        }
        return true
    }

    /// 声で書いた、直前の文（Ray のメモリの中だけにある）
    func loadWrote() {
        Task {
            guard let r = await post("api/dictate", ["recent": true]) else { return }
            wrote = (r["items"] as? [[String: Any]] ?? []).prefix(3).enumerated().map { Wrote(id: $0, text: $1["text"] as? String ?? "", at: $1["at"] as? String ?? "") }
            canRetry = r["failed"] as? Bool ?? false
            if let s = r["stats"] as? [String: Any] {
                style = s["style"] as? String ?? "light"
                let t = s["today"] as? [String: Any] ?? [:], a = s["all"] as? [String: Any] ?? [:]
                func n(_ d: [String: Any], _ k: String) -> Int { (d[k] as? NSNumber)?.intValue ?? 0 }
                wroteNote = "今日 \(n(t, "chars"))字・これまで \(n(a, "chars"))字（約\(n(a, "saved_min"))分短く）"
            }
        }
    }
    func again(_ i: Int) { onLeave(); Task { try? await Task.sleep(for: .milliseconds(250)); await post("api/dictate", ["again": i]) } }
    func setStyle(_ s: String) { style = s; Task { await post("api/dictate", ["style": s]) } }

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
    init(drive d: Drive) {  // 操作モード
        switch d.state {
        case "working": (label, short, icon, color) = ("操作しています", "操作中", "cursorarrow.rays", .sThink)
        case "paused": (label, short, icon, color) = (d.note, "待っています", "pause.fill", .sIdle)
        case "confirm": (label, short, icon, color) = ("確認待ち", "確認", "questionmark.circle.fill", .sConfirm)
        case "asking": (label, short, icon, color) = (d.note, "質問", "questionmark.bubble.fill", .sSpeak)
        case "said": (label, short, icon, color) = (d.note, "答え", "text.bubble.fill", .sSpeak)
        case "done": (label, short, icon, color) = (d.note, "できました", "checkmark.circle.fill", .sListen)
        case "stopped": (label, short, icon, color) = (d.note, "止めました", "stop.fill", .sIdle)
        case "error": (label, short, icon, color) = (d.note, "できません", "exclamationmark.triangle.fill", .low)
        default: (label, short, icon, color) = ("操作モード。話してください", "操作モード", "waveform", .sListen)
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

/// 操作モード：聞こえた言葉・いまの頼み・した手・確認。声の返事のかわりに、ここに字で出す
struct DriveBody: View {
    @ObservedObject var m: Model
    var body: some View {
        let d = m.drive
        VStack(alignment: .leading, spacing: 12) {
            if d.state == "confirm" { confirm(d) } else {
                VStack(alignment: .leading, spacing: 4) {
                    let small = d.order.isEmpty || d.state == "listening" ? d.heard : d.order
                    if !small.isEmpty { Text(small).font(.system(size: 12)).foregroundStyle(Color.sub).lineLimit(2).fixedSize(horizontal: false, vertical: true) }
                    Text(d.note.isEmpty ? (d.state == "working" ? "画面を見ています…" : "「〇〇を押して」「下にスクロール」のように話してください") : d.note)
                        .font(.system(size: 14, weight: .medium)).foregroundStyle(Color.fg).lineLimit(8).fixedSize(horizontal: false, vertical: true).textSelection(.enabled)
                }
                if d.steps.count > 1 {
                    VStack(alignment: .leading, spacing: 4) {
                        ForEach(Array(d.steps.suffix(4).enumerated()), id: \.offset) { _, s in
                            Label(s, systemImage: "checkmark").font(.system(size: 12)).foregroundStyle(Color.sub).lineLimit(1)
                        }
                    }
                }
                HStack(spacing: 8) {
                    if m.driveBusy { Pill(label: "止める", icon: "stop.fill", fill: .fg, ink: .ink) { m.driveDo(["stop": true]) } }
                    if !d.marks.isEmpty { Pill(label: "印を消す", icon: "eraser") { m.driveDo(["clear": true]) } }
                    if d.on {
                        let next = ["slow": "normal", "normal": "fast"][d.speed] ?? "slow"
                        Pill(label: ["slow": "ゆっくり", "fast": "速い"][d.speed] ?? "ふつう", icon: "speedometer") { m.driveDo(["speed": next]) }.help("動きの速さ")
                    }
                    Spacer(minLength: 0)
                    if d.on { Pill(label: "終わる", icon: "xmark") { m.driveDo(["on": false]) } }
                }
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }
    @ViewBuilder func confirm(_ d: Drive) -> some View {
        Text("実行する前に").font(.system(size: 12, weight: .semibold)).foregroundStyle(Color.sConfirm)
        VStack(alignment: .leading, spacing: 8) {
            row("すること", d.what)
            row("理由", d.why)
            if !d.place.isEmpty { row("場所", d.place) }
            if !d.text.isEmpty {
                HStack(alignment: .top, spacing: 12) {
                    Text("中身").font(.system(size: 12)).foregroundStyle(Color.sub).frame(width: 52, alignment: .leading)
                    TextField("", text: $m.fixed, axis: .vertical).textFieldStyle(.plain).font(.system(size: 14)).foregroundStyle(Color.fg).lineLimit(1...6)
                        .padding(8).background(RoundedRectangle(cornerRadius: 8).fill(Color.white.opacity(0.1))).help("直してから実行できます")
                }
            }
        }
        .padding(12).frame(maxWidth: .infinity, alignment: .leading).background(RoundedRectangle(cornerRadius: 12).fill(Color.white.opacity(0.08)))
        HStack(spacing: 8) {
            Spacer()
            Pill(label: "やめる", icon: "xmark") { m.driveDo(["answer": false]) }
            Pill(label: d.text.isEmpty || m.fixed == d.text ? "実行する" : "直して実行", icon: "checkmark", fill: .go, ink: .white) { m.onLeave(); m.driveDo(["answer": true, "text": m.fixed]) }
        }
    }
    func row(_ k: String, _ v: String) -> some View {
        HStack(alignment: .top, spacing: 12) {
            Text(k).font(.system(size: 12)).foregroundStyle(Color.sub).frame(width: 52, alignment: .leading)
            Text(v).font(.system(size: 14)).foregroundStyle(Color.fg).lineLimit(3).fixedSize(horizontal: false, vertical: true)
        }
    }
}

/// 声で書いた、直前の文。押すと、使っているアプリにもう一度入る。仕上げの強さもここで変える
struct WroteView: View {
    @ObservedObject var m: Model
    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack(spacing: 4) {
                Text("声で書く").font(.system(size: 12)).foregroundStyle(Color.sub)
                Text(m.wroteNote).font(.system(size: 11)).monospacedDigit().foregroundStyle(Color.sub).lineLimit(1)
                Spacer(minLength: 8)
                ForEach([("raw", "そのまま"), ("light", "軽め"), ("strong", "しっかり")], id: \.0) { k, t in
                    Button { m.setStyle(k) } label: {
                        Text(t).font(.system(size: 11, weight: m.style == k ? .semibold : .regular)).padding(.horizontal, 8).frame(height: 24)
                            .background(Capsule().fill(m.style == k ? Color.fg : Color.white.opacity(0.06))).contentShape(Capsule())
                    }
                    .buttonStyle(.plain).foregroundStyle(m.style == k ? Color.ink : Color.fg).accessibilityLabel("仕上げ \(t)").accessibilityAddTraits(m.style == k ? .isSelected : [])
                }
            }
            ForEach(m.wrote) { w in
                HStack(spacing: 8) {
                    Button { m.again(w.id) } label: {
                        HStack { Text(w.text).font(.system(size: 13)).lineLimit(1); Spacer(minLength: 8); Text(w.at).font(.system(size: 11)).monospacedDigit().foregroundStyle(Color.sub) }.contentShape(Rectangle())
                    }
                    .help("使っているアプリに、もう一度入れる")
                    Button { NSPasteboard.general.clearContents(); NSPasteboard.general.setString(w.text, forType: .string) } label: { Image(systemName: "doc.on.doc").font(.system(size: 11)).frame(width: 24, height: 24).contentShape(Rectangle()) }
                        .help("コピー").accessibilityLabel("コピー")
                }
                .buttonStyle(.plain).foregroundStyle(Color.fg).padding(.leading, 8)
            }
        }
    }
}

/// 声で書いている間。窓のボタンから始めたときだけ、終わりのボタンを出す
struct WriteBody: View {
    @ObservedObject var m: Model
    var body: some View {
        HStack(spacing: 8) {
            if let i = m.frontIcon { Image(nsImage: i).resizable().frame(width: 20, height: 20).accessibilityHidden(true) }  // 書く先のアプリ
            Text(m.write == "listening" && !m.writeNote.isEmpty ? m.writeNote : m.look.label).font(.system(size: 14, weight: .medium)).foregroundStyle(Color.fg).lineLimit(2).fixedSize(horizontal: false, vertical: true)
            Spacer(minLength: 8)
            if m.write == "listening" && m.byButton {
                Pill(label: "やめる", icon: "xmark") { m.cancelDictate() }
                Pill(label: "入れる", icon: "checkmark", fill: .go, ink: .white) { m.dictate(false) }
            }
            if m.write == "error" && m.canRetry { Pill(label: "もう一度", icon: "arrow.clockwise") { Task { await m.post("api/dictate", ["retry": true]) } }.help("いま話した声を、もう一度文字にする") }
        }
    }
}

/// 動いている頼みと、最近の頼み（押すと結果）
struct HistoryView: View {
    @ObservedObject var m: Model
    var body: some View {
        let opened = m.openJob
        VStack(alignment: .leading, spacing: 4) {
            Text("最近の頼み").font(.system(size: 12)).foregroundStyle(Color.sub).help("Option+Tab で選べます")
            ForEach(m.tasks) { t in
                Button { m.openJob = opened == t.id ? "" : t.id } label: {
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
                if !m.photo.isEmpty {
                    Button { m.photo = "" } label: { Label("写真", systemImage: "xmark").font(.system(size: 12)).padding(.horizontal, 8).frame(height: 24).background(Capsule().fill(Color.track)) }
                        .buttonStyle(.plain).foregroundStyle(Color.fg).help("写真を外す").accessibilityLabel("写真を外す")
                }
                Button { m.sendDraft() } label: { Image(systemName: "arrow.up.circle.fill").font(.system(size: 22)) }
                    .buttonStyle(.plain).foregroundStyle(m.draft.isEmpty && m.photo.isEmpty ? Color.sub : Color.acc).disabled(m.draft.isEmpty && m.photo.isEmpty).help("送る").accessibilityLabel("送る")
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
                Pill(label: "操作", icon: "cursorarrow.rays", fill: m.drive.on ? .acc : .track, ink: m.drive.on ? .ink : .fg, wide: true) { m.onLeave(); m.driveDo(["on": !m.drive.on]) }
                    .help("声で、いま使っているアプリを動かす（右 Option を2回押しても）").disabled(!m.screenUsable)
                Pill(label: "声で書く", icon: "character.cursor.ibeam", wide: true) { m.dictate(true) }.help("使っているアプリに書き込む").disabled(m.active)
                Pill(label: sw.short, icon: "display", fill: sw.on ? .acc : .track, ink: sw.on ? .ink : .fg, wide: true) { m.setScreen(!sw.on) }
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
            if !m.wrote.isEmpty { line; WroteView(m: m) }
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
                        case .drive: DriveBody(m: m)
                        case .hidden: EmptyView()
                        }
                    }
                    .padding(.top, 8).padding(.bottom, 16)
                }
                .padding(.horizontal, 26)
                .frame(width: max(m.notchWidth + 232, mode == .panel ? 520 : mode == .write || mode == .live ? 400 : 440))  // 本物のノッチの両わきに、波と状態が入る幅
                .background(NotchShape(bottom: mode == .panel ? 28 : 24).fill(Color.black)
                    .overlay(NotchShape(bottom: mode == .panel ? 28 : 24)  // 下のほうに、状態の色をうっすら
                        .fill(LinearGradient(stops: [.init(color: .clear, location: 0.45), .init(color: m.look.color.opacity(m.moving || mode == .confirm ? 0.4 : 0.12), location: 1)], startPoint: .top, endPoint: .bottom))))
                .background(GeometryReader { g in Color.clear.preference(key: SizeKey.self, value: g.size) })
                .onDrop(of: [.fileURL, .image], isTargeted: nil) { m.drop($0) }  // 写真を落とすと、次の頼みに添える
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

// ---------------------------------------------------------------- 画面の上に重ねる印（操作モード）

/// 画面1枚ぶん。座標は、主画面の左上が原点（AX と同じ）
struct OverlayView: View {
    @ObservedObject var m: Model
    let origin: CGPoint
    @Environment(\.accessibilityReduceMotion) var calm
    func at(_ p: CGPoint) -> CGPoint { CGPoint(x: p.x - origin.x, y: p.y - origin.y) }
    var body: some View {
        GeometryReader { g in
            ZStack(alignment: .topLeading) {
                Color.clear
                if m.trail.count > 1 {
                    Path { p in p.addLines(m.trail.map(at)) }.stroke(Color.acc, style: StrokeStyle(lineWidth: 4, lineCap: .round, lineJoin: .round))
                }
                ForEach(m.drive.marks) { k in
                    let r = k.rect.insetBy(dx: -8, dy: -8).offsetBy(dx: -origin.x, dy: -origin.y)
                    if CGRect(origin: .zero, size: g.size).intersects(r) { mark(k, r, g.size) }
                }
                if m.driveBusy, let c = m.drive.cursor, CGRect(origin: .zero, size: g.size).contains(at(c)) {
                    Image(systemName: "cursorarrow").font(.system(size: 26, weight: .bold)).foregroundStyle(Color.acc).shadow(color: .black.opacity(0.5), radius: 2, y: 1)
                        .position(x: at(c).x + 7, y: at(c).y + 10).animation(calm ? nil : .easeOut(duration: 0.18), value: c)
                }
            }
        }
        .ignoresSafeArea()
        .allowsHitTesting(true)
    }
    func mark(_ k: Mark, _ r: CGRect, _ size: CGSize) -> some View {
        let below = r.maxY + 96 < size.height, y = below ? r.maxY + 44 : r.minY - 44
        let x = min(max(r.midX, 160), size.width - 160)
        return ZStack(alignment: .topLeading) {
            RoundedRectangle(cornerRadius: min(r.height / 2, 28)).stroke(Color.acc, lineWidth: 4).frame(width: r.width, height: r.height).position(x: r.midX, y: r.midY)
            Path { p in  // 説明から部品へ向く矢印
                let tip = CGPoint(x: r.midX, y: below ? r.maxY + 4 : r.minY - 4), d: CGFloat = below ? 1 : -1
                p.move(to: CGPoint(x: r.midX, y: tip.y + 22 * d)); p.addLine(to: tip)
                p.move(to: CGPoint(x: tip.x - 7, y: tip.y + 9 * d)); p.addLine(to: tip); p.addLine(to: CGPoint(x: tip.x + 7, y: tip.y + 9 * d))
            }
            .stroke(Color.acc, style: StrokeStyle(lineWidth: 4, lineCap: .round, lineJoin: .round))
            HStack(spacing: 8) {
                Text(k.text).font(.system(size: 14, weight: .semibold)).foregroundStyle(Color.fg).lineLimit(2)
                Button { m.driveDo(["clear": k.id]) } label: { Image(systemName: "xmark").font(.system(size: 11, weight: .bold)).frame(width: 24, height: 24).contentShape(Rectangle()) }
                    .buttonStyle(.plain).foregroundStyle(Color.sub).accessibilityLabel("この印を消す")
            }
            .padding(.leading, 12).padding(.trailing, 4).frame(minHeight: 32).background(RoundedRectangle(cornerRadius: 12).fill(Color.ink)).frame(maxWidth: 300).fixedSize(horizontal: true, vertical: true)
            .position(x: x, y: y)
        }
    }
    /// 説明の札の場所（この上にカーソルがあるときだけ、クリックを受ける）
    static func tag(_ k: Mark, _ origin: CGPoint, _ size: CGSize) -> CGRect {
        let r = k.rect.insetBy(dx: -8, dy: -8).offsetBy(dx: -origin.x, dy: -origin.y)
        let y = r.maxY + 96 < size.height ? r.maxY + 44 : r.minY - 44, x = min(max(r.midX, 160), size.width - 160)
        return CGRect(x: x - 150, y: y - 24, width: 300, height: 48)
    }
}

/// Option を押しながら描いた線が、囲んだ形になっているか。なっていれば、その四角
func loop(_ t: [CGPoint]) -> CGRect? {
    guard t.count > 8, let a = t.first, let b = t.last else { return nil }
    let len = zip(t, t.dropFirst()).reduce(0) { $0 + hypot($1.0.x - $1.1.x, $1.0.y - $1.1.y) }
    let xs = t.map(\.x), ys = t.map(\.y)
    let r = CGRect(x: xs.min()!, y: ys.min()!, width: xs.max()! - xs.min()!, height: ys.max()! - ys.min()!)
    return len > 120 && hypot(a.x - b.x, a.y - b.y) < len * 0.25 && r.width > 20 && r.height > 12 ? r : nil
}

// ---------------------------------------------------------------- 窓（ほかのアプリのフォーカスを取らない）

final class Panel: NSPanel {
    var onEscape: () -> Void = {}
    var onPasteImage: (NSImage) -> Void = { _ in }
    /// 入力欄で ⌘V：クリップボードが画像だけなら、写真として添える
    override func performKeyEquivalent(with e: NSEvent) -> Bool {
        let pb = NSPasteboard.general
        if e.modifierFlags.intersection(.deviceIndependentFlagsMask) == .command, e.charactersIgnoringModifiers == "v",
           pb.string(forType: .string) == nil, let i = NSImage(pasteboard: pb) { onPasteImage(i); return true }
        return super.performKeyEquivalent(with: e)
    }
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
    var overlays: [(NSPanel, NSScreen, CGPoint)] = []
    var holdUntil = Date.distantPast  // Option+Tab で開いたとき、カーソルが無くても残す時間
    var dragCount = NSPasteboard(name: .drag).changeCount
    var hotKey: EventHotKeyRef?
    static weak var shared: Controller?

    init(m: Model) {
        self.m = m
        win.contentView = NSHostingView(rootView: IslandView(m: m))
        win.onEscape = { [weak self] in self?.close() }
        win.onPasteImage = { m.attach($0) }
        Controller.shared = self
        // Option+Tab：最近の頼みを選ぶ（この組み合わせだけを受ける。許可は要らない）
        var spec = EventTypeSpec(eventClass: OSType(kEventClassKeyboard), eventKind: UInt32(kEventHotKeyPressed))
        InstallEventHandler(GetApplicationEventTarget(), { _, _, _ in MainActor.assumeIsolated { Controller.shared?.nextJob() }; return noErr }, 1, &spec, nil, nil)
        RegisterEventHotKey(UInt32(kVK_Tab), UInt32(optionKey), EventHotKeyID(signature: 0x52415949, id: 1), GetApplicationEventTarget(), 0, &hotKey)
        m.onLeave = { [weak self] in self?.close() }
        Timer.scheduledTimer(withTimeInterval: 0.06, repeats: true) { [weak self] _ in MainActor.assumeIsolated { self?.tick() } }
    }

    /// Option+Tab：押すたびに次の頼みへ。Option を離すと、その結果を開いたままにする
    func nextJob() {
        if !m.opened { if let s = NSScreen.main { place(on: s) }; m.opened = true; m.pick = nil }
        m.loadTasks(); lastTasks = Date()
        holdUntil = Date().addingTimeInterval(8)
        let i = ((m.pick ?? -1) + 1) % max(1, m.tasks.count)
        m.pick = i
        if let t = m.tasks[safe: i] { m.openJob = t.id }
    }

    /// 印・Ray のカーソル・囲む線を、全部の画面に重ねる。出すものが無ければ片づける
    func overlay(_ p: NSPoint) {
        let top = NSScreen.screens.first?.frame.maxY ?? 0, here = CGPoint(x: p.x, y: top - p.y)
        // 囲む：頼みを話している間か操作モードの間に、Option を押しながらカーソルを動かす
        if NSEvent.modifierFlags.contains(.option) && (m.rayState == "listening" || m.drive.on) {
            if m.trail.isEmpty || hypot(m.trail.last!.x - here.x, m.trail.last!.y - here.y) > 3 { m.trail.append(here); if m.trail.count > 600 { m.trail.removeFirst() } }
        } else if !m.trail.isEmpty {
            if let r = loop(m.trail) { m.driveDo(["region": [r.minX, r.minY, r.width, r.height]]) }
            m.trail = []
        }
        guard !m.drive.marks.isEmpty || m.trail.count > 1 || (m.driveBusy && m.drive.cursor != nil) else {
            overlays.forEach { $0.0.orderOut(nil) }; overlays = []
            return
        }
        if overlays.map({ $0.1.frame }) != NSScreen.screens.map(\.frame) {
            overlays.forEach { $0.0.orderOut(nil) }
            overlays = NSScreen.screens.map { s in
                let w = makePanel(), o = CGPoint(x: s.frame.minX, y: top - s.frame.maxY)
                w.level = .floating
                w.contentView = NSHostingView(rootView: OverlayView(m: m, origin: o))
                w.setFrame(s.frame, display: true)
                w.orderFrontRegardless()
                return (w, s, o)
            }
        }
        for (w, s, o) in overlays {  // 説明の札の上だけ、クリックを受ける（ほかは下のアプリへ素通り）
            let q = CGPoint(x: here.x - o.x, y: here.y - o.y)
            let pass = !m.drive.marks.contains { OverlayView.tag($0, o, s.frame.size).contains(q) }
            if w.ignoresMouseEvents != pass { w.ignoresMouseEvents = pass }
        }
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
        overlay(p)
        if m.write == "listening" || m.write == "off" {  // 書く先のアプリのアイコン
            let i = m.write == "off" ? nil : NSWorkspace.shared.frontmostApplication?.icon
            if (i == nil) != (m.frontIcon == nil) { m.frontIcon = i }
        }
        // 写真を引っぱってきたときは、ボタンを押したままでも開く
        let drag = NSPasteboard(name: .drag)
        if NSEvent.pressedMouseButtons == 0 { dragCount = drag.changeCount }
        let bringing = drag.changeCount != dragCount && drag.canReadObject(forClasses: [NSImage.self, NSURL.self])
        let inside = win.isVisible && m.mode != .hidden && card.insetBy(dx: -4, dy: -4).contains(p)
        if !m.opened {
            if NSEvent.pressedMouseButtons == 0 || bringing, m.write == "off", let s = edgeScreen(p) {
                edgeSince = edgeSince ?? now
                if now.timeIntervalSince(edgeSince!) > 0.25 { place(on: s); m.opened = true; awaySince = nil; edgeSince = nil; m.loadTasks(); m.loadWrote(); lastTasks = now }
            } else { edgeSince = nil }
        } else {
            if now.timeIntervalSince(lastTasks) > 3 { lastTasks = now; m.loadTasks() }
            // 書きかけ・声で頼んでいる途中は、カーソルが離れても閉じない
            if m.pick != nil && !NSEvent.modifierFlags.contains(.option) { m.pick = nil }
            if inside || now < holdUntil || !m.photo.isEmpty || card.insetBy(dx: -24, dy: -24).contains(p) || (m.typing && !m.draft.isEmpty) || m.byTalk { awaySince = nil } else {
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
        m.pick = nil
        holdUntil = .distantPast
        m.answerUntil = .distantPast
        awaySince = nil
        win.makeFirstResponder(nil)
        if win.isKeyWindow { win.orderOut(nil); if m.mode != .hidden { win.orderFrontRegardless() } }
    }
}

// ---------------------------------------------------------------- 顔チェックのカメラ（ray/ui/face.html）

/// 測る時間だけ、見えない窓で Ray の /face を開く。カメラを使ってよいのは、この Mac の Ray のページだけ。
/// 映像はこの中で見るだけで、Ray に送るのは色の平均だけ（ray/facecheck.py）
@MainActor
final class FaceCam: NSObject, WKUIDelegate, WKNavigationDelegate, WKScriptMessageHandler {
    let base: URL
    var win: NSPanel?
    var web: WKWebView?
    var wanted = false
    var closing: Task<Void, Never>?

    init(base: URL) { self.base = base }

    func want(_ on: Bool) {
        guard on != wanted else { return }
        wanted = on
        closing?.cancel()
        if on { if web == nil { open() } } else {
            closing = Task { [weak self] in  // 結果の1行（6秒）を出し終えてから閉じる
                try? await Task.sleep(for: .seconds(8))
                if !Task.isCancelled { self?.close() }
            }
        }
    }

    private func open() {
        let c = WKWebViewConfiguration()
        c.websiteDataStore = .nonPersistent()
        c.mediaTypesRequiringUserActionForPlayback = []
        c.preferences.inactiveSchedulingPolicy = .none  // 見えない間も、コマを落とさない
        c.userContentController.add(self, name: "ray")
        let v = WKWebView(frame: NSRect(x: 0, y: 0, width: 336, height: 360), configuration: c)
        v.uiDelegate = self
        v.navigationDelegate = self
        v.setValue(false, forKey: "drawsBackground")
        let p = makePanel()
        p.contentView = v
        (win, web) = (p, v)
        place(show: "off", size: v.frame.size)
        p.orderFrontRegardless()
        v.load(URLRequest(url: base.appendingPathComponent("face")))
    }

    private func close() {
        web?.configuration.userContentController.removeAllScriptMessageHandlers()
        web?.stopLoading()
        win?.orderOut(nil)
        win?.contentView = nil
        (win, web) = (nil, nil)  // ページごと片づけて、カメラも切る
    }

    /// 出すのは画面の左下。出さない間も窓は残す（消すと、カメラのコマが止まるため）。ほとんど透明で、クリックは素通り
    private func place(show: String, size: NSSize) {
        guard let p = win, let s = NSScreen.main else { return }
        let a = s.visibleFrame
        p.setFrame(NSRect(x: a.minX + 16, y: a.minY + 16, width: size.width, height: size.height), display: true)
        p.alphaValue = show == "off" ? 0.01 : 1
        p.ignoresMouseEvents = show != "card"
    }

    func userContentController(_ u: WKUserContentController, didReceive m: WKScriptMessage) {
        guard let d = m.body as? [String: Any], let show = d["show"] as? String,
              let w = (d["w"] as? NSNumber)?.doubleValue, let h = (d["h"] as? NSNumber)?.doubleValue, (1...800).contains(w), (1...800).contains(h) else { return }
        place(show: show, size: NSSize(width: w, height: h))
    }

    func webView(_ v: WKWebView, requestMediaCapturePermissionFor o: WKSecurityOrigin, initiatedByFrame f: WKFrameInfo, type: WKMediaCaptureType,
                 decisionHandler: @escaping @MainActor (WKPermissionDecision) -> Void) {
        decisionHandler(type == .camera && f.isMainFrame && o.host == base.host && o.port == (base.port ?? 80) ? .grant : .deny)
    }
    func webView(_ v: WKWebView, decidePolicyFor a: WKNavigationAction, decisionHandler: @escaping @MainActor (WKNavigationActionPolicy) -> Void) {
        decisionHandler(a.request.url?.host == base.host && a.request.url?.port == base.port ? .allow : .cancel)
    }
    func webView(_ v: WKWebView, didFailProvisionalNavigation n: WKNavigation!, withError e: Error) { again() }
    func webViewWebContentProcessDidTerminate(_ v: WKWebView) { again() }
    private func again() {
        close()
        Task { try? await Task.sleep(for: .seconds(20)); if wanted && web == nil { open() } }
    }
}

// ---------------------------------------------------------------- 本体

final class AppDelegate: NSObject, NSApplicationDelegate {
    var controller: Controller?
    var face: FaceCam?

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
                    return IslandView(m: x).frame(width: 520, height: x.mode == .panel ? 760 : x.drive.state == "confirm" ? 330 : 220)
                }
                let r = ImageRenderer(content: HStack(alignment: .top, spacing: 16) {
                    shot { $0.opened = true; $0.wrote = [Wrote(id: 0, text: "明日の会議は10時からでお願いします。", at: "17:32")]; $0.wroteNote = "今日 420字・これまで 1830字（約12分短く）" }
                    VStack(spacing: 8) { shot { $0.rayState = "listening" }; shot { $0.rayState = "thinking"; $0.step = "いまの画面を読みました：Code" }; shot { $0.rayState = "speaking" } }
                    VStack(spacing: 8) { shot { $0.rayState = "confirm"; $0.question = "田中さんに遅れるって送って"; $0.answer = "「10分ほど遅れます」と田中さんに送ります。よろしいですか？" }; shot { $0.answerUntil = Date() }; shot { $0.write = "listening"; $0.byButton = true } }
                    VStack(spacing: 8) {
                        shot { $0.drive = Drive(["on": true, "state": "listening", "speed": "normal"]) }
                        shot { $0.drive = Drive(["on": true, "state": "working", "order": "外観をダークにして", "note": "「ダーク」を押す", "steps": ["システム設定 を開く", "「外観」を押す"], "speed": "normal"]) }
                        shot { $0.drive = Drive(["on": true, "state": "confirm", "speed": "normal", "confirm": ["what": "「送信」を押す", "why": "送信", "where": "Safari　お問い合わせ", "text": "10分ほど遅れます。"]]); $0.fixed = "10分ほど遅れます。" }
                    }
                    VStack(spacing: 8) { shot { $0.write = "working" }; shot { $0.write = "done"; $0.writeNote = "42字を入れました" }; shot { $0.rayState = "listening"; $0.notchWidth = 180; $0.topHeight = 37 } }
                }.background(LinearGradient(colors: [Color(red: 0.1, green: 0.3, blue: 0.6), Color(red: 0.5, green: 0.7, blue: 0.9)], startPoint: .top, endPoint: .bottom)))
                r.scale = 2
                if let img = r.nsImage, let tiff = img.tiffRepresentation, let rep = NSBitmapImageRep(data: tiff),
                   let png = rep.representation(using: .png, properties: [:]) { try? png.write(to: URL(fileURLWithPath: out)) }
            }
            exit(0)
        }
        if args.contains("--selftest") {  // 囲む線・様子の読み取りを確かめて終わる
            func ring(_ n: Int, _ part: Double) -> [CGPoint] { (0...n).map { let t = Double($0) / Double(n) * 2 * .pi * part; return CGPoint(x: 300 + 80 * cos(t), y: 200 + 50 * sin(t)) } }
            let d = Drive(["on": true, "state": "confirm", "cursor": [10, 20], "marks": [["x": 1, "y": 2, "w": 3, "h": 4, "text": "ここ"]], "confirm": ["what": "押す", "text": "本文"]])
            let far = Mark(id: 0, rect: CGRect(x: 10, y: 1040, width: 40, height: 20), text: "")
            let checks: [(String, Bool)] = [
                ("囲むと四角になる", loop(ring(40, 1)).map { abs($0.width - 160) < 2 && abs($0.height - 100) < 2 } ?? false),
                ("まっすぐの線は囲みでない", loop((0...40).map { CGPoint(x: Double($0) * 8, y: 5) }) == nil),
                ("半分の線は囲みでない", loop(ring(40, 0.5)) == nil),
                ("様子を読む", d.on && d.text == "本文" && d.cursor == CGPoint(x: 10, y: 20) && d.marks.first?.rect == CGRect(x: 1, y: 2, width: 3, height: 4)),
                ("画面の下の印は、札を上に出す", OverlayView.tag(far, .zero, CGSize(width: 1920, height: 1080)).maxY < 1040 && OverlayView.tag(far, .zero, CGSize(width: 1920, height: 1080)).minX >= 0),
            ]
            for (n, ok) in checks { print(ok ? "○" : "×", n) }
            exit(checks.allSatisfy { $0.1 } ? 0 : 1)
        }
        let port = args.firstIndex(of: "--port").flatMap { Int(args[safe: $0 + 1] ?? "") } ?? 8765
        MainActor.assumeIsolated {
            let m = Model(port: port)
            controller = Controller(m: m)
            let f = FaceCam(base: m.base)
            face = f
            m.onFace = { f.want($0) }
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
