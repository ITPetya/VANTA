import PhotosUI
import SwiftUI
import UniformTypeIdentifiers

/// One editable row of the confirmation list.
struct LabDraftRow: Identifiable {
    let id = UUID()
    var parameter: String
    var label: String
    var valueText: String
    var unit: String
    var lowText: String
    var highText: String
    var uncertain: Bool
    var note: String?
}

enum LabDecision {
    case adopt, assign, discard
}

/// A line that was not recognised. It is never dropped silently: the user decides.
struct LabDraftUnknown: Identifiable {
    let id = UUID()
    let text: String
    let label: String
    let page: Int
    let suggestedKey: String
    let qualifier: Bool
    var valueText: String
    var unit: String
    var lowText: String
    var highText: String
    var decision: LabDecision?
    /// Own name if adopted.
    var ownLabel: String
    /// Parameter key if assigned to a known parameter.
    var assigned: String?
}

/// How the document was read (shown in the review).
struct LabReadInfo {
    var method: String
    var pages: [LabProposedPage]
    var pagesTotal: Int
    var truncated: Bool
}

/// Values of a document that still wait for the user's confirmation.
struct LabDraft: Identifiable {
    /// Document ID (or the ID of a manual entry). Kept for retries: repeating changes nothing.
    let id: UUID
    var collectedOn: Date
    var rows: [LabDraftRow]
    var unknowns: [LabDraftUnknown] = []
    var info: LabReadInfo?
    var message: String?
}

enum LabNumber {
    static func parse(_ text: String) -> Double? {
        Double(text.trimmingCharacters(in: .whitespaces).replacingOccurrences(of: ",", with: "."))
    }

    static func text(_ value: Double?) -> String {
        guard let value else { return "" }
        return String(format: "%g", value).replacingOccurrences(of: ".", with: ",")
    }
}

enum LabDate {
    private static let formatter: DateFormatter = {
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.dateFormat = "yyyy-MM-dd"
        return formatter
    }()

    static func string(_ date: Date) -> String { formatter.string(from: date) }
    static func date(_ text: String?) -> Date? { text.flatMap { formatter.date(from: $0) } }

    static func display(_ text: String) -> String {
        guard let date = date(text) else { return text }
        return date.formatted(date: .abbreviated, time: .omitted)
    }
}

@MainActor
final class LabViewModel: ObservableObject {
    @Published var results: [LabResult] = []
    @Published var parameters: [LabParameter] = []
    @Published var draft: LabDraft?
    @Published var busy = false
    @Published var progress: String?
    @Published var error: String?

    private let client = ServerClient()

    func load() async {
        do {
            results = try await client.labResults()
            if parameters.isEmpty { parameters = try await client.labParameters() }
            error = nil
        } catch {
            self.error = error.localizedDescription
        }
    }

    /// Uploads a PDF or one or several photos (pages in order) and waits for the local reading
    /// on the server.
    func upload(pages: [Data], contentType: String) async {
        busy = true
        error = nil
        defer { busy = false; progress = nil }
        let id = UUID()
        do {
            progress = "Wird hochgeladen"
            var state = try await client.uploadLabDocument(id: id, pages: pages, contentType: contentType)
            progress = "Wird auf dem Server ausgelesen"
            var polls = 0
            while state.status == "pending" && polls < 90 {
                try await Task.sleep(for: .seconds(2))
                state = try await client.labDocument(id: id)
                polls += 1
            }
            if state.status == "parsed", let proposal = state.proposal,
               !proposal.values.isEmpty || !proposal.unrecognized.isEmpty {
                var notes: [String] = []
                if proposal.collectedOn == nil {
                    notes.append("Das Abnahmedatum wurde nicht erkannt. Bitte eintragen.")
                }
                if proposal.truncated {
                    notes.append("Nicht alle Zeilen passen in die Vorschau. Fehlende Werte bitte von Hand ergänzen.")
                }
                if proposal.pagesTotal > proposal.pages.count {
                    notes.append("Das Dokument hat \(proposal.pagesTotal) Seiten, gelesen wurden \(proposal.pages.count). Die übrigen bitte als eigenes Dokument hochladen.")
                }
                draft = LabDraft(
                    id: id,
                    collectedOn: LabDate.date(proposal.collectedOn) ?? Date(),
                    rows: proposal.values.map(row),
                    unknowns: proposal.unrecognized.map(unknown),
                    info: LabReadInfo(
                        method: proposal.method, pages: proposal.pages,
                        pagesTotal: proposal.pagesTotal, truncated: proposal.truncated),
                    message: notes.isEmpty ? nil : notes.joined(separator: "\n"))
            } else {
                // Fallback: manual entry for the same document ID.
                let reason = state.status == "pending"
                    ? "Das Auslesen dauert länger als erwartet."
                    : "Es wurden keine Werte erkannt."
                draft = LabDraft(id: id, collectedOn: Date(), rows: [],
                                 message: reason + " Bitte die Werte von Hand eintragen.")
            }
        } catch {
            self.error = error.localizedDescription
        }
    }

