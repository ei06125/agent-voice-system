// The app that owns the microphone permission.
//
// macOS gives a permission to the app responsible for a process. Started by
// `open`, this app is responsible for itself and for its children, so the
// listeners it starts use its permission and no terminal needs one.
//
// Each session's `ears listen` connects to run/app.sock and sends one line of
// JSON. The app starts one listener for it, whose stdout is that connection.
// When the connection closes, the listener is stopped. When the listener ends,
// the app sends "\0exit <status>" and closes the connection. With nobody
// connected the app exits, unless the user opened it (Finder, Spotlight, Login
// Items): then it stays, with an item in the menu bar, until the user quits it.

// ≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡
// Dependencies
// ≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡

import AVFoundation
import AppKit
import Darwin
import ServiceManagement

// ≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡
// Configuration
// ≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡

let idleSeconds = Double(ProcessInfo.processInfo.environment["DONNA_APP_IDLE_S"] ?? "") ?? 60
let killAfterSeconds = 7.0  // the listener's own deadline is 5 s
let maximumRequest = 65536
let appName = "DraftEARs"

let environment = ProcessInfo.processInfo.environment
let home = environment["DONNA_HOME"] ?? NSHomeDirectory() + "/.donna"
let runDirectory = home + "/ears/run"
// Sessions and the installer open the app with DONNA_HOME set; a person does not.
let openedByUser = environment["DONNA_APP_STAY"].map { $0 == "1" } ?? (environment["DONNA_HOME"] == nil)
let socketPath = runDirectory + "/app.sock"

// ≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡
// Implementation
// ≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡

// ---------------------------------------------------------------------------
/// Append a line to app.log. Never pass anything that was said.
/// - Parameter message: The text to record.
func note(_ message: String) {
    let fd = open(home + "/ears/app.log", O_WRONLY | O_CREAT | O_APPEND | O_CLOEXEC, 0o600)
    guard fd >= 0 else { return }
    defer { close(fd) }
    let line = "\(ISO8601DateFormatter().string(from: Date())) \(getpid()) \(message)\n"
    _ = line.withCString { write(fd, $0, strlen($0)) }
}

/// One connected session and the listener that serves it.
final class Session {
    let fd: Int32
    var pid: pid_t = 0
    var closed = false
    private var buffer = Data()
    private var requested = false
    private var reader: DispatchSourceRead?
    private var watcher: DispatchSourceProcess?
    private let finished: (Session) -> Void

    // -----------------------------------------------------------------------
    /// - Parameters:
    ///   - fd: The accepted connection, owned by this object from here on.
    ///   - finished: Called once, when the connection and listener are gone.
    init(fd: Int32, finished: @escaping (Session) -> Void) {
        self.fd = fd
        self.finished = finished
        let reader = DispatchSource.makeReadSource(fileDescriptor: fd, queue: .main)
        reader.setEventHandler { [weak self] in self?.receive() }
        reader.setCancelHandler { Darwin.close(fd) }
        self.reader = reader
        reader.resume()
    }

    // -----------------------------------------------------------------------
    /// Read the request; after it, only the end of the connection matters.
    private func receive() {
        var chunk = [UInt8](repeating: 0, count: 4096)
        let count = recv(fd, &chunk, chunk.count, MSG_DONTWAIT)
        if count < 0 && (errno == EAGAIN || errno == EINTR) { return }
        guard count > 0 else {
            disconnect()
            return
        }
        guard !requested else { return }
        buffer.append(contentsOf: chunk[0..<count])
        guard let end = buffer.firstIndex(of: 10) else {
            if buffer.count > maximumRequest { disconnect() }
            return
        }
        requested = true
        let object = try? JSONSerialization.jsonObject(with: buffer[..<end])
        guard let variables = (object as? [String: Any])?["env"] as? [String: String] else {
            finish(status: 75, error: "the app did not understand the request")
            return
        }
        authorize(variables)
    }

