import SwiftUI

/// Loads and changes the interest profile. Every change goes to the server first and the list
/// is read again afterwards, so the screen always shows what the server uses.
@MainActor
final class InterestsManager: ObservableObject {
    @Published private(set) var profile: InterestProfile?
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
            profile = try await client.fetchInterests()
            lastError = nil
        } catch {
            lastError = error.localizedDescription
        }
    }

    func set(topic: String, state: String) async {
        do {
            try await client.setInterest(topic: topic, state: state)
        } catch {
            lastError = error.localizedDescription
        }
        await refresh()
    }

    func remove(_ topic: InterestTopic) async {
        guard let id = topic.choiceId else { return }
        do {
            try await client.removeInterest(choiceID: id)
        } catch {
            lastError = error.localizedDescription
        }
        await refresh()
    }
}

/// "Interessen": what VANTA has learned about the topics that matter to the user. Topics can
/// be added (fixed, never fade), silenced or removed again.
struct InterestsView: View {
    @StateObject private var manager = InterestsManager()
    @State private var newTopic = ""

    var body: some View {
        List {
            if let error = manager.lastError {
                Section { Text(error).font(.footnote).foregroundStyle(.red) }
            }
            if let profile = manager.profile {
                Section("Zusammenfassung") {
                    Text(profile.summary.isEmpty
                         ? "Noch keine Zusammenfassung. Sie entsteht nachts, sobald VANTA Themen gelernt hat."
                         : profile.summary)
                        .foregroundStyle(profile.summary.isEmpty ? .secondary : .primary)
                    if let at = profile.computedAt {
                        Text("Berechnet: \(at.formatted(date: .abbreviated, time: .shortened)). "
                             + "Gewichte halbieren sich nach \(profile.halfLifeDays) Tagen.")
                            .font(.caption).foregroundStyle(.secondary)
                    }
                }
                Section("Thema hinzufügen") {
                    HStack {
                        TextField("z. B. Segeln", text: $newTopic)
                            .textInputAutocapitalization(.never)
                            .autocorrectionDisabled()
                            .submitLabel(.done)
                            .onSubmit(add)
                        Button("Hinzufügen", action: add)
                            .disabled(newTopic.trimmingCharacters(in: .whitespaces).isEmpty)
                    }
                    Text("Festgelegte Themen verfallen nie.").font(.caption).foregroundStyle(.secondary)
                }
                topicSection("Festgelegt", state: "pinned", in: profile)
                topicSection("Gelernt", state: "learned", in: profile)
                topicSection("Stummgeschaltet", state: "muted", in: profile)
            } else {
                Section {
                    Text(manager.isLoading ? "Lade ..." : "Noch kein Profil geladen.")
                        .foregroundStyle(.secondary)
                }
            }
        }
        .navigationTitle("Interessen")
        .task { await manager.refresh() }
        .refreshable { await manager.refresh() }
    }

    private func add() {
        let topic = newTopic.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !topic.isEmpty else { return }
        newTopic = ""
        Task { await manager.set(topic: topic, state: "pinned") }
    }

    @ViewBuilder
    private func topicSection(_ title: String, state: String, in profile: InterestProfile) -> some View {
        let topics = profile.topics.filter { $0.state == state }
        if !topics.isEmpty {
            Section(title) {
                ForEach(topics) { topic in
                    HStack {
                        Text(topic.topic)
                        Spacer()
                        if state == "learned" {
                            Text(String(format: "%.1f", topic.weight))
                                .font(.caption).foregroundStyle(.secondary)
                        }
                    }
                    .swipeActions(edge: .trailing) {
                        switch state {
                        case "learned":
                            Button("Stumm") { Task { await manager.set(topic: topic.topic, state: "muted") } }
                                .tint(.orange)
                        case "pinned":
                            Button("Entfernen", role: .destructive) { Task { await manager.remove(topic) } }
                            Button("Stumm") { Task { await manager.set(topic: topic.topic, state: "muted") } }
                                .tint(.orange)
                        default:
                            Button("Wieder nutzen") { Task { await manager.remove(topic) } }
                                .tint(.green)
                        }
                    }
                }
            }
        }
    }
}
