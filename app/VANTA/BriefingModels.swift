import Foundation

/// One point of the briefing from `GET /v1/briefings/latest`. `id` is also the
/// notification ID of the feedback ("news:<ID>", "mail:<ID>", ...).
struct BriefingItem: Decodable, Identifiable, Equatable {
    let id: String
    let text: String
    let detail: String?
    let at: Date?
    /// "normal", "changed", "canceled" or "urgent".
    let flag: String
    /// Only for articles: why the user sees this ("Warum sehe ich das?").
    let reason: String?
    let link: String?
    /// Short note from the cross references ("betrifft deinen Termin am ...").
    let hint: String?

    var url: URL? {
        guard let link, let url = URL(string: link),
              url.scheme == "https" || url.scheme == "http" else { return nil }
        return url
    }

    var flagTitle: String? {
        switch flag {
        case "changed": "geändert"
        case "canceled": "entfällt"
        case "urgent": "dringend"
        default: nil
        }
    }
}

struct BriefingSection: Decodable, Identifiable, Equatable {
    /// "today", "mails", "news" or "health".
    let key: String
    let title: String
    let summary: String?
    let items: [BriefingItem]

    var id: String { key }
}

struct Briefing: Decodable, Identifiable, Equatable {
    let id: UUID
    /// "morning", "break" or "evening".
    let kind: String
    /// Local day the briefing is made for, "yyyy-MM-dd".
    let day: String
    /// "ai": with a short overview, "list": structured list without running text.
    let composedWith: String
    let generatedAt: Date
    let updatedAt: Date?
    let overview: String?
    let sections: [BriefingSection]

    var kindTitle: String {
        switch kind {
        case "break": "Pausenbriefing"
        case "evening": "Abendbriefing"
        default: "Morgenbriefing"
        }
    }

    /// True if the briefing is made for the given (local) day.
    func isFor(_ date: Date, calendar: Calendar = .current) -> Bool {
        day == BriefingDay.string(date, calendar: calendar)
    }
}

struct BriefingResponse: Decodable {
    let briefing: Briefing?
}

struct BriefingArchiveResponse: Decodable {
    let briefings: [Briefing]
}

/// One window of today from `GET /v1/briefings/schedule`.
struct BriefingWindow: Decodable, Equatable {
    let kind: String
    /// Local time "HH:MM".
    let window: String
    let cutoff: String?
    /// The briefing exists or will be made; only then the app announces the window.
    let hasContent: Bool
}

struct BriefingScheduleResponse: Decodable {
    let day: String
    let windows: [BriefingWindow]
}

enum BriefingDay {
    static func string(_ date: Date, calendar: Calendar = .current) -> String {
        let parts = calendar.dateComponents([.year, .month, .day], from: date)
        return String(format: "%04d-%02d-%02d", parts.year ?? 0, parts.month ?? 0, parts.day ?? 0)
    }
}
