import SwiftUI

/// One question "Aussortieren?" with its buttons. Used in the briefing and as card in the feed.
/// The two main answers are buttons, the standing rules sit in a menu.
struct SortQuestionView: View {
    let question: SortQuestion
    let isBusy: Bool
    let onAnswer: (SortAnswer) -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(question.senderName).font(.caption).foregroundStyle(.secondary)
            Text(question.subject.isEmpty ? "(ohne Betreff)" : question.subject)
                .font(.headline)
            if !question.summary.isEmpty {
                Text(question.summary).font(.subheadline).foregroundStyle(.secondary)
            }
            HStack(spacing: 10) {
                Button { onAnswer(.sort) } label: {
                    Text("Aussortieren").frame(maxWidth: .infinity)
                }
                .buttonStyle(.borderedProminent)
                Button { onAnswer(.keep) } label: {
                    Text("Behalten").frame(maxWidth: .infinity)
                }
                .buttonStyle(.bordered)
                Menu {
                    Button("Absender immer aussortieren", systemImage: "tray.and.arrow.down") {
                        onAnswer(.alwaysSort)
                    }
                    Button("Absender nie aussortieren", systemImage: "hand.raised") {
                        onAnswer(.neverSort)
                    }
                } label: {
                    Image(systemName: "ellipsis.circle").font(.title3)
                }
                .accessibilityLabel("Weitere Antworten")
            }
            .disabled(isBusy)
        }
        .padding(.vertical, 2)
        .accessibilityElement(children: .contain)
    }
}

/// The questions as card at the top of the newsfeed. Disappears with an animation when the
/// last question is answered.
struct SortQuestionsCard: View {
    @ObservedObject var manager: MailSortManager

    var body: some View {
        if !manager.questions.isEmpty {
            VStack(alignment: .leading, spacing: 12) {
                HStack(spacing: 6) {
                    Image(systemName: "tray.and.arrow.down")
                    Text("Aussortieren?")
                    Spacer()
                    Text("\(manager.questions.count)")
                }
                .font(.caption).foregroundStyle(.secondary)
                ForEach(manager.questions) { question in
                    SortQuestionView(
                        question: question, isBusy: manager.busy.contains(question.id)
                    ) { answer in
                        Task { await manager.answer(question, answer) }
                    }
                    .transition(.asymmetric(insertion: .opacity, removal: .opacity.combined(with: .move(edge: .trailing))))
                    if question.id != manager.questions.last?.id { Divider() }
                }
                if let notice = manager.notice {
                    Text(notice).font(.caption).foregroundStyle(.secondary)
                }
            }
            .padding(14)
            .background(RoundedRectangle(cornerRadius: 14).fill(Color(.secondarySystemBackground)))
            .transition(.opacity.combined(with: .scale(scale: 0.96)))
        }
    }
}

/// "Aussortiert": the mails of the last 30 days with reason and date, counters on top.
/// Swipe or button brings a mail back into the inbox.
struct SortedView: View {
    @ObservedObject var manager: MailSortManager
    @State private var loaded = false

    var body: some View {
        List {
            if let error = manager.lastError {
                Section { Text(error).font(.footnote).foregroundStyle(.red) }
            }
            if let notice = manager.notice {
                Section { Text(notice).font(.footnote).foregroundStyle(.secondary) }
            }
            let counts = SortSettings.counts(manager.sorted)
            Section {
                HStack {
                    counter("Heute", counts.today)
                    Divider()
                    counter("Diese Woche", counts.week)
                }
                .accessibilityElement(children: .combine)
            }
            Section("Letzte 30 Tage") {
                if manager.sorted.isEmpty {
                    Text(loaded ? "Es wurde noch nichts aussortiert." : "Lade ...")
                        .foregroundStyle(.secondary)
                }
                ForEach(manager.sorted) { mail in
                    row(mail)
                        .swipeActions(edge: .trailing, allowsFullSwipe: true) {
                            if !mail.isBackInInbox && !mail.isRestorePending {
                                Button("Zurück", systemImage: "arrow.uturn.backward") {
                                    Task { await manager.restore(mail) }
                                }
                                .tint(.blue)
                            }
                        }
                }
            }
            Section {
                NavigationLink {
                    SortRulesView(manager: manager)
                } label: {
                    Label("Regeln ansehen", systemImage: "list.bullet")
                }
            } footer: {
                Text("VANTA verschiebt nur in den Ordner VANTA/Aussortiert und löscht nie etwas.")
            }
        }
        .navigationTitle("Aussortiert")
        .refreshable { await manager.refreshSorted() }
        .task {
            await manager.refreshSorted()
            loaded = true
        }
    }

    private func counter(_ title: String, _ value: Int) -> some View {
        VStack {
            Text("\(value)").font(.title.bold().monospacedDigit())
            Text(title).font(.caption).foregroundStyle(.secondary)
        }
        .frame(maxWidth: .infinity)
    }

