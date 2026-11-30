import Foundation
import SwiftData

/// Loads the newsfeed (start page) and reports reactions. Reactions are buffered locally and
/// removed only after the server confirmed their IDs, so nothing is lost while it is offline.
@MainActor
final class FeedManager: ObservableObject {
    @Published private(set) var cards: [FeedCard] = []
    @Published private(set) var unavailable: [String] = []
    @Published private(set) var isLoading = false
    /// False until the first load finished (success or failure): distinguishes "loading"
    /// from "empty".
    @Published private(set) var hasLoaded = false
    @Published var lastError: String?
    /// Own ratings that the server has not shown back yet ("useful" / "not_useful"). They win
    /// over the server value until the server reports the same rating.
    @Published private(set) var ratings: [String: FeedEventKind] = [:]

    private let client = ServerClient()
    private let context: ModelContext
    private var isFlushing = false
    private var reportedSeen = Set<String>()
    private static let batchSize = 200

    init(container: ModelContainer) {
        self.context = container.mainContext
    }

    var isRegistered: Bool { client.isRegistered }

    /// Safe to call often. Earlier reactions are sent first: a dismissed card must not return.
    func refresh() async {
        guard client.isRegistered, !isLoading else {
            hasLoaded = true
            return
        }
        isLoading = true
        defer {
            isLoading = false
            hasLoaded = true
        }
        await flushEvents()
        do {
            let data = try await client.signedRequest(method: "GET", path: "/v1/feed")
            let response = try ServerClient.makeDecoder().decode(FeedResponse.self, from: data)
            cards = response.cards
            settleRatings(response.cards.map { ($0.id, $0.feedback) })
            unavailable = response.unavailable
            lastError = nil
        } catch {
            lastError = error.localizedDescription
        }
    }

    /// The rating to show: an unconfirmed local one first, else what the server holds.
    func rating(for card: FeedCard) -> FeedEventKind? {
        ratings[card.id] ?? FeedEventKind(rating: card.feedback)
    }

    /// Drops local ratings the server now reports (it processes events a moment later).
    private func settleRatings(_ reported: [(String, String?)]) {
        for (id, feedback) in reported where ratings[id] != nil && ratings[id] == FeedEventKind(rating: feedback) {
            ratings[id] = nil
        }
    }

    /// Loads the detail of a card. Throws if the server or the network fails.
    func loadDetail(_ card: FeedCard) async throws -> FeedDetail {
        let data = try await client.signedRequest(method: "GET", path: "/v1/feed/cards/\(card.id)")
        let detail = try ServerClient.makeDecoder().decode(FeedDetail.self, from: data)
        settleRatings([(card.id, detail.feedback)])
        return detail
    }

    // MARK: Reactions

    func markSeen(_ card: FeedCard) {
        guard reportedSeen.insert(card.id).inserted else { return }
        record(card.id, .seen)
    }

    func markOpened(_ card: FeedCard) {
        if let index = cards.firstIndex(where: { $0.id == card.id }) { cards[index].read = true }
        record(card.id, .opened)
    }

    func dismiss(_ card: FeedCard) {
        cards.removeAll { $0.id == card.id }
        record(card.id, .dismissed)
    }

    /// Rating again with the value that is shown does nothing: the server cannot take a rating
    /// back, it only knows the latest one.
    func rate(_ card: FeedCard, _ event: FeedEventKind, current: FeedEventKind? = nil) {
        guard event == .useful || event == .notUseful else { return }
        guard (current ?? rating(for: card)) != event else { return }
        ratings[card.id] = event
        record(card.id, event)
    }

    private func record(_ cardID: String, _ event: FeedEventKind) {
        context.insert(FeedEventRecord(cardID: cardID, event: event))
        try? context.save()
        Task { await flushEvents() }
    }

    /// Uploads buffered reactions in batches. Stops at the first failure; the rest stays.
    func flushEvents() async {
        guard client.isRegistered, !isFlushing else { return }
        isFlushing = true
        defer { isFlushing = false }
        let pending = UploadStatus.pending.rawValue
        while true {
            var descriptor = FetchDescriptor<FeedEventRecord>(
                predicate: #Predicate { $0.statusRaw == pending },
                sortBy: [SortDescriptor(\.createdAt)])
            descriptor.fetchLimit = Self.batchSize
            guard let records = try? context.fetch(descriptor), !records.isEmpty else { return }
            let entries: [[String: Any]] = records.map { record in
                [
                    "id": record.id.uuidString.lowercased(),
                    "card_id": record.cardID,
                    "event": record.eventRaw,
                    "event_date": UploadDate.string(record.eventDate),
                ]
            }
            do {
                let accepted = try await client.upload(path: "/v1/feed/events", entries: entries)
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
