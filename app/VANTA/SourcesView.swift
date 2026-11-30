import SwiftUI

/// "Quellen": all data sources of the user. Server sources (mail, Untis, news, WHOOP) are
/// set up here, the sources of the app itself (Apple Health, calendar) only show their
/// permission. Passwords are never shown again and never stored in the app.
struct SourcesView: View {
    @ObservedObject var health: HealthKitManager
    @ObservedObject var calendar: CalendarManager
    @StateObject private var manager = SourcesManager()
    @Environment(\.scenePhase) private var scenePhase
    @State private var adding: AddKind?

    enum AddKind: String, Identifiable {
        case mail, untis, news, whoop
        var id: String { rawValue }
    }

    var body: some View {
        List {
            if let error = manager.lastError {
                Section { Text(error).font(.footnote).foregroundStyle(.red) }
            }
            Section("Server") {
                if manager.sources.isEmpty {
                    Text(manager.isLoading ? "Lade ..." : "Noch keine Quelle eingerichtet.")
                        .foregroundStyle(.secondary)
                }
                ForEach(manager.sources) { source in
                    NavigationLink {
                        SourceDetailView(manager: manager, sourceKey: source.key)
                    } label: {
                        SourceRow(source: source)
                    }
                }
            }
            Section("Hinzufügen") {
                Button("Mail (IMAP)", systemImage: "envelope") { adding = .mail }
                if manager.source(kind: SourceKindName.untis) == nil {
                    Button("Untis (Stundenplan)", systemImage: "graduationcap") { adding = .untis }
                }
                Button(
                    manager.source(kind: SourceKindName.rss) == nil ? "Nachrichten" : "Nachrichten-Feeds ändern",
                    systemImage: "newspaper") { adding = .news }
                if manager.source(kind: SourceKindName.whoop) == nil {
                    Button("WHOOP", systemImage: "waveform.path.ecg") { adding = .whoop }
                }
            }
            Section("Auf diesem iPhone") {
                LabeledContent("Apple Health") {
                    if !health.isAvailable { Text("nicht verfügbar").foregroundStyle(.secondary) }
                    else if health.needsAuthorization { Text("Berechtigung fehlt").foregroundStyle(.orange) }
                    else { Text("erlaubt").foregroundStyle(.green) }
                }
                LabeledContent("Kalender") {
                    Text(calendar.authorized ? "erlaubt" : "Berechtigung fehlt")
                        .foregroundStyle(calendar.authorized ? .green : .orange)
                }
                if calendar.canAsk {
                    Button("Kalenderzugriff erlauben", systemImage: "calendar") {
                        Task { await calendar.requestAccess() }
                    }
                }
                Button("iOS-Einstellungen öffnen", systemImage: "gearshape") {
                    if let url = URL(string: UIApplication.openSettingsURLString) {
                        UIApplication.shared.open(url)
                    }
                }
                Text("Ob Apple Health Lesezugriff erteilt wurde, verrät iOS nicht sicher. Bei dauerhaft leeren Werten dort unter Gesundheit > Datenzugriff prüfen.")
                    .font(.footnote).foregroundStyle(.secondary)
            }
        }
        .navigationTitle("Quellen")
        .refreshable { await manager.refresh() }
        .task { await manager.refresh() }
        // After the WHOOP login in the browser.
        .onChange(of: scenePhase) { _, phase in
            if phase == .active { Task { await manager.refresh() } }
        }
        .sheet(item: $adding) { kind in
            NavigationStack {
                switch kind {
                case .mail: MailFormView(manager: manager, existing: nil)
                case .untis: UntisFormView(manager: manager, existing: nil)
                case .news: NewsFormView(manager: manager)
                case .whoop: WhoopConnectView(manager: manager)
                }
            }
        }
    }
}

struct SourceRow: View {
    let source: ServerSource

