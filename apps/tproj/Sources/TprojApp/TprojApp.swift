import SwiftUI
import Foundation
import AppKit
import CoreMIDI
import CryptoKit
import UniformTypeIdentifiers
import Darwin
import TprojLogic

extension Notification.Name {
    static let flipSnapSide = Notification.Name("flipSnapSide")
}

// MARK: - tmux target constants

// Session name and dev-window target used across tmux/Process calls (S-D2).
// Values unchanged from the former inline string literals.
enum TmuxTargets {
    static let session = "tproj-workspace"
    static let devWindow = "tproj-workspace:dev"
}

// MARK: - Command execution (S-D2a)

// Real command runner backing the GUI. Executes `launchPath` directly via
// Process. It must NEVER route through `zsh -lc`: a login shell spawned from a
// GUI process without a controlling terminal hangs (project rule §3-9), so this
// runner only ever runs the given launchPath. Body relocated verbatim from the
// former AppViewModel.executeCommand; the only change is reading PATH through
// the injected resolvePATH closure instead of AppViewModel.resolvedPATH.
struct ProcessCommandRunner: CommandRunning, Sendable {
    // GUI apps don't inherit the user's shell PATH; supplies the resolved PATH.
    let resolvePATH: @Sendable () -> String

    func run(_ launchPath: String, _ args: [String], env extraEnvironment: [String: String]) -> CommandResult {
        var env = extraEnvironment; if env["PATH"] == nil { env["PATH"] = resolvePATH() }
        return BoundedCommandRunner().run(launchPath, args, env: env)
    }

    func runAsync(_ launchPath: String, _ args: [String], env: [String: String]) async -> CommandResult {
        await withCheckedContinuation { continuation in
            Thread.detachNewThread { continuation.resume(returning: run(launchPath, args, env: env)) }
        }
    }
}

// MARK: - Ghostty Window Tracker

private struct GhosttyWindowInfo {
    let frame: NSRect
    let windowNumber: Int
    let windowImmediatelyBelowNumber: Int?
}

private func currentGhosttyWindowInfo() -> GhosttyWindowInfo? {
    let options: CGWindowListOption = [.excludeDesktopElements, .optionOnScreenOnly]
    guard let list = CGWindowListCopyWindowInfo(options, kCGNullWindowID) as? [[String: Any]] else {
        return nil
    }
    // CG origin is top-left of PRIMARY display; use screens[0] (not .main which follows focus)
    guard let screenHeight = NSScreen.screens.first?.frame.height else { return nil }

    for (index, info) in list.enumerated() {
        guard let name = info[kCGWindowOwnerName as String] as? String,
              name == "Ghostty",
              let layer = info[kCGWindowLayer as String] as? Int,
              layer == 0,   // normal windows only (skip menu bar, popups)
              let number = info[kCGWindowNumber as String] as? Int,
              let bounds = info[kCGWindowBounds as String] as? [String: NSNumber],
              let x = bounds["X"],
              let y = bounds["Y"],
              let w = bounds["Width"],
              let h = bounds["Height"] else {
            continue
        }
        let cgX = CGFloat(truncating: x)
        let cgY = CGFloat(truncating: y)
        let cgW = CGFloat(truncating: w)
        let cgH = CGFloat(truncating: h)
        // CG coords (top-left origin) -> Cocoa coords (bottom-left origin)
        let cocoaY = screenHeight - cgY - cgH
        return GhosttyWindowInfo(
            frame: NSRect(x: cgX, y: cocoaY, width: cgW, height: cgH),
            windowNumber: number,
            windowImmediatelyBelowNumber: list.dropFirst(index + 1).first {
                ($0[kCGWindowLayer as String] as? Int) == 0
            }?[kCGWindowNumber as String] as? Int
        )
    }
    return nil
}

private func currentGhosttyFrame() -> NSRect? {
    currentGhosttyWindowInfo()?.frame
}

private struct PaneBackgroundGrid: Decodable, Equatable {
    var width: Int
    var height: Int

    enum CodingKeys: String, CodingKey {
        case width
        case height
    }

    init(width: Int = 0, height: Int = 0) {
        self.width = width
        self.height = height
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        width = try c.decodeIfPresent(Int.self, forKey: .width) ?? 0
        height = try c.decodeIfPresent(Int.self, forKey: .height) ?? 0
    }
}

private struct PaneBackgroundPadding: Decodable, Equatable {
    var x: Double
    var y: Double

    enum CodingKeys: String, CodingKey {
        case x
        case y
    }

    init(x: Double = 0, y: Double = 0) {
        self.x = x
        self.y = y
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        x = try c.decodeIfPresent(Double.self, forKey: .x) ?? 0
        y = try c.decodeIfPresent(Double.self, forKey: .y) ?? 0
    }
}

private struct PaneBackgroundPane: Identifiable, Decodable, Equatable {
    var paneID: String
    var role: String
    var left: Int
    var top: Int
    var width: Int
    var height: Int
    var imagePath: String
    var opacity: Double
    var isActive: Bool
    var isConversationMain: Bool

    var id: String { paneID }

    enum CodingKeys: String, CodingKey {
        case paneID = "pane_id"
        case role
        case left
        case top
        case width
        case height
        case imagePath = "image_path"
        case opacity
        case isActive = "active"
        case isConversationMain = "conversation_main"
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        paneID = try c.decodeIfPresent(String.self, forKey: .paneID) ?? ""
        role = try c.decodeIfPresent(String.self, forKey: .role) ?? ""
        left = try c.decodeIfPresent(Int.self, forKey: .left) ?? 0
        top = try c.decodeIfPresent(Int.self, forKey: .top) ?? 0
        width = try c.decodeIfPresent(Int.self, forKey: .width) ?? 0
        height = try c.decodeIfPresent(Int.self, forKey: .height) ?? 0
        imagePath = try c.decodeIfPresent(String.self, forKey: .imagePath) ?? ""
        opacity = try c.decodeIfPresent(Double.self, forKey: .opacity) ?? 0.24
        isActive = try c.decodeIfPresent(Bool.self, forKey: .isActive) ?? false
        isConversationMain = try c.decodeIfPresent(Bool.self, forKey: .isConversationMain) ?? false
    }
}

private enum RoleVisualPalette {
    static let conversationMainCC = Color(red: 0.52, green: 0.42, blue: 0.95)
    static let conversationMainCdx = Color(red: 0.16, green: 0.78, blue: 0.84)
    static let capacityCC = Color(red: 0.95, green: 0.67, blue: 0.55)
    static let paneMain = conversationMainCC
    // There is no separate sub colour. Hue was tried twice (amber, teal) and a lower
    // level once, and each made the sub portrait harder to read than the violet every
    // pane was always washed in. Both panes now get the identical wash and the frame
    // alone says which is which.
}

private struct PaneBackgroundManifest: Decodable, Equatable {
    var session: String
    var window: String
    var windowCells: PaneBackgroundGrid
    var clientCells: PaneBackgroundGrid?
    var windowPaddingPx: PaneBackgroundPadding?
    var panes: [PaneBackgroundPane]

    enum CodingKeys: String, CodingKey {
        case session
        case window
        case windowCells = "window_cells"
        case clientCells = "client_cells"
        case windowPaddingPx = "window_padding_px"
        case panes
    }

    init(
        session: String = "",
        window: String = "",
        windowCells: PaneBackgroundGrid = PaneBackgroundGrid(),
        clientCells: PaneBackgroundGrid? = nil,
        windowPaddingPx: PaneBackgroundPadding? = nil,
        panes: [PaneBackgroundPane] = []
    ) {
        self.session = session
        self.window = window
        self.windowCells = windowCells
        self.clientCells = clientCells
        self.windowPaddingPx = windowPaddingPx
        self.panes = panes
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        session = try c.decodeIfPresent(String.self, forKey: .session) ?? ""
        window = try c.decodeIfPresent(String.self, forKey: .window) ?? ""
        windowCells = try c.decodeIfPresent(PaneBackgroundGrid.self, forKey: .windowCells) ?? PaneBackgroundGrid()
        clientCells = try c.decodeIfPresent(PaneBackgroundGrid.self, forKey: .clientCells)
        windowPaddingPx = try c.decodeIfPresent(PaneBackgroundPadding.self, forKey: .windowPaddingPx)
        panes = try c.decodeIfPresent([PaneBackgroundPane].self, forKey: .panes) ?? []
    }
}

private struct PaneBackgroundUnderlayView: View {
    let manifest: PaneBackgroundManifest
    let images: [String: NSImage]
    private let imageBrightness = 0.025
    private let imageSaturation = 1.04
    private let imageContrast = 0.95
    private let textReadabilityScrim = 0.07
    private let edgeFadePx: CGFloat = 3
    private let activeTopLineHeight: CGFloat = 4
    private let conversationMainEdgeWidth: CGFloat = 5
    // Both washes are additive and lift the picture; neither darkens it. The additive
    // wash is what makes a pane's portrait readable at all through the terminal's
    // transparent quarter -- main was always washed and always visible, and it was
    // the sub pane's black overlay that crushed it. Cutting the wash back, or
    // removing it, takes that lift away and makes BOTH panes darker than before, so
    // main keeps its original level and sub is brought up near it.
    private var visibleUnderlayShare: Double {
        max(0.12, 1.0 - GhosttyTheme.current.backgroundOpacity)
    }
    private var conversationSubOpacity: Double {
        // The readable baseline every pane is entitled to. This wash is what makes a
        // portrait legible through the terminal's transparent quarter, so lowering it
        // for sub panes is just a quieter way of doing what the old black overlay did.
        min(0.55, 0.1375 / visibleUnderlayShare)
    }
    // A deliberate dim on sub panes. Raising main alone did not put it far enough
    // forward, and the violet wash difference alone did not read as main-vs-sub, so
    // brightness carries the distinction: still well under the 0.32 black that used
    // to crush the portrait, and applied over the wash rather than instead of it.
    private let conversationSubDim: Double = 0.20
    private var conversationMainOpacity: Double {
        // Main is raised ABOVE that baseline rather than sub being pushed below it.
        // Every earlier attempt separated the two by taking something away from sub,
        // and each one cost readability; adding to main costs nothing.
        min(0.88, 0.22 / visibleUnderlayShare)
    }


    private var edgeFadeMask: some View {
        VStack(spacing: 0) {
            LinearGradient(
                gradient: Gradient(colors: [.clear, .black]),
                startPoint: .top, endPoint: .bottom
            )
            .frame(height: edgeFadePx)
            Color.black
                .frame(maxHeight: .infinity)
            LinearGradient(
                gradient: Gradient(colors: [.black, .clear]),
                startPoint: .top, endPoint: .bottom
            )
            .frame(height: edgeFadePx)
        }
    }

    @ViewBuilder
    private func activeTopLine(isActive: Bool) -> some View {
        if isActive {
            VStack(spacing: 0) {
                LinearGradient(
                    gradient: Gradient(colors: [
                        Color(red: 0.3, green: 0.98, blue: 1.0).opacity(0.95),
                        Color(red: 0.3, green: 0.98, blue: 1.0).opacity(0.0)
                    ]),
                    startPoint: .top, endPoint: .bottom
                )
                .frame(height: activeTopLineHeight)
                .blendMode(.plusLighter)
                Spacer(minLength: 0)
            }
        } else {
            EmptyView()
        }
    }

    var body: some View {
        GeometryReader { geo in
            ZStack {
                Color.clear
                ForEach(manifest.panes) { pane in
                    let rect = paneRect(for: pane, in: geo.size)
                    ZStack {
                        if let image = images[pane.imagePath] {
                        Image(nsImage: image)
                            .resizable()
                            .aspectRatio(contentMode: .fill)
                            .brightness(imageBrightness)
                            .saturation(imageSaturation)
                            .contrast(imageContrast)
                            .overlay {
                                Color.black.opacity(textReadabilityScrim)
                            }
                            .opacity(pane.opacity)
                        }
                        RoleVisualPalette.paneMain
                            .opacity(pane.isConversationMain ? conversationMainOpacity : conversationSubOpacity)
                            .blendMode(.plusLighter)
                        if !pane.isConversationMain {
                            Color.black.opacity(conversationSubDim)
                        }
                        if pane.isConversationMain {
                            // Both side rails, and wider than the old single bar. The
                            // difference lives entirely off the picture: the frame is
                            // at the pane's edges, where nothing is being read.
                            // Top and bottom are left alone because edgeFadeMask
                            // fades those few pixels away.
                            HStack(spacing: 0) {
                                RoleVisualPalette.paneMain
                                    .opacity(0.9)
                                    .frame(width: conversationMainEdgeWidth)
                                    .blendMode(.plusLighter)
                                Spacer(minLength: 0)
                                RoleVisualPalette.paneMain
                                    .opacity(0.9)
                                    .frame(width: conversationMainEdgeWidth)
                                    .blendMode(.plusLighter)
                            }
                        }
                        activeTopLine(isActive: pane.isActive)
                            .opacity(pane.opacity)
                    }
                    .frame(width: rect.width, height: rect.height)
                    .clipped()
                    .mask(edgeFadeMask)
                    .position(x: rect.midX, y: rect.midY)
                }
            }
        }
        .background(Color.clear)
    }

    // macOS native titlebar 相当の chrome 高さ。動的に計算（hardcode 値に賭けない）。
    // Ghostty は `.titled + fullSizeContentView` で contentView 全体に描画するが、terminal grid は
    // titlebar 領域の下から開始する。underlay window は `.borderless` で contentView == frame 全体
    // なので、画像配置を titlebar 分だけ下にオフセットする必要がある。
    private static let titlebarChromeHeight: CGFloat = {
        let contentRect = CGRect(x: 0, y: 0, width: 100, height: 100)
        let frameRect = NSWindow.frameRect(forContentRect: contentRect, styleMask: [.titled])
        return frameRect.height - contentRect.height
    }()

    private func paneRect(for pane: PaneBackgroundPane, in size: CGSize) -> CGRect {
        // pane area 正規化: ペイン占有領域 (topMost..bottomMost / leftMost..rightMost) を
        // underlay contentView 全体から Ghostty chrome (titlebar) を引いた領域に引き伸ばす。
        let fallbackCols = manifest.clientCells?.width ?? manifest.windowCells.width
        let fallbackRows = manifest.clientCells?.height ?? manifest.windowCells.height
        let leftMost = CGFloat(manifest.panes.map { $0.left }.min() ?? 0)
        let topMost = CGFloat(manifest.panes.map { $0.top }.min() ?? 0)
        let rightMost = CGFloat(manifest.panes.map { $0.left + $0.width }.max() ?? fallbackCols)
        let bottomMost = CGFloat(manifest.panes.map { $0.top + $0.height }.max() ?? fallbackRows)
        let paneAreaCols = max(rightMost - leftMost, 1)
        let paneAreaRows = max(bottomMost - topMost, 1)

        let padX = CGFloat(manifest.windowPaddingPx?.x ?? 0)
        let padY = CGFloat(manifest.windowPaddingPx?.y ?? 0)
        let chromeTop = Self.titlebarChromeHeight
        let innerW = max(size.width - 2 * padX, 1)
        let innerH = max(size.height - chromeTop - 2 * padY, 1)

        let x = padX + (CGFloat(pane.left) - leftMost) / paneAreaCols * innerW
        let y = chromeTop + padY + (CGFloat(pane.top) - topMost) / paneAreaRows * innerH
        let width = CGFloat(max(pane.width, 1)) / paneAreaCols * innerW
        let height = CGFloat(max(pane.height, 1)) / paneAreaRows * innerH
        return CGRect(x: x, y: y, width: width, height: height)
    }
}

@MainActor
final class PaneBackgroundUnderlayController: ObservableObject {
    private let manifestPath = "/tmp/tproj-pane-bg/current.json"
    private let manifestCache = FileResourceCache<PaneBackgroundManifest> { path in
        guard let data = try? Data(contentsOf: URL(fileURLWithPath: path)) else { return nil }
        return try? JSONDecoder().decode(PaneBackgroundManifest.self, from: data)
    }
    private let imageCache = FileResourceCache<NSImage> { NSImage(contentsOfFile: $0) }
    private weak var hostWindow: NSWindow?
    private var underlayWindow: NSWindow?
    private var pollTimer: DispatchSourceTimer?
    private var appliedManifest: PaneBackgroundManifest?
    private var lastGhosttyWindowNumber: Int?
    private var manifestWatch: DispatchSourceFileSystemObject?
    private var manifestWatchDebounce: DispatchWorkItem?
    private let manifestWatchQueue = DispatchQueue(label: "tproj.pane-bg-manifest-watch")

    func attach(to window: NSWindow) {
        guard hostWindow !== window else { return }
        hostWindow = window
        startPolling()
        startWatchingManifest()
    }

    func detach() {
        stopWatchingManifest()
        stopPolling()
        hideUnderlay(clearContent: true)
        manifestCache.removeAll()
        hostWindow = nil
    }

    deinit {
        pollTimer?.cancel()
        manifestWatch?.cancel()
    }

    // The timer still runs: it is what follows the Ghostty window itself moving, which
    // writes no file. This watcher exists only so a pane resize does not have to wait
    // out a poll interval before the backgrounds follow it.
    private func startWatchingManifest() {
        guard manifestWatch == nil else { return }
        let directory = (manifestPath as NSString).deletingLastPathComponent
        let fd = open(directory, O_EVTONLY)
        guard fd >= 0 else { return }
        // The directory, not the file: the manifest is published by writing a
        // temporary copy and renaming it over the old one, so current.json's inode is
        // replaced on every update and a watch on the file itself would go deaf after
        // the first one.
        let source = DispatchSource.makeFileSystemObjectSource(
            fileDescriptor: fd,
            eventMask: [.write],
            queue: manifestWatchQueue
        )
        source.setEventHandler { [weak self] in
            guard let self else { return }
            self.manifestWatchDebounce?.cancel()
            let work = DispatchWorkItem {
                DispatchQueue.main.async {
                    MainActor.assumeIsolated { self.tick() }
                }
            }
            self.manifestWatchDebounce = work
            // Short enough to feel immediate, long enough that the two writes of one
            // publish coalesce into a single redraw.
            self.manifestWatchQueue.asyncAfter(deadline: .now() + 0.02, execute: work)
        }
        source.setCancelHandler { close(fd) }
        manifestWatch = source
        source.resume()
    }

    private func stopWatchingManifest() {
        manifestWatchDebounce?.cancel()
        manifestWatchDebounce = nil
        manifestWatch?.cancel()
        manifestWatch = nil
    }

    private func startPolling() {
        guard pollTimer == nil else { return }
        let timer = DispatchSource.makeTimerSource(queue: .main)
        timer.schedule(deadline: .now(), repeating: .milliseconds(250))
        timer.setEventHandler { [weak self] in
            MainActor.assumeIsolated {
                self?.tick()
            }
        }
        timer.resume()
        pollTimer = timer
    }

    private func stopPolling() {
        pollTimer?.cancel()
        pollTimer = nil
    }

    private func tick() {
        guard hostWindow != nil else {
            hideUnderlay(clearContent: true)
            return
        }

        guard GhosttyTheme.current.backgroundOpacity < 1.0 else {
            hideUnderlay(clearContent: true)
            return
        }

        // Observe removal even while Ghostty is absent, so an unused manifest
        // cannot leave its portraits retained by the hosting view indefinitely.
        guard let manifest = loadManifest(),
              manifest.windowCells.width > 0,
              manifest.windowCells.height > 0,
              !manifest.panes.isEmpty else {
            hideUnderlay(clearContent: true)
            return
        }

        guard let ghosttyInfo = currentGhosttyWindowInfo() else {
            hideUnderlay()
            return
        }

        // macOS fullscreen creates an isolated Space where underlay windows
        // cannot appear behind the fullscreen app. Hide gracefully.
        let isFullscreen = NSScreen.screens.contains { screen in
            abs(ghosttyInfo.frame.width - screen.frame.width) < 2 &&
            ghosttyInfo.frame.height >= screen.frame.height * 0.95
        }
        if isFullscreen {
            hideUnderlay()
            return
        }

        let imagePaths = Set(manifest.panes.map(\.imagePath).filter { !$0.isEmpty })
        let imagesChanged = imageCache.refresh(paths: imagePaths)
        let usablePanes = manifest.panes.filter {
            $0.isConversationMain || imageCache.containsFile(atPath: $0.imagePath)
        }
        guard !usablePanes.isEmpty else {
            hideUnderlay(clearContent: true)
            return
        }

        let filteredManifest = PaneBackgroundManifest(
            session: manifest.session,
            window: manifest.window,
            windowCells: manifest.windowCells,
            clientCells: manifest.clientCells,
            windowPaddingPx: manifest.windowPaddingPx,
            panes: usablePanes
        )

        let window = ensureUnderlayWindow()
        if window.frame != ghosttyInfo.frame {
            window.setFrame(ghosttyInfo.frame, display: true)
        }
        if appliedManifest != filteredManifest || imagesChanged {
            updateContent(of: window, manifest: filteredManifest)
            appliedManifest = filteredManifest
        }
        // App activation can change stacking without changing the tracked target.
        // Repair that relation, but leave an already adjacent underlay untouched.
        if !window.isVisible || lastGhosttyWindowNumber != ghosttyInfo.windowNumber ||
            ghosttyInfo.windowImmediatelyBelowNumber != window.windowNumber {
            window.order(.below, relativeTo: ghosttyInfo.windowNumber)
        }
        lastGhosttyWindowNumber = ghosttyInfo.windowNumber
    }

    private func loadManifest() -> PaneBackgroundManifest? {
        manifestCache.refresh(paths: [manifestPath])
        return manifestCache.value(atPath: manifestPath)
    }

    private func ensureUnderlayWindow() -> NSWindow {
        if let underlayWindow {
            return underlayWindow
        }

        let window = NSWindow(
            contentRect: .zero,
            styleMask: [.borderless],
            backing: .buffered,
            defer: false
        )
        window.isOpaque = false
        window.backgroundColor = .clear
        window.hasShadow = false
        window.ignoresMouseEvents = true
        window.level = .normal
        window.collectionBehavior = [.canJoinAllSpaces, .stationary, .ignoresCycle]
        underlayWindow = window
        return window
    }

    private func updateContent(of window: NSWindow, manifest: PaneBackgroundManifest) {
        let images = Dictionary(uniqueKeysWithValues: Set(manifest.panes.map(\.imagePath)).compactMap { path in
            imageCache.value(atPath: path).map { (path, $0) }
        })
        let view = PaneBackgroundUnderlayView(manifest: manifest, images: images)
        if let hosting = window.contentView as? NSHostingView<PaneBackgroundUnderlayView> {
            hosting.rootView = view
        } else {
            let hosting = NSHostingView(rootView: view)
            hosting.wantsLayer = true
            hosting.layer?.backgroundColor = NSColor.clear.cgColor
            window.contentView = hosting
        }
    }

    private func hideUnderlay(clearContent: Bool = false) {
        // A Space/fullscreen/visibility change does not invalidate image data.
        // Release both owners on removal or detach: the SwiftUI root also retains
        // NSImages, so clearing only the cache would not release unused portraits.
        if clearContent {
            imageCache.removeAll()
            appliedManifest = nil
            underlayWindow?.contentView = nil
        }
        lastGhosttyWindowNumber = nil
        if let underlayWindow, underlayWindow.isVisible {
            underlayWindow.orderOut(nil)
        }
    }
}

private enum SnapEdge {
    case right   // tproj is to the right of Ghostty
    case left    // tproj is to the left of Ghostty
}

// Proxy that preserves SwiftUI's window delegate while the tracker is attached.
// Resizing remains native even when snapped; the tracker re-anchors the window.
@MainActor
final class SnapResizeProxy: NSObject, NSWindowDelegate {
    weak var original: (any NSWindowDelegate)?
    weak var tracker: GhosttyWindowTracker?

    func windowWillResize(_ sender: NSWindow, to frameSize: NSSize) -> NSSize {
        original?.windowWillResize?(sender, to: frameSize) ?? frameSize
    }

    override func responds(to aSelector: Selector!) -> Bool {
        if super.responds(to: aSelector) { return true }
        return original?.responds(to: aSelector) ?? false
    }

    override func forwardingTarget(for aSelector: Selector!) -> Any? {
        if let orig = original, (orig as AnyObject).responds(to: aSelector) {
            return orig
        }
        return super.forwardingTarget(for: aSelector)
    }
}

@MainActor
final class GhosttyWindowTracker: ObservableObject {
    @Published var isSnapped = false
    @Published var isDragSuspended = false
    var suspendDriftDetection = false

    private var pollTimer: DispatchSourceTimer?
    private var pollingCadence = WindowFollowPollingCadence()
    private var pollingIntervalMilliseconds: Int?
    private weak var appWindow: NSWindow?
    private var resizeProxy: SnapResizeProxy?

    private let snapThreshold: CGFloat = 12
    private let snapYAlignThreshold: CGFloat = 100
    private let snapGap: CGFloat = 2
    private var snapEdge: SnapEdge = .right
    private var lastGhosttyFrame: CGRect?
    private var lastFollowerFrame: CGRect?
    // After detach, suppress re-snap for a short period
    private var detachCooldownUntil: Date?

    func attach(to window: NSWindow) {
        guard appWindow !== window else { return }
        detach()
        appWindow = window
        // Install delegate proxy to intercept resize while snapped
        let proxy = SnapResizeProxy()
        proxy.original = window.delegate
        proxy.tracker = self
        resizeProxy = proxy
        window.delegate = proxy
        startPolling()
    }

    func detach() {
        stopPolling()
        // Restore original delegate before releasing the proxy
        if let proxy = resizeProxy, let window = appWindow {
            window.delegate = proxy.original
        }
        resizeProxy = nil
        appWindow = nil
        isSnapped = false
        lastGhosttyFrame = nil
        lastFollowerFrame = nil
        detachCooldownUntil = nil
    }

    func flipSide() {
        guard let window = appWindow, let ghosttyFrame = findGhosttyFrame(), isSnapped else { return }
        snapEdge = (snapEdge == .right) ? .left : .right
        let target = anchoredOrigin(for: ghosttyFrame, windowSize: window.frame.size, preferredSide: snapEdge)
        window.setFrameOrigin(target.origin)
        snapEdge = target.side
        lastGhosttyFrame = ghosttyFrame
        lastFollowerFrame = window.frame
    }

    deinit {
        pollTimer?.cancel()
    }

    // MARK: Polling

    private func startPolling() {
        guard pollTimer == nil else { return }
        pollingCadence = WindowFollowPollingCadence()
        pollingIntervalMilliseconds = WindowFollowPollingCadence.idleMilliseconds
        let timer = DispatchSource.makeTimerSource(queue: .main)
        timer.schedule(deadline: .now(), repeating: .milliseconds(WindowFollowPollingCadence.idleMilliseconds),
                       leeway: .milliseconds(10))
        timer.setEventHandler { [weak self] in
            MainActor.assumeIsolated {
                self?.tick()
            }
        }
        timer.resume()
        pollTimer = timer
    }

    private func stopPolling() {
        pollTimer?.cancel()
        pollTimer = nil
        pollingIntervalMilliseconds = nil
    }

    private func updatePollingInterval(targetFrame: CGRect?, followerFrame: CGRect) {
        guard let timer = pollTimer else { return }
        let suspended = suspendDriftDetection || isDragSuspended
        // A button-state query does not require Accessibility permission. The
        // first idle observation of a drag starts fast follow, even before a
        // frame change has become visible to the WindowServer query.
        let dragging = targetFrame != nil && !suspended &&
            CGEventSource.buttonState(.combinedSessionState, button: .left) &&
            (NSApp.isActive || NSWorkspace.shared.frontmostApplication?.bundleIdentifier == "com.mitchellh.ghostty")
        let ms = pollingCadence.intervalMilliseconds(
            targetFrame: targetFrame,
            followerFrame: followerFrame,
            isSnapped: isSnapped,
            isDragging: dragging,
            isSuspended: suspended,
            now: ProcessInfo.processInfo.systemUptime
        )
        guard ms != pollingIntervalMilliseconds else { return }
        pollingIntervalMilliseconds = ms
        timer.schedule(deadline: .now() + .milliseconds(ms), repeating: .milliseconds(ms),
                       leeway: .milliseconds(ms == WindowFollowPollingCadence.movingMilliseconds ? 2 : 10))
    }

    private func visibleUnionFrame() -> CGRect? {
        let frames = NSScreen.screens.map { $0.visibleFrame }
        guard var union = frames.first else { return nil }
        for frame in frames.dropFirst() {
            union = union.union(frame)
        }
        return union
    }

    private func clampedOrigin(_ origin: CGPoint, windowSize: CGSize) -> CGPoint {
        guard let union = visibleUnionFrame() else { return origin }
        let maxX = max(union.minX, union.maxX - windowSize.width)
        let maxY = max(union.minY, union.maxY - windowSize.height)
        return CGPoint(
            x: min(max(origin.x, union.minX), maxX),
            y: min(max(origin.y, union.minY), maxY)
        )
    }

    private func nearlyEqual(_ lhs: CGPoint, _ rhs: CGPoint) -> Bool {
        abs(lhs.x - rhs.x) < 0.5 && abs(lhs.y - rhs.y) < 0.5
    }

    // MARK: Anchored origin (anchor-based direct calculation)

    private func anchoredOrigin(
        for ghosttyFrame: CGRect,
        windowSize: CGSize,
        preferredSide: SnapEdge?
    ) -> (origin: CGPoint, side: SnapEdge) {
        let candidateScreen = NSScreen.screens.first(where: { $0.frame.intersects(ghosttyFrame) })
            ?? NSScreen.main ?? NSScreen.screens.first
        let visibleFrame = candidateScreen?.visibleFrame

        let rightX = ghosttyFrame.maxX + snapGap
        let leftX = ghosttyFrame.minX - windowSize.width - snapGap
        let y = ghosttyFrame.maxY - windowSize.height  // always top-align

        let fitsRight = visibleFrame.map { rightX + windowSize.width <= $0.maxX - 0.5 } ?? true
        let fitsLeft = visibleFrame.map { leftX >= $0.minX + 0.5 } ?? true

        var side = preferredSide ?? (fitsRight ? .right : .left)
        if side == .right && !fitsRight && fitsLeft { side = .left }
        else if side == .left && !fitsLeft && fitsRight { side = .right }

        let x = (side == .right) ? rightX : leftX
        let clamped = clampedOrigin(CGPoint(x: x, y: y), windowSize: windowSize)
        return (CGPoint(x: round(clamped.x), y: round(clamped.y)), side)
    }

    // MARK: Main loop

    private func tick() {
        guard let window = appWindow else { return }
        var targetFrame: CGRect? = nil
        // Every exit must update cadence: initial absence, reappearance,
        // cooldown and suspended drags used to leave the previous rate stuck.
        defer {
            updatePollingInterval(targetFrame: targetFrame, followerFrame: window.frame)
            lastFollowerFrame = window.frame
        }
        guard window.isVisible, !window.isMiniaturized, !NSApp.isHidden else { return }
        let currentOrigin = window.frame.origin
        let guardedOrigin = clampedOrigin(currentOrigin, windowSize: window.frame.size)
        if !nearlyEqual(currentOrigin, guardedOrigin) {
            window.setFrameOrigin(guardedOrigin)
        }

        guard let ghosttyFrame = findGhosttyFrame() else {
            if isSnapped { isSnapped = false }
            lastGhosttyFrame = nil
            return
        }

        targetFrame = ghosttyFrame
        let currentFrame = window.frame
        let target = anchoredOrigin(
            for: ghosttyFrame,
            windowSize: currentFrame.size,
            preferredSide: snapEdge
        )


        if isSnapped {
            if suspendDriftDetection {
                lastGhosttyFrame = ghosttyFrame
                return
            }

            if isDragSuspended {
                let dragPB = NSPasteboard(name: .drag)
                if dragPB.types == nil || dragPB.types?.isEmpty == true {
                    isDragSuspended = false
                } else {
                    lastGhosttyFrame = ghosttyFrame
                    return
                }
            }

            // Sparse idle observations can see a whole resize/drag at once.
            // Distinguish target geometry changes from deliberate sidebar drift.
            let follow = SnappedWindowFollowDecision(
                targetFrame: ghosttyFrame,
                previousTargetFrame: lastGhosttyFrame,
                followerFrame: currentFrame,
                previousFollowerFrame: lastFollowerFrame,
                anchoredOrigin: target.origin,
                detachDistance: snapThreshold * 2,
                topAlignmentDistance: snapYAlignThreshold
            )
            if follow.shouldDetach {
                isSnapped = false
                detachCooldownUntil = Date().addingTimeInterval(0.4)
            } else {
                snapEdge = target.side
                let snapY = follow.shouldAlignTop
                    ? target.origin.y       // top-align
                    : currentOrigin.y       // keep current Y
                let followOrigin = CGPoint(x: target.origin.x, y: snapY)
                if !nearlyEqual(currentOrigin, followOrigin) {
                    window.setFrameOrigin(followOrigin)
                }
            }
        } else {
            // Cooldown after detach
            if let cooldownEnd = detachCooldownUntil {
                if Date() < cooldownEnd {
                    lastGhosttyFrame = ghosttyFrame
                    return
                }
                detachCooldownUntil = nil
            }

            checkAndSnap(appFrame: currentFrame, ghosttyFrame: ghosttyFrame)
        }

        lastGhosttyFrame = ghosttyFrame
    }

    // MARK: Snap logic

    private func checkAndSnap(appFrame: NSRect, ghosttyFrame: NSRect) {
        let leftToRight = abs(appFrame.minX - ghosttyFrame.maxX)
        let rightToLeft = abs(appFrame.maxX - ghosttyFrame.minX)
        let yOverlap = appFrame.maxY > ghosttyFrame.minY && appFrame.minY < ghosttyFrame.maxY

        guard yOverlap else { return }
        guard leftToRight <= snapThreshold || rightToLeft <= snapThreshold else { return }

        snapEdge = leftToRight <= rightToLeft ? .right : .left
        let snapTarget = anchoredOrigin(for: ghosttyFrame, windowSize: appFrame.size, preferredSide: snapEdge)
        let topGap = abs(appFrame.maxY - ghosttyFrame.maxY)
        let snapOrigin = (topGap <= snapYAlignThreshold)
            ? snapTarget.origin
            : CGPoint(x: snapTarget.origin.x, y: appFrame.origin.y)
        appWindow?.setFrameOrigin(snapOrigin)
        snapEdge = snapTarget.side
        isSnapped = true
    }

    // MARK: Snap state recalculation (called after collapse/expand animation)

    func updateSnapOffset() {
        guard let window = appWindow, let ghosttyFrame = findGhosttyFrame(), isSnapped else { return }
        // anchoredOrigin computes position directly; just update lastGhosttyFrame
        lastGhosttyFrame = ghosttyFrame
        // Re-snap to correct position after size change
        let target = anchoredOrigin(for: ghosttyFrame, windowSize: window.frame.size, preferredSide: snapEdge)
        let topGap = abs(window.frame.maxY - ghosttyFrame.maxY)
        let followOrigin = (topGap <= snapYAlignThreshold)
            ? target.origin
            : CGPoint(x: target.origin.x, y: window.frame.origin.y)
        window.setFrameOrigin(followOrigin)
        snapEdge = target.side
        lastFollowerFrame = window.frame
    }

    // MARK: Ghostty window discovery

    private func findGhosttyFrame() -> NSRect? {
        currentGhosttyFrame()
    }
}

// MARK: - Window Collapse Controller

@MainActor
final class WindowCollapseController: ObservableObject {
    @Published var isCollapsed = false
    private weak var window: NSWindow?
    private var normalWidth: CGFloat = 275
    private var normalOrigin: NSPoint = .zero
    static let collapsedWidth: CGFloat = 14

    func attach(to window: NSWindow) {
        self.window = window
        // Detect collapsed state restored by macOS
        if !isCollapsed && window.frame.width <= Self.collapsedWidth {
            isCollapsed = true
            window.isMovable = false
            window.isMovableByWindowBackground = false
            setTrafficLightsHidden(true)
        }
    }

    func toggle(ghosttyTracker: GhosttyWindowTracker) {
        if isCollapsed {
            expand(ghosttyTracker: ghosttyTracker)
        } else {
            collapse(ghosttyTracker: ghosttyTracker)
        }
    }

    private func shouldAnchorLeft(window: NSWindow) -> Bool {
        guard let ghostty = currentGhosttyFrame() else { return false }
        return abs(window.frame.minX - ghostty.maxX) < abs(window.frame.maxX - ghostty.minX)
    }

    private func setTrafficLightsHidden(_ hidden: Bool) {
        guard let window = window else { return }
        for buttonType: NSWindow.ButtonType in [.closeButton, .miniaturizeButton, .zoomButton] {
            window.standardWindowButton(buttonType)?.isHidden = hidden
        }
    }

