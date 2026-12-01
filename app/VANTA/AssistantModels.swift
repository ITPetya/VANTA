import Foundation

/// Answer of `GET /v1/assistant/{intent}` (docs/SIRI.md). Short, speakable text made by the
/// server from existing data, no extra AI call.
struct AssistantAnswer: Codable, Equatable {
    struct Card: Codable, Equatable {
        let title: String
        let lines: [String]
        /// Page the card belongs to: feed, briefing, news, timetable, calendar, mail, health, status.
        let target: String
    }

    let intent: String
    let generatedAt: Date
    let speech: String
    /// Longer follow-up answer ("Mehr Details?"), nil if there is none.
    let more: String?
    let card: Card
    /// Health, mail and deadlines: spoken only on an unlocked device by default.
    let protected: Bool
}

/// The commands of docs/SIRI.md. The raw value is the path part of the server endpoint.
enum AssistantCommand: String, CaseIterable, Identifiable {
    case important, today, tomorrow, review
    case whatsNew = "whats_new"
    case briefing, news, timetable
    case nextEvent = "next_event"
    case deadlines
    case importantMails = "important_mails"
    case sortedOut = "sorted_out"
    case fitness
    case healthWeek = "health_week"
    case status

    var id: String { rawValue }

    var title: String {
        switch self {
        case .important: "Was ist wichtig"
        case .today: "Tagesüberblick heute"
        case .tomorrow: "Tagesüberblick morgen"
        case .review: "Wie war mein Tag"
        case .whatsNew: "Gibt es Neues"
        case .briefing: "Briefing vorlesen"
        case .news: "Nachrichten"
        case .timetable: "Stundenplan"
        case .nextEvent: "Nächster Termin"
        case .deadlines: "Fristen"
        case .importantMails: "Wichtige Mails"
        case .sortedOut: "Aussortiert"
        case .fitness: "Wie fit bin ich"
        case .healthWeek: "Gesundheit diese Woche"
        case .status: "Status"
        }
    }

    /// Spoken content of these is personal: by default only answered on an unlocked device.
    /// Must match `PROTECTED` in server/processing/assistant.py.
    var isProtectedByDefault: Bool {
        switch self {
        case .deadlines, .importantMails, .sortedOut, .fitness, .healthWeek: true
        default: false
        }
    }
}

extension ServerClient {
    /// `query` only holds fixed values (kind, day) or the topic, percent encoded.
    func fetchAssistant(_ command: AssistantCommand, query: [String: String] = [:]) async throws -> AssistantAnswer {
        var components = URLComponents()
        components.queryItems = query.sorted { $0.key < $1.key }.map { URLQueryItem(name: $0.key, value: $0.value) }
        let encoded = components.percentEncodedQuery.map { "?\($0)" } ?? ""
        let data = try await signedRequest(method: "GET", path: "/v1/assistant/\(command.rawValue)\(encoded)")
        return try Self.makeDecoder().decode(AssistantAnswer.self, from: data)
    }
}
