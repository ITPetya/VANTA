import SwiftUI

/// Loads and changes the important list. Every change goes to the server first and the list is
/// read again afterwards, so the screen always shows what the server uses.
@MainActor
final class ImportantManager: ObservableObject {
    @Published private(set) var entries: [ImportantEntry] = []
    @Published private(set) var suggestions: [ImportantSuggestion] = []
    @Published private(set) var isLoading = false
    @Published var lastError: String?

    private let client = ServerClient()

    func refresh() async {
        guard client.isRegistered else {
            lastError = "Gerät ist noch nicht registriert (Einstellungen)."
            return
        }
        isLoading = true
        defer { isLoading = false }
        do {
            entries = try await client.fetchImportant()
            suggestions = try await client.fetchImportantSuggestions()
            lastError = nil
        } catch {
            lastError = error.localizedDescription
        }
    }

    private func run(_ work: () async throws -> Void) async {
        do {
            try await work()
        } catch {
            lastError = error.localizedDescription
        }
        await refresh()
    }

    func add(kind: String, level: String, name: String, addresses: [String], domain: String) async {
        await run {
            try await client.addImportant(
                kind: kind, level: level, name: name, addresses: addresses, domain: domain)
        }
    }

    func change(_ entry: ImportantEntry, level: String) async {
        await run { try await client.changeImportant(entry, level: level) }
    }

    func remove(_ entry: ImportantEntry) async {
        await run { try await client.removeImportant(id: entry.id) }
    }

    func confirm(_ suggestion: ImportantSuggestion, level: String) async {
        await run { try await client.confirmImportantSuggestion(id: suggestion.id, level: level) }
    }

    func dismiss(_ suggestion: ImportantSuggestion) async {
        await run { try await client.dismissImportantSuggestion(id: suggestion.id) }
    }
}

/// "Wichtige Personen": mails of these senders are always shown on top and never sorted out;
/// with "Sofort melden" the app also announces a new mail at the next wake-up or opening.
struct ImportantView: View {
    @StateObject private var manager = ImportantManager()
    @State private var showAdd = false

    var body: some View {
        List {
            if let error = manager.lastError {
                Section { Text(error).font(.footnote).foregroundStyle(.red) }
            }
            Section {
                Text("Mails dieser Personen stehen immer oben und werden nie aussortiert. Bei "
                     + "\"Sofort melden\" holt die App neue Mails beim nächsten Aufwecken oder "
                     + "Öffnen und zeigt \"Neue wichtige Mail\". Das ist noch keine echte "
                     + "Push-Meldung.")
                    .font(.footnote).foregroundStyle(.secondary)
            }
            if !manager.suggestions.isEmpty {
                Section("Vorschläge") {
                    ForEach(manager.suggestions) { suggestion in
                        suggestionRow(suggestion)
                    }
                }
            }
            Section("Liste") {
                if manager.entries.isEmpty {
                    Text(manager.isLoading ? "Lade ..." : "Noch niemand eingetragen.")
                        .foregroundStyle(.secondary)
                }
                ForEach(manager.entries) { entry in
                    entryRow(entry)
                }
            }
        }
        .navigationTitle("Wichtige Personen")
        .toolbar {
            ToolbarItem(placement: .topBarTrailing) {
                Button { showAdd = true } label: { Image(systemName: "plus") }
                    .accessibilityLabel("Hinzufügen")
            }
        }
        .sheet(isPresented: $showAdd) { AddImportantView(manager: manager) }
        .task { await manager.refresh() }
        .refreshable { await manager.refresh() }
    }

