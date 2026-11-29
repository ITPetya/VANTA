import CryptoKit
import Foundation
import HealthKit

/// One daily value of the history import, ready for upload.
struct DailyEntry {
    let id: UUID
    let metric: String
    let stat: String
    /// Calendar day in the device time zone, "yyyy-MM-dd".
    let day: String
    let value: Double

    /// Source label for imported daily values. HKStatisticsCollectionQuery merges
    /// all sources itself (no double counting), so there is one source per value.
    static let source = "HealthKit Tageswert"

    var json: [String: Any] {
        ["id": id.uuidString.lowercased(), "metric": metric, "stat": stat, "day": day,
         "value": value, "source": Self.source]
    }
}

/// One thing the import reads: a metric with its statistics per day.
private struct DailyTask {
    enum Kind {
        /// Quantity type read with HKStatisticsCollectionQuery (day intervals).
        case quantity(HKQuantityType, HKUnit, scale: Double)
        /// Sleep category: time asleep per night (no statistics query exists for it).
        case sleep
    }

    let key: String
    let title: String
    let metric: String
    let kind: Kind
    /// (statistics option, server statistic name)
    let stats: [(HKStatisticsOptions, String)]
    let range: ClosedRange<Double>

    var sampleType: HKSampleType {
        switch kind {
        case let .quantity(type, _, _): type
        case .sleep: HKCategoryType(.sleepAnalysis)
        }
    }
}

enum HistoryImportState: Equatable {
    case notStarted
    case running
    case paused(String)
    case finished
}

/// One-time import of the whole Apple Health history as daily values (not as
/// single values). It runs in the rhythm of the upload (see UploadManager):
/// read one section, upload it, move on only after the server confirmed it.
/// Interruptible and resumable: the position per metric is stored after each
/// confirmed section, and daily IDs are stable, so a repeated section is harmless.
@MainActor
final class HealthHistoryImporter: ObservableObject {
    /// Days per section (a section is read, uploaded and confirmed together).
    static let sectionDays = 90

    private static let doneKey = "historyImport.done"
    private static let startedKey = "historyImport.started"

    private let store = HKHealthStore()
    private let tasks: [DailyTask]

    @Published private(set) var state: HistoryImportState
    /// 0...1 over all metrics.
    @Published private(set) var progress: Double = 0
    @Published private(set) var currentTitle: String?

    init() {
        let perMinute = HKUnit.count().unitDivided(by: .minute())
        func quantity(
            _ key: String, _ title: String, _ metric: String, _ id: HKQuantityTypeIdentifier,
            _ unit: HKUnit, scale: Double = 1, stats: [(HKStatisticsOptions, String)],
            range: ClosedRange<Double>
        ) -> DailyTask {
            DailyTask(
                key: key, title: title, metric: metric,
                kind: .quantity(HKQuantityType(id), unit, scale: scale), stats: stats, range: range)
        }
        tasks = [
            quantity("bodyMass", "Gewicht", "bodyMass", .bodyMass, .gramUnit(with: .kilo),
                     stats: [(.discreteAverage, "avg")], range: 20...500),
            quantity("bodyFat", "Körperfett", "bodyFatPercentage", .bodyFatPercentage, .percent(),
                     scale: 100, stats: [(.discreteAverage, "avg")], range: 1...80),
            quantity("restingHR", "Ruhepuls", "restingHeartRate", .restingHeartRate, perMinute,
                     stats: [(.discreteAverage, "avg")], range: 20...250),
            quantity("hrv", "HRV", "hrv", .heartRateVariabilitySDNN, .secondUnit(with: .milli),
                     stats: [(.discreteAverage, "avg")], range: 0.1...500),
            quantity("respiratory", "Atemfrequenz", "respiratoryRate", .respiratoryRate, perMinute,
                     stats: [(.discreteAverage, "avg")], range: 1...100),
            quantity("spo2", "Blutsauerstoff", "oxygenSaturation", .oxygenSaturation, .percent(),
                     scale: 100, stats: [(.discreteAverage, "avg")], range: 30...100),
            quantity("steps", "Schritte", "steps", .stepCount, .count(),
                     stats: [(.cumulativeSum, "sum")], range: 0...100_000),
            quantity("activeEnergy", "Aktive Energie", "activeEnergy", .activeEnergyBurned,
                     .kilocalorie(), stats: [(.cumulativeSum, "sum")], range: 0...20_000),
            quantity("glucose", "Blutzucker", "bloodGlucose", .bloodGlucose,
                     HKUnit.gramUnit(with: .milli).unitDivided(by: .literUnit(with: .deci)),
                     stats: [(.discreteAverage, "avg"), (.discreteMin, "min"), (.discreteMax, "max")],
                     range: 10...800),
            DailyTask(key: "sleep", title: "Schlafdauer", metric: "sleepDuration", kind: .sleep,
                      stats: [(.cumulativeSum, "sum")], range: 0...(24 * 3600)),
        ]
        let defaults = UserDefaults.standard
        if defaults.bool(forKey: Self.doneKey) {
            state = .finished
        } else {
            state = defaults.bool(forKey: Self.startedKey) ? .paused("Unterbrochen") : .notStarted
        }
        updateProgress()
    }