    // -----------------------------------------------------------------------
    /// Start the listener once the app may use the microphone, asking if needed.
    /// - Parameter variables: The session's environment, as the client sent it.
    private func authorize(_ variables: [String: String]) {
        if !(variables["EARS_INPUT_FILE"] ?? "").isEmpty {
            start(variables)  // a recording stands in: no microphone, no permission
            return
        }
        switch AVCaptureDevice.authorizationStatus(for: .audio) {
        case .authorized:
            start(variables)
        case .notDetermined:
            send("[ears] waiting for the user to allow the microphone for \(appName)\n")
            requestMicrophone { [weak self] granted in
                guard let self, !self.closed else { return }
                // Not by asking for the status again: it may still be undetermined.
                if granted { self.start(variables) } else { self.refuse() }
            }
        default:
            refuse()
        }
    }

    // -----------------------------------------------------------------------
    /// Tell the client that the app has no permission to record.
    private func refuse() {
        finish(status: 75, error: "\(appName) may not use the microphone. Allow it in System "
            + "Settings > Privacy & Security > Microphone, then start a new session.")
    }

    // -----------------------------------------------------------------------
    /// Start the bundled listener in its own process group, writing to `fd`.
    /// - Parameter variables: The session's environment, filtered here.
    private func start(_ variables: [String: String]) {
        let allowed = ["CLAUDE_PID", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_SESSION_ATTENDED"]
        var child = variables.filter { allowed.contains($0.key) || $0.key.hasPrefix("EARS_") }
        for name in ["HOME", "USER", "LOGNAME", "TMPDIR", "SHELL"] {
            child[name] = environment[name]
        }
        child["PATH"] = "/opt/homebrew/bin:/usr/local/bin:\(NSHomeDirectory())/.local/bin:"
            + "/usr/bin:/bin:/usr/sbin:/sbin"
        child["LANG"] = "en_US.UTF-8"
        child["DONNA_HOME"] = home
        child["DONNA_APP_PID"] = String(getpid())
        child["PYTHONDONTWRITEBYTECODE"] = "1"  // the bundle is signed: add nothing to it

        var actions: posix_spawn_file_actions_t?
        posix_spawn_file_actions_init(&actions)
        defer { posix_spawn_file_actions_destroy(&actions) }
        posix_spawn_file_actions_addopen(&actions, 0, "/dev/null", O_RDONLY, 0)
        posix_spawn_file_actions_adddup2(&actions, fd, 1)
        posix_spawn_file_actions_addopen(&actions, 2, "/dev/null", O_WRONLY, 0)
        var attributes: posix_spawnattr_t?
        posix_spawnattr_init(&attributes)
        defer { posix_spawnattr_destroy(&attributes) }
        // The app ignores signals it handles through dispatch sources, and an
        // ignored signal is inherited: bash could then never trap it.
        var defaults = sigset_t()
        sigfillset(&defaults)
        var mask = sigset_t()
        sigemptyset(&mask)
        posix_spawnattr_setsigdefault(&attributes, &defaults)
        posix_spawnattr_setsigmask(&attributes, &mask)
        posix_spawnattr_setpgroup(&attributes, 0)
        posix_spawnattr_setflags(&attributes, Int16(
            POSIX_SPAWN_SETPGROUP | POSIX_SPAWN_SETSIGDEF | POSIX_SPAWN_SETSIGMASK
                | POSIX_SPAWN_CLOEXEC_DEFAULT))

        let launcher = Bundle.main.resourcePath! + "/plugin/bin/ears"
        var arguments: [UnsafeMutablePointer<CChar>?] = [strdup(launcher), strdup("listen"), nil]
        var variablesList: [UnsafeMutablePointer<CChar>?] = child.map { strdup("\($0)=\($1)") }
        variablesList.append(nil)
        defer { (arguments + variablesList).forEach { free($0) } }
        let result = posix_spawn(&pid, launcher, &actions, &attributes, &arguments, &variablesList)
        guard result == 0 else {
            pid = 0
            finish(status: 75, error: "the listener could not be started: \(String(cString: strerror(result)))")
            return
        }
        note("listener \(pid) started")
        let watcher = DispatchSource.makeProcessSource(identifier: pid, eventMask: .exit, queue: .main)
        watcher.setEventHandler { [weak self] in self?.reap() }
        self.watcher = watcher
        watcher.resume()
    }

    // -----------------------------------------------------------------------
    /// The listener ended: clear its process group, then report its status.
    private func reap() {
        guard pid > 0 else { return }
        // Before waitpid: until then the group's number cannot be reused.
        kill(-pid, SIGKILL)
        var status: Int32 = 0
        waitpid(pid, &status, 0)
        let code = status & 0x7f == 0 ? (status >> 8) & 0xff : 128 + (status & 0x7f)
        note("listener \(pid) ended with status \(code)")
        pid = 0
        watcher?.cancel()
        watcher = nil
        finish(status: code)
    }

    // -----------------------------------------------------------------------
    /// The session went away: stop its listener, by force if it lingers.
    func disconnect() {
        guard !closed else { return }
        closed = true
        reader?.cancel()
        reader = nil
        guard pid > 0 else {
            finished(self)
            return
        }
        let target = pid
        kill(-target, SIGTERM)
        DispatchQueue.main.asyncAfter(deadline: .now() + killAfterSeconds) {
            if self.pid == target { kill(-target, SIGKILL) }
        }
    }

    // -----------------------------------------------------------------------
    /// Tell the client how it ended and close the connection.
    /// - Parameters:
    ///   - status: The exit status for the client. 75 means "do not retry".
    ///   - error: A message for the model, when there is one.
    private func finish(status: Int32, error: String? = nil) {
        if !closed {
            if let error { send("[ears error] \(error)\n") }
            send("\0exit \(status)\n")
            closed = true
            reader?.cancel()
            reader = nil
        }
        finished(self)
    }

    // -----------------------------------------------------------------------
    /// Write text to the client without ever blocking the app.
    /// - Parameter text: One or more whole lines.
    private func send(_ text: String) {
        let bytes = Array(text.utf8)
        _ = Darwin.send(fd, bytes, bytes.count, MSG_DONTWAIT)
    }
}

var askingForMicrophone = false

// ---------------------------------------------------------------------------
/// Read one of the JSON files the listeners and commands share.
/// - Parameter path: The file.
/// - Returns: Its object, empty when it is missing or unreadable.
func readObject(_ path: String) -> [String: Any] {
    guard let data = FileManager.default.contents(atPath: path) else { return [:] }
    return (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] ?? [:]
}

// ---------------------------------------------------------------------------
/// Whether the user switched the microphone off, here or with `ears pause`.
/// - Returns: True while no listener may open it.
func microphoneIsOff() -> Bool {
    readObject(runDirectory + "/control.json")["paused"] as? Bool ?? false
}

// ---------------------------------------------------------------------------
/// The folder a process works in.
/// - Parameter pid: The process.
/// - Returns: The folder's name, or nil when it cannot be told.
func folderName(of pid: pid_t) -> String? {
    var info = proc_vnodepathinfo()
    let size = Int32(MemoryLayout<proc_vnodepathinfo>.size)
    guard proc_pidinfo(pid, PROC_PIDVNODEPATHINFO, 0, &info, size) == size else { return nil }
    let path = withUnsafeBytes(of: &info.pvi_cdir.vip_path) {
        String(decoding: $0.prefix { $0 != 0 }, as: UTF8.self)
    }
    return path.isEmpty ? nil : (path as NSString).lastPathComponent
}

/// A running listener, as its state file describes it.
struct ListenerState {
    let status: String
    let device: String
    let session: String
    let agentPid: pid_t
    let isMuted: Bool  // with the headphones: open, and what it hears is dropped
    let deviceOpen: Bool  // true from just before the device is opened until it is closed