    private func row(_ mail: SortedMail) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(mail.sender.isEmpty ? "Unbekannter Absender" : mail.sender)
                .font(.caption).foregroundStyle(.secondary)
            Text(mail.subject.isEmpty ? "(ohne Betreff)" : mail.subject).font(.body)
            HStack {
                Text(mail.reasonText)
                Spacer()
                Text(mail.movedAt, format: .dateTime.day().month().hour().minute())
            }
            .font(.caption).foregroundStyle(.secondary)
            if mail.isBackInInbox {
                Label("Zurück im Posteingang", systemImage: "checkmark.circle")
                    .font(.caption).foregroundStyle(.green)
            } else if mail.isRestorePending {
                Label("Kommt beim nächsten Lauf zurück", systemImage: "clock")
                    .font(.caption).foregroundStyle(.orange)
            } else {
                Button("Zurück in den Posteingang", systemImage: "arrow.uturn.backward") {
                    Task { await manager.restore(mail) }
                }
                .font(.caption)
                .buttonStyle(.borderless)
                .disabled(manager.busy.contains(mail.id))
            }
        }
        .padding(.vertical, 2)
    }
}

/// The learned rules (always, never) with deleting.
struct SortRulesView: View {
    @ObservedObject var manager: MailSortManager
    @State private var loaded = false

    var body: some View {
        List {
            if let error = manager.lastError {
                Section { Text(error).font(.footnote).foregroundStyle(.red) }
            }
            if manager.rules.isEmpty {
                Text(loaded ? "Noch keine Regeln. Sie entstehen, wenn du bei einer Frage \"Absender immer aussortieren\" oder \"nie\" wählst." : "Lade ...")
                    .foregroundStyle(.secondary)
            }
            ForEach(SortRuleGroup.all) { group in
                let rules = manager.rules.filter { $0.verdict == group.verdict }
                if !rules.isEmpty {
                    Section(group.title) {
                        ForEach(rules) { rule in
                            VStack(alignment: .leading, spacing: 2) {
                                Text(rule.value)
                                Text(rule.kindText).font(.caption).foregroundStyle(.secondary)
                            }
                            .swipeActions(edge: .trailing, allowsFullSwipe: true) {
                                Button("Löschen", systemImage: "trash", role: .destructive) {
                                    Task { await manager.deleteRule(rule) }
                                }
                            }
                        }
                    }
                }
            }
            if !manager.rules.isEmpty {
                Section {
                    Text("Nach links wischen löscht eine Regel. Schutzregeln (z. B. Mails mit Frist) gelten immer, auch bei \"immer aussortieren\".")
                        .font(.footnote).foregroundStyle(.secondary)
                }
            }
        }
        .navigationTitle("Regeln")
        .refreshable { await manager.refreshRules() }
        .task {
            await manager.refreshRules()
            loaded = true
        }
    }
}

private struct SortRuleGroup: Identifiable {
    let verdict: String
    let title: String
    var id: String { verdict }
    static let all = [
        SortRuleGroup(verdict: "always", title: "Immer aussortieren"),
        SortRuleGroup(verdict: "never", title: "Nie aussortieren"),
    ]
}

/// Section in the detail of a mail account: the switch "Werbung aussortieren" (off by
/// default, switching on needs Face ID) with the explanation and the trial mode.
struct MailSortSettingsSection: View {
    @ObservedObject var sources: SourcesManager
    @ObservedObject var sort: MailSortManager
    let source: ServerSource
    @State private var busy = false
    @State private var error: String?

    private var enabled: Bool { SortSettings.isEnabled(source) }

    var body: some View {
        Section {
            Toggle("Werbung aussortieren", isOn: Binding(
                get: { enabled },
                set: { value in change(to: value) }))
                .disabled(busy)
            Text("VANTA verschiebt Werbung und Newsletter aus dem Posteingang in den Ordner \"VANTA/Aussortiert\". Es löscht nie etwas. Unsichere Mails fragt es dich im Briefing, jede Mail lässt sich zurückholen.")
                .font(.footnote).foregroundStyle(.secondary)
            if enabled { trialInfo }
            if let error { Text(error).font(.footnote).foregroundStyle(.red) }
        } header: {
            Text("Aussortieren")
        }
        .task { await sort.refreshTrials() }
        .onChange(of: enabled) { _, _ in Task { await sort.refreshTrials() } }
    }

    @ViewBuilder
    private var trialInfo: some View {
        let days = SortSettings.trialDaysLeft(
            trialDays: SortSettings.trialDays(source), startedAt: sort.trials[source.key])
        if let days {
            Label("Probemodus: noch \(days) \(days == 1 ? "Tag" : "Tage"). In dieser Zeit fragt VANTA nur und verschiebt nichts von selbst.",
                  systemImage: "hourglass")
                .font(.footnote)
        } else if sort.trials[source.key] == nil {
            Text("Der Probemodus beginnt mit dem nächsten Lauf des Servers (\(SortSettings.trialDays(source)) Tage).")
                .font(.footnote).foregroundStyle(.secondary)
        } else {
            Text("Der Probemodus ist vorbei. Sicher erkannte Werbung wird selbst verschoben.")
                .font(.footnote).foregroundStyle(.secondary)
        }
    }

    private func change(to value: Bool) {
        busy = true
        error = nil
        Task {
            let result = await sources.setMailSort(source, enabled: value)
            if let result { error = result }
            busy = false
        }
    }
}
