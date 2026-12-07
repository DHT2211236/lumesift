// LumeSift.app — 原生 macOS 窗口壳
// 职责：校验并启动127.0.0.1:5073上的独立2.3服务，再展示页面。
// 退出应用时结束后端进程。

import AppKit
import WebKit

let RESOURCES = Bundle.main.resourceURL!
let PROJECT_DIR = RESOURCES.appendingPathComponent("backend").path
let PY = RESOURCES.appendingPathComponent("Python/bin/python3").path
let PRODUCT_DISPLAY_NAME = Bundle.main.object(forInfoDictionaryKey: "CFBundleDisplayName") as? String ?? "拾光 · LumeSift"
func initialDataDirectory() -> String {
    if let override = ProcessInfo.processInfo.environment["SHIGUANG_DATA_DIR"] { return override }
    let defaults = UserDefaults.standard
    if let bookmark = defaults.data(forKey: "DataDirectoryBookmark") {
        var stale = false
        if let url = try? URL(resolvingBookmarkData: bookmark, options: .withoutUI, relativeTo: nil, bookmarkDataIsStale: &stale),
           FileManager.default.fileExists(atPath: url.appendingPathComponent("jobs_registry.json").path) {
            defaults.set(url.path, forKey: "DataDirectory")
            return url.path
        }
    }
    return defaults.string(forKey: "DataDirectory")
        ?? FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0].appendingPathComponent("拾光").path
}
var DATA_DIR = initialDataDirectory()
let PORT: UInt16 = UInt16(ProcessInfo.processInfo.environment["SHIGUANG_PORT"] ?? "") ?? 5073
let BASE = "http://127.0.0.1:\(PORT)"
var LOG: String { DATA_DIR + "/backend.log" }

func photoFolderPanel(_ body: [String: Any]) -> NSOpenPanel {
    let archive = body["purpose"] as? String == "archive"
    let relink = body["purpose"] as? String == "relink"
    let panel = NSOpenPanel()
    panel.title = archive ? "选择归档目标根目录" : relink ? "选择原片文件夹" : "选择要处理的照片文件夹"
    panel.message = archive ? "仅选择本次任务的归档位置；确认结果后才会处理照片。" : ""
    panel.prompt = archive ? "选择归档目录" : "选择"
    panel.canChooseFiles = false
    panel.canChooseDirectories = true
    panel.allowsMultipleSelection = false
    panel.canCreateDirectories = archive
    if let initial = body["initialDirectory"] as? String, initial.hasPrefix("/") {
        panel.directoryURL = URL(fileURLWithPath: initial, isDirectory: true)
    }
    return panel
}

final class AppDelegate: NSObject, NSApplicationDelegate, WKUIDelegate, WKScriptMessageHandlerWithReply {
    var window: NSWindow!
    var webView: WKWebView!
    var backend: Process?
    var probeError = ""
    let startupLock = NSLock()
    var relocating = false
    var folderPickerBusy = false
    var showsReconnectResult = false

    func connectBackend() {
        DispatchQueue.global(qos: .userInitiated).async {
            guard self.startupLock.try() else { return }
            defer { self.startupLock.unlock() }
            let ready = self.ensureBackend()
            DispatchQueue.main.async {
                if ready { self.webView.load(URLRequest(url: URL(string: BASE)!)) }
                else { self.showConnectionError() }
            }
        }
    }

