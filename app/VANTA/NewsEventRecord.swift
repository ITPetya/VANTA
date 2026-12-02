import Foundation
import SwiftData

/// What the user did with an article. Matches the schema of `POST /v1/news/events`.
enum NewsEventKind: String, Codable {
    case shown
    case opened
    case dismissed
    /// One reading session in the reader (time, depth, end reached, length).
    case read
    /// Saved for later reading.
    case saved
    case shared
}

/// Measurement of one reading session. Only numbers, never text of the article.
struct ReadingSession: Equatable {
    var dwellSeconds: Int
    var scrollPercent: Int
    var finished: Bool
    var wordCount: Int?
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
    // Only for `read`; optional so that existing stores migrate without a conversion.
    var dwellSeconds: Int?
    var scrollPercent: Int?
    var finished: Bool?
    var wordCount: Int?

    init(
        articleID: UUID, event: NewsEventKind, eventDate: Date = Date(),
        session: ReadingSession? = nil
    ) {
        self.id = UUID()
        self.articleID = articleID
        self.eventRaw = event.rawValue
        self.eventDate = eventDate
        self.createdAt = Date()
        self.statusRaw = UploadStatus.pending.rawValue
        self.dwellSeconds = session?.dwellSeconds
        self.scrollPercent = session?.scrollPercent
        self.finished = session?.finished
        self.wordCount = session?.wordCount
    }
}
