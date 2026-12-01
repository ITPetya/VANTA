import SwiftUI

/// Overall health of the system as shown by the capsule in the header.
struct StatusSummary: Equatable {
    enum Level { case checking, ok, partial, failed }

    let level: Level
    /// One entry per service or source; false = failed. Empty if there is nothing to split.
    let segments: [Bool]
    /// Short reason for the failed state ("Server nicht erreichbar").
    let note: String?

    var failedCount: Int { segments.filter { !$0 }.count }

    /// Spoken by VoiceOver, e.g. "Status: 2 von 9 Diensten gestört".
    var accessibilityText: String {
        switch level {
        case .checking: "Status wird geprüft"
        case .ok: "Status: alles in Ordnung"
        case .partial: "Status: \(failedCount) von \(segments.count) Diensten gestört"
        case .failed: "Status: \(note ?? "Server nicht erreichbar")"
        }
    }

    @MainActor
    static func make(from uploader: UploadManager) -> StatusSummary {
        switch uploader.serverState {
        case .notConnected:
            return StatusSummary(level: .failed, segments: [], note: "nicht mit dem Server verbunden")
        case .offline where uploader.serverUnreachable:
            return StatusSummary(level: .failed, segments: [], note: "Server nicht erreichbar")
        default:
            break
        }
        guard let status = uploader.serverStatus else {
            // Registered, no answer yet and no failure so far: still checking.
            return StatusSummary(level: .checking, segments: [], note: nil)
        }
        let segments = status.sources.map(\.online)
        if segments.isEmpty { return StatusSummary(level: .ok, segments: [], note: nil) }
        let failed = segments.filter { !$0 }.count
        if failed == 0 { return StatusSummary(level: .ok, segments: segments, note: nil) }
        if failed == segments.count {
            return StatusSummary(level: .failed, segments: segments, note: "alle Dienste gestört")
        }
        return StatusSummary(level: .partial, segments: segments, note: nil)
    }
}

/// Ring in the style of the PR status on GitHub: one segment per service.
struct StatusRing: View {
    let summary: StatusSummary
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @State private var pulse = false

    static let diameter: CGFloat = 28
    private let lineWidth: CGFloat = 3

    var body: some View {
        ZStack {
            switch summary.level {
            case .checking:
                Circle().strokeBorder(Color.gray.opacity(0.5), lineWidth: lineWidth)
            case .ok, .failed where summary.segments.isEmpty:
                Circle().strokeBorder(color, lineWidth: lineWidth)
            default:
                segmentRing
            }
            Image(systemName: symbol)
                .font(.system(size: 11, weight: .heavy))
                .foregroundStyle(summary.level == .checking ? Color.gray : color)
        }
        // The stroke lies inside this frame, so nothing reaches beyond it and the capsule can
        // place the ring with the same distance to its top, bottom and right edge.
        .frame(width: Self.diameter, height: Self.diameter)
        .opacity(summary.level == .checking && pulse ? 0.35 : 1)
        .onAppear { startPulse() }
        .onChange(of: summary.level) { _, _ in startPulse() }
    }

    private var segmentRing: some View {
        let count = max(summary.segments.count, 1)
        // Small gaps between segments; a single segment is a closed ring.
        let gap = count > 1 ? 0.02 : 0.0
        let step = 1.0 / Double(count)
        return ZStack {
            ForEach(Array(summary.segments.enumerated()), id: \.offset) { index, online in
                Circle()
                    .inset(by: lineWidth / 2)
                    .trim(from: Double(index) * step + gap / 2, to: Double(index + 1) * step - gap / 2)
                    .stroke(online ? Color.green : Color.orange, style: StrokeStyle(lineWidth: lineWidth, lineCap: .butt))
                    .rotationEffect(.degrees(-90))
            }
        }
    }

    private var color: Color {
        switch summary.level {
        case .checking: .gray
        case .ok: .green
        case .partial: .orange
        case .failed: .red
        }
    }

    private var symbol: String {
        switch summary.level {
        case .checking: "ellipsis"
        case .ok: "checkmark"
        case .partial, .failed: "exclamationmark"
        }
    }

    private func startPulse() {
        guard summary.level == .checking, !reduceMotion else {
            pulse = false
            return
        }
        withAnimation(.easeInOut(duration: 1.0).repeatForever(autoreverses: true)) { pulse = true }
    }
}

/// Capsule at the top right: the word "Status" and the ring. Tap opens the popover.
struct StatusCapsule: View {
    @ObservedObject var uploader: UploadManager
    @State private var showDetails = false

    var body: some View {
        let summary = StatusSummary.make(from: uploader)
        Button {
            showDetails.toggle()
        } label: {
            HStack(spacing: 8) {
                Text("Status").font(.footnote.weight(.medium))
                StatusRing(summary: summary)
            }
            .modifier(CapsuleBackground())
        }
        .buttonStyle(.plain)
        .accessibilityLabel(summary.accessibilityText)
        .accessibilityHint("Zeigt die Dienste im Detail")
        .popover(isPresented: $showDetails) {
            StatusPopover(uploader: uploader, summary: summary)
                .presentationCompactAdaptation(.popover)
        }
    }
}