    func showConnectionError(allowBundledPage: Bool = true) {
        let staticDirectory = URL(fileURLWithPath: PROJECT_DIR, isDirectory: true).appendingPathComponent("static", isDirectory: true)
        let offlinePage = staticDirectory.appendingPathComponent("offline.html")
        if allowBundledPage && FileManager.default.isReadableFile(atPath: offlinePage.path) {
            webView.loadFileURL(offlinePage, allowingReadAccessTo: staticDirectory)
            return
        }
        webView.loadHTMLString("<meta charset='utf-8'><body style='background:#fff8ed;color:#443a32;font:20px -apple-system;padding:60px'>\(PRODUCT_DISPLAY_NAME) 暂时无法连接。<p>如果系统请求目录访问权限，请允许后重试；已有任务仍保留。</p><p><a href='shiguang-retry://start'>重新连接</a>　<a href='shiguang-data://choose'>重新定位数据目录</a></p></body>", baseURL: nil)
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        installEditMenu()
        let conf = WKWebViewConfiguration()
        conf.userContentController.addScriptMessageHandler(self, contentWorld: .page, name: "chooseFolder")
        conf.userContentController.addScriptMessageHandler(self, contentWorld: .page, name: "saveStatistics")
        conf.userContentController.addScriptMessageHandler(self, contentWorld: .page, name: "dataDirectory")
        webView = WKWebView(frame: .zero, configuration: conf)
        webView.uiDelegate = self
        webView.navigationDelegate = self

        window = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 1320, height: 880),
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered, defer: false)
        window.title = PRODUCT_DISPLAY_NAME + " · 决定性的那一张"
        window.minSize = NSSize(width: 900, height: 620)
        window.contentView = webView
        window.center()
        window.setFrameAutosaveName("Shiguang23MainWindow")
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)

        webView.loadHTMLString("<meta charset='utf-8'><body style='background:#fff8ed;color:#443a32;font:20px -apple-system;padding:60px'>\(PRODUCT_DISPLAY_NAME) 正在启动…</body>", baseURL: nil)
        connectBackend()
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }

    func userContentController(_ userContentController: WKUserContentController,
                               didReceive message: WKScriptMessage,
                               replyHandler: @escaping (Any?, String?) -> Void) {
        guard ["chooseFolder", "saveStatistics", "dataDirectory"].contains(message.name), message.frameInfo.isMainFrame,
              let url = message.frameInfo.request.url, url.host == "127.0.0.1", url.port == Int(PORT) else {
            replyHandler(nil, "目录选择仅允许本机主界面调用")
            return
        }
        if message.name == "dataDirectory" {
            let action = (message.body as? [String: Any])?["action"] as? String ?? "info"
            if action == "choose" { relocateDataDirectory() }
            if action == "reveal" { NSWorkspace.shared.selectFile(nil, inFileViewerRootedAtPath: DATA_DIR) }
            replyHandler(["path": DATA_DIR], nil)
            return
        }
        if message.name == "saveStatistics" {
            guard let body = message.body as? [String: Any], let content = body["content"] as? String,
                  content.utf8.count <= 10_000_000, let data = content.data(using: .utf8),
                  (try? JSONSerialization.jsonObject(with: data)) != nil else {
                replyHandler(nil, "统计报告内容无效或过大")
                return
            }
            let panel = NSSavePanel()
            panel.title = "保存任务统计报告"
            panel.nameFieldStringValue = "LumeSift-任务统计.json"
            panel.beginSheetModal(for: window) { response in
                guard response == .OK, let destination = panel.url else {
                    replyHandler(["ok": true, "cancelled": true], nil)
                    return
                }
                do {
                    try data.write(to: destination, options: .atomic)
                    replyHandler(["ok": true], nil)
                } catch { replyHandler(nil, "保存失败，请检查目标文件夹是否可写。") }
            }
            return
        }
        let body = message.body as? [String: Any] ?? [:]
        let purpose = body["purpose"] as? String ?? "source"
        guard ["source", "archive", "relink"].contains(purpose), !folderPickerBusy else {
            replyHandler(nil, "目录选择正在进行或用途无效，请稍后重试")
            return
        }
        folderPickerBusy = true
        let requestId = body["requestId"] as? String ?? ""
        let panel = photoFolderPanel(body)
        panel.beginSheetModal(for: window) { response in
            self.folderPickerBusy = false
            if response == .OK, let folder = panel.url {
                replyHandler(["ok": true, "folder": folder.path, "purpose": purpose, "requestId": requestId], nil)
            } else {
                replyHandler(["ok": true, "cancelled": true, "purpose": purpose, "requestId": requestId], nil)
            }
        }
    }

    func applicationWillTerminate(_ notification: Notification) {
        if let p = backend, p.isRunning {
            p.terminate()
        }
    }

    // MARK: - 编辑菜单

    /// WKWebView 在原生壳中不会自动提供系统“编辑”菜单；没有该菜单时，
    /// 某些 macOS 版本的 Command-V 不会转发到网页输入框。使用标准 selector
    /// 绑定系统编辑动作，输入框即可支持撤销、剪切、复制、粘贴和全选。
    func installEditMenu() {
        let main = NSMenu()
        let appItem = NSMenuItem()
        main.addItem(appItem)
        let appMenu = NSMenu()
        appItem.submenu = appMenu
        let about = appMenu.addItem(withTitle: "关于 \(PRODUCT_DISPLAY_NAME)", action: #selector(showAbout), keyEquivalent: "")
        about.target = self
        let relocate = appMenu.addItem(withTitle: "重新定位数据目录…", action: #selector(relocateDataDirectory), keyEquivalent: "")
        relocate.target = self
        appMenu.addItem(NSMenuItem.separator())
        appMenu.addItem(withTitle: "退出 \(PRODUCT_DISPLAY_NAME)", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")

        let editItem = NSMenuItem()
        main.addItem(editItem)
        let editMenu = NSMenu(title: "编辑")
        editItem.submenu = editMenu
        editMenu.addItem(withTitle: "撤销", action: #selector(UndoManager.undo), keyEquivalent: "z")
        editMenu.addItem(withTitle: "重做", action: #selector(UndoManager.redo), keyEquivalent: "Z")
        editMenu.addItem(NSMenuItem.separator())
        editMenu.addItem(withTitle: "剪切", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        editMenu.addItem(withTitle: "复制", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        editMenu.addItem(withTitle: "粘贴", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        editMenu.addItem(withTitle: "全选", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        NSApp.mainMenu = main
    }

    @objc func showAbout() {
        NSApp.orderFrontStandardAboutPanel(options: [.applicationName: PRODUCT_DISPLAY_NAME])
    }

    // 目录核查和设置合并由独立标准库脚本执行，后端启动失败时仍可恢复。
    func directoryHelper(_ arguments: [String]) throws -> [String: Any] {
        let process = Process(), output = Pipe()
        process.executableURL = URL(fileURLWithPath: PY)
        process.arguments = ["-I", "-B", PROJECT_DIR + "/pic_selecter/data_directory.py"] + arguments
        process.currentDirectoryURL = RESOURCES
        process.standardOutput = output
        process.standardError = FileHandle.nullDevice
        try process.run()
        let deadline = DispatchWorkItem { if process.isRunning { process.terminate() } }
        DispatchQueue.global().asyncAfter(deadline: .now() + 20, execute: deadline)
        let data = output.fileHandleForReading.readDataToEndOfFile()
        process.waitUntilExit()
        deadline.cancel()
        let report = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] ?? [:]
        guard process.terminationStatus == 0, report["error"] == nil else {
            throw NSError(domain: "DataDirectory", code: 1, userInfo: [NSLocalizedDescriptionKey: report["error"] as? String ?? "目录检查超时或运行组件不可用，原目录仍保留。"])
        }
        return report
    }

    func directoryRequest(_ path: String, body: [String: Any] = [:]) throws -> [String: Any] {
        var request = URLRequest(url: URL(string: BASE + path)!)
        request.httpMethod = "POST"
        request.timeoutInterval = 30
        request.setValue(BASE, forHTTPHeaderField: "Origin")
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONSerialization.data(withJSONObject: body)
        let semaphore = DispatchSemaphore(value: 0)
        var result: [String: Any] = [:]
        var failure: Error?
        let task = probeSession.dataTask(with: request) { data, response, error in
            if let data = data { result = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] ?? [:] }
            failure = error
            if (response as? HTTPURLResponse)?.statusCode != 200 {
                failure = NSError(domain: "DataDirectory", code: 2, userInfo: [NSLocalizedDescriptionKey: result["error"] as? String ?? "目录切换准备失败，请稍后重试。"])
            }
            semaphore.signal()
        }
        task.resume()
        if semaphore.wait(timeout: .now() + 32) == .timedOut {
            task.cancel()
            throw NSError(domain: "DataDirectory", code: 3, userInfo: [NSLocalizedDescriptionKey: "等待保存断点超时，原目录仍保留，请稍后重试。"])
        }
        if let failure = failure { throw failure }
        return result
    }

    @objc func relocateDataDirectory() {
        guard !relocating else { return }
        relocating = true
        let panel = NSOpenPanel()
        panel.title = "重新定位数据目录"
        panel.message = "可以选 lumesift/、旧项目目录，或明确选择其中的 var/。不会移动或修改原照片。"
        panel.canChooseFiles = false
        panel.canChooseDirectories = true
        panel.allowsMultipleSelection = false
        panel.beginSheetModal(for: window) { response in
            guard response == .OK, let selected = panel.url else { self.relocating = false; return }
            let current = DATA_DIR
            DispatchQueue.global(qos: .userInitiated).async {
                do {
                    let report = try self.directoryHelper(["--current", current, "--target", selected.path])
                    DispatchQueue.main.async { self.confirmDirectory(report, current: current) }
                } catch {
                    DispatchQueue.main.async { self.relocating = false; self.alert(error.localizedDescription) }
                }
            }
        }
    }

    func confirmDirectory(_ report: [String: Any], current: String) {
        guard let target = report["path"] as? String else { relocating = false; return }
        if report["same_directory"] as? Bool == true { relocating = false; alert("所选目录就是当前数据目录，无须切换。"); return }
        let changes = report["changes"] as? [String] ?? []
        let conflicts = report["conflicts"] as? [String] ?? []
        let confirmation = NSAlert()
        confirmation.messageText = "使用这个数据目录？"
        confirmation.informativeText = "\(target)\n" + (changes.isEmpty ? "识别到 1 个任务库 · \(report["tasks"] ?? 0) 个任务" : "识别到 1 个任务库 · \(report["tasks"] ?? 0) 个任务 · 有设置差异（\(changes.count) 项）") + "\n当前目录的 \(report["current_tasks"] ?? 0) 个任务仍保留在原处。\n\n确认后会先保存断点并暂停分析，备份设置再切换。旧任务仍留在原位置。" + (conflicts.isEmpty ? "" : "\n同名差异：" + conflicts.joined(separator: "、")) + "\n启动失败自动恢复原位置。"
        confirmation.addButton(withTitle: "使用此目录")
        confirmation.addButton(withTitle: "取消")
        let merge = NSButton(checkboxWithTitle: "合并当前 API 和界面设置（同名设置以当前为准）", target: nil, action: nil)
        merge.state = .on
        merge.frame = NSRect(x: 0, y: 0, width: 430, height: 26)
        if !changes.isEmpty { confirmation.accessoryView = merge }
        guard confirmation.runModal() == .alertFirstButtonReturn else { relocating = false; return }
        let shouldMerge = merge.state == .on
        webView.loadHTMLString("<meta charset='utf-8'><body style='font:20px -apple-system;padding:60px'>正在保存断点并切换数据目录…</body>", baseURL: nil)
        DispatchQueue.global(qos: .userInitiated).async {
            guard self.startupLock.try() else {
                DispatchQueue.main.async { self.relocating = false; self.alert("应用正在连接，请稍后重新定位目录。"); self.showConnectionError() }
                return
            }
            defer { self.startupLock.unlock() }
            var token = "", backup = ""
            let previousBookmark = UserDefaults.standard.data(forKey: "DataDirectoryBookmark")
            do {
                if self.portUp() {
                    guard self.correctBackend(), let backend = self.backend, backend.isRunning else {
                        throw NSError(domain: "DataDirectory", code: 4, userInfo: [NSLocalizedDescriptionKey: "当前服务由其他窗口启动，请先关闭其他拾光窗口，再切换目录。"])
                    }
                    let result = try self.directoryRequest("/api/data_directory/prepare")
                    token = result["token"] as? String ?? ""
                    guard !token.isEmpty else { throw NSError(domain: "DataDirectory", code: 5) }
                    backend.terminate()
                    for _ in 0..<100 { if !backend.isRunning { break }; usleep(100_000) }
                    guard !backend.isRunning else { throw NSError(domain: "DataDirectory", code: 6, userInfo: [NSLocalizedDescriptionKey: "运行组件尚未结束，已保留原目录。"] ) }
                    self.backend = nil
                } else if let backend = self.backend, backend.isRunning {
                    throw NSError(domain: "DataDirectory", code: 7, userInfo: [NSLocalizedDescriptionKey: "运行组件仍在启动，请稍后重新定位目录。"])
                }
                let fresh = try self.directoryHelper(["--current", current, "--target", target])
                guard fresh["settings_fingerprint"] as? String == report["settings_fingerprint"] as? String,
                      fresh["tasks"] as? Int == report["tasks"] as? Int,
                      fresh["current_tasks"] as? Int == report["current_tasks"] as? Int else {
                    throw NSError(domain: "DataDirectory", code: 8, userInfo: [NSLocalizedDescriptionKey: "任务或设置已变化，请重新选择目录并确认。"])
                }
                var arguments = ["--current", current, "--target", target, "--apply", "--expected", fresh["fingerprint"] as? String ?? ""]
                if !shouldMerge { arguments.append("--no-merge") }
                let applied = try self.directoryHelper(arguments)
                backup = applied["backup"] as? String ?? ""
                DATA_DIR = target
                guard self.ensureBackend() else { throw NSError(domain: "DataDirectory", code: 9, userInfo: [NSLocalizedDescriptionKey: "新目录未能正常启动，正在恢复原目录。"] ) }
                let url = URL(fileURLWithPath: target)
                let bookmark = try url.bookmarkData(options: .minimalBookmark, includingResourceValuesForKeys: nil, relativeTo: nil)
                UserDefaults.standard.set(target, forKey: "DataDirectory")
                UserDefaults.standard.set(bookmark, forKey: "DataDirectoryBookmark")
                // 网页端据此提示一次「已切换数据目录，设置已备份。」（static/app.js bootstrap）；没有备份时只提示已切换。
                let switchedURL = URL(string: BASE + "/?switched=1&backup=" + (backup.isEmpty ? "0" : "1"))!
                DispatchQueue.main.async { self.relocating = false; self.webView.load(URLRequest(url: switchedURL)) }
            } catch {
                let message = error.localizedDescription
                if DATA_DIR != current {
                    if let backend = self.backend, backend.isRunning {
                        backend.terminate()
                        for _ in 0..<100 { if !backend.isRunning { break }; usleep(100_000) }
                        if backend.isRunning {
                            DATA_DIR = current
                            DispatchQueue.main.async { self.relocating = false; self.alert("新目录服务尚未结束；两边数据均保留，请关闭应用后重试。"); self.showConnectionError() }
                            return
                        }
                    }
                    self.backend = nil
                    DATA_DIR = current
                    if !backup.isEmpty {
                        do { _ = try self.directoryHelper(["--current", current, "--target", target, "--rollback", backup]) }
                        catch { self.alert("所选目录设置回滚未完成；备份仍保留在该目录的 directory_switch_backups 内，请勿删除。") }
                    }
                    UserDefaults.standard.set(current, forKey: "DataDirectory")
                    UserDefaults.standard.set(previousBookmark, forKey: "DataDirectoryBookmark")
                }
                if !token.isEmpty && self.portUp() && self.correctBackend() {
                    _ = try? self.directoryRequest("/api/data_directory/release", body: ["token": token])
                }
                let ready = self.ensureBackend()
                DispatchQueue.main.async {
                    self.relocating = false
                    if ready { self.webView.load(URLRequest(url: URL(string: BASE)!)) } else { self.showConnectionError() }
                    self.alert(message)
                }
            }
        }
    }

    // MARK: - 后端管理

    func portUp() -> Bool {
        var addr = sockaddr_in()
        addr.sin_family = sa_family_t(AF_INET)
        addr.sin_port = PORT.bigEndian
        addr.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
        addr.sin_addr.s_addr = inet_addr("127.0.0.1")
        let fd = socket(AF_INET, SOCK_STREAM, 0)
        guard fd >= 0 else { return false }
        defer { close(fd) }
        let res = withUnsafePointer(to: &addr) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                connect(fd, $0, socklen_t(MemoryLayout<sockaddr_in>.size))
            }
        }
        return res == 0
    }

    func ensureBackend() -> Bool {
        if portUp() {
            guard correctBackend() else {
                alert("\(PORT)端口的服务版本或数据目录不匹配，无法打开拾光。请先关闭该端口上的其他服务。")
                return false
            }
            return true
        }
        if let running = backend, running.isRunning {
            for _ in 0..<300 {
                if portUp() && correctBackend() { return true }
                if !running.isRunning { break }
                usleep(100_000)
            }
            if running.isRunning { return false }
        }
        let fm = FileManager.default
        guard fm.fileExists(atPath: PY) else {
            alert("应用运行组件缺失，请重新安装拾光。")
            return false
        }
        let p = Process()
        p.executableURL = URL(fileURLWithPath: PY)
        p.arguments = ["-u", PROJECT_DIR + "/app.py", "--port", String(PORT), "--no-browser"]
        p.currentDirectoryURL = URL(fileURLWithPath: PROJECT_DIR)
        var env = ProcessInfo.processInfo.environment
        loadEnvFile(DATA_DIR + "/backend.env", into: &env)
        env["PIC_SELECTER_RUNTIME"] = "auto"
        env["SHIGUANG_DATA_DIR"] = DATA_DIR
        env["PYTHONPYCACHEPREFIX"] = DATA_DIR + "/pycache"
        env["PYTHONNOUSERSITE"] = "1"
        env["MallocLargeCache"] = "0"
        env["PYTHONUNBUFFERED"] = "1"
        env.removeValue(forKey: "PYTHONPATH")
        env.removeValue(forKey: "PYTHONHOME")
        env.removeValue(forKey: "__PYVENV_LAUNCHER__")
        p.environment = env
        try? fm.createDirectory(atPath: DATA_DIR, withIntermediateDirectories: true)
        if !fm.fileExists(atPath: LOG) { fm.createFile(atPath: LOG, contents: nil) }
        if let fh = FileHandle(forWritingAtPath: LOG) {
            fh.seekToEndOfFile()
            let stamp = ISO8601DateFormatter().string(from: Date())
            fh.write(Data("\n[launcher \(stamp)] Starting Python backend\n".utf8))
            p.standardOutput = fh
            p.standardError = fh
        } else {
            p.standardOutput = FileHandle.nullDevice
            p.standardError = FileHandle.nullDevice
        }
        do {
            try p.run()
            backend = p
        } catch {
            alert("运行组件未能启动，请重新打开应用；如果持续出现，请重新安装。")
            return false
        }
        // 启动等待不阻塞主线程，系统首次目录授权窗口可正常呈现。
        for _ in 0..<300 {
            if portUp() && correctBackend() { return true }
            if p.isRunning == false {
                alert("运行组件意外退出，请重新打开应用。")
                return false
            }
            usleep(100_000)
        }
        if let fh = FileHandle(forWritingAtPath: LOG) {
            fh.seekToEndOfFile()
            fh.write(Data("\n[launcher] readiness probe: \(probeError)\n".utf8))
            try? fh.close()
        }
        alert("应用启动时间较长。如果系统请求目录访问权限，请允许后点击重新连接。")
        return false
    }

    lazy var probeSession: URLSession = {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.connectionProxyDictionary = [:]
        return URLSession(configuration: configuration)
    }()

    func correctBackend() -> Bool {
        let semaphore = DispatchSemaphore(value: 0)
        var matched = false
        var request = URLRequest(url: URL(string: BASE + "/api/version")!)
        request.timeoutInterval = 1
        probeSession.dataTask(with: request) { data, _, error in
            if let data = data,
               let json = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
               json["product"] as? String == "拾光2.3",
               json["data_root"] as? String == DATA_DIR { matched = true }
            if let error = error { self.probeError = error.localizedDescription }
            semaphore.signal()
        }.resume()
        _ = semaphore.wait(timeout: .now() + 2)
        return matched
    }

    // MARK: - backend.env

    /// 用户数据目录中的接口环境配置；运行路径由启动器固定。
    func loadEnvFile(_ path: String, into env: inout [String: String]) {
        guard let raw = try? String(contentsOfFile: path, encoding: .utf8) else { return }
        for line in raw.components(separatedBy: .newlines) {
            let l = line.trimmingCharacters(in: .whitespaces)
            if l.isEmpty || l.hasPrefix("#") { continue }
            guard let eq = l.firstIndex(of: "=") else { continue }
            let key = String(l[l.startIndex..<eq]).trimmingCharacters(in: .whitespaces)
            var value = String(l[l.index(after: eq)...]).trimmingCharacters(in: .whitespaces)
            if value.count >= 2,
               (value.hasPrefix("\"") && value.hasSuffix("\"")) ||
               (value.hasPrefix("'") && value.hasSuffix("'")) {
                value.removeFirst(); value.removeLast()
            }
            guard !key.isEmpty else { continue }
            env[key] = value
        }
    }

    func alert(_ text: String) {
        let show = {
            let a = NSAlert()
            a.messageText = PRODUCT_DISPLAY_NAME
            a.informativeText = text
            a.alertStyle = .warning
            a.runModal()
        }
        if Thread.isMainThread { show() }
        else { DispatchQueue.main.sync(execute: show) }
    }
}

extension AppDelegate: WKNavigationDelegate {
    func webView(_ webView: WKWebView, decidePolicyFor policy: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        // 站内链接照常加载；外链（如帮助文档）交给系统默认浏览器
        if let url = policy.request.url,
           url.scheme == "shiguang-data" {
            decisionHandler(.cancel)
            relocateDataDirectory()
            return
        }
        if let url = policy.request.url,
           url.scheme == "shiguang-retry" {
            decisionHandler(.cancel)
            showsReconnectResult = true
            connectBackend()
            return
        }
        if let url = policy.request.url,
           policy.navigationType == .linkActivated,
           url.host != "127.0.0.1" {
            NSWorkspace.shared.open(url)
            decisionHandler(.cancel)
            return
        }
        decisionHandler(.allow)
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        let failure = error as NSError
        guard failure.code != NSURLErrorCancelled else { return }
        let failedFile = (failure.userInfo[NSURLErrorFailingURLErrorKey] as? URL)?.isFileURL == true
        showConnectionError(allowBundledPage: !failedFile)
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        guard showsReconnectResult, webView.url?.host == "127.0.0.1", webView.url?.port == Int(PORT) else { return }
        showsReconnectResult = false
        webView.evaluateJavaScript("if (typeof toast === 'function') toast('已连接本地服务。')")
    }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(.regular)
app.run()
