import SwiftUI

/// Loads the knowledge base and applies the decisions of the user. Every change goes to the
/// server first and the data is read again afterwards, so the screen shows what the server uses.
@MainActor
final class KnowledgeManager: ObservableObject {
    @Published private(set) var entities: [KnowledgeEntity] = []
    @Published private(set) var suggestions: [KnowledgeSuggestion] = []
    @Published private(set) var isLoading = false
    @Published var lastError: String?

    private let client = ServerClient()

    func refresh(query: String = "", kind: String? = nil) async {
        guard client.isRegistered else {
            lastError = "Gerät ist noch nicht registriert (Einstellungen)."
            return
        }
        isLoading = true
        defer { isLoading = false }
        do {
            entities = try await client.fetchKnowledge(query: query, kind: kind)
            suggestions = try await client.fetchKnowledgeSuggestions()
            lastError = nil
        } catch {
            lastError = error.localizedDescription
        }
    }

    func detail(_ id: UUID) async -> KnowledgeDetail? {
        do {
            let found = try await client.fetchKnowledgeDetail(id: id)
            lastError = nil
            return found
        } catch {
            lastError = error.localizedDescription
            return nil
        }
    }

    /// Runs one change; the caller reads the data again.
    func perform(_ action: () async throws -> Void) async {
        do {
            try await action()
            lastError = nil
        } catch {
            lastError = error.localizedDescription
        }
    }

    func setState(_ id: UUID, state: String) async {
        await perform { try await self.client.setKnowledgeState(id: id, state: state) }
    }

    func delete(_ id: UUID) async {
        await perform { try await self.client.deleteKnowledge(id: id) }
    }

    func separate(_ id: UUID, spelling: String) async {
        await perform { try await self.client.separateKnowledge(id: id, spelling: spelling) }
    }

    func decide(_ suggestion: KnowledgeSuggestion, decision: String) async {
        await perform {
            try await self.client.decideKnowledge(suggestionID: suggestion.id, decision: decision)
        }
    }
}

/// "Wissensbasis": what VANTA knows about people, places, organizations, topics and events,
/// found in mails, news, calendar and timetable. Spellings can be separated, uncertain merges
/// are decided here, and entities can be silenced or deleted.
struct KnowledgeView: View {
    @StateObject private var manager = KnowledgeManager()
    @State private var query = ""
    @State private var kind: String?

    private let kinds: [(String?, String)] = [
        (nil, "Alle"), ("person", "Personen"), ("place", "Orte"),
        ("organization", "Organisationen"), ("topic", "Themen"), ("event", "Ereignisse"),
    ]

    var body: some View {
        List {
            if let error = manager.lastError {
                Section { Text(error).font(.footnote).foregroundStyle(.red) }
            }
            Section {
                Picker("Art", selection: $kind) {
                    ForEach(kinds, id: \.0) { Text($0.1).tag($0.0) }
                }
                .pickerStyle(.menu)
            }
            if !manager.suggestions.isEmpty {
                Section("Gehören diese zusammen?") {
                    ForEach(manager.suggestions) { suggestion in
                        SuggestionRow(suggestion: suggestion) { decision in
                            Task {
                                await manager.decide(suggestion, decision: decision)
                                await reload()
                            }
                        }
                    }
                }
            }
            Section("Einträge") {
                if manager.entities.isEmpty {
                    Text(manager.isLoading ? "Lade ..." : "Noch nichts erkannt.")
                        .foregroundStyle(.secondary)
                }
                ForEach(manager.entities) { entity in
                    NavigationLink {
                        KnowledgeDetailView(manager: manager, entityID: entity.id)
                    } label: {
                        HStack {
                            VStack(alignment: .leading) {
                                Text(entity.name)
                                    .foregroundStyle(entity.state == "muted" ? .secondary : .primary)
                                Text(KnowledgeNames.kind(entity.kind)
                                     + (entity.state == "muted" ? ", stummgeschaltet" : ""))
                                    .font(.caption).foregroundStyle(.secondary)
                            }
                            Spacer()
                            Text("\(entity.mentions)")
                                .font(.caption).foregroundStyle(.secondary)
                        }
                    }
                }
            }
        }
        .navigationTitle("Wissensbasis")
        .searchable(text: $query, prompt: "Name, Schreibweise oder Adresse")
        .task { await reload() }
        .refreshable { await reload() }
        .onChange(of: query) { _, _ in Task { await reload() } }
        .onChange(of: kind) { _, _ in Task { await reload() } }
    }

    private func reload() async {
        await manager.refresh(query: query.trimmingCharacters(in: .whitespaces), kind: kind)
    }
}

