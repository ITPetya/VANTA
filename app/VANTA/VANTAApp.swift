import SwiftData
import SwiftUI

@main
struct VANTAApp: App {
    private let container: ModelContainer
    @StateObject private var health: HealthKitManager
    @StateObject private var notifications: NotificationManager
    @StateObject private var uploader: UploadManager
    @StateObject private var insights: InsightsManager
    @StateObject private var news: NewsManager
    @StateObject private var calendar: CalendarManager
    @StateObject private var briefing: BriefingManager
    @StateObject private var feed: FeedManager
    @StateObject private var mailSort = MailSortManager()
    @Environment(\.scenePhase) private var scenePhase

    init() {
        // Failing to open the local buffer must not be silent: data would be lost.
        let container: ModelContainer
        do {
            container = try ModelContainer(
                for: FeedbackRecord.self, DeletedSampleRecord.self, NewsEventRecord.self,
                FeedEventRecord.self)
        } catch {
            fatalError("Local buffer could not be opened: \(error)")
        }
        self.container = container
        let manager = HealthKitManager()
        _health = StateObject(wrappedValue: manager)
        let upload = UploadManager(health: manager, container: container)
        _uploader = StateObject(wrappedValue: upload)
        // The delegate must be set at every launch to receive feedback.
        let notificationManager = NotificationManager(container: container)
        notificationManager.onNewFeedback = { [weak upload] in await upload?.sync() }
        _notifications = StateObject(wrappedValue: notificationManager)
        let insightsManager = InsightsManager(notifications: notificationManager)
        let briefingManager = BriefingManager(notifications: notificationManager)
        _briefing = StateObject(wrappedValue: briefingManager)
        _insights = StateObject(wrappedValue: insightsManager)
        _news = StateObject(wrappedValue: NewsManager(container: container))
        _feed = StateObject(wrappedValue: FeedManager(container: container))
        // BGTaskScheduler handlers must be registered before launch finishes.
        let calendarManager = CalendarManager()
        _calendar = StateObject(wrappedValue: calendarManager)
        InsightsManager.registerBackgroundTask(
            manager: insightsManager, uploader: upload, calendar: calendarManager,
            briefing: briefingManager)
        // Observers must be registered at every launch, also background launches,
        // but only once HealthKit access was decided. Otherwise every query fails
        // with "Authorization not determined".
        Task { @MainActor in
            await manager.refreshAuthorizationState()
            if !manager.needsAuthorization { manager.startObserving() }
        }
    }

    var body: some Scene {
        WindowGroup {
            RootView(
                health: health, notifications: notifications, uploader: uploader, insights: insights,
                news: news, calendar: calendar, briefing: briefing, feed: feed, mailSort: mailSort)
                .task {
                    await health.refreshAuthorizationState()
                    await notifications.refreshAuthorization()
                    await notifications.recordDeliveredFromCenter()
                    await health.refreshDisplay()
                    await uploader.sync()
                    await notifications.reschedule()
                    await AppSignature.scheduleReminder()
                    await insights.refresh()
                    await briefing.refresh()
                    await feed.refresh()
                    await mailSort.refreshQuestions()
                    await news.flushEvents()
                    await calendar.requestAccessIfUndecided()
                    await calendar.sync()
                }
                .onChange(of: scenePhase) { _, phase in
                    if phase == .background { InsightsManager.scheduleRefresh() }
                    guard phase == .active else { return }
                    Task {
                        await notifications.recordDeliveredFromCenter()
                        await notifications.reschedule()
                        // Without background delivery (free account) values are
                        // uploaded when the app comes to the foreground.
                        await health.refreshDisplay()
                        await uploader.sync()
                        await insights.refresh()
                        await briefing.refresh()
                        await feed.refresh()
                        await mailSort.refreshQuestions()
                    await mailSort.refreshQuestions()
                        await news.flushEvents()
                        await calendar.sync()
                    }
                }
        }
        .modelContainer(container)
    }
}