    private func collapse(ghosttyTracker: GhosttyWindowTracker) {
        guard let window = window else { return }
        normalWidth = window.frame.width
        normalOrigin = window.frame.origin
        ghosttyTracker.suspendDriftDetection = true

        let targetWidth = Self.collapsedWidth
        window.minSize = NSSize(width: targetWidth, height: window.minSize.height)

        let ghostty = currentGhosttyFrame()
        let anchorLeft = shouldAnchorLeft(window: window)

        // X: stick to Ghostty's nearest edge
        let newX: CGFloat
        if let g = ghostty {
            newX = anchorLeft ? g.maxX : g.minX - targetWidth
        } else {
            newX = anchorLeft ? window.frame.origin.x : window.frame.maxX - targetWidth
        }
        // Y: align with Ghostty (top-align if similar height, keep current Y otherwise)
        let snapYAlignThreshold: CGFloat = 100
        let newY: CGFloat
        if let g = ghostty {
            let heightDiff = g.height - window.frame.height
            if heightDiff <= snapYAlignThreshold {
                newY = g.maxY - window.frame.height  // top-align
            } else {
                newY = window.frame.origin.y          // keep current Y
            }
        } else {
            newY = window.frame.origin.y
        }

        NSAnimationContext.runAnimationGroup({ ctx in
            ctx.duration = 0.2
            ctx.timingFunction = CAMediaTimingFunction(name: .easeInEaseOut)
            let newOrigin = NSPoint(x: newX, y: newY)
            let newFrame = NSRect(origin: newOrigin, size: NSSize(width: targetWidth, height: window.frame.height))
            window.animator().setFrame(newFrame, display: true)
        }, completionHandler: { [weak self] in
            DispatchQueue.main.async {
                ghosttyTracker.updateSnapOffset()
                ghosttyTracker.suspendDriftDetection = false
                self?.setTrafficLightsHidden(true)
                window.isMovable = false
                window.isMovableByWindowBackground = false
                self?.isCollapsed = true
            }
        })
    }

    private func expand(ghosttyTracker: GhosttyWindowTracker) {
        guard let window = window else { return }
        ghosttyTracker.suspendDriftDetection = true

        let targetWidth = normalWidth

        // Fallback: compute origin from Ghostty frame when normalOrigin was not saved
        if normalOrigin == .zero, let g = currentGhosttyFrame() {
            normalOrigin = NSPoint(x: g.minX - targetWidth, y: g.maxY - window.frame.height)
        }

        setTrafficLightsHidden(false)
        window.isMovable = true
        window.isMovableByWindowBackground = true

        NSAnimationContext.runAnimationGroup({ ctx in
            ctx.duration = 0.2
            ctx.timingFunction = CAMediaTimingFunction(name: .easeInEaseOut)
            let newFrame = NSRect(origin: normalOrigin, size: NSSize(width: targetWidth, height: window.frame.height))
            window.animator().setFrame(newFrame, display: true)
        }, completionHandler: { [weak self] in
            DispatchQueue.main.async {
                window.minSize = NSSize(width: 200, height: window.minSize.height)
                ghosttyTracker.updateSnapOffset()
                ghosttyTracker.suspendDriftDetection = false
                self?.isCollapsed = false
            }
        })
    }
}

@MainActor
final class WindowLevelController: ObservableObject {
    private weak var appWindow: NSWindow?
    private var activationObserver: NSObjectProtocol?
    private var lastAppliedLevel: NSWindow.Level?
    private var terminalDockExpanded = false

    private let ghosttyBundleID = "com.mitchellh.ghostty"

    init() {
        activationObserver = NSWorkspace.shared.notificationCenter.addObserver(
            forName: NSWorkspace.didActivateApplicationNotification,
            object: nil,
            queue: .main
        ) { [weak self] notification in
            let app = notification.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication
            Task { @MainActor [weak self] in
                self?.applyWindowLevel(frontmostApp: app)
            }
        }
    }

    deinit {
        if let activationObserver {
            NSWorkspace.shared.notificationCenter.removeObserver(activationObserver)
        }
    }

    func attach(to window: NSWindow) {
        if appWindow !== window {
            appWindow = window
            lastAppliedLevel = nil
        }
        applyWindowLevel(frontmostApp: NSWorkspace.shared.frontmostApplication)
    }

    func setTerminalDockExpanded(_ expanded: Bool) {
        terminalDockExpanded = expanded
        applyWindowLevel(frontmostApp: NSWorkspace.shared.frontmostApplication)
    }

    private func applyWindowLevel(frontmostApp: NSRunningApplication?) {
        guard let window = appWindow else { return }
        // Keep the sidebar above Ghostty when either app is active. Dropping its
        // level as soon as Tproj receives focus makes the two windows alternate
        // frontmost, flickering the pointer shape and interrupting input.
        let shouldFloat = !terminalDockExpanded && (
            frontmostApp?.bundleIdentifier == ghosttyBundleID ||
            frontmostApp?.processIdentifier == ProcessInfo.processInfo.processIdentifier
        )
        let desiredLevel: NSWindow.Level = shouldFloat ? .floating : .normal
        guard desiredLevel != lastAppliedLevel else { return }
        window.level = desiredLevel
        lastAppliedLevel = desiredLevel
    }
}

// MARK: - Data Models

struct WorkspaceProject: Identifiable {
    let id = UUID()
    var projectID: String = ""
    var path: String
    var type: String
    var host: String
    var alias: String
    var enabled: Bool
    var keepWarmHours: Int = 0
    var cdxKeepWarmHours: Int = 0
    var lastActiveAt: Int = 0
    var sourceOrder: Int = 0
    var localPath: String = ""
    var remotePath: String = ""

    var effectiveAlias: String {
        if !alias.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            return alias
        }
        let trimmed = path.trimmingCharacters(in: .whitespacesAndNewlines)
        if trimmed.isEmpty { return "(unnamed)" }
        return URL(fileURLWithPath: trimmed).lastPathComponent
    }

    var routingAlias: String {
        type == "remote" ? "\(effectiveAlias)@\(host)" : effectiveAlias
    }

    var projectName: String {
        let trimmed = path.trimmingCharacters(in: .whitespacesAndNewlines)
        if trimmed.isEmpty { return "(no-path)" }
        return URL(fileURLWithPath: trimmed).lastPathComponent
    }
}

/// The location-only portion of workspace configuration used to detect stale saves.
/// MRU and keep-warm changes intentionally do not participate in this snapshot.
struct WorkspaceProjectLocationSnapshot: Equatable {
    let entries: [[String]]

    static func from(_ projects: [WorkspaceProject]) -> WorkspaceProjectLocationSnapshot {
        let entries = projects.map { project in
            WorkspaceLocationGuard.record(projectID: project.projectID, path: project.path, type: project.type,
                                          host: project.host, localPath: project.localPath, remotePath: project.remotePath)
        }.compactMap { $0 }
        return WorkspaceProjectLocationSnapshot(entries: WorkspaceLocationGuard.canonical(entries))
    }
}

enum WorkspaceProjectOrder: String, CaseIterable, Identifiable {
    case recent
    case yaml
    case name

    var id: String { rawValue }

    var title: String {
        switch self {
        case .recent: return "Recent"
        case .yaml: return "YAML"
        case .name: return "A-Z"
        }
    }
}

final class WorkspaceYamlWatcher {
    private struct WatchEntry {
        let path: String
        let fileDescriptor: CInt
        let source: DispatchSourceFileSystemObject
    }

    private let paths: [String]
    private let queue = DispatchQueue(label: "tproj.workspace-yaml-watcher")
    private let onChange: () -> Void
    private var entries: [WatchEntry] = []
    private var debounceWork: DispatchWorkItem?

    init(paths: [String], onChange: @escaping () -> Void) {
        self.paths = paths
        self.onChange = onChange
    }

    func start() {
        queue.async { [weak self] in
            guard let self else { return }
            if !self.entries.isEmpty { return }
            self.installWatchers()
        }
    }

    func cancel() {
        queue.async { [weak self] in
            guard let self else { return }
            self.debounceWork?.cancel()
            self.debounceWork = nil
            for entry in self.entries {
                entry.source.cancel()
            }
            self.entries = []
        }
    }

    private func installWatchers() {
        for watchPath in paths {
            installWatcher(for: watchPath)
        }
    }

    private func installWatcher(for watchPath: String) {
        let url = URL(fileURLWithPath: watchPath)
        try? FileManager.default.createDirectory(
            at: url.deletingLastPathComponent(),
            withIntermediateDirectories: true
        )
        if !FileManager.default.fileExists(atPath: watchPath),
           url.lastPathComponent == ".tmux-state-sentinel" {
            FileManager.default.createFile(atPath: watchPath, contents: nil)
        }
        guard FileManager.default.fileExists(atPath: watchPath) else { return }

        var fd = open(watchPath, O_EVTONLY)
        if fd < 0 {
            fd = open(watchPath, O_RDONLY)
        }
        guard fd >= 0 else { return }

        let source = DispatchSource.makeFileSystemObjectSource(
            fileDescriptor: fd,
            eventMask: [.write, .delete, .rename],
            queue: queue
        )
        source.setEventHandler { [weak self] in
            guard let self else { return }
            let flags = source.data
            self.scheduleChange()
            if flags.contains(.delete) || flags.contains(.rename) {
                self.reinstallWatchers()
            }
        }
        source.setCancelHandler {
            close(fd)
        }
        entries.append(WatchEntry(path: watchPath, fileDescriptor: fd, source: source))
        source.resume()
    }

    private func reinstallWatchers() {
        for entry in entries {
            entry.source.cancel()
        }
        entries = []
        queue.asyncAfter(deadline: .now() + 0.1) { [weak self] in
            self?.installWatchers()
        }
    }

    private func scheduleChange() {
        debounceWork?.cancel()
        let work = DispatchWorkItem { [weak self] in
            self?.onChange()
        }
        debounceWork = work
        queue.asyncAfter(deadline: .now() + 0.3, execute: work)
    }
}

struct LiveColumn: Identifiable {
    let id = UUID()
    var column: Int
    var projectPath: String
    var hostLabel: String
    var width: Int
    var left: Int
    var claudePaneIDs: [String]
    var codexPaneIDs: [String]
    var agentPaneIDs: [String]
    var agentNames: [String]
    var yaziPaneID: String?
    var terminalPaneID: String?

    var primaryClaudePaneID: String? {
        claudePaneIDs.first
    }

    var primaryCodexPaneID: String? {
        codexPaneIDs.first
    }

    var hasCorePanes: Bool {
        !claudePaneIDs.isEmpty || !codexPaneIDs.isEmpty
    }

    var projectName: String {
        if projectPath.isEmpty { return "unknown" }
        return URL(fileURLWithPath: projectPath).lastPathComponent
    }
}


struct MonitorSystem: Codable {
    var totalMB: Int
    var usedMB: Int
    var freeMB: Int

    enum CodingKeys: String, CodingKey {
        case totalMB = "total_mb"
        case usedMB = "used_mb"
        case freeMB = "free_mb"
    }

    init(totalMB: Int = 0, usedMB: Int = 0, freeMB: Int = 0) {
        self.totalMB = totalMB
        self.usedMB = usedMB
        self.freeMB = freeMB
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        totalMB = try c.decodeIfPresent(Int.self, forKey: .totalMB) ?? 0
        usedMB = try c.decodeIfPresent(Int.self, forKey: .usedMB) ?? 0
        freeMB = try c.decodeIfPresent(Int.self, forKey: .freeMB) ?? 0
    }
}

struct MonitorCategory: Codable {
    var mb: Int
    var count: Int?

    init(mb: Int = 0, count: Int? = nil) {
        self.mb = mb
        self.count = count
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        mb = try c.decodeIfPresent(Int.self, forKey: .mb) ?? 0
        count = try c.decodeIfPresent(Int.self, forKey: .count)
    }
}

struct MonitorCCProcess: Codable {
    var pid: Int
    var rssMB: Int
    var cpu: Double
    var state: String
    var project: String

    enum CodingKeys: String, CodingKey {
        case pid
        case rssMB = "rss_mb"
        case cpu
        case state
        case project
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        pid = try c.decodeIfPresent(Int.self, forKey: .pid) ?? 0
        rssMB = try c.decodeIfPresent(Int.self, forKey: .rssMB) ?? 0
        cpu = try c.decodeIfPresent(Double.self, forKey: .cpu) ?? 0
        state = try c.decodeIfPresent(String.self, forKey: .state) ?? "unknown"
        project = try c.decodeIfPresent(String.self, forKey: .project) ?? ""
    }
}

struct MonitorPane: Identifiable, Codable {
    var session: String
    var window: String
    var paneID: String
    var paneIndex: Int
    var role: String
    var column: Int?
    var project: String
    var rssMB: Int
    var cpu: Double
    var bucketCMB: Int
    var bucketMMB: Int
    var bucketXMB: Int
    var bucketOMB: Int
    var state: String
    var agentType: String

    var id: String { paneID }

    enum CodingKeys: String, CodingKey {
        case session
        case window
        case paneID = "pane_id"
        case paneIndex = "pane_index"
        case role
        case column
        case project
        case rssMB = "rss_mb"
        case cpu
        case bucketCMB = "bucket_c_mb"
        case bucketMMB = "bucket_m_mb"
        case bucketXMB = "bucket_x_mb"
        case bucketOMB = "bucket_o_mb"
        case state
        case agentType = "agent_type"
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        session = try c.decodeIfPresent(String.self, forKey: .session) ?? ""
        window = try c.decodeIfPresent(String.self, forKey: .window) ?? ""
        paneID = try c.decodeIfPresent(String.self, forKey: .paneID) ?? ""
        paneIndex = try c.decodeIfPresent(Int.self, forKey: .paneIndex) ?? -1
        role = try c.decodeIfPresent(String.self, forKey: .role) ?? ""
        column = try c.decodeIfPresent(Int.self, forKey: .column)
        project = try c.decodeIfPresent(String.self, forKey: .project) ?? ""
        rssMB = try c.decodeIfPresent(Int.self, forKey: .rssMB) ?? 0
        cpu = try c.decodeIfPresent(Double.self, forKey: .cpu) ?? 0
        bucketCMB = try c.decodeIfPresent(Int.self, forKey: .bucketCMB) ?? 0
        bucketMMB = try c.decodeIfPresent(Int.self, forKey: .bucketMMB) ?? 0
        bucketXMB = try c.decodeIfPresent(Int.self, forKey: .bucketXMB) ?? 0
        bucketOMB = try c.decodeIfPresent(Int.self, forKey: .bucketOMB) ?? 0
        state = try c.decodeIfPresent(String.self, forKey: .state) ?? "unknown"
        agentType = try c.decodeIfPresent(String.self, forKey: .agentType) ?? "other"
    }
}

struct MonitorColumn: Identifiable, Codable {
    var column: Int
    var project: String
    var ccMB: Int
    var codexMB: Int
    var totalMB: Int
    var ccActive: Int
    var codexActive: Int

    var id: Int { column }

    enum CodingKeys: String, CodingKey {
        case column
        case project
        case ccMB = "cc_mb"
        case codexMB = "codex_mb"
        case totalMB = "total_mb"
        case ccActive = "cc_active"
        case codexActive = "codex_active"
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        column = try c.decodeIfPresent(Int.self, forKey: .column) ?? 0
        project = try c.decodeIfPresent(String.self, forKey: .project) ?? ""
        ccMB = try c.decodeIfPresent(Int.self, forKey: .ccMB) ?? 0
        codexMB = try c.decodeIfPresent(Int.self, forKey: .codexMB) ?? 0
        totalMB = try c.decodeIfPresent(Int.self, forKey: .totalMB) ?? 0
        ccActive = try c.decodeIfPresent(Int.self, forKey: .ccActive) ?? 0
        codexActive = try c.decodeIfPresent(Int.self, forKey: .codexActive) ?? 0
    }
}

struct MonitorCollector: Codable {
    var version: String
    var source: String
    var errors: [String]

    init(version: String = "", source: String = "", errors: [String] = []) {
        self.version = version
        self.source = source
        self.errors = errors
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        version = try c.decodeIfPresent(String.self, forKey: .version) ?? ""
        source = try c.decodeIfPresent(String.self, forKey: .source) ?? ""
        errors = try c.decodeIfPresent([String].self, forKey: .errors) ?? []
    }
}

struct MonitorStatus: Codable {
    var timestamp: String
    var system: MonitorSystem
    var categories: [String: MonitorCategory]
    var ccProcesses: [MonitorCCProcess]
    var guardState: String
    var panes: [MonitorPane]
    var columns: [MonitorColumn]
    var collector: MonitorCollector

    enum CodingKeys: String, CodingKey {
        case timestamp
        case system
        case categories
        case ccProcesses = "cc_processes"
        case guardState = "guard"
        case panes
        case columns
        case collector
    }

    init(
        timestamp: String = "",
        system: MonitorSystem = MonitorSystem(),
        categories: [String: MonitorCategory] = [:],
        ccProcesses: [MonitorCCProcess] = [],
        guardState: String = "unknown",
        panes: [MonitorPane] = [],
        columns: [MonitorColumn] = [],
        collector: MonitorCollector = MonitorCollector()
    ) {
        self.timestamp = timestamp
        self.system = system
        self.categories = categories
        self.ccProcesses = ccProcesses
        self.guardState = guardState
        self.panes = panes
        self.columns = columns
        self.collector = collector
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        timestamp = try c.decodeIfPresent(String.self, forKey: .timestamp) ?? ""
        system = try c.decodeIfPresent(MonitorSystem.self, forKey: .system) ?? MonitorSystem()
        categories = try c.decodeIfPresent([String: MonitorCategory].self, forKey: .categories) ?? [:]
        ccProcesses = try c.decodeIfPresent([MonitorCCProcess].self, forKey: .ccProcesses) ?? []
        guardState = try c.decodeIfPresent(String.self, forKey: .guardState) ?? "unknown"
        panes = try c.decodeIfPresent([MonitorPane].self, forKey: .panes) ?? []
        columns = try c.decodeIfPresent([MonitorColumn].self, forKey: .columns) ?? []
        collector = try c.decodeIfPresent(MonitorCollector.self, forKey: .collector) ?? MonitorCollector()
    }
}

private final class MIDIPaneActivator {
    var onStatus: ((String) -> Void)?
    var onLearnStateChanged: ((Bool) -> Void)?
    // Jog wheel (relative CC): +1 = focus next pane, -1 = focus previous pane.
    var onJogStep: ((Int) -> Void)?

    private var client = MIDIClientRef()
    private var inputPort = MIDIPortRef()
    private var connectedSources: [MIDIEndpointRef] = []
    private var isRunning = false
    private var learning = false {
        didSet { onLearnStateChanged?(learning) }
    }
    // Jog-learn state: count consecutive identical CCs while learning.
    private var learnJogChannel: Int?
    private var learnJogCC: Int?
    private var learnJogCount = 0

    // Jog wheel quantizer (relative-CC accumulation + rate limit). Its config is
    // refreshed from the live computed vars before each feed (see handleJog).
    private var jogQuantizer = JogQuantizer(ticksPerStep: 30, minStepInterval: 0.15)

    // Jog config (UserDefaults, standard suite). object(forKey:) != nil check so a
    // missing key falls back to the documented default rather than 0.
    private func intDefault(_ key: String, _ fallback: Int) -> Int {
        UserDefaults.standard.object(forKey: key) == nil ? fallback : UserDefaults.standard.integer(forKey: key)
    }
    private func doubleDefault(_ key: String, _ fallback: Double) -> Double {
        UserDefaults.standard.object(forKey: key) == nil ? fallback : UserDefaults.standard.double(forKey: key)
    }
    private var jogChannel: Int { intDefault("tproj.midi.jog.channel", 0) }
    private var jogCC: Int { intDefault("tproj.midi.jog.cc", 6) }
    private var jogTicksPerStep: Int { max(1, intDefault("tproj.midi.jog.ticksPerStep", 30)) }
    private var jogMinStepInterval: Double { doubleDefault("tproj.midi.jog.minStepInterval", 0.15) }

    var isLearning: Bool { learning }

    func start() {
        guard !isRunning else { return }

        var createdClient = MIDIClientRef()
        let clientStatus = MIDIClientCreateWithBlock("tproj-midi-client" as CFString, &createdClient) { [weak self] notification in
            guard notification.pointee.messageID == .msgSetupChanged else { return }
            self?.reconnectSources()
        }
        guard clientStatus == noErr else {
            onStatus?("MIDI init failed (client: \(clientStatus))")
            return
        }
        client = createdClient

        var createdPort = MIDIPortRef()
        let portStatus = MIDIInputPortCreateWithBlock(client, "tproj-midi-input" as CFString, &createdPort) { [weak self] packetList, _ in
            self?.handlePacketList(packetList)
        }
        guard portStatus == noErr else {
            onStatus?("MIDI init failed (port: \(portStatus))")
            MIDIClientDispose(client)
            client = 0
            return
        }
        inputPort = createdPort

        connectSources()
        isRunning = true
        if connectedSources.isEmpty {
            onStatus?("MIDI: no input source found")
        } else {
            onStatus?("MIDI connected (\(connectedSources.count) source)")
        }
    }

    func stop() {
        guard isRunning else { return }
        connectedSources.forEach { MIDIPortDisconnectSource(inputPort, $0) }
        connectedSources.removeAll()
        if inputPort != 0 {
            MIDIPortDispose(inputPort)
            inputPort = 0
        }
        if client != 0 {
            MIDIClientDispose(client)
            client = 0
        }
        learning = false
        isRunning = false
    }

    deinit {
        stop()
    }

    func toggleLearn() -> Bool {
        if learning {
            learning = false
            onStatus?("MIDI Learn canceled")
            return false
        }
        learning = true
        learnJogChannel = nil
        learnJogCC = nil
        learnJogCount = 0
        onStatus?("MIDI Learn: rotate the jog")
        return true
    }

    private func connectSources() {
        connectedSources.removeAll()
        let sourceCount = MIDIGetNumberOfSources()
        if sourceCount == 0 { return }

        var sourceNames: [String] = []
        for i in 0..<sourceCount {
            let source = MIDIGetSource(i)
            guard source != 0 else { continue }
            let name = displayName(for: source) ?? "(unknown)"
            sourceNames.append(name)
            let status = MIDIPortConnectSource(inputPort, source, nil)
            if status == noErr {
                connectedSources.append(source)
            }
        }
        onStatus?("MIDI sources: \(sourceNames.joined(separator: ", "))")
    }

    private func reconnectSources() {
        guard isRunning else { return }
        connectedSources.forEach { MIDIPortDisconnectSource(inputPort, $0) }
        connectedSources.removeAll()
        connectSources()
        if connectedSources.isEmpty {
            onStatus?("MIDI: device disconnected")
        } else {
            onStatus?("MIDI: reconnected (\(connectedSources.count) source)")
        }
    }

    private func handlePacketList(_ packetList: UnsafePointer<MIDIPacketList>) {
        let numPackets = Int(packetList.pointee.numPackets)
        guard numPackets > 0, numPackets < 256 else { return }

        // Get a stable pointer to the first packet inside the packet list
        let firstPktPtr = UnsafeRawPointer(packetList).advanced(
            by: MemoryLayout<UInt32>.size  // skip numPackets field
        ).assumingMemoryBound(to: MIDIPacket.self)

        var pktPtr = firstPktPtr
        for _ in 0..<numPackets {
            let statusByte = pktPtr.pointee.data.0
            let data1 = pktPtr.pointee.data.1
            let data2 = pktPtr.pointee.data.2
            handleMessage(status: statusByte, data1: data1, data2: data2)
            pktPtr = UnsafePointer(MIDIPacketNext(pktPtr))
        }
    }

    private func handleMessage(status: UInt8, data1: UInt8, data2: UInt8) {
        let nibble = status & 0xF0
        // Accept Note On and Control Change. Ignore zero-value (release/off) events.
        guard (nibble == 0x90 || nibble == 0xB0), data2 > 0 else { return }

        let channel = status & 0x0F

        // Jog wheel: relative CC on a dedicated channel/CC. Consume it for focus
        // stepping only when not learning; during learn the matching CC must fall
        // through so the jog can be re-learned.
        if !learning && nibble == 0xB0 && Int(channel) == jogChannel && Int(data1) == jogCC {
            handleJog(data2: data2)
            return
        }

        if learning {
            // Learn the jog wheel: rotation fires the same CC repeatedly, so require
            // the same (channel, data1) CC 8 times in a row before committing. Notes
            // (jog top-touch) and stray one-off knob CCs are thereby ignored.
            guard nibble == 0xB0 else { return }
            let ch = Int(channel)
            let cc = Int(data1)
            if ch == learnJogChannel && cc == learnJogCC {
                learnJogCount += 1
            } else {
                learnJogChannel = ch
                learnJogCC = cc
                learnJogCount = 1
            }
            guard learnJogCount >= 8 else { return }
            UserDefaults.standard.set(ch, forKey: "tproj.midi.jog.channel")
            UserDefaults.standard.set(cc, forKey: "tproj.midi.jog.cc")
            learning = false
            onStatus?("Jog learned: ch\(ch + 1) cc\(cc)")
            return
        }
    }

    private func handleJog(data2: UInt8) {
        // Refresh config from live defaults so a mid-session change is honored,
        // exactly as the former inline computed-var reads did.
        jogQuantizer.ticksPerStep = jogTicksPerStep
        jogQuantizer.minStepInterval = jogMinStepInterval
        if let direction = jogQuantizer.feed(data2: data2, now: Date()) {
            onJogStep?(direction)
        }
    }

    private func displayName(for endpoint: MIDIEndpointRef) -> String? {
        var name: Unmanaged<CFString>?
        let status = MIDIObjectGetStringProperty(endpoint, kMIDIPropertyDisplayName, &name)
        guard status == noErr, let retained = name?.takeRetainedValue() else {
            return nil
        }
        return retained as String
    }
}

@MainActor
final class AppViewModel: ObservableObject {
    @Published var workspaceProjects: [WorkspaceProject] = []
    private var loadedLocationSnapshot = WorkspaceProjectLocationSnapshot(entries: [])
    @Published private(set) var centralDirectoryAvailable = true
    private var centralDirectoryRevision: Int?
    @Published var remoteProjectStates: [String: String] = [:]
    @Published var remoteAgentStates: [String: String] = [:]
    @Published var closedRemoteViews: Set<String> = []
    @Published var remoteCacheStates: [String: String] = [:]
    @Published var remoteCCCacheHours: [String: Int] = [:]
    @Published var liveColumns: [LiveColumn] = []
    @Published var selectedAlias: String = ""
    @Published var statusText: String = "Ready"
    /// Topology gates remote polling/actions; standalone is the safe default.
    @Published private(set) var effectiveTopologyMode: String = "standalone"
    @Published var isBusy: Bool = false {
        didSet {
            if isBusy && !oldValue { busySince = Date() }
            if !isBusy, oldValue, let since = busySince {
                let held = Date().timeIntervalSince(since)
                if held > 1 { NSLog("[tproj busy] controls disabled for %.1fs", held) }
                busySince = nil
            }
        }
    }
    private var busySince: Date?
    @Published var isMIDILearning: Bool = false
    @Published var memoryStatus: MonitorStatus?
    @Published var memoryErrorText: String?
    @Published var memoryLastUpdatedAt: Date?
    @Published var pendingDropColumns: Set<Int> = []
    @Published var pendingSessionAction: SessionAction? = nil
    // Per-project role state (mode + which side leads), keyed by normalized
    // (tilde-expanded) project path. Absent key == collab with no lead. Derived by
    // `model-role-router mode --json`, which owns `<project>/.local/role-mode.json`.
    @Published var roleModeStatuses: [String: RoleModeStatus] = [:]
    private var roleQuerySchedule = RoleQuerySchedule()
    @Published var staleRoleModeKeys: Set<String> = []
    private var remoteCacheRefreshTokens: [String: UUID] = [:]
    @Published var weeklyPaceSnapshots: [String: WeeklyPaceSnapshot] = [:]
    @Published var ccSessionSnapshot: WeeklyPaceSnapshot?
    @Published var keepWarmSessionsByColumn: [Int: KeepWarmSession] = [:]
    @Published var keepWarmOutcomesByColumn: [Int: KeepWarmPokeOutcome] = [:]
    @Published var claudeCacheObservationsByColumn: [Int: ClaudeCacheObservation] = [:]
    @Published var codexCacheStatesByColumn: [Int: CodexPaneCacheState] = [:]
    @Published var codexPaneIDByColumn: [Int: String] = [:]
    @Published var codexPokeOutcomesByColumn: [Int: KeepWarmPokeOutcome] = [:]
    private var codexAutoPokeInFlight: Set<Int> = []

    struct KeepWarmPokeOutcome {
        let at: Date
        let result: String
    }

    enum SessionAction {
        case stop
        var title: String { "Stop Session" }
        var message: String { "All panes will be stopped." }
    }

    private let fileManager = FileManager.default
    // tmux verb wrapper over the shared runner (S-D2b). Bundles the TmuxTargets
    // constants so routed call sites read as verbs.
    private let tmux = TmuxService(runner: AppViewModel.processRunner,
                                   session: TmuxTargets.session,
                                   devWindow: TmuxTargets.devWindow)
    private let monitorStatusPath = "/tmp/tproj-monitor-status.json"
    private let layoutLogPath = "/tmp/tproj-layout-actions.log"
    private let weeklyPaceStatePath = "\(NSHomeDirectory())/.local/state/tproj/weekly-pace.json"
    private var memoryPollTask: Task<Void, Never>?
    private var roleModePollTask: Task<Void, Never>?
    private var weeklyPacePollTask: Task<Void, Never>?
    private var keepWarmPollTask: Task<Void, Never>?
    private var keepWarmAttemptedExpiryByTTY: [String: Date] = [:]
    private var keepWarmAPIFailure: String?
    private var workspaceWatcher: WorkspaceYamlWatcher?
    private var workspaceRefreshInFlight = false
    private var workspaceRefreshDirty = false

    private enum FableCacheKey {
        static let capturedAt = "weeklyPace.fable.capturedAt"
        static let resetsAt = "weeklyPace.fable.resetsAt"
        static let usedPercent = "weeklyPace.fable.usedPercent"
        static let windowMinutes = "weeklyPace.fable.windowMinutes"
    }

    init() {
        if let fable = Self.cachedFableSnapshot() {
            weeklyPaceSnapshots["fable"] = fable
        }
    }

    // MARK: - PATH & Dependency Resolution

    nonisolated private static let builtinExtraPaths: [String] = {
        let home = NSHomeDirectory()
        return [
            "\(home)/bin",
            "/opt/homebrew/bin",
            "/opt/homebrew/sbin",
            "/usr/local/bin",
            "/usr/local/sbin",
        ]
    }()

    nonisolated(unsafe) private static var resolvedPATH: String = buildPATH(extraPaths: [])

    // Shared process runner (S-D2a). Reads the current resolvedPATH at call
    // time, so PATH updates (buildPATH after project discovery) still apply.
    nonisolated static let processRunner = ProcessCommandRunner(resolvePATH: { AppViewModel.resolvedPATH })

    nonisolated private static func buildPATH(extraPaths: [String]) -> String {
        let all = builtinExtraPaths + extraPaths
        let existing = ProcessInfo.processInfo.environment["PATH"]
            ?? "/usr/bin:/bin:/usr/sbin:/sbin"
        let existingSet = Set(existing.split(separator: ":").map(String.init))
        let extras = all.filter { !existingSet.contains($0) }
        return (extras + [existing]).joined(separator: ":")
    }
    private var midiActivator: MIDIPaneActivator?
    private var startupRetryTask: Task<Void, Never>?
    private var layoutMutationInProgress = false
    private var dropTasks: [Int: Task<Void, Never>] = [:]

    struct StartupDiag {
        struct Dep {
            let name: String
            let hint: String
            let found: Bool
            let required: Bool
        }
        let deps: [Dep]
        let sessionExists: Bool
        let yamlExists: Bool
        var hasCriticalMissing: Bool { deps.contains { $0.required && !$0.found } }
    }

    @Published var startupDiag: StartupDiag?

    var workspacePath: String {
        let home = NSHomeDirectory()
        return "\(home)/.config/tproj/workspace.yaml"
    }

    private var tmuxStateSentinelPath: String {
        let home = NSHomeDirectory()
        return "\(home)/.config/tproj/.tmux-state-sentinel"
    }

    private var bundledRuntimeSeedName: String { "tproj-runtime-seed" }

    private var appSupportRootURL: URL {
        fileManager.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Application Support/tproj", isDirectory: true)
    }

    private var stagedRuntimeRootURL: URL {
        appSupportRootURL.appendingPathComponent("runtime/current", isDirectory: true)
    }

    private var stagedRuntimeHashURL: URL {
        stagedRuntimeRootURL.appendingPathComponent(".seed-sha256", isDirectory: false)
    }

    var canAddColumn: Bool {
        !selectedAlias.isEmpty && !isBusy
    }

    func isDropPending(_ column: Int) -> Bool {
        pendingDropColumns.contains(column)
    }

    func inactiveProjects(order: WorkspaceProjectOrder) -> [WorkspaceProject] {
        let livePaths = Set(liveColumns.map { $0.projectPath })
        let projects = workspaceProjects.filter { !livePaths.contains($0.path) }
        return projects.sorted { lhs, rhs in
            switch order {
            case .recent:
                if lhs.lastActiveAt != rhs.lastActiveAt {
                    return lhs.lastActiveAt > rhs.lastActiveAt
                }
                return lhs.effectiveAlias.localizedCaseInsensitiveCompare(rhs.effectiveAlias) == .orderedAscending
            case .yaml:
                return lhs.sourceOrder < rhs.sourceOrder
            case .name:
                let comparison = lhs.effectiveAlias.localizedCaseInsensitiveCompare(rhs.effectiveAlias)
                return comparison == .orderedSame ? lhs.sourceOrder < rhs.sourceOrder : comparison == .orderedAscending
            }
        }
    }

    private func recordProjectRecency(path: String, host: String?) {
        guard let index = workspaceProjects.firstIndex(where: { project in
            let projectHost = project.type == "remote" ? project.host : nil
            return projectHost == host && (project.path == path ||
                (project.type == "remote" && project.remotePath == path))
        }) else { return }
        let latest = workspaceProjects.map(\.lastActiveAt).max() ?? 0
        workspaceProjects[index].lastActiveAt = max(Int(Date().timeIntervalSince1970), latest + 1)
        if let error = persistWorkspaceProjects(workspaceProjects, createIfMissing: false, preserveEnabled: true) {
            statusText = "Recent order could not be saved: \(error)"
        }
    }

    var inactiveProjects: [WorkspaceProject] {
        inactiveProjects(order: .recent)
    }

    // MARK: - GUI Config & Dependency Check

    private func bundledRuntimeSeedURL() -> URL? {
        Bundle.main.url(forResource: bundledRuntimeSeedName, withExtension: "tar.gz")
    }

    private func runtimeSeedDigest(for url: URL) -> String? {
        guard let data = try? Data(contentsOf: url) else { return nil }
        let digest = SHA256.hash(data: data)
        return digest.map { String(format: "%02x", $0) }.joined()
    }

    private func stagedRuntimeScriptsMatch() -> Bool {
        guard let manifest = Bundle.main.url(forResource: "tproj-runtime-critical", withExtension: "json"),
              let data = try? Data(contentsOf: manifest),
              let hashes = try? JSONDecoder().decode([String: String].self, from: data), !hashes.isEmpty else { return false }
        for (name, expected) in hashes {
            guard let content = try? Data(contentsOf: stagedRuntimeRootURL.appendingPathComponent(name)),
                  SHA256.hash(data: content).map({ String(format: "%02x", $0) }).joined() == expected else { return false }
        }
        return true
    }

