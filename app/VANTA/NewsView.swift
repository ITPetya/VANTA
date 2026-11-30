import SwiftUI

/// News list from the server. Tap opens the link (Safari, or the publisher's app via
/// universal links, where the subscription is signed in); swipe hides the article.
struct NewsView: View {
    @ObservedObject var news: NewsManager
    @Environment(\.openURL) private var openURL

    var body: some View {
        List {
            if news.items.isEmpty {
                Section { Text("Noch keine Nachrichten.").foregroundStyle(.secondary) }
            }
            ForEach(news.items) { item in
                row(item)
                    .swipeActions(edge: .trailing, allowsFullSwipe: true) {
                        Button(role: .destructive) {
                            news.dismiss(item)
                        } label: {
                            Label("Ausblenden", systemImage: "eye.slash")
                        }
                    }
                    .onAppear { news.markShown(item) }
            }
            if let error = news.lastError {
                Section { Text(error).font(.footnote).foregroundStyle(.red) }
            }
            Section {
                LabeledContent("Zuletzt abgerufen") {
                    if let last = news.lastFetch { Text(last, style: .relative) } else { Text("nie") }
                }
                Text("VANTA lädt nur Überschrift und Anreißer. Der Artikel öffnet sich über den Link mit deinem Abo.")
                    .font(.footnote).foregroundStyle(.secondary)
            }
        }
        .navigationTitle("Nachrichten")
        .refreshable { await news.refresh() }
        .task { await news.refresh() }
    }

    private func row(_ item: NewsItem) -> some View {
        Button {
            guard let url = item.url else { return }
            news.markOpened(item)
            openURL(url)
        } label: {
            VStack(alignment: .leading, spacing: 4) {
                HStack(spacing: 6) {
                    Text([item.source, item.section].compactMap { $0 }.joined(separator: " · "))
                    if item.paywall { Text("Abo").bold().foregroundStyle(.orange) }
                    Spacer()
                    Text(item.publishedAt, style: .relative)
                }
                .font(.caption).foregroundStyle(.secondary)
                Text(item.title)
                    .font(.headline)
                    .foregroundStyle(item.opened ? .secondary : .primary)
                if let summary = item.summary {
                    Text(summary).font(.subheadline).foregroundStyle(.secondary).lineLimit(3)
                }
            }
        }
        .buttonStyle(.plain)
    }
}
