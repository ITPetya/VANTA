import Foundation
import SwiftData
import UserNotifications

/// Local notifications only (no Apple Push). Schedules briefings ahead of
/// time, records feedback (delivered, opened, dismissed) into SwiftData.
/// No network access.
@MainActor
final class NotificationManager: NSObject, ObservableObject, UNUserNotificationCenterDelegate {
    static let categoryID = "vanta.briefing"
    private static let idPrefix = "briefing"
    private static let insightPrefix = "insight"
    /// iOS keeps at most 64 pending requests; 3 slots x 7 days = 21.
    private static let daysAhead = 7

    private let center = UNUserNotificationCenter.current()
    private let context: ModelContext

    @Published var authorization: UNAuthorizationStatus = .notDetermined
    @Published var lastError: String?
    /// Called after a new feedback entry was stored (triggers the upload).
    var onNewFeedback: (() async -> Void)?

    init(container: ModelContainer) {
        self.context = container.mainContext
        super.init()
        center.delegate = self
        let category = UNNotificationCategory(
            identifier: Self.categoryID,
            actions: [],
            intentIdentifiers: [],
            options: [.customDismissAction]
        )
        center.setNotificationCategories([category])
    }

    // MARK: Authorization

    func refreshAuthorization() async {
        authorization = await center.notificationSettings().authorizationStatus
    }

    func requestAuthorization() async {
        do {
            _ = try await center.requestAuthorization(options: [.alert, .sound])
        } catch {
            lastError = error.localizedDescription
        }
        await refreshAuthorization()
        await reschedule()
    }

    // MARK: Scheduling

    /// Replaces all pending briefings. Content is fixed when scheduling, so
    /// this runs at launch, on foreground and after settings changes.
    func reschedule(now: Date = Date()) async {
        await refreshAuthorization()
        let defaults = UserDefaults.standard
        let pending = await center.pendingNotificationRequests()
        center.removePendingNotificationRequests(
            withIdentifiers: pending.map(\.identifier).filter { $0.hasPrefix(Self.idPrefix) })
        let enabled = defaults.object(forKey: SettingsKey.notificationsEnabled) as? Bool ?? true
        guard enabled, authorization == .authorized || authorization == .provisional else { return }

        // The morning briefing is always made. Break and evening briefings only exist when
        // there is something new, so they are planned for the days the server announced
        // ("has_content" at the last fetch, see BriefingPlan), never as a placeholder.
        let slots: [(BriefingKind, Int)] = BriefingKind.allCases
            .filter(\.isEnabled)
            .map { ($0, $0.minutes) }
        let quiet = QuietHours(
            startMinutes: Self.minutes(SettingsKey.quietStartMinutes, SettingsDefault.quietStartMinutes),
            endMinutes: Self.minutes(SettingsKey.quietEndMinutes, SettingsDefault.quietEndMinutes)
        )
        let calendar = Calendar.current
        let idFormat = DateFormatter()
        idFormat.dateFormat = "yyyyMMddHHmm"
        idFormat.locale = Locale(identifier: "en_US_POSIX")

        for day in 0..<Self.daysAhead {
            guard let dayDate = calendar.date(byAdding: .day, value: day, to: now) else { continue }
            for (kind, minutes) in slots where !quiet.contains(minutes: minutes) {
                if kind != .morning && !BriefingPlan.announces(kind, on: dayDate, calendar: calendar) {
                    continue
                }
                var parts = calendar.dateComponents([.year, .month, .day], from: dayDate)
                parts.hour = minutes / 60
                parts.minute = minutes % 60
                guard let fire = calendar.date(from: parts), fire > now else { continue }
                let content = UNMutableNotificationContent()
                // Neutral on the lock screen: the details stay in the app.
                content.title = "VANTA"
                content.body = kind.notificationText
                content.sound = .default
                content.categoryIdentifier = Self.categoryID
                content.userInfo = [NotificationTarget.userInfoKey: NotificationTarget.screen(.briefing).userInfoValue]
                let id = "\(Self.idPrefix)-\(kind.rawValue)-\(idFormat.string(from: fire))"
                let trigger = UNCalendarNotificationTrigger(dateMatching: parts, repeats: false)
                do {
                    try await center.add(UNNotificationRequest(identifier: id, content: content, trigger: trigger))
                } catch {
                    lastError = error.localizedDescription
                }
            }
        }
    }

    private static func minutes(_ key: String, _ fallback: Int) -> Int {
        UserDefaults.standard.object(forKey: key) as? Int ?? fallback
    }

