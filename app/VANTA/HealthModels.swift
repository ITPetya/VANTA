import Foundation
import SwiftData

/// Upload state of a locally stored feedback entry. Health values have no
/// local state: HealthKit itself is the buffer (see UploadManager).
enum UploadStatus: String, Codable {
    case pending
    case uploaded
}

/// The HealthKit data types VANTA reads (read-only).
enum HealthMetric: String, Codable, CaseIterable, Identifiable {
    case sleep
    case heartRate
    case hrv
    case restingHeartRate
    case bodyMass
    case steps
    case bloodGlucose
    case bodyFatPercentage
    case leanBodyMass
    case bmi
    case respiratoryRate
    case oxygenSaturation
    case activeEnergy
    case workout

    var id: String { rawValue }

    var title: String {
        switch self {
        case .sleep: "Schlaf"
        case .heartRate: "Herzfrequenz"
        case .hrv: "HRV"
        case .restingHeartRate: "Ruhepuls"
        case .bodyMass: "Gewicht"
        case .steps: "Schritte"
        case .bloodGlucose: "Blutzucker"
        case .bodyFatPercentage: "Körperfett"
        case .leanBodyMass: "Fettfreie Masse"
        case .bmi: "BMI"
        case .respiratoryRate: "Atemfrequenz"
        case .oxygenSaturation: "Blutsauerstoff"
        case .activeEnergy: "Aktive Energie"
        case .workout: "Workouts"
        }
    }

    /// Sum types are uploaded as daily totals from HKStatisticsCollectionQuery,
    /// which removes overlaps between sources (no double counting), instead of
    /// as single samples.
    var isDailyTotal: Bool { self == .steps || self == .activeEnergy }

    var unitLabel: String {
        switch self {
        case .sleep: "Schlafphase"
        case .heartRate, .restingHeartRate: "Schläge/min"
        case .hrv: "ms"
        case .bodyMass, .leanBodyMass: "kg"
        case .steps: "Schritte"
        case .bloodGlucose: "mg/dl"
        case .bodyFatPercentage, .oxygenSaturation: "%"
        case .bmi: "kg/m²"
        case .respiratoryRate: "Atemzüge/min"
        case .activeEnergy: "kcal"
        case .workout: "Workout-Art"
        }
    }

    /// Allowed value range of the server schema (docs/SIGNATUR.md). A value
    /// outside would make the server reject the whole batch (422) and block
    /// the upload for good, so such samples are skipped on the device.
    var validRange: ClosedRange<Double> {
        switch self {
        case .heartRate, .restingHeartRate: 20...250
        case .hrv: 0.1...500
        case .bodyMass: 20...500
        case .steps: 0...100_000
        case .sleep: 0...5
        case .bloodGlucose: 10...800
        case .bodyFatPercentage: 1...80
        case .leanBodyMass: 10...300
        case .bmi: 8...100
        case .respiratoryRate: 1...100
        case .oxygenSaturation: 30...100
        case .activeEnergy: 0...20_000
        case .workout: 0...3000
        }
    }
}

/// One health value ready for upload. The ID is the HealthKit UUID, so
/// uploading the same sample again is harmless (the server deduplicates by ID).
struct HealthEntry {
    let id: UUID
    let metric: HealthMetric
    let value: Double
    let start: Date
    let end: Date
    /// HKSource name (device or app that wrote the value), at most 100 characters.
    var source: String? = nil
    /// Workout energy in kcal (workouts only).
    var energyKcal: Double? = nil

    /// Same checks as the server schema; false means the sample is skipped.
    var isValid: Bool {
        guard value.isFinite, metric.validRange.contains(value) else { return false }
        if metric == .sleep || metric == .workout {
            if value.rounded() != value || end <= start { return false }
        }
        if let energyKcal, !(metric == .workout && energyKcal.isFinite && (0...20_000).contains(energyKcal)) {
            return false
        }
        let length = end.timeIntervalSince(start)
        return length >= 0 && length <= 24 * 3600
    }

    var json: [String: Any] {
        var result: [String: Any] = [
            "id": id.uuidString.lowercased(),
            "metric": metric.rawValue,
            "value": value,
            "start": UploadDate.string(start),
            "end": UploadDate.string(end),
        ]
        if let source { result["source"] = source }
        if let energyKcal { result["energy_kcal"] = energyKcal }
        return result
    }
}

/// A sample that was deleted in HealthKit. The server has no endpoint for
/// deletions yet, so they are kept here (nothing is lost) until it has.
@Model
final class DeletedSampleRecord {
    var healthKitUUID: String
    var metricRaw: String
    var recordedAt: Date

    init(healthKitUUID: String, metric: HealthMetric) {
        self.healthKitUUID = healthKitUUID
        self.metricRaw = metric.rawValue
        self.recordedAt = Date()
    }
}
