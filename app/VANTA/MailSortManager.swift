import Foundation
import SwiftUI

extension ServerClient {
    func fetchSortQuestions() async throws -> [SortQuestion] {
        let data = try await signedRequest(method: "GET", path: "/v1/mail-sort/questions")
        return try Self.makeDecoder().decode(SortQuestionsResponse.self, from: data).questions
    }

    func answerSortQuestion(id: UUID, answer: SortAnswer) async throws -> SortMoveResponse {
        let body = try JSONEncoder().encode(answer.body)
        let data = try await signedRequest(
            method: "POST", path: "/v1/mail-sort/questions/\(id.uuidString.lowercased())/answer",
            body: body)
        return try Self.makeDecoder().decode(SortMoveResponse.self, from: data)
    }

    func fetchSorted() async throws -> [SortedMail] {
        let data = try await signedRequest(method: "GET", path: "/v1/mail-sort/sorted")
        return try Self.makeDecoder().decode(SortedResponse.self, from: data).sorted
    }

    func restoreSorted(id: UUID) async throws -> SortMoveResponse {
        let data = try await signedRequest(
            method: "POST", path: "/v1/mail-sort/sorted/\(id.uuidString.lowercased())/restore",
            body: Data("{}".utf8))
        return try Self.makeDecoder().decode(SortMoveResponse.self, from: data)
    }

    func fetchSortRules() async throws -> [SortRule] {
        let data = try await signedRequest(method: "GET", path: "/v1/mail-sort/rules")
        return try Self.makeDecoder().decode(SortRulesResponse.self, from: data).rules
    }

    func deleteSortRule(id: UUID) async throws {
        _ = try await signedRequest(
            method: "DELETE", path: "/v1/mail-sort/rules/\(id.uuidString.lowercased())")
    }

    func fetchSortTrials() async throws -> [SortTrial] {
        let data = try await signedRequest(method: "GET", path: "/v1/mail-sort/trials")
        return try Self.makeDecoder().decode(SortTrialsResponse.self, from: data).trials
    }
}

/// Questions, the list of sorted out mails and the rules of the mail sorting. Nothing is kept
/// on the device: the server holds it, the app shows it and answers.
@MainActor
final class MailSortManager: ObservableObject {
    @Published private(set) var questions: [SortQuestion] = []
    @Published private(set) var sorted: [SortedMail] = []
    @Published private(set) var rules: [SortRule] = []
    @Published private(set) var trials: [String: Date] = [:]
    @Published private(set) var hasLoadedQuestions = false
    @Published var lastError: String?
    /// Mails whose answer or restore is on its way (buttons are disabled meanwhile).
    @Published private(set) var busy: Set<UUID> = []
    /// Short hint after an action, e.g. that the move happens with the next run.
    @Published var notice: String?

    private let client = ServerClient()

    var isRegistered: Bool { client.isRegistered }

    func refreshQuestions() async {
        guard client.isRegistered else { hasLoadedQuestions = true; return }
        do {
            questions = try await client.fetchSortQuestions()
            lastError = nil
        } catch {
            lastError = error.localizedDescription
        }
        hasLoadedQuestions = true
    }

    func refreshSorted() async {
        guard client.isRegistered else { return }
        do {
            sorted = try await client.fetchSorted()
            lastError = nil
        } catch {
            lastError = error.localizedDescription
        }
    }

    func refreshRules() async {
        guard client.isRegistered else { return }
        do {
            rules = try await client.fetchSortRules()
            lastError = nil
        } catch {
            lastError = error.localizedDescription
        }
    }

    func refreshTrials() async {
        guard client.isRegistered else { return }
        if let list = try? await client.fetchSortTrials() {
            trials = Dictionary(list.map { ($0.accountKey, $0.startedAt) }, uniquingKeysWith: { a, _ in a })
        }
    }

    /// The question leaves the list with an animation as soon as the server took the answer.
    func answer(_ question: SortQuestion, _ answer: SortAnswer) async {
        guard busy.insert(question.id).inserted else { return }
        defer { busy.remove(question.id) }
        do {
            let result = try await client.answerSortQuestion(id: question.id, answer: answer)
            // A sender or domain rule answers the other questions of the same sender as well.
            let answered = Set([question.id] + (result.alsoAnswered ?? []))
            withAnimation(.easeInOut(duration: 0.3)) {
                questions.removeAll { answered.contains($0.id) }
            }
            if let others = result.alsoAnswered, !others.isEmpty {
                notice = others.count == 1
                    ? "Eine weitere Mail dieses Absenders wurde gleich mit erledigt."
                    : "\(others.count) weitere Mails dieses Absenders wurden gleich mit erledigt."
            }
            if result.isPending {
                notice = "Die Antwort ist gespeichert. Verschoben wird beim nächsten Lauf des Servers."
            } else if (result.alsoAnswered ?? []).isEmpty {
                notice = nil
            }
            lastError = nil
        } catch {
            if case ServerError.http(409) = error {
                // Answered differently before (e.g. on another device): the list is stale.
                await refreshQuestions()
            }
            lastError = error.localizedDescription
        }
    }

    func restore(_ mail: SortedMail) async {
        guard busy.insert(mail.id).inserted else { return }
        defer { busy.remove(mail.id) }
        do {
            let result = try await client.restoreSorted(id: mail.id)
            await refreshSorted()
            notice = result.isPending
                ? "Die Mail kommt beim nächsten Lauf des Servers zurück in den Posteingang."
                : nil
            lastError = nil
        } catch {
            lastError = error.localizedDescription
        }
    }

    func deleteRule(_ rule: SortRule) async {
        do {
            try await client.deleteSortRule(id: rule.id)
            withAnimation { rules.removeAll { $0.id == rule.id } }
            lastError = nil
        } catch {
            lastError = error.localizedDescription
        }
    }
}
