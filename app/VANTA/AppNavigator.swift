import Foundation

/// Where a tapped notification leads. Stored in `userInfo["target"]` of every notification
/// ("briefing", "insights", "mail:<uuid>", "settings"); older notifications without it are
/// recognized by their identifier.
enum NotificationTarget: Equatable {
    case screen(MenuDestination)
    case mail(String)

    static let userInfoKey = "target"

    var userInfoValue: String {
        switch self {
        case .mail(let id): "mail:\(id)"
        case .screen(.briefing): "briefing"
        case .screen(.insights): "insights"
        case .screen(.settings): "settings"
        case .screen: "newsfeed"
        }
    }

    init(userInfo: [AnyHashable: Any], identifier: String) {
        let raw = (userInfo[Self.userInfoKey] as? String) ?? Self.legacy(identifier)
        if raw.hasPrefix("mail:") {
            self = .mail(String(raw.dropFirst("mail:".count)))
            return
        }
        switch raw {
        case "briefing": self = .screen(.briefing)
        case "insights": self = .screen(.insights)
        case "settings": self = .screen(.settings)
        default: self = .screen(.newsfeed)
        }
    }

    private static func legacy(_ identifier: String) -> String {
        if identifier.hasPrefix("briefing") { return "briefing" }
        if identifier.hasPrefix("insight") { return "insights" }
        if identifier.hasPrefix("important-") { return "mail:" + identifier.dropFirst("important-".count) }
        if identifier.hasPrefix("vanta.signature") { return "settings" }
        return "newsfeed"
    }
}

/// Hands a tapped notification to the UI. Works for a running app and for a cold start
/// (the target waits until the root view appears).
@MainActor
final class AppNavigator: ObservableObject {
    static let shared = AppNavigator()

    struct Request: Equatable {
        let id = UUID()
        let target: NotificationTarget
    }

    @Published private(set) var pending: Request?

    func open(_ target: NotificationTarget) {
        pending = Request(target: target)
    }

    func consume() -> NotificationTarget? {
        defer { pending = nil }
        return pending?.target
    }
}
