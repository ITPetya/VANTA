import Foundation

/// Where a feed card leads. Articles carry a web link, everything else is a reference.
struct FeedTarget: Decodable, Equatable {
    /// "briefing", "insight", "lesson", "event", "mail" or "article".
    let type: String
    let id: String
    let link: String?
}

/// One card from `GET /v1/feed`. The server selects and sorts, the app only renders.
struct FeedCard: Decodable, Identifiable, Equatable {
    let id: String
    /// "briefing", "insight", "today", "mail" or "news".
    let kind: String
    let title: String
    let text: String
    let at: Date
    /// 1 = note, 2 = important, 3 = urgent.
    let priority: Int
    /// "Why do I see this?"
    let reason: String
    let target: FeedTarget
    var read: Bool

    /// Only web addresses are opened.
    var url: URL? {
        guard let link = target.link, let url = URL(string: link),
              let scheme = url.scheme?.lowercased(), scheme == "https" || scheme == "http"
        else { return nil }
        return url
    }

    var kindTitle: String {
        switch kind {
        case "briefing": "Briefing"
        case "insight": "Erkenntnis"
        case "today": "Heute"
        case "mail": "Mail mit Handlung"
        case "news": "Aus der Welt"
        default: "Meldung"
        }
    }

    var symbol: String {
        switch kind {
        case "briefing": "sun.max"
        case "insight": "lightbulb"
        case "today": "calendar"
        case "mail": "envelope"
        case "news": "newspaper"
        default: "circle"
        }
    }
}

struct FeedResponse: Decodable {
    let cards: [FeedCard]
    let nextCursor: Date?
    /// Kinds whose source failed: their cards are missing, not "nothing to say".
    let unavailable: [String]
}

/// Reaction to a card. Matches `POST /v1/feed/events`.
enum FeedEventKind: String, Codable {
    case seen
    case opened
    case dismissed
    case useful
    case notUseful = "not_useful"
}
