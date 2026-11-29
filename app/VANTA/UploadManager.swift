import Foundation
import SwiftData

/// Moves data to the server. Nothing is deleted or advanced before the server
/// confirmed it:
/// - Health values: batch read from HealthKit from the stored anchor, upload,
///   anchor moves only after confirmation. HealthKit is the buffer; if the
///   server is unreachable nothing is read and nothing is lost.
/// - Feedback: lives only in the app, so it is buffered in SwiftData and marked
///   uploaded only for the IDs the server confirmed.
@MainActor
final class UploadManager: ObservableObject {
    private let health: HealthKitManager
    private let context: ModelContext
    private let client = ServerClient()
    /// One-time import of the history as daily values (runs after the normal uploads).
    let history = HealthHistoryImporter()

    @Published var isRegistered: Bool
    @Published var isSyncing = false
    @Published var lastError: String?
    @Published var serverStatus: AppStatus?
    /// True if the last server contact failed.
    @Published var serverUnreachable = false
    @Published var lastUpload: Date? = UserDefaults.standard.object(forKey: "lastSuccessfulUpload") as? Date
    @Published var pendingFeedback = 0
    @Published var pendingHealthEstimate = 0
    @Published var pendingDeletions = 0
    @Published var nextRetry: Date?

    private var failures = 0
    private var rerunRequested = false
    private var retryTask: Task<Void, Never>?

    init(health: HealthKitManager, container: ModelContainer) {
        self.health = health
        self.context = container.mainContext
        self.isRegistered = client.isRegistered
        health.onNewData = { [weak self] in await self?.sync() }
    }

    // MARK: Registration

    func register(code: String, name: String) async -> Bool {
        do {
            try await client.register(code: code, name: name)
            isRegistered = true
            lastError = nil
            await sync()
            return true
        } catch {
            lastError = error.localizedDescription
            return false
        }
    }

    func unregister() {
        client.forgetRegistration()
        isRegistered = false
        serverStatus = nil
        retryTask?.cancel()
        nextRetry = nil
    }

    // MARK: Sync

    /// Wait before the next attempt: 15 s, doubling, at most 15 minutes.
    static func backoff(failures: Int) -> TimeInterval {
        min(15 * pow(2, Double(max(0, failures - 1))), 15 * 60)
    }

    /// Uploads everything that is waiting. Safe to call at any time and often:
    /// parallel calls are merged into one more run.
    func sync() async {
        guard isRegistered else { return }
        if isSyncing { rerunRequested = true; return }
        isSyncing = true
        defer { isSyncing = false }
        var ok = true
        repeat {
            rerunRequested = false
            ok = await syncOnce()
        } while rerunRequested && ok
        if ok {
            failures = 0
            nextRetry = nil
            retryTask?.cancel()
        } else {
            failures += 1
            scheduleRetry()
        }
        await refreshStatus()
    }

    private func scheduleRetry() {
        retryTask?.cancel()
        let delay = Self.backoff(failures: failures)
        nextRetry = Date().addingTimeInterval(delay)
        retryTask = Task { [weak self] in
            try? await Task.sleep(for: .seconds(delay))
            guard !Task.isCancelled else { return }
            await self?.sync()
        }
    }

    /// Returns false if the server could not be reached or rejected something,
    /// so a retry with backoff is needed.
    private func syncOnce() async -> Bool {
        do {
            for metric in HealthMetric.allCases {
                try await uploadHealth(metric)
            }
            try await uploadFeedback()
            // Last, so current values and feedback are never held back by the long import.
            try await importHistory()
            lastError = nil
            serverUnreachable = false
            return true
        } catch {
            lastError = error.localizedDescription
            if case ServerError.unreachable = error { serverUnreachable = true }
            return false
        }
    }

    /// Runs the history import step by step in the rhythm of the upload. Only once
    /// (until restarted manually) and only with HealthKit access.
    private func importHistory() async throws {
        guard !history.isFinished, !health.needsAuthorization, health.isAvailable else { return }
        try await history.run { entries in
            let accepted = try await self.client.upload(path: "/v1/health/daily", entries: entries)
            self.markUploaded()
            return accepted
        }
    }