/// Details of the services: what used to be "Server" and "Quellen" on the start screen.
struct StatusPopover: View {
    @ObservedObject var uploader: UploadManager
    let summary: StatusSummary

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 12) {
                Text("Status").font(.headline)
                serverRow
                if let error = uploader.lastError {
                    Text(error).font(.footnote).foregroundStyle(.red)
                }
                if let sources = uploader.serverStatus?.sources, !sources.isEmpty {
                    Divider()
                    Text("Dienste und Quellen").font(.subheadline.weight(.semibold))
                    ForEach(sources) { source in sourceRow(source) }
                }
                if let backup = uploader.serverStatus?.lastBackup {
                    Divider()
                    LabeledContent("Letztes Backup") { Text(backup, style: .relative) }
                        .font(.footnote)
                }
            }
            .padding()
        }
        .frame(minWidth: 280, idealWidth: 320, maxWidth: 360, maxHeight: 460)
        .task { await uploader.refreshStatus() }
    }

    private var serverRow: some View {
        VStack(alignment: .leading, spacing: 2) {
            HStack {
                Image(systemName: serverSymbol).foregroundStyle(serverColor)
                Text(serverText).font(.subheadline.weight(.medium))
            }
            if let last = uploader.lastSync {
                HStack(spacing: 4) {
                    Text("Letzter Sync")
                    Text(last, style: .relative)
                }
                .font(.caption).foregroundStyle(.secondary)
            }
            if let retry = uploader.nextRetry {
                HStack(spacing: 4) {
                    Text("Nächster Versuch")
                    Text(retry, style: .relative)
                }
                .font(.caption).foregroundStyle(.secondary)
            }
        }
    }

    private func sourceRow(_ source: AppStatusSource) -> some View {
        VStack(alignment: .leading, spacing: 2) {
            HStack {
                Image(systemName: source.online ? "checkmark.circle.fill" : "exclamationmark.circle.fill")
                    .foregroundStyle(source.online ? .green : .orange)
                Text(StatusNames.title(for: source.sourceKey)).font(.subheadline)
                Spacer()
                Text(source.online ? "in Ordnung" : "gestört")
                    .font(.caption).foregroundStyle(source.online ? Color.secondary : Color.orange)
            }
            if let last = source.lastSync {
                HStack(spacing: 4) {
                    Text("Letzter Erfolg")
                    Text(last, style: .relative)
                }
                .font(.caption).foregroundStyle(.secondary)
            } else {
                Text("Noch kein Erfolg gemeldet").font(.caption).foregroundStyle(.secondary)
            }
            if !source.online {
                Text("Diese Quelle meldet sich nicht mehr wie erwartet. Details und Fehlermeldung stehen unter Quellen.")
                    .font(.caption).foregroundStyle(.secondary)
            }
        }
        .accessibilityElement(children: .combine)
    }

    private var serverText: String {
        switch summary.level {
        case .checking: "Wird geprüft ..."
        case .failed where summary.segments.isEmpty:
            summary.note == "nicht mit dem Server verbunden"
                ? "Noch nicht mit dem Server verbunden (Einstellungen)" : "Server nicht erreichbar"
        case .failed: "Alle Dienste gestört"
        case .partial: "Server erreichbar, \(summary.failedCount) von \(summary.segments.count) Diensten gestört"
        case .ok: "Alles in Ordnung"
        }
    }

    private var serverSymbol: String {
        switch summary.level {
        case .checking: "ellipsis.circle"
        case .ok: "checkmark.circle.fill"
        case .partial: "exclamationmark.circle.fill"
        case .failed: "xmark.circle.fill"
        }
    }

    private var serverColor: Color {
        switch summary.level {
        case .checking: .gray
        case .ok: .green
        case .partial: .orange
        case .failed: .red
        }
    }
}

/// Readable names for the source keys the server reports. Unknown keys are shown as sent.
enum StatusNames {
    static func title(for key: String) -> String {
        let known = [
            "mail": "Mail", "untis": "Stundenplan", "calendar": "Kalender", "news": "Nachrichten",
            "whoop": "WHOOP", "health": "Apple Health", "briefing": "Briefing",
            "briefing_ai": "Briefing (KI)", "classify": "Einordnung", "interests": "Interessen",
            "knowledge": "Wissensbasis",
        ]
        return known[key] ?? key
    }
}


/// Capsule around "Status" and the ring. The ring sits concentric in the rounded right end:
/// same distance to the top, bottom and right edge. From iOS 26 the capsule is drawn as
/// Liquid Glass; the toolbar's own glass background is switched off for this item (see
/// RootView), otherwise there would be a second frame around it.
private struct CapsuleBackground: ViewModifier {
    static let height: CGFloat = 36

    func body(content: Content) -> some View {
        let inset = (Self.height - StatusRing.diameter) / 2
        let shaped = content
            .padding(.leading, 14)
            .padding(.trailing, inset)
            .frame(height: Self.height)
            .contentShape(Capsule())
        if #available(iOS 26.0, *) {
            shaped.glassEffect(.regular.interactive(), in: Capsule())
        } else {
            shaped
                .background(Capsule().fill(Color(.secondarySystemBackground)))
                .overlay(Capsule().strokeBorder(Color(.separator), lineWidth: 0.5))
        }
    }
}