    func startManualEntry() {
        draft = LabDraft(id: UUID(), collectedOn: Date(), rows: [], message: nil)
    }

    private func unknown(_ value: LabUnrecognized) -> LabDraftUnknown {
        LabDraftUnknown(
            text: value.text, label: value.label, page: value.page, suggestedKey: value.suggestedKey,
            qualifier: value.qualifier,
            valueText: LabNumber.text(value.value), unit: value.unit,
            lowText: LabNumber.text(value.referenceLow), highText: LabNumber.text(value.referenceHigh),
            decision: nil, ownLabel: value.label, assigned: nil)
    }

    private func row(_ value: LabProposedValue) -> LabDraftRow {
        LabDraftRow(
            parameter: value.parameter, label: value.label,
            valueText: LabNumber.text(value.value), unit: value.unit,
            lowText: LabNumber.text(value.referenceLow), highText: LabNumber.text(value.referenceHigh),
            uncertain: value.uncertain, note: value.note)
    }

    func newRow(for parameter: LabParameter) -> LabDraftRow {
        LabDraftRow(parameter: parameter.parameter, label: parameter.label, valueText: "",
                    unit: parameter.unit, lowText: "", highText: "", uncertain: false, note: nil)
    }

    private func entry(
        parameter: String, valueText: String, unit: String, lowText: String, highText: String,
        label: String
    ) -> (entry: [String: Any]?, problem: String?) {
        guard let value = LabNumber.parse(valueText), value >= 0 else {
            return (nil, "Der Wert von \(label) ist keine gültige Zahl.")
        }
        var entry: [String: Any] = ["parameter": parameter, "value": value, "unit": unit]
        if !lowText.isEmpty {
            guard let low = LabNumber.parse(lowText) else { return (nil, "Referenz von \(label) ungültig.") }
            entry["reference_low"] = low
        }
        if !highText.isEmpty {
            guard let high = LabNumber.parse(highText) else { return (nil, "Referenz von \(label) ungültig.") }
            entry["reference_high"] = high
        }
        return (entry, nil)
    }

