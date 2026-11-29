import SwiftUI

/// Insights from the server: sensor reports apart from trends, newest first.
struct InsightsView: View {
    @ObservedObject var insights: InsightsManager
    @AppStorage(SettingsKey.insightMinSeverity) private var minSeverity = SettingsDefault.insightMinSeverity

    private var sensorReports: [Insight] { insights.insights.filter(\.isSensorReport) }
    private var trends: [Insight] { insights.insights.filter { !$0.isSensorReport } }

    var body: some View {
        List {
            if insights.insights.isEmpty {
                Section { Text("Noch keine Erkenntnisse.").foregroundStyle(.secondary) }
            }
            if !sensorReports.isEmpty {
                Section("Sensor-Meldungen") { rows(sensorReports) }
            }
            if !trends.isEmpty {
                Section("Trends") { rows(trends) }
            }
            Section("Benachrichtigung") {
                Picker("Melden ab", selection: $minSeverity) {
                    Text("Hinweis").tag(1)
                    Text("deutlich").tag(2)
                    Text("stark").tag(3)
                    Text("nie").tag(4)
                }
                if let error = insights.lastError {
                    Text(error).font(.footnote).foregroundStyle(.red)
                }
                LabeledContent("Zuletzt abgerufen") {
                    if let last = insights.lastFetch { Text(last, style: .relative) } else { Text("nie") }
                }
                Text("Meldungen kommen nur, wenn iOS die App im Hintergrund aufweckt oder wenn du sie öffnest. Es gibt keinen Push, wie schnell iOS die App aufweckt, bestimmt iOS selbst. Auf dem Sperrbildschirm steht nur ein neutraler Hinweis, Details siehst du hier.")
                    .font(.footnote).foregroundStyle(.secondary)
            }
        }
        .navigationTitle("Erkenntnisse")
        .refreshable { await insights.refresh() }
        .task { await insights.refresh() }
    }

    private func rows(_ items: [Insight]) -> some View {
        ForEach(items) { item in
            Button {
                Task { await insights.markSeen([item.id]) }
            } label: {
                VStack(alignment: .leading, spacing: 4) {
                    HStack {
                        if item.isNew {
                            Image(systemName: "circle.fill").font(.caption2).foregroundStyle(.blue)
                        }
                        Text(item.severityTitle)
                            .font(.caption.bold())
                            .foregroundStyle(color(item.severity))
                        Spacer()
                        Text(item.createdAt, format: .dateTime.day().month().hour().minute())
                            .font(.caption).foregroundStyle(.secondary)
                    }
                    Text(item.text).foregroundStyle(.primary)
                    if item.isSensorReport, let resolved = item.resolvedAt {
                        Text("Wieder Werte seit \(resolved.formatted(.dateTime.day().month()))")
                            .font(.caption).foregroundStyle(.green)
                    }
                }
            }
        }
    }

    private func color(_ severity: Int) -> Color {
        switch severity {
        case 3: .red
        case 2: .orange
        default: .secondary
        }
    }
}
