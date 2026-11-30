import Foundation
import LocalAuthentication
import SwiftUI

/// Face ID or device code before credentials are saved or deleted. `LocalAuthentication`
/// needs no entitlement. Without a passcode on the device the check cannot run and the
/// action is refused (credentials are not changed on an unprotected device).
enum BiometricGate {
    struct Refused: LocalizedError {
        let reason: String
        var errorDescription: String? { reason }
    }

    static func authorize(reason: String) async throws {
        let context = LAContext()
        var error: NSError?
        guard context.canEvaluatePolicy(.deviceOwnerAuthentication, error: &error) else {
            throw Refused(reason: "Face ID oder Code ist auf diesem Gerät nicht eingerichtet.")
        }
        do {
            let ok = try await context.evaluatePolicy(
                .deviceOwnerAuthentication, localizedReason: reason)
            if !ok { throw Refused(reason: "Bestätigung abgebrochen.") }
        } catch let refused as Refused {
            throw refused
        } catch {
            throw Refused(reason: "Bestätigung abgebrochen.")
        }
    }
}

extension ServerClient {
    private func encode(_ object: [String: JSONValue]) throws -> Data {
        try JSONEncoder().encode(object)
    }

    func fetchSources() async throws -> [ServerSource] {
        let data = try await signedRequest(method: "GET", path: "/v1/sources")
        // Plain keys: the settings carry snake case names that must stay as they are.
        return try ServerClient.makeDecoder(snakeCase: false)
            .decode(SourceListResponse.self, from: data).sources
    }

    /// `secret` goes out once, in this request, and is not kept anywhere in the app.
    func createSource(
        kind: String, key: String, name: String, settings: [String: JSONValue],
        active: Bool, secret: String?
    ) async throws {
        var body: [String: JSONValue] = [
            "kind": .string(kind), "key": .string(key), "name": .string(name),
            "settings": .object(settings), "active": .bool(active),
        ]
        if let secret, !secret.isEmpty { body["secret"] = .string(secret) }
        _ = try await signedRequest(method: "POST", path: "/v1/sources", body: try encode(body))
    }

    func changeSource(
        key: String, name: String? = nil, settings: [String: JSONValue]? = nil, active: Bool? = nil
    ) async throws {
        var body: [String: JSONValue] = [:]
        if let name { body["name"] = .string(name) }
        if let settings { body["settings"] = .object(settings) }
        if let active { body["active"] = .bool(active) }
        _ = try await signedRequest(
            method: "PATCH", path: "/v1/sources/\(key)", body: try encode(body))
    }

    func setSecret(key: String, secret: String) async throws {
        _ = try await signedRequest(
            method: "PUT", path: "/v1/sources/\(key)/secret",
            body: try encode(["secret": .string(secret)]))
    }

    func deleteSource(key: String, deleteData: Bool) async throws {
        _ = try await signedRequest(
            method: "DELETE", path: "/v1/sources/\(key)?delete_data=\(deleteData ? "true" : "false")")
    }

    func testSource(key: String) async throws -> CheckResult {
        let data = try await signedRequest(
            method: "POST", path: "/v1/sources/\(key)/test", body: Data("{}".utf8))
        return try ServerClient.makeDecoder().decode(CheckResult.self, from: data)
    }

    func whoopLoginURL() async throws -> URL {
        let data = try await signedRequest(
            method: "POST", path: "/v1/sources/oauth/whoop/start", body: Data("{}".utf8))
        guard let object = try JSONSerialization.jsonObject(with: data) as? [String: Any],
              let text = object["url"] as? String, let url = URL(string: text),
              url.scheme == "https"
        else { throw ServerError.badResponse }
        return url
    }
}

/// Result of saving a source, shown in the form at once.
struct SaveOutcome: Equatable {
    /// The source exists on the server (and is active unless the test failed).
    let saved: Bool
    let message: String
    let testPassed: Bool
}

@MainActor
final class SourcesManager: ObservableObject {
    @Published private(set) var sources: [ServerSource] = []
    @Published private(set) var isLoading = false
    @Published var lastError: String?

    private let client = ServerClient()

    var takenKeys: Set<String> { Set(sources.map(\.key)) }

    func source(kind: String) -> ServerSource? { sources.first { $0.kind == kind } }

    func refresh() async {
        guard client.isRegistered else {
            lastError = "Gerät ist noch nicht registriert (Einstellungen)."
            return
        }
        isLoading = true
        defer { isLoading = false }
        do {
            sources = try await client.fetchSources()
            lastError = nil
        } catch {
            lastError = error.localizedDescription
        }
    }

