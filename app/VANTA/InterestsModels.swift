import Foundation

/// One topic of the interest profile from `GET /v1/interests`.
struct InterestTopic: Decodable, Identifiable, Equatable {
    let topic: String
    /// Weight as of the last nightly run (0 for a topic only set by the user).
    let weight: Double
    /// "learned", "pinned" (set by the user, never decays) or "muted" (not used).
    let state: String
    let lastSignal: String?
    /// Only for pinned and muted topics; needed to remove the setting.
    let choiceId: UUID?

    var id: String { topic }
}

struct InterestProfile: Decodable, Equatable {
    let summary: String
    let computedAt: Date?
    let halfLifeDays: Int
    let topics: [InterestTopic]
}

struct InterestChoiceResponse: Decodable {
    let choiceId: UUID
}

extension ServerClient {
    func fetchInterests() async throws -> InterestProfile {
        let data = try await signedRequest(method: "GET", path: "/v1/interests")
        return try Self.makeDecoder().decode(InterestProfile.self, from: data)
    }

    /// `state` is "pinned" (add) or "muted" (silence). Repeating it changes nothing.
    func setInterest(topic: String, state: String) async throws {
        let body = try JSONSerialization.data(withJSONObject: ["topic": topic, "state": state])
        _ = try await signedRequest(method: "PUT", path: "/v1/interests/topics", body: body)
    }

    func removeInterest(choiceID: UUID) async throws {
        _ = try await signedRequest(
            method: "DELETE", path: "/v1/interests/topics/\(choiceID.uuidString.lowercased())")
    }
}
