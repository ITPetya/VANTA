import Foundation

/// One article from `GET /v1/news`: headline, teaser and link only, never the full text.
struct NewsItem: Decodable, Identifiable, Equatable {
    let id: UUID
    let title: String
    let summary: String?
    let link: String
    let publishedAt: Date
    let source: String
    let section: String?
    let paywall: Bool
    var opened: Bool
    var saved: Bool

    /// Only web addresses are opened (the server checks this too).
    var url: URL? {
        guard let url = URL(string: link), let scheme = url.scheme?.lowercased(),
              scheme == "https" || scheme == "http"
        else { return nil }
        return url
    }
}

struct NewsResponse: Decodable {
    let news: [NewsItem]
}
