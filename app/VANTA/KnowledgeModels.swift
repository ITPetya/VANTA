import Foundation

/// Entity of the knowledge base from `GET /v1/knowledge/entities` (person, place, organization,
/// topic or event). Level 2: the server only delivers it to the registered device.
struct KnowledgeEntity: Decodable, Identifiable, Equatable {
    let id: UUID
    /// "person", "place", "organization", "topic" or "event".
    let kind: String
    let name: String
    /// "active" or "muted".
    let state: String
    let mentions: Int
    let lastSeenAt: Date
    let weight: Double
}

struct KnowledgeList: Decodable {
    let entities: [KnowledgeEntity]
}

struct KnowledgeMention: Decodable, Identifiable, Equatable {
    /// "mail", "news", "calendar" or "untis".
    let sourceType: String
    let relation: String
    let seenAt: Date
    let surface: String
    let context: String

    var id: String { "\(sourceType)|\(relation)|\(seenAt.timeIntervalSince1970)|\(surface)|\(context)" }
}

struct KnowledgeLink: Decodable, Identifiable, Equatable {
    let id: UUID
    let rule: String
    /// Readable reason, as the server wrote it.
    let reason: String
    /// Day (yyyy-MM-dd) after which the link is no longer shown.
    let expiresOn: String
}

struct KnowledgeRelated: Decodable, Identifiable, Equatable {
    let id: UUID
    let kind: String
    let name: String
    let shared: Int
}

struct KnowledgeSuggestion: Decodable, Identifiable, Equatable {
    let id: UUID
    let score: Double
    let first: KnowledgeEntity
    let second: KnowledgeEntity
}

struct KnowledgeDetail: Decodable, Equatable {
    let entity: KnowledgeEntity
    let aliases: [String]
    let emails: [String]
    /// Events only: the day (yyyy-MM-dd).
    let day: String?
    let mentions: [KnowledgeMention]
    let links: [KnowledgeLink]
    let related: [KnowledgeRelated]
    let suggestions: [KnowledgeSuggestion]
}

struct KnowledgeSuggestionList: Decodable {
    let suggestions: [KnowledgeSuggestion]
}

struct KnowledgeSeparated: Decodable {
    let entityId: UUID
}

enum KnowledgeNames {
    static func kind(_ kind: String) -> String {
        switch kind {
        case "person": "Person"
        case "place": "Ort"
        case "organization": "Organisation"
        case "topic": "Thema"
        case "event": "Ereignis"
        default: kind
        }
    }

    static func source(_ source: String) -> String {
        switch source {
        case "mail": "Mail"
        case "news": "Nachricht"
        case "calendar": "Kalender"
        case "untis": "Stundenplan"
        default: source
        }
    }
}

extension ServerClient {
    func fetchKnowledge(query: String, kind: String?) async throws -> [KnowledgeEntity] {
        var components = URLComponents()
        components.queryItems = [URLQueryItem(name: "limit", value: "100")]
        if !query.isEmpty { components.queryItems?.append(URLQueryItem(name: "q", value: query)) }
        if let kind { components.queryItems?.append(URLQueryItem(name: "kind", value: kind)) }
        let path = "/v1/knowledge/entities?" + (components.percentEncodedQuery ?? "")
        let data = try await signedRequest(method: "GET", path: path)
        return try Self.makeDecoder().decode(KnowledgeList.self, from: data).entities
    }

    func fetchKnowledgeDetail(id: UUID) async throws -> KnowledgeDetail {
        let data = try await signedRequest(
            method: "GET", path: "/v1/knowledge/entities/\(id.uuidString.lowercased())")
        return try Self.makeDecoder().decode(KnowledgeDetail.self, from: data)
    }

    func fetchKnowledgeSuggestions() async throws -> [KnowledgeSuggestion] {
        let data = try await signedRequest(method: "GET", path: "/v1/knowledge/suggestions")
        return try Self.makeDecoder().decode(KnowledgeSuggestionList.self, from: data).suggestions
    }

    /// `state` is "active" or "muted". Repeating it changes nothing.
    func setKnowledgeState(id: UUID, state: String) async throws {
        let body = try JSONSerialization.data(withJSONObject: ["state": state])
        _ = try await signedRequest(
            method: "POST", path: "/v1/knowledge/entities/\(id.uuidString.lowercased())/state",
            body: body)
    }

    func deleteKnowledge(id: UUID) async throws {
        _ = try await signedRequest(
            method: "DELETE", path: "/v1/knowledge/entities/\(id.uuidString.lowercased())")
    }

    func separateKnowledge(id: UUID, spelling: String) async throws {
        let body = try JSONSerialization.data(withJSONObject: ["spelling": spelling])
        _ = try await signedRequest(
            method: "POST", path: "/v1/knowledge/entities/\(id.uuidString.lowercased())/separate",
            body: body)
    }

    /// `decision` is "merge" or "reject".
    func decideKnowledge(suggestionID: UUID, decision: String) async throws {
        let body = try JSONSerialization.data(withJSONObject: ["decision": decision])
        _ = try await signedRequest(
            method: "POST", path: "/v1/knowledge/suggestions/\(suggestionID.uuidString.lowercased())",
            body: body)
    }
}
