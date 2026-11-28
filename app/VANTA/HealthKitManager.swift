import Foundation
import HealthKit
import SwiftData

/// Reads HealthKit (read-only), receives background deliveries and writes new
/// samples into the local SwiftData buffer. No network access.
@MainActor
final class HealthKitManager: ObservableObject {
    static let lastDeliveryKey = "healthLastBackgroundDelivery"

    private let store = HKHealthStore()
    private let context: ModelContext
    private var observersStarted = false

    @Published var isAvailable = HKHealthStore.isHealthDataAvailable()
    /// True while iOS has not yet asked the user for the read permission.
    /// (iOS hides whether read access was denied, so this is all we can know.)
    @Published var needsAuthorization = false
    @Published var lastDelivery: Date? = UserDefaults.standard.object(forKey: HealthKitManager.lastDeliveryKey) as? Date
    @Published var lastError: String?
    /// Set when background delivery is not available (e.g. free Apple account).
    /// Informational only: values then update while the app is open.
    @Published var backgroundDeliveryNote: String?

    init(container: ModelContainer) {
        self.context = container.mainContext
    }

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

    /// Asks for read access only (toShare is empty) and starts observing.
    func requestAuthorizationAndStart() async {
        guard isAvailable else { return }
        do {
            try await store.requestAuthorization(toShare: [], read: readTypes)
            await refreshAuthorizationState()
            startObserving()
        } catch {
            lastError = error.localizedDescription
        }
    }

    // MARK: Observing

