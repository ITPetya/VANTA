import Foundation

/// Connection state shown on the start screen.
enum ServerState {
    case online
    case offline
    /// Not registered yet or no address set. Shown honestly instead of fake data.
    case notConnected
}

extension UploadManager {
    var serverState: ServerState {
        if !isRegistered || (UserDefaults.standard.string(forKey: SettingsKey.serverURL) ?? "").isEmpty {
            return .notConnected
        }
        if serverUnreachable { return .offline }
        return serverStatus == nil ? .offline : .online
    }

    /// Latest time any source reported to the server.
    var lastSync: Date? {
        serverStatus?.sources.compactMap(\.lastSync).max()
    }
}
