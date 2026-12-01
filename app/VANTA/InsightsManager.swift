import BackgroundTasks
import Foundation
import UIKit

/// Fetches insights from the server, keeps them for display and announces new
/// ones with a neutral local notification. No Apple Push: this only runs when the
/// app is open or iOS wakes it for an app refresh (iOS decides when and how often).
@MainActor
final class InsightsManager: ObservableObject {
    static let refreshTaskID = "vanta.insights.refresh"
    /// Older findings are shown but not announced (e.g. after a long pause).
    private static let notifyMaxAge: TimeInterval = 7 * 24 * 3600
    private static let notifiedCap = 500

    @Published var insights: [Insight] = []
    @Published var lastError: String?
    @Published var lastFetch: Date? = UserDefaults.standard.object(forKey: SettingsKey.lastInsightFetch) as? Date

    private let client = ServerClient()
    private let notifications: NotificationManager
    private var isFetching = false

    init(notifications: NotificationManager) {
        self.notifications = notifications
    }

    var newCount: Int { insights.filter(\.isNew).count }

    // MARK: Fetch

    /// Safe to call often. `announce` is false while the app is in the foreground:
    /// the list is visible then, but the IDs still count as announced.
    func refresh() async {
        guard client.isRegistered, !isFetching else { return }
        isFetching = true
        defer { isFetching = false }
        do {
            let fetched = try await client.fetchInsights()
            insights = fetched
            lastError = nil
            lastFetch = Date()
            UserDefaults.standard.set(lastFetch, forKey: SettingsKey.lastInsightFetch)
            await announceNew(fetched)
            // Important list: alerts of mails of "report at once" entries (docs/WICHTIG.md).
            await ImportantAlertNotifier.announce(client: client, notifications: notifications)
        } catch {
            lastError = error.localizedDescription
        }
    }

    // MARK: Notification

    private func announceNew(_ fetched: [Insight]) async {
        let defaults = UserDefaults.standard
        let minSeverity = defaults.object(forKey: SettingsKey.insightMinSeverity) as? Int
            ?? SettingsDefault.insightMinSeverity
        var notified = Set(defaults.stringArray(forKey: SettingsKey.notifiedInsightIDs) ?? [])
        let cutoff = Date().addingTimeInterval(-Self.notifyMaxAge)
        let candidates = fetched.filter {
            $0.isNew && $0.severity >= minSeverity && $0.createdAt >= cutoff
                && !notified.contains($0.id.uuidString)
        }
        guard !candidates.isEmpty, minSeverity <= 3 else { return }

        if UIApplication.shared.applicationState == .active {
            // The user is looking at the list; no notification needed.
            notified.formUnion(candidates.map { $0.id.uuidString })
        } else if await notifications.postInsightNotification(
            newestID: candidates[0].id, count: candidates.count)
        {
            notified.formUnion(candidates.map { $0.id.uuidString })
        } else {
            // Quiet hours or no permission: try again at the next run.
            return
        }
        // Keep the list bounded; only IDs still on the server matter.
        let stillListed = Set(fetched.map { $0.id.uuidString })
        var kept = notified.intersection(stillListed)
        if kept.count > Self.notifiedCap { kept = Set(kept.prefix(Self.notifiedCap)) }
        defaults.set(Array(kept), forKey: SettingsKey.notifiedInsightIDs)
    }

    // MARK: Seen

    /// Marks locally at once, then tells the server. If that fails the entry
    /// shows as new again at the next fetch (nothing is lost).
    func markSeen(_ ids: [UUID]) async {
        let unseen = insights.filter { ids.contains($0.id) && $0.isNew }.map(\.id)
        guard !unseen.isEmpty else { return }
        for index in insights.indices where unseen.contains(insights[index].id) {
            insights[index].status = "seen"
        }
        do {
            _ = try await client.markInsightsSeen(unseen)
        } catch {
            lastError = error.localizedDescription
        }
    }

    // MARK: Background refresh

    /// Must be called before the app finishes launching (App init).
    static func registerBackgroundTask(
        manager: InsightsManager, uploader: UploadManager, calendar: CalendarManager,
        briefing: BriefingManager
    ) {
        BGTaskScheduler.shared.register(forTaskWithIdentifier: refreshTaskID, using: nil) { task in
            guard let task = task as? BGAppRefreshTask else { return }
            let work = Task { @MainActor in
                scheduleRefresh()
                await manager.refresh()
                // The briefing is composed on the server before the morning window.
                await briefing.refresh()
                // HealthKit data is unreadable while the device is locked; the
                // server fetch above works either way.
                if UIApplication.shared.isProtectedDataAvailable {
                    await uploader.sync()
                }
                // EventKit works with a locked device, too.
                await calendar.sync()
                task.setTaskCompleted(success: manager.lastError == nil)
            }
            task.expirationHandler = {
                work.cancel()
                task.setTaskCompleted(success: false)
            }
        }
    }

    /// iOS decides when this actually runs; the date is only the earliest time.
    static func scheduleRefresh() {
        let request = BGAppRefreshTaskRequest(identifier: refreshTaskID)
        request.earliestBeginDate = Date(timeIntervalSinceNow: 30 * 60)
        try? BGTaskScheduler.shared.submit(request)
    }
}
