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
    @State private var selection: MenuDestination = .newsfeed
    @State private var menuOpen = false

    var body: some View {
        SideMenuContainer(isOpen: $menuOpen) {
            NavigationStack {
                screen
                    .id(selection)
                    .navigationBarTitleDisplayMode(.inline)
                    .toolbar {
                        ToolbarItem(placement: .topBarLeading) {
                            Button {
                                withAnimation(.easeInOut(duration: 0.25)) { menuOpen = true }
                            } label: {
                                Image(systemName: "line.3.horizontal")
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
                    }
            }
        } menu: {
            SideMenuView(selection: $selection, insightsNewCount: insights.newCount) {
                withAnimation(.easeInOut(duration: 0.25)) { menuOpen = false }
            }
        }
    }

    @ViewBuilder
    private var screen: some View {
        switch selection {
        case .newsfeed:
            FeedView(feed: feed, onOpenTarget: openTarget)
        case .mails:
            FeedView(feed: feed, kind: "mail", title: "Mails mit Handlung", onOpenTarget: openTarget)
        case .briefing: BriefingView(manager: briefing)
        case .health: HealthOverviewView(health: health)
        case .insights: InsightsView(insights: insights)
        case .lab: LabView()
        case .calendar: CalendarView(calendar: calendar)
        case .news: NewsView(news: news)
        case .interests: InterestsView()
        case .sources: SourcesView(health: health, calendar: calendar)
        case .settings: SettingsView(notifications: notifications, uploader: uploader)
        case .help: HelpView()
        }
    }

    /// Cards that are not articles lead to the matching screen. Mails have no detail screen
    /// of their own: the text is already on the card.
    private func openTarget(_ card: FeedCard) {
        switch card.kind {
        case "briefing": selection = .briefing
        case "insight": selection = .insights
        case "today": selection = .calendar
        default: break
        }
    }
}