    /// Returns an error text if the input is not valid, otherwise stores on the server.
    func confirm(_ draft: LabDraft) async -> String? {
        var values: [[String: Any]] = []
        var remember: [[String: Any]] = []
        var used = Set<String>()
        for row in draft.rows {
            let result = entry(
                parameter: row.parameter, valueText: row.valueText, unit: row.unit,
                lowText: row.lowText, highText: row.highText, label: row.label)
            if let problem = result.problem { return problem }
            if let entry = result.entry { values.append(entry) }
            used.insert(row.parameter)
        }
        let open = draft.unknowns.filter { $0.decision == nil }
        if !open.isEmpty {
            return "Noch \(open.count) nicht erkannte Werte sind offen: übernehmen, zuordnen oder verwerfen."
        }
        for unknown in draft.unknowns {
            switch unknown.decision {
            case .adopt:
                let name = unknown.ownLabel.trimmingCharacters(in: .whitespaces)
                if name.isEmpty { return "Bitte für \(unknown.label) eine Bezeichnung eintragen." }
                guard !unknown.unit.trimmingCharacters(in: .whitespaces).isEmpty else {
                    return "Bitte für \(unknown.label) eine Einheit eintragen."
                }
                let result = entry(
                    parameter: unknown.suggestedKey, valueText: unknown.valueText, unit: unknown.unit,
                    lowText: unknown.lowText, highText: unknown.highText, label: name)
                if let problem = result.problem { return problem }
                guard var entry = result.entry else { continue }
                entry["label"] = name
                if !used.insert(unknown.suggestedKey).inserted {
                    return "\(name) kommt doppelt vor. Bitte eine Bezeichnung ändern oder einen Wert verwerfen."
                }
                values.append(entry)
                remember.append(["text": unknown.label, "parameter": unknown.suggestedKey])
            case .assign:
                guard let key = unknown.assigned else {
                    return "Bitte für \(unknown.label) einen Parameter wählen."
                }
                let result = entry(
                    parameter: key, valueText: unknown.valueText, unit: unknown.unit,
                    lowText: unknown.lowText, highText: unknown.highText, label: unknown.label)
                if let problem = result.problem { return problem }
                if !used.insert(key).inserted {
                    return "\(unknown.label): Dieser Parameter ist schon in der Liste. Bitte verwerfen oder anders zuordnen."
                }
                if let entry = result.entry { values.append(entry) }
                remember.append(["text": unknown.label, "parameter": key])
            case .discard, nil:
                break
            }
        }
        guard !values.isEmpty else { return "Mindestens ein Wert ist nötig." }
        do {
            try await client.confirmLab(
                documentID: draft.id, collectedOn: LabDate.string(draft.collectedOn),
                values: values, remember: remember)
            self.draft = nil
            await load()
            return nil
        } catch {
            return error.localizedDescription
        }
    }
}

struct LabView: View {
    @StateObject private var model = LabViewModel()
    @State private var pickingFile = false
    @State private var photos: [PhotosPickerItem] = []
    @State private var capturedPages: [Data] = []
    @State private var takingPhoto = false

    private struct Group: Identifiable {
        let parameter: String
        let label: String
        let items: [LabResult]
        var id: String { parameter }
    }

    private var grouped: [Group] {
        Dictionary(grouping: model.results, by: \.parameter)
            .map { key, items in
                Group(parameter: key, label: items.first?.label ?? key,
                      items: items.sorted { $0.collectedOn > $1.collectedOn })
            }
            .sorted { $0.label < $1.label }
    }

