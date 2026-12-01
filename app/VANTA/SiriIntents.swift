import AppIntents
import SwiftUI
import UIKit

// Siri commands (docs/SIRI.md). App Intents with an AppShortcutsProvider: Siri knows the
// phrases after the installation, no Shortcuts app and no Siri entitlement needed.
// Apple allows at most 10 App Shortcuts with phrases per app; every other command is an
// action in the Shortcuts app only. Every phrase contains the app name (Apple's rule).

// MARK: Parameters

enum BriefingKindOption: String, AppEnum {
    case latest, morning, `break`, evening

    static var typeDisplayRepresentation: TypeDisplayRepresentation = "Art des Briefings"
    static var caseDisplayRepresentations: [BriefingKindOption: DisplayRepresentation] = [
        .latest: "Neuestes", .morning: "Morgen", .break: "Pause", .evening: "Abend",
    ]
}

enum DayOption: String, AppEnum {
    case today, tomorrow

    static var typeDisplayRepresentation: TypeDisplayRepresentation = "Tag"
    static var caseDisplayRepresentations: [DayOption: DisplayRepresentation] = [
        .today: "Heute", .tomorrow: "Morgen",
    ]
}

// MARK: Settings and cache

/// Per command switch "only on an unlocked device" (default on for personal content) and a
/// short cache of the last answers, so Siri can say something on a slow connection.
/// Personal answers (health, mail, deadlines) are never cached on the device.
enum SiriSupport {
    static let timeout: Duration = .seconds(6)
    static let cacheMaxAge: TimeInterval = 6 * 3600
    private static let cacheKey = "siriAnswerCache"
    private static let lockKeyPrefix = "siriRequireUnlock."

    static func requiresUnlock(_ command: AssistantCommand) -> Bool {
        let key = lockKeyPrefix + command.rawValue
        guard UserDefaults.standard.object(forKey: key) != nil else { return command.isProtectedByDefault }
        return UserDefaults.standard.bool(forKey: key)
    }

    static func setRequiresUnlock(_ value: Bool, for command: AssistantCommand) {
        UserDefaults.standard.set(value, forKey: lockKeyPrefix + command.rawValue)
    }

    @MainActor
    static var deviceUnlocked: Bool { UIApplication.shared.isProtectedDataAvailable }

    private static func cacheName(_ command: AssistantCommand, _ query: [String: String]) -> String {
        command.rawValue + "?" + query.sorted { $0.key < $1.key }.map { "\($0.key)=\($0.value)" }.joined(separator: "&")
    }

    static func store(_ answer: AssistantAnswer, command: AssistantCommand, query: [String: String]) {
        guard !answer.protected, !command.isProtectedByDefault else { return }
        var all = load()
        all[cacheName(command, query)] = answer
        // Small on purpose: only the newest answers are kept.
        if all.count > 20, let oldest = all.min(by: { $0.value.generatedAt < $1.value.generatedAt })?.key {
            all[oldest] = nil
        }
        if let data = try? JSONEncoder().encode(all) { UserDefaults.standard.set(data, forKey: cacheKey) }
    }

    static func cached(command: AssistantCommand, query: [String: String]) -> AssistantAnswer? {
        guard let answer = load()[cacheName(command, query)],
              Date().timeIntervalSince(answer.generatedAt) < cacheMaxAge else { return nil }
        return answer
    }

    private static func load() -> [String: AssistantAnswer] {
        guard let data = UserDefaults.standard.data(forKey: cacheKey) else { return [:] }
        return (try? JSONDecoder().decode([String: AssistantAnswer].self, from: data)) ?? [:]
    }