    private func ensureBundledRuntimeStaged(reportError: Bool) -> String? {
        guard let seedURL = bundledRuntimeSeedURL() else { return nil }
        guard let digest = runtimeSeedDigest(for: seedURL) else {
            if reportError {
                statusText = "Runtime seed digest failed"
            }
            return nil
        }

        let runtimeBin = stagedRuntimeRootURL.appendingPathComponent("bin/tproj", isDirectory: false)
        if fileManager.isExecutableFile(atPath: runtimeBin.path),
           let existingDigest = try? String(contentsOf: stagedRuntimeHashURL, encoding: .utf8)
                .trimmingCharacters(in: .whitespacesAndNewlines),
           existingDigest == digest, stagedRuntimeScriptsMatch() {
            return stagedRuntimeRootURL.path
        }

        let runtimeParent = appSupportRootURL.appendingPathComponent("runtime", isDirectory: true)
        let stageURL = runtimeParent.appendingPathComponent("stage-\(UUID().uuidString)", isDirectory: true)
        let nextURL = runtimeParent.appendingPathComponent("current.next-\(UUID().uuidString)", isDirectory: true)
        let backupURL = runtimeParent.appendingPathComponent("current.prev-\(UUID().uuidString)", isDirectory: true)

        do {
            try fileManager.createDirectory(at: runtimeParent, withIntermediateDirectories: true)
            if fileManager.fileExists(atPath: stageURL.path) {
                try fileManager.removeItem(at: stageURL)
            }
            try fileManager.createDirectory(at: stageURL, withIntermediateDirectories: true)

            let extractResult = runCommand("/usr/bin/env", ["tar", "-xzf", seedURL.path, "-C", stageURL.path])
            guard extractResult.exitCode == 0 else {
                if reportError {
                    statusText = "Runtime extract failed: \(trimmedError(extractResult))"
                }
                try? fileManager.removeItem(at: stageURL)
                return nil
            }

            let extractedRoot = stageURL.appendingPathComponent("tproj-runtime", isDirectory: true)
            guard fileManager.fileExists(atPath: extractedRoot.path) else {
                if reportError {
                    statusText = "Runtime extract missing payload"
                }
                try? fileManager.removeItem(at: stageURL)
                return nil
            }

            if fileManager.fileExists(atPath: nextURL.path) {
                try fileManager.removeItem(at: nextURL)
            }
            try fileManager.moveItem(at: extractedRoot, to: nextURL)
            try digest.write(to: nextURL.appendingPathComponent(".seed-sha256"), atomically: true, encoding: .utf8)

            if fileManager.fileExists(atPath: stagedRuntimeRootURL.path) {
                if fileManager.fileExists(atPath: backupURL.path) {
                    try fileManager.removeItem(at: backupURL)
                }
                try fileManager.moveItem(at: stagedRuntimeRootURL, to: backupURL)
            }

            try fileManager.moveItem(at: nextURL, to: stagedRuntimeRootURL)
            try? fileManager.removeItem(at: backupURL)
            try? fileManager.removeItem(at: stageURL)
            return stagedRuntimeRootURL.path
        } catch {
            try? fileManager.removeItem(at: stageURL)
            try? fileManager.removeItem(at: nextURL)
            if reportError {
                statusText = "Runtime stage failed: \(error.localizedDescription)"
            }
            return nil
        }
    }

    private func bundledRuntimeCommand(commandName: String) -> String? {
        guard bundledRuntimeSeedURL() != nil else { return nil }
        guard let runtimeRoot = ensureBundledRuntimeStaged(reportError: false) else { return nil }
        let candidate = URL(fileURLWithPath: runtimeRoot, isDirectory: true)
            .appendingPathComponent("bin/\(commandName)", isDirectory: false).path
        return fileManager.isExecutableFile(atPath: candidate) ? candidate : nil
    }

    private func resolveCommandPath(commandName: String) -> String? {
        if let bundled = bundledRuntimeCommand(commandName: commandName) {
            return bundled
        }
        if bundledRuntimeSeedURL() != nil {
            return nil
        }
        if let repoCommand = locateInAncestorBin(commandName: commandName) {
            return repoCommand
        }
        let homeCommand = "\(NSHomeDirectory())/bin/\(commandName)"
        if fileManager.isExecutableFile(atPath: homeCommand) {
            return homeCommand
        }
        return nil
    }

    private func runtimeLaunchCommand(commandName: String, arguments: [String]) -> (launchPath: String, arguments: [String])? {
        guard let path = resolveCommandPath(commandName: commandName) else { return nil }
        return (path, arguments)
    }

    private func fallbackLaunchCommand(commandName: String, arguments: [String]) -> (launchPath: String, arguments: [String])? {
        guard bundledRuntimeSeedURL() == nil else { return nil }
        return ("/usr/bin/env", [commandName] + arguments)
    }

    private func loadGUIConfig() {
        // Try reading gui.extra_paths from workspace.yaml using yq on builtin PATH
        let result = runCommand("/usr/bin/env", ["yq", "-r",
            ".gui.extra_paths[]? // empty", workspacePath])
        if result.exitCode == 0 {
            let paths = result.stdout
                .split(separator: "\n", omittingEmptySubsequences: true)
                .map(String.init)
                .filter { !$0.isEmpty }
            if !paths.isEmpty {
                Self.resolvedPATH = Self.buildPATH(extraPaths: paths)
            }
        }
    }

    private func checkDependencies() -> StartupDiag {
        // Load custom dependencies from workspace.yaml, or use builtin defaults
        var depDefs: [(name: String, required: Bool, hint: String)] = []

        let depResult = runCommand("/usr/bin/env", ["yq", "-r",
            ".gui.dependencies[]? | [.name, (.required // true | tostring), (.hint // \"\")] | @tsv",
            workspacePath])
        if depResult.exitCode == 0 && !depResult.stdout.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            for line in depResult.stdout.split(separator: "\n", omittingEmptySubsequences: true) {
                let parts = line.split(separator: "\t", omittingEmptySubsequences: false).map(String.init)
                if parts.count >= 3 {
                    depDefs.append((name: parts[0], required: parts[1].lowercased() == "true", hint: parts[2]))
                }
            }
        }

        // Builtin defaults if YAML had nothing
        if depDefs.isEmpty {
            depDefs = [
                (name: "tmux", required: true, hint: "brew install tmux"),
                (name: "yq", required: false, hint: "brew install yq"),
            ]
        }

        // Search PATH directories for each dependency
        let pathDirs = Self.resolvedPATH.split(separator: ":").map(String.init)
        var deps: [StartupDiag.Dep] = []
        for def in depDefs {
            let found = pathDirs.contains { dir in
                fileManager.isExecutableFile(atPath: "\(dir)/\(def.name)")
            }
            deps.append(StartupDiag.Dep(name: def.name, hint: def.hint, found: found, required: def.required))
        }

        // Check tmux session existence
        var sessionExists = false
        if deps.contains(where: { $0.name == "tmux" && $0.found }) {
            let sesResult = runCommand("/usr/bin/env", ["tmux", "has-session", "-t", TmuxTargets.session])
            sessionExists = sesResult.exitCode == 0
        }

        let yamlExists = fileManager.fileExists(atPath: workspacePath)