    /// Manual restart of the history import.
    func restartHistoryImport() async {
        history.restart()
        await sync()
    }

    private func uploadHealth(_ metric: HealthMetric) async throws {
        while true {
            // Nothing is read while the server cannot be reached: a failed upload
            // throws before the anchor moves, the data stays in HealthKit.
            guard let batch = await health.readBatch(metric) else { return }
            if !batch.entries.isEmpty {
                let sent = Set(batch.entries.map(\.id))
                let accepted = try await client.upload(
                    path: "/v1/health/samples", entries: batch.entries.map(\.json))
                // Anything not confirmed keeps the anchor where it is.
                guard sent.isSubset(of: accepted) else { throw ServerError.badResponse }
                markUploaded()
            }
            recordDeletions(batch.deletedIDs, metric: metric)
            health.commit(batch, for: metric)
            if batch.rawCount < HealthKitManager.batchSize { return }
            await Task.yield()
        }
    }

    /// The server has no endpoint for deletions yet (open point in the issue).
    /// They are stored locally so the anchor can move without losing them.
    private func recordDeletions(_ ids: [UUID], metric: HealthMetric) {
        guard !ids.isEmpty else { return }
        for id in ids {
            let uuid = id.uuidString
            let existing = (try? context.fetchCount(FetchDescriptor<DeletedSampleRecord>(
                predicate: #Predicate { $0.healthKitUUID == uuid }))) ?? 0
            if existing == 0 { context.insert(DeletedSampleRecord(healthKitUUID: uuid, metric: metric)) }
        }
        try? context.save()
    }

    private func uploadFeedback() async throws {
        let pending = UploadStatus.pending.rawValue
        while true {
            var descriptor = FetchDescriptor<FeedbackRecord>(
                predicate: #Predicate { $0.statusRaw == pending },
                sortBy: [SortDescriptor(\.createdAt)])
            descriptor.fetchLimit = HealthKitManager.batchSize
            guard let records = try? context.fetch(descriptor), !records.isEmpty else { return }
            let entries: [[String: Any]] = records.map { record in
                var entry: [String: Any] = [
                    "id": record.id.uuidString.lowercased(),
                    "notification_id": String(record.notificationID.prefix(100)),
                    "event": record.eventRaw,
                    "event_date": UploadDate.string(record.eventDate),
                ]
                if record.eventRaw == FeedbackEvent.opened.rawValue, let seconds = record.secondsToOpen {
                    entry["seconds_to_open"] = seconds
                }
                return entry
            }
            let accepted = try await client.upload(path: "/v1/feedback", entries: entries)
            var confirmed = 0
            for record in records where accepted.contains(record.id) {
                record.statusRaw = UploadStatus.uploaded.rawValue
                confirmed += 1
            }
            try? context.save()
            markUploaded()
            // No progress means the server confirmed nothing: stop instead of looping.
            guard confirmed > 0 else { throw ServerError.badResponse }
            if records.count < HealthKitManager.batchSize { return }
        }
    }

    private func markUploaded() {
        let now = Date()
        lastUpload = now
        UserDefaults.standard.set(now, forKey: "lastSuccessfulUpload")
    }

    // MARK: Status

    func refreshStatus() async {
        refreshLocalCounts()
        guard isRegistered else { return }
        do {
            serverStatus = try await client.fetchStatus()
            serverUnreachable = false
        } catch {
            if case ServerError.unreachable = error { serverUnreachable = true }
            lastError = error.localizedDescription
        }
        pendingHealthEstimate = await health.pendingEstimate()
    }

    func refreshLocalCounts() {
        let pending = UploadStatus.pending.rawValue
        pendingFeedback = (try? context.fetchCount(
            FetchDescriptor<FeedbackRecord>(predicate: #Predicate { $0.statusRaw == pending }))) ?? 0
        pendingDeletions = (try? context.fetchCount(FetchDescriptor<DeletedSampleRecord>())) ?? 0
    }
}
