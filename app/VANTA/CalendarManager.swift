import EventKit
import Foundation
import SwiftUI

/// Reads all calendars of the iPhone through EventKit (read only, full access, no entitlement
/// of the paid account needed, only the usage description) and sends a snapshot of a time
/// window to the server. The snapshot is the whole window, not single changes: the server
/// detects new, changed and deleted events by comparing snapshots. A failed upload therefore
/// loses nothing, the next snapshot contains everything again. The "last upload" is stored
/// only after the server confirmed the snapshot ID.
@MainActor
final class CalendarManager: ObservableObject {
    @Published var authorized = false
    @Published var lastUpload: Date?
    @Published var lastError: String?
    @Published var isUploading = false

    private let store = EKEventStore()
    private let client = ServerClient()
    private var changeObserver: NSObjectProtocol?
    private var pendingChange: Task<Void, Never>?

    /// Limits of the server schema (docs/SIGNATUR.md).
    private static let maxEvents = 800
    private static let maxTitle = 200
    private static let maxNotes = 300
    private static let maxCalendar = 100

    init() {
        lastUpload = UserDefaults.standard.object(forKey: SettingsKey.lastCalendarUpload) as? Date
        authorized = Self.hasAccess
        // Registered at every launch (also background launches) so changes are noticed.
        changeObserver = NotificationCenter.default.addObserver(
            forName: .EKEventStoreChanged, object: store, queue: .main
        ) { [weak self] _ in
            Task { @MainActor in self?.calendarChanged() }
        }
    }

    deinit {
        if let changeObserver { NotificationCenter.default.removeObserver(changeObserver) }
    }

    private static var hasAccess: Bool {
        EKEventStore.authorizationStatus(for: .event) == .fullAccess
    }

    /// Window in days (settings), kept inside the range the server accepts.
    var daysBack: Int {
        clamp(UserDefaults.standard.object(forKey: SettingsKey.calendarDaysBack) as? Int
            ?? SettingsDefault.calendarDaysBack)
    }
    var daysAhead: Int {
        clamp(UserDefaults.standard.object(forKey: SettingsKey.calendarDaysAhead) as? Int
            ?? SettingsDefault.calendarDaysAhead)
    }
    private func clamp(_ days: Int) -> Int { min(max(days, 1), 365) }

    /// iOS shows the permission prompt only once. Until then nothing appears under
    /// VANTA in the iOS settings, so the app asks on start as long as nothing was decided.
    var canAsk: Bool { EKEventStore.authorizationStatus(for: .event) == .notDetermined }

    func requestAccessIfUndecided() async {
        guard canAsk else { return }
        await requestAccess()
    }

    func requestAccess() async {
        do {
            authorized = try await store.requestFullAccessToEvents()
            if authorized { await sync() }
        } catch {
            lastError = error.localizedDescription
        }
    }

    /// EKEventStoreChanged comes in bursts: wait a moment, then upload once.
    private func calendarChanged() {
        pendingChange?.cancel()
        pendingChange = Task {
            try? await Task.sleep(for: .seconds(5))
            guard !Task.isCancelled else { return }
            await sync()
        }
    }

    // MARK: Snapshot

    /// Reads the window and uploads it. Safe to call often (opening, change, background run).
    func sync() async {
        authorized = Self.hasAccess
        guard authorized, client.isRegistered, !isUploading else { return }
        isUploading = true
        defer { isUploading = false }
        let now = Date()
        let calendar = Calendar.current
        guard let start = calendar.date(byAdding: .day, value: -daysBack, to: now),
              let end = calendar.date(byAdding: .day, value: daysAhead, to: now)
        else { return }
        let predicate = store.predicateForEvents(withStart: start, end: end, calendars: nil)
        let events = store.events(matching: predicate)
        // A cut-off snapshot would look like deleted events: better not to send at all.
        guard events.count <= Self.maxEvents else {
            lastError = "Zu viele Termine im Fenster (\(events.count), höchstens \(Self.maxEvents)). Fenster in den Einstellungen verkleinern."
            return
        }
        let snapshotID = UUID()
        let payload: [String: Any] = [
            "snapshot_id": snapshotID.uuidString.lowercased(),
            "generated_at": UploadDate.string(now),
            "window_start": UploadDate.string(start),
            "window_end": UploadDate.string(end),
            "events": events.map(Self.entry),
        ]
        do {
            let body = try JSONSerialization.data(withJSONObject: payload)
            let data = try await client.signedRequest(
                method: "POST", path: "/v1/calendar/snapshot", body: body)
            guard let object = try JSONSerialization.jsonObject(with: data) as? [String: Any],
                  let ids = object["accepted_ids"] as? [String],
                  ids.contains(snapshotID.uuidString.lowercased())
            else { throw ServerError.badResponse }
            lastUpload = now
            lastError = nil
            UserDefaults.standard.set(now, forKey: SettingsKey.lastCalendarUpload)
        } catch {
            lastError = error.localizedDescription
        }
    }