        return StartupDiag(deps: deps, sessionExists: sessionExists, yamlExists: yamlExists)
    }

    func onAppear() {
        Task {
            if bundledRuntimeSeedURL() != nil && ensureBundledRuntimeStaged(reportError: true) == nil {
                return
            }
            loadGUIConfig()
            let diag = checkDependencies()
            startupDiag = diag

            if diag.hasCriticalMissing {
                let missing = diag.deps.filter { $0.required && !$0.found }
                    .map { "\($0.name) (\($0.hint))" }
                    .joined(separator: ", ")
                statusText = "Missing: \(missing)"
                return
            }

            await refreshAll()
            await refreshTopologyMode()
            if effectiveTopologyMode != "standalone" {
                let hosts = Set(workspaceProjects.filter { $0.type == "remote" }.map(\.host))
                await withTaskGroup(of: Void.self) { group in
                    for host in hosts {
                        group.addTask {
                            await self.syncRemoteCatalog(host: host)
                            await self.refreshRemoteCache(host: host)
                        }
                    }
                }
                for project in workspaceProjects where project.type == "remote" {
                    Task { await refreshRemoteState(project) }
                }
            }
            await refreshMemoryStatus()
            startMemoryPolling()
            startRoleModePolling()
            startWeeklyPacePolling()
            startWorkspaceWatcher()
            startMIDIIfNeeded()

            if liveColumns.isEmpty {
                if !diag.sessionExists {
                    statusText = "Waiting for tproj session..."
                }
                startStartupRetry()
            }
        }
    }

    private func startStartupRetry() {
        startupRetryTask = Task {
            for attempt in 0..<10 {
                try? await Task.sleep(nanoseconds: 2_000_000_000)
                if Task.isCancelled { return }

                // Re-check dependencies every 3rd attempt (user may install mid-retry)
                if attempt % 3 == 2 {
                    loadGUIConfig()
                    let diag = checkDependencies()
                    startupDiag = diag
                    if diag.hasCriticalMissing {
                        let missing = diag.deps.filter { $0.required && !$0.found }
                            .map { "\($0.name) (\($0.hint))" }
                            .joined(separator: ", ")
                        statusText = "Missing: \(missing)"
                        continue
                    }
                }

                await refreshAll()
                if !liveColumns.isEmpty {
                    // Wait for column count to stabilize (max 3 additional retries)
                    var stableCount = 0
                    var lastCount = liveColumns.count
                    for _ in 0..<3 {
                        try? await Task.sleep(nanoseconds: 1_000_000_000)
                        if Task.isCancelled { return }
                        await refreshAll()
                        if liveColumns.count == lastCount {
                            stableCount += 1
                            if stableCount >= 2 { return }
                        } else {
                            lastCount = liveColumns.count
                            stableCount = 0
                        }
                    }
                    return
                }
            }
        }
    }

    private func startWorkspaceWatcher() {
        guard workspaceWatcher == nil else { return }
        let watcher = WorkspaceYamlWatcher(paths: [workspacePath, tmuxStateSentinelPath]) { [weak self] in
            Task { @MainActor in self?.scheduleWorkspaceRefreshFromWatcher() }
        }
        workspaceWatcher = watcher
        watcher.start()
    }

    private func scheduleWorkspaceRefreshFromWatcher() {
        if workspaceRefreshInFlight { workspaceRefreshDirty = true; return }
        workspaceRefreshInFlight = true
        Task { @MainActor [weak self] in
            guard let self else { return }
            repeat {
                self.workspaceRefreshDirty = false
                await self.refreshWorkspaceStateFromWatcher()
            } while self.workspaceRefreshDirty
            self.workspaceRefreshInFlight = false
        }
    }

    private func refreshWorkspaceStateFromWatcher() async {
        await loadWorkspaceProjects()
        await refreshCentralDirectory()
        await loadLiveColumnsAsync()
        normalizeSelection()
        await loadRoleModes()
    }

    deinit {
        memoryPollTask?.cancel()
        roleModePollTask?.cancel()
        weeklyPacePollTask?.cancel()
        keepWarmPollTask?.cancel()
        workspaceWatcher?.cancel()
        midiActivator?.stop()
        startupRetryTask?.cancel()
    }

    func refreshAll() async {
        isBusy = true
        defer { isBusy = false }

        await loadWorkspaceProjects()
        await refreshCentralDirectory()
        await loadLiveColumnsAsync()
        startKeepWarmPolling()
        normalizeSelection()
        await loadRoleModes()
        await refreshWeeklyPaceSnapshots()
        statusText = "Reloaded: \(DateFormatter.localizedString(from: Date(), dateStyle: .none, timeStyle: .medium))"
    }

    /// Refresh canonical aliases once per workspace refresh; YAML remains layout storage only.
    private func refreshCentralDirectory() async {
        let config = NSHomeDirectory() + "/.config/tproj/msg-client.json"
        guard fileManager.fileExists(atPath: config) else { return }
        guard let configData = fileManager.contents(atPath: config),
              let configObject = try? JSONSerialization.jsonObject(with: configData) as? [String: Any],
              let localHostID = configObject["host_id"] as? String else {
            centralDirectoryAvailable = false
            statusText = "Unified messaging client config is invalid (host_id required)"
            return
        }
        var remoteHosts = configObject["remote_hosts"] as? [String: String] ?? [:]
        if let topologyData = fileManager.contents(atPath: NSHomeDirectory() + "/.config/tproj/topology.json"),
           let topology = try? JSONSerialization.jsonObject(with: topologyData) as? [String: Any],
           let topologyHosts = topology["hosts"] as? [[String: Any]] {
            for host in topologyHosts {
                if let alias = host["ssh_alias"] as? String, let id = host["id"] as? String { remoteHosts[alias] = id }
            }
        }
        let result = await runCommandAsync(NSHomeDirectory() + "/bin/tproj-msg-unified", ["directory", "--json"])
        guard result.exitCode == 0,
              let data = result.stdout.data(using: .utf8),
              let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let projects = object["projects"] as? [[String: Any]] else {
            centralDirectoryAvailable = false
            statusText = "Unified directory unavailable; routing aliases are not authoritative"
            return
        }
        let byID = Dictionary(uniqueKeysWithValues: projects.compactMap { p -> (String, [String: Any])? in
            guard let id = p["project_id"] as? String else { return nil }; return (id, p)
        })
        var unmatched = false
        workspaceProjects = workspaceProjects.map { project in
            var copy = project
            let canonicalHost = project.type == "remote" ? remoteHosts[project.host] : localHostID
            let canonicalPath = project.type == "remote" && !project.remotePath.isEmpty ? project.remotePath : project.path
            let canonical = byID[project.projectID] ?? projects.first(where: {
                ($0["path"] as? String) == canonicalPath && ($0["host_id"] as? String) == canonicalHost
            })
            if let canonical {
                if let id = canonical["project_id"] as? String { copy.projectID = id }
                if let alias = canonical["alias"] as? String { copy.alias = alias }
            } else if project.type != "remote" || effectiveTopologyMode != "standalone" { unmatched = true }
            return copy
        }
        centralDirectoryAvailable = true
        centralDirectoryRevision = object["revision"] as? Int
        if unmatched { statusText = "Unified directory has no registered project for one or more workspace entries" }
    }

    func syncUIAndRefreshAll() async {
        isBusy = true
        defer { isBusy = false }

        guard let launch = runtimeLaunchCommand(commandName: "tproj", arguments: ["--sync-ui"])
                ?? fallbackLaunchCommand(commandName: "tproj", arguments: ["--sync-ui"]) else {
            statusText = "UI sync unavailable"
            return
        }

        let result = await runCommandAsync(launch.launchPath, launch.arguments)

        await loadWorkspaceProjects()
        await loadLiveColumnsAsync()
        normalizeSelection()
        await loadRoleModes()

        if result.exitCode != 0 {
            let reason = trimmedError(result)
            statusText = reason.isEmpty ? "UI sync failed" : "UI sync failed: \(reason)"
            return
        }

        let detail = trimmedError(result)
        if !detail.isEmpty {
            statusText = detail
        } else {
            statusText = "UI synced: \(DateFormatter.localizedString(from: Date(), dateStyle: .none, timeStyle: .medium))"
        }
    }

    // Light poll so an external `tproj-role` change (or a manual edit of
    // role-mode.json) surfaces in the badge within a few seconds, independent of
    // the workspace watcher / memory poll.
    private func startRoleModePolling() {
        guard roleModePollTask == nil else { return }
        roleModePollTask = Task { [weak self] in
            while !Task.isCancelled {
                try? await Task.sleep(nanoseconds: 3_000_000_000)
                if Task.isCancelled { return }
                await self?.loadRoleModes()
            }
        }
    }

    private func startWeeklyPacePolling() {
        guard weeklyPacePollTask == nil else { return }
        weeklyPacePollTask = Task { [weak self] in
            while !Task.isCancelled {
                try? await Task.sleep(nanoseconds: 300_000_000_000)
                if Task.isCancelled { return }
                await self?.refreshWeeklyPaceSnapshots()
            }
        }
    }

    private func startKeepWarmPolling() {
        guard keepWarmPollTask == nil else { return }
        keepWarmPollTask = Task { [weak self] in
            await self?.refreshKeepWarm()
            while !Task.isCancelled {
                try? await Task.sleep(nanoseconds: 30_000_000_000)
                if Task.isCancelled { return }
                await self?.refreshKeepWarm()
            }
        }
    }

    private func startMemoryPolling() {
        guard memoryPollTask == nil else { return }
        memoryPollTask = Task { [weak self] in
            while !Task.isCancelled {
                try? await Task.sleep(nanoseconds: 8_000_000_000)
                if Task.isCancelled { return }
                await self?.refreshMemoryStatus()
                await self?.refreshRemoteCaches()
            }
        }
    }

    private func refreshMemoryStatus() async {
        let collectorCommand = monitorCollectorCommand()
        let result = await runCommandAsync(collectorCommand.launchPath, collectorCommand.arguments)

        guard result.exitCode == 0 else {
            let reason = trimmedError(result)
            let message = reason.isEmpty ? "Monitor command failed" : "Monitor: \(reason)"
            memoryErrorText = message
            persistMonitorErrorStatus(message)
            return
        }

        guard let data = result.stdout.data(using: .utf8) else {
            let message = "Monitor: invalid output encoding"
            memoryErrorText = message
            persistMonitorErrorStatus(message)
            return
        }

        do {
            let snapshot = try JSONDecoder().decode(MonitorStatus.self, from: data)
            memoryStatus = snapshot
            memoryLastUpdatedAt = Date()
            memoryErrorText = snapshot.collector.errors.first
            persistMonitorStatus(snapshot)

            // Auto-kill: if available memory < 1GB, drop newest column to prevent kernel panic
            let availMB = Self.availableMemoryMB()
            if availMB < 1024 {
                let cols = liveColumns.sorted(by: { $0.column < $1.column })
                if cols.count > 1, let newest = cols.last {
                    statusText = "Memory critical (\(availMB)MB available) - auto-removing column \(newest.column)"
                    await removeColumn(newest)
                }
            }
        } catch {
            let message = "Monitor decode failed: \(error.localizedDescription)"
            memoryErrorText = message
            persistMonitorErrorStatus(message)
        }
    }

    private func monitorCollectorCommand() -> (launchPath: String, arguments: [String]) {
        let command = "tproj-mem-json"
        let homeCollector = "\(NSHomeDirectory())/bin/\(command)"
        if fileManager.isExecutableFile(atPath: homeCollector) {
            return (homeCollector, ["--json"])
        }

        if let repoCollector = locateInAncestorBin(commandName: command) {
            return (repoCollector, ["--json"])
        }

        return ("/usr/bin/env", [command, "--json"])
    }

    private func locateInAncestorBin(commandName: String) -> String? {
        var startPaths: [URL] = []
        startPaths.append(URL(fileURLWithPath: fileManager.currentDirectoryPath, isDirectory: true))

        if let executablePath = Bundle.main.executablePath, !executablePath.isEmpty {
            startPaths.append(URL(fileURLWithPath: executablePath).deletingLastPathComponent())
        }

        startPaths.append(URL(fileURLWithPath: Bundle.main.bundlePath, isDirectory: true))

        var visited = Set<String>()
        for start in startPaths where !start.path.isEmpty {
            var cursor = start
            while true {
                let candidate = cursor.appendingPathComponent("bin/\(commandName)").path
                if visited.insert(candidate).inserted && fileManager.isExecutableFile(atPath: candidate) {
                    return candidate
                }

                let parent = cursor.deletingLastPathComponent()
                if parent.path == cursor.path {
                    break
                }
                cursor = parent
            }
        }

        return nil
    }

    private func persistMonitorStatus(_ snapshot: MonitorStatus) {
        do {
            let encoder = JSONEncoder()
            encoder.outputFormatting = [.sortedKeys]
            let data = try encoder.encode(snapshot)
            let url = URL(fileURLWithPath: monitorStatusPath)
            try data.write(to: url, options: .atomic)
        } catch {
            if memoryErrorText == nil {
                memoryErrorText = "Monitor cache write failed: \(error.localizedDescription)"
            }
        }
    }

    private func persistMonitorErrorStatus(_ message: String) {
        let snapshot = MonitorStatus(
            timestamp: currentISO8601Timestamp(),
            collector: MonitorCollector(version: "", source: "tproj-app", errors: [message])
        )
        persistMonitorStatus(snapshot)
    }

    private func currentISO8601Timestamp() -> String {
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return formatter.string(from: Date())
    }

    private func beginLayoutMutation(action: String) -> Bool {
        if layoutMutationInProgress {
            statusText = "Busy: layout operation in progress"
            logLayoutAction(action: action, before: -1, after: -1, elapsedMS: 0, result: "busy", note: "rejected")
            return false
        }
        layoutMutationInProgress = true
        isBusy = true
        return true
    }

    private func endLayoutMutation() {
        layoutMutationInProgress = false
        isBusy = false
    }

    private func workspacePaneCountSync() -> Int {
        let result = runCommand("/usr/bin/env", [
            "tmux", "list-panes", "-t", TmuxTargets.devWindow, "-F", "#{pane_id}"
        ])
        guard result.exitCode == 0 else { return -1 }
        return result.stdout
            .split(separator: "\n", omittingEmptySubsequences: true)
            .count
    }

    private func workspacePaneCountAsync() async -> Int {
        let result = await runCommandAsync("/usr/bin/env", [
            "tmux", "list-panes", "-t", TmuxTargets.devWindow, "-F", "#{pane_id}"
        ])
        guard result.exitCode == 0 else { return -1 }
        return result.stdout
            .split(separator: "\n", omittingEmptySubsequences: true)
            .count
    }

    // MARK: - Layout Lock (PID-based lockfile, shared with bin/tproj)

    private let layoutLockfile = "/tmp/tproj-layout.lock"

    private func acquireLayoutLockAsync(timeout: TimeInterval = 10) async -> Bool {
        let myPID = ProcessInfo.processInfo.processIdentifier
        let start = Date()
        while Date().timeIntervalSince(start) < timeout {
            // Try atomic create with O_CREAT|O_EXCL
            let fd = open(layoutLockfile, O_WRONLY | O_CREAT | O_EXCL, 0o644)
            if fd >= 0 {
                let pidStr = "\(myPID)\n"
                pidStr.withCString { ptr in _ = write(fd, ptr, strlen(ptr)) }
                close(fd)
                return true
            }
            // File exists - check staleness
            if let content = try? String(contentsOfFile: layoutLockfile, encoding: .utf8),
               let holderPID = pid_t(content.trimmingCharacters(in: .whitespacesAndNewlines)) {
                if kill(holderPID, 0) != 0 {
                    // Stale lock from dead process
                    unlink(layoutLockfile)
                    continue
                }
            } else {
                // Corrupt lockfile
                unlink(layoutLockfile)
                continue
            }
            try? await Task.sleep(nanoseconds: 500_000_000)
        }
        return false
    }

    private func releaseLayoutLock() {
        unlink(layoutLockfile)
    }

    private func appendLayoutLogLine(_ line: String) {
        guard let data = (line + "\n").data(using: .utf8) else { return }
        let url = URL(fileURLWithPath: layoutLogPath)

        if !fileManager.fileExists(atPath: layoutLogPath) {
            try? data.write(to: url, options: .atomic)
            return
        }

        guard let handle = try? FileHandle(forWritingTo: url) else { return }
        defer { try? handle.close() }
        do {
            try handle.seekToEnd()
            try handle.write(contentsOf: data)
        } catch {
            // best-effort logging only
        }
    }

    private func logLayoutAction(
        action: String,
        before: Int,
        after: Int,
        elapsedMS: Int64,
        result: String,
        note: String = ""
    ) {
        let compactNote = note
            .replacingOccurrences(of: "\n", with: " ")
            .replacingOccurrences(of: "\r", with: " ")
            .trimmingCharacters(in: .whitespacesAndNewlines)

        var fields = [
            "\(currentISO8601Timestamp())",
            "action=\(action)",
            "before=\(before)",
            "after=\(after)",
            "elapsed_ms=\(elapsedMS)",
            "result=\(result)",
        ]
        if !compactNote.isEmpty {
            fields.append("note=\(compactNote)")
        }
        appendLayoutLogLine(fields.joined(separator: " "))
    }

    private func logSessionSend(
        action: String,
        session: String,
        paneID: String,
        role: String,
        command: String
    ) {
        var fields = [
            "\(currentISO8601Timestamp())",
            "action=\(action)",
            "session=\(session)",
            "target=all",
            "pane=\(paneID)",
            "role=\(role)",
            "command=\(command)",
        ]
        if let col = extractColumn(fromRole: role) {
            fields.append("column=\(col)")
        }
        appendLayoutLogLine(fields.joined(separator: " "))
    }

    private func extractColumn(fromRole role: String) -> Int? {
        let pattern = "-p([0-9]+)"
        guard let regex = try? NSRegularExpression(pattern: pattern) else { return nil }
        let range = NSRange(role.startIndex..<role.endIndex, in: role)
        guard let match = regex.firstMatch(in: role, options: [], range: range),
              match.numberOfRanges >= 2,
              let numberRange = Range(match.range(at: 1), in: role) else {
            return nil
        }
        return Int(role[numberRange])
    }

    private func dropColumnCommand() -> (launchPath: String, arguments: [String])? {
        if let command = runtimeLaunchCommand(commandName: "tproj-drop-column", arguments: []) {
            return command
        }
        return fallbackLaunchCommand(commandName: "tproj-drop-column", arguments: [])
    }

    func addWorkspaceRow() {
        workspaceProjects.append(
            WorkspaceProject(path: "", type: "local", host: "", alias: "", enabled: true)
        )
    }

    func deleteWorkspaceRow(_ projectID: UUID) {
        workspaceProjects.removeAll { $0.id == projectID }
        normalizeSelection()
    }

    func addColumn() async {
        guard !selectedAlias.isEmpty else {
            statusText = "No project selected"
            return
        }
        await addColumnByAlias(selectedAlias)
    }

    /// Available memory in MB (free + inactive + purgeable).
    /// macOS keeps "free" artificially low due to aggressive caching, so we include reclaimable pages.
    private nonisolated static func availableMemoryMB() -> Int {
        var info = vm_statistics64()
        var count = mach_msg_type_number_t(MemoryLayout<vm_statistics64>.size / MemoryLayout<integer_t>.size)
        let result = withUnsafeMutablePointer(to: &info) {
            $0.withMemoryRebound(to: integer_t.self, capacity: Int(count)) {
                host_statistics64(mach_host_self(), HOST_VM_INFO64, $0, &count)
            }
        }
        guard result == KERN_SUCCESS else { return Int.max }  // fail-open: don't block on error
        let pageSize = UInt64(vm_kernel_page_size)
        let availBytes = (UInt64(info.free_count) + UInt64(info.inactive_count) + UInt64(info.purgeable_count)) * pageSize
        return Int(availBytes / (1024 * 1024))
    }

    func addColumnByAlias(_ alias: String) async {
        // Memory gate: refuse if available memory < 2GB (CC + Cdx need ~1.5GB)
        let availMB = Self.availableMemoryMB()
        if availMB < 2048 {
            statusText = "Memory too low (\(availMB)MB available) - close apps or remove columns first"
            return
        }
        guard beginLayoutMutation(action: "add-column") else { return }
        let startedMS = Int64(Date().timeIntervalSince1970 * 1000)
        let beforeCount = await workspacePaneCountAsync()
        var resultTag = "ok"
        var note = "alias=\(alias)"

        if let launch = runtimeLaunchCommand(commandName: "tproj", arguments: ["--no-gui", "--add", alias])
                ?? fallbackLaunchCommand(commandName: "tproj", arguments: ["--no-gui", "--add", alias]) {
            let result = await runCommandAsync(launch.launchPath, launch.arguments)
            if result.exitCode == 0 {
                if let project = workspaceProjects.first(where: { $0.routingAlias == alias }) {
                    recordProjectRecency(path: project.path, host: project.type == "remote" ? project.host : nil)
                }
                statusText = "Added column: \(alias)"
                await loadLiveColumnsAsync()
                if let projectPath = self.workspaceProjects.first(where: { $0.routingAlias == alias })?.path {
                    let helper = "\(NSHomeDirectory())/bin/voice-identity-sync"
                    if FileManager.default.isExecutableFile(atPath: helper) {
                        Task.detached(priority: .background) {
                            _ = Self.executeCommand(helper, [projectPath, "--alias", alias, "--ensure"])
                        }
                    }
                }
            } else {
                resultTag = "error"
                note = "alias=\(alias) error=\(trimmedError(result))"
                statusText = "Add failed: \(trimmedError(result))"
            }
        } else {
            resultTag = "error"
            note = "alias=\(alias) error=runtime_unavailable"
            statusText = "Bundled runtime unavailable"
        }

        let afterCount = await workspacePaneCountAsync()
        let elapsed = Int64(Date().timeIntervalSince1970 * 1000) - startedMS
        logLayoutAction(
            action: "add-column",
            before: beforeCount,
            after: afterCount,
            elapsedMS: elapsed,
            result: resultTag,
            note: note
        )
        endLayoutMutation()
    }

    func toggleMIDILearn() {
        startMIDIIfNeeded()
        guard let midiActivator else {
            statusText = "MIDI unavailable"
            return
        }
        isMIDILearning = midiActivator.toggleLearn()
    }

    func toggleYazi(for column: LiveColumn) async {
        guard let pane = column.primaryCodexPaneID ?? column.primaryClaudePaneID else {
            statusText = "No pane found for column \(column.column)"
            return
        }

        isBusy = true
        defer { isBusy = false }

        guard let launch = runtimeLaunchCommand(commandName: "tproj-toggle-yazi", arguments: [TmuxTargets.session, pane])
                ?? fallbackLaunchCommand(commandName: "tproj-toggle-yazi", arguments: [TmuxTargets.session, pane]) else {
            statusText = "Bundled runtime unavailable"
            return
        }
        let result = await runCommandAsync(launch.launchPath, launch.arguments)
        if result.exitCode == 0 {
            statusText = "Toggled Yazi for #\(column.column)"
        } else {
            statusText = "Yazi toggle failed: \(trimmedError(result))"
        }
        await loadLiveColumnsAsync()
    }

    func toggleAIPane(role: String, for column: LiveColumn) async {
        guard beginLayoutMutation(action: "toggle-\(role)") else { return }
        let startedMS = Int64(Date().timeIntervalSince1970 * 1000)
        let beforeCount = await workspacePaneCountAsync()
        var resultTag = "ok"
        var note = "column=\(column.column)"
        var lockHeld = false
        defer {
            if lockHeld { releaseLayoutLock() }
            let afterCount = workspacePaneCountSync()
            let elapsed = Int64(Date().timeIntervalSince1970 * 1000) - startedMS
            logLayoutAction(
                action: "toggle-\(role)",
                before: beforeCount,
                after: afterCount,
                elapsedMS: elapsed,
                result: resultTag,
                note: note
            )
            endLayoutMutation()
        }

        guard await acquireLayoutLockAsync() else {
            resultTag = "lock-error"
            note += " lock=acquire_failed"
            statusText = "\(role): failed to acquire layout lock"
            await loadLiveColumnsAsync()
            return
        }
        lockHeld = true

        let paneIDs: [String]
        let roleName: String
        switch role {
        case "claude":
            paneIDs = column.claudePaneIDs
            roleName = "claude-p\(column.column)"
        case "codex":
            paneIDs = column.codexPaneIDs
            roleName = "codex-p\(column.column)"
        default: return
        }

        // Toggle off: graceful exit + descendant cleanup via shared script
        if !paneIDs.isEmpty {
            for paneID in paneIDs {
                _ = await runCommandAsync("\(NSHomeDirectory())/bin/tproj-kill-pane",
                    [paneID, roleName])
            }
            note += " state=off"
            statusText = "\(role) off for #\(column.column)"
            await loadLiveColumnsAsync()
            return
        }

        // Toggle on: find sibling pane, split, configure, launch
        let sessionTarget = TmuxTargets.devWindow
        let listResult = await runCommandAsync("/usr/bin/env", ["tmux", "list-panes", "-t", sessionTarget, "-F", "#{pane_id}:#{@role}"])
        guard listResult.exitCode == 0 else {
            resultTag = "error"
            note += " error=\(trimmedError(listResult))"
            statusText = "\(role): \(trimmedError(listResult))"
            await loadLiveColumnsAsync()
            return
        }

        let paneRoles: [(id: String, paneRole: String)] = listResult.stdout
            .split(separator: "\n", omittingEmptySubsequences: true)
            .map(String.init)
            .compactMap { line in
                let parts = line.split(separator: ":", maxSplits: 1, omittingEmptySubsequences: false).map(String.init)
                guard parts.count == 2 else { return nil }
                return (id: parts[0], paneRole: parts[1])
            }

        // Find sibling: CC needs codex, Cdx needs claude, fallback to any pane in same column
        let siblingRole: String
        switch role {
        case "claude":
            siblingRole = "codex-p\(column.column)"
            // CC below codex, 70% height
        case "codex":
            siblingRole = "claude-p\(column.column)"
            // Cdx above claude, 30% height
        default: return
        }

        guard let targetPaneID = paneRoles.first(where: { $0.paneRole == siblingRole })?.id
                ?? paneRoles.first(where: { $0.paneRole.hasSuffix("-p\(column.column)") })?.id else {
            resultTag = "error"
            note += " error=no_target_pane"
            statusText = "\(role): no pane for #\(column.column)"
            return
        }

        let splitCommand: [String]
        switch role {
        case "claude":
            splitCommand = ["tmux", "split-window", "-v", "-t", targetPaneID, "-l", "70%", "-c", "/tmp", "-P", "-F", "#{pane_id}"]
        case "codex":
            splitCommand = ["tmux", "split-window", "-v", "-b", "-t", targetPaneID, "-l", "30%", "-c", "/tmp", "-P", "-F", "#{pane_id}"]
        default: return
        }

        let createResult = await runCommandAsync("/usr/bin/env", splitCommand)
        guard createResult.exitCode == 0 else {
            resultTag = "error"
            note += " create_error=\(trimmedError(createResult))"
            statusText = "\(role)[\(createResult.exitCode)]: \(trimmedError(createResult))"
            return
        }

        let newPane = createResult.stdout.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !newPane.isEmpty else {
            resultTag = "error"
            note += " error=empty_pane_id"
            statusText = "\(role): empty pane id"
            return
        }

        let siblingAlias = await tmux.getOption("@alias", pane: targetPaneID)
        let configuredAlias = workspaceProjects.first(where: {
            $0.path.trimmingCharacters(in: .whitespacesAndNewlines) == column.projectPath
        })?.effectiveAlias
        let paneAlias = siblingAlias ?? configuredAlias ?? column.projectName

        // Set tags
        _ = await runCommandAsync("/usr/bin/env", ["tmux", "set-option", "-pt", newPane, "@role", roleName])
        _ = await runCommandAsync("/usr/bin/env", ["tmux", "set-option", "-pt", newPane, "@column", "\(column.column)"])
        _ = await runCommandAsync("/usr/bin/env", ["tmux", "set-option", "-pt", newPane, "@alias", paneAlias])
        _ = await runCommandAsync("/usr/bin/env", ["tmux", "set-option", "-pt", newPane, "@project", column.projectPath])

        if let host = hostForColumn(column) {
            _ = await runCommandAsync("/usr/bin/env", ["tmux", "set-option", "-pt", newPane, "@remote_host", host])
            _ = await runCommandAsync("/usr/bin/env", ["tmux", "set-option", "-pt", newPane, "@remote_path", column.projectPath])

            guard let clientPath = remoteClientCommandPath else { statusText = "Remote runtime unavailable"; return }
            let remoteClient = shellSingleQuote(clientPath)
            let remotePath = shellSingleQuote(column.projectPath)
            let remoteHost = shellSingleQuote(host)
            let remoteCmd: String
            switch role {
            case "claude":
                remoteCmd = "\(remoteClient) attach \(remoteHost) \(remotePath) cc"
            case "codex":
                remoteCmd = "\(remoteClient) attach \(remoteHost) \(remotePath) cdx"
            default: return
            }
            _ = await runCommandAsync("/usr/bin/env", ["tmux", "send-keys", "-t", newPane, remoteCmd, "C-m"])
        } else {
            let projPath = column.projectPath.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ? NSHomeDirectory() : column.projectPath
            let launchCmd: String
            switch role {
            case "claude":
                // Set title + prevent overwrite (CC only)
                _ = await runCommandAsync("/usr/bin/env", ["tmux", "select-pane", "-t", newPane, "-T", "Claude Code"])
                _ = await runCommandAsync("/usr/bin/env", ["tmux", "set-option", "-pt", newPane, "allow-set-title", "off"])
                launchCmd = "cd \(shellSingleQuote(projPath)) && claude --continue 2>/dev/null || claude"
            case "codex":
                let codexResume = "cd \(shellSingleQuote(projPath)) && codex resume --last -s danger-full-access -a never --search"
                let codexUpdater = shellSingleQuote(NSHomeDirectory() + "/bin/tproj-cli-update")
                // Keep npm/signing and the complete managed Codex lifetime under
                // the shared lock; a missing updater skips maintenance.
                launchCmd = "if [ -x \(codexUpdater) ]; then if command -v sign-codex >/dev/null 2>&1; then \(codexUpdater) @openai/codex \"$(command -v sign-codex)\" || true; else \(codexUpdater) @openai/codex || true; fi; else printf '%s\\n' 'tproj: Codex updater missing; using installed agent' >&2; fi; hash -r; if [ -x \(codexUpdater) ]; then \(codexUpdater) --launch \(shellSingleQuote(codexResume)); else \(codexResume); fi"
            default: return
            }
            _ = await runCommandAsync("/usr/bin/env", ["tmux", "send-keys", "-t", newPane, launchCmd, "C-m"])
        }

        note += " state=on"
        statusText = "\(role) on for #\(column.column)"
        await loadLiveColumnsAsync()
    }

    func removeColumn(_ column: LiveColumn) async {
        guard column.hasCorePanes else {
            statusText = "Missing pane info for column \(column.column)"
            return
        }

        let columnNumber = column.column
        if pendingDropColumns.contains(columnNumber) {
            statusText = "Drop already in progress for #\(columnNumber)"
            return
        }

        let startedMS = Int64(Date().timeIntervalSince1970 * 1000)
        let beforeCount = await workspacePaneCountAsync()
        guard let dropCommand = dropColumnCommand() else {
            statusText = "Bundled runtime unavailable"
            return
        }

        recordProjectRecency(path: column.projectPath, host: hostForColumn(column))
        pendingDropColumns.insert(columnNumber)
        liveColumns.removeAll { $0.column == columnNumber }
        statusText = "Dropping #\(columnNumber) in background..."

        let task = Task { [weak self] in
            guard let self else { return }
            defer {
                self.pendingDropColumns.remove(columnNumber)
                self.dropTasks[columnNumber] = nil
            }

            var resultTag = "ok"
            var note = "mode=async column=\(columnNumber) grace_ms=200 max_ms=1200"

            let dropResult = await self.runCommandAsync(
                dropCommand.launchPath,
                dropCommand.arguments + ["--grace-ms", "200", "--max-ms", "1200", TmuxTargets.session, "\(columnNumber)"]
            )

            if dropResult.exitCode != 0 {
                resultTag = "error"
                note += " error=\(self.trimmedError(dropResult))"
                self.statusText = "Drop #\(columnNumber) failed: \(self.trimmedError(dropResult))"
            } else {
                let dropInfo = dropResult.stdout.trimmingCharacters(in: .whitespacesAndNewlines)
                if !dropInfo.isEmpty {
                    note += " \(dropInfo)"
                }
                let normalized = await self.normalizeColumnsByVisualOrderAsync()
                if !normalized {
                    resultTag = "warning"
                    note += " normalized=0"
                    self.statusText = "Drop #\(columnNumber): normalize warning"
                } else {
                    note += " normalized=1"
                    self.statusText = "Removed column \(columnNumber)"
                }
            }

            await self.loadLiveColumnsAsync()
            let afterCount = await workspacePaneCountAsync()
            let elapsed = Int64(Date().timeIntervalSince1970 * 1000) - startedMS
            self.logLayoutAction(
                action: "drop-column",
                before: beforeCount,
                after: afterCount,
                elapsedMS: elapsed,
                result: resultTag,
                note: note
            )
        }
        dropTasks[columnNumber] = task
    }

    func moveColumn(from sourceColumn: Int, toInsertionIndex insertionIndex: Int) async {
        guard beginLayoutMutation(action: "reorder-column") else { return }

        let startedMS = Int64(Date().timeIntervalSince1970 * 1000)
        let beforeCount = await workspacePaneCountAsync()
        var resultTag = "ok"
        var note = "mode=insert from=\(sourceColumn) insertion=\(insertionIndex)"
        var lockHeld = false
        defer {
            if lockHeld { releaseLayoutLock() }
            let afterCount = workspacePaneCountSync()
            let elapsed = Int64(Date().timeIntervalSince1970 * 1000) - startedMS
            logLayoutAction(
                action: "reorder-column",
                before: beforeCount,
                after: afterCount,
                elapsedMS: elapsed,
                result: resultTag,
                note: note
            )
            endLayoutMutation()
        }

        guard await acquireLayoutLockAsync() else {
            resultTag = "lock-error"
            note += " lock=acquire_failed"
            statusText = "Reorder failed: lock"
            await loadLiveColumnsAsync()
            return
        }
        lockHeld = true

        let agentsActive = await runCommandAsync("/usr/bin/env", ["tmux", "show-environment", "-t", TmuxTargets.session, "TPROJ_AGENTS_ACTIVE"])
        if agentsActive.exitCode == 0 {
            resultTag = "blocked"
            note += " reason=agents_active"
            statusText = "Reorder disabled while crew panes are active"
            await loadLiveColumnsAsync()
            return
        }

        guard let sourceIndex = liveColumns.firstIndex(where: { $0.column == sourceColumn }) else {
            resultTag = "error"
            note += " error=source_column_missing"
            statusText = "Reorder failed: source column missing"
            await loadLiveColumnsAsync()
            return
        }

        let boundedInsertion = min(max(insertionIndex, 0), liveColumns.count)
        var targetIndex = boundedInsertion
        if targetIndex > sourceIndex {
            targetIndex -= 1
        }
        note += " resolved_insertion=\(boundedInsertion) source_idx=\(sourceIndex) dest_idx=\(targetIndex)"

        guard targetIndex != sourceIndex else {
            note += " noop=1 reason=same_index_resolved"
            statusText = "Reorder unchanged"
            await loadLiveColumnsAsync()
            return
        }

        var orderedColumns = liveColumns.map(\.column)
        guard sourceIndex < orderedColumns.count else {
            resultTag = "error"
            note += " error=source_index_out_of_range"
            statusText = "Reorder failed: source index out of range"
            await loadLiveColumnsAsync()
            return
        }

        var swapCount = 0
        if sourceIndex < targetIndex {
            for idx in sourceIndex..<targetIndex {
                let leftColumn = orderedColumns[idx]
                let rightColumn = orderedColumns[idx + 1]
                if let error = await swapColumnsWithoutNormalize(sourceColumn: leftColumn, targetColumn: rightColumn) {
                    resultTag = "error"
                    note += " pair=\(leftColumn)<->\(rightColumn) error=\(error)"
                    statusText = "Reorder failed: \(error)"
                    await loadLiveColumnsAsync()
                    return
                }
                orderedColumns.swapAt(idx, idx + 1)
                swapCount += 1
            }
        } else {
            for idx in stride(from: sourceIndex, to: targetIndex, by: -1) {
                let leftColumn = orderedColumns[idx - 1]
                let rightColumn = orderedColumns[idx]
                if let error = await swapColumnsWithoutNormalize(sourceColumn: leftColumn, targetColumn: rightColumn) {
                    resultTag = "error"
                    note += " pair=\(leftColumn)<->\(rightColumn) error=\(error)"
                    statusText = "Reorder failed: \(error)"
                    await loadLiveColumnsAsync()
                    return
                }
                orderedColumns.swapAt(idx - 1, idx)
                swapCount += 1
            }
        }
        note += " swaps=\(swapCount)"

        if let rebalance = runtimeLaunchCommand(commandName: "rebalance-workspace-columns", arguments: [TmuxTargets.session]) {
            _ = await runCommandAsync(rebalance.launchPath, rebalance.arguments)
        }
        let normalized = await normalizeColumnsByVisualOrderAsync()
        if !normalized {
            resultTag = "warning"
            note += " normalized=0"
            statusText = "Reorder warning: visual normalize failed"
        } else {
            note += " normalized=1"
            statusText = "Moved #\(sourceColumn) to position \(targetIndex + 1)"
        }
        await loadLiveColumnsAsync()
        refreshColumnIdentities()
    }

    private func swapColumnsWithoutNormalize(sourceColumn: Int, targetColumn: Int) async -> String? {
        guard sourceColumn != targetColumn else { return nil }

        let panes = await listWorkspacePanesAsync()
        guard !panes.isEmpty else {
            return "workspace panes not found"
        }

        guard let claudeSource = paneID(forRole: "claude-p\(sourceColumn)", panes: panes),
              let claudeTarget = paneID(forRole: "claude-p\(targetColumn)", panes: panes),
              let codexSource = paneID(forRole: "codex-p\(sourceColumn)", panes: panes),
              let codexTarget = paneID(forRole: "codex-p\(targetColumn)", panes: panes) else {
            return "required panes not found"
        }

        let srcMeta = await runCommandAsync("/usr/bin/env",
            ["tmux", "display-message", "-t", claudeSource, "-p", "#{@project}|#{@remote_host}|#{@remote_path}|#{pane_left}"])
        let tgtMeta = await runCommandAsync("/usr/bin/env",
            ["tmux", "display-message", "-t", claudeTarget, "-p", "#{@project}|#{@remote_host}|#{@remote_path}"])

        let srcParts = srcMeta.stdout.trimmingCharacters(in: .whitespacesAndNewlines)
            .split(separator: "|", omittingEmptySubsequences: false).map(String.init)
        let tgtParts = tgtMeta.stdout.trimmingCharacters(in: .whitespacesAndNewlines)
            .split(separator: "|", omittingEmptySubsequences: false).map(String.init)

        let sourceProject = srcParts.count > 0 ? srcParts[0] : ""
        let sourceRemoteHost = srcParts.count > 1 ? srcParts[1] : ""
        let sourceRemotePath = srcParts.count > 2 ? srcParts[2] : ""
        let sourceOriginalLeft = srcParts.count > 3 ? (Int(srcParts[3]) ?? -1) : -1

        let targetProject = tgtParts.count > 0 ? tgtParts[0] : ""
        let targetRemoteHost = tgtParts.count > 1 ? tgtParts[1] : ""
        let targetRemotePath = tgtParts.count > 2 ? tgtParts[2] : ""

        let yaziSource = paneID(forRole: "yazi-p\(sourceColumn)", panes: panes)
        let yaziTarget = paneID(forRole: "yazi-p\(targetColumn)", panes: panes)
        let terminalSource = paneID(forRole: "terminal-p\(sourceColumn)", panes: panes)
        let terminalTarget = paneID(forRole: "terminal-p\(targetColumn)", panes: panes)

        let mainSwap1 = await runCommandAsync("/usr/bin/env", ["tmux", "swap-pane", "-s", claudeSource, "-t", claudeTarget])
        guard mainSwap1.exitCode == 0 else {
            return trimmedError(mainSwap1)
        }
        let mainSwap2 = await runCommandAsync("/usr/bin/env", ["tmux", "swap-pane", "-s", codexSource, "-t", codexTarget])
        guard mainSwap2.exitCode == 0 else {
            return trimmedError(mainSwap2)
        }

        if let ys = yaziSource, let yt = yaziTarget {
            let s = await runCommandAsync("/usr/bin/env", ["tmux", "swap-pane", "-s", ys, "-t", yt])
            if s.exitCode != 0 {
                statusText = "Reorder warning (yazi): \(trimmedError(s))"
            }
        } else if let ys = yaziSource {
            _ = await relocatePaneAboveCodexAsync(paneID: ys, codexPaneID: codexSource)
        } else if let yt = yaziTarget {
            _ = await relocatePaneAboveCodexAsync(paneID: yt, codexPaneID: codexTarget)
        }

        if let ts = terminalSource, let tt = terminalTarget {
            let s = await runCommandAsync("/usr/bin/env", ["tmux", "swap-pane", "-s", ts, "-t", tt])
            if s.exitCode != 0 {
                statusText = "Reorder warning (term): \(trimmedError(s))"
            }
        } else if let ts = terminalSource {
            _ = await relocatePaneAboveCodexAsync(paneID: ts, codexPaneID: codexSource)
        } else if let tt = terminalTarget {
            _ = await relocatePaneAboveCodexAsync(paneID: tt, codexPaneID: codexTarget)
        }

        let check = await runCommandAsync("/usr/bin/env",
            ["tmux", "display-message", "-t", claudeSource, "-p", "#{pane_left}"])
        let srcLeftAfter = Int(check.stdout.trimmingCharacters(in: .whitespacesAndNewlines)) ?? -1
        let panesMoved = (srcLeftAfter != sourceOriginalLeft) && srcLeftAfter >= 0 && sourceOriginalLeft >= 0

        if !panesMoved {
            await swapProjectTagsAsync(
                sourceColumn: sourceColumn, targetColumn: targetColumn,
                sourceProject: sourceProject, sourceRemoteHost: sourceRemoteHost, sourceRemotePath: sourceRemotePath,
                targetProject: targetProject, targetRemoteHost: targetRemoteHost, targetRemotePath: targetRemotePath
            )
        }
        return nil
    }

    func saveWorkspace() async {
        isBusy = true
        defer { isBusy = false }

        if let message = persistWorkspaceProjects(workspaceProjects, createIfMissing: true) {
            statusText = message
        } else {
            statusText = "Saved workspace.yaml"
            await loadWorkspaceProjects()
            normalizeSelection()
        }
    }

    private func remoteKey(_ project: WorkspaceProject) -> String {
        "\(project.host)|\(project.path)"
    }

    private func remoteBaseAlias(_ project: WorkspaceProject) -> String {
        let suffix = "@\(project.host)"
        let alias = project.effectiveAlias
        return alias.hasSuffix(suffix) ? String(alias.dropLast(suffix.count)) : alias
    }

    private func refreshTopologyMode() async {
        let result = await runCommandAsync(NSHomeDirectory() + "/bin/tproj", ["topology", "status", "--json"])
        guard result.exitCode == 0,
              let object = try? JSONSerialization.jsonObject(with: Data(result.stdout.utf8)) as? [String: Any] else {
            effectiveTopologyMode = "standalone"
            return
        }
        effectiveTopologyMode = object["effective_mode"] as? String
            ?? object["configured_mode"] as? String
            ?? object["mode"] as? String
            ?? "standalone"
    }

    func topologyModeDidChange(_ mode: String) {
        effectiveTopologyMode = mode == "multi" ? "multi" : "standalone"
    }

    func remoteState(_ project: WorkspaceProject) -> String {
        remoteProjectStates[remoteKey(project)] ?? "Unknown"
    }

    func remoteCacheState(_ project: WorkspaceProject) -> String {
        remoteCacheStates[remoteKey(project)] ?? "Cache: unknown"
    }

    func remoteCacheHours(_ project: WorkspaceProject) -> Int? {
        remoteCCCacheHours[remoteKey(project)]
    }

    func refreshRemoteCache(host: String, force: Bool = false) async {
        guard effectiveTopologyMode != "standalone", !host.isEmpty else { return }
        guard force || remoteCacheRefreshTokens[host] == nil else { return }
        let token = UUID()
        remoteCacheRefreshTokens[host] = token
        defer {
            if remoteCacheRefreshTokens[host] == token { remoteCacheRefreshTokens.removeValue(forKey: host) }
        }
        // A failed or incomplete read must never leave a stale value looking
        // like the current server setting. The next successful row repopulates
        // this host's exact host|path key.
        let hostProjects = workspaceProjects.filter { $0.type == "remote" && $0.host == host }
        for project in hostProjects {
            let key = remoteKey(project)
            remoteCCCacheHours.removeValue(forKey: key)
            remoteCacheStates.removeValue(forKey: key)
        }
        let client = remoteClientCommandPath ?? ""
        let result = await runCommandAsync(client, ["cache-status", host])
        guard remoteCacheRefreshTokens[host] == token, effectiveTopologyMode != "standalone" else { return }
        guard result.exitCode == 0,
              let rows = try? JSONSerialization.jsonObject(with: Data(result.stdout.utf8)) as? [[String: Any]] else {
            statusText = "Remote cache unavailable: \(host)"
            return
        }
        for row in rows {
            guard let id = row["id"] as? String,
                  let role = row["role"] as? String,
                  let project = workspaceProjects.first(where: {
                      $0.type == "remote" && $0.host == host && Self.remoteCatalogID($0.path) == id
                  }) else { continue }
            let key = remoteKey(project)
            guard remoteCacheRefreshTokens[host] == token else { return }
            if role == "cc" {
                guard let hours = row["hours"] as? Int, [0, 1, 3, 6, 12].contains(hours) else { continue }
                remoteCCCacheHours[key] = hours
                remoteCacheStates[key] = "CC cache: \(row["state"] as? String ?? "unobserved")"
            } else if role == "cdx" {
                remoteCacheStates[key, default: "CC cache: unobserved"] +=
                    ", Cdx: \(row["state"] as? String ?? "unobserved") (diagnostic)"
            }
        }
    }

    private static func remoteCatalogID(_ path: String) -> String {
        let digest = SHA256.hash(data: Data(path.utf8))
        return digest.prefix(8).map { String(format: "%02x", $0) }.joined()
    }

    func setRemoteCCCacheHours(_ hours: Int, project: WorkspaceProject) async {
        guard effectiveTopologyMode != "standalone",
              [0, 1, 3, 6, 12].contains(hours), project.type == "remote", !isBusy else { return }
        isBusy = true
        defer { isBusy = false }
        let client = remoteClientCommandPath ?? ""
        let result = await runCommandAsync(client, ["cache-set", project.host, project.path, "cc", String(hours)])
        guard result.exitCode == 0 else { statusText = trimmedError(result); return }
        await refreshRemoteCache(host: project.host, force: true)
        if let confirmed = remoteCCCacheHours[remoteKey(project)] {
            statusText = "Remote CC cache window: \(confirmed == 0 ? "off" : "\(confirmed)h")"
        } else {
            statusText = "Remote cache setting saved; current server value unavailable"
        }
    }

    private func refreshRemoteCaches() async {
        guard effectiveTopologyMode != "standalone", !isBusy else { return }
        let hosts = Set(workspaceProjects.filter { $0.type == "remote" && !$0.host.isEmpty }.map(\.host))
        for host in hosts {
            await syncRemoteCatalog(host: host)
            await refreshRemoteCache(host: host)
        }
        await refreshRemoteViews()
    }

    var remoteClientCommandPath: String? { resolveCommandPath(commandName: "tproj-remote-client") }

    func remoteResumeAction(_ project: WorkspaceProject, role: String) -> String? {
        let key = remoteKey(project) + "|" + role
        return RemoteAgentLifecycle.action(serverState: remoteAgentStates[key], viewClosed: closedRemoteViews.contains(key))
    }

    private func refreshRemoteViews() async {
        let result = await runCommandAsync("/usr/bin/env", ["tmux", "list-panes", "-a", "-F",
            "#{@remote_host}|#{@remote_path}|#{@role}|#{pane_current_command}|#{pane_dead}"])
        guard result.exitCode == 0 else { return }
        var closed = Set<String>()
        for line in result.stdout.split(separator: "\n") {
            let f = line.split(separator: "|", omittingEmptySubsequences: false).map(String.init)
            guard f.count == 5, !f[0].isEmpty else { continue }
            let role = f[2].hasPrefix("codex") ? "cdx" : (f[2].hasPrefix("claude") ? "cc" : "")
            if !role.isEmpty && (f[4] == "1" || ["sh", "bash", "zsh", "fish"].contains(f[3])) {
                closed.insert(f[0] + "|" + f[1] + "|" + role)
            }
        }
        closedRemoteViews = closed
    }

    func resumeRemotePane(_ column: LiveColumn, project: WorkspaceProject, role: String) async {
        guard !isBusy, let client = remoteClientCommandPath else { return }
        let panes = role == "cdx" ? column.codexPaneIDs : column.claudePaneIDs
        guard let pane = panes.first else {
            await toggleAIPane(role: role == "cdx" ? "codex" : "claude", for: column)
            return
        }
        isBusy = true
        defer { isBusy = false }
        // Observe immediately before choosing startup versus reconnect. A failed
        // observation is never permission to start a replacement conversation.
        let status = await runCommandAsync(client, ["status", project.host, project.path, role])
        guard status.exitCode == 0 else { statusText = "Remote status unavailable: " + trimmedError(status); return }
        let state = String(status.stdout.split(separator: "|").first ?? "unavailable")
        guard state == "running" || state == "stopped" else {
            statusText = "Remote pane is occupied or unavailable; nothing restarted"
            return
        }
        if state == "stopped" {
            let start = await runCommandAsync(client, ["ensure", project.host, project.path, role])
            guard start.exitCode == 0 else { statusText = "Remote start failed: " + trimmedError(start); return }
        }
        let command = [client, "reattach", project.host, project.path, role].map(shellSingleQuote).joined(separator: " ")
        let attach = await runCommandAsync("/usr/bin/env", ["tmux", "respawn-pane", "-k", "-t", pane, command])
        statusText = attach.exitCode == 0 ? "Reconnecting " + project.effectiveAlias + "." + role : trimmedError(attach)
        await refreshRemoteState(project)
        await refreshRemoteViews()
    }

    /// Observe host state; this Mac's workspace.yaml owns aliases and destinations.
    func syncRemoteCatalog(host: String) async {
        guard effectiveTopologyMode != "standalone" else { return }
        let client = remoteClientCommandPath ?? ""
        guard fileManager.isExecutableFile(atPath: client), !host.isEmpty else { return }
        let result = await runCommandAsync(client, ["list", host])
        guard result.exitCode == 0 else {
            statusText = "Remote catalog unavailable: \(host)"
            for project in workspaceProjects where project.type == "remote" && project.host == host {
                for role in ["cc", "cdx"] { remoteAgentStates[remoteKey(project) + "|" + role] = "unavailable" }
            }
            return
        }
        let lines = result.stdout.split(separator: "\n").map(String.init)
        guard lines.first == "id|alias|path|cc|cdx" else {
            statusText = "Remote catalog format error: \(host)"
            return
        }
        for line in lines.dropFirst() {
            let fields = line.split(separator: "|", omittingEmptySubsequences: false).map(String.init)
            guard fields.count == 5, fields[2].hasPrefix("/") else { continue }
            guard let project = workspaceProjects.first(where: {
                $0.type == "remote" && $0.host == host && ($0.remotePath.isEmpty ? $0.path : $0.remotePath) == fields[2]
            }) else { continue }
            remoteAgentStates[remoteKey(project) + "|cc"] = fields[3]
            remoteAgentStates[remoteKey(project) + "|cdx"] = fields[4]
            let running = [fields[3], fields[4]].filter { $0 == "running" }.count
            remoteProjectStates[remoteKey(project)] = running == 2 ? "Running" :
                (running == 1 ? "Partial" : (fields[3] == "occupied" || fields[4] == "occupied" ? "Occupied" : "Stopped"))
        }
    }

    func stopRemoteProject(_ project: WorkspaceProject) async {
        guard effectiveTopologyMode != "standalone", project.type == "remote" else { return }
        let client = remoteClientCommandPath ?? ""
        let cc = await runCommandAsync(client, ["stop", project.host, project.path, "cc"])
        let cdx = await runCommandAsync(client, ["stop", project.host, project.path, "cdx"])
        await refreshRemoteState(project)
        statusText = cc.exitCode == 0 && cdx.exitCode == 0 ? "Stopped remote CC/Cdx" :
            "Remote stop incomplete: \(trimmedError(cc.exitCode == 0 ? cdx : cc))"
    }

    func unregisterRemoteProject(_ project: WorkspaceProject) async {
        guard effectiveTopologyMode != "standalone", project.type == "remote",
              !liveColumns.contains(where: { $0.projectPath == project.path && $0.hostLabel != "local" }) else {
            statusText = "Close the remote display column first"
            return
        }
        let client = remoteClientCommandPath ?? ""
        let result = await runCommandAsync(client, ["unregister", project.host, project.path])
        guard result.exitCode == 0 else { statusText = trimmedError(result); return }
        await syncRemoteCatalog(host: project.host)
        statusText = "Unregistered remote project; running panes were left untouched"
    }

    func refreshRemoteState(_ project: WorkspaceProject) async {
        guard effectiveTopologyMode != "standalone" else { return }
        guard project.type == "remote" else { return }
        let client = remoteClientCommandPath ?? ""
        guard fileManager.isExecutableFile(atPath: client) else {
            remoteProjectStates[remoteKey(project)] = "Setup needed"
            return
        }
        let cc = await runCommandAsync(client, ["status", project.host, project.path, "cc"])
        let cdx = await runCommandAsync(client, ["status", project.host, project.path, "cdx"])
        for (role, result) in [("cc", cc), ("cdx", cdx)] {
            remoteAgentStates[remoteKey(project) + "|" + role] = result.exitCode == 0
                ? String(result.stdout.split(separator: "|").first ?? "unavailable") : "unavailable"
        }
        if cc.exitCode != 0 || cdx.exitCode != 0 {
            remoteProjectStates[remoteKey(project)] = "Unavailable"
        } else {
            let running = [cc, cdx].filter { $0.stdout.hasPrefix("running|") }.count
            remoteProjectStates[remoteKey(project)] = running == 2 ? "Running" : (running == 1 ? "Partial" : "Stopped")
        }
    }

    func startRemoteProject(_ project: WorkspaceProject) async {
        guard effectiveTopologyMode != "standalone", project.type == "remote" else { return }
        let client = remoteClientCommandPath ?? ""
        guard fileManager.isExecutableFile(atPath: client) else {
            statusText = "Remote client not installed"
            return
        }
        let registered = await runCommandAsync(client, ["register", project.host, project.path, "--alias", remoteBaseAlias(project)])
        guard registered.exitCode == 0 else {
            statusText = "Remote setup failed: \(trimmedError(registered))"
            return
        }
        let cc = await runCommandAsync(client, ["ensure", project.host, project.path, "cc"])
        let cdx = await runCommandAsync(client, ["ensure", project.host, project.path, "cdx"])
        await refreshRemoteState(project)
        statusText = cc.exitCode == 0 && cdx.exitCode == 0
            ? "Remote CC/Cdx ready: \(project.effectiveAlias)"
            : "Remote start incomplete: \(trimmedError(cc.exitCode == 0 ? cdx : cc))"
    }

    func workspaceLocationSnapshot() -> WorkspaceProjectLocationSnapshot {
        loadedLocationSnapshot
    }

    func saveConfiguredProjects(_ projects: [WorkspaceProject], expectedLocationSnapshot: WorkspaceProjectLocationSnapshot? = nil) async -> Bool {
        var projects = projects
        let aliases = projects.map { $0.effectiveAlias.lowercased() }
        guard Set(aliases).count == aliases.count else {
            statusText = "Project aliases must be unique"
            return false
        }
        for project in projects {
            guard project.path.hasPrefix("/") else {
                statusText = "Project paths must be absolute"
                return false
            }
            if project.type == "remote" && project.host.trimmingCharacters(in: .whitespaces).isEmpty {
                statusText = "Remote host is required"
                return false
            }
        }
        for old in workspaceProjects where liveColumns.contains(where: { $0.projectPath == old.path }) {
            guard projects.contains(where: { $0.path == old.path && $0.type == old.type && $0.host == old.host }) else {
                statusText = "Close the live column before changing its location"
                return false
            }
        }
        let expectedSnapshot = expectedLocationSnapshot ?? loadedLocationSnapshot
        guard let current = currentWorkspaceLocationSnapshot(), current == expectedSnapshot else {
            statusText = "Workspace locations changed on disk; refresh before saving"
            return false
        }
        let clientConfig = NSHomeDirectory() + "/.config/tproj/msg-client.json"
        if fileManager.fileExists(atPath: clientConfig) {
            guard let data = fileManager.contents(atPath: clientConfig),
                  let cfg = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                  let localHost = cfg["host_id"] as? String else {
                statusText = "Unified messaging client config is invalid"
                return false
            }
            var remoteHosts = cfg["remote_hosts"] as? [String: String] ?? [:]
            if let topologyData = fileManager.contents(atPath: NSHomeDirectory() + "/.config/tproj/topology.json"),
               let topology = try? JSONSerialization.jsonObject(with: topologyData) as? [String: Any],
               let topologyHosts = topology["hosts"] as? [[String: Any]] {
                for host in topologyHosts {
                    if let alias = host["ssh_alias"] as? String, let id = host["id"] as? String { remoteHosts[alias] = id }
                }
            }
            let directory = await runCommandAsync(NSHomeDirectory() + "/bin/tproj-msg-unified", ["directory", "--json"])
            guard directory.exitCode == 0,
                  let response = try? JSONSerialization.jsonObject(with: Data(directory.stdout.utf8)) as? [String: Any],
                  let revision = response["revision"] as? Int,
                  let canonical = response["projects"] as? [[String: Any]] else {
                statusText = "Unified directory lookup failed: \(trimmedError(directory))"
                return false
            }
            if let loadedRevision = centralDirectoryRevision, loadedRevision != revision {
                statusText = "Directory changed on another client; refresh before saving"
                return false
            }
            var payloadProjects: [[String: Any]] = []
            for index in projects.indices {
                let project = projects[index]
                if effectiveTopologyMode == "standalone" && project.type == "remote" { continue }
                let mappedHost = project.type == "remote" ? remoteHosts[project.host] : localHost
                guard let host = mappedHost, !host.isEmpty else {
                    statusText = "Unified directory host mapping missing: \(project.host)"
                    return false
                }
                let path = project.type == "remote" && !project.remotePath.isEmpty ? project.remotePath : project.path
                let existingByLocation = canonical.first {
                    ($0["host_id"] as? String) == host && ($0["path"] as? String) == path
                }
                let existingByID = project.projectID.isEmpty ? nil : canonical.first {
                    ($0["project_id"] as? String) == project.projectID
                }
                var existingIdentity: WorkspaceLocationGuard.ProjectIdentity?
                if let existingByID,
                   let id = existingByID["project_id"] as? String,
                   let existingHost = existingByID["host_id"] as? String,
                   let existingPath = existingByID["path"] as? String {
                    existingIdentity = WorkspaceLocationGuard.ProjectIdentity(
                        projectID: id, hostID: existingHost, path: existingPath
                    )
                }
                var existingLocationIdentity: WorkspaceLocationGuard.ProjectIdentity?
                if let existingByLocation,
                   let id = existingByLocation["project_id"] as? String {
                    existingLocationIdentity = WorkspaceLocationGuard.ProjectIdentity(
                        projectID: id, hostID: host, path: path
                    )
                }
                if let identityError = WorkspaceLocationGuard.projectIDError(
                    project.projectID, intendedHostID: host, intendedPath: path,
                    existingByID: existingIdentity, existingByLocation: existingLocationIdentity
                ) {
                    statusText = identityError
                    return false
                }
                let id = existingByID?["project_id"] as? String
                    ?? existingByLocation?["project_id"] as? String
                    ?? UUID().uuidString.lowercased()
                projects[index].projectID = id
                payloadProjects.append(["project_id": id, "alias": project.effectiveAlias, "host_id": host, "path": path])
            }
            let sync: [String: Any] = ["expected_revision": revision, "projects": payloadProjects]
            guard let encoded = try? JSONSerialization.data(withJSONObject: sync),
                  let text = String(data: encoded, encoding: .utf8),
                  let result = await runUnifiedCommand(text) else {
                statusText = "Unified directory sync failed"
                return false
            }
            guard result.exitCode == 0 else {
                statusText = "Unified directory sync failed: \(trimmedError(result))"
                return false
            }
            centralDirectoryRevision = revision + 1
        }
        let previousRemotes = workspaceProjects.filter { $0.type == "remote" }
        let client = remoteClientCommandPath ?? ""
        for project in projects where project.type == "remote" {
            let registration = await runCommandAsync(client, ["register", project.host, project.path,
                                                             "--alias", remoteBaseAlias(project)])
            guard registration.exitCode == 0 else {
                statusText = "Remote registration failed: \(trimmedError(registration))"
                return false
            }
        }
        // This sheet never edits enabled; retain each draft row's value even when
        // another machine has a project with the same absolute path.
        guard let error = persistWorkspaceProjects(projects, createIfMissing: false, expectedLocationSnapshot: expectedSnapshot, preserveEnabled: true) else {
            await loadWorkspaceProjects()
            let currentRemotes = workspaceProjects.filter { $0.type == "remote" }
            if fileManager.isExecutableFile(atPath: client) {
                for old in previousRemotes where !currentRemotes.contains(where: { $0.host == old.host && $0.path == old.path }) {
                    _ = await runCommandAsync(client, ["unregister", old.host, old.path])
                }
            }
            let affectedHosts = Set(previousRemotes.map(\.host)).union(currentRemotes.map(\.host))
            for host in affectedHosts.sorted() {
                let sync = await runCommandAsync(client, ["sync", host])
                guard sync.exitCode == 0 else {
                    statusText = "Saved workspace.yaml; remote sync failed: \(host): \(trimmedError(sync))"
                    return true
                }
            }
            statusText = "Saved project locations"
            return true
        }
        statusText = error
        return false
    }

    private func runUnifiedCommand(_ json: String) async -> CommandResult? {
        await withCheckedContinuation { continuation in
            DispatchQueue.global(qos: .userInitiated).async {
                let process = Process(); process.executableURL = URL(fileURLWithPath: NSHomeDirectory() + "/bin/tproj-msg-unified"); process.arguments = ["directory-sync", "--stdin"]
                let input = Pipe(), output = Pipe(), error = Pipe(); process.standardInput = input; process.standardOutput = output; process.standardError = error
                do { try process.run(); input.fileHandleForWriting.write(Data(json.utf8)); input.fileHandleForWriting.closeFile(); process.waitUntilExit(); continuation.resume(returning: CommandResult(exitCode: process.terminationStatus, stdout: String(data: output.fileHandleForReading.readDataToEndOfFile(), encoding: .utf8) ?? "", stderr: String(data: error.fileHandleForReading.readDataToEndOfFile(), encoding: .utf8) ?? "")) } catch { continuation.resume(returning: nil) }
            }
        }
    }

    func openWorkspaceYAML() {
        let path = workspacePath
        guard fileManager.fileExists(atPath: path) else {
            statusText = "workspace.yaml not found"
            return
        }
        let url = URL(fileURLWithPath: path)
        if NSWorkspace.shared.open(url) {
            statusText = "Opened workspace.yaml"
        } else {
            statusText = "Failed to open workspace.yaml"
        }
    }

    private func startMIDIIfNeeded() {
        guard midiActivator == nil else { return }
        let activator = MIDIPaneActivator()
        activator.onStatus = { [weak self] message in
            Task { @MainActor in
                self?.statusText = message
            }
        }
        activator.onLearnStateChanged = { [weak self] isLearning in
            Task { @MainActor in
                self?.isMIDILearning = isLearning
            }
        }
        activator.onJogStep = { [weak self] direction in
            Task { [weak self] in
                await self?.focusPaneByJog(direction)
            }
        }
        activator.start()
        midiActivator = activator
    }

    private func focusPaneByJog(_ direction: Int) async {
        // Cycle focus in role-major order: codex panes left->right, then claude
        // panes left->right (not tmux pane_index order). jog stays in the dev window.
        let sessionTarget = TmuxTargets.devWindow
        let list = await runCommandAsync("/usr/bin/env", ["tmux", "list-panes", "-t", sessionTarget, "-F", "#{pane_id}|#{@role}|#{pane_left}|#{pane_active}"])
        guard list.exitCode == 0 else {
            statusText = "MIDI jog failed: \(trimmedError(list))"
            return
        }

        var panes: [(paneId: String, role: String, left: Int)] = []
        var activePaneId: String?
        for line in list.stdout.split(separator: "\n", omittingEmptySubsequences: true) {
            let fields = line.split(separator: "|", omittingEmptySubsequences: false)
            guard fields.count >= 4 else { continue }
            let paneId = String(fields[0])
            let role = String(fields[1])
            guard let left = Int(fields[2].trimmingCharacters(in: .whitespaces)) else { continue }
            if fields[3] == "1" { activePaneId = paneId }
            panes.append((paneId, role, left))
        }

        let order = jogCycleOrder(panes: panes)
        guard !order.isEmpty else {
            statusText = "MIDI jog: no codex/claude panes"
            return
        }
        let nextPaneId = nextPaneInCycle(order: order, active: activePaneId, direction: direction) ?? order[0]

        let select = await runCommandAsync("/usr/bin/env", ["tmux", "select-pane", "-t", nextPaneId])
        if select.exitCode == 0 {
            statusText = direction > 0 ? "MIDI jog: next" : "MIDI jog: prev"
        } else {
            statusText = "MIDI jog failed: \(trimmedError(select))"
        }
    }

    private func shouldSendInterrupt(to role: String) -> Bool {
        if role.hasPrefix("claude") || role.hasPrefix("codex") || role.hasPrefix("terminal") {
            return true
        }
        if role.hasPrefix("agent") {
            return true
        }
        return false
    }

    private func exitCommand(for role: String) -> String? {
        if role.hasPrefix("claude") || role.hasPrefix("terminal") {
            return "exit"
        }
        if role.hasPrefix("codex") {
            return "/exit"
        }
        if role.hasPrefix("agent") {
            return "/exit"
        }
        return nil
    }

    func stopSession() async {
        isBusy = true
        defer { isBusy = false }

        let sessions = await getTprojSessions()
        guard !sessions.isEmpty else {
            statusText = "No tproj sessions found"
            liveColumns = []
            return
        }

        let workspaceSessionWasPresent = sessions.contains(TmuxTargets.session)
        let orderedActivePaths = liveColumns
            .sorted { $0.column < $1.column }
            .map { $0.projectPath.trimmingCharacters(in: .whitespacesAndNewlines) }
            .filter { !$0.isEmpty }
        let rememberedPaths = Set(orderedActivePaths)
        let shouldPersistWorkspaceSet =
            workspaceSessionWasPresent &&
            !rememberedPaths.isEmpty &&
            fileManager.fileExists(atPath: workspacePath)

        // Collect descendant PIDs before stopping (to clean up MCP servers)
        let descendantPids = await collectSessionDescendants(sessions: sessions)

        // Phase 1: Send graceful exit signals to each pane by role
        for session in sessions {
            let listResult = await runCommandAsync("/usr/bin/env", [
                "tmux", "list-panes", "-s", "-t", session, "-F", "#{pane_id}:#{@role}:#{@remote_host}"
            ])
            guard listResult.exitCode == 0 else { continue }

            let paneRoles: [(id: String, role: String)] = listResult.stdout
                .split(separator: "\n", omittingEmptySubsequences: true)
                .map(String.init)
                .compactMap { line in
                    let parts = line.split(separator: ":", maxSplits: 2, omittingEmptySubsequences: false).map(String.init)
                    // Remote panes are attachments, not agents owned by this workspace.
                    // Never forward interrupt/exit keys to the remote agent.
                    guard parts.count == 3, parts[2].isEmpty else { return nil }
                    return (id: parts[0], role: parts[1])
                }

            // Send C-c to selected interactive panes, q to yazi panes.
            for pane in paneRoles {
                if shouldSendInterrupt(to: pane.role) {
                    _ = await runCommandAsync("/usr/bin/env", ["tmux", "send-keys", "-t", pane.id, "C-c", ""])
                    logSessionSend(action: "stop-send", session: session, paneID: pane.id, role: pane.role, command: "C-c")
                } else if pane.role.hasPrefix("yazi") {
                    _ = await runCommandAsync("/usr/bin/env", ["tmux", "send-keys", "-t", pane.id, "q", ""])
                    logSessionSend(action: "stop-send", session: session, paneID: pane.id, role: pane.role, command: "q")
                }
            }

            // Brief pause for C-c to take effect
            try? await Task.sleep(nanoseconds: 300_000_000) // 0.3s

            // Send role-specific exit commands.
            for pane in paneRoles {
                if let command = exitCommand(for: pane.role) {
                    _ = await runCommandAsync("/usr/bin/env", ["tmux", "send-keys", "-t", pane.id, command, "Enter"])
                    logSessionSend(action: "stop-send", session: session, paneID: pane.id, role: pane.role, command: command)
                }
            }
        }

        // Phase 2: Poll has-session for up to 3 seconds
        let deadline = Date().addingTimeInterval(3.0)
        while Date() < deadline {
            let allGone = await withTaskGroup(of: Bool.self, returning: Bool.self) { group in
                for session in sessions {
                    group.addTask {
                        let r = await self.runCommandAsync("/usr/bin/env", ["tmux", "has-session", "-t", session])
                        return r.exitCode != 0 // true = session gone
                    }
                }
                var results: [Bool] = []
                for await result in group { results.append(result) }
                return results.allSatisfy { $0 }
            }
            if allGone { break }
            try? await Task.sleep(nanoseconds: 300_000_000) // 0.3s
        }

        // Kill crew-watcher
        _ = await runCommandAsync("/usr/bin/env", ["pkill", "-TERM", "-f", "bin/crew-watcher"])

        // Phase 3: Force kill remaining sessions
        for session in sessions {
            _ = await runCommandAsync("/usr/bin/env", ["tmux", "kill-session", "-t", session])
        }

        // Clean up surviving MCP server processes
        await killSurvivingDescendants(descendantPids)
        await cleanupOrphanedMcp()

        // Clean up dead-agents file
        try? FileManager.default.removeItem(atPath: "/tmp/tproj-dead-agents")

        liveColumns = []

        guard shouldPersistWorkspaceSet else {
            statusText = "Session stopped"
            return
        }

        // Build a lookup from workspaceProjects, update enabled flag
        var projectsByPath: [String: WorkspaceProject] = [:]
        for project in workspaceProjects {
            var updated = project
            let trimmedPath = project.path.trimmingCharacters(in: .whitespacesAndNewlines)
            updated.enabled = rememberedPaths.contains(trimmedPath)
            projectsByPath[trimmedPath] = updated
        }

        // Active projects in liveColumns order first, then inactive ones
        var updatedProjects: [WorkspaceProject] = []
        var usedPaths = Set<String>()
        for activePath in orderedActivePaths {
            if let project = projectsByPath[activePath], !usedPaths.contains(activePath) {
                updatedProjects.append(project)
                usedPaths.insert(activePath)
            }
        }
        for project in workspaceProjects {
            let trimmedPath = project.path.trimmingCharacters(in: .whitespacesAndNewlines)
            if !usedPaths.contains(trimmedPath) {
                var inactive = project
                inactive.enabled = false
                updatedProjects.append(inactive)
                usedPaths.insert(trimmedPath)
            }
        }

        if let message = persistWorkspaceProjects(updatedProjects, createIfMissing: false) {
            statusText = "Session stopped (\(message))"
        } else {
            workspaceProjects = updatedProjects
            await loadWorkspaceProjects()
            normalizeSelection()
            statusText = "Session stopped (saved startup set)"
        }
    }



    private func killSession() async {
        let sessions = await getTprojSessions()
        guard !sessions.isEmpty else { return }

        // Collect descendant PIDs before killing (to clean up MCP servers)
        let descendantPids = await collectSessionDescendants(sessions: sessions)

        // Kill crew-watcher first
        _ = await runCommandAsync("/usr/bin/env", ["pkill", "-TERM", "-f", "bin/crew-watcher"])

        // Kill all tproj sessions
        for session in sessions {
            _ = await runCommandAsync("/usr/bin/env", ["tmux", "kill-session", "-t", session])
        }

        // Clean up surviving MCP server processes
        await killSurvivingDescendants(descendantPids)
        await cleanupOrphanedMcp()

        // Clean up dead-agents file
        try? FileManager.default.removeItem(atPath: "/tmp/tproj-dead-agents")
    }

    /// Get all tmux sessions with @tproj=true tag
    private func getTprojSessions() async -> [String] {
        let result = await runCommandAsync("/usr/bin/env", [
            "tmux", "list-sessions", "-F", "#{session_name}:#{@tproj}"
        ])
        guard result.exitCode == 0 else { return [] }
        return result.stdout
            .split(separator: "\n", omittingEmptySubsequences: true)
            .map(String.init)
            .compactMap { line in
                let parts = line.split(separator: ":", maxSplits: 1, omittingEmptySubsequences: false).map(String.init)
                guard parts.count == 2, parts[1] == "true" else { return nil }
                return parts[0]
            }
    }

    /// Collect all descendant PIDs from panes of given sessions (BFS via pgrep -P)
    private func collectSessionDescendants(sessions: [String]) async -> Set<Int32> {
        var panePids: [Int32] = []
        for session in sessions {
            let result = await runCommandAsync("/usr/bin/env", [
                "tmux", "list-panes", "-s", "-t", session, "-F", "#{pane_pid}"
            ])
            guard result.exitCode == 0 else { continue }
            let pids = result.stdout
                .split(separator: "\n", omittingEmptySubsequences: true)
                .compactMap { Int32($0) }
            panePids.append(contentsOf: pids)
        }

        // BFS: collect all descendants
        var allDescendants = Set<Int32>()
        var queue = panePids
        while !queue.isEmpty {
            let current = queue.removeFirst()
            let pgrepResult = await runCommandAsync("/usr/bin/env", ["pgrep", "-P", "\(current)"])
            guard pgrepResult.exitCode == 0 else { continue }
            let children = pgrepResult.stdout
                .split(separator: "\n", omittingEmptySubsequences: true)
                .compactMap { Int32($0) }
            for child in children {
                if allDescendants.insert(child).inserted {
                    queue.append(child)
                }
            }
        }
        return allDescendants
    }

    /// Kill surviving descendant processes after session termination
    private func killSurvivingDescendants(_ pids: Set<Int32>) async {
        guard !pids.isEmpty else { return }

        for pid in pids {
            kill(pid, SIGTERM)
        }

        try? await Task.sleep(nanoseconds: 800_000_000)

        for pid in pids {
            if kill(pid, 0) == 0 {
                kill(pid, SIGKILL)
            }
        }
    }

    /// Kill orphaned MCP server processes (PPID=1, reparented to launchd)
    private func cleanupOrphanedMcp() async {
        let result = await runCommandAsync("/usr/bin/env", [
            "sh", "-c",
            "ps -eo pid=,ppid=,command= 2>/dev/null | awk '$2 == 1' | grep -E '(context7-mcp|playwright-mcp|chrome-ai-bridge|claude-in-chrome-mcp|@playwright/mcp|@upstash/context7)' | awk '{print $1}'"
        ])
        guard result.exitCode == 0 else { return }
        let orphanPids = result.stdout
            .split(separator: "\n", omittingEmptySubsequences: true)
            .compactMap { Int32($0) }
        for pid in orphanPids {
            kill(pid, SIGTERM)
        }
    }

    /// Replace all LiveColumns with fresh instances (new UUIDs) to reset macOS drag registrations.
    private func refreshColumnIdentities() {
        liveColumns = liveColumns.map {
            LiveColumn(
                column: $0.column, projectPath: $0.projectPath, hostLabel: $0.hostLabel,
                width: $0.width, left: $0.left, claudePaneIDs: $0.claudePaneIDs,
                codexPaneIDs: $0.codexPaneIDs, agentPaneIDs: $0.agentPaneIDs, agentNames: $0.agentNames,
                yaziPaneID: $0.yaziPaneID, terminalPaneID: $0.terminalPaneID
            )
        }
    }

    private func normalizeSelection() {
        let aliases = workspaceProjects.map { $0.routingAlias }
        if aliases.isEmpty {
            selectedAlias = ""
            return
        }
        if !aliases.contains(selectedAlias) {
            selectedAlias = aliases[0]
        }
    }

    private func loadWorkspaceProjects() async {
        let url = URL(fileURLWithPath: workspacePath)
        guard fileManager.fileExists(atPath: workspacePath) else {
            workspaceProjects = []
            return
        }

        let query = ".projects[]? | [(.path // \"\"),(.type // \"local\"),(.host // \"\"),(.alias // \"\"),(.enabled|tostring),((.lastActiveAt // 0)|tostring),((.keep_warm_hours // 0)|tostring),((.cdx_keep_warm_hours // 0)|tostring),(.local_path // \"\"),(.remote_path // \"\"),(.project_id // \"\")] | @tsv"
        let result = await runCommandAsync("/usr/bin/env", ["yq", "-r", query, url.path])

        guard result.exitCode == 0 else {
            let errText = trimmedError(result)
            if errText.contains("No such file or directory") && errText.contains("yq") {
                statusText = "yq not installed (brew install yq)"
            } else {
                statusText = "workspace.yaml parse error: \(errText)"
            }
            workspaceProjects = []
            return
        }

        let rows = result.stdout
            .split(separator: "\n", omittingEmptySubsequences: true)
            .map(String.init)

        var parsed: [WorkspaceProject] = []
        for (sourceOrder, row) in rows.enumerated() {
            let parts = row.split(separator: "\t", omittingEmptySubsequences: false).map(String.init)
            if parts.count < 5 { continue }

            let enabledRaw = parts[4].lowercased()
            // yq's `//` treats false as missing, so read the raw value: only an explicit false disables.
            let enabled = enabledRaw != "false"
            let lastActiveAt = parts.count > 5 ? (Int(parts[5]) ?? 0) : 0
            let parsedHours = parts.count > 6 ? (Int(parts[6]) ?? 0) : 0
            let keepWarmHours = [1, 3, 6, 12].contains(parsedHours) ? parsedHours : 0
            let parsedCdxHours = parts.count > 7 ? (Int(parts[7]) ?? 0) : 0
            let cdxKeepWarmHours = [1, 3, 6, 12].contains(parsedCdxHours) ? parsedCdxHours : 0

            parsed.append(
                WorkspaceProject(
                    projectID: parts.count > 10 ? parts[10] : "",
                    path: parts[0],
                    type: parts[1].isEmpty ? "local" : parts[1],
                    host: parts[2],
                    alias: parts[3],
                    enabled: enabled,
                    keepWarmHours: keepWarmHours,
                    cdxKeepWarmHours: cdxKeepWarmHours,
                    lastActiveAt: lastActiveAt,
                    sourceOrder: sourceOrder,
                    localPath: parts.count > 8 && !parts[8].isEmpty ? parts[8] : (parts[1] == "remote" ? "" : parts[0]),
                    remotePath: parts.count > 9 && !parts[9].isEmpty ? parts[9] : (parts[1] == "remote" ? parts[0] : "")
                )
            )
        }

        workspaceProjects = parsed.sorted { lhs, rhs in
            if lhs.lastActiveAt != rhs.lastActiveAt {
                return lhs.lastActiveAt > rhs.lastActiveAt
            }
            return lhs.effectiveAlias.localizedCaseInsensitiveCompare(rhs.effectiveAlias) == .orderedAscending
        }
        loadedLocationSnapshot = .from(parsed)
    }

    private func currentWorkspaceLocationSnapshot() -> WorkspaceProjectLocationSnapshot? {
        guard fileManager.fileExists(atPath: workspacePath) else {
            return nil
        }
        let query = ".projects[]? | [(.path // \"\"),(.type // \"local\"),(.host // \"\"),(.local_path // \"\"),(.remote_path // \"\"),(.project_id // \"\")] | @tsv"
        let result = runCommand("/usr/bin/env", ["yq", "-r", query, workspacePath])
        guard result.exitCode == 0 else { return nil }
        let entries = result.stdout.split(separator: "\n", omittingEmptySubsequences: true).map { row in
            let parts = row.split(separator: "\t", omittingEmptySubsequences: false).map(String.init)
            guard parts.count == 6 else { return [String]() }
            // Match WorkspaceProjectLocationSnapshot's field order.
            return WorkspaceLocationGuard.record(projectID: parts[5], path: parts[0], type: parts[1], host: parts[2],
                                                 localPath: parts[3], remotePath: parts[4])
        }.compactMap { $0 }
        return WorkspaceProjectLocationSnapshot(entries: WorkspaceLocationGuard.canonical(entries))
    }

    func keepWarmHours(forProjectPath path: String) -> Int {
        workspaceProjects.first { normalizedProjectKey($0.path) == normalizedProjectKey(path) }?.keepWarmHours ?? 0
    }

    func cdxKeepWarmHours(forProjectPath path: String) -> Int {
        workspaceProjects.first { normalizedProjectKey($0.path) == normalizedProjectKey(path) }?.cdxKeepWarmHours ?? 0
    }

    func setKeepWarmHours(_ hours: Int, forProjectPath path: String, codex: Bool = false) async {
        guard [0, 1, 3, 6, 12].contains(hours), !path.isEmpty else { return }
        let key = normalizedProjectKey(path)
        guard let index = workspaceProjects.firstIndex(where: { normalizedProjectKey($0.path) == key && $0.type != "remote" }) else { return }
        let previous = workspaceProjects
        if codex { workspaceProjects[index].cdxKeepWarmHours = hours }
        else { workspaceProjects[index].keepWarmHours = hours }
        // A keep-warm change must never alter which projects start: take enabled from
        // the file as it is now, not from the in-memory copy.
        if let error = persistWorkspaceProjects(withEnabledOnDisk(workspaceProjects), createIfMissing: false) {
            workspaceProjects = previous
            statusText = error
            return
        }
        await loadWorkspaceProjects()
        for column in liveColumns where normalizedProjectKey(column.projectPath) == key {
            keepWarmOutcomesByColumn[column.column] = nil
        }
        await refreshKeepWarm()
    }

    private struct KeepWarmCacheResponse: Decodable {
        let sessions: [KeepWarmSession]
    }

    private struct KeepWarmPokeResponse: Decodable {
        let result: String
        let reason: String?
    }

    private func keepWarmAPIBaseURL() -> URL? {
        let path = "\(NSHomeDirectory())/Library/Application Support/CCStatusBar/keepwarm.json"
        guard let data = try? Data(contentsOf: URL(fileURLWithPath: path)),
              let state = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
              let port = state["api_port"] as? Int,
              (1...65535).contains(port) else { return nil }
        return URL(string: "http://127.0.0.1:\(port)")
    }

    private func reportKeepWarmAPIStatus(failure: String?) {
        guard failure != keepWarmAPIFailure else { return }
        keepWarmAPIFailure = failure
        if let failure {
            NSLog("[tproj keep-warm] API unavailable; using local observations: \(failure)")
        } else {
            NSLog("[tproj keep-warm] API recovered")
        }
    }

    private func refreshKeepWarm() async {
        guard let baseURL = keepWarmAPIBaseURL() else {
            await refreshLocalCacheObservations()
            return
        }
        var request = URLRequest(url: baseURL.appendingPathComponent("api/cache"))
        request.timeoutInterval = 3
        let response: KeepWarmCacheResponse
        do {
            let (data, urlResponse) = try await URLSession.shared.data(for: request)
            guard (urlResponse as? HTTPURLResponse)?.statusCode == 200 else {
                await refreshLocalCacheObservations()
                reportKeepWarmAPIStatus(failure: "HTTP \((urlResponse as? HTTPURLResponse)?.statusCode ?? 0)")
                return
            }
            let decoder = JSONDecoder()
            decoder.dateDecodingStrategy = .secondsSince1970
            response = try decoder.decode(KeepWarmCacheResponse.self, from: data)
        } catch {
            await refreshLocalCacheObservations()
            let failure = error as NSError
            reportKeepWarmAPIStatus(failure: "\(failure.domain) \(failure.code)")
            return
        }

        reportKeepWarmAPIStatus(failure: nil)

        // Bind each API tty to exactly one live local Claude pane. Neither an
        // ambiguous tty nor a stale/dead pane is allowed to choose a column.
        let paneResult = await runCommandAsync("/usr/bin/env", [
            "tmux", "list-panes", "-t", "=\(TmuxTargets.devWindow)",
            "-F", "#{pane_id}|#{pane_tty}|#{@role}|#{pane_dead}"
        ])
        guard paneResult.exitCode == 0 else {
            keepWarmSessionsByColumn = [:]
            NSLog("[tproj keep-warm] tmux pane lookup failed")
            return
        }
        var columnsByTTY: [String: Set<Int>] = [:]
        for line in paneResult.stdout.split(separator: "\n") {
            let parts = line.split(separator: "|", omittingEmptySubsequences: false).map(String.init)
            guard parts.count == 4, parts[2].hasPrefix("claude-p"), parts[3] == "0", !parts[1].isEmpty else { continue }
            for column in liveColumns where column.hostLabel == "local" && column.claudePaneIDs.contains(parts[0]) {
                columnsByTTY[parts[1], default: []].insert(column.column)
            }
        }
        let sessionsByTTY = Dictionary(grouping: response.sessions.compactMap { session -> (String, KeepWarmSession)? in
            guard let tty = session.tty, !tty.isEmpty else { return nil }
            return (tty, session)
        }, by: { $0.0 })
        var mapped: [Int: KeepWarmSession] = [:]
        for (tty, columns) in columnsByTTY where columns.count == 1 {
            guard let matches = sessionsByTTY[tty], matches.count == 1,
                  let column = columns.first else { continue }
            mapped[column] = matches[0].1
        }
        if mapped.isEmpty, !response.sessions.isEmpty {
            NSLog("[tproj keep-warm] no unique live Claude tty matches")
        }
        // The CCSB list can be healthy yet omit a Claude session observed by
        // this app. Fill only those gaps with local, display-only observations.
        await refreshLocalCacheObservations()
        // CCSB owns tty and pokeable; a time CCSB lacks (it can miss the last user
        // prompt of a session it started watching late) is filled from this app's
        // own observer, so the display and the keep-warm window match statusline.
        keepWarmSessionsByColumn.merge(mapped) { local, api in
            KeepWarmSession(tty: api.tty,
                            cacheExpiresAt: api.cacheExpiresAt ?? local.cacheExpiresAt,
                            lastUserPromptAt: api.lastUserPromptAt ?? local.lastUserPromptAt,
                            pokeable: api.pokeable,
                            recacheTokensIfCold: api.recacheTokensIfCold ?? local.recacheTokensIfCold)
        }

        for column in liveColumns where column.hostLabel == "local" {
            guard mapped[column.column] != nil, let session = keepWarmSessionsByColumn[column.column],
                  let tty = session.tty,
                  let expiry = session.cacheExpiresAt else { continue }
            let hours = keepWarmHours(forProjectPath: column.projectPath)
            guard KeepWarmDecision.shouldPoke(session: session, now: Date(), hours: hours),
                  keepWarmAttemptedExpiryByTTY[tty] != expiry else { continue }
            await sendKeepWarmPoke(tty: tty, expiry: expiry, column: column.column, baseURL: baseURL)
        }
    }

    private func refreshLocalCacheObservations() async {
        let paneResult = await runCommandAsync("/usr/bin/env", [
            "tmux", "list-panes", "-t", "=\(TmuxTargets.devWindow)",
            "-F", "#{pane_id}|#{pane_tty}|#{pane_dead}|#{pane_pid}|#{@role}|#{@alias}|#S"
        ])
        guard paneResult.exitCode == 0 else {
            keepWarmSessionsByColumn = [:]
            claudeCacheObservationsByColumn = [:]
            codexCacheStatesByColumn = [:]
            return
        }
        let directory = URL(fileURLWithPath: NSHomeDirectory())
            .appendingPathComponent(".local/state/tproj/cc-cache", isDirectory: true)
        let files = (try? FileManager.default.contentsOfDirectory(at: directory,
            includingPropertiesForKeys: [.isRegularFileKey], options: [.skipsHiddenFiles])) ?? []
        let observations = files.filter { $0.pathExtension == "json" }.compactMap { file -> ClaudeCacheObservation? in
            guard (try? file.resourceValues(forKeys: [.isRegularFileKey]).isRegularFile) == true,
                  let data = try? Data(contentsOf: file) else { return nil }
            return try? ClaudeCacheObservation.decode(data)
        }
        let now = Date()
        var candidates: [Int: [KeepWarmSession]] = [:]
        var claudeObservationCandidates: [Int: [ClaudeCacheObservation]] = [:]
        for line in paneResult.stdout.split(separator: "\n") {
            let parts = line.split(separator: "|", omittingEmptySubsequences: false).map(String.init)
            guard parts.count == 7, parts[2] == "0", let pid = Int(parts[3]),
                  parts[6] == TmuxTargets.session else { continue }
            let columns = liveColumns.filter {
                $0.hostLabel == "local" && $0.claudePaneIDs.contains(parts[0])
            }
            guard columns.count == 1, let column = columns.first else { continue }
            let matches = observations.filter {
                $0.matches(paneID: parts[0], tty: parts[1], panePID: pid,
                           role: parts[4], alias: parts[5], ownerSession: parts[6], now: now)
            }
            guard matches.count == 1 else { continue }
            candidates[column.column, default: []].append(matches[0].displaySession)
            claudeObservationCandidates[column.column, default: []].append(matches[0])
        }
        keepWarmSessionsByColumn = candidates.compactMapValues { sessions in
            sessions.count == 1 ? sessions[0] : nil
        }
        claudeCacheObservationsByColumn = claudeObservationCandidates.compactMapValues { observations in
            observations.count == 1 ? observations[0] : nil
        }

        await refreshCodexCacheStates()
    }

    private func refreshCodexCacheStates() async {
        guard let launch = runtimeLaunchCommand(commandName: "tproj-codex-cache-state", arguments: ["list"])
                ?? fallbackLaunchCommand(commandName: "tproj-codex-cache-state", arguments: ["list"]) else {
            codexCacheStatesByColumn = [:]
            return
        }
        let result = await runCommandAsync(launch.launchPath, launch.arguments)
        guard result.exitCode == 0,
              let states = try? CodexPaneCacheState.decodeMap(Data(result.stdout.utf8)) else {
            codexCacheStatesByColumn = [:]
            return
        }
        var mapped: [Int: CodexPaneCacheState] = [:]
        var paneIDs: [Int: String] = [:]
        for column in liveColumns where column.hostLabel == "local" && column.codexPaneIDs.count == 1 {
            let paneID = column.codexPaneIDs[0]
            if let state = states[paneID] {
                mapped[column.column] = state
                paneIDs[column.column] = paneID
            }
        }
        codexCacheStatesByColumn = mapped
        codexPaneIDByColumn = paneIDs

        let now = Date()
        for column in liveColumns where column.hostLabel == "local" {
            guard let state = mapped[column.column],
                  state.shouldAutoPoke(hours: cdxKeepWarmHours(forProjectPath: column.projectPath), now: now),
                  !codexAutoPokeInFlight.contains(column.column),
                  // A refused send (typing, still active) is retried after 5 minutes,
                  // not every 30s tick: each attempt runs tproj-msg --status, which
                  // makes many tmux calls and can stall the server.
                  (codexPokeOutcomesByColumn[column.column].map { now.timeIntervalSince($0.at) > 300 } ?? true)
            else { continue }
            codexAutoPokeInFlight.insert(column.column)
            await pokeCodex(column: column)
            codexAutoPokeInFlight.remove(column.column)
        }
    }

    /// Manual Codex Poke. The helper re-checks turn state, log quiet time and prompt
    /// state at send time and refuses with a reason, so a stale menu cannot misfire.
    func pokeCodex(column: LiveColumn) async {
        guard let paneID = codexPaneIDByColumn[column.column],
              let launch = runtimeLaunchCommand(commandName: "tproj-codex-cache-state", arguments: ["poke", paneID])
                ?? fallbackLaunchCommand(commandName: "tproj-codex-cache-state", arguments: ["poke", paneID]) else {
            codexPokeOutcomesByColumn[column.column] = KeepWarmPokeOutcome(at: Date(), result: "unavailable")
            return
        }
        let result = await runCommandAsync(launch.launchPath, launch.arguments)
        let reason = (try? JSONSerialization.jsonObject(with: Data(result.stdout.utf8)) as? [String: Any])?["reason"] as? String
        codexPokeOutcomesByColumn[column.column] = KeepWarmPokeOutcome(
            at: Date(), result: result.exitCode == 0 ? "sent" : "skipped: \(reason ?? "refused")")
        await refreshCodexCacheStates()
    }

    private func sendKeepWarmPoke(tty: String, expiry: Date, column: Int, baseURL: URL) async {
        // Reserve this expiry before awaiting HTTP so a concurrent menu refresh
        // cannot issue the same poke twice. Transport errors release it for retry.
        keepWarmAttemptedExpiryByTTY[tty] = expiry
        var request = URLRequest(url: baseURL.appendingPathComponent("api/poke"))
        request.httpMethod = "POST"
        request.timeoutInterval = 3
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try? JSONSerialization.data(withJSONObject: ["tty": tty])
        do {
            let (data, _) = try await URLSession.shared.data(for: request)
            let response = try JSONDecoder().decode(KeepWarmPokeResponse.self, from: data)
            if response.result == "sent" || response.result == "skipped" {
                let detail = response.result == "sent" ? "sent" : "skipped: \(response.reason ?? "unknown")"
                keepWarmOutcomesByColumn[column] = KeepWarmPokeOutcome(at: Date(), result: detail)
            } else {
                keepWarmAttemptedExpiryByTTY[tty] = nil
                keepWarmOutcomesByColumn[column] = KeepWarmPokeOutcome(at: Date(), result: "error")
                NSLog("[tproj keep-warm] unexpected poke response")
            }
        } catch {
            keepWarmAttemptedExpiryByTTY[tty] = nil
            keepWarmOutcomesByColumn[column] = KeepWarmPokeOutcome(at: Date(), result: "error")
            NSLog("[tproj keep-warm] poke request failed")
        }
    }

    func pokeLocalKeepWarm(column: LiveColumn) async {
        guard column.hostLabel == "local",
              let observation = claudeCacheObservationsByColumn[column.column],
              let launch = runtimeLaunchCommand(commandName: "tproj-cc-poke",
                                                arguments: [observation.sessionID, "--pane", observation.paneID])
                  ?? fallbackLaunchCommand(commandName: "tproj-cc-poke",
                                           arguments: [observation.sessionID, "--pane", observation.paneID]) else {
            keepWarmOutcomesByColumn[column.column] = KeepWarmPokeOutcome(at: Date(), result: "unavailable")
            return
        }
        let result = await runCommandAsync(launch.launchPath, launch.arguments)
        keepWarmOutcomesByColumn[column.column] = KeepWarmPokeOutcome(
            at: Date(), result: result.exitCode == 0 ? "sent" : "refused")
    }

    // MARK: - Role mode (per-project .local/role-mode.json)

    // Normalize a project path for use as the roleModeStatuses dictionary key.
    // workspace.yaml paths and tmux projectPath tags may differ in form (tilde
    // vs. absolute), so both the loader and the lookup normalize identically.
    private func normalizedProjectKey(_ path: String) -> String {
        (path as NSString).expandingTildeInPath
    }

    private func roleModeKey(_ path: String, host: String?) -> String {
        let key = normalizedProjectKey(path)
        guard let host, !host.isEmpty else { return key }
        return "remote|\(host)|\(key)"
    }

    private var roleModeRouterPath: String {
        "\(NSHomeDirectory())/bin/model-role-router"
    }

    // Current mode for a project; collab when unknown.
    func roleMode(forProjectPath path: String, host: String? = nil) -> RoleMode {
        guard !path.isEmpty else { return .collab }
        return roleModeStatuses[roleModeKey(path, host: host)]?.mode ?? .collab
    }

    // Which side leads a project ("cc" / "cdx" / "" when unknown).
    func roleModeLead(forProjectPath path: String, host: String? = nil) -> String {
        guard !path.isEmpty else { return "" }
        return roleModeStatuses[roleModeKey(path, host: host)]?.lead ?? ""
    }

    // User-selected conversation side. When unset, preserve the previous UI
    // behaviour by following the router's derived role lead.
    func roleModeMain(forProjectPath path: String, host: String? = nil) -> String {
        guard !path.isEmpty else { return "" }
        let status = roleModeStatuses[roleModeKey(path, host: host)]
        return roleModeConversationMain(
            mode: status?.mode ?? .collab,
            main: status?.main ?? "",
            lead: status?.lead ?? ""
        )
    }

    func weeklyPaceBalance() -> WeeklyPaceBalance? {
        CodexBarPace.balance(snapshots: weeklyPaceSnapshots, now: Date())
    }

    private static func cachedFableSnapshot(defaults: UserDefaults = .standard, now: Date = Date()) -> WeeklyPaceSnapshot? {
        guard defaults.object(forKey: FableCacheKey.capturedAt) != nil,
              defaults.object(forKey: FableCacheKey.resetsAt) != nil,
              defaults.object(forKey: FableCacheKey.usedPercent) != nil,
              defaults.object(forKey: FableCacheKey.windowMinutes) != nil else { return nil }

        let capturedAt = Date(timeIntervalSince1970: defaults.double(forKey: FableCacheKey.capturedAt))
        let resetsAt = Date(timeIntervalSince1970: defaults.double(forKey: FableCacheKey.resetsAt))
        let usedPercent = defaults.double(forKey: FableCacheKey.usedPercent)
        let windowMinutes = defaults.integer(forKey: FableCacheKey.windowMinutes)
        guard capturedAt <= now.addingTimeInterval(5 * 60),
              resetsAt > now,
              windowMinutes > 0,
              (0...100).contains(usedPercent) else { return nil }
        return WeeklyPaceSnapshot(
            provider: "fable",
            capturedAt: capturedAt,
            resetsAt: resetsAt,
            usedPercent: usedPercent,
            windowMinutes: windowMinutes
        )
    }

    private static func cacheFableSnapshot(_ snapshot: WeeklyPaceSnapshot, defaults: UserDefaults = .standard) {
        defaults.set(snapshot.capturedAt.timeIntervalSince1970, forKey: FableCacheKey.capturedAt)
        defaults.set(snapshot.resetsAt.timeIntervalSince1970, forKey: FableCacheKey.resetsAt)
        defaults.set(snapshot.usedPercent, forKey: FableCacheKey.usedPercent)
        defaults.set(snapshot.windowMinutes, forKey: FableCacheKey.windowMinutes)
    }

    private func refreshWeeklyPaceSnapshots() async {
        let historyRoot = "\(NSHomeDirectory())/Library/Application Support/com.steipete.codexbar/history"
        let history = await Task.detached(priority: .utility) {
            var result: [String: WeeklyPaceSnapshot] = [:]
            var session: WeeklyPaceSnapshot?
            for provider in ["codex", "claude"] {
                let url = URL(fileURLWithPath: "\(historyRoot)/\(provider).json")
                guard let data = try? Data(contentsOf: url) else { continue }
                if let snapshot = CodexBarPace.latestWeeklySnapshot(from: data, provider: provider) {
                    result[provider] = snapshot
                }
                if provider == "claude" {
                    session = CodexBarPace.latestSessionSnapshot(from: data, provider: "claude")
                }
            }
            return (result, session)
        }.value
        var snapshots = history.0
        if ccSessionSnapshot != history.1 { ccSessionSnapshot = history.1 }
        if let fable = weeklyPaceSnapshots["fable"], fable.resetsAt > Date() {
            snapshots["fable"] = fable
        }
        if snapshots != weeklyPaceSnapshots {
            weeklyPaceSnapshots = snapshots
        }
        let codexBarCLI = "/Applications/CodexBar.app/Contents/Helpers/CodexBarCLI"
        if fileManager.isExecutableFile(atPath: codexBarCLI) {
            let result = await runCommandAsync(
                codexBarCLI,
                ["usage", "--provider", "claude", "--format", "json", "--no-color", "--log-level", "warning"]
            )
            if result.exitCode == 0,
               let data = result.stdout.data(using: .utf8),
               let fable = CodexBarPace.latestScopedWeeklySnapshot(
                   fromCodexBarCLI: data,
                   id: "claude-weekly-scoped-fable",
                   provider: "fable"
               ) {
                snapshots["fable"] = fable
                Self.cacheFableSnapshot(fable)
            }
        }
        if snapshots != weeklyPaceSnapshots {
            weeklyPaceSnapshots = snapshots
        }
        guard let stateData = CodexBarPace.encodedNoticeState(snapshots: snapshots, now: Date()) else { return }
        let statePath = weeklyPaceStatePath
        await Task.detached(priority: .utility) {
            let manager = FileManager.default
            let url = URL(fileURLWithPath: statePath)
            do {
                try manager.createDirectory(
                    at: url.deletingLastPathComponent(),
                    withIntermediateDirectories: true,
                    attributes: [.posixPermissions: 0o700]
                )
                try stateData.write(to: url, options: .atomic)
                try manager.setAttributes([.posixPermissions: 0o600], ofItemAtPath: statePath)
            } catch {
                // Usage telemetry is optional. A write failure must not affect GUI operation.
            }
        }.value
    }

    // Ask the router on the machine that runs each project so mode
    // AND lead come from the single derived source. The router spawns a small
    // process, so the calls run off the main thread (runCommandAsync dispatches
    // to a background queue) and in parallel; cheap enough to run on the refresh
    // path and a light poll so an external `tproj-role` change surfaces within a
    // few seconds.
    private func loadRoleModes() async {
        var requests: [String: (path: String, host: String?)] = [:]
        for project in workspaceProjects where project.enabled {
            let path = project.path.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !path.isEmpty else { continue }
            let host = project.type == "remote" ? project.host : nil
            requests[roleModeKey(path, host: host)] = (path, host)
        }
        // A live column is still eligible even if its saved enabled flag is false.
        for column in liveColumns where !column.projectPath.isEmpty {
            let host = column.hostLabel.hasPrefix("remote@")
                ? String(column.hostLabel.dropFirst("remote@".count)) : nil
            requests[roleModeKey(column.projectPath, host: host)] = (column.projectPath, host)
        }
        let query = NSHomeDirectory() + "/bin/tproj-role-query"
        guard fileManager.isExecutableFile(atPath: query) else { return }
        // Reserve each key before suspending: watcher/manual refreshes cannot
        // start the same query while a periodic batch is awaiting its children.
        let due = requests.filter { roleQuerySchedule.begin($0.key) }
        let previousStatuses = roleModeStatuses
        await withTaskGroup(of: (String, RoleModeStatus?).self) { group in
            for (key, request) in due {
                group.addTask { [weak self] in
                    guard let self else { return (key, nil) }
                    let result: CommandResult
                    if let host = request.host, !host.isEmpty {
                        result = await self.runCommandAsync(NSHomeDirectory() + "/bin/tproj-remote-client",
                                                            ["mode-status", host, request.path])
                    } else {
                        result = await self.runCommandAsync(query, ["--project", request.path])
                    }
                    guard result.exitCode == 0 else { return (key, nil) }
                    return (key, RoleMode.parseStatus(Data(result.stdout.utf8)))
                }
            }
            for await (key, status) in group {
                roleQuerySchedule.finish(key, succeeded: status != nil,
                                         interval: due[key]?.host == nil ? 3 : 15)
                if let status {
                    staleRoleModeKeys.remove(key)
                    roleModeStatuses[key] = status
                } else {
                    staleRoleModeKeys.insert(key)
                }
            }
        }
        if previousStatuses != roleModeStatuses {
            // The pane backgrounds mark the main side, and nothing else notices when
            // this file changes: the pane-bg hooks are all tmux geometry events, and a
            // mode declared from the CLI or by an agent fires none of them. setRoleMode
            // below already syncs its own writes, so this is what covers everyone
            // else's -- and because a GUI write updates the dictionary first, the poll
            // that follows it sees no difference and does not sync twice.
            await syncPaneBackgrounds()
        }
    }

    func roleQueryHasValue(path: String, host: String? = nil) -> Bool {
        roleModeStatuses[roleModeKey(path, host: host)] != nil
    }

    func roleQueryIsStale(path: String, host: String? = nil) -> Bool {
        staleRoleModeKeys.contains(roleModeKey(path, host: host))
    }

    private func syncPaneBackgrounds() async {
        let arguments = ["sync", "--session", TmuxTargets.session, "--fast"]
        guard let sync = runtimeLaunchCommand(commandName: "tproj-pane-bg", arguments: arguments)
            ?? fallbackLaunchCommand(commandName: "tproj-pane-bg", arguments: arguments) else { return }
        _ = await runCommandAsync(sync.launchPath, sync.arguments)
    }

    // Set mode and the user's preferred conversation side through the canonical
    // router. The preference is display/navigation state only; role authority
    // continues to come from the router's independently derived `lead`.
    func setRoleMode(_ mode: RoleMode, main: String, forProjectPath path: String, host: String? = nil) async {
        let trimmed = path.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return }
        let key = roleModeKey(trimmed, host: host)
        let previous = roleModeStatuses[key] ?? RoleModeStatus(mode: .collab, lead: "")
        let mainValue = (main == "cc" || main == "cdx") ? main : ""
        roleModeStatuses[key] = RoleModeStatus(mode: mode, lead: previous.lead, main: mainValue)

        let result: CommandResult
        if let host, !host.isEmpty {
            result = await runCommandAsync(NSHomeDirectory() + "/bin/tproj-remote-client",
                                           ["mode-set", host, trimmed, mode.rawValue,
                                            mainValue.isEmpty ? "derived" : mainValue])
        } else {
            result = await runCommandAsync(roleModeRouterPath,
                                           roleModeSetArguments(mode: mode, main: mainValue, projectPath: key))
        }
        guard result.exitCode == 0 else {
            roleModeStatuses[key] = previous
            statusText = "Role mode write failed: \(trimmedError(result))"
            return
        }
        let status = RoleMode.parseStatus(Data(result.stdout.utf8))
        if status.mode == .collab && status.lead.isEmpty && status.main.isEmpty {
            roleModeStatuses[key] = nil
        } else {
            roleModeStatuses[key] = status
        }
        await syncPaneBackgrounds()
    }

    private func loadLiveColumns() {
        let format = "#{@column}|#{@role}|#{@project}|#{@remote_host}|#{@remote_path}|#{pane_width}|#{pane_left}|#{pane_id}"
        let result = runCommand("/usr/bin/env", ["tmux", "list-panes", "-t", TmuxTargets.devWindow, "-F", format])
        applyLiveColumnsResult(result)
    }

    private func loadLiveColumnsAsync() async {
        let format = "#{@column}|#{@role}|#{@project}|#{@remote_host}|#{@remote_path}|#{pane_width}|#{pane_left}|#{pane_id}"
        let result = await runCommandAsync("/usr/bin/env", ["tmux", "list-panes", "-t", TmuxTargets.devWindow, "-F", format])
        applyLiveColumnsResult(result)
    }

    private func applyLiveColumnsResult(_ result: CommandResult) {
        guard result.exitCode == 0 else {
            liveColumns = []
            return
        }

        struct Builder {
            var column: Int
            var projectPath: String = ""
            var hostLabel: String = "local"
            var width: Int = 0
            var left: Int = Int.max
            var claudePaneIDs: [String] = []
            var codexPaneIDs: [String] = []
            var agentPaneIDs: [String] = []
            var agentNames: [String] = []
            var yaziPaneID: String?
            var terminalPaneID: String?
        }

        var grouped: [Int: Builder] = [:]

        let lines = result.stdout.split(separator: "\n", omittingEmptySubsequences: true).map(String.init)
        for line in lines {
            let parts = line.split(separator: "|", omittingEmptySubsequences: false).map(String.init)
            if parts.count < 8 { continue }

            guard let col = Int(parts[0]), col > 0 else { continue }
            let role = parts[1]
            let project = parts[2]
            let remoteHost = parts[3]
            let remotePath = parts[4]
            let width = Int(parts[5]) ?? 0
            let left = Int(parts[6]) ?? Int.max
            let paneID = parts[7]
            let isPrimaryPane = role.hasPrefix("claude-p") || role.hasPrefix("codex-p")

            var entry = grouped[col] ?? Builder(column: col)
            if width > 0 { entry.width = width }
            if isPrimaryPane, left < entry.left { entry.left = left }

            // Keep column identity tied to claude/codex panes to avoid stale yazi/term metadata overriding UI.
            if isPrimaryPane || entry.projectPath.isEmpty {
                let isRemote = project.hasPrefix("ssh://") || !remoteHost.isEmpty || !remotePath.isEmpty
                if isRemote {
                    entry.hostLabel = remoteHost.isEmpty ? "remote" : "remote@\(remoteHost)"
                    if !remotePath.isEmpty {
                        entry.projectPath = remotePath
                    } else if project.hasPrefix("ssh://") {
                        let stripped = project.replacingOccurrences(of: "ssh://", with: "")
                        if let slash = stripped.firstIndex(of: "/") {
                            entry.projectPath = "/" + stripped[slash...].dropFirst()
                        }
                    }
                } else {
                    entry.hostLabel = "local"
                    entry.projectPath = project
                }
            }

            if role.hasPrefix("claude-p"), !entry.claudePaneIDs.contains(paneID) {
                entry.claudePaneIDs.append(paneID)
            }
            if role.hasPrefix("codex-p"), !entry.codexPaneIDs.contains(paneID) {
                entry.codexPaneIDs.append(paneID)
            }
            if role.hasPrefix("agent-p"), !entry.agentPaneIDs.contains(paneID) {
                entry.agentPaneIDs.append(paneID)
                let agentPrefix = "agent-p\(col)-"
                if role.hasPrefix(agentPrefix) {
                    let agentName = String(role.dropFirst(agentPrefix.count))
                    if !agentName.isEmpty, !entry.agentNames.contains(agentName) {
                        entry.agentNames.append(agentName)
                    }
                }
            }
            if role.hasPrefix("yazi-p") { entry.yaziPaneID = paneID }
            if role.hasPrefix("terminal-p") { entry.terminalPaneID = paneID }

            grouped[col] = entry
        }

        let newData = grouped
            .values
            .sorted(by: {
                if $0.left != $1.left { return $0.left < $1.left }
                return $0.column < $1.column
            })
            .map {
                LiveColumn(
                    column: $0.column,
                    projectPath: $0.projectPath,
                    hostLabel: $0.hostLabel,
                    width: $0.width,
                    left: $0.left == Int.max ? 0 : $0.left,
                    claudePaneIDs: $0.claudePaneIDs,
                    codexPaneIDs: $0.codexPaneIDs,
                    agentPaneIDs: $0.agentPaneIDs,
                    agentNames: $0.agentNames,
                    yaziPaneID: $0.yaziPaneID,
                    terminalPaneID: $0.terminalPaneID
                )
            }

        // Merge: match by projectPath to preserve existing UUIDs (stable SwiftUI identity)
        var used = Set<UUID>()
        var merged: [LiveColumn] = []
        for data in newData {
            if !data.projectPath.isEmpty,
               var existing = liveColumns.first(where: {
                   $0.projectPath == data.projectPath && !used.contains($0.id)
               }) {
                used.insert(existing.id)
                existing.column = data.column
                existing.hostLabel = data.hostLabel
                existing.width = data.width
                existing.left = data.left
                existing.claudePaneIDs = data.claudePaneIDs
                existing.codexPaneIDs = data.codexPaneIDs
                existing.agentPaneIDs = data.agentPaneIDs
                existing.agentNames = data.agentNames
                existing.yaziPaneID = data.yaziPaneID
                existing.terminalPaneID = data.terminalPaneID
                merged.append(existing)
            } else {
                merged.append(data)
            }
        }
        liveColumns = merged
    }

    private func normalizeColumnsByVisualOrderAsync() async -> Bool {
        let result = await runCommandAsync(
            "/usr/bin/env",
            ["tmux", "list-panes", "-t", TmuxTargets.devWindow, "-F", "#{pane_id}|#{pane_left}|#{@column}|#{@role}"]
        )
        guard result.exitCode == 0 else { return false }

        struct Row {
            var paneID: String
            var left: Int
            var column: Int
            var role: String
        }

        let rows: [Row] = result.stdout
            .split(separator: "\n", omittingEmptySubsequences: true)
            .map(String.init)
            .compactMap { line in
                let parts = line.split(separator: "|", omittingEmptySubsequences: false).map(String.init)
                guard parts.count >= 4,
                      let left = Int(parts[1]),
                      let column = Int(parts[2]),
                      column > 0 else {
                    return nil
                }
                return Row(paneID: parts[0], left: left, column: column, role: parts[3])
            }

        guard !rows.isEmpty else { return false }

        var leftByColumn: [Int: Int] = [:]
        for row in rows where row.role.hasPrefix("claude-p") || row.role.hasPrefix("codex-p") {
            let cur = leftByColumn[row.column] ?? Int.max
            if row.left < cur {
                leftByColumn[row.column] = row.left
            }
        }
        if leftByColumn.isEmpty {
            for row in rows {
                let cur = leftByColumn[row.column] ?? Int.max
                if row.left < cur {
                    leftByColumn[row.column] = row.left
                }
            }
        }

        let orderedColumns = leftByColumn.keys.sorted { (leftByColumn[$0] ?? Int.max) < (leftByColumn[$1] ?? Int.max) }
        guard !orderedColumns.isEmpty else { return false }

        var remap: [Int: Int] = [:]
        for (idx, oldCol) in orderedColumns.enumerated() {
            remap[oldCol] = idx + 1
        }

        var ok = true
        for row in rows {
            guard let newCol = remap[row.column] else { continue }

            if newCol != row.column {
                let c = await runCommandAsync("/usr/bin/env", ["tmux", "set-option", "-pt", row.paneID, "@column", "\(newCol)"])
                if c.exitCode != 0 { ok = false }
            }

            let newRole = remappedRoleColumnSuffix(row.role, remap: remap)
            if newRole != row.role {
                let r = await runCommandAsync("/usr/bin/env", ["tmux", "set-option", "-pt", row.paneID, "@role", newRole])
                if r.exitCode != 0 { ok = false }
            }
        }
        return ok
    }

    private func remappedRoleColumnSuffix(_ role: String, remap: [Int: Int]) -> String {
        let pattern = "^(.*-p)(\\d+)(.*)$"
        guard let regex = try? NSRegularExpression(pattern: pattern) else { return role }
        let range = NSRange(role.startIndex..<role.endIndex, in: role)
        guard let match = regex.firstMatch(in: role, options: [], range: range),
              match.numberOfRanges == 4,
              let prefixRange = Range(match.range(at: 1), in: role),
              let numberRange = Range(match.range(at: 2), in: role),
              let suffixRange = Range(match.range(at: 3), in: role),
              let old = Int(role[numberRange]),
              let mapped = remap[old] else {
            return role
        }
        return "\(role[prefixRange])\(mapped)\(role[suffixRange])"
    }

    private func listWorkspacePanesAsync() async -> [PaneInfo] {
        await tmux.listPanes()
    }

    private func paneID(forRole role: String, panes: [PaneInfo]) -> String? {
        panes.first(where: { $0.role == role })?.paneID
    }

    private func relocatePaneAboveCodexAsync(paneID: String, codexPaneID: String) async -> Bool {
        let create = await runCommandAsync("/usr/bin/env", ["tmux", "split-window", "-v", "-b", "-t", codexPaneID, "-c", "/tmp", "-l", "25%", "-P", "-F", "#{pane_id}"])
        guard create.exitCode == 0 else { return false }
        let placeholder = create.stdout.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !placeholder.isEmpty else { return false }
        let swap = await runCommandAsync("/usr/bin/env", ["tmux", "swap-pane", "-s", paneID, "-t", placeholder])
        _ = await runCommandAsync("/usr/bin/env", ["tmux", "kill-pane", "-t", placeholder])
        return swap.exitCode == 0
    }

    private func swapProjectTagsAsync(
        sourceColumn: Int, targetColumn: Int,
        sourceProject: String, sourceRemoteHost: String, sourceRemotePath: String,
        targetProject: String, targetRemoteHost: String, targetRemotePath: String
    ) async {
        let panes = await listWorkspacePanesAsync()
        for pane in panes {
            guard let col = pane.column, col == sourceColumn || col == targetColumn else { continue }
            if col == sourceColumn {
                // Pane at source position -> should now reflect target's project data
                _ = await tmux.setOption("@project", targetProject, pane: pane.paneID)
                _ = await tmux.setOption("@remote_host", targetRemoteHost, pane: pane.paneID)
                _ = await tmux.setOption("@remote_path", targetRemotePath, pane: pane.paneID)
            } else {
                // Pane at target position -> should now reflect source's project data
                _ = await tmux.setOption("@project", sourceProject, pane: pane.paneID)
                _ = await tmux.setOption("@remote_host", sourceRemoteHost, pane: pane.paneID)
                _ = await tmux.setOption("@remote_path", sourceRemotePath, pane: pane.paneID)
            }
        }
    }

    private func hostForColumn(_ column: LiveColumn) -> String? {
        guard column.hostLabel != "local" else { return nil }
        if let project = workspaceProjects.first(where: { $0.path == column.projectPath }) {
            let host = project.host.trimmingCharacters(in: .whitespacesAndNewlines)
            if !host.isEmpty { return host }
        }
        if column.hostLabel.hasPrefix("remote@") {
            return String(column.hostLabel.dropFirst("remote@".count))
        }
        return nil
    }

    /// The projects with `enabled` as workspace.yaml currently has it (a project the file lacks is unchanged).
    private func withEnabledOnDisk(_ projects: [WorkspaceProject]) -> [WorkspaceProject] {
        let result = runCommand("/usr/bin/env", ["yq", "-r", ".projects[]? | [(.path // \"\"),(.enabled|tostring)] | @tsv", workspacePath])
        guard result.exitCode == 0 else { return projects }
        var onDisk: [String: Bool] = [:]
        for row in result.stdout.split(separator: "\n") {
            let parts = row.split(separator: "\t", omittingEmptySubsequences: false).map(String.init)
            if parts.count == 2 { onDisk[normalizedProjectKey(parts[0])] = parts[1] != "false" }
        }
        return projects.map { project in
            var copy = project
            if let enabled = onDisk[normalizedProjectKey(project.path)] { copy.enabled = enabled }
            return copy
        }
    }

    // Shared with bin/lib/tproj-workspace-lock.sh and tproj-mru-tracker.
    // macOS does not ship flock(1), so the lock is an atomic mkdir directory
    // beside workspace.yaml.  The snapshot check remains inside the lock so a
    // concurrent writer cannot pass validation and then overwrite its update.
    private func acquireWorkspaceLock(timeout: TimeInterval = 5) -> URL? {
        let lockURL = URL(fileURLWithPath: "\(workspacePath).lock")
        let deadline = Date().addingTimeInterval(timeout)
        while true {
            do {
                try fileManager.createDirectory(at: lockURL, withIntermediateDirectories: false)
                let pid = "\(ProcessInfo.processInfo.processIdentifier)\n"
                try? pid.write(to: lockURL.appendingPathComponent("pid"), atomically: true, encoding: .utf8)
                return lockURL
            } catch {
                let pidURL = lockURL.appendingPathComponent("pid")
                if let text = try? String(contentsOf: pidURL, encoding: .utf8),
                   let pid = Int32(text.trimmingCharacters(in: .whitespacesAndNewlines)),
                   kill(pid, 0) != 0 && errno == ESRCH {
                    try? fileManager.removeItem(at: lockURL)
                    continue
                }
                guard Date() < deadline else { return nil }
                Thread.sleep(forTimeInterval: 0.05)
            }
        }
    }

    private func releaseWorkspaceLock(_ lockURL: URL) {
        try? fileManager.removeItem(at: lockURL)
    }

    private func persistWorkspaceProjects(_ projects: [WorkspaceProject], createIfMissing: Bool, expectedLocationSnapshot: WorkspaceProjectLocationSnapshot? = nil, preserveEnabled: Bool = false) -> String? {
        do {
            let parent = URL(fileURLWithPath: workspacePath).deletingLastPathComponent()
            try fileManager.createDirectory(at: parent, withIntermediateDirectories: true)
            guard let lockURL = acquireWorkspaceLock() else {
                return "workspace.yaml is busy; try again"
            }
            defer { releaseWorkspaceLock(lockURL) }

            var projects = projects
            if !fileManager.fileExists(atPath: workspacePath) {
                guard createIfMissing else {
                    return "workspace.yaml not found"
                }
                try renderWorkspaceYAML(projects).write(toFile: workspacePath, atomically: true, encoding: .utf8)
                return nil
            }

            let expectedLocationSnapshot = expectedLocationSnapshot ?? loadedLocationSnapshot
            guard let current = currentWorkspaceLocationSnapshot(), current == expectedLocationSnapshot else {
                return "Workspace locations changed on disk; refresh before saving"
            }

            // Refresh volatile fields while holding the lock so a stale GUI
            // model cannot erase a newer MRU timestamp or enabled flag.
            let volatile = runCommand("/usr/bin/env", ["yq", "-r", ".projects[]? | [(.path // \"\"),(.host // \"\"),((.lastActiveAt // 0)|tostring),(.enabled|tostring)] | @tsv", workspacePath])
            if volatile.exitCode == 0 {
                var disk: [String: (Int64, Bool)] = [:]
                for row in volatile.stdout.split(separator: "\n") {
                    let parts = row.split(separator: "\t", omittingEmptySubsequences: false).map(String.init)
                    if parts.count == 4, let stamp = Int64(parts[2]) {
                        disk["\(normalizedProjectKey(parts[0]))|\(parts[1])"] = (stamp, parts[3] != "false")
                    }
                }
                for index in projects.indices {
                    let key = "\(normalizedProjectKey(projects[index].path))|\(projects[index].host)"
                    if let fields = disk[key] {
                        projects[index].lastActiveAt = max(projects[index].lastActiveAt, Int(fields.0))
                        if preserveEnabled { projects[index].enabled = fields.1 }
                    }
                }
            }
            let content = renderWorkspaceYAML(projects)

            let tempURL = parent.appendingPathComponent(".tproj-projects-\(UUID().uuidString).yaml")
            try content.write(to: tempURL, atomically: true, encoding: .utf8)
            defer { try? fileManager.removeItem(at: tempURL) }

            // Merge each requested row onto its current disk row by stable
            // project_id, falling back to host+path for legacy rows.  This
            // preserves unknown/manual keys and fields written by MRU or
            // another client since the model was loaded.  Location changes
            // were already validated against the snapshot above.
            let expression = """
            . as $root |
            (load(strenv(TPROJ_PROJECTS_TMP)).projects) as $desired |
            ($root.projects // []) as $current |
            $root | .projects = ($desired | map(. as $d |
              (((($current[] | select((.project_id // \"\") == ($d.project_id // \"\")) | select(($d.project_id // \"\") != \"\")))
                // ($current[] | select((.path // \"\") == ($d.path // \"\")) | select((.host // \"\") == ($d.host // \"\")))) // {}) * $d))
            """
            let result = runCommand(
                "/usr/bin/env",
                ["yq", "eval", "-i", expression, workspacePath],
                environment: [
                    "TPROJ_PROJECTS_TMP": tempURL.path,
                    "TPROJ_PRESERVE_ENABLED": preserveEnabled ? "true" : "false"
                ]
            )

            guard result.exitCode == 0 else {
                let errText = trimmedError(result)
                if errText.contains("No such file or directory") && errText.contains("yq") {
                    return "yq not installed (brew install yq)"
                }
                return "Save failed: \(errText)"
            }

            loadedLocationSnapshot = .from(projects)

            return nil
        } catch {
            return "Save failed: \(error.localizedDescription)"
        }
    }

    private func renderWorkspaceYAML(_ projects: [WorkspaceProject]) -> String {
        var lines: [String] = []
        lines.append("projects:")

        for project in projects {
            lines.append("  - path: \(yamlQuote(project.path))")
            if !project.projectID.isEmpty { lines.append("    project_id: \(yamlQuote(project.projectID))") }
            if !project.localPath.isEmpty {
                lines.append("    local_path: \(yamlQuote(project.localPath))")
            }
            if !project.remotePath.isEmpty {
                lines.append("    remote_path: \(yamlQuote(project.remotePath))")
            }

            // type: only write when remote (local is default)
            if project.type == "remote" {
                lines.append("    type: remote")
                let host = project.host.trimmingCharacters(in: .whitespacesAndNewlines)
                lines.append("    host: \(yamlQuote(host))")
            }

            let alias = project.alias.trimmingCharacters(in: .whitespacesAndNewlines)
            if !alias.isEmpty {
                lines.append("    alias: \(yamlQuote(alias))")
            }

            // enabled: only write when false (true is default)
            if !project.enabled {
                lines.append("    enabled: false")
            }
            if [1, 3, 6, 12].contains(project.cdxKeepWarmHours) {
                lines.append("    cdx_keep_warm_hours: \(project.cdxKeepWarmHours)")
            }
            if [1, 3, 6, 12].contains(project.keepWarmHours) {
                lines.append("    keep_warm_hours: \(project.keepWarmHours)")
            }
            if project.lastActiveAt > 0 {
                lines.append("    lastActiveAt: \(project.lastActiveAt)")
            }
        }

        return lines.joined(separator: "\n") + "\n"
    }

    private func runCommand(_ launchPath: String, _ arguments: [String], environment: [String: String] = [:]) -> CommandResult {
        Self.executeCommand(launchPath, arguments, environment: environment)
    }

    func toggleAutoZoom(_ enabled: Bool) {
        let helper = "\(NSHomeDirectory())/bin/tproj-pane-autozoom"
        guard FileManager.default.isExecutableFile(atPath: helper) else { return }
        let arg = enabled ? "--enable" : "--disable"
        Task.detached(priority: .background) {
            _ = Self.executeCommand(helper, [arg])
        }
    }

    private func runCommandAsync(_ launchPath: String, _ arguments: [String], environment: [String: String] = [:]) async -> CommandResult {
        await Self.processRunner.runAsync(launchPath, arguments, env: environment)
    }

    nonisolated private static func executeCommand(
        _ launchPath: String,
        _ arguments: [String],
        environment extraEnvironment: [String: String] = [:]
    ) -> CommandResult {
        processRunner.run(launchPath, arguments, env: extraEnvironment)
    }

    private func trimmedError(_ result: CommandResult) -> String {
        let text = result.stderr.isEmpty ? result.stdout : result.stderr
        return text.trimmingCharacters(in: .whitespacesAndNewlines)
    }
}

