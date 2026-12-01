import Foundation

/// One open question of the mail sorting ("Aussortieren?"), from `GET /v1/mail-sort/questions`.
/// `id` is the mail ID; the briefing item of the same question has the ID `mail:<id>`.
struct SortQuestion: Decodable, Identifiable, Equatable {
    let id: UUID
    let accountKey: String
    let sender: String
    let subject: String
    let summary: String
    let confidence: Int
    let createdAt: Date

    /// Sender name for display; the address alone if there is no name.
    var senderName: String { sender.isEmpty ? "Unbekannter Absender" : sender }
}

struct SortQuestionsResponse: Decodable {
    let questions: [SortQuestion]
}

/// A mail that was moved into the sort folder, from `GET /v1/mail-sort/sorted`.
struct SortedMail: Decodable, Identifiable, Equatable {
    let id: UUID
    let accountKey: String
    let sender: String
    let subject: String
    /// "auto": VANTA was sure, "answer": the user said so.
    let reason: String
    let confidence: Int
    let movedAt: Date
    /// "moved", "restore" (bring back is requested, the next run does it) or "restored".
    let status: String

    var reasonText: String {
        reason == "answer" ? "Auf deine Antwort hin" : "Automatisch (Sicherheit \(confidence) Prozent)"
    }

    var isBackInInbox: Bool { status == "restored" }
    var isRestorePending: Bool { status == "restore" }
}

struct SortedResponse: Decodable {
    let sorted: [SortedMail]
}

/// A learned rule: always or never sort out a sender or a whole domain.
struct SortRule: Decodable, Identifiable, Equatable {
    let id: UUID
    /// "sender" or "domain".
    let kind: String
    /// "always" or "never".
    let verdict: String
    let value: String
    let createdAt: Date

    var verdictText: String { verdict == "always" ? "Immer aussortieren" : "Nie aussortieren" }
    var kindText: String { kind == "domain" ? "Domain" : "Absender" }
}

struct SortRulesResponse: Decodable {
    let rules: [SortRule]
}

/// Start of the trial mode of one account, from `GET /v1/mail-sort/trials`.
struct SortTrial: Decodable, Equatable {
    let accountKey: String
    let startedAt: Date
}

struct SortTrialsResponse: Decodable {
    let trials: [SortTrial]
}

/// Result of an answer or "bring back": `done` on the mail server, or `pending` (stored,
/// the next run of the server does it).
struct SortMoveResponse: Decodable {
    let status: String
    /// Other questions answered by the same "always" or "never" rule (same sender or domain).
    let alsoAnswered: [UUID]?
    var isPending: Bool { status == "pending" }
}

/// How the user answers a question.
enum SortAnswer: Equatable {
    case sort
    case keep
    case alwaysSort
    case neverSort

    /// Body of `POST /v1/mail-sort/questions/{id}/answer`. "always" belongs to `sort`, "never"
    /// to `keep`; the rule applies to the sender (`scope` "sender").
    var body: [String: JSONValue] {
        switch self {
        case .sort: ["answer": .string("sort")]
        case .keep: ["answer": .string("keep")]
        case .alwaysSort:
            ["answer": .string("sort"), "always_sender": .bool(true), "scope": .string("sender")]
        case .neverSort:
            ["answer": .string("keep"), "never_sender": .bool(true), "scope": .string("sender")]
        }
    }
}

/// Settings of the sorting of one mail account (`sort_*` of the source, docs/MAIL-SORTIEREN.md).
enum SortSettings {
    static let keys = ["sort_enabled", "sort_folder", "sort_trial_days", "sort_daily_limit"]
    static let defaultTrialDays = 7

    /// The `sort_*` values of a settings dictionary, so editing the account keeps them.
    static func kept(from settings: [String: JSONValue]) -> [String: JSONValue] {
        settings.filter { keys.contains($0.key) }
    }

    static func isEnabled(_ source: ServerSource) -> Bool {
        source.settings["sort_enabled"]?.boolValue ?? false
    }

    static func trialDays(_ source: ServerSource) -> Int {
        if case .number(let days)? = source.settings["sort_trial_days"] { return Int(days) }
        return defaultTrialDays
    }

    /// Whole days of the trial mode left, rounded up; nil if there is no trial running
    /// (switched off, no trial configured, not started yet or over).
    static func trialDaysLeft(
        trialDays: Int, startedAt: Date?, now: Date = Date()
    ) -> Int? {
        guard trialDays > 0, let startedAt else { return nil }
        let end = startedAt.addingTimeInterval(Double(trialDays) * 86400)
        guard now < end else { return nil }
        return Int((end.timeIntervalSince(now) / 86400).rounded(.up))
    }

    /// Counters on top of the list: sorted out since midnight and in the last 7 days
    /// (restored mails do not count).
    static func counts(
        _ mails: [SortedMail], now: Date = Date(), calendar: Calendar = .current
    ) -> (today: Int, week: Int) {
        let active = mails.filter { !$0.isBackInInbox }
        let today = active.filter { calendar.isDate($0.movedAt, inSameDayAs: now) }.count
        let weekStart = calendar.date(byAdding: .day, value: -6, to: calendar.startOfDay(for: now)) ?? now
        return (today, active.filter { $0.movedAt >= weekStart }.count)
    }
}