    var body: some View {
        List {
            Section {
                Button("PDF aus Dateien wählen", systemImage: "doc") { pickingFile = true }
                PhotosPicker(selection: $photos, maxSelectionCount: 30, selectionBehavior: .ordered, matching: .images) {
                    Label("Fotos wählen (mehrere Seiten möglich)", systemImage: "photo.on.rectangle")
                }
                if UIImagePickerController.isSourceTypeAvailable(.camera) {
                    Button(capturedPages.isEmpty ? "Seiten aufnehmen" : "Weitere Seite aufnehmen",
                           systemImage: "camera") { takingPhoto = true }
                    if !capturedPages.isEmpty {
                        Button("\(capturedPages.count) aufgenommene Seiten auslesen", systemImage: "text.viewfinder") {
                            let pages = capturedPages
                            capturedPages = []
                            Task { await model.upload(pages: pages, contentType: "image/jpeg") }
                        }
                        Button("Aufnahmen verwerfen", systemImage: "trash", role: .destructive) {
                            capturedPages = []
                        }
                    }
                }
                Button("Werte von Hand eintragen", systemImage: "square.and.pencil") {
                    model.startManualEntry()
                }
                if model.busy {
                    HStack {
                        ProgressView()
                        Text(model.progress ?? "")
                    }
                }
                if let error = model.error {
                    Text(error).font(.footnote).foregroundStyle(.red)
                }
            } header: {
                Text("Neues Blutbild")
            } footer: {
                Text("Mehrere Seiten werden als ein Dokument gelesen (Reihenfolge der Auswahl bzw. Aufnahme). Das Dokument geht nur an deinen eigenen Server und wird dort lokal ausgelesen. Gespeichert wird erst, was du bestätigst.")
            }
            Section("Werte über die Jahre") {
                if grouped.isEmpty {
                    Text("Noch keine Laborwerte.").foregroundStyle(.secondary)
                }
                ForEach(grouped) { group in
                    NavigationLink {
                        LabHistoryView(label: group.label, items: group.items)
                    } label: {
                        LabeledContent(group.label) {
                            if let latest = group.items.first {
                                VStack(alignment: .trailing) {
                                    Text("\(LabNumber.text(latest.value)) \(latest.unit)")
                                    Text(LabDate.display(latest.collectedOn))
                                        .font(.caption).foregroundStyle(.secondary)
                                }
                            }
                        }
                    }
                }
            }
        }
        .navigationTitle("Laborwerte")
        .task { await model.load() }
        .refreshable { await model.load() }
        .fileImporter(isPresented: $pickingFile, allowedContentTypes: [.pdf]) { result in
            guard case .success(let url) = result else { return }
            let scoped = url.startAccessingSecurityScopedResource()
            defer { if scoped { url.stopAccessingSecurityScopedResource() } }
            guard let data = try? Data(contentsOf: url) else {
                model.error = "Die Datei konnte nicht gelesen werden."
                return
            }
            guard data.count <= 8 * 1024 * 1024 else {
                model.error = "Die Datei ist größer als 8 MB."
                return
            }
            Task { await model.upload(pages: [data], contentType: "application/pdf") }
        }
        .onChange(of: photos) { _, items in
            guard !items.isEmpty else { return }
            Task {
                defer { photos = [] }
                var pages: [Data] = []
                for item in items {
                    guard let raw = try? await item.loadTransferable(type: Data.self),
                          let jpeg = LabImage.jpegData(from: raw, limit: LabImage.perPhotoLimit(count: items.count))
                    else {
                        model.error = "Ein Foto konnte nicht gelesen werden."
                        return
                    }
                    pages.append(jpeg)
                }
                await model.upload(pages: pages, contentType: "image/jpeg")
            }
        }
        .fullScreenCover(isPresented: $takingPhoto) {
            CameraPicker { image in
                // Each shot is reduced for the share of a document of up to 30 pages.
                if let image, let jpeg = LabImage.jpegData(from: image, limit: LabImage.perPhotoLimit(count: max(capturedPages.count + 1, 8))) {
                    capturedPages.append(jpeg)
                }
                takingPhoto = false
            }
            .ignoresSafeArea()
        }
        .sheet(item: $model.draft) { draft in
            LabReviewView(model: model, draft: draft)
        }
    }
}

/// Recognised values as a list: every value can be corrected, unsure ones are marked.
struct LabReviewView: View {
    @ObservedObject var model: LabViewModel
    @State var draft: LabDraft
    @State private var problem: String?
    @State private var saving = false
    @Environment(\.dismiss) private var dismiss

    private static let notes: [String: String] = [
        "unit_missing": "Einheit nicht erkannt",
        "unit_differs": "Einheit weicht vom Üblichen ab",
        "implausible": "Wert unplausibel",
        "qualifier": "Wert mit < oder >",
        "no_reference": "Kein Referenzbereich erkannt",
    ]

    private struct ParameterGroup: Identifiable {
        let name: String
        let items: [LabParameter]
        var id: String { name }
    }

    private var groupedParameters: [ParameterGroup] {
        let groups = Dictionary(grouping: model.parameters) { ($0.group ?? "").isEmpty ? "Eigene" : ($0.group ?? "") }
        var order: [String] = []
        for p in model.parameters {
            let name = (p.group ?? "").isEmpty ? "Eigene" : (p.group ?? "")
            if !order.contains(name) { order.append(name) }
        }
        return order.map { ParameterGroup(name: $0, items: groups[$0] ?? []) }
    }

    private static let ways = ["text_layer": "Textebene", "ocr": "Texterkennung"]