private struct ContentHeightKey: PreferenceKey {
    static var defaultValue: CGFloat = 0
    static func reduce(value: inout CGFloat, nextValue: () -> CGFloat) {
        value = max(value, nextValue())
    }
}

private struct WorkspaceResizeDivider: View {
    @Binding var height: Double
    let maxHeight: Double
    private let minHeight: Double = 100
    @GestureState private var dragStartHeight: Double? = nil
    @State private var isHovered = false
    @State private var isDragging = false

    var body: some View {
        ZStack {
            // 1pt visual line
            Rectangle()
                .fill(isDragging
                    ? GhosttyTheme.current.accentCyan.opacity(0.6)
                    : GhosttyTheme.current.foreground.opacity(isHovered ? 0.2 : 0.08))
                .frame(height: 1)

            // Grip handle (3 capsules, visible on hover/drag)
            HStack(spacing: 2) {
                ForEach(0..<3, id: \.self) { _ in
                    Capsule()
                        .fill(isDragging
                            ? GhosttyTheme.current.accentCyan.opacity(0.5)
                            : GhosttyTheme.current.foreground.opacity(0.3))
                        .frame(width: 12, height: 2)
                }
            }
            .opacity(isHovered || isDragging ? 1 : 0)
        }
        .frame(height: 20)
        .frame(maxWidth: .infinity)
        .contentShape(Rectangle())
        .onHover { inside in
            isHovered = inside
            if inside { NSCursor.resizeUpDown.push() }
            else { NSCursor.pop() }
        }
        .gesture(
            DragGesture(coordinateSpace: .global)
                .updating($dragStartHeight) { _, state, _ in
                    if state == nil { state = height }
                }
                .onChanged { value in
                    isDragging = true
                    let base = dragStartHeight ?? height
                    height = min(max(base + value.translation.height, minHeight), maxHeight)
                }
                .onEnded { _ in
                    isDragging = false
                }
        )
        .animation(.easeOut(duration: 0.14), value: isHovered)
        .animation(.easeOut(duration: 0.14), value: isDragging)
    }
}