    /// Registers observer queries and background delivery. Must also be
    /// called on every app launch (including background launches by HealthKit).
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
                    await self.fetchNewSamples(for: metric)
                    if metric == .steps { await self.refreshStepsToday() }
                    self.markDelivery()
                    completion()
                }
            }
            store.execute(query)
            // Failure is non-fatal: without the background-delivery entitlement
            // the app still updates while it is open.
            store.enableBackgroundDelivery(for: type, frequency: .immediate) { [weak self] _, error in
                if error != nil {
                    Task { @MainActor in
                        self?.backgroundDeliveryNote =
                            "Hintergrundzustellung nicht verfügbar. Werte werden aktualisiert, wenn die App geöffnet ist."
                    }
                }
            }
        }
    }

    /// Fetches new samples for all metrics, e.g. when the app becomes active.
    func refreshAll() async {
        guard isAvailable, !needsAuthorization else { return }
        if !observersStarted { startObserving() }
        for metric in HealthMetric.allCases {
            await fetchNewSamples(for: metric)
        }
        await refreshStepsToday()
    }

    private func markDelivery() {
        let now = Date()
        lastDelivery = now
        UserDefaults.standard.set(now, forKey: Self.lastDeliveryKey)
    }

    // MARK: Fetching

    private func anchorKey(_ metric: HealthMetric) -> String { "healthAnchor.\(metric.rawValue)" }

    private func loadAnchor(_ metric: HealthMetric) -> HKQueryAnchor? {
        guard let data = UserDefaults.standard.data(forKey: anchorKey(metric)) else { return nil }
        return try? NSKeyedUnarchiver.unarchivedObject(ofClass: HKQueryAnchor.self, from: data)
    }

    private func saveAnchor(_ anchor: HKQueryAnchor, for metric: HealthMetric) {
        if let data = try? NSKeyedArchiver.archivedData(withRootObject: anchor, requiringSecureCoding: true) {
            UserDefaults.standard.set(data, forKey: anchorKey(metric))
        }
    }

    /// How far back the very first import reaches. Older history is not needed
    /// for VANTA and would block the app for minutes (Apple Watch heart rate can
    /// be hundreds of thousands of samples).
    static let initialImportDays = 14
    /// Samples per HealthKit query. Small batches keep the UI responsive.
    static let batchSize = 500

    private var fetchesInFlight: Set<HealthMetric> = []

    private func fetchNewSamples(for metric: HealthMetric) async {
        // Observer callbacks and app activation can overlap; one fetch per metric at a time.
        guard !fetchesInFlight.contains(metric) else { return }
        fetchesInFlight.insert(metric)
        defer { fetchesInFlight.remove(metric) }

        let type = sampleType(for: metric)
        var anchor = loadAnchor(metric)
        // Always limit to the import window, also when an anchor exists. An anchor
        // from an older app version may point to the very beginning of the history.
        let predicate = HKQuery.predicateForSamples(
            withStart: Calendar.current.date(byAdding: .day, value: -Self.initialImportDays, to: Date()),
            end: nil)
        importing.insert(metric)
        defer {
            importing.remove(metric)
            updateSummary()
        }

        while true {
            let currentAnchor = anchor
            let result: ([HKSample], HKQueryAnchor?)? = await withCheckedContinuation { continuation in
                let query = HKAnchoredObjectQuery(
                    type: type, predicate: predicate, anchor: currentAnchor, limit: Self.batchSize
                ) { _, added, _, newAnchor, error in
                    continuation.resume(returning: error == nil ? (added ?? [], newAnchor) : nil)
                }
                store.execute(query)
            }
            guard let (samples, newAnchor) = result else { return }

            insertNew(samples, metric: metric)
            do {
                try context.save()
                // Anchor is advanced only after the samples are safely stored.
                if let newAnchor {
                    saveAnchor(newAnchor, for: metric)
                    anchor = newAnchor
                }
            } catch {
                lastError = error.localizedDescription
                return
            }
            if samples.count < Self.batchSize { break }
            // Give the UI a chance to update between batches.
            await Task.yield()
        }
    }

    /// Inserts samples that are not yet buffered. One lookup per batch instead of per sample.
    private func insertNew(_ samples: [HKSample], metric: HealthMetric) {
        guard !samples.isEmpty else { return }
        let uuids = samples.map { $0.uuid.uuidString }
        let descriptor = FetchDescriptor<HealthSampleRecord>(
            predicate: #Predicate { uuids.contains($0.healthKitUUID) })
        let existing = Set(((try? context.fetch(descriptor)) ?? []).map(\.healthKitUUID))

        for sample in samples where !existing.contains(sample.uuid.uuidString) {
            let value: Double
            switch sample {
            case let quantity as HKQuantitySample:
                value = Self.value(of: quantity, metric: metric)
            case let category as HKCategorySample:
                value = Double(category.value)
            default:
                continue
            }
            context.insert(HealthSampleRecord(
                healthKitUUID: sample.uuid.uuidString, metric: metric, value: value,
                startDate: sample.startDate, endDate: sample.endDate
            ))
        }
    }

    // MARK: Summary for the UI

    /// Latest buffered sample per metric and number of samples not yet uploaded.
    /// Computed with small queries so the view never loads the whole buffer.
    @Published var latest: [HealthMetric: (value: Double, date: Date)] = [:]
    @Published var pendingCount = 0
    /// Metrics whose import is currently running. The summary is only refreshed
    /// once an import is finished, so values do not flicker and scrolling stays smooth.
    @Published var importing: Set<HealthMetric> = []
    /// Steps of the current day, summed by HealthKit itself. HealthKit removes
    /// overlaps between iPhone and Apple Watch, a sum over the raw samples would not.
    @Published var stepsToday: Double?

    func refreshStepsToday() async {
        guard isAvailable, !needsAuthorization else { return }
        let start = Calendar.current.startOfDay(for: Date())
        let predicate = HKQuery.predicateForSamples(withStart: start, end: nil)
        let sum: Double? = await withCheckedContinuation { continuation in
            let query = HKStatisticsQuery(
                quantityType: HKQuantityType(.stepCount),
                quantitySamplePredicate: predicate,
                options: .cumulativeSum
            ) { _, statistics, _ in
                continuation.resume(returning: statistics?.sumQuantity()?.doubleValue(for: .count()))
            }
            store.execute(query)
        }
        stepsToday = sum ?? 0
    }

    func updateSummary() {
        var result: [HealthMetric: (value: Double, date: Date)] = [:]
        for metric in HealthMetric.allCases {
            let raw = metric.rawValue
            var descriptor = FetchDescriptor<HealthSampleRecord>(
                predicate: #Predicate { $0.metricRaw == raw },
                sortBy: [SortDescriptor(\.endDate, order: .reverse)])
            descriptor.fetchLimit = 1
            if let sample = try? context.fetch(descriptor).first {
                result[metric] = (sample.value, sample.endDate)
            }
        }
        latest = result
        let pending = UploadStatus.pending.rawValue
        pendingCount = (try? context.fetchCount(
            FetchDescriptor<HealthSampleRecord>(predicate: #Predicate { $0.statusRaw == pending }))) ?? 0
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
