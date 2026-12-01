import SwiftUI

/// "Briefing": everything important for the day. Sections the server did not send are simply
/// missing. The health part is only shown here, never in a notification.
struct BriefingView: View {
    @ObservedObject var manager: BriefingManager
    @ObservedObject var mailSort: MailSortManager
    /// A briefing from the archive; without it the current one is shown and refreshed.
    var fixed: Briefing?
    @Environment(\.openURL) private var openURL

    init(manager: BriefingManager, mailSort: MailSortManager, fixed: Briefing? = nil) {
        self.manager = manager
        self.mailSort = mailSort
        self.fixed = fixed
    }

    var body: some View {
        List {
            if let error = manager.lastError {
                Section { Text(error).font(.footnote).foregroundStyle(.red) }
            }
            if let briefing = fixed ?? manager.briefing {
                Section {
                    Text(briefing.kindTitle).font(.headline)
                    Text(timeLine(briefing)).font(.footnote).foregroundStyle(.secondary)
                }
                if fixed == nil && !briefing.isFor(Date()) {
                    Section {
                        Text("Das neueste Briefing ist vom \(briefing.day). Das von heute ist noch nicht da.")
                            .font(.footnote).foregroundStyle(.secondary)
                    }
                }
                if let overview = briefing.overview {
                    Section { Text(overview) }
                }
                ForEach(briefing.sections) { section in
                    if section.key == "sort" {
                        sortSection(section)
                    } else {
                    Section {
                        if let summary = section.summary {
                            Text(summary).font(.footnote).foregroundStyle(.secondary)
                        }
                        ForEach(section.items) { item in
                            row(item, in: section)
                        }
                    } header: {
                        Text(section.title)
                    }
                    }
                }
                if briefing.sections.isEmpty {
                    Section { Text("Nichts Besonderes.").foregroundStyle(.secondary) }
                }
                Section {
                    Text(briefing.composedWith == "ai"
                         ? "Mit kurzer Übersicht der KI. Der Gesundheitsteil entsteht ohne KI."
                         : "Als Liste ohne KI-Text.")
                        .font(.footnote).foregroundStyle(.secondary)
                }
            } else {
                Section { Text("Noch kein Briefing.").foregroundStyle(.secondary) }
            }
            if fixed == nil {
                Section {
                    NavigationLink("Archiv") { BriefingArchiveView(manager: manager, mailSort: mailSort) }
                }
            }
        }
        .navigationTitle(fixed?.kindTitle ?? "Briefing")
        .refreshable {
            guard fixed == nil else { return }
            await manager.refresh()
            await mailSort.refreshQuestions()
        }
        .task {
            guard fixed == nil else { return }
            await manager.refresh()
            await mailSort.refreshQuestions()
        }
    }

    /// Day and time the briefing was made (or last changed).
    private func timeLine(_ briefing: Briefing) -> String {
        let at = briefing.updatedAt ?? briefing.generatedAt
        let time = at.formatted(date: .abbreviated, time: .shortened)
        return "Für \(briefing.day), erstellt \(time)"
    }

    /// "Aussortieren?": the questions are the live ones from the server, so an answered one
    /// leaves the list with an animation. Without open questions only the summary stays
    /// (e.g. "Heute aussortiert: 3").
    @ViewBuilder
    private func sortSection(_ section: BriefingSection) -> some View {
        Section {
            if let summary = section.summary {
                Text(summary).font(.footnote).foregroundStyle(.secondary)
            }
            ForEach(mailSort.questions) { question in
                SortQuestionView(question: question, isBusy: mailSort.busy.contains(question.id)) { answer in
                    Task { await mailSort.answer(question, answer) }
                }
            }
            if mailSort.questions.isEmpty && mailSort.hasLoadedQuestions {
                Text("Keine offenen Fragen.").foregroundStyle(.secondary)
            }
            if let notice = mailSort.notice {
                Text(notice).font(.footnote).foregroundStyle(.secondary)
            }
            if let error = mailSort.lastError {
                Text(error).font(.footnote).foregroundStyle(.red)
            }
        } header: {
            Text(section.title)
        }
    }

    private func row(_ item: BriefingItem, in section: BriefingSection) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack(alignment: .firstTextBaseline) {
                if let at = item.at, section.key == "today" || section.key == "tomorrow" {
                    Text(at, style: .time).font(.subheadline.monospacedDigit()).foregroundStyle(.secondary)
                }
                Text(item.text).font(.body)
                Spacer()
                if let title = item.flagTitle {
                    Text(title).font(.caption.bold()).foregroundStyle(item.flag == "urgent" ? .red : .orange)
                }
            }
            if let detail = item.detail {
                Text(detail).font(.footnote).foregroundStyle(.secondary)
            }
            if let hint = item.hint {
                Label(hint, systemImage: "link").font(.caption).foregroundStyle(.secondary)
            }
            if let reason = item.reason {
                Text("Warum sehe ich das? \(reason)").font(.caption).foregroundStyle(.secondary)
            }
            HStack(spacing: 16) {
                if let url = item.url {
                    Button("Öffnen") { openURL(url) }.font(.caption)
                }
                Spacer()
                Button {
                    manager.rate(item, .useful)
                } label: {
                    Image(systemName: manager.rating(of: item) == .useful ? "hand.thumbsup.fill" : "hand.thumbsup")
                }
                .accessibilityLabel("Nützlich")
                Button {
                    manager.rate(item, .notUseful)
                } label: {
                    Image(systemName: manager.rating(of: item) == .notUseful ? "hand.thumbsdown.fill" : "hand.thumbsdown")
                }
                .accessibilityLabel("Nicht nützlich")
            }
            .buttonStyle(.borderless)
        }
        .padding(.vertical, 2)
    }
}

/// Earlier briefings, filtered by kind.
struct BriefingArchiveView: View {
    @ObservedObject var manager: BriefingManager
    @ObservedObject var mailSort: MailSortManager
    /// nil = all kinds.
    @State private var kind: BriefingKind?

    var body: some View {
        List {
            Section {
                Picker("Art", selection: $kind) {
                    Text("Alle").tag(BriefingKind?.none)
                    ForEach(BriefingKind.allCases) { Text($0.title).tag(BriefingKind?.some($0)) }
                }
                .pickerStyle(.segmented)
            }
            Section {
                ForEach(manager.archive) { briefing in
                    NavigationLink {
                        BriefingView(manager: manager, mailSort: mailSort, fixed: briefing)
                    } label: {
                        VStack(alignment: .leading) {
                            Text(briefing.kindTitle)
                            Text(briefing.day).font(.footnote).foregroundStyle(.secondary)
                        }
                    }
                }
                if manager.archive.isEmpty {
                    Text("Keine Briefings.").foregroundStyle(.secondary)
                }
            }
        }
        .navigationTitle("Archiv")
        .task(id: kind) { await manager.loadArchive(kind: kind?.rawValue) }
    }
}
