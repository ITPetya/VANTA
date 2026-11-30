import SwiftUI

struct StatusView: View {
    @ObservedObject var health: HealthKitManager
    @ObservedObject var notifications: NotificationManager
    @ObservedObject var uploader: UploadManager
    @ObservedObject var insights: InsightsManager
    @ObservedObject var news: NewsManager
    @ObservedObject var calendar: CalendarManager
    @ObservedObject var briefing: BriefingManager
    @AppStorage(SettingsKey.serverURL) private var serverURL = ""
    @State private var showSettings = false
    /// The briefing is the start page in the morning (once per day).
    @State private var showBriefing = false

    var body: some View {
        NavigationStack {
            List {
                Section {
                    NavigationLink("Briefing") { BriefingView(manager: briefing) }
                    NavigationLink {
                        InsightsView(insights: insights)
                    } label: {
                        HStack {
                            Text("Erkenntnisse")
                            Spacer()
                            if insights.newCount > 0 {
                                Text("\(insights.newCount) neu")
                                    .font(.caption.bold())
                                    .foregroundStyle(.blue)
                            }
                        }
                    }
                    NavigationLink("Nachrichten") { NewsView(news: news) }
                    NavigationLink("Kalender") { CalendarView(calendar: calendar) }
                    NavigationLink("Interessen") { InterestsView() }
                    NavigationLink("Quellen einrichten") { SourcesView(health: health, calendar: calendar) }
                }
                Section("Server") {
                    HStack {
                        switch uploader.serverState {
                        case .online:
                            Image(systemName: "checkmark.circle.fill").foregroundStyle(.green)
                            Text("Online")
                        case .offline:
                            Image(systemName: "xmark.circle.fill").foregroundStyle(.red)
                            Text("Offline")
                        case .notConnected:
                            Image(systemName: "minus.circle.fill").foregroundStyle(.secondary)
                            Text("Noch nicht mit dem Server verbunden (Einstellungen)")
                        }
                    }
                    LabeledContent("Letzter Sync") {
                        if let last = uploader.lastSync {
                            Text(last, style: .relative)
                        } else {
                            Text("nie")
                        }
                    }
                    LabeledContent("Adresse") {
                        Text(serverURL.isEmpty ? "nicht eingestellt" : serverURL)
                            .foregroundStyle(.secondary)
                    }
                    if let backup = uploader.serverStatus?.lastBackup {
                        LabeledContent("Letztes Backup") { Text(backup, style: .relative) }
                    }
                    if let error = uploader.lastError {
                        Text(error).font(.footnote).foregroundStyle(.red)
                    }
                    if let retry = uploader.nextRetry {
                        HStack(spacing: 4) {
                            Text("Nächster Versuch")
                            Text(retry, style: .relative)
                        }
                        .font(.footnote).foregroundStyle(.secondary)
                    }
                }
                if let sources = uploader.serverStatus?.sources, !sources.isEmpty {
                    Section("Quellen") {
                        ForEach(sources) { source in
                            LabeledContent(source.sourceKey) {
                                VStack(alignment: .trailing) {
                                    Text(source.online ? "online" : "offline")
                                        .foregroundStyle(source.online ? .green : .red)
                                    if let last = source.lastSync {
                                        Text(last, style: .relative).font(.caption).foregroundStyle(.secondary)
                                    }
                                }
                            }
                        }
                    }
                }
                Section("Noch nicht hochgeladen") {
                    LabeledContent("Gesundheitswerte") {
                        Text(uploader.pendingHealthEstimate >= 1000 * HealthMetric.allCases.count
                             ? "viele" : "\(uploader.pendingHealthEstimate)")
                    }
                    LabeledContent("Feedback") { Text("\(uploader.pendingFeedback)") }
                    if uploader.pendingDeletions > 0 {
                        LabeledContent("Löschungen (Server nimmt sie noch nicht an)") {
                            Text("\(uploader.pendingDeletions)")
                        }
                    }
                    LabeledContent("Letzter Upload") {
                        if let last = uploader.lastUpload { Text(last, style: .relative) } else { Text("nie") }
                    }
                }
                Section("Labor") {
                    NavigationLink("Laborwerte und Blutbild") { LabView() }
                }
                HealthSection(manager: health)
                HistoryImportSection(uploader: uploader, importer: uploader.history)
                FeedbackSection()
            }
            .navigationTitle("VANTA")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                // Wordmark instead of the plain title. Rendered as a template, so it
                // follows the text color in light and dark mode.
                ToolbarItem(placement: .principal) {
                    Image("Schriftzug")
                        .renderingMode(.template)
                        .resizable()
                        .scaledToFit()
                        .frame(height: 20)
                        .foregroundStyle(.primary)
                        .accessibilityLabel("VANTA")
                }
                ToolbarItem(placement: .primaryAction) {
                    Button("Einstellungen", systemImage: "gearshape") { showSettings = true }
                }
            }
            .sheet(isPresented: $showSettings) { SettingsView(notifications: notifications, uploader: uploader) }
            .navigationDestination(isPresented: $showBriefing) { BriefingView(manager: briefing) }
            .onAppear { openBriefingIfMorning() }
            .onChange(of: briefing.briefing) { _, _ in openBriefingIfMorning() }
        }
    }

    private func openBriefingIfMorning() {
        guard !showBriefing, briefing.shouldOpenAtStart() else { return }
        briefing.markShownAtStart()
        showBriefing = true
    }
}

struct SettingsView: View {
    @ObservedObject var notifications: NotificationManager
    @ObservedObject var uploader: UploadManager
    @State private var code = ""
    @State private var registering = false
    @AppStorage(SettingsKey.serverURL) private var serverURL = ""
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        NavigationStack {
            Form {
                Section("Server") {
                    TextField("https://", text: $serverURL)
                        .keyboardType(.URL)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                }
                Section("Gerät registrieren") {
                    if uploader.isRegistered {
                        Label("Gerät ist registriert", systemImage: "checkmark.seal.fill")
                            .foregroundStyle(.green)
                        Button("Registrierung entfernen", role: .destructive) { uploader.unregister() }
                    } else {
                        TextField("Einmaliger Code", text: $code)
                            .textInputAutocapitalization(.characters)
                            .autocorrectionDisabled()
                        Button(registering ? "Registriere ..." : "Registrieren") {
                            registering = true
                            Task {
                                let name = String(UIDevice.current.name.prefix(100))
                                if await uploader.register(code: code.trimmingCharacters(in: .whitespaces), name: name) {
                                    code = ""
                                }
                                registering = false
                            }
                        }
                        .disabled(code.isEmpty || serverURL.isEmpty || registering)
                        Text("Code auf dem Server erzeugen: python -m server.api.devices_cli create-code. Die Registrierung geht über Tailscale oder das lokale Netz.")
                            .font(.footnote).foregroundStyle(.secondary)
                    }
                    if let error = uploader.lastError, !uploader.isRegistered {
                        Text(error).font(.footnote).foregroundStyle(.red)
                    }
                }
                NotificationSettingsSection(manager: notifications)
            }
            .navigationTitle("Einstellungen")
            .toolbar {
                Button("Fertig") { dismiss() }
            }
        }
    }
}