    @ViewBuilder
    private func readInfo(_ info: LabReadInfo) -> some View {
        let read = info.pages.count
        let total = max(info.pagesTotal, read)
        let recognized = info.pages.reduce(0) { $0 + $1.recognized }
        let unrecognized = info.pages.reduce(0) { $0 + $1.unrecognized }
        Text("Seiten gelesen: \(read) von \(total)")
        Text("Erkannte Werte: \(recognized), nicht erkannte Zeilen: \(unrecognized)")
        ForEach(info.pages) { page in
            VStack(alignment: .leading, spacing: 2) {
                Text("Seite \(page.number): \(Self.ways[page.method] ?? page.method)")
                    .font(.subheadline)
                Text("\(page.lines) Zeilen, \(page.recognized) erkannt, \(page.unrecognized) nicht erkannt")
                    .font(.caption).foregroundStyle(.secondary)
                if page.scanApp {
                    Text("Scan mit Textebene: beide Wege gerechnet, der mit mehr Werten gilt")
                        .font(.caption).foregroundStyle(.secondary)
                }
            }
        }
    }

    @ViewBuilder
    private func unknownRow(_ unknown: Binding<LabDraftUnknown>) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            Text(unknown.wrappedValue.label).font(.headline)
            Text("Seite \(unknown.wrappedValue.page): \(unknown.wrappedValue.text)")
                .font(.caption.monospaced()).foregroundStyle(.secondary)
            HStack {
                TextField("Wert", text: unknown.valueText).keyboardType(.decimalPad)
                TextField("Einheit", text: unknown.unit)
                    .textInputAutocapitalization(.never).autocorrectionDisabled()
            }
            HStack {
                TextField("Referenz von", text: unknown.lowText).keyboardType(.decimalPad)
                TextField("bis", text: unknown.highText).keyboardType(.decimalPad)
            }
            .font(.footnote)
            HStack {
                decisionButton("Übernehmen", .adopt, unknown)
                decisionButton("Zuordnen", .assign, unknown)
                decisionButton("Verwerfen", .discard, unknown)
            }
            switch unknown.wrappedValue.decision {
            case .adopt:
                TextField("Eigene Bezeichnung", text: unknown.ownLabel)
            case .assign:
                Picker("Parameter", selection: unknown.assigned) {
                    Text("Wählen").tag(String?.none)
                    ForEach(model.parameters) { p in Text(p.label).tag(Optional(p.parameter)) }
                }
            case .discard, nil:
                EmptyView()
            }
        }
    }

    private func decisionButton(_ title: String, _ decision: LabDecision, _ unknown: Binding<LabDraftUnknown>) -> some View {
        Button(title) { unknown.wrappedValue.decision = decision }
            .buttonStyle(.borderless)
            .padding(.horizontal, 8).padding(.vertical, 4)
            .background(unknown.wrappedValue.decision == decision ? Color.accentColor.opacity(0.25) : Color.gray.opacity(0.12))
            .clipShape(RoundedRectangle(cornerRadius: 6))
            .font(.footnote)
    }

    var body: some View {
        NavigationStack {
            Form {
                if let message = draft.message {
                    Section { Text(message).foregroundStyle(.orange) }
                }
                Section {
                    DatePicker("Abnahmedatum", selection: $draft.collectedOn, in: ...Date(), displayedComponents: .date)
                } footer: {
                    Text("Bitte jeden Wert mit dem Befund vergleichen. Markierte Werte hat die Erkennung als unsicher eingestuft.")
                }
                if let info = draft.info, !info.pages.isEmpty {
                    Section {
                        DisclosureGroup("Wie gelesen") { readInfo(info) }
                    }
                }
                Section("Werte") {
                    ForEach($draft.rows) { $row in
                        VStack(alignment: .leading, spacing: 6) {
                            HStack {
                                if row.uncertain {
                                    Image(systemName: "exclamationmark.triangle.fill").foregroundStyle(.orange)
                                }
                                Text(row.label).font(.headline)
                            }
                            if row.uncertain, let note = row.note, let text = Self.notes[note] {
                                Text(text).font(.caption).foregroundStyle(.orange)
                            }
                            HStack {
                                TextField("Wert", text: $row.valueText).keyboardType(.decimalPad)
                                TextField("Einheit", text: $row.unit)
                                    .textInputAutocapitalization(.never).autocorrectionDisabled()
                            }
                            HStack {
                                TextField("Referenz von", text: $row.lowText).keyboardType(.decimalPad)
                                TextField("bis", text: $row.highText).keyboardType(.decimalPad)
                            }
                            .font(.footnote)
                        }
                    }
                    .onDelete { draft.rows.remove(atOffsets: $0) }
                    Menu("Wert hinzufügen", systemImage: "plus") {
                        ForEach(groupedParameters) { group in
                            Menu(group.name) {
                                ForEach(group.items.filter { p in !draft.rows.contains { $0.parameter == p.parameter } }) { p in
                                    Button(p.label) { draft.rows.append(model.newRow(for: p)) }
                                }
                            }
                        }
                    }
                }
                if !draft.unknowns.isEmpty {
                    Section {
                        ForEach($draft.unknowns) { $unknown in unknownRow($unknown) }
                    } header: {
                        Text("Nicht erkannte Werte (\(draft.unknowns.count))")
                    } footer: {
                        Text("Diese Zeilen sehen aus wie ein Messwert, passen aber zu keinem bekannten Parameter. Übernehmen (eigene Bezeichnung), einem bekannten Parameter zuordnen oder verwerfen. Deine Wahl wird gemerkt und beim nächsten Befund automatisch angewendet.")
                    }
                }
                if let problem {
                    Section { Text(problem).foregroundStyle(.red) }
                }
            }
            .navigationTitle("Werte bestätigen")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Verwerfen") { model.draft = nil; dismiss() }
                }
                ToolbarItem(placement: .confirmationAction) {
                    Button("Bestätigen") {
                        saving = true
                        Task {
                            problem = await model.confirm(draft)
                            saving = false
                        }
                    }
                    .disabled(saving)
                }
            }
        }
    }
}

