import Foundation

/// Keys for user settings stored in UserDefaults (editable in the app).
enum SettingsKey {
    /// Base URL of the VANTA server. Intentionally has no default in code.
    static let serverURL = "serverURL"
    /// Briefing times and quiet hours, stored as minutes since midnight.
    static let morningMinutes = "briefingMorningMinutes"
    static let breakMinutes = "briefingBreakMinutes"
    static let eveningMinutes = "briefingEveningMinutes"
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
