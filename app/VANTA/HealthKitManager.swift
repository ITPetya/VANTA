import Foundation
import CryptoKit
import HealthKit

/// One read step from HealthKit: samples after the stored anchor.
struct HealthBatch {
    let entries: [HealthEntry]
    let deletedIDs: [UUID]
    let newAnchor: HKQueryAnchor?
    /// Number of samples HealthKit returned (including skipped invalid ones).
    let rawCount: Int
    /// Daily totals only: the last day covered, stored after the server confirmed.
    var lastDay: Date? = nil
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
    /// Today's total per sum type (steps, active energy), summed by HealthKit
    /// itself (no double counting between sources).
    @Published var totalsToday: [HealthMetric: Double] = [:]

    // MARK: Types

    private func sampleType(for metric: HealthMetric) -> HKSampleType {
        switch metric {
        case .sleep: HKCategoryType(.sleepAnalysis)
        case .heartRate: HKQuantityType(.heartRate)
        case .hrv: HKQuantityType(.heartRateVariabilitySDNN)
        case .restingHeartRate: HKQuantityType(.restingHeartRate)
        case .bodyMass: HKQuantityType(.bodyMass)
        case .steps: HKQuantityType(.stepCount)
        case .bloodGlucose: HKQuantityType(.bloodGlucose)
        case .bodyFatPercentage: HKQuantityType(.bodyFatPercentage)
        case .leanBodyMass: HKQuantityType(.leanBodyMass)
        case .bmi: HKQuantityType(.bodyMassIndex)
        case .respiratoryRate: HKQuantityType(.respiratoryRate)
        case .oxygenSaturation: HKQuantityType(.oxygenSaturation)
        case .activeEnergy: HKQuantityType(.activeEnergyBurned)
        case .workout: HKObjectType.workoutType()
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

    /// Advances the read position after the server confirmed the batch
    /// (anchor for samples, last uploaded day for daily totals).
    func commit(_ batch: HealthBatch, for metric: HealthMetric) {
        if metric.isDailyTotal {
            if let day = batch.lastDay { UserDefaults.standard.set(day, forKey: dailyKey(metric)) }
        } else {
            commitAnchor(batch.newAnchor, for: metric)
        }
    }

    private func commitAnchor(_ anchor: HKQueryAnchor?, for metric: HealthMetric) {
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
        if metric.isDailyTotal { return await readDailyTotals(metric) }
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
            var energy: Double?
            switch sample {
            case let workout as HKWorkout:
                value = Double(workout.workoutActivityType.rawValue)
                energy = workout.statistics(for: HKQuantityType(.activeEnergyBurned))?
                    .sumQuantity()?.doubleValue(for: .kilocalorie())
            case let quantity as HKQuantitySample: value = Self.value(of: quantity, metric: metric)
            case let category as HKCategorySample: value = Double(category.value)
            default: continue
            }
            let entry = HealthEntry(
                id: sample.uuid, metric: metric, value: value, start: sample.startDate, end: sample.endDate,
                source: Self.sourceName(of: sample), energyKcal: energy)
            if entry.isValid { entries.append(entry) }
        }
        return HealthBatch(
            entries: entries, deletedIDs: deleted.map(\.uuid), newAnchor: newAnchor, rawCount: samples.count)
    }

    // MARK: Daily totals

    private func dailyKey(_ metric: HealthMetric) -> String { "healthDailyUploaded.\(metric.rawValue)" }

    private static func totalUnit(_ metric: HealthMetric) -> HKUnit {
        metric == .steps ? .count() : .kilocalorie()
    }

    /// Stable ID per metric and day, so uploading a day again is harmless.
    private static func dailyID(_ metric: HealthMetric, day: Date) -> UUID {
        let parts = Calendar.current.dateComponents([.year, .month, .day], from: day)
        let name = "vanta-daily|\(metric.rawValue)|\(parts.year ?? 0)-\(parts.month ?? 0)-\(parts.day ?? 0)"
        let bytes = Array(SHA256.hash(data: Data(name.utf8)).prefix(16))
        return UUID(uuid: (
            bytes[0], bytes[1], bytes[2], bytes[3], bytes[4], bytes[5], bytes[6], bytes[7],
            bytes[8], bytes[9], bytes[10], bytes[11], bytes[12], bytes[13], bytes[14], bytes[15]))
    }

    /// Completed days since the last confirmed upload, as HealthKit sums them
    /// (overlaps between sources removed). A day counts as complete 12 hours
    /// after midnight, so late synced watch data is mostly included. The
    /// server keeps the first value of a day (same ID changes nothing).
    private func readDailyTotals(_ metric: HealthMetric) async -> HealthBatch? {
        let calendar = Calendar.current
        let today = calendar.startOfDay(for: Date())
        let lastUploaded = UserDefaults.standard.object(forKey: dailyKey(metric)) as? Date
        let earliest = calendar.date(byAdding: .day, value: -Self.initialImportDays, to: today) ?? today
        var firstDay = earliest
        if let lastUploaded, let next = calendar.date(byAdding: .day, value: 1, to: lastUploaded) {
            firstDay = max(next, earliest)
        }
        // Newest complete day: yesterday once it is 12 hours over, else the day before.
        let yesterday = calendar.date(byAdding: .day, value: -1, to: today) ?? today
        let lastDay = Date().timeIntervalSince(today) >= 12 * 3600
            ? yesterday : (calendar.date(byAdding: .day, value: -1, to: yesterday) ?? yesterday)
        guard firstDay <= lastDay, let end = calendar.date(byAdding: .day, value: 1, to: lastDay) else {
            return HealthBatch(entries: [], deletedIDs: [], newAnchor: nil, rawCount: 0)
        }
        let unit = Self.totalUnit(metric)
        let type = HKQuantityType(metric == .steps ? .stepCount : .activeEnergyBurned)
        let days: [(start: Date, end: Date, value: Double)]? = await withCheckedContinuation { continuation in
            let query = HKStatisticsCollectionQuery(
                quantityType: type,
                quantitySamplePredicate: HKQuery.predicateForSamples(withStart: firstDay, end: end),
                options: .cumulativeSum, anchorDate: today, intervalComponents: DateComponents(day: 1))
            query.initialResultsHandler = { _, collection, error in
                guard error == nil, let collection else { continuation.resume(returning: nil); return }
                var result: [(start: Date, end: Date, value: Double)] = []
                collection.enumerateStatistics(from: firstDay, to: end) { statistics, _ in
                    if let sum = statistics.sumQuantity() {
                        result.append((statistics.startDate, statistics.endDate, sum.doubleValue(for: unit)))
                    }
                }
                continuation.resume(returning: result)
            }
            store.execute(query)
        }
        guard let days else { return nil }
        var entries: [HealthEntry] = []
        for day in days {
            // A day can be 25 hours long (clock change); the server allows 24.
            let dayEnd = min(day.end, day.start.addingTimeInterval(24 * 3600))
            let entry = HealthEntry(
                id: Self.dailyID(metric, day: day.start), metric: metric, value: day.value,
                start: day.start, end: dayEnd, source: "HealthKit Tagessumme")
            if entry.isValid { entries.append(entry) }
        }
        return HealthBatch(
            entries: entries, deletedIDs: [], newAnchor: nil, rawCount: days.count, lastDay: lastDay)
    }

    /// Name of the HKSource that wrote the sample (device or app).
    private static func sourceName(of sample: HKSample) -> String? {
        let name = sample.sourceRevision.source.name.trimmingCharacters(in: .whitespacesAndNewlines)
        return name.isEmpty ? nil : String(name.prefix(100))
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
        await refreshTotalsToday()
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
        case let workout as HKWorkout: return (Double(workout.workoutActivityType.rawValue), workout.endDate)
        case let quantity as HKQuantitySample: return (Self.value(of: quantity, metric: metric), quantity.endDate)
        case let category as HKCategorySample: return (Double(category.value), category.endDate)
        default: return nil
        }
    }

