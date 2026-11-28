import Foundation
import HealthKit

/// One read step from HealthKit: samples after the stored anchor.
struct HealthBatch {
    let entries: [HealthEntry]
    let deletedIDs: [UUID]
    let newAnchor: HKQueryAnchor?
    /// Number of samples HealthKit returned (including skipped invalid ones).
    let rawCount: Int
}

/// Reads HealthKit (read-only). HealthKit is the buffer: values are read in
/// batches from the stored anchor at the pace of the upload, and the anchor is
/// only advanced after the server confirmed the batch (see UploadManager).
@MainActor
final class HealthKitManager: ObservableObject {
    static let lastDeliveryKey = "healthLastBackgroundDelivery"
    /// Samples per batch (also the server maximum per request).
    static let batchSize = 500
    /// How far back the very first upload reaches. Older history is not needed.
    static let initialImportDays = 14

    private let store = HKHealthStore()
    private var observersStarted = false
    /// Called when HealthKit reports new data (background delivery or observer).
    var onNewData: (() async -> Void)?

    @Published var isAvailable = HKHealthStore.isHealthDataAvailable()
    /// True while iOS has not yet asked the user for the read permission.
    @Published var needsAuthorization = false
    @Published var lastDelivery: Date? = UserDefaults.standard.object(forKey: HealthKitManager.lastDeliveryKey) as? Date
    @Published var lastError: String?
    @Published var backgroundDeliveryNote: String?
    /// Latest value per type, only for display (read from HealthKit, not stored).
    @Published var latest: [HealthMetric: (value: Double, date: Date)] = [:]
    /// Steps of the current day, summed by HealthKit itself (no double counting).
    @Published var stepsToday: Double?

    // MARK: Types

    private func sampleType(for metric: HealthMetric) -> HKSampleType {
        switch metric {
        case .sleep: HKCategoryType(.sleepAnalysis)
        case .heartRate: HKQuantityType(.heartRate)
        case .hrv: HKQuantityType(.heartRateVariabilitySDNN)
        case .restingHeartRate: HKQuantityType(.restingHeartRate)
        case .bodyMass: HKQuantityType(.bodyMass)
        case .steps: HKQuantityType(.stepCount)
        }
    }

    private var readTypes: Set<HKObjectType> {
        Set(HealthMetric.allCases.map { sampleType(for: $0) })
    }

    // MARK: Authorization

    func refreshAuthorizationState() async {
        guard isAvailable else { return }
        do {
            let status = try await store.statusForAuthorizationRequest(toShare: [], read: readTypes)
            needsAuthorization = (status == .shouldRequest)
        } catch {
            lastError = error.localizedDescription
        }
    }

    func requestAuthorizationAndStart() async {
        guard isAvailable else { return }
        do {
            try await store.requestAuthorization(toShare: [], read: readTypes)
            await refreshAuthorizationState()
            startObserving()
            await onNewData?()
        } catch {
            lastError = error.localizedDescription
        }
    }

    // MARK: Observing

    /// Registers observer queries and background delivery. Must be called on
    /// every launch, including background launches by HealthKit.
    func startObserving() {
        guard isAvailable, !observersStarted else { return }
        observersStarted = true
        lastError = nil
        for metric in HealthMetric.allCases {
            let type = sampleType(for: metric)
            let query = HKObserverQuery(sampleType: type, predicate: nil) { [weak self] _, completion, error in
                guard let self else { completion(); return }
                if let error {
                    Task { @MainActor in self.lastError = error.localizedDescription }
                    completion()
                    return
                }
                Task { @MainActor in
                    self.markDelivery()
                    // The completion handler tells iOS we are done, so it is
                    // called only after the upload attempt.
                    await self.onNewData?()
                    completion()
                }
            }
            store.execute(query)
            store.enableBackgroundDelivery(for: type, frequency: .immediate) { [weak self] _, error in
                if error != nil {
                    Task { @MainActor in
                        self?.backgroundDeliveryNote =
                            "Hintergrundzustellung nicht verfügbar. Werte werden hochgeladen, wenn die App geöffnet ist."
                    }
                }
            }
        }
    }

    private func markDelivery() {
        let now = Date()
        lastDelivery = now
        UserDefaults.standard.set(now, forKey: Self.lastDeliveryKey)
    }

    // MARK: Anchor

    // New key prefix: anchors of the old local buffer pointed past samples that
    // were never uploaded. Re-reading is harmless because upload IDs are stable.
    private func anchorKey(_ metric: HealthMetric) -> String { "healthUploadAnchor.\(metric.rawValue)" }

    private func loadAnchor(_ metric: HealthMetric) -> HKQueryAnchor? {
        guard let data = UserDefaults.standard.data(forKey: anchorKey(metric)) else { return nil }
        return try? NSKeyedUnarchiver.unarchivedObject(ofClass: HKQueryAnchor.self, from: data)
    }

