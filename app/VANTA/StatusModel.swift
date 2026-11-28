import Foundation

/// Connection state shown on the start screen.
enum ServerState {
    case online
    case offline
    /// No connection to the server is built yet. Shown honestly instead of fake data.
    case notConnected
}

struct SyncStatus {
    let state: ServerState
    let lastSync: Date?

    /// State until the real server connection exists (M1, issue #29).
    static let notConnected = SyncStatus(state: .notConnected, lastSync: nil)
}
