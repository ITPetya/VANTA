import SwiftUI

/// Everything the side menu can open (except the GitHub link, which leaves the app).
enum MenuDestination: Hashable {
    case newsfeed, briefing
    case health, insights, lab
    case calendar, mails
    case news, interests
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
        case .news: "Nachrichten"
        case .interests: "Interessen"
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
        case .news: "newspaper"
        case .interests: "star"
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
        ("Alltag", [.calendar, .mails]),
        ("Wissen", [.news, .interests]),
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

/// Slides in from the left (80 % of the width), dims the rest. Closes on tap on the dimmed
/// area, on swipe to the left and after choosing an entry.
struct SideMenuContainer<Content: View, Menu: View>: View {
    @Binding var isOpen: Bool
    @ViewBuilder let content: () -> Content
    @ViewBuilder let menu: () -> Menu
    @State private var drag: CGFloat = 0

    var body: some View {
        GeometryReader { proxy in
            let width = proxy.size.width * 0.8
            // Only moves to the left while open; never beyond the closed position.
            let offset = isOpen ? min(0, drag) : -width
            ZStack(alignment: .leading) {
                content()
                    .accessibilityHidden(isOpen)
                if isOpen {
                    Color.black
                        .opacity(0.4 * (1 + Double(offset) / Double(width)))
                        .ignoresSafeArea()
                        .onTapGesture { close() }
                        .accessibilityLabel("Menü schließen")
                        .accessibilityAddTraits(.isButton)
                    menu()
                        .frame(width: width)
                        .frame(maxHeight: .infinity)
                        .shadow(radius: 8)
                        .offset(x: offset)
                        .gesture(
                            DragGesture()
                                .onChanged { drag = $0.translation.width }
                                .onEnded { value in
                                    if value.translation.width < -width / 4 { close() }
                                    withAnimation(.easeOut(duration: 0.2)) { drag = 0 }
                                })
                        .transition(.move(edge: .leading))
                }
            }
        }
    }

    private func close() {
        withAnimation(.easeInOut(duration: 0.25)) { isOpen = false }
    }
}
