import Foundation

enum ServerError: LocalizedError {
    case notConfigured
    case notRegistered
    case badURL
    /// Network problem or server unreachable: retry later.
    case unreachable(String)
    /// Server answered with an error status.
    case http(Int)
    case badResponse

    var errorDescription: String? {
        switch self {
        case .notConfigured: "Keine Serveradresse eingestellt."
        case .notRegistered: "Gerät ist noch nicht registriert."
        case .badURL: "Serveradresse ist ungültig."
        case .unreachable(let text): "Server nicht erreichbar: \(text)"
        case .http(let code):
            switch code {
            case 401: "Server lehnt die Signatur ab (401)."
            case 404: "Nicht gefunden (404)."
            case 409: "Existiert schon oder Grenze erreicht (409)."
            case 422: "Der Server lehnt die Eingabe ab (422). Bitte Angaben prüfen."
            case 429: "Zu viele Verbindungstests, bitte eine Minute warten (429)."
            case 503: "Der Server ist für diese Aktion nicht eingerichtet (503)."
            default: "Serverfehler \(code)."
            }
        case .badResponse: "Unerwartete Antwort des Servers."
        }
    }
}

struct AppStatusSource: Decodable, Identifiable {
    let sourceKey: String
    let online: Bool
    let lastSync: Date?
    var id: String { sourceKey }
}

struct AppStatus: Decodable {
    let server: String
    let generatedAt: Date
    let sources: [AppStatusSource]
    let lastBackup: Date?
}

/// Talks to the VANTA server. Registration is unsigned (internal endpoint), all
/// `/v1/...` requests are signed with the Secure Enclave key (docs/SIGNATUR.md).
struct ServerClient {
    private let session: URLSession = {
        let config = URLSessionConfiguration.ephemeral
        config.timeoutIntervalForRequest = 20
        config.waitsForConnectivity = false
        return URLSession(configuration: config)
    }()

    var isRegistered: Bool { UserDefaults.standard.object(forKey: SettingsKey.deviceID) != nil }
    private var deviceID: Int? { UserDefaults.standard.object(forKey: SettingsKey.deviceID) as? Int }

    /// Only scheme, host and port of the stored address are used. The signed path
    /// must be exactly the path the server sees, so no path prefix is allowed.
    private func url(path: String) throws -> URL {
        let raw = (UserDefaults.standard.string(forKey: SettingsKey.serverURL) ?? "")
            .trimmingCharacters(in: .whitespacesAndNewlines)
        guard !raw.isEmpty else { throw ServerError.notConfigured }
        guard var parts = URLComponents(string: raw), parts.host != nil,
              parts.scheme == "https" || parts.scheme == "http"
        else { throw ServerError.badURL }
        // The signed string is the path with query exactly as sent (docs/SIGNATUR.md).
        let pieces = path.split(separator: "?", maxSplits: 1, omittingEmptySubsequences: false)
        parts.path = String(pieces[0])
        parts.percentEncodedQuery = pieces.count > 1 ? String(pieces[1]) : nil
        guard let url = parts.url else { throw ServerError.badURL }
        return url
    }

    private func send(_ request: URLRequest) async throws -> Data {
        do {
            let (data, response) = try await session.data(for: request)
            guard let http = response as? HTTPURLResponse else { throw ServerError.badResponse }
            guard (200..<300).contains(http.statusCode) else { throw ServerError.http(http.statusCode) }
            return data
        } catch let error as ServerError {
            throw error
        } catch {
            throw ServerError.unreachable(error.localizedDescription)
        }
    }

    // MARK: Registration

    /// Registers this device with the one-time code and stores the device ID.
    func register(code: String, name: String) async throws {
        let publicKey = try DeviceKey.publicKeyBase64()
        var request = URLRequest(url: try url(path: "/internal/devices/register"))
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONSerialization.data(
            withJSONObject: ["code": code, "name": name, "public_key": publicKey])
        let data = try await send(request)
        guard let object = try JSONSerialization.jsonObject(with: data) as? [String: Any],
              let id = object["device_id"] as? Int
        else { throw ServerError.badResponse }
        UserDefaults.standard.set(id, forKey: SettingsKey.deviceID)
    }

    func forgetRegistration() {
        UserDefaults.standard.removeObject(forKey: SettingsKey.deviceID)
    }

    // MARK: Signed requests

    /// New nonce and timestamp on every call, so a retry is simply another call.
    func signedRequest(method: String, path: String, body: Data? = nil) async throws -> Data {
        guard let deviceID else { throw ServerError.notRegistered }
        let target = try url(path: path)
        let payload = body ?? Data()
        let timestamp = String(Int(Date().timeIntervalSince1970))
        let nonce = RequestSigner.makeNonce()
        let message = RequestSigner.message(
            method: method, pathAndQuery: path, timestamp: timestamp, nonce: nonce, body: payload)
        let signature = try DeviceKey.sign(message)

        var request = URLRequest(url: target)
        request.httpMethod = method
        request.setValue(String(deviceID), forHTTPHeaderField: "X-Vanta-Device")
        request.setValue(timestamp, forHTTPHeaderField: "X-Vanta-Timestamp")
        request.setValue(nonce, forHTTPHeaderField: "X-Vanta-Nonce")
        request.setValue(signature.base64EncodedString(), forHTTPHeaderField: "X-Vanta-Signature")
        if body != nil {
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
            request.httpBody = payload
        }
        return try await send(request)
    }

