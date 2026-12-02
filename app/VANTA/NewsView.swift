import SwiftUI

/// News list from the server. Tap opens the reader (reading mode for free articles, embedded browser
/// for paid ones, where the user signs in once); swipe hides the article.
struct NewsView: View {
    @ObservedObject var news: NewsManager
    @State private var reading: NewsItem?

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
                Text("VANTA lädt nur Überschrift und Anreißer. Der Artikel öffnet sich im Leser, Bezahlartikel im eingebetteten Browser, in dem du dich einmal mit deinem Abo anmeldest. Gemessen werden nur Lesezeit und Scrolltiefe, nie der Text.")
                    .font(.footnote).foregroundStyle(.secondary)
            }
        }
        .fullScreenCover(item: $reading) { item in
            ArticleReaderView(item: item, news: news)
        }
        .navigationTitle("Nachrichten")
        .refreshable { await news.refresh() }
        .task { await news.refresh() }
    }

    private func row(_ item: NewsItem) -> some View {
        Button {
            guard item.url != nil else { return }
            news.markOpened(item)
            reading = item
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
