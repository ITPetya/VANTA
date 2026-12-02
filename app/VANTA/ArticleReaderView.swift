import SwiftUI
import WebKit

/// Reader for one article. Free articles open as reading mode (text and images of the page,
/// rebuilt without the scripts of the page); paid articles open in the embedded browser, whose
/// cookies persist, so the user signs in once with their own subscription. Nothing is
/// circumvented and no full text leaves the device: only time, depth and length are reported.
struct ArticleReaderView: View {
    let item: NewsItem
    @ObservedObject var news: NewsManager
    @Environment(\.dismiss) private var dismiss
    @Environment(\.scenePhase) private var scenePhase

    @StateObject private var tracker = ReadingTracker()
    @State private var readerHTML: String?
    @State private var loadFailed = false
    @State private var useFullPage: Bool

    init(item: NewsItem, news: NewsManager) {
        self.item = item
        self.news = news
        // Paid articles never go through reading mode (it would show only the teaser).
        _useFullPage = State(initialValue: item.paywall)
    }

    var body: some View {
        NavigationStack {
            content
                .navigationTitle(item.source)
                .navigationBarTitleDisplayMode(.inline)
                .toolbar {
                    ToolbarItem(placement: .cancellationAction) {
                        Button("Fertig") { finish() }
                    }
                    ToolbarItemGroup(placement: .primaryAction) {
                        Button {
                            news.save(item)
                        } label: {
                            Image(systemName: item.saved ? "bookmark.fill" : "bookmark")
                        }
                        .accessibilityLabel("Später lesen")
                        if let url = item.url {
                            ShareLink(item: url) { Image(systemName: "square.and.arrow.up") }
                                .simultaneousGesture(TapGesture().onEnded { news.markShared(item) })
                        }
                    }
                }
        }
        .onAppear { tracker.start(wordCount: nil) }
        .onDisappear { report() }
        // Time only counts in the foreground.
        .onChange(of: scenePhase) { _, phase in
            if phase == .active { tracker.resume() } else { tracker.pause() }
        }
        .task { await loadReaderMode() }
    }

    @ViewBuilder private var content: some View {
        if useFullPage, let url = item.url {
            VStack(spacing: 0) {
                ReaderWebView(mode: .page(url), tracker: tracker)
                if !item.paywall { modeSwitch }
            }
        } else if let html = readerHTML {
            VStack(spacing: 0) {
                ReaderWebView(mode: .html(html), tracker: tracker)
                modeSwitch
            }
        } else if loadFailed, let url = item.url {
            ReaderWebView(mode: .page(url), tracker: tracker)
        } else {
            ProgressView("Artikel wird geladen")
        }
    }

    private var modeSwitch: some View {
        Button(useFullPage ? "Lesemodus" : "Originalseite zeigen") {
            useFullPage.toggle()
        }
        .font(.footnote)
        .padding(8)
    }

    private func loadReaderMode() async {
        guard !item.paywall, let url = item.url else { return }
        if let article = await ArticleExtractor.extract(from: url) {
            readerHTML = article.html
            tracker.wordCount = article.wordCount
        } else {
            loadFailed = true
        }
    }

    private func finish() {
        report()
        dismiss()
    }

    private func report() {
        news.recordReading(item, session: tracker.finish())
    }
}

/// Counts foreground time and remembers the deepest scroll position. Reports one session.
@MainActor
final class ReadingTracker: ObservableObject {
    var wordCount: Int?
    private var accumulated: TimeInterval = 0
    private var startedAt: Date?
    private(set) var scrollPercent = 0
    private(set) var finished = false
    private var reported = false

    func start(wordCount: Int?) {
        self.wordCount = wordCount ?? self.wordCount
        resume()
    }

    func resume() { if startedAt == nil { startedAt = Date() } }

    func pause() {
        if let started = startedAt { accumulated += Date().timeIntervalSince(started) }
        startedAt = nil
    }

    func scrolled(percent: Int, finished: Bool) {
        scrollPercent = max(scrollPercent, min(max(percent, 0), 100))
        if finished { self.finished = true }
    }

    /// The session so far; the second call (the view disappears after "Fertig") is empty.
    func finish() -> ReadingSession {
        pause()
        if reported { return ReadingSession(dwellSeconds: 0, scrollPercent: 0, finished: false) }
        reported = true
        return ReadingSession(
            dwellSeconds: Int(accumulated.rounded()), scrollPercent: scrollPercent,
            finished: finished, wordCount: wordCount)
    }
}

struct ReaderWebView: UIViewRepresentable {
    enum Mode: Equatable {
        case html(String)
        case page(URL)
    }

    let mode: Mode
    let tracker: ReadingTracker

    /// Reports the scroll position. `finished` also when the content fits on the screen.
    private static let script = """
    (function () {
      function report() {
        var h = document.documentElement.scrollHeight - window.innerHeight;
        var p = h <= 0 ? 100 : Math.round(100 * window.scrollY / h);
        window.webkit.messageHandlers.scroll.postMessage({percent: p, finished: p >= 95});
      }
      window.addEventListener('scroll', report, {passive: true});
      window.addEventListener('load', report);
    })();
    """

    func makeCoordinator() -> Coordinator { Coordinator(tracker: tracker) }

    func makeUIView(context: Context) -> WKWebView {
        let configuration = WKWebViewConfiguration()
        // Own, persistent cookie store: the subscription login stays for the next visit.
        configuration.websiteDataStore = .default()
        let controller = WKUserContentController()
        controller.add(context.coordinator, name: "scroll")
        controller.addUserScript(
            WKUserScript(source: Self.script, injectionTime: .atDocumentEnd, forMainFrameOnly: true))
        configuration.userContentController = controller
        let view = WKWebView(frame: .zero, configuration: configuration)
        context.coordinator.loaded = mode
        load(mode, in: view)
        return view
    }

    func updateUIView(_ view: WKWebView, context: Context) {
        guard context.coordinator.loaded != mode else { return }
        context.coordinator.loaded = mode
        load(mode, in: view)
    }

    private func load(_ mode: Mode, in view: WKWebView) {
        switch mode {
        case .html(let html): view.loadHTMLString(html, baseURL: nil)
        case .page(let url): view.load(URLRequest(url: url))
        }
    }

    final class Coordinator: NSObject, WKScriptMessageHandler {
        let tracker: ReadingTracker
        var loaded: Mode?

        init(tracker: ReadingTracker) { self.tracker = tracker }

        func userContentController(
            _ controller: WKUserContentController, didReceive message: WKScriptMessage
        ) {
            guard let body = message.body as? [String: Any],
                  let percent = body["percent"] as? Int
            else { return }
            let finished = body["finished"] as? Bool ?? false
            Task { @MainActor in tracker.scrolled(percent: percent, finished: finished) }
        }
    }
}
