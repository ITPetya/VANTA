import SwiftUI

/// Health section of the start screen: permission state, latest value per
/// type, buffer size and time of the last background delivery.
struct HealthSection: View {
    @ObservedObject var manager: HealthKitManager

    var body: some View {
        Section("Gesundheit") {
            if !manager.isAvailable {
                Label("HealthKit ist auf diesem Gerät nicht verfügbar.", systemImage: "exclamationmark.triangle")
                    .foregroundStyle(.orange)
            } else if manager.needsAuthorization {
                Label("HealthKit-Berechtigung fehlt.", systemImage: "exclamationmark.triangle.fill")
                    .foregroundStyle(.orange)
                Button("Zugriff anfragen") {
                    Task { await manager.requestAuthorizationAndStart() }
                }
            } else if manager.latest.isEmpty {
                Text("Noch keine Werte. Falls dauerhaft leer: Zugriff in Einstellungen > Gesundheit > Datenzugriff prüfen.")
                    .font(.footnote)
                    .foregroundStyle(.secondary)
            }
            ForEach(HealthMetric.allCases) { metric in
                LabeledContent(metric.title) {
                    if metric.isDailyTotal, let total = manager.totalsToday[metric] {
                        Text("\(Int(total)) \(metric.unitLabel) heute")
                    } else if let latest = manager.latest[metric] {
                        VStack(alignment: .trailing) {
                            Text(format(latest.value, metric: metric))
                            Text(latest.date, style: .relative)
                                .font(.caption)
                                .foregroundStyle(.secondary)
                        }
                    } else {
                        Text("kein Wert").foregroundStyle(.secondary)
                    }
                }
            }
            LabeledContent("Letzte Hintergrundzustellung") {
                if let last = manager.lastDelivery {
                    Text(last, style: .relative)
                } else {
                    Text("noch keine")
                }
            }
            if let note = manager.backgroundDeliveryNote {
                Text(note).font(.footnote).foregroundStyle(.secondary)
            }
            if let error = manager.lastError {
                Text(error).font(.footnote).foregroundStyle(.red)
            }
        }
    }

    private func format(_ value: Double, metric: HealthMetric) -> String {
        switch metric {
        case .sleep: "Phase \(Int(value))"
        case .steps, .activeEnergy: "\(Int(value)) \(metric.unitLabel)"
        case .workout: "Art \(Int(value))"
        default: String(format: "%.1f %@", value, metric.unitLabel)
        }
    }
}

/// One-time import of the Apple Health history as daily values: progress and manual restart.
struct HistoryImportSection: View {
    @ObservedObject var uploader: UploadManager
    @ObservedObject var importer: HealthHistoryImporter

    var body: some View {
        Section("Health-Historie (Tageswerte)") {
            switch importer.state {
            case .finished:
                Label("Import abgeschlossen", systemImage: "checkmark.circle")
            case .notStarted:
                Text("Startet beim nächsten Upload, sobald der Server verbunden ist.")
                    .font(.footnote).foregroundStyle(.secondary)
            case .running:
                ProgressView(value: importer.progress)
                Text(importer.currentTitle.map { "Läuft: \($0)" } ?? "Läuft")
                    .font(.footnote).foregroundStyle(.secondary)
            case let .paused(reason):
                ProgressView(value: importer.progress)
                Text("Unterbrochen, wird beim nächsten Upload fortgesetzt. \(reason)")
                    .font(.footnote).foregroundStyle(.secondary)
            }
            if importer.state != .notStarted {
                LabeledContent("Fortschritt") { Text("\(Int(importer.progress * 100)) %") }
            }
            Button("Import neu starten") {
                Task { await uploader.restartHistoryImport() }
            }
            .disabled(importer.state == .running)
        }
    }
}
