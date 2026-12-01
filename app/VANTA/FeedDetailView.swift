import SwiftUI

/// Detail of one feed card, built from `GET /v1/feed/cards/{id}`: head with title and time,
/// fields as a list, the text below, a button for the article link, "Warum sehe ich das?" and
/// the rating. Opening it reports `opened` (the card becomes read).
struct FeedDetailView: View {
    @ObservedObject var feed: FeedManager
    let card: FeedCard
    @State private var detail: FeedDetail?
    @State private var failed = false
    @State private var isLoading = true
    @State private var showReason = false
    @State private var importantNote: String?
    @Environment(\.openURL) private var openURL

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 16) {
                head
                if let detail {
                    if !detail.fields.isEmpty { fields(detail.fields) }
                    if let text = detail.body, !text.isEmpty {
                        Text(text)
                            .font(.body)
                            .textSelection(.enabled)
                            .frame(maxWidth: .infinity, alignment: .leading)
                    }
                    if let related = detail.related, !related.isEmpty {
                        VStack(alignment: .leading, spacing: 8) {
                            Text("Hängt zusammen mit").font(.headline)
                            ForEach(related) { item in
                                VStack(alignment: .leading, spacing: 2) {
                                    Text("\(item.kindTitle): \(item.title)").font(.subheadline.bold())
                                    Text(item.reason).font(.footnote).foregroundStyle(.secondary)
                                }
                            }
                        }
                        .frame(maxWidth: .infinity, alignment: .leading)
                    }
                    if let url = detail.url {
                        Button {
                            openURL(url)
                        } label: {
                            Label("Artikel öffnen", systemImage: "safari")
                                .frame(maxWidth: .infinity)
                        }
                        .buttonStyle(.borderedProminent)
                    }
                } else if isLoading {
                    ProgressView("Lade ...").frame(maxWidth: .infinity).padding(.vertical, 24)
                } else if failed {
                    failure
                }
                if card.kind == "mail" { importantButtons }
                Divider()
                footer
            }
            .padding(16)
        }
        .navigationTitle(card.kindTitle)
        .navigationBarTitleDisplayMode(.inline)
        .task {
            feed.markOpened(card)
            await load()
        }
    }

    private var head: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 6) {
                Image(systemName: card.symbol)
                Text(card.kindTitle)
            }
            .font(.caption).foregroundStyle(.secondary)
            Text(detail?.title ?? card.title).font(.title3.weight(.semibold))
            Text((detail?.at ?? card.at).formatted(date: .abbreviated, time: .shortened))
                .font(.caption).foregroundStyle(.secondary)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    private func fields(_ rows: [FeedDetailField]) -> some View {
        VStack(spacing: 0) {
            ForEach(Array(rows.enumerated()), id: \.offset) { index, row in
                VStack(alignment: .leading, spacing: 2) {
                    Text(row.label).font(.caption).foregroundStyle(.secondary)
                    Text(row.value).font(.subheadline).textSelection(.enabled)
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(.vertical, 8)
                if index < rows.count - 1 { Divider() }
            }
        }
        .padding(.horizontal, 14)
        .background(RoundedRectangle(cornerRadius: 14).fill(Color(.secondarySystemBackground)))
    }

    /// "Mark sender as important": the server knows the address, the app never needs it.
    private var importantButtons: some View {
        VStack(alignment: .leading, spacing: 8) {
            Menu {
                Button("Sofort melden") { markSender(level: "immediate") }
                Button("Nur hervorheben") { markSender(level: "highlight") }
            } label: {
                Label("Absender als wichtig markieren", systemImage: "person.crop.circle.badge.exclamationmark")
                    .frame(maxWidth: .infinity)
            }
            .buttonStyle(.bordered)
            if let note = importantNote {
                Text(note).font(.footnote).foregroundStyle(.secondary)
            }
        }
    }

    private func markSender(level: String) {
        Task {
            do {
                try await ServerClient().markSenderImportant(mailID: card.target.id, level: level)
                importantNote = "Der Absender steht jetzt auf der Liste \"Wichtige Personen\"."
            } catch {
                importantNote = "Das hat nicht geklappt: \(error.localizedDescription)"
            }
        }
    }

    /// Without the detail the card itself is shown, so the screen is never empty.
    private var failure: some View {
        VStack(alignment: .leading, spacing: 10) {
            if !card.text.isEmpty { Text(card.text).font(.body) }
            Text("Die Details konnten nicht geladen werden. Die Status-Kapsel oben rechts zeigt, was gestört ist.")
                .font(.footnote).foregroundStyle(.orange)
            Button("Erneut versuchen") { Task { await load() } }
        }
    }

    private var footer: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack {
                Button(showReason ? "Weniger" : "Warum sehe ich das?") {
                    withAnimation { showReason.toggle() }
                }
                .font(.footnote)
                Spacer()
                let rating = currentRating
                Button { feed.rate(card, .useful, current: rating) } label: {
                    Image(systemName: rating == .useful ? "hand.thumbsup.fill" : "hand.thumbsup")
                }
                .accessibilityLabel("Nützlich")
                Button { feed.rate(card, .notUseful, current: rating) } label: {
                    Image(systemName: rating == .notUseful ? "hand.thumbsdown.fill" : "hand.thumbsdown")
                }
                .accessibilityLabel("Nicht nützlich")
            }
            .buttonStyle(.borderless)
            if showReason {
                Text(card.reason).font(.footnote).foregroundStyle(.secondary)
            }
        }
    }

    /// Unconfirmed local rating first, then the newest server value (detail or card).
    private var currentRating: FeedEventKind? {
        feed.ratings[card.id] ?? FeedEventKind(rating: detail?.feedback ?? card.feedback)
    }

    private func load() async {
        isLoading = true
        failed = false
        do {
            detail = try await feed.loadDetail(card)
        } catch {
            failed = true
        }
        isLoading = false
    }
}