    /// New source: saved inactive, tested, then switched on. If the test fails the source
    /// is removed again (nothing half set up stays on the server) unless `keepOnFailure`.
    func create(
        kind: String, key: String, name: String, settings: [String: JSONValue],
        secret: String?, keepOnFailure: Bool
    ) async -> SaveOutcome {
        do {
            if secret != nil {
                try await BiometricGate.authorize(reason: "Zugangsdaten für \(name) speichern")
            }
            try await client.createSource(
                kind: kind, key: key, name: name, settings: settings, active: false, secret: secret)
        } catch {
            return SaveOutcome(saved: false, message: error.localizedDescription, testPassed: false)
        }
        let result = await runTest(key: key)
        if result.ok || keepOnFailure {
            do {
                try await client.changeSource(key: key, active: true)
            } catch {
                await refresh()
                return SaveOutcome(
                    saved: true, message: "Gespeichert, aber nicht aktiviert: \(error.localizedDescription)",
                    testPassed: result.ok)
            }
            await refresh()
            return SaveOutcome(saved: true, message: result.message, testPassed: result.ok)
        }
        try? await client.deleteSource(key: key, deleteData: false)
        await refresh()
        return SaveOutcome(
            saved: false, message: "Verbindung fehlgeschlagen, nichts gespeichert. \(result.message)",
            testPassed: false)
    }

    /// Existing source: changes are stored first, the test then checks the stored state.
    func update(
        source: ServerSource, name: String, settings: [String: JSONValue], newSecret: String?
    ) async -> SaveOutcome {
        do {
            if newSecret != nil {
                try await BiometricGate.authorize(reason: "Zugangsdaten für \(name) ersetzen")
            }
            try await client.changeSource(key: source.key, name: name, settings: settings)
            if let newSecret { try await client.setSecret(key: source.key, secret: newSecret) }
        } catch {
            return SaveOutcome(saved: false, message: error.localizedDescription, testPassed: false)
        }
        let result = await runTest(key: source.key)
        await refresh()
        return SaveOutcome(saved: true, message: result.message, testPassed: result.ok)
    }

    func test(key: String) async -> CheckResult {
        let result = await runTest(key: key)
        await refresh()
        return result
    }

    private func runTest(key: String) async -> CheckResult {
        do {
            return try await client.testSource(key: key)
        } catch {
            return CheckResult(ok: false, message: error.localizedDescription)
        }
    }

    func setActive(_ source: ServerSource, active: Bool) async {
        do {
            try await client.changeSource(key: source.key, active: active)
            lastError = nil
        } catch {
            lastError = error.localizedDescription
        }
        await refresh()
    }

    /// Switches the sorting out of advertising for a mail account. Switching on asks for Face ID
    /// (the one write action on a mailbox, docs/MAIL-SORTIEREN.md), switching off does not.
    /// The other settings of the account stay as they are. Returns an error text or nil.
    func setMailSort(_ source: ServerSource, enabled: Bool) async -> String? {
        do {
            if enabled {
                try await BiometricGate.authorize(
                    reason: "Aussortieren für \(source.name) einschalten")
            }
            var settings = source.settings
            settings["sort_enabled"] = .bool(enabled)
            try await client.changeSource(key: source.key, settings: settings)
            await refresh()
            return nil
        } catch {
            await refresh()
            return error.localizedDescription
        }
    }

    func delete(_ source: ServerSource, deleteData: Bool) async -> Bool {
        do {
            try await BiometricGate.authorize(reason: "\(source.name) löschen")
            try await client.deleteSource(key: source.key, deleteData: deleteData)
            lastError = nil
            await refresh()
            return true
        } catch {
            lastError = error.localizedDescription
            return false
        }
    }

    /// Opens the WHOOP login in the browser. The server page after the login does not
    /// lead back into the app, so the status is refreshed when the app comes back.
    func startWhoop(open: (URL) -> Void) async {
        do {
            if source(kind: SourceKindName.whoop) == nil {
                try await client.createSource(
                    kind: SourceKindName.whoop, key: "whoop", name: "WHOOP", settings: [:],
                    active: true, secret: nil)
            }
            open(try await client.whoopLoginURL())
            lastError = nil
        } catch {
            lastError = error.localizedDescription
        }
        await refresh()
    }
}
