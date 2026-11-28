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

    var id: String { rawValue }

    var title: String {
        switch self {
        case .sleep: "Schlaf"
        case .heartRate: "Herzfrequenz"
        case .hrv: "HRV"
        case .restingHeartRate: "Ruhepuls"
        case .bodyMass: "Gewicht"
        case .steps: "Schritte"
        }
    }

    var unitLabel: String {
        switch self {
        case .sleep: "Schlafphase"
        case .heartRate, .restingHeartRate: "Schläge/min"
        case .hrv: "ms"
        case .bodyMass: "kg"
        case .steps: "Schritte"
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

    /// Same checks as the server schema; false means the sample is skipped.
    var isValid: Bool {
        guard value.isFinite, metric.validRange.contains(value) else { return false }
        if metric == .sleep, value.rounded() != value { return false }
        let length = end.timeIntervalSince(start)
        return length >= 0 && length <= 24 * 3600
    }

    var json: [String: Any] {
        [
            "id": id.uuidString.lowercased(),
            "metric": metric.rawValue,
            "value": value,
            "start": UploadDate.string(start),
            "end": UploadDate.string(end),
        ]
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
