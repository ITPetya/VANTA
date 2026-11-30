import SwiftUI

/// Start page "Newsfeed": cards from `GET /v1/feed`, selected and sorted by the server.
/// With `kind` set, only cards of that kind are shown (e.g. "mail").
struct FeedView: View {
    @ObservedObject var feed: FeedManager
    /// Questions of the mail sorting, shown as card on top of the newsfeed (not in the filtered
    /// views).
    var mailSort: MailSortManager?
    var kind: String?
    var title = "Newsfeed"
    /// Opens a card: the detail view, or the briefing for the briefing card.
    let onOpenTarget: (FeedCard) -> Void

    private var cards: [FeedCard] {
        guard let kind else { return feed.cards }
        return feed.cards.filter { $0.kind == kind }
    }

    var body: some View {
        List {
            if !feed.unavailable.isEmpty {
                Text("Nicht verfügbar: \(feed.unavailable.map(kindName).joined(separator: ", ")). Das heißt nicht, dass es nichts Neues gibt.")
                    .font(.footnote).foregroundStyle(.orange)
                    .listRowSeparator(.hidden)
            }
            if kind == nil, let mailSort {
                SortQuestionsCard(manager: mailSort)
                    .listRowSeparator(.hidden)
                    .listRowBackground(Color.clear)
                    .listRowInsets(EdgeInsets(top: 6, leading: 16, bottom: 6, trailing: 16))
            }
            if cards.isEmpty {
                placeholder
                    .listRowSeparator(.hidden)
                    .listRowBackground(Color.clear)
            }
            ForEach(cards) { card in
                FeedCardView(
                    card: card,
                    rating: feed.rating(for: card),
                    onTap: { open(card) },
                    onRate: { feed.rate(card, $0) })
                    .onAppear { feed.markSeen(card) }
                    .listRowSeparator(.hidden)
                    .listRowBackground(Color.clear)
                    .listRowInsets(EdgeInsets(top: 6, leading: 16, bottom: 6, trailing: 16))
                    .swipeActions(edge: .trailing, allowsFullSwipe: true) {
                        Button("Ausblenden", systemImage: "eye.slash") { feed.dismiss(card) }
                            .tint(.gray)
                    }
            }
        }
        .listStyle(.plain)
        .navigationTitle(title)
        .refreshable {
            await feed.refresh()
            await mailSort?.refreshQuestions()
        }
    }

    @ViewBuilder
    private var placeholder: some View {
        if !feed.isRegistered {
            message("Noch nicht verbunden", "Trage unter Einstellungen die Serveradresse ein und registriere das Gerät.", "link")
        } else if !feed.hasLoaded || feed.isLoading {
            HStack {
                Spacer()
                ProgressView("Lade ...")
                Spacer()
            }
            .padding(.vertical, 40)
        } else if feed.lastError != nil {
            message("Der Feed konnte nicht geladen werden", "Die Status-Kapsel oben rechts zeigt, was gestört ist. Zum Wiederholen nach unten ziehen.", "exclamationmark.triangle")
        } else {
            message("Alles ruhig", "Im Moment gibt es nichts Neues für dich. Ziehe nach unten, um zu aktualisieren.", "checkmark.circle")
        }
    }

    private func message(_ title: String, _ text: String, _ symbol: String) -> some View {
        VStack(spacing: 8) {
            Image(systemName: symbol).font(.largeTitle).foregroundStyle(.secondary)
            Text(title).font(.headline)
            Text(text).font(.subheadline).foregroundStyle(.secondary).multilineTextAlignment(.center)
        }
        .frame(maxWidth: .infinity)
        .padding(.vertical, 40)
        .accessibilityElement(children: .combine)
    }

    private func open(_ card: FeedCard) {
        onOpenTarget(card)
    }

    private func kindName(_ kind: String) -> String {
        FeedCard(
            id: "", kind: kind, title: "", text: "", at: Date(), priority: 1, reason: "",
            target: FeedTarget(type: "", id: "", link: nil), read: true, feedback: nil
        ).kindTitle
    }
}

struct FeedCardView: View {
    let card: FeedCard
    let rating: FeedEventKind?
    let onTap: () -> Void
    let onRate: (FeedEventKind) -> Void
    @State private var showReason = false

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Button(action: onTap) {
                VStack(alignment: .leading, spacing: 6) {
                    HStack(spacing: 6) {
                        Image(systemName: card.symbol)
                        Text(card.kindTitle)
                        Spacer()
                        Text(card.at, style: .relative)
                    }
                    .font(.caption).foregroundStyle(.secondary)
                    Text(card.title)
                        .font(.headline)
                        .foregroundStyle(.primary)
                        .multilineTextAlignment(.leading)
                    if !card.text.isEmpty {
                        Text(card.text)
                            .font(.subheadline).foregroundStyle(.primary.opacity(0.8))
                            .lineLimit(4)
                            .multilineTextAlignment(.leading)
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityHint("Öffnet die Details")
            HStack {
                Button(showReason ? "Weniger" : "Warum sehe ich das?") {
                    withAnimation { showReason.toggle() }
                }
                .font(.caption)
                Spacer()
                Button { onRate(.useful) } label: {
                    Image(systemName: rating == .useful ? "hand.thumbsup.fill" : "hand.thumbsup")
                }
                .accessibilityLabel("Nützlich")
                Button { onRate(.notUseful) } label: {
                    Image(systemName: rating == .notUseful ? "hand.thumbsdown.fill" : "hand.thumbsdown")
                }
                .accessibilityLabel("Nicht nützlich")
            }
            .buttonStyle(.borderless)
            if showReason {
                Text(card.reason).font(.caption).foregroundStyle(.secondary)
            }
        }
        .padding(14)
        .background(RoundedRectangle(cornerRadius: 14).fill(Color(.secondarySystemBackground)))
        // Only opened cards are read; they fade back so new ones stand out.
        .opacity(card.read ? 0.55 : 1)
        .animation(.easeInOut(duration: 0.2), value: card.read)
    }
}
