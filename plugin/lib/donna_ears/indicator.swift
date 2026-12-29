// The on-screen microphone indicator: a small pill that floats above every
// window, on every Space, for exactly as long as the listener has the
// microphone open.
//
// The listener (indicator.py) starts this program and talks to it over a pipe:
//
//   stdin   "on\t<text>"          show the pill      -> answers "on"
//           "muted\t<text>"       show it, muted     -> answers "muted"
//           "off"                 hide it            -> answers "off"
//   EOF on stdin, or the parent process changing: exit.
//
// It starts hidden and can only be shown by its parent, so it never claims
// the microphone is open on its own; and it cannot outlive the listener,
// however the listener dies, because the pipe closes with it.

import AppKit
import Darwin

final class DragLabel: NSTextField {
    override var mouseDownCanMoveWindow: Bool { true }
}

final class Indicator: NSObject, NSWindowDelegate {
    private let panel: NSPanel
    private let dot = NSView()
    private let label = DragLabel(labelWithString: "")
    private let defaults = UserDefaults(suiteName: "donna.ears.indicator")
    private let height: CGFloat = 40
    private let dotSize: CGFloat = 14

    override init() {
        panel = NSPanel(
            contentRect: NSRect(x: 0, y: 0, width: 240, height: 40),
            styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        super.init()

        // Visible whatever the user is doing: above every other window, menus
        // and full-screen apps included, on every Space, and while another app
        // is active. isFloatingPanel sets the level itself, so the level is
        // set after it.
        panel.isFloatingPanel = true
        panel.level = .screenSaver
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .stationary, .ignoresCycle]
        panel.hidesOnDeactivate = false
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.hasShadow = false
        panel.animationBehavior = .none  // gone the moment the microphone closes, no fade
        panel.isMovableByWindowBackground = true
        panel.isReleasedWhenClosed = false
        panel.delegate = self

        // As see-through as it can be and still be read: a faint tint, no
        // blur, and only the dot at full strength.
        let background = NSView(frame: panel.contentLayoutRect)
        background.wantsLayer = true
        background.layer?.backgroundColor = NSColor.black.withAlphaComponent(0.22).cgColor
        background.layer?.cornerRadius = height / 2
        background.layer?.masksToBounds = true
        background.autoresizingMask = [.width, .height]
        panel.contentView = background

        dot.wantsLayer = true
        dot.layer?.backgroundColor = NSColor.systemRed.cgColor
        dot.layer?.cornerRadius = dotSize / 2
        dot.frame = NSRect(x: 14, y: (height - dotSize) / 2, width: dotSize, height: dotSize)
        background.addSubview(dot)

        label.font = .systemFont(ofSize: 17, weight: .medium)
        label.textColor = NSColor.white.withAlphaComponent(0.92)
        let outline = NSShadow()  // keeps white text legible over a light window
        outline.shadowColor = NSColor.black.withAlphaComponent(0.8)
        outline.shadowBlurRadius = 2
        outline.shadowOffset = .zero
        label.shadow = outline
        label.lineBreakMode = .byTruncatingTail
        background.addSubview(label)
    }

    func handle(_ line: String) {
        let parts = line.split(separator: "\t", maxSplits: 1, omittingEmptySubsequences: false)
        switch parts.first.map(String.init) ?? "" {
        case "on":
            show(text: parts.count > 1 ? String(parts[1]) : "Mic on", muted: false)
            answer("on")
        case "muted":
            show(text: parts.count > 1 ? String(parts[1]) : "Mic muted", muted: true)
            answer("muted")
        case "off":
            panel.orderOut(nil)
            dot.layer?.removeAllAnimations()
            answer("off")
        default:
            break
        }
    }

    // -----------------------------------------------------------------------
    /// Put the pill on screen, or change what it says.
    /// - Parameters:
    ///   - text: What it says.
    ///   - muted: A still, grey dot instead of a pulsing red one.
    private func show(text: String, muted: Bool) {
        label.stringValue = text
        dot.layer?.backgroundColor = (muted ? NSColor.systemGray : NSColor.systemRed).cgColor
        label.sizeToFit()
        let textWidth = min(label.frame.width, 460)
        label.frame = NSRect(
            x: 38, y: (height - label.frame.height) / 2, width: textWidth, height: label.frame.height
        )
        let size = NSSize(width: 38 + textWidth + 18, height: height)
        panel.setFrame(NSRect(origin: origin(for: size), size: size), display: true)
        panel.orderFrontRegardless()

        dot.layer?.removeAllAnimations()
        if !muted, !NSWorkspace.shared.accessibilityDisplayShouldReduceMotion {
            let pulse = CABasicAnimation(keyPath: "opacity")
            pulse.fromValue = 1.0
            pulse.toValue = 0.35
            pulse.duration = 0.9
            pulse.autoreverses = true
            pulse.repeatCount = .infinity
            dot.layer?.add(pulse, forKey: "pulse")
        }
    }

    /// Where the user last dragged it, if that is still on a screen; otherwise
    /// the top right corner of the main screen, under the menu bar.
    private func origin(for size: NSSize) -> NSPoint {
        if let saved = defaults?.string(forKey: "origin") {
            let point = NSPointFromString(saved)
            let frame = NSRect(origin: point, size: size)
            if NSScreen.screens.contains(where: { $0.visibleFrame.intersects(frame) }) {
                return point
            }
        }
        let visible = (NSScreen.main ?? NSScreen.screens.first)?.visibleFrame
            ?? NSRect(x: 0, y: 0, width: 1280, height: 800)
        return NSPoint(x: visible.maxX - size.width - 12, y: visible.maxY - size.height - 8)
    }

    func windowDidMove(_ notification: Notification) {
        guard panel.isVisible, NSEvent.pressedMouseButtons != 0 else { return }
        defaults?.set(NSStringFromPoint(panel.frame.origin), forKey: "origin")
    }

    private func answer(_ word: String) {
        FileHandle.standardOutput.write((word + "\n").data(using: .utf8)!)
    }
}

let parent = getppid()
if parent <= 1 { exit(0) }  // the listener was gone before we started

let app = NSApplication.shared
app.setActivationPolicy(.accessory)  // no Dock icon, never takes focus
let indicator = Indicator()

Thread.detachNewThread {
    while let line = readLine(strippingNewline: true) {
        DispatchQueue.main.async { indicator.handle(line) }
    }
    exit(0)  // the pipe closed: the listener is gone, and so is the microphone
}

Timer.scheduledTimer(withTimeInterval: 1.0, repeats: true) { _ in
    if getppid() != parent { exit(0) }
}

app.run()
