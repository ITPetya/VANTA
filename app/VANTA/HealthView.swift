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
            if !manager.importing.isEmpty {
                HStack(spacing: 8) {
                    ProgressView()
                    Text("Gesundheitsdaten werden eingelesen ...")
                        .font(.footnote)
                        .foregroundStyle(.secondary)
                }
            }
            ForEach(HealthMetric.allCases) { metric in
                LabeledContent(metric.title) {
                    if metric == .steps, let steps = manager.stepsToday {
                        Text("\(Int(steps)) heute")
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
            LabeledContent("Im Zwischenspeicher") {
                Text("\(manager.pendingCount) nicht hochgeladen")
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
        case .steps: "\(Int(value)) \(metric.unitLabel)"
        default: String(format: "%.1f %@", value, metric.unitLabel)
        }
    }
}
