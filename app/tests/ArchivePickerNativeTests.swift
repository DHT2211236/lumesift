// 仅由 test_archive_picker_native.mjs 拼入临时测试壳，不启动生产后端。
final class ArchivePickerNativeTests: NSObject, NSApplicationDelegate, WKNavigationDelegate {
    let owner = AppDelegate()
    let fixture = ProcessInfo.processInfo.environment["ARCHIVE_PICKER_FIXTURE"]!
    var step = 0
    var failed = false
    let cases: [(String, Bool)] = [("source", false), ("archive", false), ("archive", true)]
    func applicationDidFinishLaunching(_ notification: Notification) {
        let configuration = WKWebViewConfiguration()
        configuration.userContentController.addScriptMessageHandler(owner, contentWorld: .page, name: "chooseFolder")
        owner.webView = WKWebView(frame: .zero, configuration: configuration)
        owner.webView.navigationDelegate = self
        owner.window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 900, height: 650), styleMask: [.titled, .closable], backing: .buffered, defer: false)
        owner.window.title = "Archive Picker · Isolated Native Test"
        owner.window.contentView = owner.webView
        owner.window.center()
        owner.window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        owner.webView.load(URLRequest(url: URL(string: BASE + "/native-test")!))
        DispatchQueue.main.asyncAfter(deadline: .now() + 150) { self.finish("FAIL timeout") }
    }
    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) { next() }
    func next() {
        guard step < cases.count else { finish(failed ? "FAIL native cases" : "PASS native cases 3/3"); return }
        let (purpose, cancel) = cases[step]
        let request = "native-test-\(step)"
        let initial = fixture + (purpose == "source" ? "/fixture-source" : "/fixture-archive")
        let body: [String: Any] = ["purpose": purpose, "requestId": request, "initialDirectory": initial]
        let timer = Timer.scheduledTimer(withTimeInterval: 0.1, repeats: true) { timer in
            guard let panel = self.owner.window.sheets.first as? NSOpenPanel else { return }
            timer.invalidate()
            let correct = !panel.canChooseFiles && panel.canChooseDirectories && !panel.allowsMultipleSelection
                && panel.title == (purpose == "archive" ? "选择归档目标根目录" : "选择要处理的照片文件夹")
            if !correct { self.failed = true }
            print("PANEL \(purpose) configured=\(correct) cancel=\(cancel)")
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.8) {
                // 只截取本测试窗的面板内容，不读取其他窗口或桌面。
                if let view = panel.contentView, let bitmap = view.bitmapImageRepForCachingDisplay(in: view.bounds) {
                    view.cacheDisplay(in: view.bounds, to: bitmap)
                    try? bitmap.representation(using: .png, properties: [:])?.write(to: URL(fileURLWithPath: self.fixture + "/native-panel-\(self.step).png"))
                }
                print("READY UI step=\(self.step) purpose=\(purpose) expectedCancel=\(cancel)")
                fflush(stdout)
            }
        }
        owner.webView.callAsyncJavaScript("return await window.webkit.messageHandlers.chooseFolder.postMessage(body)", arguments: ["body": body], in: nil, in: .page) { result in
            timer.invalidate()
            switch result {
            case .success(let value):
                let reply = value as? [String: Any] ?? [:]
                let valid = reply["purpose"] as? String == purpose && reply["requestId"] as? String == request
                    && (cancel ? reply["cancelled"] as? Bool == true : reply["folder"] as? String == initial)
                if !valid { self.failed = true }
                print("REPLY \(purpose) valid=\(valid) \(reply)")
            case .failure(let error): self.failed = true; print("FAIL \(error)")
            }
            self.step += 1
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.2) { self.next() }
        }
    }
    func finish(_ message: String) {
        print(message)
        fflush(stdout)
        exit(message.hasPrefix("PASS") ? 0 : 1)
    }
}
func runArchivePickerNativeTests() {
    let app = NSApplication.shared
    let harness = ArchivePickerNativeTests()
    app.delegate = harness
    app.setActivationPolicy(.regular)
    app.run()
}
