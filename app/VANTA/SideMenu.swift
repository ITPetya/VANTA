import SwiftUI

/// Everything the side menu can open (except the GitHub link, which leaves the app).
enum MenuDestination: Hashable {
    case newsfeed, briefing
    case health, insights, lab
    case calendar, mails, sorted, important
    case news, shared, interests, knowledge
    case sources
    case settings, help

    var title: String {
        switch self {
        case .newsfeed: "Newsfeed"
        case .briefing: "Briefing"
        case .health: "Werte und Trends"
        case .insights: "Erkenntnisse"
        case .lab: "Labor"
        case .calendar: "Termine und Stundenplan"
        case .mails: "Mails mit Handlung"
        case .sorted: "Aussortiert"
        case .important: "Wichtige Personen"
        case .news: "Nachrichten"
        case .shared: "Geteilt"
        case .interests: "Interessen"
        case .knowledge: "Wissensbasis"
        case .sources: "Quellen"
        case .settings: "Einstellungen"
        case .help: "Hilfe"
        }
    }

    var symbol: String {
        switch self {
        case .newsfeed: "square.text.square"
        case .briefing: "sun.max"
        case .health: "heart.text.square"
        case .insights: "lightbulb"
        case .lab: "testtube.2"
        case .calendar: "calendar"
        case .mails: "envelope"
        case .sorted: "tray.and.arrow.down"
        case .important: "person.crop.circle.badge.exclamationmark"
        case .news: "newspaper"
        case .shared: "square.and.arrow.down"
        case .interests: "star"
        case .knowledge: "point.3.connected.trianglepath.dotted"
        case .sources: "antenna.radiowaves.left.and.right"
        case .settings: "gearshape"
        case .help: "questionmark.circle"
        }
    }
}

enum AppInfo {
    /// Public repository, not a secret.
    static let repositoryURL = URL(string: "https://github.com/ITPetya/VANTA")

    static var version: String {
        let info = Bundle.main.infoDictionary
        let short = info?["CFBundleShortVersionString"] as? String ?? "?"
        let build = info?["CFBundleVersion"] as? String ?? "?"
        return "\(short) (\(build))"
    }
}

/// Side menu: categories on top (scrollable), fixed entries at the bottom.
struct SideMenuView: View {
    @Binding var selection: MenuDestination
    let insightsNewCount: Int
    let onSelect: () -> Void
    @Environment(\.openURL) private var openURL

    private let categories: [(String, [MenuDestination])] = [
        ("Überblick", [.newsfeed, .briefing]),
        ("Gesundheit", [.health, .insights, .lab]),
        ("Alltag", [.calendar, .mails, .sorted, .important]),
        ("Wissen", [.news, .shared, .interests, .knowledge]),
        ("Verbindungen", [.sources]),
    ]

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            Image("Schriftzug")
                .renderingMode(.template)
                .resizable()
                .scaledToFit()
                .frame(height: 20)
                .foregroundStyle(.primary)
                .padding(.horizontal, 20)
                .padding(.vertical, 20)
                .accessibilityLabel("VANTA")
            ScrollView {
                VStack(alignment: .leading, spacing: 18) {
                    ForEach(categories, id: \.0) { title, entries in
                        VStack(alignment: .leading, spacing: 2) {
                            Text(title).font(.caption.weight(.semibold))
                                .foregroundStyle(.secondary)
                                .padding(.horizontal, 20)
                                .accessibilityAddTraits(.isHeader)
                            ForEach(entries, id: \.self) { entry in row(entry) }
                        }
                    }
                }
                .padding(.bottom, 12)
            }
            Divider()
            VStack(alignment: .leading, spacing: 2) {
                row(.settings)
                row(.help)
                Button {
                    if let url = AppInfo.repositoryURL { openURL(url) }
                    onSelect()
                } label: {
                    Label("GitHub", systemImage: "chevron.left.forwardslash.chevron.right")
                        .padding(.horizontal, 20).padding(.vertical, 10)
                        .frame(maxWidth: .infinity, alignment: .leading)
                }
                .buttonStyle(.plain)
                .accessibilityHint("Öffnet das Repository im Browser")
                Text("Version \(AppInfo.version)")
                    .font(.caption).foregroundStyle(.secondary)
                    .padding(.horizontal, 20).padding(.top, 4).padding(.bottom, 12)
            }
            .padding(.top, 6)
        }
        .frame(maxHeight: .infinity, alignment: .top)
        .background(Color(.systemBackground))
    }

    private func row(_ entry: MenuDestination) -> some View {
        Button {
            selection = entry
            onSelect()
        } label: {
            HStack {
                Label(entry.title, systemImage: entry.symbol)
                Spacer()
                if entry == .insights, insightsNewCount > 0 {
                    Text("\(insightsNewCount) neu")
                        .font(.caption.bold()).foregroundStyle(.blue)
                }
            }
            .padding(.horizontal, 20).padding(.vertical, 10)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(selection == entry ? Color(.secondarySystemBackground) : Color.clear)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityAddTraits(selection == entry ? .isSelected : [])
    }
}