    /// Uploads a batch and returns the IDs the server confirmed.
    func upload(path: String, entries: [[String: Any]]) async throws -> Set<UUID> {
        let body = try JSONSerialization.data(withJSONObject: ["entries": entries])
        let data = try await signedRequest(method: "POST", path: path, body: body)
        guard let object = try JSONSerialization.jsonObject(with: data) as? [String: Any],
              let ids = object["accepted_ids"] as? [String]
        else { throw ServerError.badResponse }
        return Set(ids.compactMap { UUID(uuidString: $0) })
    }

    /// Snake case keys and the server's ISO 8601 timestamps.
    static func makeDecoder(snakeCase: Bool = true) -> JSONDecoder {
        let decoder = JSONDecoder()
        if snakeCase { decoder.keyDecodingStrategy = .convertFromSnakeCase }
        decoder.dateDecodingStrategy = .custom { decoder in
            let text = try decoder.singleValueContainer().decode(String.self)
            let plain = ISO8601DateFormatter()
            let fractional = ISO8601DateFormatter()
            fractional.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
            if let date = fractional.date(from: text) ?? plain.date(from: text) { return date }
            // Server may send a timestamp without time zone; it is UTC.
            if let date = fractional.date(from: text + "Z") ?? plain.date(from: text + "Z") { return date }
            throw DecodingError.dataCorrupted(
                .init(codingPath: decoder.codingPath, debugDescription: "bad date"))
        }
        return decoder
    }

    /// Newest first. `url(path:)` carries no query string, so the server default (50) applies.
    func fetchInsights() async throws -> [Insight] {
        let data = try await signedRequest(method: "GET", path: "/v1/insights")
        return try Self.makeDecoder().decode(InsightsResponse.self, from: data).insights
    }

    /// Acknowledges insights; returns the IDs the server knows.
    func markInsightsSeen(_ ids: [UUID]) async throws -> Set<UUID> {
        let body = try JSONSerialization.data(withJSONObject: ["ids": ids.prefix(100).map { $0.uuidString.lowercased() }])
        let data = try await signedRequest(method: "POST", path: "/v1/insights/seen", body: body)
        guard let object = try JSONSerialization.jsonObject(with: data) as? [String: Any],
              let seen = object["seen_ids"] as? [String]
        else { throw ServerError.badResponse }
        return Set(seen.compactMap { UUID(uuidString: $0) })
    }

    /// Current briefing (or the newest of one kind), or nil as long as the server has none.
    func fetchBriefing(kind: String? = nil) async throws -> Briefing? {
        let query = kind.map { "?kind=\($0)" } ?? ""
        let data = try await signedRequest(method: "GET", path: "/v1/briefings/latest\(query)")
        return try Self.makeDecoder().decode(BriefingResponse.self, from: data).briefing
    }

    /// Recent briefings, newest first, optionally of one kind.
    func fetchBriefingArchive(kind: String? = nil) async throws -> [Briefing] {
        let query = kind.map { "?kind=\($0)" } ?? ""
        let data = try await signedRequest(method: "GET", path: "/v1/briefings/archive\(query)")
        return try Self.makeDecoder().decode(BriefingArchiveResponse.self, from: data).briefings
    }

    /// The windows of today with times and `has_content`.
    func fetchBriefingSchedule() async throws -> BriefingScheduleResponse {
        let data = try await signedRequest(method: "GET", path: "/v1/briefings/schedule")
        return try Self.makeDecoder().decode(BriefingScheduleResponse.self, from: data)
    }

    /// Tells the server the own window of a kind ("HH:MM"), so it composes in time.
    func putBriefingWindow(kind: String, window: String) async throws {
        let body = try JSONSerialization.data(
            withJSONObject: ["kind": kind, "window": window, "cutoff": NSNull()])
        _ = try await signedRequest(method: "PUT", path: "/v1/briefings/schedule", body: body)
    }

    /// Newest first, dismissed articles left out. Server default limit (50) applies.
    func fetchNews() async throws -> [NewsItem] {
        let data = try await signedRequest(method: "GET", path: "/v1/news")
        return try Self.makeDecoder().decode(NewsResponse.self, from: data).news
    }

    /// Shared links, most recently shared first (`GET /v1/news/shared`).
    func fetchSharedNews() async throws -> [NewsItem] {
        let data = try await signedRequest(method: "GET", path: "/v1/news/shared")
        return try Self.makeDecoder().decode(NewsResponse.self, from: data).news
    }

    /// Sends one shared link (`POST /v1/news/shared`). The ID makes a repeat harmless.
    func sendSharedLink(_ link: PendingSharedLink) async throws {
        var body: [String: Any] = [
            "id": link.id.uuidString.lowercased(),
            "url": link.url,
            "shared_at": UploadDate.string(link.sharedAt),
        ]
        if let title = link.title { body["title"] = title }
        let data = try JSONSerialization.data(withJSONObject: body)
        _ = try await signedRequest(method: "POST", path: "/v1/news/shared", body: data)
    }

    func fetchStatus() async throws -> AppStatus {
        let data = try await signedRequest(method: "GET", path: "/v1/status")
        let decoder = Self.makeDecoder()
        return try decoder.decode(AppStatus.self, from: data)
    }
}

/// ISO 8601 with time zone, as the upload schema requires.
enum UploadDate {
    static func string(_ date: Date) -> String {
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return formatter.string(from: date)
    }
}
