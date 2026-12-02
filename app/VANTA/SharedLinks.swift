import AppIntents
import Foundation
import SwiftUI

// "An VANTA senden" (docs/NEWS.md, #128): a Shortcuts action as App Intent. It needs no app
// extension, so no extra app ID for the free Apple account. In the Shortcuts app the user
// creates a shortcut with the action and switches on "Im Teilen-Menü anzeigen"; after that it
// appears in the share sheet of Safari and other apps.

/// A link waiting for delivery. Kept on the device until the server confirmed it, so a link
/// shared without a connection is not lost. The ID makes a repeated delivery harmless.
struct PendingSharedLink: Codable, Identifiable, Equatable {
    let id: UUID
    let url: String
    let title: String?
    let sharedAt: Date
}

enum SharedLinkQueue {
    private static let key = "pendingSharedLinks"
    /// More than this is a defect; the oldest are dropped first.
    private static let maxPending = 100

    private static func load() -> [PendingSharedLink] {
        guard let data = UserDefaults.standard.data(forKey: key) else { return [] }
        return (try? JSONDecoder().decode([PendingSharedLink].self, from: data)) ?? []
    }

    private static func save(_ links: [PendingSharedLink]) {
        if let data = try? JSONEncoder().encode(links) { UserDefaults.standard.set(data, forKey: key) }
    }

    static func add(_ link: PendingSharedLink) {
        save(Array((load() + [link]).suffix(maxPending)))
    }

    static var pendingCount: Int { load().count }

    /// Delivers all waiting links. A link the server refuses (422) is dropped, it would never
    /// be accepted; every other error keeps it for the next try.
    static func flush(client: ServerClient) async {
        var remaining: [PendingSharedLink] = []
        for link in load() {
            do {
                try await client.sendSharedLink(link)
            } catch ServerError.http(422) {
                continue
            } catch {
                remaining.append(link)
            }
        }
        save(remaining)
    }
}

enum SharedLinkCheck {
    /// Only plain https addresses are sent (the server checks the same).
    static func httpsLink(_ url: URL) -> String? {
        guard url.scheme?.lowercased() == "https", url.host != nil,
              url.user == nil, url.password == nil,
              url.port == nil || url.port == 443
        else { return nil }
        let text = url.absoluteString
        return text.count <= 2000 ? text : nil
    }
}

struct ShareToVantaIntent: AppIntent {
    static var title: LocalizedStringResource = "An VANTA senden"
    static var description = IntentDescription(
        "Schickt einen Link oder Artikel an VANTA. Er wird eingeordnet und zählt stark für dein Interessenprofil.")

    @Parameter(title: "Link") var url: URL
    @Parameter(title: "Titel") var title: String?

    func perform() async throws -> some IntentResult & ProvidesDialog {
        guard let link = SharedLinkCheck.httpsLink(url) else {
            return .result(dialog: "VANTA nimmt nur Links mit https an.")
        }
        let cleaned = title?.trimmingCharacters(in: .whitespacesAndNewlines)
        let entry = PendingSharedLink(
            id: UUID(), url: link,
            title: (cleaned?.isEmpty ?? true) ? nil : String(cleaned!.prefix(300)),
            sharedAt: Date())
        // First on the device, then delivery: nothing gets lost without a connection.
        SharedLinkQueue.add(entry)
        await SharedLinkQueue.flush(client: ServerClient())
        if SharedLinkQueue.pendingCount == 0 {
            return .result(dialog: "An VANTA gesendet.")
        }
        return .result(dialog: "Der Server ist gerade nicht erreichbar. VANTA sendet den Link später.")
    }
}

/// List "Geteilt": links the user sent to VANTA, newest first.
struct SharedLinksView: View {
    @ObservedObject var news: NewsManager
    @State private var reading: NewsItem?

    var body: some View {
        List {
            if news.sharedItems.isEmpty {
                Section { Text("Noch nichts geteilt.").foregroundStyle(.secondary) }
            }
            ForEach(news.sharedItems) { item in
                Button {
                    guard item.url != nil else { return }
                    news.markOpened(item)
                    reading = item
                } label: {
                    VStack(alignment: .leading, spacing: 4) {
                        HStack {
                            Text(item.source)
                            Spacer()
                            Text(item.publishedAt, style: .relative)
                        }
                        .font(.caption).foregroundStyle(.secondary)
                        Text(item.title).font(.headline)
                    }
                }
                .buttonStyle(.plain)
            }
            if let error = news.lastError {
                Section { Text(error).font(.footnote).foregroundStyle(.red) }
            }
            Section {
                Text("Links, die du aus Safari oder anderen Apps mit der Aktion \"An VANTA senden\" teilst. Lege dafür in der Kurzbefehle-App einen Kurzbefehl mit dieser Aktion an und schalte \"Im Teilen-Menü anzeigen\" ein. VANTA ordnet den Artikel ein und gewichtet das Thema in deinem Interessenprofil stark.")
                    .font(.footnote).foregroundStyle(.secondary)
            }
        }
        .fullScreenCover(item: $reading) { item in
            ArticleReaderView(item: item, news: news)
        }
        .navigationTitle("Geteilt")
        .refreshable { await news.refreshShared() }
        .task { await news.refreshShared() }
    }
}