    // MARK: Control

    // All types read here are already part of the HealthKit permission (HealthMetric).

    /// Starts the import again from the beginning (manual restart). Already
    /// imported days are harmless: the server keeps one value per day, type and source.
    func restart() {
        let defaults = UserDefaults.standard
        defaults.set(false, forKey: Self.doneKey)
        defaults.set(false, forKey: Self.startedKey)
        for task in tasks {
            defaults.removeObject(forKey: cursorKey(task))
            defaults.removeObject(forKey: firstDayKey(task))
        }
        state = .notStarted
        updateProgress()
    }

    var isFinished: Bool { state == .finished }

    // MARK: Run

    /// Reads and uploads sections until everything is confirmed, or until an error or
    /// cancellation. `upload` returns the IDs the server confirmed. Throws what `upload`
    /// throws, so the caller can apply its retry logic; the position stays where it is.
    func run(upload: ([[String: Any]]) async throws -> Set<UUID>) async throws {
        guard HKHealthStore.isHealthDataAvailable(), state != .finished else { return }
        UserDefaults.standard.set(true, forKey: Self.startedKey)
        state = .running
        let calendar = Calendar.current
        let today = calendar.startOfDay(for: Date())
        do {
            for task in tasks {
                currentTitle = task.title
                try await run(task, until: today, calendar: calendar, upload: upload)
                updateProgress()
            }
            UserDefaults.standard.set(true, forKey: Self.doneKey)
            currentTitle = nil
            state = .finished
            progress = 1
        } catch {
            currentTitle = nil
            state = .paused(error is CancellationError ? "Unterbrochen" : error.localizedDescription)
            throw error
        }
    }

    private func run(
        _ task: DailyTask, until end: Date, calendar: Calendar,
        upload: ([[String: Any]]) async throws -> Set<UUID>
    ) async throws {
        guard var cursor = await cursor(for: task, calendar: calendar) else { return }
        while cursor < end {
            try Task.checkCancellation()
            let sectionEnd = min(
                calendar.date(byAdding: .day, value: Self.sectionDays, to: cursor) ?? end, end)
            let entries = try await read(task, from: cursor, to: sectionEnd, calendar: calendar)
            var index = 0
            while index < entries.count {
                try Task.checkCancellation()
                let batch = Array(entries[index..<min(index + HealthKitManager.batchSize, entries.count)])
                let accepted = try await upload(batch.map(\.json))
                // The position only moves when the server has every entry of the section.
                guard Set(batch.map(\.id)).isSubset(of: accepted) else { throw ServerError.badResponse }
                index += batch.count
            }
            cursor = sectionEnd
            UserDefaults.standard.set(cursor, forKey: cursorKey(task))
            updateProgress()
            await Task.yield()
        }
    }

    // MARK: Position and progress

    private func cursorKey(_ task: DailyTask) -> String { "historyImport.cursor.\(task.key)" }
    private func firstDayKey(_ task: DailyTask) -> String { "historyImport.firstDay.\(task.key)" }