    /// Answer in a few seconds, otherwise the cached one with a hint on its age.
    static func answer(_ command: AssistantCommand, query: [String: String] = [:]) async -> (text: String, answer: AssistantAnswer?) {
        if requiresUnlock(command), !(await deviceUnlocked) {
            return ("Bitte entsperre zuerst dein iPhone. Diese Antwort enthält persönliche Inhalte.", nil)
        }
        let client = ServerClient()
        do {
            let fresh = try await withThrowingTaskGroup(of: AssistantAnswer.self) { group in
                group.addTask { try await client.fetchAssistant(command, query: query) }
                group.addTask {
                    try await Task.sleep(for: timeout)
                    throw ServerError.unreachable("Zeitlimit")
                }
                defer { group.cancelAll() }
                guard let first = try await group.next() else { throw ServerError.badResponse }
                return first
            }
            store(fresh, command: command, query: query)
            return (fresh.speech, fresh)
        } catch {
            if let old = cached(command: command, query: query) {
                let minutes = max(1, Int(Date().timeIntervalSince(old.generatedAt) / 60))
                let age = minutes < 90 ? "\(minutes) Minuten" : "\(minutes / 60) Stunden"
                return ("Der Server antwortet gerade nicht. Stand vor \(age). \(old.speech)", old)
            }
            return ("VANTA erreicht den Server gerade nicht. Bitte versuche es später noch einmal.", nil)
        }
    }
}

// MARK: Snippet

struct AssistantSnippet: View {
    let answer: AssistantAnswer

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text(answer.card.title).font(.headline)
            ForEach(answer.card.lines, id: \.self) { Text($0).font(.subheadline) }
        }
        .padding()
    }
}

private func result(_ command: AssistantCommand, query: [String: String] = [:]) async
    -> some IntentResult & ProvidesDialog & ShowsSnippetView
{
    let (text, answer) = await SiriSupport.answer(command, query: query)
    return .result(dialog: IntentDialog(stringLiteral: text)) {
        if let answer { AssistantSnippet(answer: answer) } else { Text(text).padding() }
    }
}

// MARK: Intents (one per command)

struct ImportantIntent: AppIntent {
    static var title: LocalizedStringResource = "Was ist wichtig"
    static var description = IntentDescription("Die drei wichtigsten ungelesenen Punkte.")
    func perform() async throws -> some IntentResult & ProvidesDialog & ShowsSnippetView { await result(.important) }
}

struct TodayIntent: AppIntent {
    static var title: LocalizedStringResource = "Tagesüberblick heute"
    static var description = IntentDescription("Was heute ansteht.")
    func perform() async throws -> some IntentResult & ProvidesDialog & ShowsSnippetView { await result(.today) }
}

struct TomorrowIntent: AppIntent {
    static var title: LocalizedStringResource = "Tagesüberblick morgen"
    static var description = IntentDescription("Vorschau auf morgen.")
    func perform() async throws -> some IntentResult & ProvidesDialog & ShowsSnippetView { await result(.tomorrow) }
}

struct ReviewIntent: AppIntent {
    static var title: LocalizedStringResource = "Wie war mein Tag"
    static var description = IntentDescription("Rückblick auf den Tag.")
    func perform() async throws -> some IntentResult & ProvidesDialog & ShowsSnippetView { await result(.review) }
}

struct WhatsNewIntent: AppIntent {
    static var title: LocalizedStringResource = "Gibt es Neues"
    static var description = IntentDescription("Die neuesten ungelesenen Karten.")
    func perform() async throws -> some IntentResult & ProvidesDialog & ShowsSnippetView { await result(.whatsNew) }
}

struct BriefingIntent: AppIntent {
    static var title: LocalizedStringResource = "Briefing vorlesen"
    static var description = IntentDescription("Übersicht des aktuellen Briefings, danach auf Wunsch die Abschnitte.")

    @Parameter(title: "Art", default: .latest) var kind: BriefingKindOption

    func perform() async throws -> some IntentResult & ProvidesDialog & ShowsSnippetView {
        await result(.briefing, query: kind == .latest ? [:] : ["kind": kind.rawValue])
    }
}

/// Follow-up "Mehr Details?": reads the sections of the briefing.
struct BriefingDetailsIntent: AppIntent {
    static var title: LocalizedStringResource = "Briefing im Detail"
    static var description = IntentDescription("Liest die Abschnitte des Briefings vor.")

    @Parameter(title: "Art", default: .latest) var kind: BriefingKindOption

