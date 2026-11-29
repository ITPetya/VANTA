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

/// Values of a document that still wait for the user's confirmation.
struct LabDraft: Identifiable {
    /// Document ID (or the ID of a manual entry). Kept for retries: repeating changes nothing.
    let id: UUID
    var collectedOn: Date
    var rows: [LabDraftRow]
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

    /// Uploads a PDF or photo and waits for the local reading on the server.
    func upload(data: Data, contentType: String) async {
        busy = true
        error = nil
        defer { busy = false; progress = nil }
        let id = UUID()
        do {
            progress = "Wird hochgeladen"
            var state = try await client.uploadLabDocument(id: id, data: data, contentType: contentType)
            progress = "Wird auf dem Server ausgelesen"
            var polls = 0
            while state.status == "pending" && polls < 90 {
                try await Task.sleep(for: .seconds(2))
                state = try await client.labDocument(id: id)
                polls += 1
            }
            if state.status == "parsed", let proposal = state.proposal, !proposal.values.isEmpty {
                draft = LabDraft(
                    id: id,
                    collectedOn: LabDate.date(proposal.collectedOn) ?? Date(),
                    rows: proposal.values.map(row),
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

    func newRow(for parameter: LabParameter) -> LabDraftRow {
        LabDraftRow(parameter: parameter.parameter, label: parameter.label, valueText: "",
                    unit: parameter.unit, lowText: "", highText: "", uncertain: false, note: nil)
    }

    /// Returns an error text if the input is not valid, otherwise stores on the server.
    func confirm(_ draft: LabDraft) async -> String? {
        var values: [[String: Any]] = []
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
    @State private var photo: PhotosPickerItem?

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
                PhotosPicker(selection: $photo, matching: .images) {
                    Label("Foto wählen", systemImage: "photo")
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
        .onChange(of: photo) { _, item in
            guard let item else { return }
            Task {
                defer { photo = nil }
                guard let raw = try? await item.loadTransferable(type: Data.self),
                      let jpeg = LabImage.jpegData(from: raw)
                else {
                    model.error = "Das Foto konnte nicht gelesen werden."
                    return
                }
                await model.upload(data: jpeg, contentType: "image/jpeg")
            }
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
