import SwiftUI

/// Settings and everything technical that left the start page: server address, registration,
/// pending uploads, health import, feedback history and notifications.
struct SettingsView: View {
    @ObservedObject var notifications: NotificationManager
    @ObservedObject var uploader: UploadManager
    @State private var code = ""
    @State private var registering = false
    @AppStorage(SettingsKey.serverURL) private var serverURL = ""

    var body: some View {
        Form {
                Section("App-Signatur") {
                    if let expiry = AppSignature.expiresAt {
                        LabeledContent("Gültig bis") {
                            Text(expiry.formatted(date: .abbreviated, time: .shortened))
                                .foregroundStyle(expiry.timeIntervalSinceNow < 2 * 86400 ? .orange : .secondary)
                        }
                        Text("Der Server erneuert die Signatur automatisch über das Heim-WLAN. Einen Tag vor Ablauf kommt eine Erinnerung.")
                            .font(.footnote).foregroundStyle(.secondary)
                    } else {
                        Text("Kein Ablaufdatum gefunden.").foregroundStyle(.secondary)
                    }
                }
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
                Section("Verbindung") {
                    LabeledContent("Letzter Sync") {
                        if let last = uploader.lastSync { Text(last, style: .relative) } else { Text("nie") }
                    }
                    if let retry = uploader.nextRetry {
                        HStack(spacing: 4) {
                            Text("Nächster Versuch")
                            Text(retry, style: .relative)
                        }
                        .font(.footnote).foregroundStyle(.secondary)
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
                HistoryImportSection(uploader: uploader, importer: uploader.history)
                NotificationSettingsSection(manager: notifications)
                PushSettingsSection()
                SiriSettingsSection()
                FeedbackSection()
        }
        .navigationTitle("Einstellungen")
        .task { await uploader.refreshStatus() }
    }
}