private struct SuggestionRow: View {
    let suggestion: KnowledgeSuggestion
    let decide: (String) -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text("\(suggestion.first.name) und \(suggestion.second.name)")
            Text("\(KnowledgeNames.kind(suggestion.first.kind)), Ähnlichkeit "
                 + String(format: "%.0f %%", suggestion.score * 100))
                .font(.caption).foregroundStyle(.secondary)
            HStack {
                Button("Zusammenführen") { decide("merge") }
                    .buttonStyle(.borderedProminent)
                Button("Getrennt lassen") { decide("reject") }
                    .buttonStyle(.bordered)
            }
        }
        .padding(.vertical, 2)
    }
}

/// "Was weiß VANTA über X": spellings, mentions, cross references with their reason.
struct KnowledgeDetailView: View {
    @ObservedObject var manager: KnowledgeManager
    let entityID: UUID
    @Environment(\.dismiss) private var dismiss
    @State private var detail: KnowledgeDetail?
    @State private var confirmDelete = false

    var body: some View {
        List {
            if let error = manager.lastError {
                Section { Text(error).font(.footnote).foregroundStyle(.red) }
            }
            if let detail {
                Section {
                    Text(detail.entity.name).font(.headline)
                    Text(KnowledgeNames.kind(detail.entity.kind)
                         + (detail.day.map { ", am \($0)" } ?? "")
                         + ", \(detail.entity.mentions) Erwähnungen")
                        .font(.caption).foregroundStyle(.secondary)
                }
                if !detail.links.isEmpty {
                    Section("Zusammenhänge") {
                        ForEach(detail.links) { link in Text(link.reason) }
                    }
                }
                if !detail.aliases.isEmpty || !detail.emails.isEmpty {
                    Section("Schreibweisen und Adressen") {
                        ForEach(detail.aliases + detail.emails, id: \.self) { spelling in
                            Text(spelling)
                                .swipeActions(edge: .trailing) {
                                    Button("Trennen") {
                                        Task {
                                            await manager.separate(entityID, spelling: spelling)
                                            await load()
                                        }
                                    }
                                    .tint(.orange)
                                }
                        }
                        Text("Nach links wischen trennt eine Schreibweise ab. Sie wird danach nicht mehr zusammengeführt.")
                            .font(.caption).foregroundStyle(.secondary)
                    }
                }
                if !detail.suggestions.isEmpty {
                    Section("Gehört vielleicht dazu") {
                        ForEach(detail.suggestions) { suggestion in
                            SuggestionRow(suggestion: suggestion) { decision in
                                Task {
                                    await manager.decide(suggestion, decision: decision)
                                    await load()
                                }
                            }
                        }
                    }
                }
                if !detail.related.isEmpty {
                    Section("Kommt vor zusammen mit") {
                        ForEach(detail.related) { related in
                            HStack {
                                Text(related.name)
                                Spacer()
                                Text("\(KnowledgeNames.kind(related.kind)), \(related.shared)x")
                                    .font(.caption).foregroundStyle(.secondary)
                            }
                        }
                    }
                }
                Section("Erwähnungen") {
                    ForEach(detail.mentions) { mention in
                        VStack(alignment: .leading) {
                            Text(mention.context.isEmpty ? mention.surface : mention.context)
                            Text("\(KnowledgeNames.source(mention.sourceType)), "
                                 + mention.seenAt.formatted(date: .abbreviated, time: .omitted)
                                 + ", als \(mention.surface)")
                                .font(.caption).foregroundStyle(.secondary)
                        }
                    }
                }
                Section {
                    Button(detail.entity.state == "muted" ? "Wieder nutzen" : "Stummschalten") {
                        Task {
                            await manager.setState(
                                entityID, state: detail.entity.state == "muted" ? "active" : "muted")
                            await load()
                        }
                    }
                    Button("Löschen", role: .destructive) { confirmDelete = true }
                } footer: {
                    Text("Stummgeschaltete Einträge bleiben, werden aber nicht mehr für Zusammenhänge genutzt. Gelöschte Einträge kommen nicht wieder.")
                }
            } else {
                Section { Text("Lade ...").foregroundStyle(.secondary) }
            }
        }
        .navigationTitle("Was VANTA weiß")
        .navigationBarTitleDisplayMode(.inline)
        .task { await load() }
        .confirmationDialog("Eintrag samt Erwähnungen und Zusammenhängen löschen?",
                            isPresented: $confirmDelete, titleVisibility: .visible) {
            Button("Löschen", role: .destructive) {
                Task {
                    await manager.delete(entityID)
                    dismiss()
                }
            }
        }
    }

    private func load() async {
        detail = await manager.detail(entityID)
    }
}