    func perform() async throws -> some IntentResult & ProvidesDialog & ShowsSnippetView {
        let query = kind == .latest ? [:] : ["kind": kind.rawValue]
        let (text, answer) = await SiriSupport.answer(.briefing, query: query)
        let spoken = answer?.more ?? text
        return .result(dialog: IntentDialog(stringLiteral: spoken)) {
            if let answer { AssistantSnippet(answer: answer) } else { Text(text).padding() }
        }
    }
}

struct NewsIntent: AppIntent {
    static var title: LocalizedStringResource = "Nachrichten"
    static var description = IntentDescription("Schlagzeilen nach deinem Interessenprofil, auf Wunsch zu einem Thema.")

    @Parameter(title: "Thema") var topic: String?

    func perform() async throws -> some IntentResult & ProvidesDialog & ShowsSnippetView {
        let trimmed = topic?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        return await result(.news, query: trimmed.isEmpty ? [:] : ["topic": String(trimmed.prefix(60))])
    }
}

struct TimetableIntent: AppIntent {
    static var title: LocalizedStringResource = "Stundenplan"
    static var description = IntentDescription("Stunden, Ausfälle und Vertretungen.")

    @Parameter(title: "Tag", default: .today) var day: DayOption

    func perform() async throws -> some IntentResult & ProvidesDialog & ShowsSnippetView {
        await result(.timetable, query: ["day": day.rawValue])
    }
}

struct NextEventIntent: AppIntent {
    static var title: LocalizedStringResource = "Nächster Termin"
    static var description = IntentDescription("Nächster Termin oder nächste Stunde.")
    func perform() async throws -> some IntentResult & ProvidesDialog & ShowsSnippetView { await result(.nextEvent) }
}

struct DeadlinesIntent: AppIntent {
    static var title: LocalizedStringResource = "Fristen"
    static var description = IntentDescription("Anstehende Fristen der nächsten sieben Tage.")
    func perform() async throws -> some IntentResult & ProvidesDialog & ShowsSnippetView { await result(.deadlines) }
}

struct ImportantMailsIntent: AppIntent {
    static var title: LocalizedStringResource = "Wichtige Mails"
    static var description = IntentDescription("Mails mit Handlung und von der Wichtig-Liste.")
    func perform() async throws -> some IntentResult & ProvidesDialog & ShowsSnippetView { await result(.importantMails) }
}

struct SortedOutIntent: AppIntent {
    static var title: LocalizedStringResource = "Aussortiert"
    static var description = IntentDescription("Heute aussortierte Mails und offene Fragen.")
    func perform() async throws -> some IntentResult & ProvidesDialog & ShowsSnippetView { await result(.sortedOut) }
}

struct FitnessIntent: AppIntent {
    static var title: LocalizedStringResource = "Wie fit bin ich"
    static var description = IntentDescription("Erkenntnisse zu Schlaf, Erholung und Ruhepuls, ohne Diagnose.")
    func perform() async throws -> some IntentResult & ProvidesDialog & ShowsSnippetView { await result(.fitness) }
}

struct HealthWeekIntent: AppIntent {
    static var title: LocalizedStringResource = "Gesundheit diese Woche"
    static var description = IntentDescription("Wochentrend und aktuelle Erkenntnisse.")
    func perform() async throws -> some IntentResult & ProvidesDialog & ShowsSnippetView { await result(.healthWeek) }
}

struct StatusIntent: AppIntent {
    static var title: LocalizedStringResource = "VANTA Status"
    static var description = IntentDescription("Serververbindung, Quellen und Gültigkeit der App-Signatur.")

    func perform() async throws -> some IntentResult & ProvidesDialog & ShowsSnippetView {
        let (text, answer) = await SiriSupport.answer(.status)
        var spoken = text
        if let expiry = AppSignature.expiresAt {
            let formatter = DateFormatter()
            formatter.locale = Locale(identifier: "de_DE")
            formatter.dateFormat = "d. MMMM"
            spoken += " Die App-Signatur ist gültig bis \(formatter.string(from: expiry))."
        }
        return .result(dialog: IntentDialog(stringLiteral: spoken)) {
            if let answer { AssistantSnippet(answer: answer) } else { Text(text).padding() }
        }
    }
}