    var body: some View {
        HStack {
            Image(systemName: SourceKindName.symbol(source.kind)).frame(width: 28)
            VStack(alignment: .leading, spacing: 2) {
                Text(source.name)
                Text(SourceKindName.title(source.kind)).font(.caption).foregroundStyle(.secondary)
                if let last = source.lastSuccessAt {
                    HStack(spacing: 4) {
                        Text("Letzter Abruf")
                        Text(last, style: .relative)
                    }
                    .font(.caption).foregroundStyle(.secondary)
                }
                if source.isProblem, let error = source.lastError {
                    Text(error).font(.caption).foregroundStyle(.red).lineLimit(2)
                }
            }
            Spacer()
            Text(source.statusText)
                .font(.caption.bold())
                .foregroundStyle(source.isHealthy ? .green : (source.isProblem ? .red : .secondary))
        }
    }
}

struct SourceDetailView: View {
    @ObservedObject var manager: SourcesManager
    @StateObject private var sort = MailSortManager()
    @StateObject private var cleanup = MailCleanupManager()
    let sourceKey: String
    @Environment(\.dismiss) private var dismiss
    @Environment(\.openURL) private var openURL
    @State private var testing = false
    @State private var testResult: CheckResult?
    @State private var askDelete = false
    @State private var editing = false

    private var source: ServerSource? { manager.sources.first { $0.key == sourceKey } }

    var body: some View {
        Group {
            if let source {
                List {
                    Section {
                        SourceRow(source: source)
                        if let error = source.lastError {
                            Text(error).font(.footnote).foregroundStyle(.red)
                        }
                    }
                    if source.kind == SourceKindName.mail || source.kind == SourceKindName.untis {
                        Section("Passwort") {
                            Text(source.hasSecret ? "gesetzt" : "nicht gesetzt")
                                .foregroundStyle(source.hasSecret ? Color.primary : Color.red)
                        }
                    }
                    if source.kind == SourceKindName.mail {
                        MailSortSettingsSection(sources: manager, sort: sort, source: source)
                        MailCleanupSection(cleanup: cleanup, source: source)
                    }
                    Section {
                        Toggle("Aktiv", isOn: Binding(
                            get: { source.active },
                            set: { value in Task { await manager.setActive(source, active: value) } }))
                        if source.kind == SourceKindName.whoop {
                            Button("Erneut mit WHOOP verbinden") {
                                Task { await manager.startWhoop { openURL($0) } }
                            }
                        } else {
                            Button("Ändern") { editing = true }
                            Button(testing ? "Teste ..." : "Verbindung testen") {
                                Task {
                                    testing = true
                                    testResult = await manager.test(key: source.key)
                                    testing = false
                                }
                            }
                            .disabled(testing)
                        }
                        if let testResult {
                            Label(testResult.message, systemImage: testResult.ok ? "checkmark.circle.fill" : "xmark.circle.fill")
                                .foregroundStyle(testResult.ok ? .green : .red)
                        }
                    }
                    Section {
                        Button("Löschen", role: .destructive) { askDelete = true }
                    }
                }
                .navigationTitle(source.name)
                .confirmationDialog(
                    "\(source.name) löschen?", isPresented: $askDelete, titleVisibility: .visible
                ) {
                    Button("Löschen, bisherige Daten behalten") { delete(source, data: false) }
                    Button("Löschen und bisherige Daten entfernen", role: .destructive) {
                        delete(source, data: true)
                    }
                    Button("Abbrechen", role: .cancel) {}
                } message: {
                    Text("Zugangsdaten werden in jedem Fall gelöscht. Vorher wird Face ID oder der Code abgefragt.")
                }
                .sheet(isPresented: $editing) {
                    NavigationStack {
                        if source.kind == SourceKindName.mail {
                            MailFormView(manager: manager, existing: source)
                        } else if source.kind == SourceKindName.untis {
                            UntisFormView(manager: manager, existing: source)
                        } else {
                            NewsFormView(manager: manager)
                        }
                    }
                }
            } else {
                Text("Quelle nicht mehr vorhanden.").foregroundStyle(.secondary)
            }
        }
    }

    private func delete(_ source: ServerSource, data: Bool) {
        Task { if await manager.delete(source, deleteData: data) { dismiss() } }
    }
}

// MARK: Forms

/// Shared result display of the forms.
struct OutcomeView: View {
    let outcome: SaveOutcome?

    var body: some View {
        if let outcome {
            Label(
                outcome.message,
                systemImage: outcome.testPassed ? "checkmark.circle.fill" : "exclamationmark.triangle.fill")
                .foregroundStyle(outcome.testPassed ? .green : .red)
        }
    }
}

