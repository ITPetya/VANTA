import Foundation
import SwiftData

/// One locally buffered reaction to a feed card. `id` is the upload ID, so a repeated upload
/// is harmless. The record is deleted only when the server confirmed exactly this ID.
@Model
final class FeedEventRecord {
    var id: UUID
    var cardID: String
    var eventRaw: String
    var eventDate: Date
    var createdAt: Date
    var statusRaw: String

    init(cardID: String, event: FeedEventKind, eventDate: Date = Date()) {
        self.id = UUID()
        self.cardID = cardID
        self.eventRaw = event.rawValue
        self.eventDate = eventDate
        self.createdAt = Date()
        self.statusRaw = UploadStatus.pending.rawValue
    }
}