// MARK: App Shortcuts (the 10 with phrases)

struct VantaShortcuts: AppShortcutsProvider {
    static var appShortcuts: [AppShortcut] {
        AppShortcut(
            intent: ImportantIntent(),
            phrases: [
                "Was ist wichtig in \(.applicationName)",
                "\(.applicationName), was muss ich wissen",
                "Was ist wichtig bei \(.applicationName)",
            ],
            shortTitle: "Was ist wichtig", systemImageName: "exclamationmark.circle")
        AppShortcut(
            intent: TodayIntent(),
            phrases: [
                "Was steht heute an in \(.applicationName)",
                "Wie sieht mein Tag aus mit \(.applicationName)",
                "Tagesüberblick von \(.applicationName)",
            ],
            shortTitle: "Heute", systemImageName: "calendar")
        AppShortcut(
            intent: ReviewIntent(),
            phrases: [
                "Wie war mein Tag mit \(.applicationName)",
                "\(.applicationName) Tagesrückblick",
            ],
            shortTitle: "Tagesrückblick", systemImageName: "moon")
        AppShortcut(
            intent: WhatsNewIntent(),
            phrases: [
                "Gibt es was Neues in \(.applicationName)",
                "Was gibt es Neues bei \(.applicationName)",
            ],
            shortTitle: "Gibt es Neues", systemImageName: "sparkles")
        AppShortcut(
            intent: BriefingIntent(),
            phrases: [
                "Lies mein Briefing vor mit \(.applicationName)",
                "\(.applicationName) Briefing",
                "Briefing von \(.applicationName)",
            ],
            shortTitle: "Briefing", systemImageName: "sun.max")
        AppShortcut(
            intent: NewsIntent(),
            phrases: [
                "Nachrichten von \(.applicationName)",
                "Was gibt es Neues in der Welt mit \(.applicationName)",
            ],
            shortTitle: "Nachrichten", systemImageName: "newspaper")
        AppShortcut(
            intent: TimetableIntent(),
            phrases: [
                "Wie ist mein Stundenplan in \(.applicationName)",
                "Fällt heute was aus in \(.applicationName)",
            ],
            shortTitle: "Stundenplan", systemImageName: "graduationcap")
        AppShortcut(
            intent: ImportantMailsIntent(),
            phrases: [
                "Habe ich wichtige Mails in \(.applicationName)",
                "Wichtige Mails in \(.applicationName)",
            ],
            shortTitle: "Wichtige Mails", systemImageName: "envelope.badge")
        AppShortcut(
            intent: FitnessIntent(),
            phrases: [
                "Wie fit bin ich laut \(.applicationName)",
                "Wie habe ich geschlafen mit \(.applicationName)",
            ],
            shortTitle: "Wie fit bin ich", systemImageName: "heart")
        AppShortcut(
            intent: StatusIntent(),
            phrases: [
                "\(.applicationName) Status",
                "Läuft \(.applicationName)",
            ],
            shortTitle: "Status", systemImageName: "checkmark.seal")
    }
}

// MARK: Settings

/// Per command switch "only on an unlocked device" for the commands with personal content.
struct SiriSettingsSection: View {
    @State private var values: [String: Bool] = Dictionary(
        uniqueKeysWithValues: AssistantCommand.allCases.map { ($0.rawValue, SiriSupport.requiresUnlock($0)) })

    var body: some View {
        Section {
            ForEach(AssistantCommand.allCases.filter(\.isProtectedByDefault)) { command in
                Toggle(command.title, isOn: Binding(
                    get: { values[command.rawValue] ?? true },
                    set: { values[command.rawValue] = $0; SiriSupport.setRequiresUnlock($0, for: command) }))
            }
        } header: {
            Text("Siri: nur bei entsperrtem iPhone")
        } footer: {
            Text("Siri spricht laut. Diese Antworten mit persönlichen Inhalten gibt es standardmäßig nur bei entsperrtem iPhone. Nichts davon geht an Apple außer dem gesprochenen Befehl.")
        }
    }
}
