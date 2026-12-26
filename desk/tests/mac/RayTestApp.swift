// 操作モードの試し用のアプリ（tests/mac/run.py が作って動かす）。押された・打たれたことを、1行ずつファイルに書く
import SwiftUI
import AppKit

let logPath = CommandLine.arguments.count > 1 ? CommandLine.arguments[1] : "/dev/null"
func note(_ s: String) {
    guard let h = FileHandle(forWritingAtPath: logPath) else { return }
    h.seekToEndOfFile(); h.write((s + "\n").data(using: .utf8)!); try? h.close()
}

final class Paint: NSView {  // 部品としては見えない、絵のボタン（Vision の文字と位置で押す）
    override var isFlipped: Bool { true }
    override func isAccessibilityElement() -> Bool { false }
    override func draw(_ r: NSRect) {
        NSColor.systemBlue.setFill(); NSBezierPath(roundedRect: NSRect(x: 40, y: 40, width: 260, height: 70), xRadius: 12, yRadius: 12).fill()
        ("ゲーム開始" as NSString).draw(at: NSPoint(x: 90, y: 55), withAttributes: [.font: NSFont.boldSystemFont(ofSize: 32), .foregroundColor: NSColor.white])
    }
    override func mouseDown(with e: NSEvent) { let p = convert(e.locationInWindow, from: nil); note(NSRect(x: 40, y: 40, width: 260, height: 70).contains(p) ? "絵:ゲーム開始" : "絵:外れ") }
}

struct Main: View {
    @State var search = ""
    @State var body1 = ""
    @State var pass = ""
    @State var dark = "ライト"
    @State var wifi = false
    @State var tab = 0
    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack { Button("戻る") { note("押:戻る") }; Button("保存") { note("押:保存") }; Button("送信") { note("押:送信:\(body1)") }; Button("詳しい設定") { tab = 1; note("押:詳しい設定") } }
            TextField("検索", text: $search).onSubmit { note("検索:\(search)") }
            TextField("メッセージ", text: $body1).onChange(of: body1) { note("文:\(body1)") }
            SecureField("パスワード", text: $pass).onChange(of: pass) { note("漏れ:パスワード") }
            if tab == 1 {
                Picker("外観", selection: $dark) { Text("ライト").tag("ライト"); Text("ダーク").tag("ダーク") }.pickerStyle(.radioGroup).onChange(of: dark) { note("外観:\(dark)") }
                Toggle("自動で更新", isOn: $wifi).onChange(of: wifi) { note("自動:\(wifi)") }
            }
            HStack {
                Text("荷物").padding(8).background(.orange).onDrag { note("持った"); return NSItemProvider(object: "荷物" as NSString) }
                Text("置き場所").padding(16).background(.gray.opacity(0.4)).onDrop(of: [.text], isTargeted: nil) { _ in note("運んだ"); return true }
            }
            ScrollView { LazyVStack(alignment: .leading) { ForEach(0..<80) { i in Text("行\(i)").onAppear { if i == 60 { note("送:60") } } } }.frame(maxWidth: .infinity, alignment: .leading) }.frame(height: 90)
        }.padding(16).frame(width: 520)
    }
}

final class D: NSObject, NSApplicationDelegate {
    var w: [NSWindow] = []
    func applicationDidFinishLaunching(_ n: Notification) {
        let paint = CommandLine.arguments.contains("--paint")
        let x = NSWindow(contentRect: NSRect(x: 300, y: 300, width: 520, height: 420), styleMask: [.titled, .closable], backing: .buffered, defer: false)
        x.title = paint ? "絵の試し" : "操作の試し"
        x.contentView = paint ? Paint(frame: NSRect(x: 0, y: 0, width: 520, height: 420)) : NSHostingView(rootView: Main())
        if let f = NSScreen.main?.visibleFrame { x.setFrameOrigin(NSPoint(x: f.maxX - 540, y: f.minY + 20)) }  // ほかのお知らせの窓と重なりにくい右下
        x.makeKeyAndOrderFront(nil); w = [x]
        let bar = NSMenu(), app = NSMenuItem(), file = NSMenuItem(), edit = NSMenuItem()
        app.submenu = NSMenu(title: "試し"); file.submenu = NSMenu(title: "ファイル"); edit.submenu = NSMenu(title: "編集")
        let it = NSMenuItem(title: "書き出し…", action: #selector(out), keyEquivalent: ""); it.target = self
        file.submenu!.addItem(it)
        for (t, s, k) in [("取り消す", "undo:", "z"), ("コピー", "copy:", "c"), ("ペースト", "paste:", "v"), ("すべてを選択", "selectAll:", "a")] { edit.submenu!.addItem(NSMenuItem(title: t, action: Selector((s)), keyEquivalent: k)) }
        for (i, t) in [(app, "試し"), (file, "ファイル"), (edit, "編集")] { i.title = t; bar.addItem(i) }
        NSApp.mainMenu = bar
        NSApp.activate(ignoringOtherApps: true)
        note("起動")
    }
    @objc func out() { note("メニュー:書き出し") }
}
@main struct T { static func main() { let a = NSApplication.shared; a.setActivationPolicy(.regular); let d = D(); a.delegate = d; a.run() } }