    // MARK: Mapping

    /// Shortens by Unicode scalars: the server counts characters the same way.
    private static func cut(_ text: String?, _ limit: Int) -> String? {
        guard let text, !text.isEmpty else { return nil }
        return String(String.UnicodeScalarView(text.unicodeScalars.prefix(limit)))
    }

    private static func statusName(_ status: EKEventStatus) -> String {
        switch status {
        case .confirmed: return "confirmed"
        case .tentative: return "tentative"
        case .canceled: return "canceled"
        default: return "none"
        }
    }

    /// Stable ID: ID of the calendar event; for recurring events plus the start of the
    /// occurrence (all occurrences share the event ID). Moving a single occurrence changes
    /// its ID, the server then sees one deleted and one new event.
    private static func eventID(_ event: EKEvent) -> String {
        let base = event.eventIdentifier ?? event.calendarItemExternalIdentifier ?? UUID().uuidString
        if event.hasRecurrenceRules || event.isDetached {
            return "\(base)|\(UploadDate.string(event.startDate))"
        }
        return base
    }

    private static func entry(_ event: EKEvent) -> [String: Any] {
        var entry: [String: Any] = [
            "id": String(eventID(event).unicodeScalars.prefix(300)),
            "title": cut(event.title, maxTitle) ?? "",
            "start": UploadDate.string(event.startDate),
            "end": UploadDate.string(max(event.endDate, event.startDate)),
            "all_day": event.isAllDay,
            "calendar": cut(event.calendar.title, maxCalendar) ?? "",
            "attendee_count": min(event.attendees?.count ?? 0, 10_000),
            "status": statusName(event.status),
        ]
        if let location = cut(event.location, maxTitle) { entry["location"] = location }
        if let notes = cut(event.notes, maxNotes) { entry["notes"] = notes }
        if let modified = event.lastModifiedDate {
            entry["last_modified"] = UploadDate.string(modified)
        }
        return entry
    }
}

/// Entry in the list: access, window and state of the upload.
struct CalendarView: View {
    @ObservedObject var calendar: CalendarManager
    @AppStorage(SettingsKey.calendarDaysBack) private var daysBack = SettingsDefault.calendarDaysBack
    @AppStorage(SettingsKey.calendarDaysAhead) private var daysAhead = SettingsDefault.calendarDaysAhead

    var body: some View {
        List {
            Section {
                if calendar.authorized {
                    Label("Zugriff erteilt (nur lesend)", systemImage: "checkmark.circle.fill")
                        .foregroundStyle(.green)
                } else {
                    Button("Kalenderzugriff erlauben") { Task { await calendar.requestAccess() } }
                    Text("Ohne Zugriff werden keine Termine übertragen. Falls abgelehnt: iOS-Einstellungen, VANTA, Kalender.")
                        .font(.footnote).foregroundStyle(.secondary)
                }
            }
            Section("Zeitfenster") {
                Stepper("\(daysBack) Tage zurück", value: $daysBack, in: 1...365)
                Stepper("\(daysAhead) Tage voraus", value: $daysAhead, in: 1...365)
            }
            Section {
                LabeledContent("Zuletzt übertragen") {
                    if let last = calendar.lastUpload { Text(last, style: .relative) } else { Text("nie") }
                }
                Button("Jetzt übertragen") { Task { await calendar.sync() } }
                    .disabled(!calendar.authorized || calendar.isUploading)
                if let error = calendar.lastError {
                    Text(error).font(.footnote).foregroundStyle(.red)
                }
            }
        }
        .navigationTitle("Kalender")
    }
}
