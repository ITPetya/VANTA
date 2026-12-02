import SwiftUI

/// Root of the app: header with menu and status capsule, side menu, selected screen.
struct RootView: View {
    @ObservedObject var health: HealthKitManager
    @ObservedObject var notifications: NotificationManager
    @ObservedObject var uploader: UploadManager
    @ObservedObject var insights: InsightsManager
    @ObservedObject var news: NewsManager
    @ObservedObject var calendar: CalendarManager
    @ObservedObject var briefing: BriefingManager
    @ObservedObject var feed: FeedManager
    @ObservedObject var mailSort: MailSortManager
    @ObservedObject private var navigator = AppNavigator.shared
    @State private var selection: MenuDestination = .newsfeed
    @State private var menuOpen = false
    /// Details opened from the feed are pushed, so they slide in and have a back button.
    @State private var path: [AppRoute] = []

    var body: some View {
        SideMenuContainer(isOpen: $menuOpen) {
            NavigationStack(path: $path) {
                screen(for: selection)
                    .id(selection)
                    .transition(.opacity)
                    .navigationDestination(for: AppRoute.self) { route in
                        switch route {
                        case .screen(let destination): screen(for: destination)
                        case .card(let card): FeedDetailView(feed: feed, card: card)
                        }
                    }
                    .navigationBarTitleDisplayMode(.inline)
                    .toolbar {
                        ToolbarItem(placement: .topBarLeading) {
                            Button {
                                withAnimation(.easeInOut(duration: 0.25)) { menuOpen = true }
                            } label: {
                                // Square frame: the wide symbol would otherwise make the glass
                            // background of the toolbar button slightly oval.
                            Image(systemName: "line.3.horizontal")
                                .font(.body.weight(.semibold))
                                .frame(width: 24, height: 24)
                            }
                            .accessibilityLabel("Menü")
                        }
                        // Wordmark, rendered as a template so it follows the text color.
                        ToolbarItem(placement: .principal) {
                            Image("Schriftzug")
                                .renderingMode(.template)
                                .resizable()
                                .scaledToFit()
                                .frame(height: 20)
                                .foregroundStyle(.primary)
                                .accessibilityLabel("VANTA")
                        }
                        ToolbarItem(placement: .topBarTrailing) {
                            StatusCapsule(uploader: uploader)
                        }
                        .withoutSharedBackground()
                    }
            }
        } menu: {
            SideMenuView(selection: menuSelection, insightsNewCount: insights.newCount) {
                withAnimation(.easeInOut(duration: 0.25)) { menuOpen = false }
            }
        }
        // A tapped notification opens its part of the app, also after a cold start.
        .onAppear(perform: openPendingTarget)
        .onChange(of: navigator.pending) { _, _ in openPendingTarget() }
    }

    private func openPendingTarget() {
        guard let target = navigator.consume() else { return }
        withAnimation(.easeInOut(duration: 0.25)) {
            menuOpen = false
            path = []
            switch target {
            case .screen(let destination):
                selection = destination
            case .mail(let id):
                if let card = feed.cards.first(where: { $0.id == "mail:\(id)" }) {
                    selection = .newsfeed
                    path = [.card(card)]
                } else {
                    selection = .mails
                }
            }
        }
    }

    /// Choosing an entry in the menu replaces the screen with a short cross-fade and
    /// clears details opened from the feed.
    private var menuSelection: Binding<MenuDestination> {
        Binding(
            get: { selection },
            set: { newValue in
                withAnimation(.easeInOut(duration: 0.25)) {
                    path = []
                    selection = newValue
                }
            })
    }

    @ViewBuilder
    private func screen(for destination: MenuDestination) -> some View {
        switch destination {
        case .newsfeed:
            FeedView(feed: feed, mailSort: mailSort, onOpenTarget: openTarget)
        case .mails:
            FeedView(feed: feed, kind: "mail", title: "Mails mit Handlung", onOpenTarget: openTarget)
        case .sorted: SortedView(manager: mailSort)
        case .important: ImportantView()
        case .briefing: BriefingView(manager: briefing, mailSort: mailSort)
        case .health: HealthOverviewView(health: health)
        case .insights: InsightsView(insights: insights)
        case .lab: LabView()
        case .calendar: CalendarView(calendar: calendar)
        case .news: NewsView(news: news)
        case .shared: SharedLinksView(news: news)
        case .interests: InterestsView()
        case .knowledge: KnowledgeView()
        case .sources: SourcesView(health: health, calendar: calendar)
        case .settings: SettingsView(notifications: notifications, uploader: uploader)
        case .help: HelpView()
        }
    }

    /// Every card opens its detail view. Only the briefing card opens the briefing as before.
    private func openTarget(_ card: FeedCard) {
        if card.kind == "briefing" {
            feed.markOpened(card)
            path.append(.screen(.briefing))
        } else {
            path.append(.card(card))
        }
    }
}

/// What can be pushed on the navigation stack: a screen of the menu or the detail of a card.
enum AppRoute: Hashable {
    case screen(MenuDestination)
    case card(FeedCard)
}

extension ToolbarContent {
    /// From iOS 26 the toolbar puts every item on a glass capsule of its own. Items that
    /// draw their own capsule switch it off to avoid a double frame.
    @ToolbarContentBuilder
    func withoutSharedBackground() -> some ToolbarContent {
        if #available(iOS 26.0, *) {
            self.sharedBackgroundVisibility(.hidden)
        } else {
            self
        }
    }
}
