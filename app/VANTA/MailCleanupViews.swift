import SwiftUI

/// Section in the detail of a mail account: start the tidy-up of the older inbox, see the
/// progress, stop it, and open the groups to confirm. Only offered while the sorting of the
/// account is switched on (the confirmed mails are moved by it).
struct MailCleanupSection: View {
    @ObservedObject var cleanup: MailCleanupManager
    let source: ServerSource
    @State private var days = CleanupSettings.defaultDays
    @State private var askStart = false

    private var job: CleanupJob? { cleanup.job(for: source.key) }

    var body: some View {
        Section {
            if let job, job.isRunning {
                VStack(alignment: .leading, spacing: 6) {
                    Text(job.phaseText).font(.subheadline)
                    if let fraction = job.readFraction, job.phase == "reading" {
                        ProgressView(value: fraction)
                    }
                }
                Button("Abbrechen", role: .destructive) {
                    Task { await cleanup.cancel(accountKey: source.key) }
                }
            } else {
                Picker("Zeitraum", selection: $days) {
                    ForEach(CleanupSettings.dayChoices, id: \.self) { value in
                        Text(CleanupSettings.label(days: value)).tag(value)
                    }
                }
                Button("Älteren Posteingang aufräumen") { askStart = true }
                    .disabled(!SortSettings.isEnabled(source))
                if !SortSettings.isEnabled(source) {
                    Text("Schalte oben \"Werbung aussortieren\" ein, dann ist das Aufräumen möglich.")
                        .font(.footnote).foregroundStyle(.secondary)
                }
                if let job, job.status == "done" || job.status == "cancelled" {
                    Text(job.status == "done" ? "Zuletzt abgeschlossen." : "Zuletzt abgebrochen.")
                        .font(.footnote).foregroundStyle(.secondary)
                }
            }
            if let job {
                if job.proposed > 0 || job.toMove > 0 || job.moved > 0 {
                    Text("\(job.proposed) Mails warten auf deine Antwort, \(job.toMove) werden verschoben, \(job.moved) sind verschoben.")
                        .font(.footnote).foregroundStyle(.secondary)
                }
                if let error = job.error {
                    Text(error).font(.footnote).foregroundStyle(.red)
                }
            }
            let groups = cleanup.groups(for: source.key)
            if !groups.isEmpty {
                NavigationLink {
                    CleanupGroupsView(cleanup: cleanup, accountKey: source.key)
                } label: {
                    Label("\(groups.count) Gruppen ansehen und bestätigen", systemImage: "tray.full")
                }
            }
            if let error = cleanup.lastError {
                Text(error).font(.footnote).foregroundStyle(.red)
            }
            if let notice = cleanup.notice {
                Text(notice).font(.footnote).foregroundStyle(.secondary)
            }
        } header: {
            Text("Älteren Posteingang aufräumen")
        } footer: {
            Text("Einmalig, mit denselben Regeln wie das laufende Aussortieren. VANTA liest nur und verschiebt nichts, bevor du eine Gruppe bestätigt hast. Es löscht nie etwas.")
        }
        .task { await refreshWhileRunning() }
        .confirmationDialog(
            "Posteingang der letzten \(CleanupSettings.label(days: days)) aufräumen?",
            isPresented: $askStart, titleVisibility: .visible
        ) {
            Button("Starten") { Task { await cleanup.start(accountKey: source.key, days: days) } }
            Button("Abbrechen", role: .cancel) {}
        } message: {
            Text("Der Server liest die älteren Mails im Hintergrund und fasst Werbung nach Absender zusammen. Verschoben wird erst nach deiner Bestätigung.")
        }
    }

    /// Looks at the server now and then while the job runs, so the progress moves.
    private func refreshWhileRunning() async {
        await cleanup.refresh()
        while !Task.isCancelled, cleanup.job(for: source.key)?.isRunning == true {
            try? await Task.sleep(for: .seconds(20))
            await cleanup.refresh()
        }
    }
}

/// The groups of old mails by sender domain, each with "Alle aussortieren", "Behalten" and
/// "Einzeln ansehen". Nothing is moved before an answer.
struct CleanupGroupsView: View {
    @ObservedObject var cleanup: MailCleanupManager
    let accountKey: String