    /// Advances the read position. Call only after the server confirmed the batch.
    func commitAnchor(_ anchor: HKQueryAnchor?, for metric: HealthMetric) {
        guard let anchor,
              let data = try? NSKeyedArchiver.archivedData(withRootObject: anchor, requiringSecureCoding: true)
        else { return }
        UserDefaults.standard.set(data, forKey: anchorKey(metric))
    }

    // MARK: Reading

    /// Reads the next batch after the stored anchor. Returns nil if HealthKit
    /// failed (no permission, device locked); the anchor stays where it is.
    func readBatch(_ metric: HealthMetric, limit: Int = HealthKitManager.batchSize) async -> HealthBatch? {
        guard isAvailable, !needsAuthorization else { return nil }
        let type = sampleType(for: metric)
        let anchor = loadAnchor(metric)
        let predicate = HKQuery.predicateForSamples(
            withStart: Calendar.current.date(byAdding: .day, value: -Self.initialImportDays, to: Date()),
            end: nil)
        let result: ([HKSample], [HKDeletedObject], HKQueryAnchor?)? = await withCheckedContinuation { continuation in
            let query = HKAnchoredObjectQuery(type: type, predicate: predicate, anchor: anchor, limit: limit) {
                _, added, deleted, newAnchor, error in
                continuation.resume(returning: error == nil ? (added ?? [], deleted ?? [], newAnchor) : nil)
            }
            store.execute(query)
        }
        guard let (samples, deleted, newAnchor) = result else { return nil }
        var entries: [HealthEntry] = []
        for sample in samples {
            let value: Double
            switch sample {
            case let quantity as HKQuantitySample: value = Self.value(of: quantity, metric: metric)
            case let category as HKCategorySample: value = Double(category.value)
            default: continue
            }
            let entry = HealthEntry(
                id: sample.uuid, metric: metric, value: value, start: sample.startDate, end: sample.endDate)
            if entry.isValid { entries.append(entry) }
        }
        return HealthBatch(
            entries: entries, deletedIDs: deleted.map(\.uuid), newAnchor: newAnchor, rawCount: samples.count)
    }

    /// Roughly how many samples are still waiting for upload (capped, only for display).
    func pendingEstimate(cap: Int = 1000) async -> Int {
        guard isAvailable, !needsAuthorization else { return 0 }
        var total = 0
        for metric in HealthMetric.allCases {
            total += await readBatch(metric, limit: cap)?.rawCount ?? 0
        }
        return total
    }

    // MARK: Display

    func refreshDisplay() async {
        guard isAvailable, !needsAuthorization else { return }
        var result: [HealthMetric: (value: Double, date: Date)] = [:]
        for metric in HealthMetric.allCases {
            if let sample = await latestSample(metric) { result[metric] = sample }
        }
        latest = result
        await refreshStepsToday()
    }

    private func latestSample(_ metric: HealthMetric) async -> (value: Double, date: Date)? {
        let sort = NSSortDescriptor(key: HKSampleSortIdentifierEndDate, ascending: false)
        let sample: HKSample? = await withCheckedContinuation { continuation in
            let query = HKSampleQuery(sampleType: sampleType(for: metric), predicate: nil, limit: 1, sortDescriptors: [sort]) {
                _, samples, _ in continuation.resume(returning: samples?.first)
            }
            store.execute(query)
        }
        switch sample {
        case let quantity as HKQuantitySample: return (Self.value(of: quantity, metric: metric), quantity.endDate)
        case let category as HKCategorySample: return (Double(category.value), category.endDate)
        default: return nil
        }
    }

    func refreshStepsToday() async {
        guard isAvailable, !needsAuthorization else { return }
        let start = Calendar.current.startOfDay(for: Date())
        let predicate = HKQuery.predicateForSamples(withStart: start, end: nil)
        let sum: Double? = await withCheckedContinuation { continuation in
            let query = HKStatisticsQuery(
                quantityType: HKQuantityType(.stepCount), quantitySamplePredicate: predicate, options: .cumulativeSum
            ) { _, statistics, _ in
                continuation.resume(returning: statistics?.sumQuantity()?.doubleValue(for: .count()))
            }
            store.execute(query)
        }
        stepsToday = sum ?? 0
    }

    private static func value(of sample: HKQuantitySample, metric: HealthMetric) -> Double {
        switch metric {
        case .heartRate, .restingHeartRate:
            sample.quantity.doubleValue(for: HKUnit.count().unitDivided(by: .minute()))
        case .hrv:
            sample.quantity.doubleValue(for: .secondUnit(with: .milli))
        case .bodyMass:
            sample.quantity.doubleValue(for: .gramUnit(with: .kilo))
        case .steps, .sleep:
            sample.quantity.doubleValue(for: .count())
        }
    }
}
