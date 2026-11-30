import Foundation
import SwiftData

/// What the user did with an article. Matches the schema of `POST /v1/news/events`.
enum NewsEventKind: String, Codable {
    case shown
    case opened
    case dismissed
}

/// One locally buffered interaction. `id` is the upload ID, so a repeated upload is harmless.
/// The record is marked uploaded only when the server confirmed exactly this ID.
@Model
final class NewsEventRecord {
    var id: UUID
    var articleID: UUID
    var eventRaw: String
    var eventDate: Date
    var createdAt: Date
    var statusRaw: String

    init(articleID: UUID, event: NewsEventKind, eventDate: Date = Date()) {
        self.id = UUID()
        self.articleID = articleID
        self.eventRaw = event.rawValue
        self.eventDate = eventDate
        self.createdAt = Date()
        self.statusRaw = UploadStatus.pending.rawValue
    }
}
