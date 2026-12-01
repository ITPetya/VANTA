import Foundation

/// Keys for user settings stored in UserDefaults (editable in the app).
enum SettingsKey {
    /// Base URL of the VANTA server. Intentionally has no default in code.
    static let serverURL = "serverURL"
    /// Briefing times and quiet hours, stored as minutes since midnight.
    static let morningMinutes = "briefingMorningMinutes"
    static let breakMinutes = "briefingBreakMinutes"
    static let eveningMinutes = "briefingEveningMinutes"
    /// One switch per time window (default on).
    static let morningEnabled = "briefingMorningEnabled"
    static let breakEnabled = "briefingBreakEnabled"
    static let eveningEnabled = "briefingEveningEnabled"
    /// Windows the server announced at the last fetch ("day" and kinds with content).
    static let briefingPlanDay = "briefingPlanDay"
    static let briefingPlanKinds = "briefingPlanKinds"
    static let quietStartMinutes = "quietStartMinutes"
    static let quietEndMinutes = "quietEndMinutes"
    static let notificationsEnabled = "notificationsEnabled"
    /// Lowest severity (1 to 3) that triggers a local notification; 4 = off.
    static let insightMinSeverity = "insightMinSeverity"
    /// IDs of insights already announced by a notification (no duplicates).
    static let notifiedInsightIDs = "notifiedInsightIDs"
    static let lastInsightFetch = "lastInsightFetch"
    /// Device ID returned by the server at registration (not a secret).
    static let deviceID = "deviceID"
    /// Calendar window in days and the time of the last confirmed snapshot.
    static let calendarDaysBack = "calendarDaysBack"
    static let calendarDaysAhead = "calendarDaysAhead"
    static let lastCalendarUpload = "lastCalendarUpload"
    /// Ratings of briefing items (item ID to "useful"/"not_useful") and the day the briefing
    /// was last opened as start page.
    static let briefingRatings = "briefingRatings"
    static let lastBriefingShownDay = "lastBriefingShownDay"
}

/// Start values (see ROADMAP: 07:00, 12:30, 21:00). Quiet hours are a
/// provisional default until the push budget is decided.
enum SettingsDefault {
    static let morningMinutes = 7 * 60
    static let breakMinutes = 12 * 60 + 30
    static let eveningMinutes = 21 * 60
    static let quietStartMinutes = 22 * 60
    static let quietEndMinutes = 6 * 60 + 30
    static let insightMinSeverity = 2
    static let calendarDaysBack = 7
    static let calendarDaysAhead = 60
}

/// The three briefing kinds ("morning", "break", "evening") with their settings and texts.
enum BriefingKind: String, CaseIterable, Identifiable {
    case morning, `break`, evening

    var id: String { rawValue }

    var title: String {
        switch self {
        case .morning: "Morgen"
        case .break: "Pause"
        case .evening: "Abend"
        }
    }

    var minutesKey: String {
        switch self {
        case .morning: SettingsKey.morningMinutes
        case .break: SettingsKey.breakMinutes
        case .evening: SettingsKey.eveningMinutes
        }
    }

    var enabledKey: String {
        switch self {
        case .morning: SettingsKey.morningEnabled
        case .break: SettingsKey.breakEnabled
        case .evening: SettingsKey.eveningEnabled
        }
    }

    var defaultMinutes: Int {
        switch self {
        case .morning: SettingsDefault.morningMinutes
        case .break: SettingsDefault.breakMinutes
        case .evening: SettingsDefault.eveningMinutes
        }
    }

    /// Neutral text for the lock screen: the details stay in the app.
    var notificationText: String {
        switch self {
        case .morning: "Dein Briefing ist bereit"
        case .break: "Dein Pausenbriefing ist bereit"
        case .evening: "Dein Abendbriefing ist bereit"
        }
    }

    var isEnabled: Bool { UserDefaults.standard.object(forKey: enabledKey) as? Bool ?? true }

    var minutes: Int { UserDefaults.standard.object(forKey: minutesKey) as? Int ?? defaultMinutes }
}

/// Which windows of today the server announced at the last fetch. Break and evening briefings
/// only exist when there is something to say, so a notification is planned only for windows
/// the server announced ("has_content"). Older plans (another day) announce nothing.
enum BriefingPlan {
    static func store(day: String, kinds: [String]) {
        UserDefaults.standard.set(day, forKey: SettingsKey.briefingPlanDay)
        UserDefaults.standard.set(kinds, forKey: SettingsKey.briefingPlanKinds)
    }

    /// True if the last fetch announced `kind` for the given day.
    static func announces(_ kind: BriefingKind, on date: Date, calendar: Calendar = .current) -> Bool {
        let defaults = UserDefaults.standard
        guard defaults.string(forKey: SettingsKey.briefingPlanDay) == BriefingDay.string(date, calendar: calendar)
        else { return false }
        return (defaults.stringArray(forKey: SettingsKey.briefingPlanKinds) ?? []).contains(kind.rawValue)
    }
}

/// Quiet hours as a daily window that may wrap around midnight.
struct QuietHours {
    let startMinutes: Int
    let endMinutes: Int

    /// True if `minutes` (since midnight) lies in [start, end). Equal start
    /// and end means no quiet hours.
    func contains(minutes: Int) -> Bool {
        if startMinutes == endMinutes { return false }
        if startMinutes < endMinutes {
            return minutes >= startMinutes && minutes < endMinutes
        }
        return minutes >= startMinutes || minutes < endMinutes
    }
}
