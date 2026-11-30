import Foundation

/// Minimal JSON value, so the per kind settings of the server can be carried without a
/// type per kind.
enum JSONValue: Codable, Equatable {
    case string(String)
    case number(Double)
    case bool(Bool)
    case array([JSONValue])
    case object([String: JSONValue])
    case null

    init(from decoder: Decoder) throws {
        let c = try decoder.singleValueContainer()
        if c.decodeNil() { self = .null }
        else if let v = try? c.decode(Bool.self) { self = .bool(v) }
        else if let v = try? c.decode(Double.self) { self = .number(v) }
        else if let v = try? c.decode(String.self) { self = .string(v) }
        else if let v = try? c.decode([JSONValue].self) { self = .array(v) }
        else { self = .object(try c.decode([String: JSONValue].self)) }
    }

    func encode(to encoder: Encoder) throws {
        var c = encoder.singleValueContainer()
        switch self {
        case .string(let v): try c.encode(v)
        case .number(let v): try c.encode(v)
        case .bool(let v): try c.encode(v)
        case .array(let v): try c.encode(v)
        case .object(let v): try c.encode(v)
        case .null: try c.encodeNil()
        }
    }

    var stringValue: String? { if case .string(let v) = self { v } else { nil } }
    var boolValue: Bool? { if case .bool(let v) = self { v } else { nil } }
    var arrayValue: [JSONValue]? { if case .array(let v) = self { v } else { nil } }
    var objectValue: [String: JSONValue]? { if case .object(let v) = self { v } else { nil } }
}

/// Kinds of server sources (docs/QUELLEN.md). Unknown kinds stay readable as text.
enum SourceKindName {
    static let mail = "mail_imap"
    static let untis = "untis"
    static let rss = "rss"
    static let whoop = "whoop"

    static func title(_ kind: String) -> String {
        switch kind {
        case mail: "Mail (IMAP)"
        case untis: "Untis (Stundenplan)"
        case rss: "Nachrichten"
        case whoop: "WHOOP"
        default: kind
        }
    }

    static func symbol(_ kind: String) -> String {
        switch kind {
        case mail: "envelope"
        case untis: "graduationcap"
        case rss: "newspaper"
        case whoop: "waveform.path.ecg"
        default: "questionmark.circle"
        }
    }
}

/// One source as listed by `GET /v1/sources`. The server never sends a password, only
/// whether one is set.
struct ServerSource: Decodable, Identifiable, Equatable {
    let kind: String
    let key: String
    let name: String
    let active: Bool
    let settings: [String: JSONValue]
    let status: String
    let hasSecret: Bool
    let lastSuccessAt: Date?
    let lastError: String?

    var id: String { key }

    enum CodingKeys: String, CodingKey {
        case kind, key, name, active, settings, status
        case hasSecret = "has_secret"
        case lastSuccessAt = "last_success_at"
        case lastError = "last_error"
    }

    var statusText: String {
        switch status {
        case "ok": "verbunden"
        case "error": "Fehler"
        case "pending": "wartet auf ersten Abruf"
        case "inactive": "deaktiviert"
        case "needs_secret": "Passwort fehlt"
        case "not_connected": "nicht angemeldet"
        default: status
        }
    }

    var isHealthy: Bool { status == "ok" }
    var isProblem: Bool { ["error", "needs_secret", "not_connected"].contains(status) }

    var stringSettings: (host: String, user: String, folders: [String]) {
        (settings["host"]?.stringValue ?? settings["server"]?.stringValue ?? "",
         settings["user"]?.stringValue ?? "",
         settings["folders"]?.arrayValue?.compactMap(\.stringValue) ?? ["INBOX"])
    }

    var feeds: [FeedConfig] {
        (settings["feeds"]?.arrayValue ?? []).compactMap { value in
            guard let o = value.objectValue,
                  let key = o["key"]?.stringValue, let name = o["name"]?.stringValue,
                  let url = o["url"]?.stringValue else { return nil }
            return FeedConfig(
                key: key, name: name, section: o["section"]?.stringValue, url: url,
                enabled: o["enabled"]?.boolValue ?? true,
                paywallMarkers: o["paywall_markers"]?.arrayValue?.compactMap(\.stringValue) ?? [])
        }
    }
}

struct SourceListResponse: Decodable {
    let sources: [ServerSource]
}

struct CheckResult: Decodable, Equatable {
    let ok: Bool
    let message: String
}

struct FeedConfig: Equatable, Identifiable {
    var key: String
    var name: String
    var section: String?
    var url: String
    var enabled = true
    var paywallMarkers: [String] = []

    var id: String { key }

    var json: JSONValue {
        var o: [String: JSONValue] = [
            "key": .string(key), "name": .string(name), "url": .string(url),
            "enabled": .bool(enabled),
            "paywall_markers": .array(paywallMarkers.map { .string($0) }),
        ]
        if let section { o["section"] = .string(section) }
        return .object(o)
    }
}