// Functional resize handle at the window bottom edge
private struct WindowResizeGrip: View {
    @State private var isHovered = false

    var body: some View {
        ZStack {
            BottomEdgeResizeHandle(isHovered: $isHovered)
            HStack(spacing: 3) {
                ForEach(0..<3, id: \.self) { _ in
                    Circle()
                        .fill(GhosttyTheme.current.foreground.opacity(isHovered ? 0.5 : 0.2))
                        .frame(width: 4, height: 4)
                }
            }
            .allowsHitTesting(false)
            .animation(.easeOut(duration: 0.14), value: isHovered)
        }
        .frame(height: 20)
        .frame(maxWidth: .infinity)
    }
}

private struct BottomEdgeResizeHandle: NSViewRepresentable {
    @Binding var isHovered: Bool

    func makeNSView(context: Context) -> NSView {
        let view = ResizeHandleView()
        view.onHoverChange = { [weak view] hovering in
            guard view != nil else { return }
            DispatchQueue.main.async { isHovered = hovering }
        }
        return view
    }
    func updateNSView(_ nsView: NSView, context: Context) {}
}

private final class ResizeHandleView: NSView {
    var onHoverChange: ((Bool) -> Void)?
    private var initialFrame: NSRect = .zero
    private var initialMouseY: CGFloat = 0
    private var trackingArea: NSTrackingArea?

    override func updateTrackingAreas() {
        super.updateTrackingAreas()
        if let existing = trackingArea { removeTrackingArea(existing) }
        let area = NSTrackingArea(
            rect: bounds,
            options: [.mouseEnteredAndExited, .activeAlways, .inVisibleRect],
            owner: self,
            userInfo: nil
        )
        addTrackingArea(area)
        trackingArea = area
    }

    override func resetCursorRects() {
        addCursorRect(bounds, cursor: .resizeUpDown)
    }

    override func mouseEntered(with event: NSEvent) {
        onHoverChange?(true)
    }

    override func mouseExited(with event: NSEvent) {
        onHoverChange?(false)
    }

    override func mouseDown(with event: NSEvent) {
        guard let window = window else { return }
        initialFrame = window.frame
        initialMouseY = NSEvent.mouseLocation.y
    }

    override func mouseDragged(with event: NSEvent) {
        guard let window = window else { return }
        let currentY = NSEvent.mouseLocation.y
        let deltaY = initialMouseY - currentY
        let minHeight: CGFloat = 520
        let newHeight = max(minHeight, initialFrame.height + deltaY)
        let newY = initialFrame.maxY - newHeight
        let newFrame = NSRect(
            x: initialFrame.minX, y: newY,
            width: initialFrame.width, height: newHeight
        )
        window.setFrame(newFrame, display: true)
    }

    override func mouseUp(with event: NSEvent) {
        guard let window = window else { return }
        NotificationCenter.default.post(
            name: .tprojUserResizeFinished, object: window
        )
    }
}

extension Notification.Name {
    static let tprojUserResizeFinished = Notification.Name("tprojUserResizeFinished")
}

struct ContentView: View {
    @StateObject private var vm = AppViewModel()
    @StateObject private var ghosttyTracker = GhosttyWindowTracker()
    @StateObject private var windowLevelController = WindowLevelController()
    @StateObject private var collapseController = WindowCollapseController()
    @StateObject private var underlayController = PaneBackgroundUnderlayController()
    @StateObject private var terminalDock = TerminalDockController()
    @AppStorage("workspaceSectionHeight") private var workspaceHeight: Double = 480
    @AppStorage("monitorSectionHeight") private var monitorHeight: Double = -1
    @AppStorage("windowWidth") private var persistedWidth: Double = 242
    @AppStorage("windowHeight") private var persistedHeight: Double = 585
    @AppStorage("workspaceSectionCollapsed") private var workspaceCollapsed = false
    @AppStorage("weeklyCapacitySectionCollapsed") private var weeklyCapacityCollapsed = false
    @AppStorage("memorySectionCollapsed") private var memoryCollapsed = false
    @AppStorage("ccCdxSectionCollapsed") private var ccCdxCollapsed = true
    @AppStorage("workspaceProjectOrder") private var workspaceProjectOrderRaw = WorkspaceProjectOrder.recent.rawValue
    @AppStorage("autoZoomEnabled") private var autoZoomEnabled = false
    @State private var workspaceViewportWidth: CGFloat = 242
    @State private var draggingColumnID: Int?
    @State private var cachePopoverColumn: Int?
    @State private var dropInsertionIndex: Int?
    @State private var isDragActive = false
    @State private var didRecoverWindowFrame = false
    @State private var remainingSectionsHeight: CGFloat = 0
    @State private var showProjectLocations = false
    @State private var showTopology = false
    @State private var locationDraft: [WorkspaceProject] = []
    @State private var locationDraftBaseline = WorkspaceProjectLocationSnapshot(entries: [])

    private func setDragLock(_ locked: Bool) {
        ghosttyTracker.isDragSuspended = locked
        guard !collapseController.isCollapsed,
              let w = (NSApp.delegate as? AppDelegate)?.mainWindow else { return }
        w.isMovableByWindowBackground = !locked
        w.isMovable = !locked
    }