    /// First day not yet confirmed. Starts at the day of the oldest sample; nil if there is none.
    private func cursor(for task: DailyTask, calendar: Calendar) async -> Date? {
        let defaults = UserDefaults.standard
        if let cursor = defaults.object(forKey: cursorKey(task)) as? Date { return cursor }
        guard let oldest = await oldestSampleDate(task) else {
            // No data of this type: nothing to import, remember that.
            defaults.set(calendar.startOfDay(for: Date()), forKey: cursorKey(task))
            defaults.set(calendar.startOfDay(for: Date()), forKey: firstDayKey(task))
            return nil
        }
        let first = calendar.startOfDay(for: oldest)
        defaults.set(first, forKey: firstDayKey(task))
        defaults.set(first, forKey: cursorKey(task))
        return first
    }

    private func oldestSampleDate(_ task: DailyTask) async -> Date? {
        let sort = NSSortDescriptor(key: HKSampleSortIdentifierStartDate, ascending: true)
        return await withCheckedContinuation { continuation in
            let query = HKSampleQuery(
                sampleType: task.sampleType, predicate: nil, limit: 1, sortDescriptors: [sort]
            ) { _, samples, _ in continuation.resume(returning: samples?.first?.startDate) }
            store.execute(query)
        }
    }

    private func updateProgress() {
        let defaults = UserDefaults.standard
        if defaults.bool(forKey: Self.doneKey) { progress = 1; return }
        let today = Calendar.current.startOfDay(for: Date())
        var total = 0.0
        for task in tasks {
            guard let first = defaults.object(forKey: firstDayKey(task)) as? Date,
                  let cursor = defaults.object(forKey: cursorKey(task)) as? Date
            else { continue }
            let span = today.timeIntervalSince(first)
            total += span <= 0 ? 1 : min(1, max(0, cursor.timeIntervalSince(first) / span))
        }
        progress = total / Double(tasks.count)
    }

    // MARK: Reading

    private func read(_ task: DailyTask, from start: Date, to end: Date, calendar: Calendar)
        async throws -> [DailyEntry]
    {
        switch task.kind {
        case let .quantity(type, unit, scale):
            return try await readQuantity(task, type: type, unit: unit, scale: scale, from: start, to: end, calendar: calendar)
        case .sleep:
            return try await readSleep(task, from: start, to: end, calendar: calendar)
        }
    }

    /// Daily values over HKStatisticsCollectionQuery with day intervals (not single values).
    private func readQuantity(
        _ task: DailyTask, type: HKQuantityType, unit: HKUnit, scale: Double,
        from start: Date, to end: Date, calendar: Calendar
    ) async throws -> [DailyEntry] {
        var options: HKStatisticsOptions = []
        for (option, _) in task.stats { options.insert(option) }
        let days: [(day: Date, stats: HKStatistics)] = try await withCheckedThrowingContinuation { continuation in
            let query = HKStatisticsCollectionQuery(
                quantityType: type,
                quantitySamplePredicate: HKQuery.predicateForSamples(withStart: start, end: end),
                options: options, anchorDate: calendar.startOfDay(for: end),
                intervalComponents: DateComponents(day: 1))
            query.initialResultsHandler = { _, collection, error in
                if let error { continuation.resume(throwing: error); return }
                var result: [(day: Date, stats: HKStatistics)] = []
                collection?.enumerateStatistics(from: start, to: end) { statistics, _ in
                    result.append((statistics.startDate, statistics))
                }
                continuation.resume(returning: result)
            }
            store.execute(query)
        }
        var entries: [DailyEntry] = []
        for (day, statistics) in days {
            for (option, name) in task.stats {
                let quantity: HKQuantity?
                switch option {
                case .cumulativeSum: quantity = statistics.sumQuantity()
                case .discreteMin: quantity = statistics.minimumQuantity()
                case .discreteMax: quantity = statistics.maximumQuantity()
                default: quantity = statistics.averageQuantity()
                }
                guard let quantity else { continue }
                let value = quantity.doubleValue(for: unit) * scale
                // Values outside the server schema are skipped (they would block the whole batch).
                guard value.isFinite, task.range.contains(value) else { continue }
                entries.append(DailyEntry(
                    id: Self.dailyID(task.metric, stat: name, day: day, calendar: calendar),
                    metric: task.metric, stat: name, day: Self.dayString(day, calendar: calendar),
                    value: value))
            }
        }
        return entries
    }

