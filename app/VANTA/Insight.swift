import Foundation

/// One finding from `GET /v1/insights` (trend or sensor report).
struct Insight: Decodable, Identifiable, Equatable {
    let id: UUID
    let kind: String
    let metric: String
    let origin: String
    let periodStart: String
    let periodEnd: String
    let severity: Int
    let text: String
    let createdAt: Date
    var status: String
    let resolvedAt: Date?

    var isNew: Bool { status == "new" }
    /// Sensor reports are shown apart from statistical trends.
    var isSensorReport: Bool { kind == "sensor_missing" }

    var severityTitle: String {
        switch severity {
        case 3: "stark"
        case 2: "deutlich"
        default: "Hinweis"
        }
    }
}

struct InsightsResponse: Decodable {
    let insights: [Insight]
}