    /// Test content. Health values are no longer buffered locally (HealthKit is
    /// the buffer), so the test briefing carries no personal values.
    /// Neutral text only: details stay in the app. One notification per fetch;
    /// the ID of the newest insight makes a repeat for the same insight replace
    /// the earlier one. Returns false if nothing was posted (will be retried).
    func postInsightNotification(newestID: UUID, count: Int, now: Date = Date()) async -> Bool {
        await refreshAuthorization()
        guard authorization == .authorized || authorization == .provisional else { return false }
        let minutes = Calendar.current.component(.hour, from: now) * 60
            + Calendar.current.component(.minute, from: now)
        let quiet = QuietHours(
            startMinutes: Self.minutes(SettingsKey.quietStartMinutes, SettingsDefault.quietStartMinutes),
            endMinutes: Self.minutes(SettingsKey.quietEndMinutes, SettingsDefault.quietEndMinutes)
        )
        guard !quiet.contains(minutes: minutes) else { return false }
        let content = UNMutableNotificationContent()
        content.title = "VANTA"
        content.body = count == 1 ? "Neue Erkenntnis in VANTA" : "Neue Erkenntnisse in VANTA"
        content.sound = .default
        content.categoryIdentifier = Self.categoryID
        content.userInfo = [NotificationTarget.userInfoKey: NotificationTarget.screen(.insights).userInfoValue]
        let id = "\(Self.insightPrefix)-\(newestID.uuidString.lowercased())"
        do {
            try await center.add(UNNotificationRequest(identifier: id, content: content, trigger: nil))
            return true
        } catch {
            lastError = error.localizedDescription
            return false
        }
    }

    /// Neutral text only (no sender, no subject). The ID of the mail makes a repeat replace the
    /// earlier notice. Returns false if nothing was posted (quiet hours, no permission): the
    /// alert then stays open on the server and is tried again at the next fetch.
    func postImportantMailNotification(mailID: UUID, now: Date = Date()) async -> Bool {
        await refreshAuthorization()
        guard authorization == .authorized || authorization == .provisional else { return false }
        let minutes = Calendar.current.component(.hour, from: now) * 60
            + Calendar.current.component(.minute, from: now)
        let quiet = QuietHours(
            startMinutes: Self.minutes(SettingsKey.quietStartMinutes, SettingsDefault.quietStartMinutes),
            endMinutes: Self.minutes(SettingsKey.quietEndMinutes, SettingsDefault.quietEndMinutes)
        )
        guard !quiet.contains(minutes: minutes) else { return false }
        let content = UNMutableNotificationContent()
        content.title = "VANTA"
        content.body = "Neue wichtige Mail"
        content.sound = .default
        content.categoryIdentifier = Self.categoryID
        content.userInfo = [
            NotificationTarget.userInfoKey: NotificationTarget.mail(mailID.uuidString.lowercased()).userInfoValue
        ]
        let id = "important-\(mailID.uuidString.lowercased())"
        do {
            try await center.add(UNNotificationRequest(identifier: id, content: content, trigger: nil))
            return true
        } catch {
            lastError = error.localizedDescription
            return false
        }
    }

    // MARK: Feedback

    /// Rating of a briefing item; `id` is the item ID of the briefing.
    func recordFeedback(_ event: FeedbackEvent, id: String, date: Date = Date()) {
        record(event, id: id, date: date)
    }

    /// Stores one event unless it was already recorded (idempotent).
    private func record(_ event: FeedbackEvent, id: String, date: Date, secondsToOpen: Double? = nil) {
        let raw = event.rawValue
        let descriptor = FetchDescriptor<FeedbackRecord>(
            predicate: #Predicate { $0.notificationID == id && $0.eventRaw == raw }
        )
        if let existing = try? context.fetchCount(descriptor), existing > 0 { return }
        context.insert(FeedbackRecord(notificationID: id, event: event, eventDate: date, secondsToOpen: secondsToOpen))
        do {
            try context.save()
        } catch {
            lastError = "Feedback konnte nicht gespeichert werden: \(error.localizedDescription)"
            return
        }
        Task { await onNewFeedback?() }
    }

    /// Notifications delivered while the app was not running are only known
    /// afterwards; pick them up from the notification center at launch.
    func recordDeliveredFromCenter() async {
        for note in await center.deliveredNotifications()
        where note.request.identifier.hasPrefix(Self.idPrefix)
            || note.request.identifier.hasPrefix(Self.insightPrefix) {
            record(.delivered, id: note.request.identifier, date: note.date)
        }
    }

    // The completion-handler variants are used on purpose: iOS waits for the handler before it
    // finishes bringing the app to the front. The async variants kept the app on a black
    // screen when it was started by tapping a notification. The handler is called at once,
    // the work (feedback, navigation) follows on the main actor.

    nonisolated func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        willPresent notification: UNNotification,
        withCompletionHandler completionHandler: @escaping (UNNotificationPresentationOptions) -> Void
    ) {
        let id = notification.request.identifier
        let date = notification.date
        completionHandler([.banner, .sound])
        Task { @MainActor in self.record(.delivered, id: id, date: date) }
    }

    nonisolated func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        didReceive response: UNNotificationResponse,
        withCompletionHandler completionHandler: @escaping () -> Void
    ) {
        let request = response.notification.request
        let id = request.identifier
        let delivered = response.notification.date
        let action = response.actionIdentifier
        let target = NotificationTarget(userInfo: request.content.userInfo, identifier: id)
        let now = Date()
        completionHandler()
        Task { @MainActor in
            // Ensure a delivery entry exists even if the app was not running.
            self.record(.delivered, id: id, date: delivered)
            switch action {
            case UNNotificationDefaultActionIdentifier:
                self.record(.opened, id: id, date: now, secondsToOpen: max(0, now.timeIntervalSince(delivered)))
                AppNavigator.shared.open(target)
            case UNNotificationDismissActionIdentifier:
                self.record(.dismissed, id: id, date: now)
            default:
                break
            }
        }
    }
}
