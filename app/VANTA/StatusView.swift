import SwiftUI

struct StatusView: View {
    @ObservedObject var health: HealthKitManager
    @ObservedObject var notifications: NotificationManager
    @AppStorage(SettingsKey.serverURL) private var serverURL = ""
    @State private var status = SyncStatus.sample
    @State private var showSettings = false

    var body: some View {
        NavigationStack {
            List {
                Section("Server") {
                    HStack {
                        Image(systemName: status.state == .online ? "checkmark.circle.fill" : "xmark.circle.fill")
                            .foregroundStyle(status.state == .online ? .green : .red)
                        Text(status.state == .online ? "Online" : "Offline")
                    }
                    LabeledContent("Letzter Sync") {
                        if let last = status.lastSync {
                            Text(last, style: .relative)
                        } else {
                            Text("nie")
                        }
                    }
                    LabeledContent("Adresse") {
                        Text(serverURL.isEmpty ? "nicht eingestellt" : serverURL)
                            .foregroundStyle(.secondary)
                    }
                }
                HealthSection(manager: health)
                FeedbackSection()
                Section {
                    Text("Beispieldaten: noch keine Verbindung zum Server.")
                        .font(.footnote)
                        .foregroundStyle(.secondary)
                }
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
            .sheet(isPresented: $showSettings) { SettingsView(notifications: notifications) }
        }
    }
}

struct SettingsView: View {
    @ObservedObject var notifications: NotificationManager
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
                NotificationSettingsSection(manager: notifications)
            }
            .navigationTitle("Einstellungen")
            .toolbar {
                Button("Fertig") { dismiss() }
            }
        }
    }
}