    var body: some View {
        Group {
        if collapseController.isCollapsed {
            CollapsedBarView {
                collapseController.toggle(ghosttyTracker: ghosttyTracker)
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
            .background(GhosttyTheme.current.background.ignoresSafeArea())
            .background(
                WindowAccessor { window in
                    (NSApp.delegate as? AppDelegate)?.mainWindow = window
                    collapseController.attach(to: window)
                    underlayController.attach(to: window)
                    ghosttyTracker.attach(to: window)
                    if !didRecoverWindowFrame {
                        disableWindowFrameRestoration(window)
                        observeWindowResize(window)
                        didRecoverWindowFrame = true
                    }
                }
            )
        } else {
            HStack(spacing: 0) {
                normalContentView
                    .frame(minWidth: 0, maxWidth: .infinity, alignment: .leading)
                    .frame(width: terminalDock.visibleProjectPath == nil ? nil : terminalDock.sidebarWidth)
                    // Keep the sidebar at one vertical origin across dock open/close.
                    .padding(.top, 28)
                if let path = terminalDock.visibleProjectPath {
                    TerminalDockView(controller: terminalDock, path: path)
                        .frame(maxWidth: .infinity, maxHeight: .infinity)
                }
            }
            .background {
                if terminalDock.visibleProjectPath != nil {
                    GhosttyTheme.current.background.opacity(GhosttyTheme.current.appBackgroundOpacity)
                }
            }
            .ignoresSafeArea(.container, edges: .top)
        }
        }
        .sheet(isPresented: $showProjectLocations) {
            ProjectLocationSheet(
                projects: $locationDraft,
                statusText: $vm.statusText,
                livePaths: Set(vm.liveColumns.map(\.projectPath)),
                liveProjectKeys: Set(vm.liveColumns.compactMap { column in
                    guard column.hostLabel != "local" else { return nil }
                    return "\(column.hostLabel)|\(column.projectPath)"
                }),
                save: { await vm.saveConfiguredProjects(locationDraft, expectedLocationSnapshot: locationDraftBaseline) }
            )
        }
        .sheet(isPresented: $showTopology) {
            TopologyView { mode in
                vm.topologyModeDidChange(mode)
            }
        }
    }

    private var workspaceRowCount: Int {
        vm.liveColumns.count + orderedInactiveProjects.count
    }

    private var workspaceProjectOrder: WorkspaceProjectOrder {
        WorkspaceProjectOrder(rawValue: workspaceProjectOrderRaw) ?? .recent
    }

    private var orderedInactiveProjects: [WorkspaceProject] {
        vm.inactiveProjects(order: workspaceProjectOrder)
    }

    @ViewBuilder
    private var workspaceControlHeader: some View {
        HStack(spacing: 4) {
            if ghosttyTracker.isSnapped {
                Circle()
                    .fill(GhosttyTheme.current.accentCyan)
                    .frame(width: 5, height: 5)
                    .shadow(color: GhosttyTheme.current.accentCyan.opacity(0.6), radius: 2)
            }
            Text(compactStatus(vm.statusText))
                .font(GhosttyTheme.current.font(size: 11, weight: .medium))
                .foregroundStyle(GhosttyTheme.current.textSecondary)
                .lineLimit(1)
                .truncationMode(.tail)
                .frame(minWidth: 0, maxWidth: .infinity, alignment: .leading)
            Spacer()
            ActionButton("Stop", tone: .danger, isEnabled: !vm.isBusy && !vm.liveColumns.isEmpty, dense: true) {
                vm.pendingSessionAction = .stop
            }
            .fixedSize()
            ActionButton("Learn", tone: vm.isMIDILearning ? .primary : .neutral, isEnabled: !vm.isBusy, dense: true) {
                vm.toggleMIDILearn()
            }
            .fixedSize()
            ActionButton("Zoom", tone: autoZoomEnabled ? .primary : .neutral, isEnabled: !vm.isBusy, dense: true) {
                autoZoomEnabled.toggle()
                vm.toggleAutoZoom(autoZoomEnabled)
            }
            .frame(width: 38)
        }
        .padding(.trailing, 2)
    }

    @ViewBuilder
    private var weeklyPaceBalanceCard: some View {
        VStack(alignment: .leading, spacing: 7) {
            Text("Cdx")
                .font(GhosttyTheme.current.font(size: 12, weight: .bold))
                .foregroundStyle(RoleVisualPalette.conversationMainCdx)
            capacityRow(vm.weeklyPaceSnapshots["codex"], label: "Weekly", tint: RoleVisualPalette.conversationMainCdx, showPace: true)
            Divider().overlay(GhosttyTheme.current.textTertiary.opacity(0.25))
            Text("CC")
                .font(GhosttyTheme.current.font(size: 12, weight: .bold))
                .foregroundStyle(RoleVisualPalette.capacityCC)
            capacityRow(vm.ccSessionSnapshot, label: "5h Session", tint: RoleVisualPalette.capacityCC, showPace: true, preciseReset: true)
            capacityRow(vm.weeklyPaceSnapshots["claude"], label: "Weekly", tint: RoleVisualPalette.capacityCC, showPace: true)
            capacityRow(vm.weeklyPaceSnapshots["fable"], label: "Fable", tint: RoleVisualPalette.capacityCC, showPace: true)
            weeklyPaceAxisLegend
        }
        .padding(.horizontal, 8)
        .padding(.vertical, 8)
    }

    @ViewBuilder
    private var weeklyPaceBalanceSection: some View {
        SectionHeader(title: "Capacity", isCollapsed: $weeklyCapacityCollapsed)
        if !weeklyCapacityCollapsed {
            Card(compact: true, chrome: false) {
                weeklyPaceBalanceCard
            }
        }
    }

    private func capacityRow(
        _ snapshot: WeeklyPaceSnapshot?,
        label: String,
        tint: Color,
        showPace: Bool,
        preciseReset: Bool = false
    ) -> some View {
        let current = snapshot.flatMap { $0.resetsAt > Date() ? $0 : nil }
        let remaining = current.map { max(0, min(100, Int((100 - $0.usedPercent).rounded()))) }
        let projected = current.flatMap { item in
            showPace && item.usedPercent >= 10 ? item.projectedUsedPercentAtReset : nil
        }
        let pacePercent = projected.map { max(0, min(999, Int($0.rounded()))) }
        let statusTint = weeklyPaceStatusTint(pacePercent)
        return VStack(alignment: .leading, spacing: 4) {
            HStack(alignment: .firstTextBaseline, spacing: 6) {
                Text(label)
                    .font(GhosttyTheme.current.font(size: 11, weight: .semibold))
                    .foregroundStyle(tint)
                Spacer(minLength: 4)
                Text(remaining.map { "\($0)% left" } ?? "No data")
                    .font(GhosttyTheme.current.font(size: 14, weight: .bold, monospaced: true))
                    .foregroundStyle(GhosttyTheme.current.textPrimary)
                    .lineLimit(1)
                    .minimumScaleFactor(0.75)
            }
            HStack(spacing: 4) {
                if showPace {
                    Text(weeklyPaceMargin(pacePercent))
                        .foregroundStyle(pacePercent == nil ? GhosttyTheme.current.textSecondary : statusTint)
                }
                Spacer(minLength: 2)
                if preciseReset {
                    TimelineView(.periodic(from: .now, by: 30)) { context in
                        Text(current.map { "Reset \(weeklyPaceResetCountdown($0.resetsAt, now: context.date, precise: true))" } ?? "Awaiting snapshot")
                            .foregroundStyle(GhosttyTheme.current.textSecondary)
                    }
                } else {
                    Text(current.map { "Reset \(weeklyPaceResetCountdown($0.resetsAt))" } ?? "Awaiting snapshot")
                        .foregroundStyle(GhosttyTheme.current.textSecondary)
                }
            }
            .font(GhosttyTheme.current.font(size: 11, weight: .medium, monospaced: true))
            if showPace {
                GeometryReader { geo in
                let width = max(geo.size.width, 1)
                let targetX = width / 2
                let actualX = pacePercent.map { pacePercent in
                    let boundedMargin = min(max(100 - pacePercent, -50), 50)
                    return width * CGFloat(boundedMargin + 50) / 100
                }
                ZStack(alignment: .leading) {
                    Capsule(style: .continuous)
                        .fill(GhosttyTheme.current.foreground.opacity(0.10))
                    if let actualX {
                        Capsule(style: .continuous)
                            .fill(statusTint.opacity(0.72))
                            .frame(width: max(2, abs(actualX - targetX)))
                            .offset(x: min(actualX, targetX))
                    }
                    Rectangle()
                        .fill(GhosttyTheme.current.textPrimary.opacity(0.9))
                        .frame(width: 1, height: 8)
                        .offset(x: targetX)
                    if let actualX {
                        Circle()
                            .fill(statusTint)
                            .overlay(Circle().stroke(GhosttyTheme.current.textPrimary.opacity(0.9), lineWidth: 1))
                            .frame(width: 6, height: 6)
                            .offset(x: actualX - 3)
                    }
                }
                }
                .frame(height: 6)
            }
        }
    }

    private var weeklyPaceAxisLegend: some View {
        HStack(spacing: 0) {
            Text("Over")
                .foregroundStyle(GhosttyTheme.current.accentRed)
            Spacer()
            Text("Target")
                .foregroundStyle(GhosttyTheme.current.textTertiary)
            Spacer()
            Text("Spare")
                .foregroundStyle(GhosttyTheme.current.accentGreen)
        }
        .font(GhosttyTheme.current.font(size: 10, weight: .medium))
    }

    private func weeklyPaceStatusTint(_ pacePercent: Int?) -> Color {
        guard let pacePercent else { return GhosttyTheme.current.textTertiary }
        if pacePercent >= 100 { return GhosttyTheme.current.accentRed }
        if pacePercent >= 90 { return GhosttyTheme.current.accentYellow }
        return GhosttyTheme.current.accentGreen
    }

    private func weeklyPaceMargin(_ pacePercent: Int?) -> String {
        guard let pacePercent else { return "Pace pending" }
        let margin = 100 - pacePercent
        return margin >= 0 ? "+\(margin)pt" : "\(margin)pt"
    }

    private func weeklyPaceResetCountdown(_ date: Date, now: Date = Date(), precise: Bool = false) -> String {
        let seconds = max(0, Int(date.timeIntervalSince(now)))
        let days = seconds / 86_400
        let hours = (seconds % 86_400) / 3_600
        if days > 0 { return "\(days)d\(hours)h" }
        if precise {
            let remainingMinutes = Int(ceil(date.timeIntervalSince(now) / 60))
            let boundedMinutes = max(0, remainingMinutes)
            let remainingHours = boundedMinutes / 60
            let minutes = boundedMinutes % 60
            return remainingHours > 0 ? "\(remainingHours)h\(minutes)m" : "\(minutes)m"
        }
        return "\(max(1, hours))h"
    }

    @ViewBuilder
    private var workspaceListContent: some View {
        VStack(alignment: .leading, spacing: 0) {
            if vm.liveColumns.isEmpty {
                startupDiagView()
                    .font(GhosttyTheme.current.font(size: 12, weight: .medium))
                    .foregroundStyle(GhosttyTheme.current.textSecondary)
            } else {
                ForEach(Array(vm.liveColumns.enumerated()), id: \.element.id) { indexedColumn in
                    let insertionIndex = indexedColumn.offset
                    let column = indexedColumn.element

                    dropInsertionGap(index: insertionIndex)
                        .onDrop(
                            of: [UTType.text],
                            delegate: GapDropDelegate(
                                insertionIndex: insertionIndex,
                                totalCount: vm.liveColumns.count,
                                draggingColumnID: $draggingColumnID,
                                dropInsertionIndex: $dropInsertionIndex,
                                isDragActive: $isDragActive,
                                viewModel: vm
                            )
                        )

                    liveColumnRow(column)
                        .background(workspaceRowBackground(at: insertionIndex))
                        .onDrop(
                            of: [UTType.text],
                            delegate: RowDropFallbackDelegate(
                                rowIndex: insertionIndex,
                                totalCount: vm.liveColumns.count,
                                draggingColumnID: $draggingColumnID,
                                dropInsertionIndex: $dropInsertionIndex,
                                isDragActive: $isDragActive,
                                viewModel: vm
                            )
                        )
                }
                // Trailing drop gap
                dropInsertionGap(index: vm.liveColumns.count)
                    .onDrop(
                        of: [UTType.text],
                        delegate: GapDropDelegate(
                            insertionIndex: vm.liveColumns.count,
                            totalCount: vm.liveColumns.count,
                            draggingColumnID: $draggingColumnID,
                            dropInsertionIndex: $dropInsertionIndex,
                            isDragActive: $isDragActive,
                            viewModel: vm
                        )
                    )
            }
            ForEach(Array(orderedInactiveProjects.enumerated()), id: \.element.id) { indexedProject in
                inactiveProjectRow(indexedProject.element)
                    .background(workspaceRowBackground(at: vm.liveColumns.count + indexedProject.offset))
            }
        }
        // Overlay scrollbars occupy the trailing edge when this list scrolls.
        // Keep the row's Drop button outside that hit-test strip.
        .padding(.trailing, 14)
    }

    @ViewBuilder
    private var upperRemainingSections: some View {
        SectionHeader(title: "Memory", isCollapsed: $memoryCollapsed)
        if !memoryCollapsed {
            Card(compact: true, chrome: false) {
                memorySection()
            }
        }

        SectionHeader(title: "CC & Codex", isCollapsed: $ccCdxCollapsed)
        if !ccCdxCollapsed {
            Card(compact: true, chrome: false) {
                monitorSection()
            }
        }
    }

    private var workspaceUtilityButtons: some View {
        HStack(spacing: 6) {
                ActionButton("Projects", tone: .neutral, isEnabled: !vm.isBusy, dense: true) {
                    locationDraft = vm.workspaceProjects
                    locationDraftBaseline = vm.workspaceLocationSnapshot()
                    showProjectLocations = true
                }
                .fixedSize()
                .help("Choose which projects run on this Mac or a remote host")
                ActionButton("Topology", tone: .neutral, isEnabled: !vm.isBusy, dense: true) {
                    showTopology = true
                }
                .fixedSize()
                .help("Choose standalone or multi-host mode and manage hosts")
                ActionButton("YAML", tone: .neutral, isEnabled: !vm.isBusy, dense: true) {
                    vm.openWorkspaceYAML()
                }
                .fixedSize()
                .help("Open workspace.yaml")
        }
    }

    private var workspaceOrderMenu: some View {
                Menu {
                    Picker("Order", selection: $workspaceProjectOrderRaw) {
                        ForEach(WorkspaceProjectOrder.allCases) { order in
                            Text(order.title).tag(order.rawValue)
                        }
                    }
                } label: {
                    Text("Order: \(workspaceProjectOrder.title)")
                        .font(GhosttyTheme.current.font(size: 10, weight: .medium))
                        .foregroundStyle(GhosttyTheme.current.textSecondary)
                }
                .menuStyle(.borderlessButton)
                .fixedSize()
                .help("Sort waiting projects; live panes keep tmux order")
    }

    private var workspaceUtilitiesRow: some View {
        VStack(spacing: 3) {
            Divider().overlay(GhosttyTheme.current.cardBorder.opacity(0.55))
            if compactWorkspaceCards {
                HStack { workspaceUtilityButtons; Spacer(minLength: 0) }
                HStack { Spacer(minLength: 0); workspaceOrderMenu }
            } else {
                HStack(spacing: 6) {
                    workspaceUtilityButtons
                    Spacer(minLength: 0)
                    workspaceOrderMenu
                }
            }
        }
    }

    private var bottomResizeFooter: some View {
        WindowResizeGrip()
        .padding(.horizontal, 4)
        .padding(.bottom, 2)
    }

    @ViewBuilder
    private var normalContentView: some View {
        ZStack {
            GhosttyTheme.current.background
                .opacity(GhosttyTheme.current.appBackgroundOpacity)
                .ignoresSafeArea()

            if workspaceRowCount < 10 {
                ScrollView {
                    VStack(alignment: .leading, spacing: 4) {
                        SectionHeader(title: "Current Workspace", isCollapsed: $workspaceCollapsed)
                        if !workspaceCollapsed {
                            Card(compact: true, chrome: false) {
                                workspaceControlHeader
                                workspaceListContent
                                workspaceUtilitiesRow
                            }
                        }
                        weeklyPaceBalanceSection
                        upperRemainingSections
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(.horizontal, 4)
                    .padding(.top, 4)
                }
                .frame(maxWidth: .infinity)
                .safeAreaInset(edge: .bottom, spacing: 0) { bottomResizeFooter }
            } else {
                GeometryReader { geo in
                    // Keep the workspace height stable while the window consumes unused
                    // space below. Only compress it once the remaining sections need room.
                    let fixedChromeHeight: CGFloat = 46
                    let maxH = max(100, geo.size.height - remainingSectionsHeight - fixedChromeHeight)
                    VStack(alignment: .leading, spacing: 0) {
                        // -- Top: Current Workspace --
                        SectionHeader(title: "Current Workspace", isCollapsed: $workspaceCollapsed)
                            .padding(.horizontal, 4)
                            .padding(.top, 4)

                        if !workspaceCollapsed {
                            VStack(alignment: .leading, spacing: 4) {
                                Card(compact: true, chrome: false) {
                                    workspaceControlHeader
                                    ScrollView {
                                        workspaceListContent
                                    }
                                    workspaceUtilitiesRow
                                }
                            }
                            .frame(height: min(workspaceHeight, maxH))
                            .padding(.horizontal, 4)
                            .clipped()

                            WorkspaceResizeDivider(height: $workspaceHeight, maxHeight: maxH)
                        }

                        // -- Middle: Memory / CC & Codex (fills remaining space) --
                        ScrollView {
                            VStack(alignment: .leading, spacing: 4) {
                                weeklyPaceBalanceSection
                                upperRemainingSections
                            }
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .padding(.horizontal, 4)
                            .background {
                                GeometryReader { content in
                                    Color.clear.preference(
                                        key: ContentHeightKey.self,
                                        value: content.size.height
                                    )
                                }
                            }
                        }
                        .frame(maxWidth: .infinity)
                        .onPreferenceChange(ContentHeightKey.self) { height in
                            remainingSectionsHeight = height
                        }
                    }
                }
                .safeAreaInset(edge: .bottom, spacing: 0) { bottomResizeFooter }
            }
        }
        .overlay(alignment: .topTrailing) {
            Button(action: { collapseController.toggle(ghosttyTracker: ghosttyTracker) }) {
                Image(systemName: "chevron.compact.left")
                    .font(.system(size: 10, weight: .semibold))
                    .foregroundStyle(GhosttyTheme.current.textSecondary)
                    .frame(width: 20, height: 20)
                    .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .padding(.top, 5)
            .padding(.trailing, 4)
        }
        .preferredColorScheme(.dark)
        .task {
            vm.onAppear()
            vm.toggleAutoZoom(autoZoomEnabled)
        }
        .onChange(of: vm.isBusy) { busy in
            if !busy, draggingColumnID == nil {
                dropInsertionIndex = nil
                isDragActive = false
            }
        }
        .onChange(of: isDragActive) { dragging in
            setDragLock(dragging)
        }
        .onChange(of: terminalDock.visibleProjectPath) { path in
            ghosttyTracker.suspendDriftDetection = path != nil
            windowLevelController.setTerminalDockExpanded(path != nil)
            if path == nil { ghosttyTracker.updateSnapOffset() }
        }
        .onChange(of: collapseController.isCollapsed) { collapsed in
            if collapsed { terminalDock.hide() }
        }
        .onChange(of: ghosttyTracker.isDragSuspended) { suspended in
            if !suspended {
                setDragLock(false)
                isDragActive = false
                draggingColumnID = nil
            }
        }
        .background(
            WindowAccessor { window in
                (NSApp.delegate as? AppDelegate)?.mainWindow = window
                collapseController.attach(to: window)
                windowLevelController.attach(to: window)
                underlayController.attach(to: window)
                if GhosttyTheme.current.backgroundOpacity < 1.0 {
                    window.backgroundColor = .clear
                    window.isOpaque = false
                }
                if !didRecoverWindowFrame {
                    disableWindowFrameRestoration(window)
                    observeWindowResize(window)
                    recoverWindowFrameIfNeeded(window)
                    window.makeKeyAndOrderFront(nil)
                    NSApp.activate(ignoringOtherApps: true)
                    didRecoverWindowFrame = true
                }
                // Disable window-move-by-background so it does not steal
                // drag gestures from workspace column reordering.
                window.isMovableByWindowBackground = false
                ghosttyTracker.attach(to: window)
            }
        )
        .alert(
            "Stop Session",
            isPresented: Binding<Bool>(
                get: { vm.pendingSessionAction != nil },
                set: { if !$0 { vm.pendingSessionAction = nil } }
            )
        ) {
            Button("Cancel", role: .cancel) {
                vm.pendingSessionAction = nil
            }
            Button("Stop", role: .destructive) {
                vm.pendingSessionAction = nil
                Task { await vm.stopSession() }
            }
        } message: {
            Text("Local sessions will stop. Remote connections will close, but remote sessions will keep running. Stop them from tproj on their own host.")
        }
        .onReceive(NotificationCenter.default.publisher(for: .flipSnapSide)) { _ in
            ghosttyTracker.flipSide()
            if !collapseController.isCollapsed {
                collapseController.toggle(ghosttyTracker: ghosttyTracker)
            }
        }
    }

    private func disableWindowFrameRestoration(_ window: NSWindow) {
        // Prevent delayed scene/window restoration from overriding snap coordinates.
        _ = window.setFrameAutosaveName("")
        window.isRestorable = false
        // Apply persisted size (origin is handled by snap logic)
        let currentOrigin = window.frame.origin
        let targetSize = NSSize(width: persistedWidth > 0 ? max(14, persistedWidth) : 242,
                                height: max(520, persistedHeight))
        window.setFrame(NSRect(origin: currentOrigin, size: targetSize), display: true)
    }

    private func persistWindowSize(_ window: NSWindow) {
        // The OS may constrain the expanded window below sidebar + dock width.
        // Persist the actual sidebar, not a negative inferred remainder.
        guard !collapseController.isCollapsed else { return }
        persistedWidth = Double(max(200, terminalDock.visibleProjectPath == nil
            ? window.frame.width : terminalDock.sidebarWidth))
        persistedHeight = Double(window.frame.height)
    }

    private var compactWorkspaceCards: Bool {
        let width = terminalDock.visibleProjectPath == nil ? workspaceViewportWidth : terminalDock.sidebarWidth
        return width < 320
    }

    private func observeWindowResize(_ window: NSWindow) {
        workspaceViewportWidth = window.frame.width
        NotificationCenter.default.addObserver(
            forName: NSWindow.didResizeNotification, object: window, queue: .main
        ) { [self] _ in
            workspaceViewportWidth = window.frame.width
        }
        // Only save when user actually finished dragging the resize edge
        NotificationCenter.default.addObserver(
            forName: NSWindow.didEndLiveResizeNotification,
            object: window,
            queue: .main
        ) { [self] _ in
            self.persistWindowSize(window)
        }
        // Custom bottom grip drag end
        NotificationCenter.default.addObserver(
            forName: .tprojUserResizeFinished,
            object: window,
            queue: .main
        ) { [self] _ in
            self.persistWindowSize(window)
        }
    }

    private func recoverWindowFrameIfNeeded(_ window: NSWindow) {
        if let ghosttyFrame = currentGhosttyFrame() {
            let size = window.frame.size
            let x = ghosttyFrame.minX - size.width
            let y = ghosttyFrame.maxY - size.height
            let targetOrigin = clampedWindowOrigin(NSPoint(x: x, y: y), size: size)
            window.setFrameOrigin(targetOrigin)
            return
        }

        let current = window.frame
        let visibleScreens = NSScreen.screens.map { $0.visibleFrame }
        let isVisible = visibleScreens.contains { screen in
            current.intersects(screen.insetBy(dx: -40, dy: -40))
        }
        guard !isVisible else { return }

        guard let main = NSScreen.main?.visibleFrame ?? NSScreen.screens.first?.visibleFrame else { return }
        let x = main.minX + 24
        let y = max(main.minY + 24, main.maxY - current.height - 24)
        window.setFrameOrigin(NSPoint(x: x, y: y))
    }

    private func clampedWindowOrigin(_ origin: NSPoint, size: CGSize) -> NSPoint {
        let frames = NSScreen.screens.map { $0.visibleFrame }
        guard var union = frames.first else { return origin }
        for frame in frames.dropFirst() {
            union = union.union(frame)
        }
        let maxX = max(union.minX, union.maxX - size.width)
        let maxY = max(union.minY, union.maxY - size.height)
        return NSPoint(
            x: min(max(origin.x, union.minX), maxX),
            y: min(max(origin.y, union.minY), maxY)
        )
    }

    private func workspaceRowBackground(at index: Int) -> some View {
        RoundedRectangle(cornerRadius: 3, style: .continuous)
            .fill(GhosttyTheme.current.background.opacity(0.96))
            .overlay {
                RoundedRectangle(cornerRadius: 3, style: .continuous)
                    .fill(GhosttyTheme.current.foreground.opacity(index.isMultiple(of: 2) ? 0.035 : 0.085))
            }
    }

    /// Fixed slot widths shared by live and waiting rows, so every row keeps the
    /// same columns: name · mode · CC · Cdx · terminal · drop/add. Only the text
    /// inside a slot changes with the panel width.
    private struct WorkspaceRowSlots {
        let mode: CGFloat
        let cc: CGFloat
        let cdx: CGFloat
        let term: CGFloat
        let last: CGFloat
        let showDetail: Bool

        static let compact = WorkspaceRowSlots(mode: 18, cc: 24, cdx: 28, term: 16, last: 12, showDetail: false)
        static let wide = WorkspaceRowSlots(mode: 40, cc: 46, cdx: 50, term: 16, last: 12, showDetail: true)
    }

    /// Faint highlight under the pointer, for live and waiting rows alike.
    private struct WorkspaceRowHover: ViewModifier {
        @State private var isHovered = false

        func body(content: Content) -> some View {
            content
                .overlay(
                    RoundedRectangle(cornerRadius: 3, style: .continuous)
                        .fill(GhosttyTheme.current.foreground.opacity(isHovered ? 0.10 : 0))
                        .allowsHitTesting(false)
                )
                .onHover { isHovered = $0 }
                .animation(.easeOut(duration: 0.12), value: isHovered)
        }
    }

    private var workspaceRowSlots: WorkspaceRowSlots {
        compactWorkspaceCards ? .compact : .wide
    }

    private func workspaceRowName(_ name: String, host: String?, dimmed: Bool, help: String) -> some View {
        HStack(alignment: .firstTextBaseline, spacing: 4) {
            Text(name)
                .font(GhosttyTheme.current.font(size: 13, weight: .semibold))
                .foregroundStyle(dimmed ? GhosttyTheme.current.foreground.opacity(0.78) : GhosttyTheme.current.textPrimary)
                .lineLimit(1)
                .truncationMode(.tail)
            if let host {
                Text(host)
                    .font(GhosttyTheme.current.font(size: 11, weight: .bold))
                    .foregroundStyle(GhosttyTheme.current.accentYellow.opacity(dimmed ? 0.9 : 1))
                    .lineLimit(1)
                    .fixedSize()
            }
        }
        .frame(minWidth: 0, maxWidth: .infinity, alignment: .leading)
        .help(help)
    }

    private func workspaceModePill(_ mode: RoleMode, dimmed: Bool = false) -> some View {
        let slots = workspaceRowSlots
        let name = roleModeBadgeLabel(mode: mode, main: "")
        let tint = roleModeTint(mode)
        return Text(slots.showDetail ? name : String(name.prefix(1)))
            .font(GhosttyTheme.current.font(size: 10, weight: .semibold))
            .lineLimit(1)
            .foregroundStyle(tint.opacity(dimmed ? 0.85 : 0.95))
            .frame(width: slots.mode, height: 16)
            .background(Capsule(style: .continuous).fill(tint.opacity(dimmed ? 0.10 : 0.18)))
            .contentShape(Capsule(style: .continuous))
    }

    /// The state word of a cache summary ("16m·3h" -> "16m"); nil when it carries
    /// no state worth showing in the narrow badge.
    private func workspaceBadgeDetail(_ text: String?) -> String? {
        guard let text, let head = text.split(separator: "·").first.map(String.init),
              !head.isEmpty, head != "Off", head != "--", head != "?" else { return nil }
        return head
    }

    private func workspaceAgentBadge(
        _ title: String,
        detail: String?,
        width: CGFloat,
        running: Bool,
        tint: Color,
        isMain: Bool
    ) -> some View {
        let label = workspaceRowSlots.showDetail ? detail.map { "\(title) \($0)" } ?? title : title
        let statusColor = running ? tint : GhosttyTheme.current.foreground.opacity(0.72)
        // The label carries status color; a separate dot wastes name space.
        return Text(label)
            .lineLimit(1)
        .font(GhosttyTheme.current.font(size: 10, weight: .semibold))
        .foregroundStyle(statusColor)
        .accessibilityLabel(title)
        .accessibilityValue(running ? (detail ?? "Running") : "Off")
        .frame(width: width, height: 18)
        .background(
            Capsule(style: .continuous)
                .fill(running ? tint.opacity(0.20) : GhosttyTheme.current.foreground.opacity(0.06))
        )
        .overlay(
            Capsule(style: .continuous)
                .strokeBorder(isMain ? statusColor : .clear, lineWidth: 1)
        )
        .contentShape(Capsule(style: .continuous))
    }

    private func workspaceIconSlot(_ systemName: String, width: CGFloat, color: Color) -> some View {
        Image(systemName: systemName)
            .font(.system(size: 9, weight: .bold))
            .foregroundStyle(color)
            .frame(width: width, height: 18)
            .contentShape(Rectangle())
    }

    private func liveColumnActions(_ column: LiveColumn) -> some View {
        // Conversation-main side. This is the pane the user chose to
        // talk to, not necessarily the higher-tier or orchestrating side.
        let host = column.hostLabel.hasPrefix("remote@")
            ? String(column.hostLabel.dropFirst("remote@".count)) : nil
        let main = vm.roleModeMain(forProjectPath: column.projectPath, host: host)
        let slots = workspaceRowSlots
        let cc = ccCacheSummary(column) ?? remoteProject(for: column).map(remoteCCCacheSummary)
        let cdx = cdxCacheSummary(column)
        let remoteWorkspace = remoteProject(for: column)
        let ccAction = remoteWorkspace.flatMap { vm.remoteResumeAction($0, role: "cc") }
        let cdxAction = remoteWorkspace.flatMap { vm.remoteResumeAction($0, role: "cdx") }
        let ccRunning = !column.claudePaneIDs.isEmpty && ccAction == nil
        let cdxRunning = !column.codexPaneIDs.isEmpty && cdxAction == nil
        let dockKey = TerminalDockController.tabKey(projectPath: column.projectPath, remoteHost: host)
        let dockTab = terminalDock.tabPaths.contains(dockKey)
        let termOpen = dockTab
        // Only while the whole dock is hidden: a background tab of an open dock is not hidden.
        let termHidden = dockTab && terminalDock.visibleProjectPath == nil

        return HStack(spacing: 3) {
            Button {
                Task {
                    if let remoteWorkspace, ccAction != nil { await vm.resumeRemotePane(column, project: remoteWorkspace, role: "cc") }
                    else { await vm.toggleAIPane(role: "claude", for: column) }
                }
            } label: {
                workspaceAgentBadge(ccAction == nil ? "CC" : "CC↻", detail: ccRunning ? workspaceBadgeDetail(cc?.text) : ccAction, width: slots.cc,
                                    running: ccRunning, tint: cc?.tint == GhosttyTheme.current.textTertiary ? GhosttyTheme.current.accentCyan : (cc?.tint ?? GhosttyTheme.current.accentCyan),
                                    isMain: main == "cc")
            }
            .buttonStyle(.plain)
            .disabled(vm.isBusy)
            .help(ccAction.map { $0 + " CC on its existing remote session" } ?? (ccRunning ? "Hide CC pane" + (cc.map { "\nCache \($0.text)" } ?? "") : "Open CC pane"))
            Button {
                Task {
                    if let remoteWorkspace, cdxAction != nil { await vm.resumeRemotePane(column, project: remoteWorkspace, role: "cdx") }
                    else { await vm.toggleAIPane(role: "codex", for: column) }
                }
            } label: {
                workspaceAgentBadge(cdxAction == nil ? "Cdx" : "Cdx↻", detail: cdxRunning ? workspaceBadgeDetail(cdx?.text) : cdxAction, width: slots.cdx,
                                    running: cdxRunning, tint: cdx?.tint == GhosttyTheme.current.textTertiary ? GhosttyTheme.current.accentCyan : (cdx?.tint ?? GhosttyTheme.current.accentCyan),
                                    isMain: main == "cdx")
            }
            .buttonStyle(.plain)
            .disabled(vm.isBusy)
            .help(cdxAction.map { $0 + " Cdx on its existing remote session" } ?? (cdxRunning ? "Hide Cdx pane" + (cdx.map { "\nCache \($0.text)" } ?? "") : "Open Cdx pane"))
            Button {
                terminalDock.toggle(projectPath: column.projectPath, title: columnPrimaryName(column),
                                    remoteHost: host, remoteClientPath: vm.remoteClientCommandPath, in: (NSApp.delegate as? AppDelegate)?.mainWindow)
            } label: {
                workspaceIconSlot("terminal", width: slots.term,
                                  color: termHidden ? GhosttyTheme.current.accentYellow
                                    : (termOpen ? GhosttyTheme.current.accentCyan : GhosttyTheme.current.textSecondary))
            }
            .buttonStyle(.plain)
            .disabled(vm.isBusy)
            .help("Terminal")
            Button {
                Task { await vm.removeColumn(column) }
            } label: {
                workspaceIconSlot("xmark", width: slots.last, color: GhosttyTheme.current.accentRed.opacity(0.8))
            }
            .buttonStyle(.plain)
            .disabled(vm.isBusy || vm.isDropPending(column.column))
            .help("Drop column #\(column.column)")
        }
    }

    private func liveColumnRow(_ column: LiveColumn) -> some View {
        let isDragging = draggingColumnID == column.column
        let name = columnPrimaryName(column)
        return HStack(spacing: 3) {
            workspaceRowName(name, host: columnMeta(column), dimmed: false,
                             help: "#\(column.column) " + (columnAgentNamesText(column) ?? name))
            columnSettingsPill(column)
            liveColumnActions(column)
        }
        .frame(minHeight: 24)
        .padding(.vertical, 2)
        .padding(.leading, 10)   // accent bar との間隔確保
        .padding(.trailing, 2)
        .background(
            RoundedRectangle(cornerRadius: 3, style: .continuous)
                .fill(isDragging ? GhosttyTheme.current.accentCyan.opacity(0.15)
                      : GhosttyTheme.current.foreground.opacity(0.05))
        )
        .overlay(alignment: .leading) {
            RoundedRectangle(cornerRadius: 1)
                .fill(GhosttyTheme.current.accentCyan)
                .frame(width: 2)
                .shadow(color: GhosttyTheme.current.accentCyan.opacity(0.7), radius: 3, x: 0, y: 0)
        }
        .modifier(WorkspaceRowHover())
        .overlay(
            isDragging
                ? RoundedRectangle(cornerRadius: 3, style: .continuous)
                    .strokeBorder(GhosttyTheme.current.accentCyan.opacity(0.4), lineWidth: 1)
                : nil
        )
        .padding(.vertical, 1)
        .contentShape(Rectangle())
        .opacity(isDragging ? 0.85 : 1.0)
        .onDrag {
            isDragActive = true
            draggingColumnID = column.column
            dropInsertionIndex = nil
            return NSItemProvider(object: NSString(string: "\(column.column)"))
        }
    }

    private func dropInsertionGap(index: Int) -> some View {
        let isActive = isDragActive && draggingColumnID != nil && dropInsertionIndex == index
        return RoundedRectangle(cornerRadius: 3, style: .continuous)
            .fill(Color.clear)
            .overlay {
                Capsule(style: .continuous)
                    .fill(GhosttyTheme.current.accentCyan.opacity(isActive ? 0.92 : 0.0))
                    .frame(height: 1)
                    .shadow(color: GhosttyTheme.current.accentCyan.opacity(isActive ? 0.55 : 0.0), radius: isActive ? 1.5 : 0, x: 0, y: 0)
            }
            .frame(height: 1)
            .padding(.leading, 10)
            .padding(.trailing, 2)
            .padding(.vertical, 0)
    }

    private func inactiveProjectControls(_ project: WorkspaceProject) -> some View {
        let slots = workspaceRowSlots
        return HStack(spacing: 3) {
            roleModeBadge(projectPath: project.path, host: project.type == "remote" ? project.host : nil)
            if project.type == "remote" {
                remoteCCCacheMenu(project)
            } else {
                workspaceAgentBadge("CC", detail: nil, width: slots.cc, running: false,
                                    tint: GhosttyTheme.current.accentCyan, isMain: false)
            }
            workspaceAgentBadge("Cdx", detail: nil, width: slots.cdx, running: false,
                                tint: GhosttyTheme.current.accentCyan, isMain: false)
            workspaceIconSlot("terminal", width: slots.term, color: GhosttyTheme.current.textSecondary)
            Button {
                Task { await vm.addColumnByAlias(project.routingAlias) }
            } label: {
                workspaceIconSlot("plus", width: slots.last, color: GhosttyTheme.current.accentGreen)
            }
            .buttonStyle(.plain)
            .disabled(vm.isBusy)
            .help("Add \(project.effectiveAlias) to the workspace")
        }
    }

    private func inactiveProjectRow(_ project: WorkspaceProject) -> some View {
        HStack(spacing: 3) {
            workspaceRowName(project.effectiveAlias,
                             host: project.type == "remote" ? "@\(project.host)" : nil,
                             dimmed: true, help: project.effectiveAlias)
            inactiveProjectControls(project)
        }
        .frame(minHeight: 24)
        .padding(.vertical, 2)
        .padding(.leading, 10)     // liveColumnRow と揃える
        .padding(.trailing, 2)
        .background(
            RoundedRectangle(cornerRadius: 3, style: .continuous)
                .fill(GhosttyTheme.current.foreground.opacity(0.03))
        )
        .overlay(alignment: .leading) {
            RoundedRectangle(cornerRadius: 1)
                .fill(GhosttyTheme.current.foreground.opacity(0.2))
                .frame(width: 2)
        }
        .modifier(WorkspaceRowHover())
    }

    @ViewBuilder
    private func startupDiagView() -> some View {
        if let diag = vm.startupDiag {
            let missingRequired = diag.deps.filter { $0.required && !$0.found }
            let missingOptional = diag.deps.filter { !$0.required && !$0.found }

            if !missingRequired.isEmpty {
                VStack(alignment: .leading, spacing: 2) {
                    ForEach(missingRequired, id: \.name) { dep in
                        Text("Missing: \(dep.name)  \u{2192}  \(dep.hint)")
                    }
                    if !missingOptional.isEmpty {
                        ForEach(missingOptional, id: \.name) { dep in
                            Text("Optional: \(dep.name)  \u{2192}  \(dep.hint)")
                        }
                    }
                }
            } else if !diag.sessionExists {
                Text("No tproj session  \u{2192}  Run: tproj")
            } else {
                Text("No active columns in tproj-workspace")
            }
        } else {
            Text("Checking dependencies...")
        }
    }

    @ViewBuilder
    private func memorySection() -> some View {
        VStack(alignment: .leading, spacing: 3) {
            if let status = vm.memoryStatus {
                let sys = status.system
                HStack(spacing: 4) {
                    Text("Free \(sys.freeMB)M")
                        .font(GhosttyTheme.current.font(size: 11, weight: .semibold, monospaced: true))
                        .foregroundStyle(memorySeverityColor(freeMB: sys.freeMB))
                    Text("Used \(sys.usedMB)M / \(sys.totalMB)M")
                        .font(GhosttyTheme.current.font(size: 11, weight: .medium, monospaced: true))
                        .foregroundStyle(GhosttyTheme.current.textSecondary)
                        .lineLimit(1)
                        .truncationMode(.tail)
                    Spacer(minLength: 0)
                    if let updated = vm.memoryLastUpdatedAt {
                        Text(updatedTimeText(updated))
                            .font(GhosttyTheme.current.font(size: 11, weight: .medium, monospaced: true))
                            .foregroundStyle(GhosttyTheme.current.textTertiary)
                    }
                }

                Text(memoryBreakdownText(status.categories))
                    .font(GhosttyTheme.current.font(size: 11, weight: .medium, monospaced: true))
                    .foregroundStyle(GhosttyTheme.current.textSecondary)
                    .fixedSize(horizontal: false, vertical: true)

                usageBar(usedMB: sys.usedMB, totalMB: sys.totalMB, color: memorySeverityColor(freeMB: sys.freeMB))
                ecosystemBar(status.categories)

                HStack(spacing: 4) {
                    Text("Guard")
                        .font(GhosttyTheme.current.font(size: 11, weight: .medium, monospaced: true))
                        .foregroundStyle(GhosttyTheme.current.textSecondary)
                    Text(status.guardState)
                        .font(GhosttyTheme.current.font(size: 11, weight: .semibold, monospaced: true))
                        .foregroundStyle(guardColor(status.guardState))
                    Spacer(minLength: 0)
                }

                let columnMap = status.columns.reduce(into: [Int: MonitorColumn]()) { acc, item in
                    acc[item.column] = item
                }
                ForEach(vm.liveColumns.sorted(by: { $0.column < $1.column })) { column in
                    let colMem = columnMap[column.column]
                    HStack(spacing: 4) {
                        Text("#\(column.column)")
                            .font(GhosttyTheme.current.font(size: 10, weight: .heavy, monospaced: true))
                            .foregroundStyle(GhosttyTheme.current.textSecondary)
                        Text(columnPrimaryName(column))
                            .font(GhosttyTheme.current.font(size: 10, weight: .semibold))
                            .foregroundStyle(GhosttyTheme.current.textSecondary)
                            .lineLimit(1)
                        Spacer(minLength: 0)
                        Text("\(colMem?.ccMB ?? 0)/\(colMem?.codexMB ?? 0)")
                            .font(GhosttyTheme.current.font(size: 10, weight: .medium, monospaced: true))
                            .foregroundStyle(GhosttyTheme.current.textTertiary)
                        Text("\(colMem?.totalMB ?? 0)M")
                            .font(GhosttyTheme.current.font(size: 10, weight: .semibold, monospaced: true))
                            .foregroundStyle(GhosttyTheme.current.textPrimary)
                    }
                }
            } else {
                Text("Loading monitor...")
                    .font(GhosttyTheme.current.font(size: 11, weight: .medium))
                    .foregroundStyle(GhosttyTheme.current.textSecondary)
            }

            if let error = vm.memoryErrorText, !error.isEmpty {
                Text(error)
                    .font(GhosttyTheme.current.font(size: 10, weight: .medium))
                    .foregroundStyle(GhosttyTheme.current.accentRed.opacity(0.92))
                    .lineLimit(2)
            }
        }
    }

    @ViewBuilder
    private func monitorSection() -> some View {
        VStack(alignment: .leading, spacing: 3) {
            let panes = vm.memoryStatus?.panes ?? []
            let categories = vm.memoryStatus?.categories ?? [:]
            let ccPanes = panes
                .filter { $0.agentType == "cc" }
                .sorted(by: monitorPaneSort)
            let codexPanes = panes
                .filter { $0.agentType == "codex" }
                .sorted(by: monitorPaneSort)

            monitorGroup(title: "CC", panes: ccPanes, summary: monitorSummaryText(title: "CC", panes: ccPanes, categories: categories))
            monitorGroup(title: "Codex", panes: codexPanes, summary: monitorSummaryText(title: "Codex", panes: codexPanes, categories: categories))

            if panes.isEmpty {
                Text("No pane monitor data")
                    .font(GhosttyTheme.current.font(size: 11, weight: .medium))
                    .foregroundStyle(GhosttyTheme.current.textSecondary)
            } else {
                Text("Legend: C=Claude/CC, M=MCP, X=Codex, O=Other")
                    .font(GhosttyTheme.current.font(size: 11, weight: .medium, monospaced: true))
                    .foregroundStyle(GhosttyTheme.current.textTertiary)
                    .lineLimit(1)
                    .truncationMode(.tail)
            }
        }
    }

    @ViewBuilder
    private func monitorGroup(title: String, panes: [MonitorPane], summary: String) -> some View {
        HStack(spacing: 4) {
            Text(title)
                .font(GhosttyTheme.current.font(size: 11, weight: .bold))
                .foregroundStyle(GhosttyTheme.current.textPrimary)
            Text("(\(summary))")
                .font(GhosttyTheme.current.font(size: 11, weight: .medium, monospaced: true))
                .foregroundStyle(GhosttyTheme.current.textTertiary)
                .lineLimit(1)
                .truncationMode(.tail)
            Spacer(minLength: 0)
        }

        if panes.isEmpty {
            Text("none")
                .font(GhosttyTheme.current.font(size: 10, weight: .medium, monospaced: true))
                .foregroundStyle(GhosttyTheme.current.textTertiary)
        } else {
            ForEach(panes) { pane in
                HStack(spacing: 4) {
                    Text(pane.column.map { "#\($0)" } ?? "--")
                        .font(GhosttyTheme.current.font(size: 11, weight: .heavy, monospaced: true))
                        .foregroundStyle(GhosttyTheme.current.textSecondary)
                    Text(pane.project.isEmpty ? pane.window : pane.project)
                        .font(GhosttyTheme.current.font(size: 11, weight: .semibold))
                        .foregroundStyle(GhosttyTheme.current.textSecondary)
                        .lineLimit(1)
                        .truncationMode(.tail)
                    Spacer(minLength: 0)
                    Text(paneMetricText(pane))
                        .font(GhosttyTheme.current.font(size: 11, weight: .semibold, monospaced: true))
                        .foregroundStyle(GhosttyTheme.current.textPrimary)
                        .lineLimit(1)
                        .truncationMode(.tail)
                    Circle()
                        .fill(paneStateColor(pane.state))
                        .frame(width: 5, height: 5)
                }
            }
        }
    }

    private func usageBar(usedMB: Int, totalMB: Int, color: Color) -> some View {
        let safeTotal = max(totalMB, 1)
        let ratio = min(max(CGFloat(usedMB) / CGFloat(safeTotal), 0), 1)

        return ZStack(alignment: .leading) {
            RoundedRectangle(cornerRadius: 2, style: .continuous)
                .fill(GhosttyTheme.current.foreground.opacity(0.08))
            RoundedRectangle(cornerRadius: 2, style: .continuous)
                .fill(color.opacity(0.9))
                .frame(maxWidth: .infinity, alignment: .leading)
                .mask(
                    GeometryReader { proxy in
                        Rectangle()
                            .frame(width: proxy.size.width * ratio, alignment: .leading)
                            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .leading)
                    }
                )
        }
        .frame(height: 6)
    }

    private func ecosystemBar(_ categories: [String: MonitorCategory]) -> some View {
        let parts: [(String, Color)] = [
            ("cc_sessions", GhosttyTheme.current.accentGreen),
            ("mcp_servers", GhosttyTheme.current.accentYellow),
            ("codex", GhosttyTheme.current.accentBlue),
            ("chrome", GhosttyTheme.current.accentCyan),
            ("slack", GhosttyTheme.current.accentRed)
        ]
        let values = parts.map { max(Double(categories[$0.0]?.mb ?? 0), 0) }
        let total = max(values.reduce(0, +), 1)

        return GeometryReader { geo in
            ZStack(alignment: .leading) {
                RoundedRectangle(cornerRadius: 2, style: .continuous)
                    .fill(GhosttyTheme.current.foreground.opacity(0.08))
                ForEach(Array(parts.enumerated()), id: \.offset) { idx, pair in
                    let prefix = values.prefix(idx).reduce(0, +)
                    let x = geo.size.width * CGFloat(prefix / total)
                    let width = geo.size.width * CGFloat(values[idx] / total)
                    Rectangle()
                        .fill(pair.1.opacity(0.92))
                        .frame(width: width > 0 ? max(width, 1) : 0, height: 6)
                        .offset(x: x)
                }
            }
            .clipShape(RoundedRectangle(cornerRadius: 2, style: .continuous))
        }
        .frame(height: 6)
    }

    private func memoryBreakdownText(_ categories: [String: MonitorCategory]) -> String {
        let cc = categories["cc_sessions"]?.mb ?? 0
        let mcp = categories["mcp_servers"]?.mb ?? 0
        let cdx = categories["codex"]?.mb ?? 0
        let chr = categories["chrome"]?.mb ?? 0
        let slk = categories["slack"]?.mb ?? 0
        return "(CC \(cc) | MCP \(mcp) | Cdx \(cdx) | Chr \(chr) | Slk \(slk))"
    }

    private func monitorSummaryText(title: String, panes: [MonitorPane], categories: [String: MonitorCategory]) -> String {
        let totalMB = panes.reduce(0) { $0 + $1.rssMB }
        let active = panes.filter { $0.state.lowercased() == "active" }.count

        if title == "CC" {
            let mcpMB = categories["mcp_servers"]?.mb ?? 0
            let mcpCount = categories["mcp_servers"]?.count ?? 0
            return "\(panes.count), \(totalMB)M, A\(active) | MCP \(mcpMB)/\(mcpCount)"
        }

        let chrMB = categories["chrome"]?.mb ?? 0
        let slkMB = categories["slack"]?.mb ?? 0
        return "\(panes.count), \(totalMB)M, A\(active) | Chr \(chrMB) Slk \(slkMB)"
    }

    private func paneMetricText(_ pane: MonitorPane) -> String {
        let c = pane.bucketCMB
        let m = pane.bucketMMB
        let x = pane.bucketXMB
        let o = pane.bucketOMB

        // Save horizontal space:
        // - CC rows omit X and fold it into O
        // - Codex rows omit C and fold it into O
        if pane.agentType == "cc" {
            return "\(pane.rssMB)M(C\(c)+M\(m)+O\(o + x))"
        }
        if pane.agentType == "codex" {
            return "\(pane.rssMB)M(X\(x)+M\(m)+O\(o + c))"
        }
        return "\(pane.rssMB)M(M\(m)+O\(o + c + x))"
    }

    private func monitorPaneSort(_ lhs: MonitorPane, _ rhs: MonitorPane) -> Bool {
        if lhs.rssMB != rhs.rssMB { return lhs.rssMB > rhs.rssMB }

        let lhsColumn = lhs.column ?? Int.max
        let rhsColumn = rhs.column ?? Int.max
        if lhsColumn != rhsColumn { return lhsColumn < rhsColumn }

        let lhsName = lhs.project.isEmpty ? lhs.window : lhs.project
        let rhsName = rhs.project.isEmpty ? rhs.window : rhs.project
        if lhsName != rhsName { return lhsName.localizedCaseInsensitiveCompare(rhsName) == .orderedAscending }

        return lhs.id < rhs.id
    }

    private func memorySeverityColor(freeMB: Int) -> Color {
        if freeMB <= 200 { return GhosttyTheme.current.accentRed }
        if freeMB <= 500 { return GhosttyTheme.current.accentYellow }
        return GhosttyTheme.current.accentGreen
    }

    private func guardColor(_ state: String) -> Color {
        switch state.lowercased() {
        case "running":
            return GhosttyTheme.current.accentGreen
        case "stopped":
            return GhosttyTheme.current.accentRed
        default:
            return GhosttyTheme.current.textTertiary
        }
    }

    private func paneStateColor(_ state: String) -> Color {
        switch state.lowercased() {
        case "active":
            return GhosttyTheme.current.accentGreen
        case "idle":
            return GhosttyTheme.current.accentYellow
        default:
            return GhosttyTheme.current.textTertiary
        }
    }

    private func updatedTimeText(_ date: Date) -> String {
        let formatter = DateFormatter()
        formatter.dateFormat = "HH:mm:ss"
        return formatter.string(from: date)
    }

    private func compactStatus(_ text: String) -> String {
        if let t = text.split(separator: ": ").last, t.contains(":") {
            return String(t)
        }
        return text
    }

    private func projectPrimaryName(_ project: WorkspaceProject) -> String {
        let alias = project.alias.trimmingCharacters(in: .whitespacesAndNewlines)
        let projectName = project.projectName
        if !alias.isEmpty && alias != projectName {
            return alias
        }
        return projectName
    }

    private func projectDetail(_ project: WorkspaceProject) -> String? {
        let alias = project.alias.trimmingCharacters(in: .whitespacesAndNewlines)
        let projectName = project.projectName
        if project.type == "remote" {
            let host = project.host.trimmingCharacters(in: .whitespacesAndNewlines)
            if !host.isEmpty {
                if !alias.isEmpty && alias != projectName {
                    return "\(projectName) · @\(host)"
                }
                return "@\(host)"
            }
        }
        if !alias.isEmpty && alias != projectName {
            return projectName
        }
        return nil
    }

    private func columnPrimaryName(_ column: LiveColumn) -> String {
        if let exact = vm.workspaceProjects.first(where: { $0.path == column.projectPath }) {
            let alias = exact.alias.trimmingCharacters(in: .whitespacesAndNewlines)
            if !alias.isEmpty && alias != exact.projectName {
                return alias
            }
            return exact.projectName
        }
        return column.projectName
    }

    private func columnMeta(_ column: LiveColumn) -> String? {
        guard column.hostLabel != "local" else {
            return nil
        }
        let host = column.hostLabel.replacingOccurrences(of: "remote@", with: "")
        if host.isEmpty || host == "remote" {
            return "@remote"
        }
        return "@\(host)"
    }

    private func liveHostLabel(_ column: LiveColumn) -> String {
        if let host = columnMeta(column) {
            return host
        }
        return "lcl"
    }

    // Per-project role-mode menu. Mode and conversation main are separate
    // choices at the first level; the latter is UI preference, not role authority.
    @ViewBuilder
    private func roleModeBadge(projectPath: String, host: String?) -> some View {
        let canWrite = !projectPath.isEmpty && (host == nil || host?.isEmpty == false)
        let mode = canWrite ? vm.roleMode(forProjectPath: projectPath, host: host) : .collab
        let main = canWrite ? vm.roleModeMain(forProjectPath: projectPath, host: host) : ""

        if canWrite {
            Menu {
                Section("Mode") {
                    ForEach(RoleMode.allCases, id: \.rawValue) { candidate in
                        Button {
                            Task { await vm.setRoleMode(candidate, main: main, forProjectPath: projectPath, host: host) }
                        } label: {
                            Label(candidate.displayName, systemImage: candidate == mode ? "checkmark" : "circle")
                        }
                    }
                }
                Section("Main conversation") {
                    Button {
                        Task { await vm.setRoleMode(mode, main: "cdx", forProjectPath: projectPath, host: host) }
                    } label: {
                        Label("Cdx", systemImage: main == "cdx" ? "checkmark" : "circle")
                    }
                    Button {
                        Task { await vm.setRoleMode(mode, main: "cc", forProjectPath: projectPath, host: host) }
                    } label: {
                        Label("CC", systemImage: main == "cc" ? "checkmark" : "circle")
                    }
                }
            } label: {
                HStack(spacing: 3) {
                    if vm.roleQueryHasValue(path: projectPath, host: host) {
                        workspaceModePill(mode, dimmed: true)
                    } else {
                        Text("Role ?").font(.caption).foregroundStyle(.secondary)
                    }
                    if vm.roleQueryIsStale(path: projectPath, host: host) {
                        Image(systemName: "exclamationmark.circle").foregroundStyle(.secondary)
                    }
                }
            }
            // .button + .plain keeps the custom pill; borderlessButton redraws it as plain text.
            .menuStyle(.button)
            .buttonStyle(.plain)
            .menuIndicator(.hidden)
            .fixedSize()
            .help(vm.roleQueryIsStale(path: projectPath, host: host)
                  ? "Role query unavailable; showing last known state, or unknown if never loaded"
                  : roleModeBadgeLabel(mode: mode, main: main))
        } else {
            workspaceModePill(.collab, dimmed: true)
                .opacity(0.5)
                .help("role mode: collab (remote)")
        }
    }

    private func ccCacheSummary(_ column: LiveColumn) -> (text: String, tint: Color, help: String)? {
        guard column.hostLabel == "local", !column.claudePaneIDs.isEmpty else { return nil }
        do {
            let hours = vm.keepWarmHours(forProjectPath: column.projectPath)
            let session = vm.keepWarmSessionsByColumn[column.column]
            let outcome = vm.keepWarmOutcomesByColumn[column.column]
            let remaining = session?.cacheExpiresAt?.timeIntervalSinceNow
            // Show the cache time whenever the expiry is known (as statusline does).
            // A missing last-prompt time only means the keep-warm window is unknown.
            let unavailable = hours > 0 && remaining == nil
            let windowUnknown = hours > 0 && remaining != nil && session?.lastUserPromptAt == nil
            let windowOver = hours > 0 && session?.lastUserPromptAt.map {
                Date().timeIntervalSince($0) >= Double(hours * 3600)
            } == true
            let issue = outcome.map { $0.result != "sent" } ?? false
            let cacheText: String = {
                if unavailable { return "--" }
                if windowOver { return "done" }
                guard let remaining else { return "--" }
                if remaining <= 0 { return "cold" }
                return "\(Int(ceil(remaining / 60)))m"
            }()
            let label: String = {
                if hours == 0 { return "Off" }
                if unavailable { return "wait·\(hours)h" }
                if windowOver { return "Done·\(hours)h" }
                return "\(cacheText)·\(hours)h\(windowUnknown ? "?" : "")\(issue ? " !" : "")"
            }()
            let tint: Color = {
                if hours == 0 || windowOver || unavailable { return GhosttyTheme.current.textTertiary }
                if issue || (remaining ?? .infinity) < 600 { return GhosttyTheme.current.accentYellow }
                return GhosttyTheme.current.accentGreen
            }()

            return (label, tint, keepWarmTooltip(session: session, hours: hours, outcome: outcome))
        }
    }

    private func remoteProject(for column: LiveColumn) -> WorkspaceProject? {
        guard column.hostLabel.hasPrefix("remote@") else { return nil }
        let host = String(column.hostLabel.dropFirst("remote@".count))
        return vm.workspaceProjects.first { $0.type == "remote" && $0.host == host && $0.path == column.projectPath }
    }

    private func remoteCCCacheSummary(_ project: WorkspaceProject) -> (text: String, tint: Color, help: String) {
        let state = vm.remoteCacheState(project)
        guard let hours = vm.remoteCCCacheHours["\(project.host)|\(project.path)"] else {
            return ("?", GhosttyTheme.current.textTertiary, "Remote CC cache status unavailable; no server value was read.")
        }
        let label = hours == 0 ? "Off" : "\(hours)h"
        let tint = hours == 0 ? GhosttyTheme.current.textTertiary : GhosttyTheme.current.accentGreen
        return (label, tint, "\(state)\nRead from \(project.host); changes apply to the exact remote project path.")
    }

    @ViewBuilder
    private func remoteCCCacheMenu(_ project: WorkspaceProject) -> some View {
        let summary = remoteCCCacheSummary(project)
        Menu {
            Picker("CC Keep warm", selection: Binding(
                get: { vm.remoteCCCacheHours["\(project.host)|\(project.path)"] ?? -1 },
                set: { value in
                    guard [0, 1, 3, 6, 12].contains(value) else { return }
                    Task { await vm.setRemoteCCCacheHours(value, project: project) }
                }
            )) {
                if vm.remoteCCCacheHours["\(project.host)|\(project.path)"] == nil {
                    Text("Unavailable").tag(-1)
                } else {
                    ForEach([0, 1, 3, 6, 12], id: \.self) { Text($0 == 0 ? "Off" : "\($0)h").tag($0) }
                }
            }
            .disabled(vm.remoteCCCacheHours["\(project.host)|\(project.path)"] == nil || vm.isBusy)
        } label: {
            workspaceAgentBadge("CC", detail: workspaceBadgeDetail(summary.text), width: workspaceRowSlots.cc,
                                running: false, tint: summary.tint, isMain: false)
        }
        .menuStyle(.button)
        .buttonStyle(.plain)
        .menuIndicator(.hidden)
        .fixedSize()
        .help(summary.help)
        .onAppear { Task { await vm.refreshRemoteCache(host: project.host) } }
    }

    private func cdxCacheSummary(_ column: LiveColumn) -> (text: String, tint: Color, help: String)? {
        guard column.hostLabel == "local", !column.codexPaneIDs.isEmpty else { return nil }
        do {
            let state = vm.codexCacheStatesByColumn[column.column]
            let sample = state?.lastTokenSample
            let outcome = vm.codexPokeOutcomesByColumn[column.column]
            let hit: String = {
                guard let sample, sample.inputTokens > 0 else { return "--" }
                return "\(Int((Double(sample.cachedInputTokens) / Double(sample.inputTokens) * 100).rounded()))%"
            }()
            let turn = state?.turn ?? "unknown"
            // A turn cut off mid-run (Esc) never logs task_complete; after 10 quiet
            // minutes call it stalled rather than busy. Poke stays off either way.
            let stalled = turn == "working" && (state?.quietSeconds ?? 0) > 600
            // The hit ratio only changes when a turn runs, so the row shows what
            // moves: how long Cdx has been quiet and when the next auto poke is due.
            let cdxHours = vm.cdxKeepWarmHours(forProjectPath: column.projectPath)
            let quietMin = (state?.quietSeconds ?? 0) / 60
            let quietText = quietMin >= 60 ? "\(quietMin / 60)h" : "\(quietMin)m"
            let windowOpen = state?.lastUserDate.map {
                Date().timeIntervalSince($0) < Double(cdxHours * 3600)
            } ?? false
            // Same shape as the CC row: "<time left> · <keep-warm>". Codex publishes
            // no expiry, so time left is counted against the 30m auto-poke interval.
            let leftMin = max(0, CodexPaneCacheState.autoPokeQuietSeconds / 60 - quietMin)
            let cacheText: String = {
                if state == nil || turn == "unknown" { return "--" }
                if stalled { return "stalled" }
                if turn == "working" { return "busy" }
                return leftMin == 0 ? "cold" : "\(leftMin)m"
            }()
            let label: String = {
                if cdxHours == 0 { return "Off" }
                if !windowOpen && turn == "idle" { return "Done·\(cdxHours)h" }
                return "\(cacheText)·\(cdxHours)h"
            }()
            let tint: Color = {
                if cdxHours == 0 || !windowOpen || turn != "idle" { return GhosttyTheme.current.textTertiary }
                return leftMin < 10 ? GhosttyTheme.current.accentYellow : GhosttyTheme.current.accentGreen
            }()
            let blockReason = state == nil ? "no session log" : state?.pokeBlockReason
            let help = "Last turn cached: \(hit)\n" + [
                "Quiet for \(quietText); auto poke after 30m quiet while within the keep-warm hours of your last message.",
                blockReason.map { "Poke now is off: \($0)" },
                outcome.map { "Last poke: \(DateFormatter.localizedString(from: $0.at, dateStyle: .none, timeStyle: .short)) \($0.result)" }
            ].compactMap { $0 }.joined(separator: "\n")
            return (label, tint, help)
        }
    }

    /// Every per-column setting behind one pill: role mode, main conversation and
    /// both agents' keep-warm. The popover stays open while settings change.
    @ViewBuilder
    private func columnSettingsPill(_ column: LiveColumn) -> some View {
        let isLocal = column.hostLabel == "local" && !column.projectPath.isEmpty
        let host = column.hostLabel.hasPrefix("remote@")
            ? String(column.hostLabel.dropFirst("remote@".count)) : nil
        let remoteProject = remoteProject(for: column)
        let canWrite = !column.projectPath.isEmpty && (isLocal || host != nil)
        let mode = canWrite ? vm.roleMode(forProjectPath: column.projectPath, host: host) : .collab
        let main = canWrite ? vm.roleModeMain(forProjectPath: column.projectPath, host: host) : ""
        let cc = ccCacheSummary(column)
        let cdx = cdxCacheSummary(column)
        let remoteCC = remoteProject.map(remoteCCCacheSummary)
        if canWrite {
            Button {
                cachePopoverColumn = column.column
            } label: {
                // Everything readable before clicking: mode (and main side), then each
                // agent's cache state with its keep-warm setting, in that agent's color.
                // Mode only; each agent's cache state lives in its CC/Cdx badge.
                workspaceModePill(mode)
            }
            .buttonStyle(.plain)
            .fixedSize()
            .popover(isPresented: Binding(
                get: { cachePopoverColumn == column.column },
                set: { if !$0 { cachePopoverColumn = nil } }
            ), arrowEdge: .bottom) {
                VStack(alignment: .leading, spacing: 10) {
                    VStack(alignment: .leading, spacing: 4) {
                        Text("Mode").font(GhosttyTheme.current.font(size: 12, weight: .bold))
                        Picker("Mode", selection: Binding(get: { mode }, set: { value in
                            Task { await vm.setRoleMode(value, main: main, forProjectPath: column.projectPath, host: host) }
                        })) {
                            ForEach(RoleMode.allCases, id: \.rawValue) { Text($0.displayName).tag($0) }
                        }
                        .pickerStyle(.segmented).labelsHidden().frame(width: 220)
                        Text("Main conversation").font(GhosttyTheme.current.font(size: 12, weight: .bold))
                        Picker("Main", selection: Binding(get: { main }, set: { value in
                            Task { await vm.setRoleMode(mode, main: value, forProjectPath: column.projectPath, host: host) }
                        })) {
                            Text("CC").tag("cc")
                            Text("Cdx").tag("cdx")
                        }
                        .pickerStyle(.segmented).labelsHidden().frame(width: 220)
                    }
                    if let cc {
                        cacheAgentControls(title: "CC", summary: cc,
                            hours: vm.keepWarmHours(forProjectPath: column.projectPath),
                            canPoke: vm.claudeCacheObservationsByColumn[column.column] != nil,
                            setHours: { await vm.setKeepWarmHours($0, forProjectPath: column.projectPath) },
                            poke: { await vm.pokeLocalKeepWarm(column: column) })
                    }
                    if let cdx {
                        let state = vm.codexCacheStatesByColumn[column.column]
                        cacheAgentControls(title: "Cdx", summary: cdx,
                            hours: vm.cdxKeepWarmHours(forProjectPath: column.projectPath),
                            canPoke: state != nil && state?.pokeBlockReason == nil,
                            setHours: { await vm.setKeepWarmHours($0, forProjectPath: column.projectPath, codex: true) },
                            poke: { await vm.pokeCodex(column: column) })
                    }
                    if let remoteProject, let remoteCC {
                        remoteCCCacheControls(project: remoteProject, summary: remoteCC)
                    }
                }
                .padding(12)
                .onAppear {
                    if let remoteProject {
                        Task { await vm.refreshRemoteCache(host: remoteProject.host) }
                    }
                }
            }
            .help([cc.map { "CC " + $0.text + "\n" + $0.help }, remoteCC.map { "CC " + $0.text + "\n" + $0.help }, cdx.map { "Cdx " + $0.text + "\n" + $0.help }]
                .compactMap { $0 }.joined(separator: "\n\n"))
        } else {
            workspaceModePill(.collab)
                .opacity(0.5)
                .help("role mode: collab (remote)")
        }
    }

    private func remoteCCCacheControls(project: WorkspaceProject,
                                       summary: (text: String, tint: Color, help: String)) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack {
                Text("CC").font(GhosttyTheme.current.font(size: 12, weight: .bold))
                Text(summary.text)
                    .font(GhosttyTheme.current.font(size: 12, weight: .medium, monospaced: true))
                    .foregroundStyle(summary.tint)
                Spacer()
                Text("remote")
                    .font(GhosttyTheme.current.font(size: 10, weight: .medium, monospaced: true))
                    .foregroundStyle(GhosttyTheme.current.textTertiary)
            }
            Picker("CC Keep warm", selection: Binding(
                get: { vm.remoteCCCacheHours["\(project.host)|\(project.path)"] ?? -1 },
                set: { value in
                    guard [0, 1, 3, 6, 12].contains(value) else { return }
                    Task { await vm.setRemoteCCCacheHours(value, project: project) }
                }
            )) {
                if vm.remoteCCCacheHours["\(project.host)|\(project.path)"] == nil {
                    Text("Unavailable").tag(-1)
                } else {
                    ForEach([0, 1, 3, 6, 12], id: \.self) { Text($0 == 0 ? "Off" : "\($0)h").tag($0) }
                }
            }
            .pickerStyle(.segmented)
            .labelsHidden()
            .frame(width: 220)
            .disabled(vm.remoteCCCacheHours["\(project.host)|\(project.path)"] == nil || vm.isBusy)
            .help(summary.help)
        }
        .help(summary.help)
    }