// MARK: Presets and input helpers (pure functions, no network)

struct MailPreset: Identifiable, Hashable {
    let id: String
    let title: String
    let host: String
    /// Providers that need an app specific password instead of the normal one.
    let appPasswordURL: URL?

    static let all: [MailPreset] = [
        MailPreset(id: "ionos", title: "IONOS", host: "imap.ionos.de", appPasswordURL: nil),
        MailPreset(
            id: "gmail", title: "Gmail", host: "imap.gmail.com",
            appPasswordURL: URL(string: "https://support.google.com/accounts/answer/185833")),
        MailPreset(
            id: "icloud", title: "iCloud", host: "imap.mail.me.com",
            appPasswordURL: URL(string: "https://support.apple.com/102654")),
        MailPreset(id: "outlook", title: "Outlook", host: "outlook.office365.com", appPasswordURL: nil),
        MailPreset(id: "other", title: "Andere", host: "", appPasswordURL: nil),
    ]
}

/// Suggested feeds. The addresses are verified by "Verbindung testen" before they are used.
enum FeedPresets {
    static let all: [FeedConfig] = [
        ("aktuell", "Aktuell", "https://www.faz.net/rss/aktuell/"),
        ("politik", "Politik", "https://www.faz.net/rss/aktuell/politik/"),
        ("wirtschaft", "Wirtschaft", "https://www.faz.net/rss/aktuell/wirtschaft/"),
        ("technik_motor", "Technik und Motor", "https://www.faz.net/rss/aktuell/technik-motor/"),
        ("wissen", "Wissen", "https://www.faz.net/rss/aktuell/wissen/"),
    ].map { slug, section, url in
        FeedConfig(
            key: "faz_\(slug)", name: "FAZ", section: section, url: url,
            paywallMarkers: ["FAZ+", "F+"])
    }
}

enum SourceInput {
    /// Lower case technical key (`a-z`, `0-9`, `_`), at most 40 characters, unique among
    /// `taken`.
    static func makeKey(prefix: String, from text: String, taken: Set<String>) -> String {
        var slug = ""
        for scalar in text.lowercased().unicodeScalars {
            let ch = Character(scalar)
            if ch.isASCII, ch.isLetter || ch.isNumber { slug.append(ch) }
            else if !slug.hasSuffix("_") { slug.append("_") }
        }
        slug = slug.trimmingCharacters(in: CharacterSet(charactersIn: "_"))
        let base = String((prefix + "_" + slug).prefix(34))
        var candidate = base
        var n = 2
        while taken.contains(candidate) {
            candidate = "\(base)_\(n)"
            n += 1
        }
        return candidate
    }

    /// Host name of an address typed or pasted by the user.
    static func host(of text: String) -> String? {
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard let host = URLComponents(string: trimmed)?.host, !host.isEmpty else { return nil }
        return host.lowercased()
    }

    /// Normal form of a feed address: trimmed, https only. Returns nil if it cannot be one.
    static func feedURL(_ text: String) -> String? {
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard trimmed.count <= 2000, trimmed.lowercased().hasPrefix("https://"),
              let comps = URLComponents(string: trimmed), comps.host?.contains(".") == true,
              comps.user == nil, comps.password == nil, comps.fragment == nil
        else { return nil }
        return trimmed
    }
}

/// Reads server and school from the address of the WebUntis page in the browser, e.g.
/// `https://<name>.webuntis.com/WebUntis/?school=<school>#/basic/main`.
enum UntisURLParser {
    struct Parsed: Equatable {
        let server: String
        let school: String
    }

    static func parse(_ text: String) -> Parsed? {
        var trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        if !trimmed.contains("://") { trimmed = "https://" + trimmed }
        guard let comps = URLComponents(string: trimmed), let host = comps.host?.lowercased(),
              host.hasSuffix(".webuntis.com"), host != ".webuntis.com" else { return nil }
        // The school may stand in the query or, in the newer pages, behind the "#".
        var items = comps.queryItems ?? []
        if let fragment = comps.fragment, let q = fragment.firstIndex(of: "?"),
           let inner = URLComponents(string: "?" + fragment[fragment.index(after: q)...]) {
            items += inner.queryItems ?? []
        }
        guard let raw = items.first(where: { $0.name == "school" })?.value else { return nil }
        // URLComponents decodes %XX; a "+" means a space in query strings.
        let school = raw.replacingOccurrences(of: "+", with: " ")
            .trimmingCharacters(in: .whitespaces)
        guard !school.isEmpty, school.count <= 100,
              school.unicodeScalars.allSatisfy({ $0.value >= 32 && $0.value < 127 })
        else { return nil }
        return Parsed(server: host, school: school)
    }
}