    /// Whether it has the microphone open.
    var isListening: Bool { status == "listening" }

    /// Whether it holds the microphone, open or not. The others wait for it.
    var hasMicrophone: Bool { ["listening", "paused", "starting", "error"].contains(status) }

    /// The agent and session it hears for, such as "claude:41e17442 in EARs".
    /// Claude Code is the only agent that starts listeners.
    var owner: String {
        let name = "claude:" + session.prefix(8)
        return folderName(of: agentPid).map { "\(name) in \($0)" } ?? name
    }

    /// One line for the menu.
    var summary: String {
        switch status {
        case "listening" where isMuted: return "\(owner): muted, \(device)"
        case "listening": return "\(owner): listening on \(device)"
        case "paused": return "\(owner): has the microphone, off"
        case "starting": return "\(owner): starting"
        case "error": return "\(owner): has the microphone, not working"
        default: return "\(owner): waiting"
        }
    }
}

// ---------------------------------------------------------------------------
/// The listeners that are running, the one with the microphone first.
/// - Returns: Their states; empty when there are none.
func runningListeners() -> [ListenerState] {
    let names = (try? FileManager.default.contentsOfDirectory(atPath: runDirectory)) ?? []
    let states = names.sorted().compactMap { name -> ListenerState? in
        guard name.hasPrefix("listener-"), name.hasSuffix(".json") else { return nil }
        let state = readObject(runDirectory + "/" + name)
        guard let pid = state["pid"] as? Int32, kill(pid, 0) == 0 else { return nil }
        return ListenerState(
            status: state["status"] as? String ?? "",
            device: state["device"] as? String ?? "the microphone",
            session: state["session_id"] as? String ?? "?",
            agentPid: state["claude_pid"] as? Int32 ?? 0,
            isMuted: state["muted"] as? Bool ?? false,
            deviceOpen: state["device_open"] as? Bool ?? false)
    }
    return states.filter(\.hasMicrophone) + states.filter { !$0.hasMicrophone }
}

// ---------------------------------------------------------------------------
/// Show the system's microphone prompt.
/// - Parameter completion: Called on the main queue with the answer.
func requestMicrophone(_ completion: @escaping (Bool) -> Void) {
    askingForMicrophone = true
    NSApp.activate(ignoringOtherApps: true)
    AVCaptureDevice.requestAccess(for: .audio) { granted in
        DispatchQueue.main.async {
            askingForMicrophone = false
            note("microphone permission \(granted ? "granted" : "refused")")
            completion(granted)
        }
    }
}

/// Accepts sessions, and ends the app when there are none.
final class Host: NSObject, NSApplicationDelegate, NSMenuDelegate {
    private var sessions: [ObjectIdentifier: Session] = [:]
    private var listening: DispatchSourceRead?
    private var signals: [DispatchSourceSignal] = []
    private var idleSince = Date()
    private var served = false  // whether any session ever connected
    private var stays = false  // whether to run on with nobody connected
    private var statusItem: NSStatusItem?
    private var shownSymbol = ""
    private var switching = false  // a click on the switch is being carried out