/// Slides in from the left (80 % of the width), dims the rest. Opens with the menu button or
/// a swipe from the left edge, follows the finger, closes on tap on the dimmed area, on a
/// swipe to the left and after choosing an entry. Always animated: the menu stays in the
/// view hierarchy and only its offset changes.
struct SideMenuContainer<Content: View, Menu: View>: View {
    @Binding var isOpen: Bool
    @ViewBuilder let content: () -> Content
    @ViewBuilder let menu: () -> Menu
    /// Horizontal finger movement of a running drag (positive = to the right).
    @State private var drag: CGFloat = 0
    @State private var dragging = false

    /// Width of the strip at the left edge in which a swipe opens the menu.
    private let edgeWidth: CGFloat = 24

    var body: some View {
        GeometryReader { proxy in
            let width = proxy.size.width * 0.8
            let base: CGFloat = isOpen ? 0 : -width
            let offset = min(0, max(-width, base + drag))
            let progress = 1 + offset / width  // 0 closed ... 1 open
            ZStack(alignment: .leading) {
                content()
                    .accessibilityHidden(isOpen)
                    .simultaneousGesture(isOpen ? nil : edgeGesture(width: width))
                Color.black
                    .opacity(0.4 * progress)
                    .ignoresSafeArea()
                    .allowsHitTesting(isOpen)
                    .onTapGesture { setOpen(false) }
                    .gesture(isOpen ? closeGesture(width: width) : nil)
                    .accessibilityHidden(!isOpen)
                    .accessibilityLabel("Menü schließen")
                    .accessibilityAddTraits(.isButton)
                menu()
                    .frame(width: width)
                    .frame(maxHeight: .infinity)
                    .shadow(radius: progress > 0 ? 8 : 0)
                    .offset(x: offset)
                    .gesture(isOpen ? closeGesture(width: width) : nil)
                    .accessibilityHidden(!isOpen)
                    .allowsHitTesting(isOpen)
            }
        }
    }

    /// Swipe from the left edge to the right opens the menu.
    private func edgeGesture(width: CGFloat) -> some Gesture {
        DragGesture(minimumDistance: 10)
            .onChanged { value in
                guard value.startLocation.x <= edgeWidth || dragging else { return }
                guard value.translation.width > 0 else { return }
                dragging = true
                drag = value.translation.width
            }
            .onEnded { value in
                guard dragging else { return }
                dragging = false
                let open = value.predictedEndTranslation.width > width / 3
                withAnimation(.spring(response: 0.3, dampingFraction: 0.9)) {
                    drag = 0
                    if open { isOpen = true }
                }
            }
    }

    /// Swipe to the left while open closes the menu.
    private func closeGesture(width: CGFloat) -> some Gesture {
        DragGesture(minimumDistance: 10)
            .onChanged { value in drag = min(0, value.translation.width) }
            .onEnded { value in
                let close = value.predictedEndTranslation.width < -width / 3
                withAnimation(.spring(response: 0.3, dampingFraction: 0.9)) {
                    drag = 0
                    if close { isOpen = false }
                }
            }
    }

    private func setOpen(_ open: Bool) {
        withAnimation(.easeInOut(duration: 0.25)) { isOpen = open }
    }

}
