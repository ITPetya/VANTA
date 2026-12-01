import Foundation

/// Where a feed card leads. Articles carry a web link, everything else is a reference.
struct FeedTarget: Decodable, Equatable, Hashable {
    /// "briefing", "insight", "lesson", "event", "mail" or "article".
    let type: String
    let id: String
    let link: String?
}

/// One card from `GET /v1/feed`. The server selects and sorts, the app only renders.
struct FeedCard: Decodable, Identifiable, Equatable, Hashable {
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
    /// Latest rating the server holds: "useful", "not_useful" or nil.
    var feedback: String? = nil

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
        case "mail": "Mail"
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

/// One label/value row of a card detail.
struct FeedDetailField: Decodable, Equatable, Hashable {
    let label: String
    let value: String
}

/// Detail of one card from `GET /v1/feed/cards/{id}`. Everything is data from the server, the
/// app only renders it.
struct FeedDetail: Decodable, Equatable {
    let id: String
    let kind: String
    let title: String
    let at: Date
    let fields: [FeedDetailField]
    /// Longer text (start of a mail, full finding, notes).
    let body: String?
    /// Web address of an article.
    let link: String?
    let feedback: String?
    let read: Bool
    /// "Hängt zusammen mit": linked mails, appointments, articles and persons.
    let related: [FeedRelated]?

    /// Only web addresses are opened.
    var url: URL? {
        guard let link, let url = URL(string: link),
              let scheme = url.scheme?.lowercased(), scheme == "https" || scheme == "http"
        else { return nil }
        return url
    }
}

/// One entry of "Hängt zusammen mit" (cross references, docs/WISSENSBASIS.md).
struct FeedRelated: Decodable, Equatable, Identifiable {
    /// "mail", "event", "lesson", "news" or "person".
    let kind: String
    let title: String
    /// Why the two belong together (a German sentence from the server).
    let reason: String
    let cardId: String?
    let entityId: String?

    var id: String { cardId ?? entityId ?? "\(kind):\(title)" }

    var kindTitle: String {
        switch kind {
        case "mail": return "Mail"
        case "event": return "Termin"
        case "lesson": return "Unterricht"
        case "news": return "Artikel"
        default: return "Person"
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

extension FeedEventKind {
    /// Rating the server reports ("useful" / "not_useful"), nil for anything else.
    init?(rating: String?) {
        guard rating == "useful" || rating == "not_useful" else { return nil }
        self.init(rawValue: rating ?? "")
    }
}