struct MailFormView: View {
    @ObservedObject var manager: SourcesManager
    let existing: ServerSource?
    @Environment(\.dismiss) private var dismiss
    @Environment(\.openURL) private var openURL
    @State private var preset = MailPreset.all[0]
    @State private var name = ""
    @State private var host = ""
    @State private var user = ""
    @State private var password = ""
    @State private var folders = "INBOX"
    @State private var keepOnFailure = false
    @State private var busy = false
    @State private var outcome: SaveOutcome?

    private var folderList: [String] {
        folders.split(separator: ",").map { $0.trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty }
    }
    private var valid: Bool {
        !host.isEmpty && !user.isEmpty && !folderList.isEmpty
            && (existing != nil || !password.isEmpty)
    }

    var body: some View {
        Form {
            if existing == nil {
                Section("Anbieter") {
                    Picker("Vorlage", selection: $preset) {
                        ForEach(MailPreset.all) { Text($0.title).tag($0) }
                    }
                    .onChange(of: preset) { _, new in if !new.host.isEmpty { host = new.host } }
                    if let url = preset.appPasswordURL {
                        Text("\(preset.title) verlangt ein App-Passwort, nicht das normale Passwort.")
                            .font(.footnote)
                        Button("Anleitung zum App-Passwort") { openURL(url) }
                    }
                }
            }
            Section("Postfach") {
                TextField("Name (z. B. Privat)", text: $name)
                TextField("IMAP-Server", text: $host)
                    .keyboardType(.URL).textInputAutocapitalization(.never).autocorrectionDisabled()
                TextField("Benutzer", text: $user)
                    .keyboardType(.emailAddress).textInputAutocapitalization(.never).autocorrectionDisabled()
                SecureField(existing == nil ? "Passwort" : "Neues Passwort (leer lassen: unverändert)", text: $password)
                if let existing {
                    Text(existing.hasSecret ? "Passwort ist gesetzt und wird nicht angezeigt." : "Passwort fehlt.")
                        .font(.footnote).foregroundStyle(.secondary)
                }
                TextField("Ordner, durch Komma getrennt", text: $folders)
                    .textInputAutocapitalization(.never).autocorrectionDisabled()
                Text("Nur lesend, Port 993 (TLS). Das Passwort geht einmal signiert an den Server und wird in der App nicht gespeichert.")
                    .font(.footnote).foregroundStyle(.secondary)
            }
            if existing == nil {
                Section { Toggle("Auch bei fehlgeschlagenem Test speichern", isOn: $keepOnFailure) }
            }
            Section {
                Button(busy ? "Speichere und teste ..." : (existing == nil ? "Testen und speichern" : "Speichern und testen")) {
                    save()
                }
                .disabled(!valid || busy)
                OutcomeView(outcome: outcome)
            }
        }
        .navigationTitle(existing == nil ? "Mail hinzufügen" : "Mail ändern")
        .toolbar { ToolbarItem(placement: .cancellationAction) { Button("Schließen") { dismiss() } } }
        .onAppear {
            guard let existing else { return }
            let s = existing.stringSettings
            name = existing.name; host = s.host; user = s.user; folders = s.folders.joined(separator: ", ")
        }
    }

    private func save() {
        busy = true
        let settings: [String: JSONValue] = [
            "host": .string(host.trimmingCharacters(in: .whitespaces).lowercased()),
            "port": .number(993),
            "user": .string(user.trimmingCharacters(in: .whitespaces)),
            "folders": .array(folderList.map { .string($0) }),
        ].merging(SortSettings.kept(from: existing?.settings ?? [:])) { new, _ in new }
        let title = name.trimmingCharacters(in: .whitespaces).isEmpty ? user : name
        Task {
            let result: SaveOutcome
            if let existing {
                result = await manager.update(
                    source: existing, name: title, settings: settings,
                    newSecret: password.isEmpty ? nil : password)
            } else {
                let key = SourceInput.makeKey(prefix: "mail", from: user, taken: manager.takenKeys)
                result = await manager.create(
                    kind: SourceKindName.mail, key: key, name: title, settings: settings,
                    secret: password, keepOnFailure: keepOnFailure)
            }
            // The password leaves the form as soon as it was sent.
            if result.saved { password = "" }
            outcome = result
            busy = false
            if result.saved && result.testPassed { dismiss() }
        }
    }
}