    private func cacheAgentControls(title: String, summary: (text: String, tint: Color, help: String),
                                    hours: Int, canPoke: Bool,
                                    setHours: @escaping (Int) async -> Void,
                                    poke: @escaping () async -> Void) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack {
                Text(title).font(GhosttyTheme.current.font(size: 12, weight: .bold))
                Text(summary.text)
                    .font(GhosttyTheme.current.font(size: 12, weight: .medium, monospaced: true))
                    .foregroundStyle(summary.tint)
                Spacer()
                Button("Poke now") { Task { await poke() } }
                    .disabled(!canPoke)
            }
            Picker("Keep warm", selection: Binding(get: { hours }, set: { value in Task { await setHours(value) } })) {
                ForEach([0, 1, 3, 6, 12], id: \.self) { Text($0 == 0 ? "Off" : "\($0)h").tag($0) }
            }
            .pickerStyle(.segmented)
            .labelsHidden()
            .frame(width: 220)
            .help(summary.help)
        }
        .help(summary.help)
    }

    private func keepWarmTooltip(session: KeepWarmSession?, hours: Int, outcome: AppViewModel.KeepWarmPokeOutcome?) -> String {
        func time(_ date: Date?) -> String {
            guard let date else { return "--" }
            return DateFormatter.localizedString(from: date, dateStyle: .none, timeStyle: .short)
        }
        let until = hours > 0 ? session?.lastUserPromptAt?.addingTimeInterval(Double(hours * 3600)) : nil
        return [
            "Cache expires: \(time(session?.cacheExpiresAt))",
            "Last user prompt: \(time(session?.lastUserPromptAt))",
            "Last poke: \(time(outcome?.at)) \(outcome?.result ?? "--")",
            "Keep warm until: \(time(until))"
        ].joined(separator: "\n")
    }

    // Accent color for a role mode: green (collab, the healthy everyday state),
    // cyan (assist), red (solo). Shared by the badge and the lead-side button.
    private func roleModeTint(_ mode: RoleMode) -> Color {
        switch mode {
        case .collab: return GhosttyTheme.current.accentGreen
        case .assist: return GhosttyTheme.current.accentCyan
        case .solo: return GhosttyTheme.current.accentRed
        }
    }

    private func columnAgentNamesText(_ column: LiveColumn) -> String? {
        let names = column.agentNames.sorted()
        guard !names.isEmpty else { return nil }
        return "Agents: " + names.joined(separator: ", ")
    }

    private func pill(_ text: String, tint: Color) -> some View {
        // Never wrap a pill onto two lines (e.g. "@macmini"); a narrow row may
        // cut off what is to its right instead.
        Text(text)
            .font(GhosttyTheme.current.font(size: 9, weight: .bold))
            .lineLimit(1)
            .fixedSize(horizontal: true, vertical: false)
            .padding(.horizontal, 4)
            .padding(.vertical, 2)
            .background(
                Capsule(style: .circular)
                    .fill(tint.opacity(0.24))
            )
            .foregroundStyle(tint.opacity(0.95))
    }
}

// MARK: - Collapsed Bar View

struct CollapsedBarView: View {
    let onExpand: () -> Void
    @State private var isHovered = false

    var body: some View {
        Color.clear
            .overlay {
                ZStack {
                    GhosttyTheme.current.accentCyan.opacity(isHovered ? 0.5 : 0.3)
                    Image(systemName: "chevron.right")
                        .font(.system(size: 8, weight: .bold))
                        .foregroundStyle(GhosttyTheme.current.textSecondary)
                }
            }
            .contentShape(Rectangle())
            .onTapGesture { onExpand() }
            .onHover { hovering in
                isHovered = hovering
                if hovering {
                    NSCursor.resizeLeftRight.push()
                } else {
                    NSCursor.pop()
                }
            }
    }
}

struct WindowAccessor: NSViewRepresentable {
    let onResolve: (NSWindow) -> Void

    func makeNSView(context: Context) -> NSView {
        let view = NSView()
        DispatchQueue.main.async {
            if let window = view.window {
                onResolve(window)
            }
        }
        return view
    }

    func updateNSView(_ nsView: NSView, context: Context) {
        DispatchQueue.main.async {
            if let window = nsView.window {
                onResolve(window)
            }
        }
    }
}

struct GapDropDelegate: DropDelegate {
    let insertionIndex: Int
    let totalCount: Int
    @Binding var draggingColumnID: Int?
    @Binding var dropInsertionIndex: Int?
    @Binding var isDragActive: Bool
    let viewModel: AppViewModel

    func dropEntered(info: DropInfo) {
        guard isDragActive, draggingColumnID != nil else {
            dropInsertionIndex = nil
            return
        }
        dropInsertionIndex = clampedInsertionIndex
    }

    func dropExited(info: DropInfo) {
        if dropInsertionIndex == clampedInsertionIndex {
            dropInsertionIndex = nil
        }
    }

    func performDrop(info: DropInfo) -> Bool {
        guard let source = draggingColumnID else {
            dropInsertionIndex = nil
            isDragActive = false
            return false
        }
        let destination = clampedInsertionIndex
        dropInsertionIndex = nil
        draggingColumnID = nil
        isDragActive = false
        Task {
            await viewModel.moveColumn(from: source, toInsertionIndex: destination)
        }
        return true
    }

    func dropUpdated(info: DropInfo) -> DropProposal? {
        guard isDragActive, draggingColumnID != nil else {
            dropInsertionIndex = nil
            return DropProposal(operation: .cancel)
        }
        dropInsertionIndex = clampedInsertionIndex
        return DropProposal(operation: .move)
    }

    private var clampedInsertionIndex: Int {
        min(max(insertionIndex, 0), totalCount)
    }
}

struct RowDropFallbackDelegate: DropDelegate {
    let rowIndex: Int
    let totalCount: Int
    @Binding var draggingColumnID: Int?
    @Binding var dropInsertionIndex: Int?
    @Binding var isDragActive: Bool
    let viewModel: AppViewModel

    func dropEntered(info: DropInfo) {
        guard isDragActive, draggingColumnID != nil else {
            dropInsertionIndex = nil
            return
        }
        dropInsertionIndex = resolvedInsertionIndex(info: info)
    }

    func dropExited(info: DropInfo) {
        let upper = rowIndex
        let lower = min(rowIndex + 1, totalCount)
        if dropInsertionIndex == upper || dropInsertionIndex == lower {
            dropInsertionIndex = nil
        }
    }

    func performDrop(info: DropInfo) -> Bool {
        guard let source = draggingColumnID else {
            dropInsertionIndex = nil
            isDragActive = false
            return false
        }
        let destination = resolvedInsertionIndex(info: info)
        dropInsertionIndex = nil
        draggingColumnID = nil
        isDragActive = false
        Task {
            await viewModel.moveColumn(from: source, toInsertionIndex: destination)
        }
        return true
    }

    func dropUpdated(info: DropInfo) -> DropProposal? {
        guard isDragActive, draggingColumnID != nil else {
            dropInsertionIndex = nil
            return DropProposal(operation: .cancel)
        }
        dropInsertionIndex = resolvedInsertionIndex(info: info)
        return DropProposal(operation: .move)
    }

    private func resolvedInsertionIndex(info: DropInfo) -> Int {
        let rowMidpoint: CGFloat = 20
        let candidate = info.location.y < rowMidpoint ? rowIndex : rowIndex + 1
        return min(max(candidate, 0), totalCount)
    }
}

final class AppDelegate: NSObject, NSApplicationDelegate {
    weak var mainWindow: NSWindow?

    func applicationDidFinishLaunching(_ notification: Notification) {
        if ProcessInfo.processInfo.arguments.contains("--server") { return }
        // tproj is controlled from its window and menu-bar item. Keeping it an
        // accessory app prevents a disposable running-app icon in the Dock.
        NSApp.setActivationPolicy(.accessory)
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        ProcessInfo.processInfo.arguments.contains("--server")
    }

    private func logMainWindowEvent(_ event: String, window: NSWindow?) {
        guard let window else {
            NSLog("[main-window] event=%@ window=nil", event)
            return
        }
        NSLog(
            "[main-window] event=%@ number=%ld visible=%d mini=%d key=%d main=%d frame=%@",
            event,
            window.windowNumber,
            window.isVisible ? 1 : 0,
            window.isMiniaturized ? 1 : 0,
            window.isKeyWindow ? 1 : 0,
            window.isMainWindow ? 1 : 0,
            NSStringFromRect(window.frame)
        )
    }

    @discardableResult
    func presentMainWindow() -> Bool {
        guard let window = mainWindow else {
            logMainWindowEvent("present-main-window.missing", window: nil)
            return false
        }
        logMainWindowEvent("present-main-window.before", window: window)
        if window.isMiniaturized {
            window.deminiaturize(nil)
        }
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        logMainWindowEvent("present-main-window.after", window: window)
        return true
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        NSLog("[main-window] event=app-reopen hasVisibleWindows=%d", flag ? 1 : 0)
        if !flag {
            if presentMainWindow() {
                NSLog("[main-window] event=app-reopen action=reuse-existing")
                return false
            }
            NSApp.activate(ignoringOtherApps: true)
            NSLog("[main-window] event=app-reopen action=activate-without-window")
            return true
        }
        return false
    }
}

private struct FlipSideButton: View {
    @Environment(\.openWindow) private var openWindow
    var body: some View {
        Button("Flip Side") {
            // Ensure window is visible before flipping
            if (NSApp.delegate as? AppDelegate)?.presentMainWindow() != true {
                NSLog("[main-window] event=flip-side action=open-window")
                openWindow(id: "main")
                NSApp.activate(ignoringOtherApps: true)
            }
            // Post flip after a brief delay to let the window appear and snap
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.3) {
                NotificationCenter.default.post(name: .flipSnapSide, object: nil)
            }
        }
        .keyboardShortcut("f", modifiers: [.command, .shift])
    }
}

@main
struct TprojApp: App {
    @NSApplicationDelegateAdaptor(AppDelegate.self) var appDelegate
    private let serverMode = ProcessInfo.processInfo.arguments.contains("--server")

    init() {
        migrateLegacyAutoZoomPreference()
        clearWindowFrameAutosave()
        loadAppIcon()
    }

    var body: some Scene {
        Window(serverMode ? "tproj server" : "tproj", id: "main") {
            if serverMode {
                ServerModeView()
                    .frame(minWidth: 520, minHeight: 360)
            } else {
                ContentView()
                    .frame(minWidth: 14, maxWidth: 1400, minHeight: 520, idealHeight: 980, maxHeight: 2200)
            }
        }
        .windowStyle(.hiddenTitleBar)
        .defaultSize(width: serverMode ? 680 : 242, height: serverMode ? 480 : 585)
        .windowResizability(.contentMinSize)

        MenuBarExtra("tproj", systemImage: "rectangle.split.3x1") {
            if !serverMode {
                FlipSideButton()
                Divider()
            }
            Button("Quit tproj") { NSApp.terminate(nil) }
        }
    }

    private func loadAppIcon() {
        // 1. .app bundle (dist): icon registered via Info.plist CFBundleIconFile
        if let iconPath = Bundle.main.path(forResource: "AppIcon", ofType: "icns"),
           let icon = NSImage(contentsOfFile: iconPath) {
            NSApplication.shared.applicationIconImage = icon
            return
        }

        // 2. Development build: walk up from the current SwiftPM executable.
        let execURL = URL(fileURLWithPath: ProcessInfo.processInfo.arguments[0])
            .resolvingSymlinksInPath()
        var parent = execURL.deletingLastPathComponent()
        for _ in 0..<5 {
            let devIcon = parent.appendingPathComponent("Resources/AppIcon.icns")
            if let icon = NSImage(contentsOfFile: devIcon.path) {
                NSApplication.shared.applicationIconImage = icon
                return
            }
            parent.deleteLastPathComponent()
        }
    }

    private func migrateLegacyAutoZoomPreference() {
        let defaults = UserDefaults.standard
        let key = "autoZoomEnabled"
        guard defaults.object(forKey: key) == nil,
              let legacy = UserDefaults(suiteName: "tproj"),
              let enabled = legacy.object(forKey: key) as? Bool else { return }
        defaults.set(enabled, forKey: key)
    }

    private func clearWindowFrameAutosave() {
        let defaults = UserDefaults.standard
        let keys = defaults.dictionaryRepresentation().keys.filter { $0.hasPrefix("NSWindow Frame ") }
        guard !keys.isEmpty else { return }
        for key in keys {
            defaults.removeObject(forKey: key)
        }
    }
}