    private func entryRow(_ entry: ImportantEntry) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            Text(entry.title).font(.body)
            if !entry.subtitle.isEmpty && entry.subtitle != entry.title {
                Text(entry.subtitle).font(.caption).foregroundStyle(.secondary)
            }
            Picker("Stufe", selection: Binding(
                get: { entry.level },
                set: { level in Task { await manager.change(entry, level: level) } }
            )) {
                Text("Sofort melden").tag("immediate")
                Text("Nur hervorheben").tag("highlight")
            }
            .pickerStyle(.segmented)
        }
        .swipeActions(edge: .trailing) {
            Button("Entfernen", role: .destructive) { Task { await manager.remove(entry) } }
        }
    }

    private func suggestionRow(_ suggestion: ImportantSuggestion) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            Text(suggestion.title).font(.body)
            Text(suggestion.address).font(.caption).foregroundStyle(.secondary)
            Text(suggestion.reasonText).font(.caption).foregroundStyle(.secondary)
            HStack {
                Button("Sofort melden") { Task { await manager.confirm(suggestion, level: "immediate") } }
                Button("Hervorheben") { Task { await manager.confirm(suggestion, level: "highlight") } }
                Spacer()
                Button("Nein", role: .destructive) { Task { await manager.dismiss(suggestion) } }
            }
            .buttonStyle(.bordered)
            .font(.footnote)
        }
    }
}

/// Add an address, a person (name with several addresses) or a whole domain by hand.
struct AddImportantView: View {
    @ObservedObject var manager: ImportantManager
    @Environment(\.dismiss) private var dismiss
    @State private var kind = "address"
    @State private var level = "highlight"
    @State private var name = ""
    @State private var addressText = ""
    @State private var domain = ""

    var body: some View {
        NavigationStack {
            Form {
                Picker("Art", selection: $kind) {
                    Text("Adresse").tag("address")
                    Text("Person").tag("person")
                    Text("Domain").tag("domain")
                }
                .pickerStyle(.segmented)
                if kind == "person" {
                    TextField("Name", text: $name)
                }
                if kind == "domain" {
                    TextField("Domain, z. B. schule.example", text: $domain)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                } else {
                    TextField(kind == "person" ? "Adressen, durch Komma getrennt" : "Adresse",
                              text: $addressText)
                        .keyboardType(.emailAddress)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                }
                Picker("Stufe", selection: $level) {
                    Text("Sofort melden").tag("immediate")
                    Text("Nur hervorheben").tag("highlight")
                }
            }
            .navigationTitle("Hinzufügen")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) { Button("Abbrechen") { dismiss() } }
                ToolbarItem(placement: .confirmationAction) {
                    Button("Hinzufügen") {
                        let addresses = addressText.split(separator: ",")
                            .map { $0.trimmingCharacters(in: .whitespaces) }
                            .filter { !$0.isEmpty }
                        Task {
                            await manager.add(
                                kind: kind, level: level,
                                name: kind == "person" ? name : "",
                                addresses: kind == "domain" ? [] : addresses,
                                domain: kind == "domain" ? domain : "")
                        }
                        dismiss()
                    }
                }
            }
        }
    }
}

/// Announces new mails of "report at once" entries as a neutral local notice. The server
/// creates each alert once; the app confirms it after showing it, so it is not shown twice.
/// Called whenever the app fetches (wake-up by iOS, opening). Real push stays open.
enum ImportantAlertNotifier {
    private static let notifiedKey = "notifiedImportantMailIDs"
    private static let notifiedCap = 200

    @MainActor
    static func announce(client: ServerClient, notifications: NotificationManager) async {
        guard client.isRegistered else { return }
        guard let alerts = try? await client.fetchImportantAlerts(), !alerts.isEmpty else { return }
        let defaults = UserDefaults.standard
        var notified = defaults.stringArray(forKey: notifiedKey) ?? []
        var done: [UUID] = []
        for alert in alerts {
            let key = alert.mailId.uuidString.lowercased()
            if notified.contains(key) {
                done.append(alert.mailId)  // shown before, only the confirmation was missing
                continue
            }
            if await notifications.postImportantMailNotification(mailID: alert.mailId) {
                notified.append(key)
                done.append(alert.mailId)
            }
        }
        defaults.set(Array(notified.suffix(notifiedCap)), forKey: notifiedKey)
        if !done.isEmpty { try? await client.acknowledgeImportantAlerts(done) }
    }
}
