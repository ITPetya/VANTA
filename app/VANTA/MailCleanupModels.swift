import Foundation

/// Progress of the one-time tidy-up of the older inbox of one account, from
/// `GET /v1/mail-cleanup/jobs` (docs/MAIL-SORTIEREN.md).
struct CleanupJob: Decodable, Identifiable, Equatable {
    let accountKey: String
    /// "running", "done" or "cancelled".
    let status: String
    /// "reading", "rating", "waiting_ai", "done" or "cancelled".
    let phase: String
    let days: Int
    let startedAt: Date
    let updatedAt: Date
    /// Mails in the window and read so far (inbox and sent folders).
    let total: Int
    let fetched: Int
    /// Waiting for the answer, confirmed but not moved yet, moved.
    let proposed: Int
    let toMove: Int
    let moved: Int
    /// Unsure mails that wait for the language model (its own daily limit).
    let waitingAi: Int
    let error: String?

    var id: String { accountKey }
    var isRunning: Bool { status == "running" }

    /// 0 ... 1 for the progress bar of the reading; nil while the window is not counted yet.
    var readFraction: Double? {
        total > 0 ? min(1, Double(fetched) / Double(total)) : nil
    }

    var phaseText: String {
        switch phase {
        case "reading": "Liest ältere Mails (\(fetched) von \(total))"
        case "rating": "Sortiert die gelesenen Mails in Gruppen"
        case "waiting_ai": "\(waitingAi) unsichere Mails warten auf die KI (Tagesgrenze)"
        case "done": "Fertig"
        default: "Abgebrochen"
        }
    }
}

struct CleanupJobsResponse: Decodable {
    let jobs: [CleanupJob]
}

/// A group of old mails of one sender domain, from `GET /v1/mail-cleanup/groups`.
struct CleanupGroup: Decodable, Identifiable, Equatable {
    let id: UUID
    let accountKey: String
    let domain: String
    let name: String
    let count: Int
    /// Average and lowest confidence (0 to 100) of the mails of the group.
    let confidence: Int
    let minConfidence: Int

    /// "Shop X: 84 Mails, Sicherheit 96 Prozent".
    var title: String { name.isEmpty ? domain : name }
    var summary: String {
        "\(count) \(count == 1 ? "Mail" : "Mails"), Sicherheit \(confidence) Prozent"
    }
}

struct CleanupGroupsResponse: Decodable {
    let groups: [CleanupGroup]
}

/// One mail of a group ("Einzeln ansehen").
struct CleanupMail: Decodable, Identifiable, Equatable {
    let id: UUID
    let sender: String
    let subject: String
    let sentAt: Date?
    let confidence: Int
}

struct CleanupMailsResponse: Decodable {
    let mails: [CleanupMail]
}

/// Answer of the server: `pending` for "sort" (moved in the next stages of the server).
struct CleanupAnswerResponse: Decodable {
    let status: String
    let count: Int
}

/// Settings of the tidy-up window.
enum CleanupSettings {
    static let defaultDays = 365
    static let maxDays = 1095
    /// The choices in the app: one to three years, as the server allows up to 1095 days.
    static let dayChoices = [90, 180, 365, 730, 1095]

    static func label(days: Int) -> String {
        switch days {
        case 90: "3 Monate"
        case 180: "6 Monate"
        case 365: "1 Jahr"
        case 730: "2 Jahre"
        case 1095: "3 Jahre"
        default: "\(days) Tage"
        }
    }
}
