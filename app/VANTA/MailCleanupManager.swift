import Foundation
import SwiftUI

extension ServerClient {
    func fetchCleanupJobs() async throws -> [CleanupJob] {
        let data = try await signedRequest(method: "GET", path: "/v1/mail-cleanup/jobs")
        return try Self.makeDecoder().decode(CleanupJobsResponse.self, from: data).jobs
    }

    func startCleanup(accountKey: String, days: Int) async throws -> [CleanupJob] {
        let body = try JSONEncoder().encode([
            "account_key": JSONValue.string(accountKey), "days": JSONValue.number(Double(days)),
        ])
        let data = try await signedRequest(
            method: "POST", path: "/v1/mail-cleanup/start", body: body)
        return try Self.makeDecoder().decode(CleanupJobsResponse.self, from: data).jobs
    }

    func cancelCleanup(accountKey: String) async throws {
        let body = try JSONEncoder().encode(["account_key": accountKey])
        _ = try await signedRequest(method: "POST", path: "/v1/mail-cleanup/cancel", body: body)
    }

    func fetchCleanupGroups() async throws -> [CleanupGroup] {
        let data = try await signedRequest(method: "GET", path: "/v1/mail-cleanup/groups")
        return try Self.makeDecoder().decode(CleanupGroupsResponse.self, from: data).groups
    }

    func fetchCleanupMails(group: UUID) async throws -> [CleanupMail] {
        let data = try await signedRequest(
            method: "GET", path: "/v1/mail-cleanup/groups/\(group.uuidString.lowercased())/mails")
        return try Self.makeDecoder().decode(CleanupMailsResponse.self, from: data).mails
    }

    func answerCleanupGroup(
        id: UUID, answer: String, remember: Bool
    ) async throws -> CleanupAnswerResponse {
        let body = try JSONEncoder().encode([
            "answer": JSONValue.string(answer), "remember": JSONValue.bool(remember),
        ])
        let data = try await signedRequest(
            method: "POST", path: "/v1/mail-cleanup/groups/\(id.uuidString.lowercased())/answer",
            body: body)
        return try Self.makeDecoder().decode(CleanupAnswerResponse.self, from: data)
    }

    func answerCleanupMail(
        group: UUID, mail: UUID, answer: String
    ) async throws -> CleanupAnswerResponse {
        let body = try JSONEncoder().encode(["answer": answer])
        let path =
            "/v1/mail-cleanup/groups/\(group.uuidString.lowercased())/mails/\(mail.uuidString.lowercased())/answer"
        let data = try await signedRequest(method: "POST", path: path, body: body)
        return try Self.makeDecoder().decode(CleanupAnswerResponse.self, from: data)
    }
}

/// The one-time tidy-up of the older inbox: progress, groups and answers. Nothing is kept on
/// the device; the server reads, rates and moves, the app only shows and answers.
@MainActor
final class MailCleanupManager: ObservableObject {
    @Published private(set) var jobs: [CleanupJob] = []
    @Published private(set) var groups: [CleanupGroup] = []
    @Published var lastError: String?
    /// Groups whose answer is on its way (buttons are disabled meanwhile).
    @Published private(set) var busy: Set<UUID> = []
    @Published var notice: String?

    private let client = ServerClient()

    func job(for accountKey: String) -> CleanupJob? {
        jobs.first { $0.accountKey == accountKey }
    }

    func groups(for accountKey: String) -> [CleanupGroup] {
        groups.filter { $0.accountKey == accountKey }
    }

    func refresh() async {
        guard client.isRegistered else { return }
        do {
            jobs = try await client.fetchCleanupJobs()
            groups = try await client.fetchCleanupGroups()
            lastError = nil
        } catch {
            lastError = error.localizedDescription
        }
    }

    func start(accountKey: String, days: Int) async {
        do {
            let started = try await client.startCleanup(accountKey: accountKey, days: days)
            jobs.removeAll { $0.accountKey == accountKey }
            jobs.append(contentsOf: started)
            notice = "Das Aufräumen läuft im Hintergrund auf dem Server. Es liest in Etappen alle paar Minuten, verschoben wird erst nach deiner Bestätigung."
            lastError = nil
        } catch {
            if case ServerError.http(409) = error {
                lastError = "Schalte zuerst \"Werbung aussortieren\" für dieses Konto ein."
            } else {
                lastError = error.localizedDescription
            }
        }
    }

    func cancel(accountKey: String) async {
        do {
            try await client.cancelCleanup(accountKey: accountKey)
            await refresh()
            notice = "Abgebrochen. Was schon gefunden wurde, bleibt zur Bestätigung stehen."
        } catch {
            lastError = error.localizedDescription
        }
    }

    /// The group leaves the list with an animation as soon as the server took the answer.
    func answer(_ group: CleanupGroup, sort: Bool, remember: Bool = false) async {
        guard busy.insert(group.id).inserted else { return }
        defer { busy.remove(group.id) }
        do {
            let result = try await client.answerCleanupGroup(
                id: group.id, answer: sort ? "sort" : "keep", remember: remember)
            withAnimation(.easeInOut(duration: 0.3)) {
                groups.removeAll { $0.id == group.id }
            }
            notice = sort
                ? "\(result.count) Mails sind zum Aussortieren vorgemerkt. Der Server verschiebt sie in Etappen, zurückholen geht unter \"Aussortiert\"."
                : "\(result.count) Mails bleiben im Posteingang."
            lastError = nil
            await refresh()
        } catch {
            lastError = error.localizedDescription
        }
    }

    func mails(of group: CleanupGroup) async -> [CleanupMail] {
        do {
            let mails = try await client.fetchCleanupMails(group: group.id)
            lastError = nil
            return mails
        } catch {
            lastError = error.localizedDescription
            return []
        }
    }

    func answer(mail: CleanupMail, in group: CleanupGroup, sort: Bool) async -> Bool {
        do {
            _ = try await client.answerCleanupMail(
                group: group.id, mail: mail.id, answer: sort ? "sort" : "keep")
            await refresh()
            lastError = nil
            return true
        } catch {
            lastError = error.localizedDescription
            return false
        }
    }
}
