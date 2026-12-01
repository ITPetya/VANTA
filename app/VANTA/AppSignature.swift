import Foundation
import UserNotifications

/// Expiry of the app's own signature, read from the provisioning profile embedded in the
/// bundle. With a free Apple ID it is valid for 7 days; the server renews it over Wi-Fi
/// (docs/APP-PER-WLAN.md). Without a profile (e.g. a development build) there is no date.
enum AppSignature {
    static var expiresAt: Date? {
        guard let url = Bundle.main.url(forResource: "embedded", withExtension: "mobileprovision"),
              let data = try? Data(contentsOf: url) else { return nil }
        // The profile is a signed CMS envelope; the plist inside is plain XML.
        guard let start = data.range(of: Data("<?xml".utf8)),
              let end = data.range(of: Data("</plist>".utf8), in: start.lowerBound..<data.endIndex)
        else { return nil }
        let plist = data.subdata(in: start.lowerBound..<end.upperBound)
        guard let dict = try? PropertyListSerialization.propertyList(from: plist, format: nil)
                as? [String: Any] else { return nil }
        return dict["ExpirationDate"] as? Date
    }

    private static let reminderID = "vanta.signature.expiry"

    /// One reminder a day before expiry. Replaced on every call, so a renewed signature
    /// moves it automatically.
    static func scheduleReminder(now: Date = Date()) async {
        let center = UNUserNotificationCenter.current()
        center.removePendingNotificationRequests(withIdentifiers: [reminderID])
        guard let expiry = expiresAt else { return }
        let fire = expiry.addingTimeInterval(-24 * 3600)
        guard fire > now else { return }
        let content = UNMutableNotificationContent()
        content.title = "VANTA läuft morgen ab"
        content.userInfo = [NotificationTarget.userInfoKey: NotificationTarget.screen(.settings).userInfoValue]
        content.body = "Die Signatur wurde nicht automatisch erneuert. iPhone ins Heim-WLAN bringen oder per Kabel aktualisieren."
        let parts = Calendar.current.dateComponents([.year, .month, .day, .hour, .minute], from: fire)
        let request = UNNotificationRequest(
            identifier: reminderID, content: content,
            trigger: UNCalendarNotificationTrigger(dateMatching: parts, repeats: false))
        try? await center.add(request)
    }
}