    /// Time asleep per night, assigned to the day of waking up. Overlaps between
    /// sources are merged, so nothing is counted twice.
    private func readSleep(_ task: DailyTask, from start: Date, to end: Date, calendar: Calendar)
        async throws -> [DailyEntry]
    {
        // Start a day earlier: a night that began before the section still ends inside it.
        let from = calendar.date(byAdding: .day, value: -1, to: start) ?? start
        let samples: [HKCategorySample] = try await withCheckedThrowingContinuation { continuation in
            let query = HKSampleQuery(
                sampleType: HKCategoryType(.sleepAnalysis),
                predicate: HKQuery.predicateForSamples(withStart: from, end: end),
                limit: HKObjectQueryNoLimit, sortDescriptors: nil
            ) { _, samples, error in
                if let error { continuation.resume(throwing: error); return }
                continuation.resume(returning: (samples as? [HKCategorySample]) ?? [])
            }
            store.execute(query)
        }
        // Asleep phases only (unspecified, core, deep, REM), not "in bed" or "awake".
        let asleep: Set<Int> = [
            HKCategoryValueSleepAnalysis.asleepUnspecified.rawValue,
            HKCategoryValueSleepAnalysis.asleepCore.rawValue,
            HKCategoryValueSleepAnalysis.asleepDeep.rawValue,
            HKCategoryValueSleepAnalysis.asleepREM.rawValue,
        ]
        var perDay: [Date: [(Date, Date)]] = [:]
        for sample in samples where asleep.contains(sample.value) {
            let day = calendar.startOfDay(for: sample.endDate)
            guard day >= start, day < end else { continue }
            perDay[day, default: []].append((sample.startDate, sample.endDate))
        }
        var entries: [DailyEntry] = []
        for (day, intervals) in perDay {
            let seconds = Self.mergedDuration(intervals)
            guard task.range.contains(seconds), seconds > 0 else { continue }
            entries.append(DailyEntry(
                id: Self.dailyID(task.metric, stat: "sum", day: day, calendar: calendar),
                metric: task.metric, stat: "sum", day: Self.dayString(day, calendar: calendar),
                value: seconds))
        }
        return entries.sorted { $0.day < $1.day }
    }

    /// Total length of the union of the intervals.
    static func mergedDuration(_ intervals: [(Date, Date)]) -> TimeInterval {
        var total: TimeInterval = 0
        var current: (Date, Date)?
        for interval in intervals.sorted(by: { $0.0 < $1.0 }) {
            if let open = current, interval.0 <= open.1 {
                current = (open.0, max(open.1, interval.1))
            } else {
                if let open = current { total += open.1.timeIntervalSince(open.0) }
                current = interval
            }
        }
        if let open = current { total += open.1.timeIntervalSince(open.0) }
        return total
    }

    static func dayString(_ day: Date, calendar: Calendar) -> String {
        let parts = calendar.dateComponents([.year, .month, .day], from: day)
        return String(format: "%04d-%02d-%02d", parts.year ?? 0, parts.month ?? 0, parts.day ?? 0)
    }

    /// Stable ID per metric, statistic and day, so uploading a day again is harmless.
    static func dailyID(_ metric: String, stat: String, day: Date, calendar: Calendar) -> UUID {
        let name = "vanta-history|\(metric)|\(stat)|\(dayString(day, calendar: calendar))"
        let bytes = Array(SHA256.hash(data: Data(name.utf8)).prefix(16))
        return UUID(uuid: (
            bytes[0], bytes[1], bytes[2], bytes[3], bytes[4], bytes[5], bytes[6], bytes[7],
            bytes[8], bytes[9], bytes[10], bytes[11], bytes[12], bytes[13], bytes[14], bytes[15]))
    }
}
