import Foundation

/// Fetches the newest briefing and keeps the ratings of its items. The briefing itself is not
/// stored on the device (it holds mails and appointments); the server keeps it. Ratings go to
/// the server through the normal feedback upload ("useful", "not_useful").
@MainActor
final class BriefingManager: ObservableObject {
    @Published private(set) var briefing: Briefing?
    @Published var lastError: String?
    /// Archive of the chosen kind (nil = all), loaded on demand.
    @Published private(set) var archive: [Briefing] = []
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
        await refreshPlan()
    }

    /// Takes over which windows of today the server announces, then plans the notifications
    /// anew: a window without a briefing gets none.
    private func refreshPlan() async {
        do {
            let schedule = try await client.fetchBriefingSchedule()
            BriefingPlan.store(
                day: schedule.day, kinds: schedule.windows.filter(\.hasContent).map(\.kind))
            await notifications.reschedule()
        } catch {
            // Offline: the last plan stays, nothing new is announced.
        }
    }

    func loadArchive(kind: String?) async {
        guard client.isRegistered else { return }
        do {
            archive = try await client.fetchBriefingArchive(kind: kind)
            lastError = nil
        } catch {
            lastError = error.localizedDescription
        }
    }

    /// Sends the own time of a window to the server (it composes before it).
    static func pushWindow(_ kind: BriefingKind) async {
        let client = ServerClient()
        guard client.isRegistered else { return }
        let minutes = kind.minutes
        let text = String(format: "%02d:%02d", minutes / 60, minutes % 60)
        try? await client.putBriefingWindow(kind: kind.rawValue, window: text)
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
