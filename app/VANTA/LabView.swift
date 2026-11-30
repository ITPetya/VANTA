import PhotosUI
import SwiftUI
import UIKit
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

/// What the user does with a value the server could not assign.
enum LabUnrecognizedDecision: Equatable {
    case undecided
    case discard
    /// Adopt under an own name and unit.
    case adopt
    /// Assign to a known parameter (its key).
    case assign(String)
}

/// A line without a known parameter. Has to be decided before confirming.
struct LabUnrecognizedRow: Identifiable {
    let id = UUID()
    let rawText: String
    let page: Int
    let originalLabel: String
    var label: String
    var valueText: String
    var unit: String
    var lowText: String
    var highText: String
    var decision: LabUnrecognizedDecision = .undecided
    /// Remember the assignment for later reports (synonym per user).
    var remember = true
}

/// Values of a document that still wait for the user's confirmation.
struct LabDraft: Identifiable {
    /// Document ID (or the ID of a manual entry). Kept for retries: repeating changes nothing.
    let id: UUID
    var collectedOn: Date
    var rows: [LabDraftRow]
    var unrecognized: [LabUnrecognizedRow] = []
    var pages: [LabPageInfo] = []
    var method: String?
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

    /// Uploads a PDF or photos (several photos form one document) and waits for the local
    /// reading on the server.
    func upload(data: Data, contentType: String, morePages: [Data] = []) async {
        busy = true
        error = nil
        defer { busy = false; progress = nil }
        let id = UUID()
        do {
            progress = "Wird hochgeladen"
            var state = try await client.uploadLabDocument(
                id: id, data: data, contentType: contentType, morePages: morePages)
            progress = "Wird auf dem Server ausgelesen"
            var polls = 0
            while state.status == "pending" && polls < 90 {
                try await Task.sleep(for: .seconds(2))
                state = try await client.labDocument(id: id)
                polls += 1
            }
            let unrecognized = state.proposal?.unrecognized ?? []
            if state.status == "parsed", let proposal = state.proposal,
               !proposal.values.isEmpty || !unrecognized.isEmpty {
                draft = LabDraft(
                    id: id,
                    collectedOn: LabDate.date(proposal.collectedOn) ?? Date(),
                    rows: proposal.values.map(row),
                    unrecognized: unrecognized.map(unrecognizedRow),
                    pages: proposal.pages ?? [],
                    method: proposal.method,
                    message: proposal.collectedOn == nil
                        ? "Das Abnahmedatum wurde nicht erkannt. Bitte eintragen." : nil)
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

    private func row(_ value: LabProposedValue) -> LabDraftRow {
        LabDraftRow(
            parameter: value.parameter, label: value.label,
            valueText: LabNumber.text(value.value), unit: value.unit,
            lowText: LabNumber.text(value.referenceLow), highText: LabNumber.text(value.referenceHigh),
            uncertain: value.uncertain, note: value.note)
    }

    private func unrecognizedRow(_ value: LabUnrecognizedValue) -> LabUnrecognizedRow {
        LabUnrecognizedRow(
            rawText: value.rawText, page: value.page, originalLabel: value.label,
            label: value.label, valueText: LabNumber.text(value.value), unit: value.unit,
            lowText: LabNumber.text(value.referenceLow), highText: LabNumber.text(value.referenceHigh))
    }

    func newRow(for parameter: LabParameter) -> LabDraftRow {
        LabDraftRow(parameter: parameter.parameter, label: parameter.label, valueText: "",
                    unit: parameter.unit, lowText: "", highText: "", uncertain: false, note: nil)
    }

    /// Returns an error text if the input is not valid, otherwise stores on the server.
    func confirm(_ draft: LabDraft) async -> String? {
        var values: [[String: Any]] = []
        var names = Set(draft.rows.map(\.parameter))
        func reference(_ low: String, _ high: String, _ label: String, _ entry: inout [String: Any]) -> String? {
            if !low.isEmpty {
                guard let number = LabNumber.parse(low) else { return "Referenz von \(label) ungültig." }
                entry["reference_low"] = number
            }
            if !high.isEmpty {
                guard let number = LabNumber.parse(high) else { return "Referenz von \(label) ungültig." }
                entry["reference_high"] = number
            }
            return nil
        }
        for row in draft.unrecognized {
            switch row.decision {
            case .undecided:
                return "Bitte jeden nicht erkannten Wert übernehmen, zuordnen oder verwerfen (\(row.originalLabel))."
            case .discard:
                continue
            case .adopt, .assign:
                guard let value = LabNumber.parse(row.valueText), value >= 0 else {
                    return "Der Wert von \(row.originalLabel) ist keine gültige Zahl."
                }
                let unit = row.unit.trimmingCharacters(in: .whitespaces)
                guard !unit.isEmpty else { return "Die Einheit von \(row.originalLabel) fehlt." }
                var entry: [String: Any] = ["value": value, "unit": unit]
                if case .assign(let key) = row.decision {
                    guard names.insert(key).inserted else {
                        return "\(row.originalLabel): Dieser Parameter ist schon in der Liste."
                    }
                    entry["parameter"] = key
                } else {
                    let label = row.label.trimmingCharacters(in: .whitespaces)
                    guard label.count >= 2 else { return "Bitte eine Bezeichnung für \(row.originalLabel) eintragen." }
                    entry["parameter"] = "custom"
                    entry["label"] = label
                }
                if row.remember { entry["remember_as"] = row.originalLabel }
                if let problem = reference(row.lowText, row.highText, row.originalLabel, &entry) {
                    return problem
                }
                values.append(entry)
            }
        }
        for row in draft.rows {
            guard let value = LabNumber.parse(row.valueText), value >= 0 else {
                return "Der Wert von \(row.label) ist keine gültige Zahl."
            }
            var entry: [String: Any] = ["parameter": row.parameter, "value": value, "unit": row.unit]
            if !row.lowText.isEmpty {
                guard let low = LabNumber.parse(row.lowText) else { return "Referenz von \(row.label) ungültig." }
                entry["reference_low"] = low
            }
            if !row.highText.isEmpty {
                guard let high = LabNumber.parse(row.highText) else { return "Referenz von \(row.label) ungültig." }
                entry["reference_high"] = high
            }
            values.append(entry)
        }
        guard !values.isEmpty else { return "Mindestens ein Wert ist nötig." }
        do {
            try await client.confirmLab(
                documentID: draft.id, collectedOn: LabDate.string(draft.collectedOn), values: values)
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
    @State private var capturing = false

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
                PhotosPicker(
                    selection: $photos, maxSelectionCount: LabImage.maxPages,
                    selectionBehavior: .ordered, matching: .images
                ) {
                    Label("Fotos wählen (mehrere Seiten möglich)", systemImage: "photo.on.rectangle")
                }
                if UIImagePickerController.isSourceTypeAvailable(.camera) {
                    Button("Seiten mit der Kamera aufnehmen", systemImage: "camera") { capturing = true }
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
                Text("Das Dokument geht nur an deinen eigenen Server und wird dort lokal ausgelesen. Gespeichert wird erst, was du bestätigst.")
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
            Task { await model.upload(data: data, contentType: "application/pdf") }
        }
        .onChange(of: photos) { _, items in
            guard !items.isEmpty else { return }
            Task {
                defer { photos = [] }
                var raws: [Data] = []
                for item in items {
                    guard let raw = try? await item.loadTransferable(type: Data.self) else {
                        model.error = "Ein Foto konnte nicht gelesen werden."
                        return
                    }
                    raws.append(raw)
                }
                await uploadPhotos(raws)
            }
        }
        .sheet(isPresented: $capturing) {
            LabCaptureView { shots in
                Task { await uploadPhotos(shots) }
            }
        }
        .sheet(item: $model.draft) { draft in
            LabReviewView(model: model, draft: draft)
        }
    }
}

extension LabView {
    /// Reduces the photos (size, JPEG) and sends them as pages of one document.
    fileprivate func uploadPhotos(_ raws: [Data]) async {
        guard let pages = LabImage.jpegPages(from: raws), let first = pages.first else {
            model.error = "Die Fotos konnten nicht gelesen oder nicht klein genug gemacht werden."
            return
        }
        await model.upload(data: first, contentType: "image/jpeg", morePages: Array(pages.dropFirst()))
    }
}

/// Takes the pages of one report one after the other with the camera.
struct LabCaptureView: View {
    let onDone: ([Data]) -> Void
    @State private var shots: [Data] = []
    @State private var showingCamera = false
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        NavigationStack {
            Form {
                Section {
                    Text(shots.isEmpty ? "Noch keine Seite aufgenommen." : "\(shots.count) Seite(n) aufgenommen.")
                    Button("Seite aufnehmen", systemImage: "camera") { showingCamera = true }
                        .disabled(shots.count >= LabImage.maxPages)
                    if !shots.isEmpty {
                        Button("Letzte Seite entfernen", systemImage: "trash", role: .destructive) {
                            shots.removeLast()
                        }
                    }
                } footer: {
                    Text("Alle Seiten werden als ein Dokument gelesen. Reihenfolge wie im Befund.")
                }
            }
            .navigationTitle("Kamera")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) { Button("Abbrechen") { dismiss() } }
                ToolbarItem(placement: .confirmationAction) {
                    Button("Auslesen") { onDone(shots); dismiss() }.disabled(shots.isEmpty)
                }
            }
            .fullScreenCover(isPresented: $showingCamera) {
                LabCamera { data in
                    if let data { shots.append(data) }
                    showingCamera = false
                }
                .ignoresSafeArea()
            }
        }
    }
}

/// System camera for one photo. Needs NSCameraUsageDescription.
struct LabCamera: UIViewControllerRepresentable {
    let onShot: (Data?) -> Void

