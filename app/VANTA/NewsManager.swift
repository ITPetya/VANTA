import Foundation
import SwiftData

/// Fetches the news list from the server and reports interactions (shown, opened,
/// dismissed). Events are buffered locally and removed from the buffer only after the
/// server confirmed their IDs, so nothing is lost while the server is unreachable.
@MainActor
final class NewsManager: ObservableObject {
    @Published var items: [NewsItem] = []
    /// Links shared to VANTA from other apps (list "Geteilt").
    @Published var sharedItems: [NewsItem] = []
    @Published var lastError: String?
    @Published var lastFetch: Date?

    private let client = ServerClient()
    private let context: ModelContext
    private var isFetching = false
    private var isFlushing = false
    /// Articles reported as shown in this run; the server needs each only once.
    private var reportedShown = Set<UUID>()

    private static let batchSize = 200

    init(container: ModelContainer) {
        self.context = container.mainContext
    }

    // MARK: Fetch

    func refresh() async {
        guard client.isRegistered, !isFetching else { return }
        isFetching = true
        defer { isFetching = false }
        // Send earlier events first: an article dismissed offline must not come back.
        await flushEvents()
        await SharedLinkQueue.flush(client: client)
        do {
            items = try await client.fetchNews()
            lastError = nil
            lastFetch = Date()
        } catch {
            lastError = error.localizedDescription
        }
    }

    /// Sends links that could not be delivered earlier, then loads the list "Geteilt".
    func refreshShared() async {
        guard client.isRegistered else { return }
        await SharedLinkQueue.flush(client: client)
        do {
            sharedItems = try await client.fetchSharedNews()
            lastError = nil
        } catch {
            lastError = error.localizedDescription
        }
    }

    // MARK: Events

    /// Article became visible in the list.
    func markShown(_ item: NewsItem) {
        guard reportedShown.insert(item.id).inserted else { return }
        record(item.id, .shown)
    }

    /// Article opened (the caller opens the link). Counts as read in the list at once.
    func markOpened(_ item: NewsItem) {
        if let index = items.firstIndex(where: { $0.id == item.id }) { items[index].opened = true }
        record(item.id, .opened)
    }

    /// Saved for later reading: shows at once, the server keeps the mark.
    func save(_ item: NewsItem) {
        if let index = items.firstIndex(where: { $0.id == item.id }) { items[index].saved = true }
        record(item.id, .saved)
    }

    func markShared(_ item: NewsItem) {
        record(item.id, .shared)
    }

    /// End of a reading session. Sessions without any time are not reported.
    func recordReading(_ item: NewsItem, session: ReadingSession) {
        guard session.dwellSeconds > 0 else { return }
        context.insert(
            NewsEventRecord(articleID: item.id, event: .read, session: session))
        try? context.save()
        Task { await flushEvents() }
    }

    /// Swipe: hides the article at once and tells the server.
    func dismiss(_ item: NewsItem) {
        items.removeAll { $0.id == item.id }
        record(item.id, .dismissed)
    }

    private func record(_ articleID: UUID, _ event: NewsEventKind) {
        context.insert(NewsEventRecord(articleID: articleID, event: event))
        try? context.save()
        Task { await flushEvents() }
    }

    /// Uploads buffered events in batches. Stops at the first failure; the rest stays buffered.
    func flushEvents() async {
        guard client.isRegistered, !isFlushing else { return }
        isFlushing = true
        defer { isFlushing = false }
        let pending = UploadStatus.pending.rawValue
        while true {
            var descriptor = FetchDescriptor<NewsEventRecord>(
                predicate: #Predicate { $0.statusRaw == pending },
                sortBy: [SortDescriptor(\.createdAt)])
            descriptor.fetchLimit = Self.batchSize
            guard let records = try? context.fetch(descriptor), !records.isEmpty else { return }
            let entries: [[String: Any]] = records.map { record in
                var entry: [String: Any] = [
                    "id": record.id.uuidString.lowercased(),
                    "article_id": record.articleID.uuidString.lowercased(),
                    "event": record.eventRaw,
                    "event_date": UploadDate.string(record.eventDate),
                ]
                // The server accepts these fields only with the event `read`.
                if record.eventRaw == NewsEventKind.read.rawValue {
                    entry["dwell_seconds"] = min(max(record.dwellSeconds ?? 0, 0), 86400)
                    entry["scroll_percent"] = min(max(record.scrollPercent ?? 0, 0), 100)
                    entry["finished"] = record.finished ?? false
                    if let words = record.wordCount { entry["word_count"] = min(max(words, 0), 100000) }
                }
                return entry
            }
            do {
                let accepted = try await client.upload(path: "/v1/news/events", entries: entries)
                var confirmed = 0
                for record in records where accepted.contains(record.id) {
                    context.delete(record)
                    confirmed += 1
                }
                try? context.save()
                // No progress means the server confirmed nothing: stop instead of looping.
                guard confirmed > 0, records.count == Self.batchSize else { return }
            } catch {
                lastError = error.localizedDescription
                return
            }
        }
    }
}