    // -----------------------------------------------------------------------
    /// Take the lock, open the socket and start watching for idleness.
    /// - Parameter notification: Unused.
    func applicationDidFinishLaunching(_ notification: Notification) {
        for path in [home, home + "/ears", runDirectory] { mkdir(path, 0o700) }
        let lock = open(runDirectory + "/app.lock", O_RDWR | O_CREAT | O_CLOEXEC, 0o600)
        guard lock >= 0, flock(lock, LOCK_EX | LOCK_NB) == 0 else { exit(0) }  // already running
        for number in [SIGTERM, SIGINT, SIGHUP] {
            signal(number, SIG_IGN)
            let source = DispatchSource.makeSignalSource(signal: number, queue: .main)
            source.setEventHandler { NSApp.terminate(nil) }
            source.resume()
            signals.append(source)
        }
        signal(SIGPIPE, SIG_IGN)
        guard openSocket() else {
            note("cannot open the socket: \(String(cString: strerror(errno)))")
            exit(1)
        }
        ftruncate(lock, 0)
        _ = String(getpid()).withCString { write(lock, $0, strlen($0)) }  // for install.sh
        note("started")
        if openedByUser { stay() }
        // Opened by hand or by the installer, no session follows: ask now. A
        // session asks for itself, unless a recording stands in for the microphone.
        DispatchQueue.main.asyncAfter(deadline: .now() + 3) {
            if !self.served, environment["DONNA_APP_ASK"] != "0",
                AVCaptureDevice.authorizationStatus(for: .audio) == .notDetermined
            {
                requestMicrophone { _ in self.idleSince = Date() }
            }
        }
        Timer.scheduledTimer(withTimeInterval: 1, repeats: true) { _ in
            self.checkIdle()
            self.showState()
        }
    }

