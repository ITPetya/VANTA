import Foundation

/// One entry of the important list from `GET /v1/important`.
struct ImportantEntry: Decodable, Identifiable, Equatable {
    let id: UUID
    /// "address", "person" or "domain".
    let kind: String
    /// "immediate" (report at once) or "highlight" (only show prominently).
    let level: String
    let name: String
    let addresses: [String]
    let domain: String

    /// What the row shows as its title.
    var title: String {
        if !name.isEmpty { return name }
        if kind == "domain" { return "@" + domain }
        return addresses.first ?? "?"
    }

    var subtitle: String {
        kind == "domain" ? "Ganze Domain" : addresses.joined(separator: ", ")
    }
}

struct ImportantList: Decodable {
    let entries: [ImportantEntry]
}

/// A proposal from the behaviour of the user. Nothing is active before it is confirmed.
struct ImportantSuggestion: Decodable, Identifiable, Equatable {
    let id: UUID
    let name: String
    let address: String
    /// "written", "quick_reply" or "useful".
    let reasons: [String]

    var title: String { name.isEmpty ? address : name }

    var reasonText: String {
        reasons.map {
            switch $0 {
            case "written": "Du schreibst ihr oder ihm oft"
            case "quick_reply": "Du antwortest schnell"
            case "useful": "Mails als nützlich bewertet"
            default: $0
            }
        }.joined(separator: ", ")
    }
}

struct ImportantSuggestions: Decodable {
    let suggestions: [ImportantSuggestion]
}

/// An alert the app has not confirmed yet. No content, only the mail id.
struct ImportantAlert: Decodable, Identifiable, Equatable {
    let mailId: UUID
    let at: Date

    var id: UUID { mailId }
}

struct ImportantAlerts: Decodable {
    let alerts: [ImportantAlert]
}

extension ServerClient {
    private func importantBody(_ object: [String: Any]) throws -> Data {
        try JSONSerialization.data(withJSONObject: object)
    }

    func fetchImportant() async throws -> [ImportantEntry] {
        let data = try await signedRequest(method: "GET", path: "/v1/important")
        return try Self.makeDecoder().decode(ImportantList.self, from: data).entries
    }

    func addImportant(
        kind: String, level: String, name: String, addresses: [String], domain: String
    ) async throws {
        let body = try importantBody([
            "kind": kind, "level": level, "name": name, "addresses": addresses, "domain": domain,
        ])
        _ = try await signedRequest(method: "POST", path: "/v1/important/entries", body: body)
    }

    func changeImportant(_ entry: ImportantEntry, level: String) async throws {
        let body = try importantBody([
            "level": level, "name": entry.name, "addresses": entry.addresses, "domain": entry.domain,
        ])
        _ = try await signedRequest(
            method: "PUT", path: "/v1/important/entries/\(entry.id.uuidString.lowercased())", body: body)
    }

    func removeImportant(id: UUID) async throws {
        _ = try await signedRequest(
            method: "DELETE", path: "/v1/important/entries/\(id.uuidString.lowercased())")
    }

    /// "Mark sender as important" in a mail detail: the server knows the address.
    func markSenderImportant(mailID: String, level: String) async throws {
        let body = try importantBody(["level": level])
        _ = try await signedRequest(
            method: "POST", path: "/v1/important/from-mail/\(mailID.lowercased())", body: body)
    }

    func fetchImportantSuggestions() async throws -> [ImportantSuggestion] {
        let data = try await signedRequest(method: "GET", path: "/v1/important/suggestions")
        return try Self.makeDecoder().decode(ImportantSuggestions.self, from: data).suggestions
    }

    func confirmImportantSuggestion(id: UUID, level: String) async throws {
        let body = try importantBody(["level": level])
        _ = try await signedRequest(
            method: "POST",
            path: "/v1/important/suggestions/\(id.uuidString.lowercased())/confirm", body: body)
    }

    func dismissImportantSuggestion(id: UUID) async throws {
        _ = try await signedRequest(
            method: "POST", path: "/v1/important/suggestions/\(id.uuidString.lowercased())/dismiss",
            body: try importantBody([:]))
    }

    func fetchImportantAlerts() async throws -> [ImportantAlert] {
        let data = try await signedRequest(method: "GET", path: "/v1/important/alerts")
        return try Self.makeDecoder().decode(ImportantAlerts.self, from: data).alerts
    }

    func acknowledgeImportantAlerts(_ ids: [UUID]) async throws {
        let body = try importantBody(["mail_ids": ids.map { $0.uuidString.lowercased() }])
        _ = try await signedRequest(method: "POST", path: "/v1/important/alerts/ack", body: body)
    }
}
