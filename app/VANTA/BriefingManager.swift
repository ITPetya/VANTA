import Foundation

/// Fetches the newest briefing and keeps the ratings of its items. The briefing itself is not
/// stored on the device (it holds mails and appointments); the server keeps it. Ratings go to
/// the server through the normal feedback upload ("useful", "not_useful").
@MainActor
final class BriefingManager: ObservableObject {
    @Published private(set) var briefing: Briefing?
    @Published var lastError: String?
    @Published private(set) var ratings: [String: String] =
        (UserDefaults.standard.dictionary(forKey: SettingsKey.briefingRatings) as? [String: String]) ?? [:]

    private let client = ServerClient()
    private let notifications: NotificationManager
    private var isFetching = false
    private static let ratingsCap = 500

    init(notifications: NotificationManager) {
        self.notifications = notifications
    }

    /// Safe to call often (opening, foreground, background refresh).
    func refresh() async {
        guard client.isRegistered, !isFetching else { return }
        isFetching = true
        defer { isFetching = false }
        do {
            briefing = try await client.fetchBriefing()
            lastError = nil
        } catch {
            lastError = error.localizedDescription
        }
    }

    var hasBriefingForToday: Bool { briefing?.isFor(Date()) ?? false }

    /// The briefing is the start page in the morning: from the briefing time until noon, once
    /// per day, and only if today's briefing is there.
    func shouldOpenAtStart(now: Date = Date()) -> Bool {
        guard hasBriefingForToday else { return false }
        let defaults = UserDefaults.standard
        let calendar = Calendar.current
        let minutes = calendar.component(.hour, from: now) * 60 + calendar.component(.minute, from: now)
        let start = defaults.object(forKey: SettingsKey.morningMinutes) as? Int ?? SettingsDefault.morningMinutes
        guard minutes >= start - 30, minutes < 12 * 60 else { return false }
        return defaults.string(forKey: SettingsKey.lastBriefingShownDay) != BriefingDay.string(now)
    }

    func markShownAtStart(now: Date = Date()) {
        UserDefaults.standard.set(BriefingDay.string(now), forKey: SettingsKey.lastBriefingShownDay)
    }

    // MARK: Feedback per item

    func rating(of item: BriefingItem) -> FeedbackEvent? {
        ratings[item.id].flatMap { FeedbackEvent(rawValue: $0) }
    }

    /// Rating again with the same value takes it back locally (the server keeps what it got).
    func rate(_ item: BriefingItem, _ event: FeedbackEvent) {
        guard event == .useful || event == .notUseful else { return }
        if ratings[item.id] == event.rawValue {
            ratings[item.id] = nil
        } else {
            ratings[item.id] = event.rawValue
            notifications.recordFeedback(event, id: item.id)
        }
        // Only item IDs are kept, never texts; bounded.
        if ratings.count > Self.ratingsCap {
            ratings = Dictionary(uniqueKeysWithValues: Array(ratings.prefix(Self.ratingsCap)))
        }
        UserDefaults.standard.set(ratings, forKey: SettingsKey.briefingRatings)
    }
}