    // -----------------------------------------------------------------------
    /// Listen on run/app.sock, readable and writable by this user only.
    /// - Returns: False, with errno set, when that failed.
    private func openSocket() -> Bool {
        var address = sockaddr_un()
        address.sun_family = sa_family_t(AF_UNIX)
        let capacity = MemoryLayout.size(ofValue: address.sun_path)
        guard socketPath.utf8.count < capacity else {
            errno = ENAMETOOLONG
            return false
        }
        withUnsafeMutableBytes(of: &address.sun_path) { $0.copyBytes(from: socketPath.utf8) }
        let fd = socket(AF_UNIX, SOCK_STREAM, 0)
        guard fd >= 0 else { return false }
        unlink(socketPath)  // the lock is held, so nobody is serving it
        let previous = umask(0o177)
        let bound = withUnsafePointer(to: &address) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                Darwin.bind(fd, $0, socklen_t(MemoryLayout<sockaddr_un>.size))
            }
        }
        umask(previous)
        guard bound == 0, listen(fd, 16) == 0 else { return false }
        _ = fcntl(fd, F_SETFL, O_NONBLOCK)
        let source = DispatchSource.makeReadSource(fileDescriptor: fd, queue: .main)
        source.setEventHandler { [weak self] in self?.acceptSession(fd) }
        source.resume()
        listening = source
        return true
    }

    // -----------------------------------------------------------------------
    /// Accept one connection, from this user only.
    /// - Parameter listener: The listening socket.
    private func acceptSession(_ listener: Int32) {
        let fd = accept(listener, nil, nil)
        guard fd >= 0 else { return }
        var user: uid_t = 0
        var group: gid_t = 0
        guard getpeereid(fd, &user, &group) == 0, user == getuid() else {
            close(fd)
            return
        }
        served = true
        // Blocking: the listener writes to this same open file.
        _ = fcntl(fd, F_SETFL, 0)
        let session = Session(fd: fd) { [weak self] ended in
            self?.sessions[ObjectIdentifier(ended)] = nil
            self?.idleSince = Date()
        }
        sessions[ObjectIdentifier(session)] = session
    }

    // -----------------------------------------------------------------------
    /// Quit when nobody has been connected for a while.
    private func checkIdle() {
        guard sessions.isEmpty, !askingForMicrophone, !stays else {
            idleSince = Date()
            return
        }
        if Date().timeIntervalSince(idleSince) >= idleSeconds {
            note("idle: exiting")
            NSApp.terminate(nil)
        }
    }

    // -----------------------------------------------------------------------
    /// The user opened the app while it was already running: stay from now on.
    /// - Parameters:
    ///   - sender: Unused.
    ///   - hasVisibleWindows: Unused.
    /// - Returns: False: there is no window to open.
    func applicationShouldHandleReopen(
        _ sender: NSApplication, hasVisibleWindows: Bool
    ) -> Bool {
        stay()
        return false
    }

    // -----------------------------------------------------------------------
    /// Keep running with nobody connected, and show the menu bar item.
    private func stay() {
        stays = true
        guard statusItem == nil else { return }
        let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
        let menu = NSMenu()
        menu.autoenablesItems = false
        menu.delegate = self
        item.menu = menu
        statusItem = item
        shownSymbol = ""
        showState()
        note("staying: opened by the user")
    }

    // -----------------------------------------------------------------------
    /// Make the icon tell whether the microphone is off. It stays an ear until
    /// the microphone is really closed.
    private func showState() {
        guard let button = statusItem?.button else { return }
        let listeners = runningListeners()
        let open = listeners.first(where: \.isListening)
        let closed = open == nil && !listeners.contains(where: \.deviceOpen)
        let (symbol, state) =
            open?.isMuted == true ? ("mic.badge.xmark", "muted")
            : closed && microphoneIsOff() ? ("mic.slash", "off") : ("ear", "on")
        guard symbol != shownSymbol else { return }
        shownSymbol = symbol
        button.image = NSImage(
            systemSymbolName: symbol,
            accessibilityDescription: "\(appName), microphone \(state)")
    }

    // -----------------------------------------------------------------------
    /// Turn the microphone off, or on for whichever session holds it.
    @objc private func toggleMicrophone() {
        switchMicrophone(microphoneIsOff() ? "on" : "off")
    }

    // -----------------------------------------------------------------------
    /// Undo a mute made with the headphones.
    @objc private func unmute() {
        switchMicrophone("on")
    }

    // -----------------------------------------------------------------------
    /// Run the bundled `ears mic`.
    /// - Parameter state: "on" or "off".
    private func switchMicrophone(_ state: String) {
        guard !switching else { return }
        let command = Process()
        command.executableURL = URL(
            fileURLWithPath: Bundle.main.resourcePath! + "/plugin/bin/ears")
        command.arguments = ["mic", state]
        command.environment = [
            "HOME": NSHomeDirectory(), "DONNA_HOME": home, "LANG": "en_US.UTF-8",
            "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
            "PYTHONDONTWRITEBYTECODE": "1",
        ]
        command.standardInput = FileHandle.nullDevice
        command.standardOutput = FileHandle.nullDevice
        command.standardError = FileHandle.nullDevice
        command.terminationHandler = { ended in
            DispatchQueue.main.async { self.switched(state, ended.terminationStatus) }
        }
        switching = true
        do {
            try command.run()
        } catch {
            switched(state, -1)
        }
    }

    // -----------------------------------------------------------------------
    /// The switch was carried out, or was not: then the user must know.
    /// - Parameters:
    ///   - state: What was asked for, "on" or "off".
    ///   - status: The command's exit status.
    private func switched(_ state: String, _ status: Int32) {
        switching = false
        note("microphone \(state) from the menu: status \(status)")
        showState()
        guard status != 0 else { return }
        // Not from inside this main-queue block: the queue would deliver
        // nothing, the sessions' events included, until the alert is closed.
        perform(#selector(reportFailure(_:)), with: state, afterDelay: 0)
    }

    // -----------------------------------------------------------------------
    /// Say that the microphone could not be switched.
    /// - Parameter state: What was asked for, "on" or "off".
    @objc private func reportFailure(_ state: String) {
        let alert = NSAlert()
        alert.messageText = "The microphone could not be turned \(state)."
        alert.informativeText = state == "off"
            ? "It may still be listening. Quit the Claude Code sessions that use it to be sure."
            : "Run `ears status` in a Claude Code session to see why."
        NSApp.activate(ignoringOtherApps: true)
        alert.runModal()
    }

    // -----------------------------------------------------------------------
    /// Fill the menu each time it opens, so that it shows the current state.
    /// - Parameter menu: The menu bar item's menu.
    func menuNeedsUpdate(_ menu: NSMenu) {
        menu.removeAllItems()
        let count = sessions.count
        let summary = count == 0 ? "no sessions" : count == 1 ? "1 session" : "\(count) sessions"
        menu.addItem(withTitle: "\(appName): \(summary)", action: nil, keyEquivalent: "")
            .isEnabled = false
        let off = microphoneIsOff()
        let listeners = runningListeners()
        for listener in listeners {
            menu.addItem(withTitle: listener.summary, action: nil, keyEquivalent: "")
                .isEnabled = false
        }
        menu.addItem(.separator())
        if listeners.contains(where: { $0.isListening && $0.isMuted }) {
            let undo = menu.addItem(withTitle: "Unmute", action: #selector(unmute), keyEquivalent: "")
            undo.target = self
            undo.isEnabled = !switching
        }
        let microphone = menu.addItem(
            withTitle: off ? "Turn Microphone On" : "Turn Microphone Off",
            action: #selector(toggleMicrophone), keyEquivalent: "")
        microphone.target = self
        microphone.isEnabled = !switching
        menu.addItem(.separator())
        let login = menu.addItem(
            withTitle: "Open at Login", action: #selector(toggleLogin), keyEquivalent: "")
        login.target = self
        login.state = SMAppService.mainApp.status == .enabled ? .on : .off
        menu.addItem(.separator())
        menu.addItem(
            withTitle: "About \(appName)", action: #selector(showAbout), keyEquivalent: ""
        ).target = self
        // A connected session would open the app again at once.
        let quit = menu.addItem(
            withTitle: count == 0 ? "Quit \(appName)" : "Quit When Sessions End",
            action: #selector(leave), keyEquivalent: "")
        quit.target = self
    }

    // -----------------------------------------------------------------------
    /// Show the version, and the commit the app was built from.
    @objc private func showAbout() {
        let info = Bundle.main.infoDictionary ?? [:]
        NSApp.activate(ignoringOtherApps: true)
        NSApp.orderFrontStandardAboutPanel(options: [
            .applicationName: appName,
            .applicationVersion: info["CFBundleShortVersionString"] as? String ?? "",
            .version: info["DonnaCommit"] as? String ?? "",
        ])
    }

    // -----------------------------------------------------------------------
    /// Add the app to the user's Login Items, or take it out.
    @objc private func toggleLogin() {
        let service = SMAppService.mainApp
        do {
            if service.status == .enabled {
                try service.unregister()
            } else {
                try service.register()
            }
        } catch {
            note("cannot change the login item: \(error.localizedDescription)")
        }
        if service.status == .requiresApproval { SMAppService.openSystemSettingsLoginItems() }
    }

    // -----------------------------------------------------------------------
    /// Quit now, or as soon as the connected sessions have ended.
    @objc private func leave() {
        guard !sessions.isEmpty else {
            NSApp.terminate(nil)
            return
        }
        stays = false
        statusItem.map(NSStatusBar.system.removeStatusItem)
        statusItem = nil
    }

    // -----------------------------------------------------------------------
    /// Stop every listener before the app goes. It waits here instead of
    /// replying later: this may run inside a main-queue block, and until that
    /// returns the queue delivers nothing else, the listeners' ends included.
    /// - Parameter sender: Unused.
    /// - Returns: Always to terminate now.
    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        listening?.cancel()
        let running = sessions.values.map(\.pid).filter { $0 > 0 }
        for pid in running { kill(-pid, SIGTERM) }
        let deadline = Date().addingTimeInterval(killAfterSeconds)
        for pid in running {
            var information = siginfo_t()
            // WNOWAIT leaves the zombie, so the group's number stays taken.
            while Date() < deadline,
                waitid(P_PID, id_t(pid), &information, WEXITED | WNOWAIT | WNOHANG) == 0,
                information.si_pid != pid
            {
                usleep(20_000)
            }
            kill(-pid, SIGKILL)
        }
        return .terminateNow
    }

    // -----------------------------------------------------------------------
    /// - Parameter notification: Unused.
    func applicationWillTerminate(_ notification: Notification) {
        note("stopped")
    }
}

let application = NSApplication.shared
let host = Host()
application.delegate = host
application.setActivationPolicy(.accessory)
application.run()
