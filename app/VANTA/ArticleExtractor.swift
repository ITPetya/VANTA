import Foundation

/// Rebuilds a free article as plain reading mode: paragraphs, subheadings and images of the
/// page. The result is built from escaped text only, so nothing of the page (scripts, trackers,
/// styles) is carried over. Runs on the device; the text never goes to the server.
enum ArticleExtractor {
    struct Article {
        let html: String
        let wordCount: Int
    }

    private static let maxBytes = 2_000_000
    private static let maxBlocks = 400

    static func extract(from url: URL) async -> Article? {
        guard let scheme = url.scheme?.lowercased(), scheme == "https" || scheme == "http" else {
            return nil
        }
        var request = URLRequest(url: url, timeoutInterval: 15)
        request.setValue("text/html", forHTTPHeaderField: "Accept")
        guard let (data, response) = try? await URLSession.shared.data(for: request),
              (response as? HTTPURLResponse)?.statusCode == 200,
              data.count <= maxBytes,
              let page = String(data: data, encoding: .utf8)
                ?? String(data: data, encoding: .isoLatin1)
        else { return nil }
        return build(page: page, base: response.url ?? url)
    }

    /// Pure and testable: HTML of the page in, reading mode out. `nil` if there is too
    /// little text (login wall, teaser only), then the caller shows the original page.
    static func build(page: String, base: URL) -> Article? {
        var body = page
        for tag in ["script", "style", "nav", "header", "footer", "aside", "form", "noscript"] {
            body = body.replacingOccurrences(
                of: "<\(tag)\\b[\\s\\S]*?</\(tag)>", with: " ", options: [.regularExpression, .caseInsensitive])
        }
        if let range = body.range(
            of: "<article\\b[\\s\\S]*?</article>", options: [.regularExpression, .caseInsensitive]) {
            body = String(body[range])
        }
        let title = firstMatch("<h1\\b[^>]*>([\\s\\S]*?)</h1>", in: body).map(plain) ?? ""
        var blocks: [String] = []
        var words = 0
        let pattern = "<(p|h2|h3|img)\\b([^>]*)>([\\s\\S]*?)(?=<(?:p|h2|h3|img)\\b|$)"
        let regex = try? NSRegularExpression(pattern: pattern, options: [.caseInsensitive])
        let whole = NSRange(body.startIndex..., in: body)
        regex?.enumerateMatches(in: body, range: whole) { match, _, stop in
            guard let match, blocks.count < maxBlocks,
                  let tagRange = Range(match.range(at: 1), in: body),
                  let attrRange = Range(match.range(at: 2), in: body),
                  let textRange = Range(match.range(at: 3), in: body)
            else { stop.pointee = true; return }
            let tag = body[tagRange].lowercased()
            if tag == "img" {
                if let src = attribute("src", in: String(body[attrRange])),
                   let image = URL(string: src, relativeTo: base)?.absoluteURL,
                   ["http", "https"].contains(image.scheme?.lowercased() ?? "") {
                    blocks.append("<img src=\"\(escape(image.absoluteString))\">")
                }
                return
            }
            let text = plain(String(body[textRange]))
            // Short paragraphs are usually navigation or captions of the page furniture.
            guard text.count >= (tag == "p" ? 40 : 3) else { return }
            if tag == "p" { words += text.split(separator: " ").count }
            blocks.append("<\(tag)>\(escape(text))</\(tag)>")
        }
        guard words >= 60 else { return nil }
        let head = title.isEmpty ? "" : "<h1>\(escape(title))</h1>"
        return Article(html: template(head + blocks.joined(separator: "\n")), wordCount: words)
    }

    private static func template(_ content: String) -> String {
        """
        <!doctype html><html><head><meta charset="utf-8">
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <meta http-equiv="Content-Security-Policy"
              content="default-src 'none'; img-src https: http:; style-src 'unsafe-inline'">
        <style>
        body { font: -apple-system-body; font-family: -apple-system; line-height: 1.5;
               margin: 16px; color-scheme: light dark; }
        h1 { font-size: 1.5em; } img { max-width: 100%; height: auto; border-radius: 6px; }
        </style></head><body>\(content)</body></html>
        """
    }

    private static func firstMatch(_ pattern: String, in text: String) -> String? {
        guard let range = text.range(of: pattern, options: [.regularExpression, .caseInsensitive]),
              let inner = String(text[range]).range(of: ">[\\s\\S]*<", options: .regularExpression)
        else { return nil }
        return String(String(text[range])[inner])
    }

    private static func attribute(_ name: String, in attributes: String) -> String? {
        let pattern = "\\b\(name)\\s*=\\s*[\"']([^\"']+)[\"']"
        guard let range = attributes.range(of: pattern, options: [.regularExpression, .caseInsensitive]),
              let value = String(attributes[range]).range(of: "[\"'][^\"']+[\"']", options: .regularExpression)
        else { return nil }
        return String(String(attributes[range])[value].dropFirst().dropLast())
    }

    /// Text without tags and with the common entities resolved, blanks collapsed.
    private static func plain(_ html: String) -> String {
        var text = html.replacingOccurrences(of: "<[^>]*>", with: " ", options: .regularExpression)
        let entities = ["&nbsp;": " ", "&amp;": "&", "&lt;": "<", "&gt;": ">", "&quot;": "\"",
                        "&#39;": "'", "&auml;": "ä", "&ouml;": "ö", "&uuml;": "ü", "&Auml;": "Ä",
                        "&Ouml;": "Ö", "&Uuml;": "Ü", "&szlig;": "ß"]
        for (entity, value) in entities { text = text.replacingOccurrences(of: entity, with: value) }
        return text.split(whereSeparator: \.isWhitespace).joined(separator: " ")
    }

    private static func escape(_ text: String) -> String {
        text.replacingOccurrences(of: "&", with: "&amp;").replacingOccurrences(of: "<", with: "&lt;")
            .replacingOccurrences(of: ">", with: "&gt;").replacingOccurrences(of: "\"", with: "&quot;")
    }
}