    func refreshTotalsToday() async {
        guard isAvailable, !needsAuthorization else { return }
        let start = Calendar.current.startOfDay(for: Date())
        let predicate = HKQuery.predicateForSamples(withStart: start, end: nil)
        var totals: [HealthMetric: Double] = [:]
        for metric in HealthMetric.allCases where metric.isDailyTotal {
            let unit = Self.totalUnit(metric)
            let sum: Double? = await withCheckedContinuation { continuation in
                let query = HKStatisticsQuery(
                    quantityType: HKQuantityType(metric == .steps ? .stepCount : .activeEnergyBurned),
                    quantitySamplePredicate: predicate, options: .cumulativeSum
                ) { _, statistics, _ in
                    continuation.resume(returning: statistics?.sumQuantity()?.doubleValue(for: unit))
                }
                store.execute(query)
            }
            totals[metric] = sum ?? 0
        }
        totalsToday = totals
    }

    private static func value(of sample: HKQuantitySample, metric: HealthMetric) -> Double {
        switch metric {
        case .heartRate, .restingHeartRate:
            sample.quantity.doubleValue(for: HKUnit.count().unitDivided(by: .minute()))
        case .hrv:
            sample.quantity.doubleValue(for: .secondUnit(with: .milli))
        case .bodyMass:
            sample.quantity.doubleValue(for: .gramUnit(with: .kilo))
        case .steps, .sleep, .bmi:
            sample.quantity.doubleValue(for: .count())
        case .bloodGlucose:
            sample.quantity.doubleValue(for: HKUnit.gramUnit(with: .milli).unitDivided(by: .literUnit(with: .deci)))
        case .bodyFatPercentage, .oxygenSaturation:
            // HealthKit stores fractions (0.97); the server expects percent.
            sample.quantity.doubleValue(for: .percent()) * 100
        case .leanBodyMass:
            sample.quantity.doubleValue(for: .gramUnit(with: .kilo))
        case .respiratoryRate:
            sample.quantity.doubleValue(for: HKUnit.count().unitDivided(by: .minute()))
        case .activeEnergy:
            sample.quantity.doubleValue(for: .kilocalorie())
        case .workout:
            0
        }
    }
}