struct UntisFormView: View {
    @ObservedObject var manager: SourcesManager
    let existing: ServerSource?
    @Environment(\.dismiss) private var dismiss
    @State private var address = ""
    @State private var server = ""
    @State private var school = ""
    @State private var user = ""
    @State private var password = ""
    @State private var keepOnFailure = false
    @State private var busy = false
    @State private var outcome: SaveOutcome?

    private var valid: Bool {
        !server.isEmpty && !school.isEmpty && !user.isEmpty && (existing != nil || !password.isEmpty)
    }

    var body: some View {
        Form {
            Section("WebUntis-Adresse") {
                TextField("Adresse aus dem Browser einfügen", text: $address)
                    .keyboardType(.URL).textInputAutocapitalization(.never).autocorrectionDisabled()
                    .onChange(of: address) { _, new in
                        if let parsed = UntisURLParser.parse(new) {
                            server = parsed.server
                            school = parsed.school
                        }
                    }
                Text("Öffne WebUntis im Browser, melde dich an und kopiere die Adresse aus der Adresszeile. Server und Schule werden daraus gelesen.")
                    .font(.footnote).foregroundStyle(.secondary)
                if !address.isEmpty, UntisURLParser.parse(address) == nil {
                    Text("Aus dieser Adresse lassen sich Server und Schule nicht lesen. Erwartet: https://NAME.webuntis.com/WebUntis/?school=SCHULE")
                        .font(.footnote).foregroundStyle(.red)
                }
                LabeledContent("Server") { Text(server.isEmpty ? "-" : server).foregroundStyle(.secondary) }
                LabeledContent("Schule") { Text(school.isEmpty ? "-" : school).foregroundStyle(.secondary) }
            }
            Section("Konto") {
                TextField("Benutzer", text: $user)
                    .textInputAutocapitalization(.never).autocorrectionDisabled()
                SecureField(existing == nil ? "Passwort" : "Neues Passwort (leer lassen: unverändert)", text: $password)
                if let existing {
                    Text(existing.hasSecret ? "Passwort ist gesetzt und wird nicht angezeigt." : "Passwort fehlt.")
                        .font(.footnote).foregroundStyle(.secondary)
                }
            }
            if existing == nil {
                Section { Toggle("Auch bei fehlgeschlagenem Test speichern", isOn: $keepOnFailure) }
            }
            Section {
                Button(busy ? "Speichere und teste ..." : (existing == nil ? "Testen und speichern" : "Speichern und testen")) {
                    save()
                }
                .disabled(!valid || busy)
                OutcomeView(outcome: outcome)
            }
        }
        .navigationTitle(existing == nil ? "Untis hinzufügen" : "Untis ändern")
        .toolbar { ToolbarItem(placement: .cancellationAction) { Button("Schließen") { dismiss() } } }
        .onAppear {
            guard let existing else { return }
            server = existing.settings["server"]?.stringValue ?? ""
            school = existing.settings["school"]?.stringValue ?? ""
            user = existing.settings["user"]?.stringValue ?? ""
        }
    }

    private func save() {
        busy = true
        let settings: [String: JSONValue] = [
            "server": .string(server), "school": .string(school),
            "user": .string(user.trimmingCharacters(in: .whitespaces)),
        ]
        Task {
            let result: SaveOutcome
            if let existing {
                result = await manager.update(
                    source: existing, name: existing.name, settings: settings,
                    newSecret: password.isEmpty ? nil : password)
            } else {
                result = await manager.create(
                    kind: SourceKindName.untis, key: "untis", name: "Untis", settings: settings,
                    secret: password, keepOnFailure: keepOnFailure)
            }
            if result.saved { password = "" }
            outcome = result
            busy = false
            if result.saved && result.testPassed { dismiss() }
        }
    }
}

struct NewsFormView: View {
    @ObservedObject var manager: SourcesManager
    @Environment(\.dismiss) private var dismiss
    @State private var feeds: [FeedConfig] = []
    @State private var loaded = false
    @State private var customName = ""
    @State private var customURL = ""
    @State private var busy = false
    @State private var outcome: SaveOutcome?