    var body: some View {
        List {
            if let error = cleanup.lastError {
                Section { Text(error).font(.footnote).foregroundStyle(.red) }
            }
            if let notice = cleanup.notice {
                Section { Text(notice).font(.footnote).foregroundStyle(.secondary) }
            }
            let groups = cleanup.groups(for: accountKey)
            if groups.isEmpty {
                Text("Keine Gruppen, die auf eine Antwort warten.").foregroundStyle(.secondary)
            }
            ForEach(groups) { group in
                CleanupGroupRow(cleanup: cleanup, group: group)
                    .transition(.asymmetric(insertion: .opacity, removal: .opacity.combined(with: .move(edge: .trailing))))
            }
        }
        .navigationTitle("Aufräumen")
        .refreshable { await cleanup.refresh() }
        .task { await cleanup.refresh() }
    }
}

private struct CleanupGroupRow: View {
    @ObservedObject var cleanup: MailCleanupManager
    let group: CleanupGroup

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(group.title).font(.headline)
            Text(group.summary).font(.subheadline).foregroundStyle(.secondary)
            if group.name != "" && group.name != group.domain {
                Text(group.domain).font(.caption).foregroundStyle(.secondary)
            }
            HStack(spacing: 10) {
                Button { Task { await cleanup.answer(group, sort: true) } } label: {
                    Text("Alle aussortieren").frame(maxWidth: .infinity)
                }
                .buttonStyle(.borderedProminent)
                Button { Task { await cleanup.answer(group, sort: false) } } label: {
                    Text("Behalten").frame(maxWidth: .infinity)
                }
                .buttonStyle(.bordered)
                Menu {
                    Button("Alle aussortieren und Domain immer aussortieren", systemImage: "tray.and.arrow.down") {
                        Task { await cleanup.answer(group, sort: true, remember: true) }
                    }
                    Button("Behalten und Domain nie aussortieren", systemImage: "hand.raised") {
                        Task { await cleanup.answer(group, sort: false, remember: true) }
                    }
                } label: {
                    Image(systemName: "ellipsis.circle").font(.title3)
                }
                .accessibilityLabel("Weitere Antworten")
            }
            .disabled(cleanup.busy.contains(group.id))
            NavigationLink("Einzeln ansehen") {
                CleanupMailsView(cleanup: cleanup, group: group)
            }
            .font(.subheadline)
        }
        .padding(.vertical, 4)
        .accessibilityElement(children: .contain)
    }
}

/// The mails of one group: swipe to sort out or keep a single mail.
struct CleanupMailsView: View {
    @ObservedObject var cleanup: MailCleanupManager
    let group: CleanupGroup
    @State private var mails: [CleanupMail] = []
    @State private var loaded = false

    var body: some View {
        List {
            if let error = cleanup.lastError {
                Section { Text(error).font(.footnote).foregroundStyle(.red) }
            }
            if mails.isEmpty {
                Text(loaded ? "Keine Mails mehr in dieser Gruppe." : "Lade ...")
                    .foregroundStyle(.secondary)
            }
            ForEach(mails) { mail in
                VStack(alignment: .leading, spacing: 4) {
                    Text(mail.sender.isEmpty ? "Unbekannter Absender" : mail.sender)
                        .font(.caption).foregroundStyle(.secondary)
                    Text(mail.subject.isEmpty ? "(ohne Betreff)" : mail.subject)
                    HStack {
                        if let sentAt = mail.sentAt {
                            Text(sentAt, format: .dateTime.day().month().year())
                        }
                        Spacer()
                        Text("Sicherheit \(mail.confidence) Prozent")
                    }
                    .font(.caption).foregroundStyle(.secondary)
                }
                .swipeActions(edge: .trailing, allowsFullSwipe: true) {
                    Button("Aussortieren", systemImage: "tray.and.arrow.down") {
                        Task { await answer(mail, sort: true) }
                    }
                    .tint(.blue)
                }
                .swipeActions(edge: .leading, allowsFullSwipe: true) {
                    Button("Behalten", systemImage: "hand.raised") {
                        Task { await answer(mail, sort: false) }
                    }
                    .tint(.green)
                }
            }
            Section {
                Text("Nach links wischen sortiert eine Mail aus, nach rechts behält sie. Es werden höchstens die neuesten 100 Mails der Gruppe gezeigt.")
                    .font(.footnote).foregroundStyle(.secondary)
            }
        }
        .navigationTitle(group.title)
        .task {
            mails = await cleanup.mails(of: group)
            loaded = true
        }
    }

    private func answer(_ mail: CleanupMail, sort: Bool) async {
        if await cleanup.answer(mail: mail, in: group, sort: sort) {
            withAnimation { mails.removeAll { $0.id == mail.id } }
        }
    }
}