    func makeUIViewController(context: Context) -> UIImagePickerController {
        let picker = UIImagePickerController()
        picker.sourceType = .camera
        picker.delegate = context.coordinator
        return picker
    }

    func updateUIViewController(_ controller: UIImagePickerController, context: Context) {}

    func makeCoordinator() -> Coordinator { Coordinator(onShot: onShot) }

    final class Coordinator: NSObject, UIImagePickerControllerDelegate, UINavigationControllerDelegate {
        let onShot: (Data?) -> Void
        init(onShot: @escaping (Data?) -> Void) { self.onShot = onShot }

        func imagePickerController(
            _ picker: UIImagePickerController,
            didFinishPickingMediaWithInfo info: [UIImagePickerController.InfoKey: Any]
        ) {
            let image = info[.originalImage] as? UIImage
            onShot(image?.jpegData(compressionQuality: 0.9))
        }

        func imagePickerControllerDidCancel(_ picker: UIImagePickerController) { onShot(nil) }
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

    private static func methodName(_ method: String?) -> String {
        switch method {
        case "text_layer": "Textebene"
        case "ocr": "Texterkennung (OCR)"
        case "mixed": "Textebene und OCR gemischt"
        default: "keine"
        }
    }

    private static func scanAppText(_ page: LabPageInfo) -> String {
        var text = "Scan-App-PDF: beide Wege gerechnet"
        if let other = page.otherRecognized { text += ", der andere Weg fand \(other) Werte" }
        return text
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
                if !draft.pages.isEmpty {
                    Section {
                        DisclosureGroup("Wie gelesen") {
                            LabeledContent("Dokument-ID") {
                                Text(draft.id.uuidString.lowercased()).font(.caption2).textSelection(.enabled)
                            }
                            LabeledContent("Seiten gelesen", value: "\(draft.pages.count)")
                            LabeledContent("Methode", value: Self.methodName(draft.method))
                            ForEach(draft.pages) { page in
                                VStack(alignment: .leading, spacing: 2) {
                                    Text("Seite \(page.page): \(Self.methodName(page.method))").font(.subheadline)
                                    Text("\(page.recognized) Werte erkannt, \(page.unrecognized) Zeilen nicht erkannt")
                                        .font(.caption).foregroundStyle(.secondary)
                                    if page.scanApp {
                                        Text(Self.scanAppText(page))
                                            .font(.caption).foregroundStyle(.secondary)
                                    }
                                }
                            }
                        }
                    }
                }
                if !draft.unrecognized.isEmpty {
                    Section {
                        ForEach($draft.unrecognized) { $row in
                            LabUnrecognizedEditor(row: $row, parameters: model.parameters)
                        }
                    } header: {
                        Text("Nicht erkannte Werte")
                    } footer: {
                        Text("Diese Zeilen sahen nach einem Wert aus, konnten aber keinem Parameter zugeordnet werden. Entscheide bei jeder: übernehmen, zuordnen oder verwerfen.")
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
                        ForEach(model.parameters.filter { p in !draft.rows.contains { $0.parameter == p.parameter } }) { p in
                            Button(p.label) { draft.rows.append(model.newRow(for: p)) }
                        }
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

/// One value without a known parameter: adopt, assign or discard.
struct LabUnrecognizedEditor: View {
    @Binding var row: LabUnrecognizedRow
    let parameters: [LabParameter]

    private enum Choice: Hashable { case undecided, discard, adopt, assign }

    private var choice: Binding<Choice> {
        Binding {
            switch row.decision {
            case .undecided: .undecided
            case .discard: .discard
            case .adopt: .adopt
            case .assign: .assign
            }
        } set: { newValue in
            switch newValue {
            case .undecided: row.decision = .undecided
            case .discard: row.decision = .discard
            case .adopt: row.decision = .adopt
            case .assign: row.decision = parameters.first.map { .assign($0.parameter) } ?? .undecided
            }
        }
    }

    private var assigned: Binding<String> {
        Binding {
            if case .assign(let key) = row.decision { return key }
            return ""
        } set: { row.decision = .assign($0) }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text(row.originalLabel).font(.headline)
            Text("Seite \(row.page): \(row.rawText)")
                .font(.caption).foregroundStyle(.secondary)
            Picker("Entscheidung", selection: choice) {
                Text("Offen").tag(Choice.undecided)
                Text("Übernehmen").tag(Choice.adopt)
                Text("Zuordnen").tag(Choice.assign)
                Text("Verwerfen").tag(Choice.discard)
            }
            .pickerStyle(.segmented)
            if row.decision == .adopt {
                TextField("Eigene Bezeichnung", text: $row.label)
            }
            if case .assign = row.decision {
                Picker("Parameter", selection: assigned) {
                    ForEach(parameters) { Text($0.label).tag($0.parameter) }
                }
            }
            if row.decision == .adopt || isAssigned {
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
                Toggle("Zuordnung für spätere Befunde merken", isOn: $row.remember)
                    .font(.footnote)
            }
        }
    }

    private var isAssigned: Bool {
        if case .assign = row.decision { return true }
        return false
    }
}