    private var custom: [FeedConfig] {
        feeds.filter { feed in !FeedPresets.all.contains { $0.key == feed.key } }
    }

    var body: some View {
        Form {
            Section("Vorschläge (FAZ)") {
                ForEach(FeedPresets.all) { preset in
                    Toggle(preset.section ?? preset.name, isOn: Binding(
                        get: { feeds.contains { $0.key == preset.key } },
                        set: { on in
                            feeds.removeAll { $0.key == preset.key }
                            if on { feeds.append(preset) }
                        }))
                }
            }
            Section("Eigene Feeds") {
                ForEach(custom) { feed in
                    VStack(alignment: .leading) {
                        Text(feed.name)
                        Text(feed.url).font(.caption).foregroundStyle(.secondary).lineLimit(1)
                    }
                }
                .onDelete { offsets in
                    let keys = offsets.map { custom[$0].key }
                    feeds.removeAll { keys.contains($0.key) }
                }
                TextField("Name (optional)", text: $customName)
                TextField("https://.../feed", text: $customURL)
                    .keyboardType(.URL).textInputAutocapitalization(.never).autocorrectionDisabled()
                Button("Feed hinzufügen") { addCustom() }
                    .disabled(SourceInput.feedURL(customURL) == nil)
                Text("Nur https, kein Zugang mit Benutzer und Passwort. Der Server ruft nur den Feed ab, nie die Artikelseite.")
                    .font(.footnote).foregroundStyle(.secondary)
            }
            Section {
                Button(busy ? "Speichere und teste ..." : "Speichern und testen") { save() }
                    .disabled(feeds.isEmpty || busy)
                OutcomeView(outcome: outcome)
            }
        }
        .navigationTitle("Nachrichten")
        .toolbar { ToolbarItem(placement: .cancellationAction) { Button("Schließen") { dismiss() } } }
        .onAppear {
            guard !loaded else { return }
            loaded = true
            feeds = manager.source(kind: SourceKindName.rss)?.feeds ?? []
        }
    }

    private func addCustom() {
        guard let url = SourceInput.feedURL(customURL) else { return }
        let host = SourceInput.host(of: url) ?? "feed"
        let taken = Set(feeds.map(\.key))
        let key = SourceInput.makeKey(prefix: "feed", from: host, taken: taken)
        let title = customName.trimmingCharacters(in: .whitespaces)
        feeds.append(FeedConfig(key: key, name: title.isEmpty ? host : title, section: nil, url: url))
        customName = ""
        customURL = ""
    }

    private func save() {
        busy = true
        let settings: [String: JSONValue] = ["feeds": .array(feeds.map(\.json))]
        Task {
            let result: SaveOutcome
            if let existing = manager.source(kind: SourceKindName.rss) {
                result = await manager.update(
                    source: existing, name: existing.name, settings: settings, newSecret: nil)
            } else {
                result = await manager.create(
                    kind: SourceKindName.rss, key: "news", name: "Nachrichten", settings: settings,
                    secret: nil, keepOnFailure: false)
            }
            outcome = result
            busy = false
            if result.saved && result.testPassed { dismiss() }
        }
    }
}

struct WhoopConnectView: View {
    @ObservedObject var manager: SourcesManager
    @Environment(\.dismiss) private var dismiss
    @Environment(\.openURL) private var openURL

    var body: some View {
        Form {
            Section {
                Text("Die Anmeldung läuft auf der Seite von WHOOP im Browser. VANTA sieht dein WHOOP-Passwort nie. Nach der Zustimmung zeigt die Seite des Servers \"Verbunden\". Danach hierher zurückkehren, der Status wird aktualisiert.")
                    .font(.footnote)
                Button("Mit WHOOP verbinden") {
                    Task { await manager.startWhoop { openURL($0) } }
                }
                Button("Status aktualisieren") { Task { await manager.refresh() } }
                if let whoop = manager.source(kind: SourceKindName.whoop) {
                    LabeledContent("Status") { Text(whoop.statusText) }
                }
                if let error = manager.lastError {
                    Text(error).font(.footnote).foregroundStyle(.red)
                }
            }
        }
        .navigationTitle("WHOOP")
        .toolbar { ToolbarItem(placement: .cancellationAction) { Button("Schließen") { dismiss() } } }
    }
}