/// All values of one parameter over the years (newest first). Only marks the position
/// relative to the reference range of the report, no rating.
struct LabHistoryView: View {
    let label: String
    let items: [LabResult]

    var body: some View {
        List(items) { item in
            LabeledContent(LabDate.display(item.collectedOn)) {
                VStack(alignment: .trailing) {
                    HStack(spacing: 4) {
                        Text("\(LabNumber.text(item.value)) \(item.unit)")
                        if item.flag == "above" { Image(systemName: "arrow.up") }
                        if item.flag == "below" { Image(systemName: "arrow.down") }
                    }
                    if item.referenceLow != nil || item.referenceHigh != nil {
                        Text("Referenz \(LabNumber.text(item.referenceLow)) bis \(LabNumber.text(item.referenceHigh))")
                            .font(.caption).foregroundStyle(.secondary)
                    }
                    if item.flag != nil {
                        Text(item.flag == "above" ? "über dem Referenzbereich" : "unter dem Referenzbereich")
                            .font(.caption).foregroundStyle(.secondary)
                    }
                }
            }
        }
        .navigationTitle(label)
        .navigationBarTitleDisplayMode(.inline)
    }
}


/// Camera for one page per shot. The caller collects the pages of one report.
struct CameraPicker: UIViewControllerRepresentable {
    /// The shot as image data (JPEG), or nil if cancelled.
    let onFinish: (Data?) -> Void

    func makeUIViewController(context: Context) -> UIImagePickerController {
        let picker = UIImagePickerController()
        picker.sourceType = .camera
        picker.delegate = context.coordinator
        return picker
    }

    func updateUIViewController(_ controller: UIImagePickerController, context: Context) {}

    func makeCoordinator() -> Coordinator { Coordinator(onFinish: onFinish) }

    final class Coordinator: NSObject, UIImagePickerControllerDelegate, UINavigationControllerDelegate {
        let onFinish: (Data?) -> Void

        init(onFinish: @escaping (Data?) -> Void) { self.onFinish = onFinish }

        func imagePickerController(
            _ picker: UIImagePickerController,
            didFinishPickingMediaWithInfo info: [UIImagePickerController.InfoKey: Any]
        ) {
            let image = info[.originalImage] as? UIImage
            onFinish(image?.jpegData(compressionQuality: 0.9))
        }

        func imagePickerControllerDidCancel(_ picker: UIImagePickerController) { onFinish(nil) }
    }
}
